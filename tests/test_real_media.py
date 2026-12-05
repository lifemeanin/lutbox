# -*- coding: utf-8 -*-
"""用真实 a6400 素材验证：ARW 解析、内嵌预览提取、预览/导出色彩一致性。

这是「模拟验证」的最后一块：前面都用合成素材，这里用用户自己相机拍的
真实文件（只读，绝不修改原文件）。
"""
from __future__ import annotations

import glob
import json
import shutil
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "src"))

from core import colorscience as cs
from core import ffmpeg as ff
from core import mediaio as mio
from core import pipeline as pl
from core import rawdecoder as rd

OUT = HERE / "out" / "real"
OUT.mkdir(parents=True, exist_ok=True)
RESULTS: list[dict] = []

# 样片目录：可用 LUTBOX_SAMPLE_DIR 覆盖；没有样片时相关套件自动跳过
sys.path.insert(0, str(HERE))
from sample_media import sample_dir  # noqa: E402

ARW_DIR = sample_dir()


def check(name: str, ok: bool, detail: str = "", value=None):
    RESULTS.append({"name": name, "ok": bool(ok), "detail": detail, "value": value})
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"  ({detail})" if detail else ""))


def find_arw() -> Path | None:
    if not ARW_DIR.is_dir():
        return None
    files = sorted(ARW_DIR.glob("*.ARW"))
    return files[0] if files else None


def mean_brightness(p: Path) -> float:
    dst = OUT / "_m.ppm"
    ff.run_ffmpeg(["-y", "-i", str(p), "-frames:v", "1", "-vf",
                   "scale=16:16:flags=area", "-f", "image2", "-c:v", "ppm", str(dst)])
    _, _, px = mio.read_ppm(dst)
    return sum(px) / len(px) / 255


def main():
    print("=" * 62)
    print("LUTBox 真实 a6400 素材验证")
    print("=" * 62)
    arw = find_arw()
    if arw is None:
        print(f"跳过：{ARW_DIR} 下没有 .ARW 文件")
        return 0

    print(f"素材: {arw}")
    t0 = time.time()
    info = rd.read_raw_info(arw)
    dt = time.time() - t0
    check("ARW 结构解析成功", not info.error or bool(info.previews),
          f"{info.title} {dt*1000:.0f}ms {('| ' + info.error) if info.error else ''}")
    check("识别为索尼相机", "SONY" in info.make.upper(), f"make={info.make!r} model={info.model!r}")
    check("找到内嵌预览图", bool(info.previews),
          f"{len(info.previews)} 张, 最大 {info.previews[0].length/1024:.0f}KB"
          if info.previews else "无")

    if not info.previews:
        _report()
        return 1

    # 提取预览
    t0 = time.time()
    prev_jpg = rd.extract_preview(arw, OUT / "arw_preview.jpg", info)
    dt = time.time() - t0
    check("提取内嵌预览", prev_jpg is not None and prev_jpg.exists(),
          f"{dt*1000:.0f}ms {prev_jpg.stat().st_size/1024:.0f}KB" if prev_jpg else "失败")
    if not prev_jpg:
        _report()
        return 1

    pw, ph = pl.image_size(prev_jpg)
    check("预览图可解码", pw > 0 and ph > 0, f"{pw}x{ph}")

    # 原图与恒等 LUT 输出应当非常接近
    ident = cs.write_cube(cs.identity_lut(33), OUT / "identity.cube")
    r0 = pl.render_photo(prev_jpg, OUT / "arw_identity.png",
                         pl.Recipe("srgb", ident, 1.0))
    check("真实照片走恒等 LUT 导出", r0.ok and r0.out is not None,
          f"{r0.seconds:.2f}s {r0.width}x{r0.height}")

    # 套一个可见的风格 LUT，确认画面确有变化（不是空转）
    style = cs.build_lut(33, lambda r, g, b: (
        min(1.0, r * 1.06 + 0.012),
        min(1.0, g ** 1.04),
        min(1.0, b * 0.92 + 0.004)), "fuji_warmish")
    style_p = cs.write_cube(style, OUT / "style_warm.cube")
    r1 = pl.render_photo(prev_jpg, OUT / "arw_style.jpg",
                         pl.Recipe("srgb", style_p, 1.0), quality=1)
    check("真实照片套风格 LUT 导出", r1.ok and r1.out is not None,
          f"{r1.seconds:.2f}s {r1.width}x{r1.height}")

    if r1.ok:
        b0 = mean_brightness(prev_jpg)
        b1 = mean_brightness(r1.out)
        check("风格 LUT 确实改变了画面", abs(b1 - b0) > 0.002,
              f"原 {b0:.4f} -> {b1:.4f}")

    # 真实照片的预览/导出一致性（用同尺寸预览）
    rp = pl.render_preview(prev_jpg, OUT / "arw_prev.png",
                           pl.Recipe("srgb", style_p, 0.7), max_side=max(pw, ph))
    re_ = pl.render_photo(prev_jpg, OUT / "arw_exp.png",
                          pl.Recipe("srgb", style_p, 0.7))
    if rp.ok and re_.ok:
        d = _diff(rp.out, re_.out)
        check("真实照片：预览=导出 (≤1/255)", d <= 1, f"最大差值 {d}/255", d)

    # 批量处理速度（取 3 个文件）
    files = sorted(ARW_DIR.glob("*.ARW"))[:3]
    t0 = time.time()
    n = 0
    for f in files:
        ii = rd.read_raw_info(f)
        pj = rd.extract_preview(f, OUT / f"batch_{n}.jpg", ii)
        if pj:
            pl.render_photo(pj, OUT / f"batch_{n}_graded.jpg",
                            pl.Recipe("srgb", style_p, 1.0), quality=1)
            n += 1
    dt = time.time() - t0
    if n:
        check(f"批量处理 {n} 张真实 ARW", n == len(files),
              f"总 {dt:.1f}s，平均 {dt/n:.2f}s/张（含提取+调色+导出）")

    _report()
    return 0 if all(r["ok"] for r in RESULTS) else 1


def _diff(a: Path, b: Path) -> int:
    def ppm(p: Path) -> bytes:
        dst = OUT / f"_d_{p.stem}.ppm"
        ff.run_ffmpeg(["-y", "-i", str(p), "-frames:v", "1", "-f", "image2",
                       "-c:v", "ppm", str(dst)])
        _, _, px = mio.read_ppm(dst)
        return px
    pa, pb = ppm(a), ppm(b)
    return 999 if len(pa) != len(pb) else max(abs(x - y) for x, y in zip(pa, pb))


def _report():
    failed = [r for r in RESULTS if not r["ok"]]
    print("=" * 62)
    print(f"共 {len(RESULTS)} 项，通过 {len(RESULTS)-len(failed)}，失败 {len(failed)}")
    for r in failed:
        print(f"  FAIL: {r['name']} ({r['detail']})")
    (OUT / "report.json").write_text(json.dumps(RESULTS, ensure_ascii=False, indent=2),
                                     encoding="utf-8")
    print(f"报告 -> {OUT / 'report.json'}")


if __name__ == "__main__":
    sys.exit(main())
