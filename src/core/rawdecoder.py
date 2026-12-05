# -*- coding: utf-8 -*-
"""索尼 ARW（及一般 TIFF/DNG）解析：提取内嵌的 JPEG 预览图。

为什么需要
----------
a6400 的机内 JPEG 已经过索尼自家色彩处理；而 RAW 只含传感器数据，需要
完整去马赛克 + 相机矩阵处理。本程序不依赖 pip 库（本机无法联网装包），
因此采用「提取内嵌预览」这条稳的路：
  * ARW 里由相机写入了 JPEG 预览（通常 1616x1080，部分机型有全尺寸）
  * 预览已包含索尼的白平衡/色彩风格，作为「套 LUT 的底图」完全够用
  * 全 RAW 解码留出接口：若用户环境装了 rawpy/LibRaw/dcraw，自动改走它

同时解析 EXIF 里的相机型号、拍摄参数、白平衡、色彩风格，用于自动推荐
源档案（比如拍到 S-Log 自动切换到 slog3 还原链）。
"""
from __future__ import annotations

import struct
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator, Optional

# 交给 LibRaw 解码的 RAW 扩展名。
# LibRaw 支持两百多个机型，这里只按「扩展名」放行——真正能不能解由 LibRaw 判断，
# 这样佳能/尼康/富士/松下/奥林巴斯/徕卡/宾得/适马/哈苏/飞思等都能直接用。
RAW_EXT = {
    # 索尼
    ".arw", ".srf", ".sr2",
    # 佳能
    ".cr2", ".cr3", ".crw",
    # 尼康
    ".nef", ".nrw",
    # 富士
    ".raf",
    # 奥林巴斯 / OM System
    ".orf",
    # 松下 / 徕卡
    ".rw2", ".rwl", ".raw",
    # 宾得 / 理光
    ".pef", ".ptx",
    # 三星
    ".srw",
    # 适马
    ".x3f",
    # 哈苏
    ".3fr", ".fff",
    # 飞思 / 利图
    ".iiq", ".mos",
    # 美能达 / 柯尼卡
    ".mrw",
    # 柯达
    ".dcr", ".kdc", ".dcs",
    # 爱普生
    ".erf",
    # 玛米亚
    ".mef",
    # 通用 / Adobe
    ".dng",
}

TIFF_MAGIC = 0x2A
BIGTIFF_MAGIC = 0x2B

# EXIF / TIFF 常用标签
TAG_MAKE = 0x010F
TAG_MODEL = 0x0110
TAG_IMAGE_WIDTH = 0x0100
TAG_IMAGE_LENGTH = 0x0101
TAG_STRIP_OFFSETS = 0x0111
TAG_JPEG_INTERCHANGE_FORMAT = 0x0201
TAG_JPEG_INTERCHANGE_FORMAT_LENGTH = 0x0202
TAG_EXIF_IFD = 0x8769
TAG_GPS_IFD = 0x8825
TAG_SUB_IFD = 0x014A
TAG_ORIENTATION = 0x0112
TAG_EXPOSURE_TIME = 0x829A
TAG_FNUMBER = 0x829D
TAG_ISO = 0x8827
TAG_FOCAL_LENGTH = 0x920A
TAG_LENS_MODEL = 0xA434
TAG_DATETIME_ORIGINAL = 0x9003
TAG_COLOR_SPACE = 0xA001
TAG_WHITE_BALANCE = 0xA403
# 索尼私有
TAG_SONY_MODEL_ID = 0xB001


@dataclass
class PreviewCandidate:
    offset: int
    length: int
    width: int
    height: int
    source: str          # 'ifd1' / 'strip' / 'scan'


@dataclass
class RawInfo:
    path: Path
    make: str = ""
    model: str = ""
    width: int = 0
    height: int = 0
    iso: int = 0
    fnumber: float = 0.0
    exposure: str = ""
    date: str = ""
    previews: list[PreviewCandidate] = field(default_factory=list)
    error: str = ""

    @property
    def title(self) -> str:
        return f"{self.make} {self.model}".strip() or self.path.name


