# -*- coding: utf-8 -*-
"""渲染核心：把验证过的滤镜链固化成可复用模块。

两条主流程
----------
1. `render_photo`  单张照片（JPEG / PNG / TIFF -> 导出）
2. `render_video`  视频（MP4/MOV -> 重编码导出，音频直通）

共同滤镜链（顺序有意义）：
    源素材(已解码为全范围 RGB)
      -> [源档案 LUT]     相机 log 素材还原成 Rec.709（非 log 素材跳过）
      -> [用户 LUT]       .cube 风格/滤镜
      -> [强度混合]       与原图按 alpha 混合（0=原图, 1=全效）
      -> yuv420p + BT.709 元数据

为什么全部交给 ffmpeg：lut3d 是原生实现，4K 也能跑；而且**预览与导出走
同一条链**，保证「看到的就是导出的」。
"""
from __future__ import annotations

import math
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from . import adjust
from . import colorscience as cs
from . import ffmpeg as ff
from . import mediaio as mio

# 硬件编码器的安全下限（实测 64x64 会让 h264_amf Init 失败）
MIN_HW_W = 128
MIN_HW_H = 96
# h264_amf / 常见 H.264 级别允许的最大方块
MAX_HW_W = 4096
MAX_HW_H = 2304

ASSETS = Path(__file__).resolve().parent.parent.parent / "assets"
CACHE = Path(__file__).resolve().parent.parent.parent / "build" / "cache"


@dataclass
class Recipe:
    """一次「套滤镜」的完整参数。"""
    source_profile: str = "srgb"       # 见 colorscience.PROFILES
    lut_path: Optional[Path] = None    # 用户 .cube；None 表示只做 log 还原
    strength: float = 1.0              # 0..1
    exposure: float = 1.0              # 线性光增益，1.0 不变
    gamma: str = "bt709"               # bt709 / gamma22
    lut_size: int = 33
    # 精细调整（对比度/饱和/高光/阴影/色温/色调/色相/降噪/清晰度/锐化/暗角/颗粒）
    adjust: dict = field(default_factory=dict)

    def adjust_chain(self) -> str:
        """把精细调整参数翻译成 ffmpeg 滤镜串（中性参数不出现）。"""
        return adjust.Adjust.from_dict(self.adjust).chain()

    def display_transform_lut(self) -> Optional[Path]:
        """源档案还原 LUT 的磁盘缓存路径（srgb 且 exposure=1 时无需）。"""
        prof = cs.PROFILES.get(self.source_profile)
        if prof is None:
            raise ValueError(f"未知源档案: {self.source_profile}")
        needs = (not prof.is_display) or abs(self.exposure - 1.0) > 1e-6 or self.gamma != "bt709"
        if not needs:
            return None
        key = f"{self.source_profile}_{self.gamma}_e{self.exposure:.3f}_n{self.lut_size}"
        p = CACHE / "profiles" / f"{key}.cube"
        if not p.exists():
            cs.write_cube(cs.profile_lut(self.source_profile, self.lut_size,
                                         self.gamma, self.exposure), p)
        return p


@dataclass
class RenderResult:
    ok: bool
    out: Optional[Path]
    seconds: float
    stderr_tail: str = ""
    cmd: list[str] = field(default_factory=list)
    width: int = 0
    height: int = 0


# ------------------------------------------------------------------ 滤镜链构建

def _file_fragment(p: Path) -> str:
    return f"file='{ff.escape_filter_path(p)}'"


def build_chain(recipe: Recipe) -> tuple[str, str]:
    """返回 (前置滤镜链, 输出端滤镜)。

    前置链是「串在一条流上」的滤镜（scale 之后直接跟），输出端是像素格式。
    强度 < 1 时需要 split/blend，这时改用 filter_video_graph()。
    """
    parts: list[str] = []
    prof_lut = recipe.display_transform_lut()
    if prof_lut is not None:
        parts.append(f"lut3d={_file_fragment(prof_lut)}")
    if recipe.lut_path is not None:
        if not Path(recipe.lut_path).exists():
            raise FileNotFoundError(f"LUT 文件不存在: {recipe.lut_path}")
        parts.append(f"lut3d={_file_fragment(Path(recipe.lut_path))}")
    chain = ",".join(parts) if parts else "null"
    s = max(0.0, min(1.0, recipe.strength))
    if s <= 0.001:
        return "null", "format=yuv420p"
    return chain, "format=yuv420p"


