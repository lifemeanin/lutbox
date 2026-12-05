# -*- coding: utf-8 -*-
"""LUT 库管理：导入、扫描、内置风格生成、元数据与缩略图。

目录结构
--------
    lutbox-data/
      luts/              用户导入的 .cube（复制一份，避免原文件被移动）
      luts/lutbox/       程序生成的内置风格
      recipes/           配方（源档案 + LUT + 强度），JSON
      previews/          缩略图缓存
      library.json       索引（可随时重建）
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Iterable, Optional

from . import colorscience as cs

# 色卡底图的生成锁（见 _ensure_swatch）
_SWATCH_LOCK = threading.Lock()

APP_ROOT = Path(__file__).resolve().parent.parent.parent
DATA_DIR = APP_ROOT / "lutbox-data"
LUTS_DIR = DATA_DIR / "luts"
BUILTIN_DIR = LUTS_DIR / "lutbox"
PREVIEW_DIR = DATA_DIR / "previews"
RECIPE_DIR = DATA_DIR / "recipes"
INDEX_FILE = DATA_DIR / "library.json"

LUT_EXTS = {".cube", ".3dl", ".dat", ".m3d", ".csp"}


def ensure_dirs():
    for d in (LUTS_DIR, BUILTIN_DIR, PREVIEW_DIR, RECIPE_DIR):
        d.mkdir(parents=True, exist_ok=True)


# ------------------------------------------------------------------ 内置风格

@dataclass(frozen=True)
class StyleSpec:
    key: str
    name: str
    group: str
    desc: str
    # 色彩参数（全部可解释，便于用户理解和调整）
    contrast: float = 1.0        # S 曲线强度（>1 增强）
    saturation: float = 1.0      # 色彩饱和度乘数
    lift: float = 0.0            # 阴影抬起（0-1）
    gamma_r: float = 1.0
    gamma_g: float = 1.0
    gamma_b: float = 1.0
    gain_r: float = 1.0
    gain_g: float = 1.0
    gain_b: float = 1.0
    hue_tilt: float = 0.0        # 暖(+)冷(-)偏移：R 加 B 减
    media: str = "both"          # both / photo / video（运动相机风格仅视频）


# 命名原则：按各厂商**官方叫法**命名（索尼创意外观 / 富士胶片模拟 /
# 佳能照片风格 / 尼康优化校准 / 徕卡 / 理光影像控制），参数是我们自己按
# 该风格的公开特征（对比、饱和、色相倾向）拟合的「近似」，不是原厂 LUT。
BUILTIN_STYLES: list[StyleSpec] = [
    # ---------------- 索尼 创意外观（a6400 机内自带的那套） ----------------
    StyleSpec("sony_st", "标准 ST", "索尼 创意外观",
              "机内默认，通用均衡", contrast=1.02, saturation=1.02),
    StyleSpec("sony_vv", "生动 VV", "索尼 创意外观",
              "高饱和高对比，风景/色彩鲜明", contrast=1.14, saturation=1.26),
    StyleSpec("sony_ne", "中性 NE", "索尼 创意外观",
              "低饱和低对比，给后期留空间", contrast=0.93, saturation=0.94),
    StyleSpec("sony_fl", "清澈 FL", "索尼 创意外观",
              "通透、天空更蓝，风光常用", contrast=1.06, saturation=1.08,
              gamma_b=0.99, gain_b=1.02),
    StyleSpec("sony_in", "深色 IN", "索尼 创意外观",
              "压暗中间调，适合质感与静物", contrast=1.16, saturation=0.84,
              lift=-0.012),
    StyleSpec("sony_sh", "轻快 SH", "索尼 创意外观",
              "提亮阴影、清透，日常与旅行", contrast=0.94, saturation=1.12,
              lift=0.045),
    StyleSpec("sony_pt", "人像 PT", "索尼 创意外观",
              "肤色柔和、对比略降", contrast=0.97, saturation=1.0,
              gamma_r=1.02, gain_r=1.02),
    StyleSpec("sony_ld", "风景 LD", "索尼 创意外观",
              "蓝绿更浓、对比增强", contrast=1.10, saturation=1.22,
              gain_g=1.02, gain_b=1.02),
    StyleSpec("sony_su", "日落 SU", "索尼 创意外观",
              "强化橙红，黄昏与逆光", contrast=1.06, saturation=1.14,
              gain_r=1.08, gain_b=0.92, hue_tilt=0.02),
    StyleSpec("sony_nt", "夜景 NT", "索尼 创意外观",
              "压暗阴影、保留灯光色彩", contrast=1.12, saturation=1.05,
              lift=-0.015, gamma_b=0.96),
    StyleSpec("sony_au", "红叶 AU", "索尼 创意外观",
              "红黄更饱满，秋景专用", contrast=1.08, saturation=1.30,
              gain_r=1.04, gamma_g=0.99),
    StyleSpec("sony_bw", "黑白 BW", "索尼 创意外观",
              "高对比黑白", contrast=1.14, saturation=0.0),
    StyleSpec("sony_se", "棕褐色 SE", "索尼 创意外观",
              "经典褐色调", contrast=0.97, saturation=0.0,
              gain_r=1.12, gain_g=1.0, gain_b=0.86),

    # ---------------- 富士 胶片模拟 ----------------
    StyleSpec("fuji_provia", "Provia / 标准", "富士 胶片模拟",
              "中性准确，默认档", contrast=1.05, saturation=1.08),
    StyleSpec("fuji_velvia", "Velvia / 鲜艳", "富士 胶片模拟",
              "高饱和高对比，风光利器", contrast=1.18, saturation=1.36,
              gamma_g=0.99, gain_b=1.02),
    StyleSpec("fuji_astia", "Astia / 柔和", "富士 胶片模拟",
              "肤色通透，柔和对比", contrast=0.97, saturation=1.07,
              gamma_g=1.01, gain_r=1.01),
    StyleSpec("fuji_classic_chrome", "Classic Chrome", "富士 胶片模拟",
              "低饱和、青蓝偏冷，纪实感", contrast=1.05, saturation=0.72,
              gamma_r=0.98, gain_b=1.03, hue_tilt=-0.012),
    StyleSpec("fuji_classic_neg", "Classic Neg.", "富士 胶片模拟",
              "高对比 + 暖高光 + 冷阴影，街头感", contrast=1.14, saturation=0.86,
              hue_tilt=0.015, gamma_b=0.97, gain_r=1.04),
    StyleSpec("fuji_pro_neg_hi", "Pro Neg. Hi", "富士 胶片模拟",
              "专业负片，对比稍高、肤色自然", contrast=1.08, saturation=0.94,
              gamma_r=1.01),
    StyleSpec("fuji_pro_neg_std", "Pro Neg. Std", "富士 胶片模拟",
              "专业负片标准档，平缓", contrast=0.94, saturation=0.9,
              lift=0.015),
    StyleSpec("fuji_eterna", "Eterna / 电影", "富士 胶片模拟",
              "极低饱和、柔和，电影感", contrast=0.9, saturation=0.62,
              lift=0.02, gamma_b=0.99),
    StyleSpec("fuji_acros", "Acros", "富士 胶片模拟",
              "细腻黑白，层次丰富", contrast=1.06, saturation=0.0),
    StyleSpec("fuji_mono", "Monochrome", "富士 胶片模拟",
              "标准黑白，对比适中", contrast=1.0, saturation=0.0),

    # ---------------- 佳能 照片风格 ----------------
    StyleSpec("canon_standard", "标准", "佳能 照片风格",
              "锐度与色彩均衡，默认档", contrast=1.04, saturation=1.06),
    StyleSpec("canon_portrait", "人像", "佳能 照片风格",
              "肤色红润通透，柔和", contrast=0.97, saturation=1.03,
              gamma_r=1.02, gain_r=1.025, hue_tilt=0.008),
    StyleSpec("canon_landscape", "风光", "佳能 照片风格",
              "蓝绿鲜明、对比增强", contrast=1.11, saturation=1.2,
              gain_b=1.03, gain_g=1.01),
    StyleSpec("canon_neutral", "中性", "佳能 照片风格",
              "不做额外增强，留给后期", contrast=0.96, saturation=0.95),
    StyleSpec("canon_faithful", "可靠设置", "佳能 照片风格",
              "在白炽灯下贴近实物颜色", contrast=1.0, saturation=1.0,
              hue_tilt=-0.01),
    StyleSpec("canon_mono", "单色", "佳能 照片风格",
              "标准黑白", contrast=1.02, saturation=0.0),

    # ---------------- 尼康 优化校准 ----------------
    StyleSpec("nikon_standard", "标准", "尼康 优化校准",
              "通用均衡，默认档", contrast=1.03, saturation=1.03),
    StyleSpec("nikon_natural", "自然", "尼康 优化校准",
              "低饱和低对比", contrast=0.95, saturation=0.92),
    StyleSpec("nikon_vivid", "鲜艳", "尼康 优化校准",
              "高饱和，适合自然风光", contrast=1.12, saturation=1.28),
    StyleSpec("nikon_portrait", "人像", "尼康 优化校准",
              "肤色自然、对比柔和", contrast=0.98, saturation=1.0,
              gamma_r=1.015, gain_r=1.015),
    StyleSpec("nikon_landscape", "风景", "尼康 优化校准",
              "绿蓝增强、对比提升", contrast=1.10, saturation=1.18,
              gain_g=1.02),
    StyleSpec("nikon_flat", "平面", "尼康 优化校准",
              "极平曲线，最大后期空间", contrast=0.72, saturation=0.8,
              lift=0.06),

    # ---------------- 徕卡 ----------------
    StyleSpec("leica_standard", "标准", "徕卡",
              "浓郁但克制，德味基础", contrast=1.06, saturation=1.06,
              gamma_r=1.01),
    StyleSpec("leica_vivid", "鲜艳", "徕卡",
              "色彩更浓、暗部更实", contrast=1.13, saturation=1.22,
              lift=-0.008),
    StyleSpec("leica_bw", "黑白", "徕卡",
              "厚重黑白，中间调扎实", contrast=1.16, saturation=0.0),

    # ---------------- 理光 影像控制 ----------------
    StyleSpec("ricoh_standard", "标准", "理光 影像控制",
              "清晰锐利，默认档", contrast=1.06, saturation=1.04),
    StyleSpec("ricoh_vivid", "鲜艳", "理光 影像控制",
              "色彩饱和度高", contrast=1.1, saturation=1.24),
    StyleSpec("ricoh_positive", "正片", "理光 影像控制",
              "高对比、高饱和，正片反转片感", contrast=1.16, saturation=1.3),
    StyleSpec("ricoh_bleach", "留银", "理光 影像控制",
              "去饱和 + 高对比，冷硬质感", contrast=1.26, saturation=0.55,
              lift=0.01),

    # ---------------- 电影风格 ----------------
    StyleSpec("cine_teal_orange", "电影青橙", "电影风格",
              "阴影压青、高光偏橙，商业片常用", contrast=1.12, saturation=1.06,
              lift=0.015, hue_tilt=0.02, gamma_b=0.97, gain_r=1.05, gain_b=0.96),
    StyleSpec("cine_bleach", "漂白旁路", "电影风格",
              "去饱和 + 高对比，战争/纪实感", contrast=1.28, saturation=0.5,
              lift=0.012),
    StyleSpec("cine_warm_night", "暖调夜景", "电影风格",
              "暖色高光、压暗阴影，适合夜景灯光", contrast=1.10, saturation=1.0,
              lift=-0.01, gamma_b=0.95, gain_r=1.06),

    # ---------------- 运动相机（仅视频） ----------------
    # 这些是给运动相机（GoPro / DJI / Insta360）平面或 LOG 素材用的风格，
    # 视频里套才有意义，照片场景下界面会禁用。
    StyleSpec("gopro_standard", "GoPro 标准", "运动相机 · 仅视频",
              "矫正 Protune 平面感，对比与饱和回归正常", contrast=1.12,
              saturation=1.16, lift=0.01, media="video"),
    StyleSpec("gopro_vivid", "GoPro 鲜艳", "运动相机 · 仅视频",
              "强化饱和度与冲击力，适合运动/户外", contrast=1.18, saturation=1.34,
              media="video"),
    StyleSpec("gopro_flat", "GoPro 平坦", "运动相机 · 仅视频",
              "保留平坦曲线，方便再套其它风格", contrast=0.86, saturation=0.95,
              lift=0.03, media="video"),
    StyleSpec("dji_standard", "DJI 标准", "运动相机 · 仅视频",
              "干净通透，天空偏青蓝", contrast=1.08, saturation=1.1,
              gamma_b=0.99, gain_b=1.02, media="video"),
    StyleSpec("dji_vivid", "DJI 鲜艳", "运动相机 · 仅视频",
              "航拍风格，色彩饱满", contrast=1.14, saturation=1.3,
              gain_g=1.02, media="video"),
    StyleSpec("insta360_standard", "Insta360 标准", "运动相机 · 仅视频",
              "平实自然，暗部略抬", contrast=1.04, saturation=1.06,
              lift=0.02, media="video"),
    StyleSpec("insta360_vivid", "Insta360 鲜艳", "运动相机 · 仅视频",
              "高饱和、明亮，适合分享平台", contrast=1.1, saturation=1.3,
              lift=0.025, media="video"),
]


def _sigmoid_contrast(x: float, amount: float, pivot: float = 0.45) -> float:
    """围绕 pivot 的柔和 S 曲线（对比增强/减弱）。

    用「亮度侧独立幂函数」实现：低于 pivot 的用 x^g，高于 pivot 的用镜像。
    g>1 压暗阴影/提亮高光 => 增大对比；g<1 相反。端点 0/1 固定不动，
    曲线单调、无硬拐点，适合做成 LUT。
    """
    if abs(amount - 1.0) < 1e-6:
        return x
    x = max(0.0, min(1.0, x))
    # amount 1.0~1.6 对应 gamma 1.0~2.2；0.6~1.0 对应 gamma 0.45~1.0
    if amount > 1.0:
        g = 1.0 + (min(amount, 2.0) - 1.0) * 1.8
    else:
        g = max(0.35, 1.0 - (1.0 - max(amount, 0.4)) * 1.4)
    if x < pivot:
        return pivot * ((x / pivot) ** g)
    inv = (1.0 - x) / (1.0 - pivot)
    return 1.0 - (1.0 - pivot) * (inv ** g)


def _luma(r: float, g: float, b: float) -> float:
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def style_function(spec: StyleSpec):
    """把 StyleSpec 变成 (r,g,b)->(r,g,b) 的纯函数。"""
    def fn(r: float, g: float, b: float):
        # 1) 通道 gamma / gain（决定冷暖与通道平衡）
        r = (r ** spec.gamma_r) * spec.gain_r
        g = (g ** spec.gamma_g) * spec.gain_g
        b = (b ** spec.gamma_b) * spec.gain_b
        # 2) 色相倾向（暖冷偏移：R 加、B 减 或反之）
        if abs(spec.hue_tilt) > 1e-6:
            t = spec.hue_tilt
            r = r + t * (1 - r)
            b = b - t * (1 - b)
        # 3) 饱和度
        if abs(spec.saturation - 1.0) > 1e-6:
            y = _luma(r, g, b)
            r = y + (r - y) * spec.saturation
            g = y + (g - y) * spec.saturation
            b = y + (b - y) * spec.saturation
        # 4) 对比 S 曲线
        if abs(spec.contrast - 1.0) > 1e-6:
            r = _sigmoid_contrast(r, spec.contrast)
            g = _sigmoid_contrast(g, spec.contrast)
            b = _sigmoid_contrast(b, spec.contrast)
        # 5) 阴影抬起（lift）
        if abs(spec.lift) > 1e-6:
            r = r * (1 - spec.lift) + spec.lift * 0.9
            g = g * (1 - spec.lift) + spec.lift * 0.9
            b = b * (1 - spec.lift) + spec.lift * 0.9
        return (max(0.0, min(1.0, r)), max(0.0, min(1.0, g)), max(0.0, min(1.0, b)))
    return fn


def ensure_builtin_luts(size: int = 33, out_dir: Optional[Path] = None) -> dict[str, Path]:
    """生成/更新内置风格 LUT 文件（已存在且尺寸一致则跳过）。

    out_dir 默认是全局 BUILTIN_DIR；测试可传入临时目录，避免污染真实库。
    """
    target = Path(out_dir) if out_dir else BUILTIN_DIR
    target.mkdir(parents=True, exist_ok=True)
    if out_dir is None:
        ensure_dirs()
    out: dict[str, Path] = {}
    wanted = {s.key for s in BUILTIN_STYLES}
    # 清掉已经不在清单里的旧内置 LUT（比如换了命名方案后的残留）
    for old in target.glob("*.cube"):
        if old.stem not in wanted:
            try:
                old.unlink()
            except Exception:
                pass
    for spec in BUILTIN_STYLES:
        p = target / f"{spec.key}.cube"
        out[spec.key] = p
        if p.exists():
            try:
                head = p.read_text(encoding="ascii", errors="replace")[:200]
                if f"LUT_3D_SIZE {size}" in head:
                    continue
            except Exception:
                pass
        cs.write_cube(cs.build_lut(size, style_function(spec), spec.name), p)
    return out


# ------------------------------------------------------------------ 索引

@dataclass
class LutEntry:
    id: str
    name: str
    path: str
    size: int = 0
    group: str = "用户导入"
    desc: str = ""
    builtin: bool = False
    added: float = 0.0
    media: str = "both"          # both / photo / video

    @property
    def file(self) -> Path:
        return Path(self.path)


def _hash_name(p: Path) -> str:
    """条目 id：由「父目录名 + 文件名」决定。

    不含文件大小——这样 LUT 内容重新生成时 id 保持不变（界面上的选中状态、
    收藏等引用不会失效）；缓存失效改由 URL 里的 mtime 令牌负责。
    """
    h = hashlib.sha1()
    h.update(f"{p.parent.name}/{p.name}".encode("utf-8"))
    return h.hexdigest()[:12]


def _builtin_key(p: Path) -> str:
    return p.stem


def _read_cube_meta(p: Path) -> tuple[int, str]:
    """只读文件头拿尺寸和标题，避免整份解析。"""
    size = 0
    title = p.stem
    try:
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            for _ in range(40):
                line = f.readline()
                if not line:
                    break
                up = line.strip().upper()
                if up.startswith("LUT_3D_SIZE") or up.startswith("LUT_1D_SIZE"):
                    try:
                        size = int(line.split()[1])
                    except Exception:
                        pass
                elif up.startswith("TITLE"):
                    parts = line.strip().split(None, 1)
                    if len(parts) > 1:
                        title = parts[1].strip().strip('"')
                if size:
                    break
    except Exception:
        pass
    return size, title


class LutLibrary:
    def __init__(self, root: Optional[Path] = None):
        self.root = Path(root) if root else DATA_DIR
        self.luts_dir = self.root / "luts"
        self.builtin_dir = self.luts_dir / "lutbox"
        self.index_file = self.root / "library.json"
        self._entries: dict[str, LutEntry] = {}
        self._builtin_meta = {s.key: s for s in BUILTIN_STYLES}

    # -- 生命周期
    def load(self, builtin_size: int = 33) -> "LutLibrary":
        for d in (self.luts_dir, self.builtin_dir,
                  self.root / "previews", self.root / "recipes"):
            d.mkdir(parents=True, exist_ok=True)
        ensure_builtin_luts(builtin_size, out_dir=self.builtin_dir)
        if self.index_file.exists():
            try:
                raw = json.loads(self.index_file.read_text(encoding="utf-8"))
                for item in raw.get("luts", []):
                    e = LutEntry(**item)
                    if Path(e.path).exists():
                        self._entries[e.id] = e
            except Exception:
                self._entries.clear()
        self.rescan()
        return self

    def save(self) -> None:
        self.index_file.write_text(json.dumps(
            {"version": 1, "saved": time.time(),
             "luts": [asdict(e) for e in self.sorted_entries()]},
            ensure_ascii=False, indent=2), encoding="utf-8")

    def rescan(self) -> int:
        """扫描目录，补进索引里还没有的文件。"""
        found = 0
        for p in sorted(self.luts_dir.rglob("*")):
            if not p.is_file() or p.suffix.lower() not in LUT_EXTS:
                continue
            eid = _hash_name(p)
            if eid in self._entries:
                continue
            size, title = _read_cube_meta(p)
            builtin = p.parent == self.builtin_dir
            spec = self._builtin_meta.get(p.stem) if builtin else None
            name = spec.name if spec else title
            group = spec.group if spec else "用户导入"
            desc = spec.desc if spec else f"{size}³ LUT · {p.name}"
            self._entries[eid] = LutEntry(
                id=eid, name=name, path=str(p), size=size, group=group,
                desc=desc, builtin=builtin,
                media=(spec.media if spec else "both"),
                added=p.stat().st_mtime if not builtin else 0.0)
            found += 1
        if found:
            self.save()
        return found

    # -- 查询
    def sorted_entries(self) -> list[LutEntry]:
        order = {s.key: i for i, s in enumerate(BUILTIN_STYLES)}
        def key(e: LutEntry):
            if e.builtin:
                return (0, order.get(Path(e.path).stem, 99), e.name)
            return (1, -e.added, e.name)
        return sorted(self._entries.values(), key=key)

    def get(self, lut_id: str) -> Optional[LutEntry]:
        return self._entries.get(lut_id)

    def groups(self) -> list[str]:
        seen = []
        for e in self.sorted_entries():
            if e.group not in seen:
                seen.append(e.group)
        return seen

    # -- 导入
    def import_file(self, src: Path, copy: bool = True) -> LutEntry:
        src = Path(src)
        if not src.is_file():
            raise FileNotFoundError(f"文件不存在: {src}")
        if src.suffix.lower() not in LUT_EXTS:
            raise ValueError(f"不支持的 LUT 格式: {src.suffix}")
        self.luts_dir.mkdir(parents=True, exist_ok=True)
        dest = src
        if copy:
            dest = self.luts_dir / src.name
            n = 1
            while dest.exists() and dest.resolve() != src.resolve():
                dest = self.luts_dir / f"{src.stem}_{n}{src.suffix}"
                n += 1
            if dest.resolve() != src.resolve():
                shutil.copy2(src, dest)
        # 校验能解析
        lut = cs.load_cube(dest)
        eid = _hash_name(dest)
        self._entries[eid] = LutEntry(
            id=eid, name=lut.title or dest.stem, path=str(dest), size=lut.size,
            group="用户导入", desc=f"{lut.size}³ LUT · {dest.name}",
            builtin=False, added=time.time())
        self.save()
        return self._entries[eid]

    def import_folder(self, folder: Path, limit: int = 500) -> list[LutEntry]:
        out = []
        folder = Path(folder)
        for p in sorted(folder.rglob("*"))[:limit]:
            if p.is_file() and p.suffix.lower() in LUT_EXTS:
                try:
                    out.append(self.import_file(p))
                except Exception:
                    continue
        return out

    def delete(self, lut_id: str, delete_file: bool = False) -> bool:
        e = self._entries.pop(lut_id, None)
        if not e:
            return False
        if delete_file and not e.builtin:
            try:
                Path(e.path).unlink()
            except Exception:
                pass
        self.save()
        return True


# ------------------------------------------------------------------ 缩略图

def _hsv_to_rgb(h: float, s: float, v: float) -> tuple[float, float, float]:
    """HSV -> RGB（0-1）。只用于生成色卡，避免引入额外依赖。"""
    h = h % 1.0
    i = int(h * 6)
    f = h * 6 - i
    p = v * (1 - s)
    q = v * (1 - f * s)
    t = v * (1 - (1 - f) * s)
    r, g, b = [(v, t, p), (q, v, p), (p, v, t),
               (p, q, v), (t, p, v), (v, p, q)][i % 6]
    return r, g, b


def _build_swatch(w: int = 240, h: int = 180) -> bytes:
    """生成用于 LUT 预览的「色卡底图」。

    设计考虑（要在 44×33 这种小尺寸下好看且能区分）：
      * 上 55%：**平滑亮度斜坡**，纵向带轻微冷暖分离
        -> 一眼看出对比曲线与整体色偏（暖/冷）
      * 下 45%：**平滑色相带**（彩虹渐变，中低饱和）
        -> 一眼看出饱和度与色相变化；黑白 LUT 会让这条带直接变灰，
           低饱和 LUT 会变淡，鲜艳 LUT 会明显更艳
      * 全部是连续渐变，没有彩色小方块，缩小后不会糊成噪点
    """
    px = bytearray()
    split = int(h * 0.55)
    for y in range(h):
        if y < split:
            v = y / max(1, split - 1)          # 0=顶 1=底
            tint = (v - 0.5) * 2.0             # -1 冷 .. +1 暖
            for x in range(w):
                L = x / max(1, w - 1)
                base = L * L * (3 - 2 * L)     # 轻 S 形，层次更清楚
                r = base * (1.0 + 0.16 * tint)
                g = base * (1.0 - 0.015 * abs(tint))
                b = base * (1.0 - 0.16 * tint)
                if tint < 0:
                    r *= (1.0 + 0.05 * tint)
                px += bytes((
                    max(0, min(255, round(r * 255))),
                    max(0, min(255, round(g * 255))),
                    max(0, min(255, round(b * 255))),
                ))
        else:
            # 色相带：中间略亮、两端略暗，看起来像一条柔和的胶片
            yy = (y - split) / max(1, h - split - 1)
            shade = 0.78 + 0.22 * (1.0 - abs(yy - 0.5) * 2)   # 0.78~1.0
            for x in range(w):
                hue = x / max(1, w - 1)
                r, g, b = _hsv_to_rgb(hue, 0.62, shade)
                px += bytes((
                    max(0, min(255, round(r * 255))),
                    max(0, min(255, round(g * 255))),
                    max(0, min(255, round(b * 255))),
                ))
    return bytes(px)


def _ensure_swatch() -> Path:
    """确保色卡底图存在（线程安全）。

    界面会并发请求十几个缩略图，如果多个线程同时写这个 PPM，
    其中一个可能读到写了一半的文件导致渲染失败（表现为 500）。
    这里用锁 + 临时文件原子替换。
    """
    src = PREVIEW_DIR / "_swatch_v3.ppm"
    if src.exists() and src.stat().st_size > 1000:
        return src
    with _SWATCH_LOCK:
        if src.exists() and src.stat().st_size > 1000:
            return src
        from . import mediaio as mio
        PREVIEW_DIR.mkdir(parents=True, exist_ok=True)
        w, h = 240, 180
        tmp = PREVIEW_DIR / "_swatch_v3.tmp.ppm"
        mio.write_ppm(tmp, w, h, _build_swatch(w, h))
        tmp.replace(src)
    return src


def make_lut_preview(lut_path: Path, out: Path, size: int = 256) -> Optional[Path]:
    """用内置渐变色卡生成 LUT 缩略图（不需要用户素材）。"""
    from . import pipeline as pl

    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        src = _ensure_swatch()
    except Exception:
        return None
    recipe = pl.Recipe(source_profile="srgb", lut_path=lut_path, strength=1.0)
    r = pl.render_photo(src, out, recipe, quality=2)
    return out if r.ok else None


def preview_path_for(entry: LutEntry) -> Path:
    return PREVIEW_DIR / f"{entry.id}.jpg"