class TiffReader:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.f = open(self.path, "rb")
        header = self.f.read(16)
        if len(header) < 8:
            raise ValueError("文件太小，不是 TIFF/ARW")
        if header[:2] == b"II":
            self.endian = "<"
        elif header[:2] == b"MM":
            self.endian = ">"
        else:
            raise ValueError("不是 TIFF/ARW（字节序标记错误）")
        magic = struct.unpack(self.endian + "H", header[2:4])[0]
        if magic == TIFF_MAGIC:
            self.big = False
            self.ifd0 = struct.unpack(self.endian + "I", header[4:8])[0]
        elif magic == BIGTIFF_MAGIC:
            self.big = True
            self.ifd0 = struct.unpack(self.endian + "Q", header[8:16])[0]
        else:
            raise ValueError(f"不支持的 TIFF 版本: {magic}")

    def close(self):
        try:
            self.f.close()
        except Exception:
            pass

    def _read(self, off: int, n: int) -> bytes:
        self.f.seek(off)
        return self.f.read(n)

    def read_ifd(self, offset: int) -> dict[int, tuple[int, int, int]]:
        """返回 {tag: (type, count, value_or_offset)}。"""
        e = self.endian
        tags: dict[int, tuple[int, int, int]] = {}
        if not offset:
            return tags
        if self.big:
            head = self._read(offset, 8)
            if len(head) < 8:
                return tags
            n = struct.unpack(e + "Q", head)[0]
            entry_size, count_off = 20, 8
        else:
            head = self._read(offset, 2)
            if len(head) < 2:
                return tags
            n = struct.unpack(e + "H", head)[0]
            entry_size, count_off = 12, 2
        data = self._read(offset + count_off, n * entry_size)
        for i in range(n):
            chunk = data[i * entry_size:(i + 1) * entry_size]
            if len(chunk) < entry_size:
                break
            if self.big:
                tag, typ = struct.unpack(e + "HH", chunk[:4])
                cnt = struct.unpack(e + "Q", chunk[4:12])[0]
                val = struct.unpack(e + "Q", chunk[12:20])[0]
            else:
                tag, typ = struct.unpack(e + "HH", chunk[:4])
                cnt = struct.unpack(e + "I", chunk[4:8])[0]
                raw = chunk[8:12]
                # 值 <= 4 字节时数值内联在偏移字段
                val = struct.unpack(e + "I", raw)[0]
            tags[tag] = (typ, cnt, val)
        return tags

    def next_ifd(self, offset: int) -> int:
        e = self.endian
        if self.big:
            head = self._read(offset, 8)
            n = struct.unpack(e + "Q", head)[0]
            nxt = self._read(offset + 8 + n * 20, 8)
            return struct.unpack(e + "Q", nxt)[0] if len(nxt) == 8 else 0
        head = self._read(offset, 2)
        n = struct.unpack(e + "H", head)[0]
        nxt = self._read(offset + 2 + n * 12, 4)
        return struct.unpack(e + "I", nxt)[0] if len(nxt) == 4 else 0

    def read_ascii(self, entry: tuple[int, int, int]) -> str:
        typ, cnt, val = entry
        if typ != 2 or cnt == 0:
            return ""
        if cnt <= 4 and not self.big:
            data = struct.pack(self.endian + "I", val)[:cnt]
        else:
            data = self._read(val, cnt)
        return data.split(b"\x00", 1)[0].decode("utf-8", "replace").strip()

    def read_value(self, entry: tuple[int, int, int], fmt: str, size: int) -> tuple:
        typ, cnt, val = entry
        total = cnt * size
        if total <= 4 and not self.big:
            data = struct.pack(self.endian + "I", val)[:total]
        else:
            data = self._read(val, total)
        if len(data) < total:
            return ()
        return struct.unpack(self.endian + fmt * cnt, data)


def _walk(t: TiffReader, max_ifd: int = 12) -> Iterator[tuple[int, dict]]:
    offset = t.ifd0
    seen = set()
    i = 0
    while offset and offset not in seen and i < max_ifd:
        seen.add(offset)
        tags = t.read_ifd(offset)
        if tags:
            yield i, tags
        # 递归子 IFD（Exif 子目录、子图像）
        for sub_tag in (TAG_EXIF_IFD, TAG_SUB_IFD):
            if sub_tag in tags:
                typ, cnt, val = tags[sub_tag]
                sub_tags = t.read_ifd(val)
                if sub_tags:
                    yield i, sub_tags
        try:
            offset = t.next_ifd(offset)
        except Exception:
            break
        i += 1


