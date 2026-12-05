# -*- coding: utf-8 -*-
"""验证 RAW 亮度对齐：补偿后与相机 JPEG 的差距应显著缩小。"""
from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "src"))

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


def mean_rgb(p: Path, side=64):
    dst = OUT / f"_mm_{p.stem}.ppm"
    ff.run_ffmpeg(["-y", "-i", str(p), "-frames:v", "1", "-vf",
                   f"scale={side}:{side}:flags=area", "-f", "image2", "-c:v", "ppm", str(dst)])
    _, _, px = mio.read_ppm(dst)
    n = len(px) // 3
    return (sum(px[0::3]) / n, sum(px[1::3]) / n, sum(px[2::3]) / n)


def main():
    print("=" * 62)
    print("RAW 亮度对齐验证")
    print("=" * 62)
    files = sorted(ARW_DIR.glob("*.ARW"))
    if not files:
        print("跳过")
        return 0
    arw = files[0]
    print(f"素材: {arw.name}\n")

    ref = rd.extract_preview(arw, OUT / "ref2.jpg")
    m_ref = mean_rgb(ref)
    print(f"相机 JPEG 均值: ({m_ref[0]:.1f}, {m_ref[1]:.1f}, {m_ref[2]:.1f})")

    # 不补偿
    p0 = rd.decode_full_raw(arw, OUT / "no_match.jpg", match_camera=False)
    m0 = mean_rgb(p0)
    d0 = max(abs(m0[i] - m_ref[i]) for i in range(3))
    print(f"不补偿     均值: ({m0[0]:.1f}, {m0[1]:.1f}, {m0[2]:.1f})  差 {d0:.1f}/255")

    # 自动补偿
    gain = rd.camera_brightness_gain(arw)
    print(f"自动增益: {gain:.3f}")
    p1 = rd.decode_full_raw(arw, OUT / "matched.jpg", match_camera=True)
    m1 = mean_rgb(p1)
    d1 = max(abs(m1[i] - m_ref[i]) for i in range(3))
    print(f"自动补偿   均值: ({m1[0]:.1f}, {m1[1]:.1f}, {m1[2]:.1f})  差 {d1:.1f}/255")

    check("自动增益在合理范围", 0.6 <= gain <= 2.5, f"{gain:.3f}")
    check("补偿后与相机 JPEG 的亮度差显著缩小", d1 < d0 * 0.6,
          f"{d0:.1f} -> {d1:.1f}/255（改善 {(1-d1/d0)*100:.0f}%）", (d0, d1))
    check("补偿后绝对差 < 10/255", d1 < 10, f"{d1:.1f}/255", d1)

    # 全分辨率 + 补偿 + 套 LUT 的完整链路
    # 取任意一个内置 LUT（内置风格命名会变，不写死文件名）
    _cubes = sorted((ROOT / "lutbox-data" / "luts" / "lutbox").glob("*.cube"))
    lut = _cubes[0] if _cubes else None
    full = rd.decode_full_raw(arw, OUT / "full_matched.jpg")
    if full and lut is not None and lut.exists():
        w, h = pl.image_size(full)
        r = pl.render_photo(full, OUT / "full_graded.jpg",
                            pl.Recipe("srgb", lut, 0.85), quality=2)
        check("全 RAW(6024x4024) + 亮度对齐 + LUT 出片", r.ok,
              f"{w}x{h}  {r.seconds:.2f}s")
        check("输出尺寸为全分辨率", w >= 6000 and h >= 4000, f"{w}x{h}")

    failed = [r for r in RESULTS if not r["ok"]]
    print("\n" + "=" * 62)
    print(f"共 {len(RESULTS)} 项，通过 {len(RESULTS)-len(failed)}，失败 {len(failed)}")
    for r in failed:
        print(f"  FAIL: {r['name']} ({r['detail']})")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