def _grade_filters(recipe: Recipe) -> list[str]:
    """源档案还原 LUT + 创意 LUT（不含强度混合）。"""
    out: list[str] = []
    prof_lut = recipe.display_transform_lut()
    if prof_lut is not None:
        out.append(f"lut3d={_file_fragment(prof_lut)}")
    if recipe.lut_path is not None:
        if not Path(recipe.lut_path).exists():
            raise FileNotFoundError(f"LUT 文件不存在: {recipe.lut_path}")
        out.append(f"lut3d={_file_fragment(Path(recipe.lut_path))}")
    return out


# ------------------------------------------------------------------ 导出格式

PHOTO_FORMATS = {
    "jpg": {"ext": ".jpg", "label": "JPG", "lossy": True,
            "note": "最通用，体积小；微信/网页/冲印都行"},
    "png": {"ext": ".png", "label": "PNG", "lossy": False,
            "note": "无损，适合再编辑；文件较大"},
    "tiff": {"ext": ".tif", "label": "TIFF", "lossy": False,
             "note": "无损，专业印刷/归档"},
    "webp": {"ext": ".webp", "label": "WebP", "lossy": True,
             "note": "压缩率最高，网页用；部分老软件不认"},
}

VIDEO_FORMATS = {
    "mp4": {"ext": ".mp4", "label": "MP4", "codec": "h264",
            "note": "最通用，B站/抖音/手机都能播"},
    "mov": {"ext": ".mov", "label": "MOV", "codec": "h264",
            "note": "同 H.264，Mac/FCP 友好"},
    "prores": {"ext": ".mov", "label": "ProRes", "codec": "prores",
               "note": "剪辑用中间格式，画质高、体积很大"},
    "webm": {"ext": ".webm", "label": "WebM", "codec": "vp9",
             "note": "免版权格式，网页用；编码较慢"},
}


def photo_encoder_args(ext: str, quality: int = 2) -> list[str]:
    """按图片扩展名给出编码参数。quality 1(最好)~31(最差)。"""
    e = ext.lower()
    q = max(1, min(31, int(quality)))
    if e in (".jpg", ".jpeg"):
        return ["-q:v", str(q)]
    if e == ".png":
        return ["-compression_level", "6"]
    if e in (".tif", ".tiff"):
        return ["-compression_algo", "deflate"]
    if e == ".webp":
        # webp 的 -q:v 是 0-100（越大越好），与 jpeg 的 q 值方向相反
        return ["-q:v", str(max(10, min(100, 100 - (q - 1) * 3)))]
    return []


def video_filter_args(recipe: Recipe, scale_prefix: str = "",
                      out_pix_fmt: str = "yuv420p") -> list[str]:
    """构造视频导出的滤镜参数（-vf 或 -filter_complex），保证语法正确。

    强度混合时必须用 filter_complex：split 出两份，一份原样、一份染色，
    再用 blend 按 alpha 合成。之前这里拼错过（把带标签的段拼进 -vf），
    会报 "Cannot find a matching stream for unlabeled input pad lut3d"。
    """
    lead = (scale_prefix.rstrip(",") + ",") if scale_prefix else ""
    adj = recipe.adjust_chain()
    parts = _grade_filters(recipe)
    s = max(0.0, min(1.0, recipe.strength))
    fmt = f"format={out_pix_fmt}"

    def tail() -> str:
        return ("," + adj) if adj else ""

    if not parts or s <= 0.001:
        # 只有精细调整（或什么都不做）
        chain = f"{lead}{adj}," if adj else lead
        return ["-vf", f"{chain}{fmt}"]

    graded = ",".join(parts)
    if s >= 0.999:
        return ["-vf", f"{lead}{graded}{tail()},{fmt}"]
    graph = (f"{lead}format=rgb24,split=2[base][graded];"
             f"[base]null[b];[graded]{graded}[g];"
             f"[b][g]blend=all_mode=normal:all_opacity={s:.4f}{tail()},{fmt}")
    return ["-filter_complex", graph]