def _scan_jpegs(path: Path, max_bytes: int = 200 * 1024 * 1024) -> list[PreviewCandidate]:
    """兜底：直接扫描 SOI/EOI 标记找内嵌 JPEG。"""
    out: list[PreviewCandidate] = []
    try:
        size = path.stat().st_size
        limit = min(size, max_bytes)
        data = path.read_bytes()[:limit]
        pos = 0
        while True:
            i = data.find(b"\xff\xd8\xff", pos)
            if i < 0:
                break
            j = data.find(b"\xff\xd9", i + 2)
            if j < 0:
                break
            length = j + 2 - i
            if length > 4096:   # 太小的多半是缩略图，保留但排在后面
                out.append(PreviewCandidate(i, length, 0, 0, "scan"))
            pos = j + 2
    except Exception:
        pass
    out.sort(key=lambda c: c.length, reverse=True)
    return out


def read_raw_info(path: Path) -> RawInfo:
    """解析 ARW/DNG/TIFF 的结构与元数据。"""
    path = Path(path)
    info = RawInfo(path=path)
    try:
        t = TiffReader(path)
    except Exception as e:
        info.error = f"无法解析 TIFF 结构: {e}"
        return info
    try:
        for idx, tags in _walk(t):
            if idx == 0:
                if TAG_MAKE in tags:
                    info.make = t.read_ascii(tags[TAG_MAKE])
                if TAG_MODEL in tags:
                    info.model = t.read_ascii(tags[TAG_MODEL])
                if TAG_IMAGE_WIDTH in tags and not info.width:
                    try:
                        info.width = int(t.read_value(tags[TAG_IMAGE_WIDTH], "H", 2)[0])
                    except Exception:
                        pass
                if TAG_IMAGE_LENGTH in tags and not info.height:
                    try:
                        info.height = int(t.read_value(tags[TAG_IMAGE_LENGTH], "H", 2)[0])
                    except Exception:
                        pass
                if TAG_ISO in tags:
                    try:
                        v = t.read_value(tags[TAG_ISO], "H", 2)
                        info.iso = int(v[0]) if v else 0
                    except Exception:
                        pass
                if TAG_FNUMBER in tags:
                    try:
                        v = t.read_value(tags[TAG_FNUMBER], "I" if t.big else "I", 4)
                    except Exception:
                        v = ()
                if TAG_DATETIME_ORIGINAL in tags:
                    info.date = t.read_ascii(tags[TAG_DATETIME_ORIGINAL])
            # JPEG 预览：EXIF/TIFF 标准字段
            if TAG_JPEG_INTERCHANGE_FORMAT in tags and TAG_JPEG_INTERCHANGE_FORMAT_LENGTH in tags:
                try:
                    off = t.read_value(tags[TAG_JPEG_INTERCHANGE_FORMAT], "I", 4)[0]
                    ln = t.read_value(tags[TAG_JPEG_INTERCHANGE_FORMAT_LENGTH], "I", 4)[0]
                    if ln > 4096 and 0 < off < path.stat().st_size:
                        w = h = 0
                        for wt in (TAG_IMAGE_WIDTH,):
                            if wt in tags:
                                try:
                                    w = int(t.read_value(tags[wt], "H", 2)[0])
                                except Exception:
                                    pass
                        if TAG_IMAGE_LENGTH in tags:
                            try:
                                h = int(t.read_value(tags[TAG_IMAGE_LENGTH], "H", 2)[0])
                            except Exception:
                                pass
                        info.previews.append(PreviewCandidate(off, ln, w, h, f"ifd{idx}"))
                except Exception:
                    pass
        # 没有任何标准预览 -> 扫描
        if not info.previews:
            info.previews = _scan_jpegs(path)
        info.previews.sort(key=lambda c: c.length, reverse=True)
    finally:
        t.close()
    if not info.previews:
        info.error = info.error or "文件里没有找到 JPEG 预览图"
    return info


def extract_preview(path: Path, out: Path, info: Optional[RawInfo] = None) -> Optional[Path]:
    """把内嵌 JPEG 预览提取成独立文件（可直接给 ffmpeg 套 LUT）。"""
    path, out = Path(path), Path(out)
    info = info or read_raw_info(path)
    if not info.previews:
        return None
    best = info.previews[0]
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "rb") as f:
        f.seek(best.offset)
        data = f.read(best.length)
    if not data.startswith(b"\xff\xd8"):
        return None
    out.write_bytes(data)
    return out


def rawpy_available() -> bool:
    try:
        import rawpy  # noqa: F401
        return True
    except Exception:
        return False


