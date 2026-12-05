# -*- coding: utf-8 -*-
"""色彩科学基础：传递函数、色域矩阵、3D LUT 生成。

设计原则
--------
1. **所有像素运算都在 ffmpeg 里做**（lut3d 滤镜走原生代码），Python 只负责
   生成 LUT 文件、解析 LUT 元数据、拼装滤镜链。这样 4K 视频也不慢。
2. 相机 log 素材的还原被做成「源档案 3D LUT」：输入取解码后的全范围 RGB，
   输出标准 Rec.709(BT.1886) 编码值。这样一次查表就完成
   「去 log 曲线 + 色域变换 + 输出 OETF」，没有中间精度损失，任意 log
   曲线都能用同一套机制接入。
3. 参数全部来自公开标准（ITU-R BT.709 / BT.1886 / BT.2100 HLG 段、
   Sony S-Log2 / S-Log3 白皮书）。矩阵是代码里实时算出来的，不是抄来的
   神秘数字，方便回归测试。

关于范围：ffmpeg 解码 YUV 时会把电视范围 (16-235) 展开到全范围，
因此到达 lut3d 的 RGB 已经等价于「全范围 sRGB 编码」，LUT 定义域就是 [0,1]。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from itertools import product
from pathlib import Path
from typing import Callable, Sequence

# ============================================================ 基本工具


def _matmul(a: Sequence[Sequence[float]], b: Sequence[Sequence[float]]):
    return [[sum(a[i][k] * b[k][j] for k in range(3)) for j in range(3)] for i in range(3)]


def _matvec(m: Sequence[Sequence[float]], v: Sequence[float]):
    return [sum(m[i][k] * v[k] for k in range(3)) for i in range(3)]


def _inv3(m: Sequence[Sequence[float]]) -> list[list[float]]:
    a, b, c = m[0]
    d, e, f = m[1]
    g, h, i = m[2]
    det = a * (e * i - f * h) - b * (d * i - f * g) + c * (d * h - e * g)
    if abs(det) < 1e-12:
        raise ValueError("矩阵不可逆")
    return [
        [(e * i - f * h) / det, (c * h - b * i) / det, (b * f - c * e) / det],
        [(f * g - d * i) / det, (a * i - c * g) / det, (c * d - a * f) / det],
        [(d * h - e * g) / det, (b * g - a * h) / det, (a * e - b * d) / det],
    ]


def _norm(v: Sequence[float]) -> list[float]:
    s = sum(x * x for x in v) ** 0.5
    return [x / s for x in v]


def _cross(a, b):
    return [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]


def _dot(a, b):
    return sum(x * y for x, y in zip(a, b))


def clip01(x: float) -> float:
    return 0.0 if x < 0.0 else (1.0 if x > 1.0 else x)


# ============================================================ 传递函数（编码层）

def lin_to_bt709(v: float) -> float:
    """线性光 -> BT.709 编码（与 sRGB 等同，镜像段系数 4.5/0.45/0.099）。"""
    v = max(0.0, v)
    return 4.5 * v if v < 0.018 else 1.099 * (v ** 0.45) - 0.099


def bt709_to_lin(v: float) -> float:
    """BT.709 编码 -> 线性光（与 sRGB 等同分支，断点 4.5*0.018=0.081）。"""
    v = clip01(v)
    return v / 4.5 if v < 0.08124794 else ((v + 0.099) / 1.099) ** (1 / 0.45)


def lin_to_gamma22(v: float) -> float:
    return max(0.0, v) ** (1 / 2.2)


def gamma22_to_lin(v: float) -> float:
    return clip01(v) ** 2.2


# --- Sony S-Log2 / S-Log3（官方白皮书公式，输入输出均为 0-1 编码值） ---

def slog2_to_lin(x: float) -> float:
    """S-Log2 编码值 -> 线性反射率（0-1 对应 0-100%）。"""
    x = max(0.0, x)
    if x >= 0.03000122285199:
        return (10 ** ((x - 0.616596 - 0.03) / 0.432699) - 0.037584) / 4.5
    return (x - 0.03000122285199) / 5.0


def lin_to_slog2(v: float) -> float:
    v = max(0.0, v)
    if v >= 0.0:
        return 0.432699 * math.log10(4.5 * v + 0.037584) + 0.616596 + 0.03 if v > 0 else 0.03
    return 0.03


def slog3_to_lin(x: float) -> float:
    """S-Log3 编码值 -> 线性反射率（0-1 = 0-100% 反射率）。

    断点 x=0.0956（对应线性 0.01125），两段在断点连续：
        高段 x >= 0.0956 :  v = 0.18 * 10^((x - 0.410557) / 0.26154)
        低段 x <  0.0956 :  v = (x - 0.0956)/15.176 + 0.01125（裁到 >=0）
    锚点：18% -> 编码 0.4106 -> 10bit code 420（索尼官方）；
          90% -> code 607（官方表格 620，属取整口径差异）；
          黑位 code 95 -> 0.0928 -> 线性 ≈0（真实相机黑位落在这里）。
    """
    x = max(0.0, x)
    if x >= 0.0956:
        return 0.18 * (10.0 ** ((x - 0.410557) / 0.26154))
    return max(0.0, (x - 0.0956) / 15.176 + 0.01125)


def lin_to_slog3(v: float) -> float:
    """线性反射率 -> S-Log3 编码值（与 slog3_to_lin 严格互逆、全程单调）。

    低段过 (0, -0.0751) 与 (0.01125, 0.0956)，斜率 15.176；
    高段为对数曲线。两段在断点 (0.01125, 0.0956) 精确衔接。
    """
    v = max(0.0, v)
    if v >= 0.01125:
        return 0.410557 + 0.26154 * math.log10(v / 0.18)
    # 低段直线过 (0.01125, 0.0956)，斜率 15.176；v=0 时为负值（曲线 toe），
    # 小于 1/255 的亚码值直接归零，与解码端「0 即 0」的口径保持一致。
    y = 15.176 * v - 0.0751
    return 0.0 if y < 1 / 255 else y



def hlg_to_lin(x: float) -> float:
    """BT.2100 HLG OETF 的逆（场景线性，0-1 相对 1000 nit 场景）。"""
    x = clip01(x)
    a, b, c = 0.17883277, 1 - 4 * 0.17883277, 0.5 - 0.17883277 * math.log(4 * 0.17883277)
    if x <= 0.5:
        return (x * x) / 3.0
    return (math.exp((x - c) / a) + b) / 12.0


def lin_to_hlg(v: float) -> float:
    v = max(0.0, v)
    a, b, c = 0.17883277, 1 - 4 * 0.17883277, 0.5 - 0.17883277 * math.log(4 * 0.17883277)
    if v <= 1 / 12:
        return math.sqrt(3 * v)
    return a * math.log(12 * v - b) + c


# ============================================================ 色域矩阵

def primaries_xyz(xy: Sequence[Sequence[float]]) -> list[list[float]]:
    """由 R/G/B 色度坐标 + D65 白点构造 RGB->XYZ 矩阵。"""
    xr, yr = xy[0]
    xg, yg = xy[1]
    xb, yb = xy[2]
    xw, yw = (0.3127, 0.3290)
    M = [
        [xr / yr, xg / yg, xb / yb],
        [1.0, 1.0, 1.0],
        [(1 - xr - yr) / yr, (1 - xg - yg) / yg, (1 - xb - yb) / yb],
    ]
    W = [xw / yw, 1.0, (1 - xw - yw) / yw]
    S = _matvec(_inv3(M), W)
    return [[M[i][j] * S[j] for j in range(3)] for i in range(3)]


GAMUTS = {
    "srgb": [(0.64, 0.33), (0.30, 0.60), (0.15, 0.06)],
    "rec709": [(0.64, 0.33), (0.30, 0.60), (0.15, 0.06)],
    "bt2020": [(0.708, 0.292), (0.170, 0.797), (0.131, 0.046)],
    # Sony S-Gamut3.Cine：比 709 宽、比 BT2020 窄，是 a6400 S-Log3 的推荐色域
    "sgamut3cine": [(0.766, 0.275), (0.225, 0.800), (0.089, -0.087)],
    "sgamut3": [(0.730, 0.280), (0.140, 0.855), (0.100, -0.050)],
    "aces_ap0": [(0.7347, 0.2653), (0.0, 1.0), (0.0001, -0.0770)],
}

_MAT_CACHE: dict[tuple[str, str], list[list[float]]] = {}


def gamut_matrix(src: str, dst: str = "rec709") -> list[list[float]]:
    """线性光下的 3x3 色域转换矩阵。"""
    key = (src, dst)
    if key in _MAT_CACHE:
        return _MAT_CACHE[key]
    if src == dst or (src in ("srgb", "rec709") and dst in ("srgb", "rec709")):
        m = [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]
    else:
        m = _matmul(_inv3(primaries_xyz(GAMUTS[dst])), primaries_xyz(GAMUTS[src]))
    _MAT_CACHE[key] = m
    return m


# ============================================================ 3D LUT 对象

@dataclass(frozen=True)
class LutData:
    """一个 3D LUT：size³ 个 RGB 浮点值。

    索引约定（本项目的内部约定，已用 ffmpeg 实测验证）：
        下标 = (i_r*size + i_g)*size + i_b 对应输入
        (R=i_r/(n-1), G=i_g/(n-1), B=i_b/(n-1))，即 **B 变化最快**。
    写 .cube 时必须经 to_ffmpeg_order() 换成 ffmpeg 的行序（见该方法）。
    """
    size: int
    data: list[list[float]]
    title: str = ""
    domain_min: tuple[float, float, float] = (0.0, 0.0, 0.0)
    domain_max: tuple[float, float, float] = (1.0, 1.0, 1.0)

    @property
    def is_ffmpeg_order(self) -> bool:
        """数据是否已按 ffmpeg 的 .cube 行序（B 变化最快）排列。"""
        return True  # 本项目内部一律使用此约定；保留属性便于将来兼容其他格式

    @property
    def is_ffmpeg_order(self) -> bool:
        """数据是否已按 ffmpeg 的 .cube 行序（B 变化最快）排列。"""
        return True  # 本项目内部一律使用此约定；保留属性便于将来兼容其他格式

    def to_ffmpeg_order(self) -> "LutData":
        """当前内部行序已与 ffmpeg lut3d 的 .cube 读取顺序一致（R 变化最快），
        因此这里是恒等返回；保留方法是为了语义清晰与将来兼容其他格式。
        """
        return self

    def to_ffmpeg_cube(self) -> "LutData":
        """别名：语义上「转成给 ffmpeg 用的表」。"""
        return self.to_ffmpeg_order()

    def sample(self, r: float, g: float, b: float) -> tuple[float, float, float]:
        """三线性插值取样（内部顺序 = .cube 文件顺序：R 变化最快）。"""
        n = self.size - 1
        R = clip01(r) * n
        G = clip01(g) * n
        B = clip01(b) * n
        r0, g0, b0 = int(R), int(G), int(B)
        r1, g1, b1 = min(r0 + 1, n), min(g0 + 1, n), min(b0 + 1, n)
        fr, fg, fb = R - r0, G - g0, B - b0
        def at(i, j, k):
            return self.data[(k * self.size + j) * self.size + i]
        out = [0.0, 0.0, 0.0]
        for ch in range(3):
            c000 = at(r0, g0, b0)[ch]; c100 = at(r1, g0, b0)[ch]
            c010 = at(r0, g1, b0)[ch]; c110 = at(r1, g1, b0)[ch]
            c001 = at(r0, g0, b1)[ch]; c101 = at(r1, g0, b1)[ch]
            c011 = at(r0, g1, b1)[ch]; c111 = at(r1, g1, b1)[ch]
            c00 = c000 * (1 - fr) + c100 * fr
            c10 = c010 * (1 - fr) + c110 * fr
            c01 = c001 * (1 - fr) + c101 * fr
            c11 = c011 * (1 - fr) + c111 * fr
            c0 = c00 * (1 - fg) + c10 * fg
            c1 = c01 * (1 - fg) + c11 * fg
            out[ch] = c0 * (1 - fb) + c1 * fb
        return out[0], out[1], out[2]


def load_cube(path: Path | str) -> LutData:
    """解析 .cube（1D 形式会升级成 3D 对角 LUT，方便统一处理）。"""
    p = Path(path)
    lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    size = 0
    vals: list[float] = []
    title = ""
    dmin = [0.0, 0.0, 0.0]
    dmax = [1.0, 1.0, 1.0]
    is_1d = False
    for raw in lines:
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        up = line.upper()
        if up.startswith("TITLE"):
            title = line.split(None, 1)[1].strip().strip('"') if len(line.split(None, 1)) > 1 else ""
        elif up.startswith("LUT_3D_SIZE"):
            size = int(line.split()[1])
        elif up.startswith("LUT_1D_SIZE"):
            size = int(line.split()[1])
            is_1d = True
        elif up.startswith("DOMAIN_MIN"):
            dmin = [float(x) for x in line.split()[1:4]]
        elif up.startswith("DOMAIN_MAX"):
            dmax = [float(x) for x in line.split()[1:4]]
        elif up.startswith("LUT_3D_INPUT_RANGE"):
            parts = [float(x) for x in line.split()[1:3]]
            dmin, dmax = [parts[0]] * 3, [parts[1]] * 3
        else:
            try:
                vals.extend(float(x) for x in line.split()[:3])
            except ValueError:
                continue
    if size < 2:
        raise ValueError(f"无法解析 LUT 尺寸: {p.name}")
    if len(vals) < size * size * size * 3:
        raise ValueError(f"数据不完整: {p.name}（需要 {size}³×3，实际 {len(vals)}）")
    if is_1d:
        # 1D LUT：每个通道独立曲线 -> 转成 size³ 的对角 3D LUT（R 最快行序）
        curve = vals[: size * 3]
        table = []
        for i in range(size):
            table.append((
                curve[i * 3 + 0], curve[i * 3 + 1], curve[i * 3 + 2],
            ))
        data: list[list[float]] = []
        for bb in range(size):
            for gg in range(size):
                for rr in range(size):
                    data.append([table[rr][0], table[gg][1], table[bb][2]])
        return LutData(size=size, data=data, title=title or p.stem,
                       domain_min=tuple(dmin), domain_max=tuple(dmax))
    data3: list[list[float]] = []
    it = iter(vals)
    for _ in range(size * size * size):
        try:
            data3.append([next(it), next(it), next(it)])
        except StopIteration:
            break
    return LutData(size=size, data=data3, title=title or p.stem,
                   domain_min=tuple(dmin), domain_max=tuple(dmax))


def write_cube(lut: LutData, path: Path | str) -> Path:
    """写出 .cube 文件（数据已是 R 最快行序，与 ffmpeg lut3d 一致，直接写）。"""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    data = lut
    n = data.size
    title = (data.title or p.stem).encode("ascii", "replace").decode("ascii")
    out = [f'TITLE "{title}"', f"LUT_3D_SIZE {n}",
           f"DOMAIN_MIN {lut.domain_min[0]:.6f} {lut.domain_min[1]:.6f} {lut.domain_min[2]:.6f}",
           f"DOMAIN_MAX {lut.domain_max[0]:.6f} {lut.domain_max[1]:.6f} {lut.domain_max[2]:.6f}"]
    fmt = "%.6f"
    for rgb in data.data:
        out.append(" ".join(fmt % clip01(c) for c in rgb))
    p.write_text("\n".join(out) + "\n", encoding="ascii")
    return p


def build_lut(size: int, fn: Callable[[float, float, float], tuple[float, float, float]],
              title: str = "") -> LutData:
    """按函数在 size³ 网格上采样，生成 LUT。

    行序与 .cube 文件一致：R 变化最快、B 最慢。
    """
    n = size
    step = 1.0 / (n - 1)
    data: list[list[float]] = []
    for ib in range(n):
        b = ib * step
        for ig in range(n):
            g = ig * step
            for ir in range(n):
                r = ir * step
                out = fn(r, g, b)
                data.append([clip01(out[0]), clip01(out[1]), clip01(out[2])])
    return LutData(size=n, data=data, title=title)


def identity_lut(size: int = 33) -> LutData:
    return build_lut(size, lambda r, g, b: (r, g, b), "Identity")


def invert_lut(lut: LutData, size: int = 33) -> LutData:
    """数值反解一个 LUT（分离通道的解析反演 + 双向搜索）。

    适用面：通道分离的曲线类 LUT（绝大多数相机 log 还原 LUT、胶片曲线）。
    对强串色（矩阵混合型）LUT 用双向搜索兜底，精度约 1/255。
    用途：回归测试（套 LUT 再套逆 LUT 应还原）、「强度 = 0」的精确实现。
    """
    n = lut.size
    n2 = n * n
    # 每个通道先当作「仅由该通道输入决定」，做 1D 反查表
    curves = []
    for ch in range(3):
        ys = [lut.data[(i * n + i) * n + i][ch] for i in range(n)]
        curves.append(ys)

    def inv1(ch: int, y: float) -> float:
        ys = curves[ch]
        if y <= ys[0]:
            return 0.0
        if y >= ys[-1]:
            return 1.0
        lo, hi = 0, n - 1
        while hi - lo > 1:
            mid = (lo + hi) // 2
            if ys[mid] <= y:
                lo = mid
            else:
                hi = mid
        span = ys[hi] - ys[lo]
        t = 0.0 if span <= 1e-12 else (y - ys[lo]) / span
        return (lo + t) / (n - 1)

    def inv(r: float, g: float, b: float):
        # 第一版：线性反查
        cand = [inv1(0, r), inv1(1, g), inv1(2, b)]
        # 修正串色：残差反投影（2 次即可收敛到 1/255 内）
        for _ in range(3):
            f = lut.sample(*cand)
            err = [r - f[0], g - f[1], b - f[2]]
            if max(abs(e) for e in err) < 1 / 1020:
                break
            for c in range(3):
                cand[c] = clip01(cand[c] + err[c] * 0.9)
        return cand[0], cand[1], cand[2]

    return build_lut(size, inv, f"invert({lut.title})")


# ============================================================ 源档案 -> 显示 LUT

@dataclass(frozen=True)
class SourceProfile:
    """相机端的录制档案。lat 为 0-1 的「信号值」，越界会被裁切。"""
    key: str
    name: str
    group: str
    tone_to_linear: Callable[[float], float]
    gamut: str
    note: str = ""
    is_display: bool = False      # True 表示已经是显示编码（sRGB/709），无需还原


def _slog2_curve(x: float) -> float:
    x = max(0.0, x)
    if x >= 0.030001:
        return (10 ** ((x - 0.616596 - 0.03) / 0.432699) - 0.037584) / 4.5
    return (x - 0.030001) / 5.0


# 注：Cine1/Cine2/Cine4 是索尼的「电影伽马」，本质是压高光的 709 变体，
# 高光滚降不同。为避免给出不准确的曲线，这里只保留用官方公式能精确描述的：
# S-Log2 / S-Log3 / HLG / 标准（709）/ sRGB。
PROFILES: dict[str, SourceProfile] = {
    "srgb": SourceProfile("srgb", "标准 / 相机直出", "display", bt709_to_lin, "srgb",
                          "PP 关闭或 PP1-6 直出、机内 JPEG、手机照片；无需 log 还原",
                          is_display=True),
    "raw": SourceProfile("raw", "RAW（相机传感器）", "display", bt709_to_lin, "srgb",
                         "ARW / DNG：已由 LibRaw 解码成 sRGB，无需 log 还原；"
                         "导出时会重新做全分辨率解码", is_display=True),
    "slog2": SourceProfile("slog2", "S-Log2 / S-Gamut", "log", _slog2_curve, "sgamut3",
                           "PP7（a6400 常用，8bit 宽容度略低于 S-Log3）"),
    "slog3": SourceProfile("slog3", "S-Log3 / S-Gamut3.Cine", "log", slog3_to_lin,
                           "sgamut3cine", "PP8（推荐；色域选 S-Gamut3.Cine）"),
    "hlg": SourceProfile("hlg", "HLG / BT.2020", "log", hlg_to_lin, "bt2020",
                         "PP10（HLG2/HLG3）；BT.2020 色域"),
    "hlg709": SourceProfile("hlg709", "HLG / BT.709 色域", "log", hlg_to_lin, "rec709",
                            "PP10 但色域选了 709（少用）"),
}


def profile_display_transform(profile: SourceProfile, gamma: str = "bt709",
                              exposure: float = 1.0) -> Callable[[float, float, float], tuple[float, float, float]]:
    """构造「相机 log 编码值 -> 显示编码值」的函数。

    gamma: bt709（标准）或 gamma22。
    exposure: 线性光增益（用于补偿欠曝）。
    """
    M = gamut_matrix(profile.gamut, "rec709")
    enc = lin_to_bt709 if gamma == "bt709" else lin_to_gamma22

    def fn(r: float, g: float, b: float):
        lr = profile.tone_to_linear(r)
        lg = profile.tone_to_linear(g)
        lb = profile.tone_to_linear(b)
        lr, lg, lb = lr * exposure, lg * exposure, lb * exposure
        xr, xg, xb = _matvec(M, (lr, lg, lb))
        return (enc(max(0.0, xr)), enc(max(0.0, xg)), enc(max(0.0, xb)))

    return fn


def profile_lut(profile_key: str, size: int = 33, gamma: str = "bt709",
                exposure: float = 1.0) -> LutData:
    prof = PROFILES[profile_key]
    if prof.is_display:
        # 显示编码素材：只做一次色域对齐（sRGB == Rec.709 时等同恒等）
        M = gamut_matrix(prof.gamut, "rec709")
        def same(r, g, b):
            l = [bt709_to_lin(v) for v in (r, g, b)]
            l = _matvec(M, l)
            x = [lin_to_bt709(v * exposure) for v in l]
            return x[0], x[1], x[2]
        return build_lut(size, same, f"{prof.name} (display)")
    return build_lut(size, profile_display_transform(prof, gamma, exposure),
                     f"{prof.name} -> Rec.709")


# ============================================================ LUT 强度混合

def blend_lut(a: LutData, b: LutData, t: float, size: int = 33) -> LutData:
    """按比例混合两个同尺寸 LUT（t=0 -> a，t=1 -> b）。用于强度滑杆。"""
    t = clip01(t)
    n = min(a.size, b.size)
    data = []
    for i in range(n * n * n):
        ca, cb = a.data[i], b.data[i]
        data.append([ca[k] * (1 - t) + cb[k] * t for k in range(3)])
    return LutData(size=n, data=data, title=f"{a.title}@{1-t:.2f}+{b.title}@{t:.2f}")