def _vf_string(recipe: Recipe, out_ext: str = ".jpg") -> tuple[list[str], str]:
    """返回 (滤镜链参数列表, 滤镜描述)。图片输出按扩展名决定最终像素格式。"""
    # 图片要 RGB 无损（JPEG 用 yuvj420p 全范围；PNG/TIFF 用 rgb24）
    if out_ext.lower() in (".jpg", ".jpeg"):
        out_fmt = "format=yuvj420p"
    elif out_ext.lower() in (".png", ".tif", ".tiff", ".bmp"):
        out_fmt = "format=rgb24"
    else:
        out_fmt = "format=yuv420p"

    luts = _grade_filters(recipe)
    adj = recipe.adjust_chain()
    s = max(0.0, min(1.0, recipe.strength))

    if not luts or s <= 0.001:
        # 没有 LUT（或强度为 0）：只做精细调整
        body = f"{adj}," if adj else ""
        return ["-vf", f"{body}{out_fmt}"], (adj or "null")

    graded = ",".join(luts)
    if s >= 0.999:
        full = f"{graded},{adj}" if adj else graded
        return ["-vf", f"{full},{out_fmt}"], full

    tail = (adj + ",") if adj else ""
    chain = (f"format=rgb24,split=2[base][graded];"
             f"[base]null[b];[graded]{graded}[g];"
             f"[b][g]blend=all_mode=normal:all_opacity={s:.4f},{tail}{out_fmt}")
    return ["-filter_complex", chain], chain


# ------------------------------------------------------------------ 图片

IMAGE_EXT = {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".webp", ".bmp"}


def is_image(p: Path) -> bool:
    return p.suffix.lower() in IMAGE_EXT


def image_size(path: Path) -> tuple[int, int]:
    """读取图片宽高（不解码整图）：用 ffmpeg 的 -i 输出解析。"""
    info = ff.require_ffmpeg()
    code, out, err = ff._run_capture(str(info.path), ["-hide_banner", "-i", str(path)], timeout=20)
    text = out + err
    for m in re.finditer(r"Video:.*?(\d{2,5})x(\d{2,5})", text):
        return int(m.group(1)), int(m.group(2))
    # PNG 直接读头部更可靠
    try:
        data = path.read_bytes()[:32]
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            import struct
            w, h = struct.unpack(">II", data[16:24])
            return int(w), int(h)
    except Exception:
        pass
    return 0, 0


def render_photo(src: Path, out: Path, recipe: Recipe, quality: int = 2) -> RenderResult:
    """单张照片导出。quality: 1(最好)~31(最差)，JPEG 用。"""
    src, out = Path(src), Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    args, chain_desc = _vf_string(recipe, out.suffix)
    enc = photo_encoder_args(out.suffix, quality)
    cmd = ["-y", "-i", str(src), *args, "-frames:v", "1", *enc, str(out)]
    r = ff.run_ffmpeg(cmd)
    w = h = 0
    if r.ok and out.exists():
        w, h = image_size(out)
    return RenderResult(r.ok, out if r.ok else None, r.seconds, r.stderr_tail,
                        r.cmd, w, h)


def render_preview(src: Path, out: Path, recipe: Recipe, max_side: int = 1600) -> RenderResult:
    """预览图：只缩小不放大（小图保持原尺寸），滤镜链与导出**完全相同**。

    一致性保证：这里复用 _vf_string()，所以强度混合、log 还原、LUT 顺序
    与导出走同一条链；唯一差异是可选的前置缩放（只在小图时才加）。
    """
    src, out = Path(src), Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    w, h = image_size(src)
    need_scale = bool(w and h and max(w, h) > max_side)
    args, _ = _vf_string(recipe, out.suffix)
    if need_scale:
        scale = (f"scale='min({max_side},iw)':'min({max_side},ih)':"
                 f"force_original_aspect_ratio=decrease:flags=lanczos")
        if args and args[0] == "-vf":
            args = ["-vf", f"{scale},{args[1]}"]
        else:
            # 复杂链：把缩放加在链路最前面
            args = ["-filter_complex", f"{scale},{args[1]}"]
    cmd = ["-y", "-i", str(src), *args, "-frames:v", "1", "-q:v", "2", str(out)]
    r = ff.run_ffmpeg(cmd)
    ow = oh = 0
    if r.ok and out.exists():
        ow, oh = image_size(out)
    return RenderResult(r.ok, out if r.ok else None, r.seconds, r.stderr_tail, r.cmd, ow, oh)