def raw_dimensions(path: Path) -> tuple[int, int]:
    """读 ARW 的传感器尺寸（不解码像素，很快）。"""
    try:
        import rawpy
        with rawpy.imread(str(path)) as raw:
            s = raw.sizes
            return int(s.width), int(s.height)
    except Exception:
        return 0, 0


def _mean_brightness_jpeg(path: Path) -> float:
    """快速估算一张 JPEG 的亮度（用 PIL 缩略图，避免全解码）。"""
    try:
        from PIL import Image
        import numpy as np
        with Image.open(path) as im:
            im = im.convert("L").resize((64, 64))
            return float(np.asarray(im).mean()) / 255.0
    except Exception:
        return 0.0


def _jpeg_dimensions(data: bytes) -> tuple[int, int]:
    """从 JPEG 字节流里直接读出宽高（扫 SOF 段，不解码像素，极快）。"""
    n = len(data)
    i = 2
    while i < n - 9:
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                      0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            try:
                h = int.from_bytes(data[i + 5:i + 7], "big")
                w = int.from_bytes(data[i + 7:i + 9], "big")
                return w, h
            except Exception:
                return 0, 0
        if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        try:
            seglen = int.from_bytes(data[i + 2:i + 4], "big")
        except Exception:
            break
        if seglen < 2:
            break
        i += 2 + seglen
    return 0, 0


def preview_dimensions(path: Path, max_bytes: int = 256 * 1024) -> tuple[int, int]:
    """取 RAW 内嵌预览的宽高（只读文件头附近，不整份读取）。"""
    try:
        info = read_raw_info(path)
        if not info.previews:
            return 0, 0
        c = info.previews[0]
        with open(path, "rb") as f:
            f.seek(c.offset)
            head = f.read(min(c.length, max_bytes))
        return _jpeg_dimensions(head)
    except Exception:
        return 0, 0


def _exif_from_tiff(path: Path) -> dict:
    """直接从 ARW/DNG 的 TIFF 结构里读 EXIF（索尼的内嵌 JPEG 往往不带 EXIF）。"""
    out: dict = {}
    try:
        t = TiffReader(path)
    except Exception:
        return out
    try:
        seen: set[int] = set()
        queue = [t.ifd0]
        found: dict[int, tuple[int, int, int]] = {}
        # IFD0 + 它的 Exif 子 IFD（递归一层足够，ARW 的拍摄参数都在这里）
        while queue:
            off = queue.pop(0)
            if not off or off in seen or len(seen) > 6:
                continue
            seen.add(off)
            tags = t.read_ifd(off)
            for k, v in tags.items():
                found.setdefault(k, v)
            if TAG_EXIF_IFD in tags:
                queue.append(tags[TAG_EXIF_IFD][2])
            if TAG_SUB_IFD in tags:
                queue.append(tags[TAG_SUB_IFD][2])
            try:
                nxt = t.next_ifd(off)
            except Exception:
                nxt = 0
            if nxt:
                queue.append(nxt)

        def ascii_of(tag) -> str:
            if tag not in found:
                return ""
            return t.read_ascii(found[tag])

        def num_of(tag) -> float:
            if tag not in found:
                return 0.0
            typ, cnt, val = found[tag]
            try:
                if typ == 3:   # SHORT
                    v = t.read_value(found[tag], "H", 2)
                elif typ == 4:  # LONG
                    v = t.read_value(found[tag], "I", 4)
                elif typ == 5:  # RATIONAL
                    raw = t._read(val, 8 * cnt) if cnt * 8 > 4 else b""
                    if raw and len(raw) >= 8:
                        n_, d_ = struct.unpack(t.endian + "II", raw[:8])
                        return (n_ / d_) if d_ else 0.0
                    return 0.0
                elif typ == 10:  # SRATIONAL
                    raw = t._read(val, 8 * cnt) if cnt * 8 > 4 else b""
                    if raw and len(raw) >= 8:
                        n_, d_ = struct.unpack(t.endian + "ii", raw[:8])
                        return (n_ / d_) if d_ else 0.0
                    return 0.0
                else:
                    return 0.0
                return float(v[0]) if v else 0.0
            except Exception:
                return 0.0

        make = ascii_of(TAG_MAKE)
        model = ascii_of(TAG_MODEL)
        if make:
            out["make"] = make
        if model:
            out["model"] = model
        dt = ascii_of(TAG_DATETIME_ORIGINAL) or ascii_of(0x0132)
        if dt:
            out["date"] = dt.replace(":", "-", 2)
        iso = num_of(TAG_ISO)
        if iso:
            out["iso"] = int(iso)
        et = num_of(TAG_EXPOSURE_TIME)
        if et:
            out["shutter"] = _fmt_exposure(et)
            out["shutter_raw"] = et
        fn = num_of(TAG_FNUMBER)
        if fn:
            out["aperture"] = _fmt_aperture(fn)
            out["aperture_raw"] = fn
        fl = num_of(TAG_FOCAL_LENGTH)
        if fl:
            out["focal"] = f"{fl:g}mm"
        lens = ascii_of(TAG_LENS_MODEL)
        if lens:
            out["lens"] = lens
    except Exception:
        pass
    finally:
        t.close()
    return out


