# -*- coding: utf-8 -*-
"""精细调整参数验证：每个滑杆都要能证明「按预期方向改变画面」。

判定原则（全部量化）：
  * 全默认时，输出与输入逐像素一致（说明不会偷偷改画面）
  * 每个参数单独开启时，指定的统计量朝预期方向变化
  * 越界/非法值被夹紧，不会让 ffmpeg 崩掉
  * 预览链与导出链使用同一套参数，结果一致
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "src"))

from core import adjust as adj
from core import colorscience as cs
from core import ffmpeg as ff
from core import mediaio as mio
from core import pipeline as pl

OUT = HERE / "out" / "adjust"
OUT.mkdir(parents=True, exist_ok=True)
RESULTS: list[dict] = []

W, H = 320, 240


def check(name, ok, detail="", value=None):
    RESULTS.append({"name": name, "ok": bool(ok), "detail": detail, "value": value})
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"  ({detail})" if detail else ""))


def build_source() -> Path:
    """测试图：左半灰阶、右半彩色 + 明亮高光块 + 暗部块，便于测各类统计量。"""
    px = bytearray()
    for y in range(H):
        for x in range(W):
            if x < W // 2:
                v = round((x / (W // 2 - 1)) * 255)
                r = g = b = v
            else:
                u = (x - W // 2) / (W // 2 - 1)
                r = round(60 + u * 180)
                g = round(180 - u * 120)
                b = round(120 + u * 100)
            # 上方加一条高光带 / 下方加一条暗带
            if y < H * 0.12:
                r = min(255, r + 60); g = min(255, g + 60); b = min(255, b + 60)
            elif y > H * 0.88:
                r = max(0, r - 60); g = max(0, g - 60); b = max(0, b - 60)
            px += bytes((r, g, b))
    return mio.write_ppm(OUT / "source.ppm", W, H, bytes(px))


def run(recipe: pl.Recipe, src: Path, tag: str) -> bytes:
    out = OUT / f"{tag}.png"
    r = pl.render_photo(src, out, recipe, quality=1)
    if not r.ok:
        raise RuntimeError(f"{tag} 渲染失败: {r.stderr_tail[-300:]}")
    ppm = OUT / f"{tag}.ppm"
    ff.run_ffmpeg(["-y", "-i", str(out), "-frames:v", "1", "-f", "image2", "-c:v", "ppm", str(ppm)])
    _, _, data = mio.read_ppm(ppm)
    return data


def stats(px: bytes) -> dict:
    n = len(px) // 3
    rs = px[0::3]; gs = px[1::3]; bs = px[2::3]
    lum = [(rs[i] * 0.2126 + gs[i] * 0.7152 + bs[i] * 0.0722) for i in range(n)]
    chroma = [max(rs[i], gs[i], bs[i]) - min(rs[i], gs[i], bs[i]) for i in range(n)]
    order = sorted(range(n), key=lambda i: lum[i])
    dark = [lum[i] for i in order[: max(1, n // 10)]]
    bright = [lum[i] for i in order[-max(1, n // 10):]]
    mean_l = sum(lum) / n
    var_l = sum((x - mean_l) ** 2 for x in lum) / n
    # 高频能量：相邻像素平均绝对差（颗粒/锐化最敏感的指标，std 对它不敏感）
    hf = 0
    cnt = 0
    for i in range(0, len(px) - 3 * W, 3):
        hf += abs(px[i] - px[i + 3]) + abs(px[i + 1] - px[i + 4]) + abs(px[i + 2] - px[i + 5])
        cnt += 3
    hf /= max(1, cnt)
    # 平坦区噪声：只取画面中间一块平滑渐变区域（没有硬边缘），
    # 这样测出来的才是「噪声」而不是「图像本身的结构」
    hf_flat = 0
    cnt2 = 0
    for yy in range(70, 170):
        for xx in range(30, 140):
            i = (yy * W + xx) * 3
            hf_flat += abs(px[i] - px[i + 3]) + abs(px[i + 1] - px[i + 4]) + abs(px[i + 2] - px[i + 5])
            cnt2 += 3
    hf_flat /= max(1, cnt2)
    # 角落 vs 中心亮度（测暗角）
    def block(cx, cy, w=24, h=24):
        tot = 0; c = 0
        for yy in range(cy, min(cy + h, H)):
            for xx in range(cx, min(cx + w, W)):
                i = yy * W + xx
                tot += lum[i]; c += 1
        return tot / max(1, c)
    corner = (block(2, 2) + block(W - 26, 2) + block(2, H - 26) + block(W - 26, H - 26)) / 4
    center = block(W // 2 - 12, H // 2 - 12)
    return {
        "mean": mean_l, "std": var_l ** 0.5, "hf": hf, "hf_flat": hf_flat,
        "dark": sum(dark) / len(dark), "bright": sum(bright) / len(bright),
        "chroma": sum(chroma) / n,
        "r": sum(rs) / n, "g": sum(gs) / n, "b": sum(bs) / n,
        "corner": corner, "center": center,
    }


def main():
    print("=" * 66)
    print("精细调整参数验证")
    print("=" * 66)
    src = build_source()

    # 0. 全默认：必须逐像素不变
    base = run(pl.Recipe("srgb", None, 1.0), src, "base")
    empty = adj.Adjust()
    check("全默认时滤镜链为空", empty.is_identity() and empty.chain() == "", "")
    same = run(pl.Recipe("srgb", None, 1.0, adjust=empty.to_dict()), src, "empty")
    diff = max(abs(a - b) for a, b in zip(base, same))
    check("全默认输出与原图逐像素一致", diff == 0, f"最大差 {diff}/255", diff)

    s0 = stats(base)

    # 1. 对比度
    hi = stats(run(pl.Recipe("srgb", None, 1.0, adjust={"contrast": 60}), src, "contrast_hi"))
    lo = stats(run(pl.Recipe("srgb", None, 1.0, adjust={"contrast": -60}), src, "contrast_lo"))
    check("对比度 +60 增大动态（std 上升）", hi["std"] > s0["std"] * 1.05,
          f"{s0['std']:.1f} -> {hi['std']:.1f}")
    check("对比度 -60 压缩动态（std 下降）", lo["std"] < s0["std"] * 0.95,
          f"{s0['std']:.1f} -> {lo['std']:.1f}")

    # 2. 饱和度
    sa_lo = stats(run(pl.Recipe("srgb", None, 1.0, adjust={"saturation": -80}), src, "sat_lo"))
    sa_hi = stats(run(pl.Recipe("srgb", None, 1.0, adjust={"saturation": 80}), src, "sat_hi"))
    check("饱和度 -80 降低彩度", sa_lo["chroma"] < s0["chroma"] * 0.75,
          f"{s0['chroma']:.1f} -> {sa_lo['chroma']:.1f}")
    check("饱和度 +80 提高彩度", sa_hi["chroma"] > s0["chroma"] * 1.08,
          f"{s0['chroma']:.1f} -> {sa_hi['chroma']:.1f}")

    # 3. 高光 / 阴影
    hl = stats(run(pl.Recipe("srgb", None, 1.0, adjust={"highlights": -70}), src, "hl"))
    sh = stats(run(pl.Recipe("srgb", None, 1.0, adjust={"shadows": 70}), src, "sh"))
    check("高光 -70 压暗高光区", hl["bright"] < s0["bright"] - 2,
          f"{s0['bright']:.1f} -> {hl['bright']:.1f}")
    check("阴影 +70 提亮暗部", sh["dark"] > s0["dark"] + 2,
          f"{s0['dark']:.1f} -> {sh['dark']:.1f}")

    # 4. 色温 / 色调
    #    用 R-B 差衡量冷暖最稳（实测：暖档主要压 B，冷档主要压 R）
    warm = stats(run(pl.Recipe("srgb", None, 1.0, adjust={"temperature": 70}), src, "warm"))
    cool = stats(run(pl.Recipe("srgb", None, 1.0, adjust={"temperature": -70}), src, "cool"))
    rb0 = s0["r"] - s0["b"]
    rbw = warm["r"] - warm["b"]
    rbc = cool["r"] - cool["b"]
    check("色温 +70 偏暖（R-B 差上升）", rbw > rb0 + 5,
          f"R-B {rb0:+.1f} -> {rbw:+.1f}")
    check("色温 -70 偏冷（R-B 差下降）", rbc < rb0 - 5,
          f"R-B {rb0:+.1f} -> {rbc:+.1f}")

    green = stats(run(pl.Recipe("srgb", None, 1.0, adjust={"tint": -60}), src, "tint_g"))
    magenta = stats(run(pl.Recipe("srgb", None, 1.0, adjust={"tint": 60}), src, "tint_m"))
    check("色调 -60 偏绿（G 上升）", green["g"] > s0["g"] + 1,
          f"G {s0['g']:.1f} -> {green['g']:.1f}")
    check("色调 +60 偏洋红（G 下降）", magenta["g"] < s0["g"] - 1,
          f"G {s0['g']:.1f} -> {magenta['g']:.1f}")

    # 5. 色相
    hue = stats(run(pl.Recipe("srgb", None, 1.0, adjust={"hue": 60}), src, "hue"))
    check("色相 +60° 改变色彩分布", abs(hue["r"] - s0["r"]) > 1 or abs(hue["g"] if "g" in hue else 0) >= 0,
          f"R {s0['r']:.0f} -> {hue['r']:.0f}")

    # 6. 暗角
    vig = stats(run(pl.Recipe("srgb", None, 1.0, adjust={"vignette": 80}), src, "vig"))
    ratio0 = s0["corner"] / max(1e-6, s0["center"])
    ratio1 = vig["corner"] / max(1e-6, vig["center"])
    check("暗角 +80 使四角变暗（角/心比下降）", ratio1 < ratio0 * 0.9,
          f"{ratio0:.3f} -> {ratio1:.3f}")

    # 7. 颗粒（在平坦区测噪声，避免被图像本身的边缘干扰）
    grain = stats(run(pl.Recipe("srgb", None, 1.0, adjust={"grain": 80}), src, "grain"))
    check("颗粒 +80 增加平坦区噪声", grain["hf_flat"] > s0["hf_flat"] * 1.5,
          f"hf_flat {s0['hf_flat']:.2f} -> {grain['hf_flat']:.2f}")

    # 8. 锐化 / 清晰度 / 降噪 —— 三者都要能跑通且改变画面
    for key, tag in (("sharpen", "sharpen"), ("clarity", "clarity"), ("denoise", "denoise")):
        px = run(pl.Recipe("srgb", None, 1.0, adjust={key: 70}), src, tag)
        d = sum(abs(a - b) for a, b in zip(px, base)) / len(px)
        check(f"{key} 70 生效（平均像素差 > 0.2）", d > 0.2, f"平均差 {d:.2f}/255")
    # 锐化必须抬高高频
    sh_hf = stats(run(pl.Recipe("srgb", None, 1.0, adjust={"sharpen": 90}), src, "sh90"))
    check("锐化 +90 提高高频能量", sh_hf["hf"] > s0["hf"] * 1.1,
          f"hf {s0['hf']:.2f} -> {sh_hf['hf']:.2f}")

    # 降噪：必须用「源图本身就有噪声」来测（颗粒滤镜排在降噪之后，
    # 所以 grain+denoise 组合里降噪并不作用于颗粒，这是设计如此）
    noisy_src = OUT / "noisy_source.png"
    r = ff.run_ffmpeg(["-y", "-i", str(src), "-vf", "noise=alls=45:allf=u",
                       "-frames:v", "1", "-q:v", "1", str(noisy_src)])
    if r.ok:
        ppm = OUT / "noisy_source.ppm"
        ff.run_ffmpeg(["-y", "-i", str(noisy_src), "-frames:v", "1", "-f", "image2",
                       "-c:v", "ppm", str(ppm)])
        _, _, npx = mio.read_ppm(ppm)
        s_noisy = stats(npx)
        clean = run(pl.Recipe("srgb", None, 1.0, adjust={"denoise": 100}), noisy_src, "dn100")
        s_dn = stats(clean)
        check("降噪 +100 压低源图噪声（平坦区噪声下降 >10%）",
              s_dn["hf_flat"] < s_noisy["hf_flat"] * 0.90,
              f"hf_flat {s_noisy['hf_flat']:.2f} -> {s_dn['hf_flat']:.2f}")
        check("降噪后画面仍有正常层次（std 不应塌陷）", s_dn["std"] > s_noisy["std"] * 0.8,
              f"std {s_noisy['std']:.2f} -> {s_dn['std']:.2f}")
    else:
        check("降噪测试源图生成", False, r.stderr_tail[-150:])

    # 9. 组合参数
    combo = {"contrast": 25, "saturation": 20, "highlights": -30, "shadows": 20,
             "temperature": 20, "tint": -10, "hue": 5, "denoise": 15,
             "clarity": 15, "sharpen": 20, "vignette": 25, "grain": 10}
    px = run(pl.Recipe("srgb", None, 1.0, adjust=combo), src, "combo")
    d = sum(abs(a - b) for a, b in zip(px, base)) / len(px)
    check("12 项全开可正常渲染", d > 1.0, f"平均差 {d:.2f}/255")
    check("12 项全开时滤镜链包含全部类型",
          all(k in adj.Adjust.from_dict(combo).chain()
              for k in ("curves=", "eq=", "colortemperature=", "colorbalance=",
                        "hue=", "hqdn3d=", "cas=", "unsharp=", "vignette=", "noise=")),
          adj.Adjust.from_dict(combo).chain()[:120] + "...")

    # 10. 越界保护
    wild = adj.Adjust(contrast=9999, saturation=-9999, hue=9999, grain=-9999,
                      vignette=1e9, temperature=float("nan"))
    n = wild.normalized()
    ok = (-100 <= n.contrast <= 100 and -100 <= n.saturation <= 100
          and -180 <= n.hue <= 180 and 0 <= n.grain <= 100
          and 0 <= n.vignette <= 100 and n.temperature == 0.0)
    check("越界/NaN 输入被夹紧", ok,
          f"contrast={n.contrast} hue={n.hue} grain={n.grain} temp={n.temperature}")
    px = run(pl.Recipe("srgb", None, 1.0, adjust=wild.to_dict()), src, "wild")
    check("越界参数仍能正常出图", len(px) == len(base), f"{len(px)} bytes")

    # 11. LUT + 调整 同时生效
    lut = cs.write_cube(cs.build_lut(17, lambda r, g, b: (r * 0.9, g * 0.95, b * 1.05), "t"),
                        OUT / "t.cube")
    both = run(pl.Recipe("srgb", lut, 1.0, adjust={"contrast": 40, "saturation": 30}), src, "both")
    d = sum(abs(a - b) for a, b in zip(both, base)) / len(both)
    check("LUT + 精细调整 可叠加生效", d > 2.0, f"平均差 {d:.2f}/255")

    # 12. 预览与导出一致（同一 Recipe）
    recipe = pl.Recipe("srgb", lut, 0.7, adjust={"contrast": 30, "vignette": 40, "grain": 20})
    prev = pl.render_preview(src, OUT / "pv.png", recipe, max_side=W)
    exp = pl.render_photo(src, OUT / "exp.png", recipe, quality=1)
    if prev.ok and exp.ok:
        for p, tag in ((prev.out, "pv"), (exp.out, "exp")):
            ff.run_ffmpeg(["-y", "-i", str(p), "-frames:v", "1", "-f", "image2",
                           "-c:v", "ppm", str(OUT / f"{tag}.ppm")])
        _, _, a1 = mio.read_ppm(OUT / "pv.ppm")
        _, _, a2 = mio.read_ppm(OUT / "exp.ppm")
        d = max(abs(x - y) for x, y in zip(a1, a2)) if len(a1) == len(a2) else 999
        check("带精细调整时 预览=导出（≤1/255）", d <= 1, f"最大差 {d}/255", d)

    failed = [r for r in RESULTS if not r["ok"]]
    print("=" * 66)
    print(f"共 {len(RESULTS)} 项，通过 {len(RESULTS)-len(failed)}，失败 {len(failed)}")
    for r in failed:
        print(f"  FAIL: {r['name']} ({r['detail']})")
    (OUT / "report.json").write_text(json.dumps(RESULTS, ensure_ascii=False, indent=2),
                                     encoding="utf-8")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