def grade_only(base: Path, out: Path, recipe: Recipe, max_side: int = 1400) -> RenderResult:
    """在已缩放的底图上跑 LUT + 强度 + 精细调整（预览热路径）。

    与导出使用完全相同的滤镜语义（同一个 Recipe），只是输入已经是预览尺寸，
    所以「看到的」与「导出的」保持一致。
    """
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    w, h = image_size(base)
    scale = ""
    if w and h and max(w, h) > max_side:
        scale = (f"scale='min({max_side},iw)':'min({max_side},ih)':"
                 f"force_original_aspect_ratio=decrease:flags=lanczos,")
    parts = _grade_filters(recipe)
    adj = recipe.adjust_chain()
    s = max(0.0, min(1.0, recipe.strength))
    tail = (adj + ",") if adj else ""

    if not parts or s <= 0.001:
        body = f"{scale}{adj}," if adj else scale
        cmd = ["-y", "-i", str(base), "-vf", f"{body}format=yuvj420p",
               "-frames:v", "1", "-q:v", "3", str(out)]
    elif s < 0.999:
        # 用 rgb24（打包格式）而不是 gbrp（平面格式）做混合：8bit 下快约 2 倍
        grade = ",".join(parts)
        graph = (f"{scale}format=rgb24,split=2[base][graded];"
                 f"[base]null[b];[graded]{grade}[g];"
                 f"[b][g]blend=all_mode=normal:all_opacity={s:.4f},"
                 f"{tail}format=yuvj420p")
        cmd = ["-y", "-i", str(base), "-filter_complex", graph,
               "-frames:v", "1", "-q:v", "3", str(out)]
    else:
        chain = ",".join([x for x in (scale.rstrip(","), ",".join(parts), adj)
                          if x])
        cmd = ["-y", "-i", str(base),
               "-vf", (chain + ",format=yuvj420p") if chain else "format=yuvj420p",
               "-frames:v", "1", "-q:v", "3", str(out)]
    r = ff.run_ffmpeg(cmd)
    ow = oh = 0
    if r.ok and out.exists():
        ow, oh = image_size(out)
    return RenderResult(r.ok, out if r.ok else None, r.seconds, r.stderr_tail, r.cmd, ow, oh)


# ------------------------------------------------------------------ 视频

VIDEO_EXT = {".mp4", ".mov", ".m4v", ".mkv", ".avi", ".mts", ".m2ts", ".webm"}


def is_video(p: Path) -> bool:
    return p.suffix.lower() in VIDEO_EXT


@dataclass
class VideoInfo:
    width: int
    height: int
    fps: float
    duration: float
    has_audio: bool
    vcodec: str = ""

    @property
    def aspect(self) -> float:
        return self.width / self.height if self.height else 0.0


def probe_video(path: Path) -> VideoInfo:
    """解析 ffmpeg -i 的输出拿元数据（无需 ffprobe）。"""
    info = ff.require_ffmpeg()
    code, out, err = ff._run_capture(str(info.path), ["-hide_banner", "-i", str(path)], timeout=30)
    text = out + err
    w = h = 0
    fps = 0.0
    dur = 0.0
    vcodec = ""
    m = re.search(r"Video:\s*(\w+)", text)
    if m:
        vcodec = m.group(1)
    m = re.search(r"Video:.*?(\d{2,5})x(\d{2,5})", text)
    if m:
        w, h = int(m.group(1)), int(m.group(2))
    m = re.search(r"([\d.]+)\s*fps", text)
    if m:
        fps = float(m.group(1))
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+\.\d+)", text)
    if m:
        dur = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    has_audio = "Audio:" in text
    return VideoInfo(w, h, fps, dur, has_audio, vcodec)


def _safe_even(v: int) -> int:
    return v - (v % 2) if v > 2 else v


def clamp_dims(w: int, h: int) -> tuple[int, int, bool]:
    """把尺寸约束到硬件编码器可接受范围，保持宽高比与偶数对齐。"""
    nw, nh = _safe_even(w), _safe_even(h)
    changed = (nw, nh) != (w, h)
    ratio = min(1.0, MAX_HW_W / nw if nw else 1.0, MAX_HW_H / nh if nh else 1.0)
    if ratio < 1.0:
        nw = _safe_even(int(nw * ratio))
        nh = _safe_even(int(nh * ratio))
        changed = True
    if nw < MIN_HW_W or nh < MIN_HW_H:
        scale = max(MIN_HW_W / max(nw, 1), MIN_HW_H / max(nh, 1))
        nw = _safe_even(int(nw * scale) + 2)
        nh = _safe_even(int(nh * scale) + 2)
        changed = True
    return nw, nh, changed