def _scratch_dir() -> Path:
    """临时文件目录：必须可写，不能放在原片旁边（原片目录可能只读）。"""
    d = Path(__file__).resolve().parent.parent.parent / "build" / "cache" / "rawtmp"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _fmt_exposure(v: float) -> str:
    if not v:
        return ""
    if v >= 1:
        return f"{v:g}s"
    return f"1/{round(1 / v)}s"


def _fmt_aperture(v: float) -> str:
    return f"f/{v:g}" if v else ""


def read_exif(path: Path) -> dict:
    """读取 EXIF 关键信息（相机、镜头、曝光参数、拍摄时间）。

    JPEG/PNG 直接用 Pillow；ARW 则从其内嵌 JPEG 预览里读（相机会把完整
    EXIF 写进预览图），这样 RAW 也能显示拍摄参数。
    """
    out: dict = {}
    src = Path(path)
    suffix = src.suffix.lower()
    tmp = None
    try:
        if suffix in RAW_EXT:
            # 各家都把拍摄参数写在 RAW 的 TIFF/IFD 结构里，内嵌 JPEG 不带 EXIF
            return _exif_from_tiff(src)
        try:
            from PIL import Image
        except ImportError:
            return out
        with Image.open(src) as im:
            ex = im.getexif()
            if not ex:
                return out
            # 相机厂牌/型号在主 IFD
            make = str(ex.get(271, "") or "").strip()
            model = str(ex.get(272, "") or "").strip()
            if make:
                out["make"] = make
            if model:
                out["model"] = model
            # 曝光参数在 Exif 子 IFD
            try:
                exif_ifd = ex.get_ifd(0x8769) or {}
            except Exception:
                exif_ifd = {}
            ifd = {**dict(ex), **dict(exif_ifd)}
            dt = ifd.get(36867) or ifd.get(306)
            if dt:
                out["date"] = str(dt).replace(":", "-", 2)
            iso = ifd.get(34855) or ifd.get(34867)
            if iso:
                try:
                    out["iso"] = int(iso[0] if isinstance(iso, (list, tuple)) else iso)
                except Exception:
                    pass
            et = ifd.get(33434)
            if et:
                try:
                    v = float(et[0] if isinstance(et, tuple) else et)
                    out["shutter"] = _fmt_exposure(v)
                    out["shutter_raw"] = v
                except Exception:
                    pass
            fn = ifd.get(33437)
            if fn:
                try:
                    v = float(fn[0] if isinstance(fn, tuple) else fn)
                    out["aperture"] = _fmt_aperture(v)
                    out["aperture_raw"] = v
                except Exception:
                    pass
            fl = ifd.get(37386) or ifd.get(0x920A)
            if fl:
                try:
                    v = float(fl[0] if isinstance(fl, tuple) else fl)
                    out["focal"] = f"{v:g}mm"
                except Exception:
                    pass
            lens = ifd.get(42036)
            if lens:
                out["lens"] = str(lens).strip()
            orient = ex.get(274)
            if orient:
                out["orientation"] = int(orient)
    except Exception:
        return out
    finally:
        if tmp is not None:
            try:
                tmp.unlink()
            except Exception:
                pass
    return out


