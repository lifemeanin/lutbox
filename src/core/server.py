# -*- coding: utf-8 -*-
"""LUTBox 本地服务：静态界面 + JSON API。

设计要点
--------
* 只监听 127.0.0.1，端口默认 8765（被占用自动 +1）
* 媒体文件用白名单目录 + 绝对路径校验，防止任意文件读取
* 预览走「缓存底图 + LUT」：同一张图反复调参时只重跑滤镜，不做重复解码
* 所有长任务（导出视频）放到后台线程，前端轮询 /api/jobs/<id>
"""
from __future__ import annotations

import json
import mimetypes
import os
import threading
import time
import traceback
import uuid
from dataclasses import asdict, dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, unquote, urlparse

from . import adjust as adjust_mod
from . import colorscience as cs
from . import diag
from . import ffmpeg as ff
from . import library as lib
from . import pipeline as pl
from . import rawdecoder as rd

WEB_DIR = Path(__file__).resolve().parent.parent / "web"
WORK_DIR = Path(__file__).resolve().parent.parent.parent / "build" / "work"
CACHE_DIR = Path(__file__).resolve().parent.parent.parent / "build" / "cache"

IMAGE_EXT = ({".jpg", ".jpeg", ".png", ".tif", ".tiff", ".webp", ".bmp", ".heic", ".avif"} | rd.RAW_EXT)
VIDEO_EXT = {".mp4", ".mov", ".m4v", ".mkv", ".avi", ".mts", ".m2ts", ".webm"}


# ============================================================ 会话状态

@dataclass
class Selection:
    """当前正在编辑的素材。"""
    path: str
    kind: str = "photo"          # photo / video
    display: str = ""            # 实际参与预览渲染的图片
    width: int = 0
    height: int = 0
    duration: float = 0.0
    has_audio: bool = False
    title: str = ""
    raw_note: str = ""
    is_raw: bool = False         # 原始文件是 RAW，导出时要做全分辨率解码
    raw_width: int = 0
    raw_height: int = 0
    file_size: int = 0
    mtime: float = 0.0
    exif: dict = field(default_factory=dict)
    thumb: str = ""


@dataclass
class RecipeState:
    source_profile: str = "srgb"
    lut_id: str = ""
    lut_path: str = ""
    strength: float = 1.0
    exposure: float = 1.0
    gamma: str = "bt709"
    lut_size: int = 33
    quality: str = "高"
    audio: bool = True
    speed_first: bool = False    # 视频编码：True=硬件(快) / False=libx264(画质)
    photo_format: str = "jpg"    # jpg / png / tiff / webp
    video_format: str = "mp4"    # mp4 / mov / prores / webm
    adjust: dict = field(default_factory=dict)   # 精细调整参数

    def to_recipe(self) -> pl.Recipe:
        return pl.Recipe(
            source_profile=self.source_profile,
            lut_path=Path(self.lut_path) if self.lut_path else None,
            strength=self.strength, exposure=self.exposure,
            gamma=self.gamma, lut_size=self.lut_size,
            adjust=dict(self.adjust or {}))