@dataclass
class VideoExport:
    out: Path
    crf_quality: str = "高"      # 高/中/低
    audio: bool = True
    speed_first: bool = False    # True=硬件编码(快)；False=libx264(画质优先)
    container: str = "mp4"       # mp4 / mov / prores / webm
    timeout: float = 6 * 3600


def render_video(src: Path, out: Path, recipe: Recipe, opts: VideoExport | None = None,
                 on_progress: Optional[Callable[[float, float], None]] = None) -> RenderResult:
    """视频导出：滤镜链 + 编码，支持 MP4 / MOV / ProRes / WebM 四种产物。"""
    src, out = Path(src), Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    info = probe_video(src)
    info_obj = ff.require_ffmpeg()
    container = (opts.container if opts else "mp4") or "mp4"
    spec = VIDEO_FORMATS.get(container, VIDEO_FORMATS["mp4"])
    codec_kind = spec["codec"]
    q = (opts.crf_quality if opts else "高")

    # 像素格式与编码器选择（按容器区分）
    out_pix = "yuv422p10le" if codec_kind == "prores" else "yuv420p"
    if codec_kind == "prores":
        venc = "prores_ks"
        venc_args = ["-profile:v", "3", "-vendor", "apl0"]     # 422 HQ
    elif codec_kind == "vp9":
        venc = "libvpx-vp9"
        crf = {"高": "28", "中": "33", "低": "38"}.get(q, "33")
        venc_args = ["-crf", crf, "-b:v", "0", "-row-mt", "1", "-cpu-used", "2"]
    else:
        venc, eargs = info_obj.video_encoder("speed" if (opts and opts.speed_first) else "quality")
        quality_map = {"高": ["-b:v", "28M", "-maxrate", "40M", "-bufsize", "40M"],
                       "中": ["-b:v", "16M", "-maxrate", "24M", "-bufsize", "24M"],
                       "低": ["-b:v", "8M", "-maxrate", "12M", "-bufsize", "12M"]}
        if venc == "h264_amf":
            venc_args = ["-quality", "quality", *quality_map.get(q, quality_map["高"])]
        elif venc == "libx264":
            crf = {"高": "18", "中": "21", "低": "25"}.get(q, "18")
            venc_args = ["-preset", "medium", "-crf", crf]
        else:
            venc_args = eargs

    # ProRes 能上 4K+，其余仍按 H.264 的安全尺寸夹紧
    if codec_kind == "prores":
        w, h = _safe_even(info.width or 1920), _safe_even(info.height or 1080)
        changed = (w, h) != (info.width, info.height)
    else:
        w, h, changed = clamp_dims(info.width or 1920, info.height or 1080)
    scale_prefix = f"scale={w}:{h}:flags=lanczos" if changed else ""
    args = video_filter_args(recipe, scale_prefix, out_pix_fmt=out_pix)

    cmd = ["-y", "-i", str(src), *args, "-c:v", venc, *venc_args,
           "-pix_fmt", out_pix, "-colorspace", "bt709",
           "-color_primaries", "bt709", "-color_trc", "bt709"]
    if opts and opts.audio and info.has_audio:
        if codec_kind == "prores":
            cmd += ["-c:a", "pcm_s16le"]
        elif codec_kind == "vp9":
            cmd += ["-c:a", "libopus", "-b:a", "160k"]
        else:
            cmd += ["-c:a", "aac", "-b:a", "192k"]
    else:
        cmd += ["-an"]
    if container in ("mp4", "mov"):
        cmd += ["-movflags", "+faststart"]
    cmd += [str(out)]
    r = ff.run_ffmpeg(cmd, timeout=opts.timeout if opts else 6 * 3600,
                      on_progress=(lambda t: on_progress(t, info.duration)) if on_progress else None)
    return RenderResult(r.ok, out if r.ok else None, r.seconds, r.stderr_tail,
                        r.cmd, w, h)