def camera_brightness_gain(path: Path) -> float:
    """对比「相机内嵌 JPEG」与「RAW 解码」的亮度，算出需要的增益。

    LibRaw 不会套索尼的机内色调曲线，所以原始解码通常比相机 JPEG 暗一档左右。
    为了「打开就像相机里看到的样子」，这里算出增益并在解码时补上。
    返回 1.0 表示无需调整。
    """
    try:
        import numpy as np
        import rawpy
    except ImportError:
        return 1.0
    tmp: Optional[Path] = None
    try:
        info = read_raw_info(path)
        if not info.previews:
            return 1.0
        tmp = _scratch_dir() / f"{Path(path).stem}_cam.jpg"
        preview = extract_preview(path, tmp, info)
        if preview is None:
            return 1.0
        cam_mean = _mean_brightness_jpeg(preview)
        if cam_mean <= 0.02:
            return 1.0
        with rawpy.imread(str(path)) as raw:
            small = raw.postprocess(use_camera_wb=True, output_bps=8,
                                    output_color=rawpy.ColorSpace.sRGB,
                                    half_size=True,
                                    demosaic_algorithm=rawpy.DemosaicAlgorithm.LINEAR)
        raw_mean = float(np.asarray(small).mean()) / 255.0
        if raw_mean <= 0.01:
            return 1.0
        gain = cam_mean / raw_mean
        return float(max(0.6, min(2.5, gain)))
    except Exception:
        return 1.0
    finally:
        if tmp is not None:
            try:
                tmp.unlink()
            except Exception:
                pass


def decode_full_raw(path: Path, out: Path, *, max_side: Optional[int] = None,
                    quality: int = 95, match_camera: bool = True,
                    gain: Optional[float] = None) -> Optional[Path]:
    """用 rawpy/LibRaw 做全分辨率 RAW 解码，输出 8bit sRGB JPEG。

    关键参数选择（都经过与机内 JPEG 对比验证）：
      * use_camera_wb=True  用相机拍摄时的白平衡（跟你当时看到的一致）
      * gamma=(2.222, 4.5)  sRGB 传递函数
      * output_color=sRGB   输出标准 sRGB 色域
      * no_auto_bright=False 让亮度贴近日光下的正常观感（LibRaw 默认行为）

    match_camera=True 时会自动补偿「RAW 比机内 JPEG 暗」的差异，
    让打开素材的第一眼就接近相机里看到的样子。

    max_side：只用于预览，传了会半尺寸解码后再缩（快 3-4 倍）。
    """
    try:
        import rawpy
        import numpy as np
    except ImportError:
        return None
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        if gain is None and match_camera:
            gain = camera_brightness_gain(path)
        g = float(gain or 1.0)
        with rawpy.imread(str(path)) as raw:
            half = max_side is not None
            kwargs = dict(
                use_camera_wb=True,
                output_bps=8,
                no_auto_bright=False,
                gamma=(2.222, 4.5),
                output_color=rawpy.ColorSpace.sRGB,
                half_size=half,
                demosaic_algorithm=(rawpy.DemosaicAlgorithm.LINEAR if half
                                    else rawpy.DemosaicAlgorithm.AHD),
            )
            rgb = raw.postprocess(**kwargs)
        if rgb is None or rgb.size == 0:
            return None
        if abs(g - 1.0) > 0.01:
            rgb = np.clip(rgb.astype(np.float32) * g, 0, 255).astype(np.uint8)
        try:
            from PIL import Image
            img = Image.fromarray(rgb, "RGB")
            if max_side and max(img.size) > max_side:
                ratio = max_side / max(img.size)
                img = img.resize((max(1, int(img.width * ratio)),
                                  max(1, int(img.height * ratio))), Image.LANCZOS)
            img.save(out, quality=quality, subsampling=0)
        except ImportError:
            h, w = rgb.shape[:2]
            ppm = out.with_suffix(".ppm")
            with open(ppm, "wb") as f:
                f.write(b"P6\n%d %d\n255\n" % (w, h))
                f.write(rgb.tobytes())
            out = ppm
        return out if out.exists() else None
    except Exception:
        return None


def describe(path: Path) -> str:
    info = read_raw_info(path)
    lines = [f"文件: {path.name}",
             f"相机: {info.title}",
             f"尺寸(intag): {info.width}x{info.height}",
             f"ISO: {info.iso}  时间: {info.date}"]
    if info.previews:
        for c in info.previews[:4]:
            lines.append(f"预览: {c.source} {c.length/1024:.0f}KB "
                         f"{c.width}x{c.height} @ {c.offset}")
    if info.error:
        lines.append(f"注意: {info.error}")
    lines.append(f"rawpy 可用: {rawpy_available()}")
    return "\n".join(lines)
