# -*- coding: utf-8 -*-
"""全 RAW 解码 vs 内嵌预览：质量、速度、色彩一致性对比。

要回答的核心问题：
1. 全 RAW 解码出来像不像相机自己出的 JPEG？
2. no_auto_bright 该开还是关？
3. 速度能不能接受？
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "src"))

import numpy as np
import rawpy
from PIL import Image

from core import ffmpeg as ff
from core import mediaio as mio
from core import pipeline as pl
from core import rawdecoder as rd

OUT = HERE / "out" / "raw_full"
OUT.mkdir(parents=True, exist_ok=True)
# 样片目录：可用 LUTBOX_SAMPLE_DIR 覆盖；没有样片时相关套件自动跳过
sys.path.insert(0, str(HERE))
from sample_media import sample_dir  # noqa: E402

ARW_DIR = sample_dir()
RESULTS = []


def check(name, ok, detail="", value=None):
    RESULTS.append({"name": name, "ok": bool(ok), "detail": detail, "value": value})
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"  ({detail})" if detail else ""))


def small_mean(p: Path, side=64):
    dst = OUT / f"_m_{p.stem}_{side}.ppm"
    ff.run_ffmpeg(["-y", "-i", str(p), "-frames:v", "1", "-vf",
                   f"scale={side}:{side}:flags=area", "-f", "image2", "-c:v", "ppm", str(dst)])
    _, _, px = mio.read_ppm(dst)
    n = len(px) // 3
    return (sum(px[0::3]) / n, sum(px[1::3]) / n, sum(px[2::3]) / n)


def main():
    print("=" * 64)
    print("全 RAW 解码质量对比")
    print("=" * 64)
    files = sorted(ARW_DIR.glob("*.ARW"))
    if not files:
        print("跳过：没有 ARW")
        return 0
    arw = files[0]
    print(f"素材: {arw.name}  {arw.stat().st_size/1048576:.1f}MB\n")

    # 相机自己的 JPEG（内嵌预览）作为参照
    ref = rd.extract_preview(arw, OUT / "ref_camera.jpg")
    rw, rh = pl.image_size(ref)
    m_ref = small_mean(ref)
    print(f"相机内嵌预览: {rw}x{rh}  均值 RGB=({m_ref[0]:.1f},{m_ref[1]:.1f},{m_ref[2]:.1f})\n")

    # 三种解码参数对比
    variants = [
        ("A 默认(自动亮度)", dict(no_auto_bright=False, gamma=(2.222, 4.5))),
        ("B 关闭自动亮度", dict(no_auto_bright=True, gamma=(2.222, 4.5))),
        ("C 线性伽马+自动", dict(no_auto_bright=False, gamma=(1, 1))),
    ]
    results = {}
    for label, kw in variants:
        t0 = time.time()
        with rawpy.imread(str(arw)) as raw:
            rgb = raw.postprocess(use_camera_wb=True, output_bps=8,
                                  output_color=rawpy.ColorSpace.sRGB, **kw)
        dt = time.time() - t0
        p = OUT / f"decode_{label[0]}.jpg"
        Image.fromarray(rgb, "RGB").save(p, quality=95, subsampling=0)
        m = small_mean(p)
        diff = max(abs(m[i] - m_ref[i]) for i in range(3))
        results[label] = (diff, dt, m, p)
        print(f"{label:16s} {dt:5.2f}s  均值=({m[0]:5.1f},{m[1]:5.1f},{m[2]:5.1f})  "
              f"与相机差 {diff:5.1f}/255")
    print()

    # 选最接近相机的那个
    best = min(results.items(), key=lambda kv: kv[1][0])
    check(f"存在与相机渲染接近的解码参数（最佳: {best[0]}，差 {best[1][0]:.1f}）",
          best[1][0] < 30, f"最佳差 {best[1][0]:.1f}/255", best[1][0])

    # 全尺寸解码速度
    t0 = time.time()
    with rawpy.imread(str(arw)) as raw:
        rgb_full = raw.postprocess(use_camera_wb=True, output_bps=8,
                                   no_auto_bright=False, gamma=(2.222, 4.5),
                                   output_color=rawpy.ColorSpace.sRGB,
                                   demosaic_algorithm=rawpy.DemosaicAlgorithm.AHD)
    t_full = time.time() - t0
    h, w = rgb_full.shape[:2]
    check("全分辨率解码 (6024x4024)", w >= 6000 and h >= 4000, f"{w}x{h}  {t_full:.2f}s")
    check("全解码耗时 < 5s", t_full < 5.0, f"{t_full:.2f}s", t_full)

    # 用项目自己的接口解码（走 decode_full_raw）
    t0 = time.time()
    via_api = rd.decode_full_raw(arw, OUT / "api_full.jpg")
    t_api = time.time() - t0
    check("decode_full_raw 接口可用", via_api is not None and via_api.exists(),
          f"{t_api:.2f}s  {via_api.stat().st_size/1048576:.1f}MB" if via_api else "失败")

    # 预览尺寸版（半尺寸解码）
    t0 = time.time()
    prev_api = rd.decode_full_raw(arw, OUT / "api_preview.jpg", max_side=1600)
    t_prev = time.time() - t0
    check("预览尺寸解码（半尺寸+缩放）明显更快", t_prev < t_api,
          f"预览 {t_prev:.2f}s vs 全量 {t_api:.2f}s", t_prev)

    # 关键：全 RAW 出片后套 LUT 能否正常工作
    # 取任意一个内置 LUT（内置风格命名会变，不写死文件名）
    _cubes = sorted((ROOT / "lutbox-data" / "luts" / "lutbox").glob("*.cube"))
    lut = _cubes[0] if _cubes else None
    if via_api and lut is not None and lut.exists():
        r = pl.render_photo(via_api, OUT / "graded_full.jpg",
                            pl.Recipe("srgb", lut, 0.85), quality=2)
        gw, gh = r.width, r.height
        check("全 RAW 照片套 LUT 导出", r.ok and r.out is not None,
              f"{gw}x{gh}  {r.seconds:.2f}s")

    # 对比信息表
    print("\n--- 分辨率对比 ---")
    print(f"  内嵌预览   : {rw} x {rh}   ({rw*rh/1e6:.1f} MP)")
    print(f"  全 RAW 解码: {w} x {h}   ({w*h/1e6:.1f} MP)")
    print(f"  像素数量倍数: {(w*h)/(rw*rh):.2f}x")

    failed = [r for r in RESULTS if not r["ok"]]
    print("\n" + "=" * 64)
    print(f"共 {len(RESULTS)} 项，通过 {len(RESULTS)-len(failed)}，失败 {len(failed)}")
    for r in failed:
        print(f"  FAIL: {r['name']} ({r['detail']})")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