def render_video_preview(src: Path, out: Path, recipe: Recipe,
                         seconds: float = 4.0, start: float = 0.0,
                         max_side: int = 1280) -> RenderResult:
    """生成一段短预览视频（带滤镜），用于「动起来看效果」。"""
    src, out = Path(src), Path(out)
    info = probe_video(src)
    if info.duration and start >= info.duration - 0.5:
        start = max(0.0, info.duration - seconds)
    w, h, _ = clamp_dims(info.width or 1920, info.height or 1080)
    scale = max(1, math.ceil(w / max_side), math.ceil(h / max_side))
    pw, ph = _safe_even(w // scale), _safe_even(h // scale)
    args = video_filter_args(recipe, f"scale={pw}:{ph}:flags=bicubic")
    info_obj = ff.require_ffmpeg()
    enc, eargs = info_obj.video_encoder()
    cmd = ["-y", "-ss", f"{start:.3f}", "-t", f"{seconds:.3f}", "-i", str(src),
           *args, "-c:v", enc]
    # 预览片只求快：veryfast + crf23，720p 下画质足够看清色彩
    cmd += (["-quality", "speed", "-b:v", "6M"] if enc == "h264_amf"
            else ["-preset", "veryfast", "-crf", "23"])
    cmd += ["-pix_fmt", "yuv420p", "-an", "-movflags", "+faststart", str(out)]
    r = ff.run_ffmpeg(cmd)
    return RenderResult(r.ok, out if r.ok else None, r.seconds, r.stderr_tail,
                        r.cmd, pw, ph)


def render_video_preview_pair(src: Path, out_graded: Path, out_orig: Path,
                              recipe: Recipe, seconds: float = 4.0,
                              start: float = 0.0,
                              max_side: int = 1280) -> bool:
    """一次解码同时产出「效果」和「原图」两段代理视频（动效对比用）。

    4K 素材解码是大头，两段分开跑要解码两遍（约 24s），
    合并成一遍 split 出两路约 13s。

    仅在「整段套用（strength=1）+ 有 LUT」时可用；其余情况返回 False，
    由调用方退回两段式生成（结果一样，只是慢些）。
    """
    src = Path(src)
    parts = _grade_filters(recipe)
    s = max(0.0, min(1.0, recipe.strength))
    adj = recipe.adjust_chain()
    if not parts or s < 0.999:
        return False
    info = probe_video(src)
    if info.duration and start >= info.duration - 0.5:
        start = max(0.0, info.duration - seconds)
    w, h, _ = clamp_dims(info.width or 1920, info.height or 1080)
    scale = max(1, math.ceil(w / max_side), math.ceil(h / max_side))
    pw, ph = _safe_even(w // scale), _safe_even(h // scale)

    gchain = ",".join(parts + ([adj] if adj else []))
    graph = (f"[0:v]scale={pw}:{ph}:flags=bicubic[s];"
             f"[s]split=2[orig][gr];[gr]{gchain}[g]")
    enc = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
           "-pix_fmt", "yuv420p", "-an", "-movflags", "+faststart"]
    out_graded.parent.mkdir(parents=True, exist_ok=True)
    out_orig.parent.mkdir(parents=True, exist_ok=True)
    cmd = ["-y", "-ss", f"{start:.3f}", "-t", f"{seconds:.3f}", "-i", str(src),
           "-filter_complex", graph,
           "-map", "[g]", *enc, str(out_graded),
           "-map", "[orig]", *enc, str(out_orig)]
    r = ff.run_ffmpeg(cmd)
    ok = r.ok and out_graded.exists() and out_orig.exists() \
        and out_graded.stat().st_size > 1000 and out_orig.stat().st_size > 1000
    if not ok and r.stderr_tail:
        # 失败就把半成品删掉，让调用方走两段式
        for p in (out_graded, out_orig):
            try:
                p.unlink()
            except Exception:
                pass
    return ok


def grab_frame(src: Path, out: Path, at: float = 0.0, max_side: int = 1600) -> RenderResult:
    """从视频抓一帧（不做色处理），用于「选参考帧」。"""
    src, out = Path(src), Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    cmd = ["-y", "-ss", f"{max(0.0, at):.3f}", "-i", str(src), "-frames:v", "1",
           "-vf", f"scale='min({max_side},iw)':'min({max_side},ih)':force_original_aspect_ratio=decrease",
           "-q:v", "3", str(out)]
    r = ff.run_ffmpeg(cmd)
    return RenderResult(r.ok, out if r.ok else None, r.seconds, r.stderr_tail, r.cmd)
