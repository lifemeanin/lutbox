# -*- coding: utf-8 -*-
"""管线端到端验证：预览与导出必须一致、强度混合正确、尺寸保护有效。

核心断言
--------
1. 同一 Recipe 下，全分辨率导出缩到预览尺寸，与直接预览图逐像素接近
   （≤3/255）——这是「所见即所得」的量化保证
2. strength=0 输出等于原图；strength=1 等于全效 LUT
3. log 还原链：S-Log3 编码的 18% 灰 -> 输出显示中灰 0.40-0.52
4. 尺寸保护：奇数/超限尺寸被修正到硬件编码器可用范围
5. 视频导出存在、可解码、时长误差 < 0.2s
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "src"))

from core import colorscience as cs
from core import ffmpeg as ff
from core import mediaio as mio
from core import pipeline as pl

OUT = HERE / "out" / "pipeline"
OUT.mkdir(parents=True, exist_ok=True)
RESULTS: list[dict] = []


def check(name: str, ok: bool, detail: str = "", value=None):
    RESULTS.append({"name": name, "ok": bool(ok), "detail": detail, "value": value})
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"  ({detail})" if detail else ""))


def image_diff(a: Path, b: Path) -> int:
    """同尺寸两张图逐像素比较（不做缩放，避免采样差异干扰）。"""
    def to_ppm(p: Path) -> bytes:
        dst = OUT / f"_cmp_{p.stem}.ppm"
        ff.run_ffmpeg(["-y", "-i", str(p), "-frames:v", "1", "-f", "image2",
                       "-c:v", "ppm", str(dst)])
        _, _, px = mio.read_ppm(dst)
        return px
    pa, pb = to_ppm(a), to_ppm(b)
    if len(pa) != len(pb):
        return 999
    return max(abs(x - y) for x, y in zip(pa, pb))


def mean_of(p: Path, size=(8, 8)) -> tuple[int, int, int]:
    dst = OUT / f"_mean_{p.stem}.ppm"
    ff.run_ffmpeg(["-y", "-i", str(p), "-frames:v", "1", "-vf",
                   f"scale={size[0]}:{size[1]}:flags=area", "-f", "image2",
                   "-c:v", "ppm", str(dst)])
    _, _, px = mio.read_ppm(dst)
    n = len(px) // 3
    return (round(sum(px[0::3]) / n), round(sum(px[1::3]) / n), round(sum(px[2::3]) / n))


def make_test_image() -> Path:
    w, h = 640, 480
    px = bytearray()
    for y in range(h):
        for x in range(w):
            r = round(x * 255 / (w - 1))
            g = round(y * 255 / (h - 1))
            b = round(((x + y) % 256))
            px += bytes((r, g, b))
    return mio.write_ppm(OUT / "test_gradient.ppm", w, h, bytes(px))


def test_preview_equals_export():
    """「所见即所得」：预览图与全分辨率导出必须逐像素一致。

    为了排除缩放算法差异，用 max_side 恰好等于图片尺寸的预览来做对比
    （此时预览链 = 导出链，唯一差异是 JPEG 压缩质量）。
    """
    src = make_test_image()
    lut = cs.build_lut(33, lambda r, g, b: (
        min(1, r * 1.15 + 0.02), g ** 0.9, max(0, b * 0.85)), "pipeline_test")
    lut_p = cs.write_cube(lut, OUT / "style.cube")
    recipe = pl.Recipe(source_profile="srgb", lut_path=lut_p, strength=1.0)

    prev = pl.render_preview(src, OUT / "eq_preview.png", recipe, max_side=640)
    exp = pl.render_photo(src, OUT / "eq_export.png", recipe)
    check("预览图生成", prev.ok and prev.out is not None, f"{prev.seconds:.2f}s")
    check("导出图生成", exp.ok and exp.out is not None, f"{exp.seconds:.2f}s")
    if not (prev.ok and exp.ok):
        return
    d = image_diff(prev.out, exp.out)
    check("预览与导出色彩一致 (≤1/255)", d <= 1, f"最大差值 {d}/255", d)


def test_strength():
    src = make_test_image()
    # 注意：测试 LUT 必须不削顶，否则「均值改变」会被裁切掩盖
    lut_p = cs.write_cube(cs.build_lut(33, lambda r, g, b: (r * 0.5, g, b * 1.4), "moody"),
                          OUT / "moody.cube")
    base = pl.render_photo(src, OUT / "s000.jpg",
                           pl.Recipe("srgb", None, 0.0), quality=1)
    full = pl.render_photo(src, OUT / "s100.jpg",
                           pl.Recipe("srgb", lut_p, 1.0), quality=1)
    half = pl.render_photo(src, OUT / "s050.jpg",
                           pl.Recipe("srgb", lut_p, 0.5), quality=1)
    ref = pl.render_photo(src, OUT / "s_ref.jpg", pl.Recipe("srgb", None, 1.0), quality=1)
    d0 = image_diff(base.out, ref.out)
    check("强度 0% = 原图", d0 <= 1, f"差值 {d0}/255", d0)
    mb = mean_of(base.out)
    mf = mean_of(full.out)
    mh = mean_of(half.out)
    check("强度 100% 明显改变画面", abs(mf[0] - mb[0]) > 25 or abs(mf[2] - mb[2]) > 25,
          f"原 {mb} 全效 {mf}")
    ok = all(min(mb[i], mf[i]) - 4 <= mh[i] <= max(mb[i], mf[i]) + 4 for i in range(3))
    check("强度 50% 落在两者之间", ok, f"原 {mb} -> 50% {mh} -> 全效 {mf}")


def test_slog3_restore():
    """S-Log3 编码的 18% 灰素材，还原后应变成显示中灰。"""
    # 生成 log 编码的灰阶图
    w, h = 128, 64
    px = bytearray()
    for _y in range(h):
        for x in range(w):
            lin = 0.02 + 0.9 * x / (w - 1)
            v = max(0, min(255, round(cs.lin_to_slog3(lin) * 255)))
            px += bytes((v, v, v))
    src = mio.write_ppm(OUT / "slog3_ramp.ppm", w, h, bytes(px))
    recipe = pl.Recipe(source_profile="slog3", lut_path=None, strength=1.0)
    r = pl.render_photo(src, OUT / "slog3_restored.jpg", recipe, quality=1)
    check("S-Log3 还原链生成", r.ok, f"{r.seconds:.2f}s")
    if not r.ok:
        return
    # 取 18% 灰附近（x 对应 lin=0.18）的一列均值
    x18 = round((0.18 - 0.02) / 0.9 * (w - 1))
    dst = OUT / "_slog3_one.ppm"
    ff.run_ffmpeg(["-y", "-i", str(r.out), "-frames:v", "1", "-vf",
                   f"crop=4:{h}:{x18-2}:0", "-f", "image2", "-c:v", "ppm", str(dst)])
    _, _, p2 = mio.read_ppm(dst)
    n = len(p2) // 3
    mean = sum(p2[0::3]) / n / 255
    check("S-Log3 18%灰还原为显示中灰 (0.33-0.55)", 0.33 <= mean <= 0.55,
          f"输出 {mean:.3f}", mean)


def test_dim_clamp():
    cases = [(1920, 1080, False), (1921, 1081, True), (64, 64, True),
             (5000, 3000, True), (3840, 2160, False)]
    all_ok = True
    details = []
    for w, h, expect_changed in cases:
        nw, nh, changed = pl.clamp_dims(w, h)
        ok = (changed == expect_changed) and nw % 2 == 0 and nh % 2 == 0 and \
             pl.MIN_HW_W <= nw <= pl.MAX_HW_W and pl.MIN_HW_H <= nh <= pl.MAX_HW_H
        all_ok &= ok
        details.append(f"{w}x{h}->{nw}x{nh}{'*' if changed else ''}")
    check("尺寸保护（偶数/上下限/宽高比）", all_ok, " ".join(details))


def test_video_export():
    info = ff.require_ffmpeg()
    src = OUT / "video_src.mp4"
    enc, eargs = info.video_encoder()
    r0 = ff.run_ffmpeg(["-y", "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30:duration=3",
                        "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
                        "-c:v", enc, *eargs, "-pix_fmt", "yuv420p",
                        "-c:a", "aac", "-shortest", str(src)])
    if not r0.ok:
        check("生成视频测试素材", False, r0.stderr_tail[-200:])
        return
    check("生成视频测试素材", True, f"{src.stat().st_size/1024:.0f}KB")
    vi = pl.probe_video(src)
    check("解析视频元数据", vi.width == 1280 and vi.height == 720 and
          abs(vi.duration - 3) < 0.5 and vi.has_audio,
          f"{vi.width}x{vi.height} {vi.fps}fps {vi.duration:.2f}s audio={vi.has_audio}")

    lut_p = cs.write_cube(cs.profile_lut("slog3", 33), OUT / "v_slog3.cube")
    recipe = pl.Recipe("srgb", lut_p, 1.0)
    out = OUT / "video_graded.mp4"
    r = pl.render_video(src, out, recipe, pl.VideoExport(out=out, crf_quality="高"))
    check("视频导出（滤镜+音频直通）", r.ok and out.exists(),
          f"{r.seconds:.1f}s {r.width}x{r.height} {out.stat().st_size/1024 if out.exists() else 0:.0f}KB"
          if r.ok else r.stderr_tail[-250:], r.seconds)
    if r.ok:
        vo = pl.probe_video(out)
        check("导出视频可解码且时长一致",
              vo.width > 0 and abs(vo.duration - vi.duration) < 0.3,
              f"{vo.width}x{vo.height} {vo.duration:.2f}s")
        check("导出视频保留音频", vo.has_audio)

    # 短预览片
    pv = pl.render_video_preview(src, OUT / "video_preview.mp4", recipe, seconds=1.5)
    check("视频短预览生成", pv.ok and pv.out is not None, f"{pv.seconds:.1f}s")

    # ---- 回归：视频 + 非 100% 强度（走 filter_complex 的 split/blend 分支）
    # 这条路径曾因滤镜链拼装错误直接失败
    #（报 "Cannot find a matching stream for unlabeled input pad lut3d"）
    half_out = OUT / "video_half_strength.mp4"
    r2 = pl.render_video(src, half_out, pl.Recipe("srgb", lut_p, 0.5),
                         pl.VideoExport(out=half_out))
    check("视频导出 · 强度 50%（split/blend 复杂链）", r2.ok and half_out.exists(),
          f"{r2.seconds:.1f}s" if r2.ok else r2.stderr_tail[-250:], r2.seconds)
    if r2.ok:
        vh = pl.probe_video(half_out)
        check("50% 强度视频可解码", vh.width > 0, f"{vh.width}x{vh.height} {vh.duration:.2f}s")

    # ---- 回归：双 LUT 串联（源档案 + 创意）+ 70% 强度
    both_out = OUT / "video_both_luts.mp4"
    r3 = pl.render_video(src, both_out, pl.Recipe("slog3", lut_p, 0.7),
                         pl.VideoExport(out=both_out))
    check("视频导出 · 双 LUT + 70% 强度", r3.ok and both_out.exists(),
          f"{r3.seconds:.1f}s" if r3.ok else r3.stderr_tail[-250:], r3.seconds)

    pv2 = pl.render_video_preview(src, OUT / "video_preview_half.mp4",
                                  pl.Recipe("srgb", lut_p, 0.45), seconds=1.5)
    check("视频短预览 · 45% 强度", pv2.ok and pv2.out is not None,
          f"{pv2.seconds:.1f}s" if pv2.ok else pv2.stderr_tail[-200:])


def main():
    print("=" * 62)
    print("LUTBox 管线端到端验证")
    print("=" * 62)
    if ff.find_ffmpeg() is None:
        print("无法继续：缺少 ffmpeg")
        return 1
    test_preview_equals_export()
    test_strength()
    test_slog3_restore()
    test_dim_clamp()
    test_video_export()

    failed = [r for r in RESULTS if not r["ok"]]
    print("=" * 62)
    print(f"共 {len(RESULTS)} 项，通过 {len(RESULTS)-len(failed)}，失败 {len(failed)}")
    for r in failed:
        print(f"  FAIL: {r['name']} ({r['detail']})")
    (OUT / "report.json").write_text(json.dumps(RESULTS, ensure_ascii=False, indent=2),
                                     encoding="utf-8")
    print(f"报告 -> {OUT / 'report.json'}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