class AppState:
    def __init__(self):
        self.lock = threading.RLock()
        self.selection: Optional[Selection] = None
        self.recipe = RecipeState()
        self.library = lib.LutLibrary().load()
        self.jobs: dict[str, dict] = {}
        self.cache_key = ""
        self.cache_processed: Optional[Path] = None
        self.cache_original: Optional[Path] = None
        self.httpd = None            # 服务实例引用，供 /api/quit 关闭
        self.settings_file = lib.DATA_DIR / "settings.json"
        self.export_dir = self._load_export_dir()
        self.last_media = str(self._read_settings().get("last_media") or "")
        WORK_DIR.mkdir(parents=True, exist_ok=True)
        CACHE_DIR.mkdir(parents=True, exist_ok=True)

    def _load_export_dir(self) -> Path:
        """选一个可写的导出目录；Pictures 不可写时退到程序目录下的 exports/。"""
        try:
            if self.settings_file.exists():
                d = json.loads(self.settings_file.read_text(encoding="utf-8")).get("export_dir")
                if d and Path(d).is_dir():
                    return Path(d)
        except Exception as e:
            diag.warn('读取导出目录设置失败', e)
        candidates = [
            Path.home() / "Pictures" / "LUTBox 导出",
            Path.home() / "Videos" / "LUTBox 导出",
            lib.DATA_DIR / "exports",
        ]
        for c in candidates:
            try:
                c.mkdir(parents=True, exist_ok=True)
                probe = c / ".write_probe"
                probe.write_bytes(b"1")
                probe.unlink()
                return c
            except OSError:
                continue
        return lib.DATA_DIR / "exports"

    def load_recent(self) -> list[dict]:
        try:
            if self.settings_file.exists():
                raw = json.loads(self.settings_file.read_text(encoding="utf-8"))
                items = raw.get("recent") or []
                # 只保留仍然存在的文件
                return [x for x in items if Path(x.get("path", "")).is_file()][:12]
        except Exception as e:
            diag.warn('读取最近打开记录失败', e)
        return []

    def add_recent(self, sel: Selection):
        items = [x for x in getattr(self, "_recent_cache", []) if x.get("path") != sel.path]
        sub_parts = []
        if sel.is_raw and sel.raw_width:
            sub_parts.append(f"{sel.raw_width}×{sel.raw_height}")
        elif sel.width:
            sub_parts.append(f"{sel.width}×{sel.height}")
        if sel.file_size:
            sub_parts.append(f"{sel.file_size / 1048576:.1f}MB")
        items.insert(0, {
            "path": sel.path, "title": sel.title,
            "sub": " · ".join(sub_parts), "thumb": sel.thumb,
            "kind": sel.kind, "ts": time.time(),
        })
        self._recent_cache = items[:12]
        self._save_recent()

    def _read_settings(self) -> dict:
        try:
            if self.settings_file.exists():
                return json.loads(self.settings_file.read_text(encoding="utf-8")) or {}
        except Exception as e:
            diag.warn('读取 settings.json 失败，将使用默认设置', e)
        return {}

    def save_settings(self):
        """把「导出目录 / 最近打开 / 上次打开的文件」一起写盘。

        参考 Windows 的行为：下次启动时接着用上次的目录和文件。
        """
        try:
            data = self._read_settings()
            data["export_dir"] = str(self.export_dir)
            data["recent"] = getattr(self, "_recent_cache", [])
            data["last_media"] = getattr(self, "last_media", "")
            self.settings_file.parent.mkdir(parents=True, exist_ok=True)
            self.settings_file.write_text(
                json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        except Exception as e:
            diag.warn('写入 settings.json 失败（导出目录/记忆可能丢失）', e)

    def set_export_dir(self, path: str) -> dict:
        """切换导出目录；必须存在且可写。"""
        s = (path or "").strip()
        # 空串会被 Path("") 解析成当前工作目录，必须显式拦掉
        if not s:
            return {"ok": False, "error": "没有选择文件夹"}
        p = _norm(Path(s))
        if not p.is_dir():
            return {"ok": False, "error": f"文件夹不存在：{p}"}
        try:
            probe = p / ".lutbox_write_probe"
            probe.write_bytes(b"1")
            probe.unlink()
        except OSError as e:
            return {"ok": False, "error": f"这个文件夹不能写入：{e}"}
        self.export_dir = p
        self.save_settings()
        return {"ok": True, "export_dir": str(p)}

    def remember_media(self, path: str):
        """记住最后打开的素材（下次启动自动打开）。"""
        self.last_media = str(path)
        self.save_settings()

    def _save_recent(self):
        self.save_settings()

    def clear_recent(self):
        """清空「最近打开」列表（只清记录，不删除任何文件）。"""
        self._recent_cache = []
        self._save_recent()

    def remove_recent(self, path: str) -> bool:
        """从「最近打开」里移除一条（只清记录，不删除文件）。"""
        items = getattr(self, "_recent_cache", [])
        rest = [x for x in items if x.get("path") != path]
        changed = len(rest) != len(items)
        self._recent_cache = rest
        if changed:
            self._save_recent()
        return changed


STATE = AppState()


# ============================================================ 素材选择

def _norm(p: Path) -> Path:
    try:
        return p.expanduser().resolve()
    except Exception:
        return p


def _drive_roots() -> list[Path]:
    r"""本机所有磁盘根目录（C:\ D:\ E:\ 等），素材在哪个盘都能选到。"""
    out: list[Path] = []
    try:
        drives = os.listdrives()          # Python 3.12+
    except Exception:
        drives = [f"{ch}:\\" for ch in "CDEFGHIJKLMNOPQRSTUVWXYZ"]
    for d in drives:
        try:
            p = Path(d)
            if p.exists():
                out.append(p)
        except OSError:
            continue
    return out


def _shortcut_roots() -> list[Path]:
    """浏览弹窗顶部的快捷入口：常用媒体目录 + 所有磁盘。

    注意这只是「快捷方式」，不是访问限制——见 _is_allowed。
    """
    home = Path.home()
    roots = [
        home / "Pictures", home / "Videos", home / "Desktop", home / "Downloads",
        home / "Documents",
    ]
    custom = os.environ.get("LUTBOX_MEDIA_ROOT")
    if custom:
        roots.append(Path(custom))
    roots.extend(_drive_roots())
    seen: set[str] = set()
    out: list[Path] = []
    for r in roots:
        try:
            key = str(r)
            if r.exists() and key not in seen:
                seen.add(key)
                out.append(r)
        except OSError:
            continue
    return out


def _is_allowed(p: Path) -> bool:
    """素材/目录是否可访问。

    这是本地个人工具：素材可能在任何盘、任何文件夹（含移动硬盘、网盘挂载），
    所以**不再限制目录范围**，只要路径存在即可。
    真正需要防的是「本地 HTTP 接口被网页拿来读任意文档」，
    那个限制在 _is_servable 里按文件类型做。
    """
    try:
        return _norm(p).exists()
    except OSError:
        return False


# 允许通过本地 HTTP 接口读出的文件类型
_SERVABLE_EXT = IMAGE_EXT | VIDEO_EXT | {".cube", ".3dl", ".dat", ".m3d"}


def _is_servable(p: Path) -> bool:
    """能否通过 /file 接口读出去。

    只放行媒体/LUT 文件，以及程序自己生成的缓存与工作文件，
    避免这个本地端口被别的页面用来读取任意文档。
    """
    r = _norm(p)
    if r.suffix.lower() in _SERVABLE_EXT:
        return True
    try:
        s = str(r)
        return any(s.startswith(str(d)) for d in (CACHE_DIR, WORK_DIR, lib.DATA_DIR))
    except OSError:
        return False


def _lut_matches_media(lut_media: str, kind: str) -> bool:
    """判断某个 LUT 能不能用在当前素材上。

    运动相机风格（GoPro / DJI / Insta360）标记为 video，只在视频时可用。
    """
    if lut_media in ("", "both"):
        return True
    if lut_media == "video":
        return kind == "video"
    if lut_media == "photo":
        return kind == "photo"
    return True


def _selection_meta(sel: Selection) -> Selection:
    """给素材补上文件大小、修改时间、EXIF、缩略图地址。"""
    p = Path(sel.path)
    try:
        st = p.stat()
        sel.file_size = st.st_size
        sel.mtime = st.st_mtime
    except OSError:
        pass
    try:
        sel.exif = rd.read_exif(p)
    except Exception:
        sel.exif = {}
    sel.thumb = _thumb_url(p, 320)
    return sel


def open_selection(path_str: str) -> Selection:
    p = _norm(Path(path_str))
    if not p.is_file():
        raise FileNotFoundError(f"文件不存在: {p}")
    if not _is_allowed(p):
        raise PermissionError(f"文件不存在或无法读取: {p}")
    ext = p.suffix.lower()
    if ext in VIDEO_EXT:
        info = pl.probe_video(p)
        return _selection_meta(Selection(
            path=str(p), kind="video", display=str(p),
            width=info.width, height=info.height,
            duration=info.duration, has_audio=info.has_audio,
            title=p.name))
    if ext in IMAGE_EXT:
        display = p
        note = ""
        w = h = 0
        is_raw = ext in rd.RAW_EXT
        raw_w = raw_h = 0
        if is_raw:
            ri = rd.read_raw_info(p)
            raw_w, raw_h = rd.raw_dimensions(p)
            raw_dir = WORK_DIR / "raw"
            raw_dir.mkdir(parents=True, exist_ok=True)
            # 预览用「预览级解码」（半尺寸，~0.4s）；导出时再做全分辨率解码
            got = None
            if rd.rawpy_available():
                got = rd.decode_full_raw(p, raw_dir / f"{p.stem}_preview.jpg",
                                        max_side=1600)
            if got is None:
                got = rd.extract_preview(p, raw_dir / f"{p.stem}_embedded.jpg", ri)
                note = (f"{ri.title or 'RAW'} · 内嵌预览（未安装 rawpy，"
                        f"仅 {raw_w}x{raw_h} 的预览）")
            else:
                note = f"{ri.title or 'RAW'} · 全 RAW 解码 {raw_w}x{raw_h}"
            if got is None:
                raise ValueError(f"无法解码 RAW: {p.name}（{ri.error}）")
            display = got
            w, h = pl.image_size(display)
            if raw_w == 0:
                raw_w, raw_h = w, h
        else:
            w, h = pl.image_size(p)
        return _selection_meta(Selection(
            path=str(p), kind="photo", display=str(display),
            width=w, height=h, title=p.name, raw_note=note,
            is_raw=is_raw, raw_width=raw_w, raw_height=raw_h))
    raise ValueError(f"不支持的文件类型: {ext}")


def invalidate_cache():
    with STATE.lock:
        STATE.cache_key = ""
        STATE.cache_processed = None
        STATE.cache_original = None


# ============================================================ 预览渲染

def _media_token(sel: Selection) -> str:
    try:
        st = Path(sel.display).stat()
        return f"{sel.display}|{int(st.st_mtime)}|{st.st_size}"
    except Exception:
        return sel.display


# --- 预览底图缓存：解码+源档案还原只做一次，之后只跑创意 LUT ---

def _base_cache_paths(sel: Selection) -> tuple[Path, Path]:
    import hashlib
    key = hashlib.sha1(_media_token(sel).encode("utf-8")).hexdigest()[:12]
    d = CACHE_DIR / "base"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{key}_base.jpg", d / f"{key}_orig.jpg"


def ensure_base_cache(sel: Selection) -> Path:
    """生成（或复用）底图缓存：只做「解码 + 缩放到预览尺寸」这一件重活。"""
    base, _ = _base_cache_paths(sel)
    if base.exists():
        return base
    src = Path(sel.display)
    r = pl.render_preview(src, base, pl.Recipe("srgb", None, 0.0), max_side=PREVIEW_SIDE)
    if not r.ok:
        raise RuntimeError(f"底图生成失败: {r.stderr_tail[-300:]}")
    return base


def _prune_originals(out_dir: Path, keep: int = 24) -> None:
    """只保留最近若干张原图预览，避免缓存无限增长。"""
    try:
        files = sorted(out_dir.glob("original_*.jpg"),
                       key=lambda p: p.stat().st_mtime, reverse=True)
        for p in files[keep:]:
            try:
                p.unlink()
            except OSError:
                pass
    except OSError:
        pass


def ensure_plain_preview(base: Path) -> Path:
    """原图预览：按「底图身份」缓存，换素材必然换一张。

    之前是固定文件名 original.jpg + 「是否比底图旧」来判断要不要覆盖。
    但底图本身可能是上一次就生成好的缓存（mtime 更早），
    于是新素材的原图永远不会覆盖旧文件 —— 表现为「上一个素材还残留在原图里」。
    现在文件名带底图指纹，不同素材天然不同文件，同一素材还能命中缓存。
    """
    import hashlib
    import shutil

    out_dir = CACHE_DIR / "preview"
    out_dir.mkdir(parents=True, exist_ok=True)
    st = base.stat()
    key = hashlib.sha1(
        f"{base}|{st.st_mtime_ns}|{st.st_size}".encode("utf-8")).hexdigest()[:16]
    out = out_dir / f"original_{key}.jpg"
    if not out.exists() or out.stat().st_size == 0:
        # 先写临时文件再原子替换：并发时不会读到写了一半的图
        tmp = out_dir / f"original_{key}.tmp.jpg"
        shutil.copyfile(base, tmp)
        tmp.replace(out)
        _prune_originals(out_dir)
    return out


PREVIEW_SIDE = 1400
FAST_PREVIEW_SIDE = 900
THUMB_DIR = CACHE_DIR / "thumbs"


def build_thumbnail(src: Path, max_side: int = 240) -> Optional[Path]:
    """生成（或复用）缩略图。ARW 用内嵌预览，视频抓一帧，图片直接缩。"""
    src = Path(src)
    try:
        st = src.stat()
    except OSError:
        return None
    THUMB_DIR.mkdir(parents=True, exist_ok=True)
    import hashlib
    key = hashlib.sha1(
        f"{src}|{st.st_mtime_ns}|{st.st_size}|{max_side}".encode("utf-8")).hexdigest()[:18]
    out = THUMB_DIR / f"{key}.jpg"
    if out.exists() and out.stat().st_size > 0:
        return out

    ext = src.suffix.lower()
    real = src
    tmp_src: Optional[Path] = None
    try:
        if ext in rd.RAW_EXT:
            tmp_src = THUMB_DIR / f"{key}_src.jpg"
            got = rd.extract_preview(src, tmp_src)
            if got is None:
                return None
            real = got
        if ext in VIDEO_EXT:
            r = pl.grab_frame(src, out, at=1.0, max_side=max_side)
            return out if (r.ok and out.exists()) else None
        # 图片：一次 ffmpeg 缩放（只缩不放）
        cmd = ["-y", "-i", str(real), "-frames:v", "1", "-vf",
               (f"scale='min({max_side},iw)':'min({max_side},ih)':"
                f"force_original_aspect_ratio=decrease:flags=lanczos"),
               "-q:v", "4", str(out)]
        r = ff.run_ffmpeg(cmd)
        return out if (r.ok and out.exists() and out.stat().st_size > 0) else None
    except Exception:
        return None
    finally:
        if tmp_src is not None:
            try:
                tmp_src.unlink()
            except Exception:
                pass


def _quick_dims(p: Path) -> tuple[int, int]:
    """快速取图片显示尺寸（JPEG/PNG 用 Pillow；ARW 读内嵌预览的 SOF 头）。"""
    ext = p.suffix.lower()
    try:
        if ext in rd.RAW_EXT:
            return rd.preview_dimensions(p)
        from PIL import Image
        with Image.open(p) as im:
            return im.width, im.height
    except Exception:
        return 0, 0


def _frame_cache_path(sel: Selection) -> Path:
    import hashlib
    key = hashlib.sha1(_media_token(sel).encode("utf-8")).hexdigest()[:12]
    d = CACHE_DIR / "base"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{key}_frame.jpg"


def _preview_from_base(base: Path, fast: bool = False) -> dict:
    """热路径：底图 -> LUT -> 效果图；原图直接复用底图（零额外开销）。"""
    recipe = STATE.recipe.to_recipe()
    out_dir = CACHE_DIR / "preview"
    out_dir.mkdir(parents=True, exist_ok=True)
    side = FAST_PREVIEW_SIDE if fast else PREVIEW_SIDE
    processed = out_dir / ("processed_fast.jpg" if fast else "processed.jpg")
    r = pl.grade_only(base, processed, recipe, max_side=side)
    if not r.ok:
        raise RuntimeError(f"渲染失败: {r.stderr_tail[-400:]}")
    original = ensure_plain_preview(base)
    ts = int(time.time() * 1000)
    # 原图文件名本身就带底图指纹，token 用文件自身 mtime 即可
    return {"ok": True, "processed": _url_for_v(processed, ts),
            "original": _url_for_v(original, int(original.stat().st_mtime_ns)),
            "width": r.width, "height": r.height, "fast": fast,
            "cache": _hash(str(recipe.lut_path) + f"{recipe.strength}{'f' if fast else ''}")}


def render_preview(sel: Selection, force_photo: bool = False, fast: bool = False) -> dict:
    out_dir = CACHE_DIR / "preview"
    out_dir.mkdir(parents=True, exist_ok=True)

    if sel.kind == "video" and not force_photo:
        frame = _frame_cache_path(sel)
        if not frame.exists():
            frm = pl.grab_frame(Path(sel.display), frame,
                                at=sel.duration * 0.15 if sel.duration > 2 else 0.0,
                                max_side=PREVIEW_SIDE)
            if not frm.ok:
                raise RuntimeError(f"取帧失败: {frm.stderr_tail[-300:]}")
        res = _preview_from_base(frame, fast)
        res["frame"] = True
        return res

    base = ensure_base_cache(sel)
    res = _preview_from_base(base, fast)
    res["frame"] = False
    return res


def _hash(s: str) -> str:
    import hashlib
    return hashlib.sha1(s.encode("utf-8")).hexdigest()[:10]


def render_video_proxy(sel: Selection, seconds: float = 5.0,
                       original: bool = False) -> dict:
    """生成一段短预览视频。

    original=True 时生成「未套 LUT、未调整」的对照片，用于视频的前后对比。
    """
    recipe = (pl.Recipe("srgb", None, 0.0) if original
              else STATE.recipe.to_recipe())
    name = "proxy_original.mp4" if original else "proxy.mp4"
    out = CACHE_DIR / "preview" / name
    out.parent.mkdir(parents=True, exist_ok=True)
    r = pl.render_video_preview(Path(sel.display), out, recipe,
                               seconds=seconds, max_side=1280)
    if not r.ok:
        raise RuntimeError(r.stderr_tail[-400:])
    return {"ok": True, "url": _url_for_v(out, int(time.time())),
            "seconds": seconds, "width": r.width, "height": r.height}


def render_video_proxy_pair(sel: Selection, seconds: float = 5.0) -> dict:
    """同时生成「效果」和「原图」两段代理视频（动效对比用）。"""
    graded = CACHE_DIR / "preview" / "proxy.mp4"
    orig = CACHE_DIR / "preview" / "proxy_original.mp4"
    recipe = STATE.recipe.to_recipe()
    st = time.time()
    fast = pl.render_video_preview_pair(Path(sel.display), graded, orig, recipe,
                                        seconds=seconds, max_side=1280)
    if not fast:
        # 强度混合等情况无法一遍出两路，退回两段式
        render_video_proxy(sel, seconds, original=False)
        render_video_proxy(sel, seconds, original=True)
    if not (graded.exists() and orig.exists()):
        raise RuntimeError("代理视频生成失败")
    vi = pl.probe_video(graded)
    return {"ok": True,
            "url": _url_for_v(graded, int(time.time())),
            "original_url": _url_for_v(orig, int(time.time())),
            "seconds": seconds, "width": vi.width, "height": vi.height,
            "elapsed": round(time.time() - st, 1), "one_pass": fast}


# ============================================================ 导出

def do_export(sel: Selection, dest: Optional[str] = None) -> dict:
    recipe = STATE.recipe.to_recipe()
    src_for_export = Path(sel.display)
    raw_note = ""
    # RAW 素材：导出前做一次全分辨率解码（预览用的是缩小版）
    if sel.is_raw and rd.rawpy_available():
        raw_src = Path(sel.path)
        full_dir = WORK_DIR / "raw"
        full_dir.mkdir(parents=True, exist_ok=True)
        full = rd.decode_full_raw(raw_src, full_dir / f"{raw_src.stem}_full.jpg",
                                  quality=96)
        if full is not None:
            src_for_export = full
            raw_note = "全 RAW 解码"
        else:
            raw_note = "全 RAW 解码失败，回退到预览尺寸"

    if dest:
        out = Path(dest)
    else:
        base = Path(sel.path).stem
        ts = time.strftime("%H%M%S")
        if sel.kind == "video":
            fmt = pl.VIDEO_FORMATS.get(STATE.recipe.video_format,
                                       pl.VIDEO_FORMATS["mp4"])
            out = STATE.export_dir / f"{base}_LUTBox_{ts}{fmt['ext']}"
        else:
            fmt = pl.PHOTO_FORMATS.get(STATE.recipe.photo_format,
                                       pl.PHOTO_FORMATS["jpg"])
            out = STATE.export_dir / f"{base}_LUTBox_{ts}{fmt['ext']}"
    out.parent.mkdir(parents=True, exist_ok=True)
    if sel.kind == "video":
        r = pl.render_video(Path(sel.display), out, recipe,
                           pl.VideoExport(out=out, crf_quality=STATE.recipe.quality,
                                          audio=STATE.recipe.audio,
                                          speed_first=STATE.recipe.speed_first,
                                          container=STATE.recipe.video_format or "mp4"))
        info = pl.probe_video(out) if r.ok else None
        return {"ok": r.ok, "path": str(out) if r.ok else "",
                "seconds": round(r.seconds, 2),
                "size_mb": round(out.stat().st_size / 1048576, 2) if r.ok and out.exists() else 0,
                "width": info.width if info else 0, "height": info.height if info else 0,
                "format": STATE.recipe.video_format,
                "error": "" if r.ok else r.stderr_tail[-400:]}
    # 图片：质量档 1(最好)~31(最差)，JPG/WebP 用；PNG/TIFF 无损
    qmap = {"高": 2, "中": 5, "低": 9}
    r = pl.render_photo(src_for_export, out, recipe,
                        quality=qmap.get(STATE.recipe.quality, 2))
    return {"ok": r.ok, "path": str(out) if r.ok else "",
            "seconds": round(r.seconds, 2),
            "size_mb": round(out.stat().st_size / 1048576, 2) if r.ok and out.exists() else 0,
            "width": r.width, "height": r.height, "raw_note": raw_note,
            "format": STATE.recipe.photo_format,
            "error": "" if r.ok else r.stderr_tail[-400:]}


def start_job(kind: str, fn, *args, **kwargs) -> str:
    jid = uuid.uuid4().hex[:10]
    with STATE.lock:
        STATE.jobs[jid] = {"id": jid, "kind": kind, "state": "running",
                           "started": time.time(), "result": None, "error": ""}

    def runner():
        try:
            res = fn(*args, **kwargs)
            with STATE.lock:
                STATE.jobs[jid].update({"state": "done" if res.get("ok") else "failed",
                                        "result": res, "finished": time.time()})
        except Exception as e:
            with STATE.lock:
                STATE.jobs[jid].update({"state": "failed", "error": str(e),
                                        "trace": traceback.format_exc()[-800:],
                                        "finished": time.time()})
    threading.Thread(target=runner, daemon=True).start()
    return jid


# ============================================================ HTTP 层

def _url_for(p: Path) -> str:
    """把本地文件路径变成 /file?p=... 的 URL。

    路径里可能有中文、空格，必须做 percent-encoding：浏览器会自动转义，
    但非浏览器客户端（以及某些代理）遇到原始中文会直接报错。
    """
    from urllib.parse import quote
    s = str(p).replace("\\", "/")
    return "/file?p=" + quote(s, safe="/:")


def _url_for_v(p: Path, token: str | int = "") -> str:
    """带防缓存令牌的文件 URL。

    注意：_url_for 已经包含 "?p="，所以追加参数必须用 "&"，否则令牌会被
    拼进 p 的值里导致 404（这是曾经导致预览全白的原因）。
    """
    base = _url_for(p)
    return f"{base}&v={token}" if token else base


def _thumb_url(p: Path, size: int = 220) -> str:
    from urllib.parse import quote
    s = str(p).replace("\\", "/")
    return "/api/thumb?p=" + quote(s, safe="/:") + f"&s={size}"


class Handler(BaseHTTPRequestHandler):
    server_version = "LUTBox/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        # 静默常规访问日志，只打错误
        if args and str(args[1]) != "200":
            print(f"[http] {self.address_string()} {fmt % args}")

    # -- 基础响应
    def _send(self, code: int, body: bytes, ctype: str = "application/json; charset=utf-8",
              extra: Optional[dict] = None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, obj: Any, code: int = 200):
        self._send(code, json.dumps(obj, ensure_ascii=False,
                                    default=lambda o: str(o)).encode("utf-8"))

    def _err(self, msg: str, code: int = 400):
        self._json({"ok": False, "error": msg}, code)

    def _body_json(self) -> dict:
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0:
                return {}
            raw = self.rfile.read(n)
            return json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            return {}

    # -- 路由
    def do_GET(self):
        try:
            parsed = urlparse(self.path)
            path = unquote(parsed.path)
            qs = parse_qs(parsed.query)
            if path == "/" or path == "/index.html":
                return self._serve_static("index.html")
            if path.startswith("/static/"):
                return self._serve_static(path[len("/static/"):])
            if path == "/file":
                return self._serve_file(qs.get("p", [""])[0])
            if path == "/api/state":
                return self._json(self._state())
            if path == "/api/luts":
                return self._json(self._luts())
            if path == "/api/recent":
                return self._json(self._recent())
            if path == "/api/lut/preview":
                return self._json(self._lut_preview(qs.get("id", [""])[0]))
            if path == "/api/browse":
                return self._json(self._browse(qs.get("p", [""])[0]))
            if path == "/api/thumb":
                try:
                    s = int(qs.get("s", ["220"])[0])
                except ValueError:
                    s = 220
                return self._thumb(qs.get("p", [""])[0], s)
            if path == "/api/jobs" or path.startswith("/api/jobs/"):
                jid = path.rsplit("/", 1)[-1]
                with STATE.lock:
                    return self._json(STATE.jobs.get(jid) or {"ok": False, "error": "unknown job"})
            if path == "/api/health":
                info = ff.find_ffmpeg()
                return self._json({"ok": True, "ffmpeg": str(info.path) if info else None,
                                   "version": info.version if info else "",
                                   "lut3d": info.has_lut3d if info else False,
                                   "encoder": info.video_encoder()[0] if info else "",
                                   "export_dir": str(STATE.export_dir)})
            return self._err("not found", 404)
        except Exception as e:
            return self._err(f"{type(e).__name__}: {e}", 500)

    def do_POST(self):
        try:
            parsed = urlparse(self.path)
            path = unquote(parsed.path)
            body = self._body_json()
            if path == "/api/open":
                return self._json(self._open(body))
            if path == "/api/recipe":
                return self._json(self._set_recipe(body))
            if path == "/api/preview":
                return self._json(self._preview(body))
            if path == "/api/proxy":
                return self._json(self._proxy(body))
            if path == "/api/export":
                return self._json(self._export(body))
            if path == "/api/lut/import":
                return self._json(self._import_lut(body))
            if path == "/api/lut/delete":
                return self._json(self._delete_lut(body))
            if path == "/api/rescan":
                n = STATE.library.rescan()
                return self._json({"ok": True, "added": n})
            if path == "/api/recent/remove":
                p = str(body.get("path") or "")
                ok = STATE.remove_recent(p)
                return self._json({"ok": ok, "items": getattr(STATE, "_recent_cache", [])})
            if path == "/api/recent/clear":
                STATE.clear_recent()
                return self._json({"ok": True, "items": []})
            if path == "/api/export_dir":
                return self._json(STATE.set_export_dir(str(body.get("path") or "")))
            if path == "/api/close":
                with STATE.lock:
                    STATE.selection = None
                    invalidate_cache()
                return self._json({"ok": True, "selection": None})
            if path == "/api/quit":
                return self._quit()
            return self._err("not found", 404)
        except (FileNotFoundError, PermissionError, ValueError) as e:
            return self._err(f"{type(e).__name__}: {e}", 400)
        except Exception as e:
            return self._err(f"{type(e).__name__}: {e}\n{traceback.format_exc()[-500:]}", 500)

    def _quit(self) -> None:
        """关闭本地服务（由网页上的「退出程序」按钮触发）。"""
        httpd = STATE.httpd
        self._json({"ok": True, "message": "正在退出"})

        def closer():
            time.sleep(0.3)
            try:
                if httpd is not None:
                    httpd.shutdown()
            except Exception:
                pass
        threading.Thread(target=closer, daemon=True).start()
        return None

    # -- 静态文件
    def _serve_static(self, rel: str):
        p = (WEB_DIR / rel).resolve()
        try:
            p.relative_to(WEB_DIR.resolve())
        except ValueError:
            return self._err("forbidden", 403)
        if not p.is_file():
            return self._err("not found", 404)
        ctype = mimetypes.guess_type(str(p))[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"
        self._send(200, p.read_bytes(), ctype)

    def _serve_file(self, pstr: str):
        if not pstr:
            return self._err("missing p")
        p = _norm(Path(pstr))
        if not p.is_file():
            return self._err("not found", 404)
        if not _is_servable(p):
            return self._err("forbidden", 403)
        ctype = mimetypes.guess_type(str(p))[0] or "application/octet-stream"
        data = p.read_bytes()
        self._send(200, data, ctype)

    # -- API 实现
    def _state(self) -> dict:
        sel = STATE.selection
        recipe = STATE.recipe
        info = ff.find_ffmpeg()
        return {
            "ok": True,
            "ffmpeg": {"found": info is not None,
                       "path": str(info.path) if info else "",
                       "version": info.version if info else "",
                       "encoder": info.video_encoder()[0] if info else ""},
            "selection": asdict(sel) if sel else None,
            "recipe": asdict(recipe),
            "profiles": [{"key": k, "name": v.name, "group": v.group,
                          "note": v.note} for k, v in cs.PROFILES.items()],
            "export_dir": str(STATE.export_dir),
            "last_media": getattr(STATE, "last_media", ""),
        }

    def _luts(self) -> dict:
        entries = STATE.library.sorted_entries()
        data = [asdict(e) for e in entries]
        return {"ok": True, "luts": data, "groups": STATE.library.groups(),
                "served_dir": "/file?p="}

    def _lut_preview(self, lut_id: str) -> dict:
        e = STATE.library.get(lut_id)
        if not e:
            return {"ok": False, "error": "unknown lut"}
        p = lib.preview_path_for(e)
        if not p.exists():
            lib.make_lut_preview(Path(e.path), p, 220)
        if not p.exists():
            return {"ok": False, "url": ""}
        # 用文件修改时间做缓存令牌：色卡重新生成后 URL 会变，浏览器不会拿旧图
        try:
            token = int(p.stat().st_mtime)
        except OSError:
            token = int(time.time())
        return {"ok": True, "url": _url_for_v(p, token)}

    def _browse(self, pstr: str) -> dict:
        # 默认打开上次素材所在目录（Windows 式记忆），没有就退到「图片」
        if pstr:
            base = _norm(Path(pstr))
        elif getattr(STATE, "last_media", ""):
            base = _norm(Path(STATE.last_media).parent)
        else:
            base = _norm(Path.home() / "Pictures")
        if not base.is_dir():
            base = _norm(Path.home())
        if not _is_allowed(base):
            return {"ok": False, "error": f"目录不在允许范围: {base}"}
        items = []
        try:
            entries = sorted(base.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))[:400]
            for child in entries:
                if child.name.startswith("."):
                    continue
                ext = child.suffix.lower()
                if child.is_dir():
                    # 统计目录里有多少媒体文件，方便判断值不值得点进去
                    try:
                        n = sum(1 for c in child.iterdir()
                                if c.is_file() and c.suffix.lower() in (IMAGE_EXT | VIDEO_EXT))
                    except OSError:
                        n = 0
                    items.append({"name": child.name, "path": str(child),
                                  "kind": "dir", "count": n})
                elif ext in IMAGE_EXT or ext in VIDEO_EXT:
                    try:
                        st = child.stat()
                        size, mtime = st.st_size, st.st_mtime
                    except OSError:
                        size, mtime = 0, 0
                    kind = "video" if ext in VIDEO_EXT else "photo"
                    is_raw = ext in rd.RAW_EXT
                    w, h = _quick_dims(child) if kind == "photo" else (0, 0)
                    dur = 0.0
                    if kind == "video":
                        try:
                            dur = pl.probe_video(child).duration
                        except Exception:
                            dur = 0.0
                    items.append({
                        "name": child.name, "path": str(child), "kind": kind,
                        "size": size, "mtime": mtime, "width": w, "height": h,
                        "is_raw": is_raw, "duration": dur,
                        "thumb": _thumb_url(child, 220),
                    })
        except PermissionError:
            return {"ok": False, "error": "没有权限读取该目录"}
        # 已经在磁盘根时没有「上一级」，返回空串让前端隐藏该入口
        up = base.parent if base.parent != base else ""
        return {"ok": True, "path": str(base), "parent": str(up) if up else "",
                "items": items,
                "roots": [{"name": (r.drive if r.parent == r else r.name),
                          "path": str(r)}
                          for r in _shortcut_roots()]}

    def _thumb(self, pstr: str, size: int) -> None:
        if not pstr:
            return self._err("missing p")
        p = _norm(Path(pstr))
        if not p.is_file():
            return self._err("not found", 404)
        if not _is_allowed(p):
            return self._err("forbidden", 403)
        got = build_thumbnail(p, max(80, min(480, size)))
        if got is None or not got.exists():
            return self._err("thumbnail failed", 500)
        data = got.read_bytes()
        self._send(200, data, "image/jpeg", {"Cache-Control": "max-age=86400"})

    def _open(self, body: dict) -> dict:
        path = body.get("path") or ""
        if not path:
            return {"ok": False, "error": "缺少 path"}
        sel = open_selection(path)
        with STATE.lock:
            STATE.selection = sel
            new_profile = body.get("source_profile") or STATE.recipe.source_profile
            # RAW 素材自动切到「RAW」档案（等价于无 log 还原，但表述更准确）
            if body.get("source_profile") is None and sel.is_raw:
                new_profile = "raw"
            elif new_profile == "raw" and not sel.is_raw:
                new_profile = "srgb"
            STATE.recipe = RecipeState(**{**asdict(STATE.recipe),
                                          "source_profile": new_profile})
            # 当前选中的 LUT 如果不适用于新素材（比如运动相机风格用在照片上）就清掉
            cur = STATE.library.get(STATE.recipe.lut_id) if STATE.recipe.lut_id else None
            if cur is not None and not _lut_matches_media(cur.media, sel.kind):
                STATE.recipe.lut_id, STATE.recipe.lut_path = "", ""
            invalidate_cache()
        try:
            STATE.add_recent(sel)
            STATE.remember_media(sel.path)
        except Exception as e:
            diag.warn('记录最近打开/上次素材失败', e)
        return {"ok": True, "selection": asdict(sel)}

    def _recent(self) -> dict:
        if not hasattr(STATE, "_recent_cache"):
            STATE._recent_cache = STATE.load_recent()
        return {"ok": True, "items": getattr(STATE, "_recent_cache", [])}

    def _set_recipe(self, body: dict) -> dict:
        r = STATE.recipe
        with STATE.lock:
            if "source_profile" in body:
                key = str(body["source_profile"])
                if key not in cs.PROFILES:
                    return {"ok": False, "error": f"未知源档案 {key}"}
                r.source_profile = key
            if "lut_id" in body:
                lid = str(body["lut_id"])
                if not lid:
                    r.lut_id, r.lut_path = "", ""
                else:
                    e = STATE.library.get(lid)
                    if not e:
                        return {"ok": False, "error": f"未知 LUT {lid}"}
                    sel = STATE.selection
                    if sel is not None and not _lut_matches_media(e.media, sel.kind):
                        need = "视频" if e.media == "video" else "照片"
                        return {"ok": False,
                                "error": f"「{e.name}」只能用在{need}素材上"
                                         f"（当前是{'视频' if sel.kind == 'video' else '照片'}）"}
                    r.lut_id, r.lut_path = lid, e.path
            if "strength" in body:
                r.strength = max(0.0, min(1.0, float(body["strength"])))
            if "exposure" in body:
                r.exposure = max(0.25, min(4.0, float(body["exposure"])))
            if "gamma" in body:
                r.gamma = "gamma22" if str(body["gamma"]) == "gamma22" else "bt709"
            if "lut_size" in body:
                r.lut_size = 33 if int(body["lut_size"]) not in (17, 33, 65) else int(body["lut_size"])
            if "quality" in body:
                r.quality = str(body["quality"]) if body["quality"] in ("高", "中", "低") else "高"
            if "audio" in body:
                r.audio = bool(body["audio"])
            if "speed_first" in body:
                r.speed_first = bool(body["speed_first"])
            if "photo_format" in body:
                v = str(body["photo_format"]).lower()
                if v in pl.PHOTO_FORMATS:
                    r.photo_format = v
            if "video_format" in body:
                v = str(body["video_format"]).lower()
                if v in pl.VIDEO_FORMATS:
                    r.video_format = v
            if body.get("adjust_reset"):
                r.adjust = {}
            if "adjust" in body and isinstance(body["adjust"], dict):
                r.adjust = adjust_mod.merge(r.adjust, body["adjust"])
            invalidate_cache()
        return {"ok": True, "recipe": asdict(r)}

    def _preview(self, body: dict) -> dict:
        sel = STATE.selection
        if not sel:
            return {"ok": False, "error": "还没有选择素材"}
        force = bool(body.get("photo_mode"))
        fast = bool(body.get("fast"))
        return render_preview(sel, force_photo=force, fast=fast)

    def _proxy(self, body: dict) -> dict:
        sel = STATE.selection
        if not sel or sel.kind != "video":
            return {"ok": False, "error": "当前素材不是视频"}
        seconds = float(body.get("seconds") or 5.0)
        seconds = max(1.0, min(12.0, seconds))
        if body.get("with_original"):
            return render_video_proxy_pair(sel, seconds)
        # 视频对比需要一段「原图」对照片
        return render_video_proxy(sel, seconds, original=False)

    def _export(self, body: dict) -> dict:
        sel = STATE.selection
        if not sel:
            return {"ok": False, "error": "还没有选择素材"}
        dest = body.get("dest") or None
        jid = start_job("export", do_export, sel, dest)
        return {"ok": True, "job": jid}

    def _import_lut(self, body: dict) -> dict:
        p = body.get("path") or ""
        if not p:
            return {"ok": False, "error": "缺少 path"}
        e = STATE.library.import_file(Path(p))
        lib.make_lut_preview(Path(e.path), lib.preview_path_for(e), 220)
        return {"ok": True, "lut": asdict(e)}

    def _delete_lut(self, body: dict) -> dict:
        lid = body.get("id") or ""
        ok = STATE.library.delete(lid, delete_file=bool(body.get("delete_file")))
        if STATE.recipe.lut_id == lid:
            STATE.recipe.lut_id, STATE.recipe.lut_path = "", ""
        invalidate_cache()
        return {"ok": ok}


def serve(host: str = "127.0.0.1", port: int = 8765, auto_port: bool = True) -> ThreadingHTTPServer:
    last_err: Optional[Exception] = None
    for attempt in range(20):
        try:
            httpd = ThreadingHTTPServer((host, port), Handler)
            httpd.daemon_threads = True
            STATE.httpd = httpd
            return httpd
        except OSError as e:
            last_err = e
            if not auto_port:
                raise
            port += 1
    raise last_err or OSError("无法绑定端口")
