# -*- coding: utf-8 -*-
"""专业调色参数：把滑杆数值翻译成 ffmpeg 滤镜链。

设计原则
--------
1. **每个参数都可解释、可预测**：滑杆值 → 明确的滤镜参数映射，不做黑箱。
2. **全部走 ffmpeg 原生滤镜**（已逐个实测可用）：curves / eq / colortemperature /
   colorbalance / hue / hqdn3d / cas / unsharp / vignette / noise。
3. **中性值 = 0 时该滤镜完全不出现**，滤镜链保持最短，导出更快、也避免无谓精度损失。
4. 参数一律夹在安全范围内，防止滑杆被脚本/REST 传成异常值时出图崩掉。

应用顺序（有讲究）：
    曲线(高光/阴影) → 对比度/饱和(eq) → 色温 → 色调 → 色相
    → 降噪 → 清晰度 → 锐化 → 暗角 → 颗粒
先做影调，再做色彩，然后降噪锐化，最后加暗角与颗粒这类「介质感」效果。
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, fields
from typing import Any


def _clamp(v: float, lo: float, hi: float) -> float:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return max(lo, min(hi, 0.0))
    if math.isnan(f) or math.isinf(f):
        # 非法值退回「中性」，而不是边界（边界会让画面突然极端）
        return max(lo, min(hi, 0.0))
    return max(lo, min(hi, f))


@dataclass
class Adjust:
    """精细调整参数。除 hue 外，所有滑杆以 0 为中性。"""

    contrast: float = 0.0      # -100..100  对比度
    saturation: float = 0.0    # -100..100  饱和度
    highlights: float = 0.0    # -100..100  高光（负=压暗高光）
    shadows: float = 0.0       # -100..100  阴影（正=提亮阴影）
    temperature: float = 0.0   # -100..100  色温（正=偏暖）
    tint: float = 0.0          # -100..100  色调（正=偏洋红）
    hue: float = 0.0           # -180..180  色相旋转（度）
    denoise: float = 0.0       # 0..100     降噪
    clarity: float = 0.0       # 0..100     清晰度（局部对比）
    sharpen: float = 0.0       # 0..100     锐化
    vignette: float = 0.0      # 0..100     暗角
    grain: float = 0.0         # 0..100     颗粒

    # ---------------------------------------------------------------- 归一化
    def normalized(self) -> "Adjust":
        return Adjust(
            contrast=_clamp(self.contrast, -100, 100),
            saturation=_clamp(self.saturation, -100, 100),
            highlights=_clamp(self.highlights, -100, 100),
            shadows=_clamp(self.shadows, -100, 100),
            temperature=_clamp(self.temperature, -100, 100),
            tint=_clamp(self.tint, -100, 100),
            hue=_clamp(self.hue, -180, 180),
            denoise=_clamp(self.denoise, 0, 100),
            clarity=_clamp(self.clarity, 0, 100),
            sharpen=_clamp(self.sharpen, 0, 100),
            vignette=_clamp(self.vignette, 0, 100),
            grain=_clamp(self.grain, 0, 100),
        )

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "Adjust":
        """从任意 dict 构造（忽略未知键、缺失键用默认值）。"""
        if not data:
            return cls()
        known = {f.name for f in fields(cls)}
        kwargs = {k: v for k, v in data.items() if k in known}
        return cls(**kwargs).normalized()

    def to_dict(self) -> dict[str, float]:
        return asdict(self)

    def is_identity(self) -> bool:
        n = self.normalized()
        return all(abs(getattr(n, f.name)) < 1e-9 for f in fields(n))

    def active_count(self) -> int:
        n = self.normalized()
        return sum(1 for f in fields(n) if abs(getattr(n, f.name)) >= 1e-9)

    # ---------------------------------------------------------------- 滤镜链
    def curves(self) -> str | None:
        """高光 / 阴影 -> 一条两点曲线（只动两端，端点保持 0 与 1）。"""
        n = self.normalized()
        if abs(n.shadows) < 0.5 and abs(n.highlights) < 0.5:
            return None
        # 阴影点：x=0.25；高光点：x=0.75。每 100 对应 0.12 的抬升/压暗
        y_sh = _clamp(0.25 + n.shadows / 100.0 * 0.12, 0.02, 0.48)
        y_hi = _clamp(0.75 + n.highlights / 100.0 * 0.12, 0.52, 0.98)
        if y_sh >= y_hi:      # 保证曲线单调递增
            y_hi = min(0.98, y_sh + 0.04)
        pts = f"0/0 0.25/{y_sh:.4f} 0.75/{y_hi:.4f} 1/1"
        return f"curves=master='{pts}'"

    def basic(self) -> str | None:
        """对比度 / 饱和度 -> 一条 eq。"""
        n = self.normalized()
        if abs(n.contrast) < 0.5 and abs(n.saturation) < 0.5:
            return None
        c = 1.0 + n.contrast / 100.0 * 0.6     # 0.40 .. 1.60
        s = 1.0 + n.saturation / 100.0 * 0.8   # 0.20 .. 1.80
        return f"eq=contrast={c:.4f}:saturation={s:.4f}"

    def filters(self) -> list[str]:
        """返回滤镜列表（顺序即应用顺序）。中性参数不会出现。"""
        n = self.normalized()
        out: list[str] = []

        c = self.curves()
        if c:
            out.append(c)

        b = self.basic()
        if b:
            out.append(b)

        if abs(n.temperature) >= 3:
            # 实测：colortemperature 的 K 越高画面越「冷」（R 下降），
            # 所以「偏暖」要降低 K。v=+100 -> 4300K（暖），v=-100 -> 8700K（冷）
            k = int(round(6500 - n.temperature / 100.0 * 2200))
            out.append(f"colortemperature=temperature={k}")

        if abs(n.tint) >= 3:
            # 实测：colorbalance 的 gm 为正会让画面更绿；「色调」正向约定为洋红，
            # 因此这里取负号。
            g = -n.tint / 100.0 * 0.22
            out.append(f"colorbalance=gm={g:.4f}")

        if abs(n.hue) >= 1:
            out.append(f"hue=h={n.hue:.2f}")

        if n.denoise >= 3:
            # 说明：这里用 hqdn3d（视频友好、24MP 只要 0.2s）。
            # 实测 hqdn3d 在单帧上的天花板约 20-25% 降噪，再往上拉参数收益很小；
            # 更强的 nlmeans 在 24MP 要 35 秒，不适合做导出默认值。
            # 因此把滑杆映射到 0..30 / 0..20 的区间，取实际可用的强度上限。
            l = n.denoise / 100.0 * 30.0
            ch = n.denoise / 100.0 * 20.0
            out.append(f"hqdn3d={l:.2f}:{ch:.2f}:0:0")

        if n.clarity >= 3:
            out.append(f"cas=strength={n.clarity / 100.0 * 0.8:.4f}")

        if n.sharpen >= 3:
            out.append(f"unsharp=5:5:{n.sharpen / 100.0 * 1.2:.4f}:5:5:0")

        if n.vignette >= 3:
            out.append(f"vignette=angle={0.25 + n.vignette / 100.0 * 0.95:.4f}")

        if n.grain >= 3:
            out.append(f"noise=alls={max(1, round(n.grain / 100.0 * 30))}:allf=t+u")

        return out

    def chain(self) -> str:
        return ",".join(self.filters())


def merge(base: dict[str, Any] | None, patch: dict[str, Any] | None) -> dict[str, float]:
    """把增量补丁合并进已有参数（只保留已知键）。"""
    cur = Adjust.from_dict(base).to_dict()
    if patch:
        known = {f.name for f in fields(Adjust)}
        for k, v in patch.items():
            if k in known:
                cur[k] = v
    return Adjust.from_dict(cur).to_dict()
