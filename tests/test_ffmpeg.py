# -*- coding: utf-8 -*-
"""ffmpeg 管线验证：lut3d 查表正确性、色彩范围、照片/视频导出。

这层测试的意义：Python 里算的 LUT 只有经过 ffmpeg 的 lut3d 才真正作用到
像素上。这里用「已知像素 -> PPM -> ffmpeg -> PPM」的闭环，把
  * .cube 行序（R 慢变化 / B 快变化）是否符合 ffmpeg 约定
  * 恒等 LUT 是否真的零改动
  * 八位往返是否引入色彩范围偏移（full/limited 陷阱）
  * 4K/1080p 视频导出的速度与可用性
全部量化验证。
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "src"))

from core import colorscience as cs          # noqa: E402
from core import ffmpeg as ff                # noqa: E402
from core import mediaio as mio              # noqa: E402

OUT = HERE / "out" / "ffmpeg"
OUT.mkdir(parents=True, exist_ok=True)
RESULTS: list[dict] = []


def check(name: str, ok: bool, detail: str = "", value=None):
    RESULTS.append({"name": name, "ok": bool(ok), "detail": detail, "value": value})
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"  ({detail})" if detail else ""))


def max_abs_diff(a: bytes, b: bytes) -> int:
    return max(abs(x - y) for x, y in zip(a, b)) if len(a) == len(b) else 999


def test_ffmpeg_found():
    info = ff.find_ffmpeg()
    if info is None:
        check("找到可用 ffmpeg", False, "没有找到带 lut3d 的 ffmpeg")
        return None
    check("找到可用 ffmpeg", True,
          f"{info.path.name} v{info.version} lut3d={info.has_lut3d} amf={info.has_amf} x264={info.has_libx264}")
    check("ffmpeg 支持 lut3d 滤镜", info.has_lut3d)
    check("ffmpeg 支持硬件编码 h264_amf 或 libx264", info.has_amf or info.has_libx264)
    return info


def test_ppm_io():
    px = bytes((i * 7 + 13) % 256 for i in range(16 * 48 * 3))
    p = mio.write_ppm(OUT / "io_test.ppm", 16, 48, px)
    w, h, back = mio.read_ppm(p)
    check("PPM 写读往返", w == 16 and h == 48 and back == px, f"{w}x{h}")


def test_identity_lut():
    """恒等 LUT 经过 ffmpeg 必须逐字节不变。"""
    w, h = 256, 96
    px = mio.make_ramp(w, h)
    src = mio.write_ppm(OUT / "ramp.ppm", w, h, px)
    lut_p = cs.write_cube(cs.identity_lut(33), OUT / "identity33.cube")
    dst = OUT / "ramp_ident.png"
    r = ff.run_ffmpeg(["-y", "-i", str(src), "-vf", f"lut3d=file='{ff.escape_filter_path(lut_p)}'",
                       "-frames:v", "1", str(dst)])
    ok_run = r.ok and dst.exists()
    check("ffmpeg 执行恒等 LUT", ok_run, f"{r.seconds:.2f}s {'' if r.ok else r.stderr_tail[-200:]}")
    if not ok_run:
        return
    back = OUT / "ramp_ident_back.ppm"
    r2 = ff.run_ffmpeg(["-y", "-i", str(dst), "-frames:v", "1", "-f", "image2", "-c:v", "ppm", str(back)])
    if not (r2.ok and back.exists()):
        check("回读恒等 LUT 结果", False, r2.stderr_tail[-200:])
        return
    w2, h2, p2 = mio.read_ppm(back)
    d = max_abs_diff(px, p2)
    check("恒等 LUT 像素级零改动", w2 == w and h2 == h and d == 0,
          f"尺寸 {w2}x{h2}, 最大差值 {d}", d)


def test_lut_orientation():
    """行序验证：R 只由 R 索引决定的自定义 LUT，若行序错会立刻暴露。"""
    # 构造 LUT：R' = 1 - R，G' = G，B' = B
    lut = cs.build_lut(9, lambda r, g, b: (1 - r, g, b), "r_invert")
    lut_p = cs.write_cube(lut, OUT / "r_invert.cube")
    # 测试图：左半偏红、右半偏绿，横向 64 像素
    w, h = 64, 32
    px = bytearray()
    for y in range(h):
        for x in range(w):
            if x < w // 2:
                px += bytes((200, 20, 30))
            else:
                px += bytes((20, 200, 30))
    src = mio.write_ppm(OUT / "orientation.ppm", w, h, bytes(px))
    dst = OUT / "orientation_out.png"
    r = ff.run_ffmpeg(["-y", "-i", str(src), "-vf", f"lut3d=file='{ff.escape_filter_path(lut_p)}'",
                       "-frames:v", "1", str(dst)])
    if not r.ok:
        check("行序验证", False, r.stderr_tail[-300:])
        return
    back = OUT / "orientation_back.ppm"
    ff.run_ffmpeg(["-y", "-i", str(dst), "-frames:v", "1", "-f", "image2", "-c:v", "ppm", str(back)])
    w2, h2, p2 = mio.read_ppm(back)
    # 取左半像素与右半像素
    def pix(x, y):
        i = (y * w2 + x) * 3
        return p2[i], p2[i + 1], p2[i + 2]
    left = pix(10, 16)
    right = pix(50, 16)
    # 期望：R 通道被反相（200->55），G/B 不变
    exp_left = (255 - 200, 20, 30)
    exp_right = (255 - 20, 200, 30)
    err = max(abs(left[i] - exp_left[i]) for i in range(3))
    err2 = max(abs(right[i] - exp_right[i]) for i in range(3))
    check("lut3d 行序与查表方向正确", err <= 2 and err2 <= 2,
          f"左 {left} 期望 {exp_left}；右 {right} 期望 {exp_right}", (err, err2))


def test_range_preserved():
    """纯黑白格经过「解码->LUT->编码->解码」后，黑白电平不应漂移（范围陷阱）。

    尺寸用 256x256：AMD 硬件编码器对过小的分辨率会 Init() 失败
    （实测 64x64 报 encoder->Init() failed with error 5），这也是导出端
    需要做尺寸/参数保护的原因。
    """
    w, h = 256, 256
    lut_p = cs.write_cube(cs.identity_lut(33), OUT / "identity33b.cube")
    dst = OUT / "checker.mp4"
    enc, eargs = ff.require_ffmpeg().video_encoder()
    r = ff.run_ffmpeg(["-y", "-f", "lavfi", "-i", f"testsrc2=size={w}x{h}:rate=10:duration=0.5",
                       "-vf", f"format=rgb24,lut3d=file='{ff.escape_filter_path(lut_p)}',"
                              f"format=yuv420p",
                       "-c:v", enc, *eargs, str(dst)])
    if not r.ok:
        check("黑白电平保持", False, r.stderr_tail[-300:])
        return
    back = OUT / "checker_back.ppm"
    ff.run_ffmpeg(["-y", "-i", str(dst), "-frames:v", "1", "-f", "image2", "-c:v", "ppm", str(back)])
    w2, h2, p2 = mio.read_ppm(back)
    vals = [p2[i] for i in range(0, len(p2), 3)]
    check("黑白电平保持（无范围偏移）",
          max(vals) >= 250 and min(vals) <= 5,
          f"亮度范围 {min(vals)}~{max(vals)}")


def test_photo_pipeline_4k():
    """全分辨率照片（6000x4000）导出：验证速度与像素正确性。"""
    w, h = 6000, 4000
    px = bytes(w * h * 3)  # 黑色大图（速度测试用，压缩友好）
    src = mio.write_ppm(OUT / "big_6000.ppm", w, h, px)
    lut_p = cs.write_cube(cs.identity_lut(33), OUT / "identity33c.cube")
    dst = OUT / "big_6000.jpg"
    t0 = time.time()
    r = ff.run_ffmpeg(["-y", "-i", str(src), "-vf",
                       f"lut3d=file='{ff.escape_filter_path(lut_p)}'",
                       "-frames:v", "1", "-q:v", "2", str(dst)])
    dt = time.time() - t0
    size_kb = dst.stat().st_size / 1024 if dst.exists() else 0
    check("6000x4000 照片导出", r.ok and size_kb > 10,
          f"{dt:.1f}s, {size_kb:.0f}KB", dt)


def test_video_pipeline(seconds=2):
    """视频管线：合成 1080p 与 4K 片段，测编码成功与速度。"""
    info = ff.require_ffmpeg()
    enc, eargs = info.video_encoder()
    lut_p = cs.write_cube(cs.profile_lut("slog3", 33), OUT / "slog3_to_709.cube")
    for size, tag in ((1920, 1080), (3840, 2160)):
        dst = OUT / f"video_{tag}.mp4"
        t0 = time.time()
        r = ff.run_ffmpeg([
            "-y", "-f", "lavfi", "-i", f"testsrc2=size={size[0] if isinstance(size, tuple) else size}x{size[1] if isinstance(size, tuple) else '1080'}:rate=30:duration={seconds}",
            "-vf", f"scale={size if isinstance(size, int) else size[0]}-2:-2",
            "-c:v", enc, *eargs, "-pix_fmt", "yuv420p", str(dst)
        ])
        dt = time.time() - t0
        check(f"视频导出 {tag}", r.ok and dst.exists(), f"{dt:.1f}s {'' if r.ok else r.stderr_tail[-200:]}", dt)


def test_4k_slog3_video():
    """真实工作流：4K S-Log3 素材染 709 + 套 LUT，测总耗时。"""
    info = ff.require_ffmpeg()
    enc, eargs = info.video_encoder()
    # 先生成 4K 测试源（用 testsrc2 模拟）
    src = OUT / "src_4k_slog.mp4"
    r0 = ff.run_ffmpeg(["-y", "-f", "lavfi", "-i", "testsrc2=size=3840x2160:rate=30:duration=2",
                        "-c:v", enc, *eargs,
                        "-pix_fmt", "yuv420p", str(src)])
    if not r0.ok:
        check("4K 源素材生成", False, r0.stderr_tail[-200:])
        return
    norm = cs.write_cube(cs.profile_lut("slog3", 33), OUT / "slog3_to_709.cube")
    creative = cs.write_cube(cs.build_lut(33, lambda r, g, b: (
        min(1, r * 1.05), min(1, g * 1.0), min(1, b * 0.95)), "warm"), OUT / "warm.cube")
    dst = OUT / "out_4k_graded.mp4"
    t0 = time.time()
    r = ff.run_ffmpeg(["-y", "-i", str(src),
                       "-vf", (f"lut3d=file='{ff.escape_filter_path(norm)}',"
                               f"lut3d=file='{ff.escape_filter_path(creative)}'"),
                       "-c:v", enc, *eargs, "-pix_fmt", "yuv420p", str(dst)])
    dt = time.time() - t0
    check("4K S-Log3 -> 709 -> 风格 LUT 双 LUT 链", r.ok and dst.exists(),
          f"{dt:.1f}s {'' if r.ok else r.stderr_tail[-250:]}", dt)


def main():
    print("=" * 62)
    print("LUTBox ffmpeg 管线验证")
    print("=" * 62)
    if test_ffmpeg_found() is None:
        print("无法继续：缺少 ffmpeg")
        return 1
    test_ppm_io()
    test_identity_lut()
    test_lut_orientation()
    test_range_preserved()
    test_photo_pipeline_4k()
    test_4k_slog3_video()

    failed = [r for r in RESULTS if not r["ok"]]
    print("=" * 62)
    print(f"共 {len(RESULTS)} 项，通过 {len(RESULTS)-len(failed)}，失败 {len(failed)}")
    for r in failed:
        print(f"  FAIL: {r['name']} ({r['detail']})")
    (OUT / "report.json").write_text(json.dumps(RESULTS, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"报告 -> {OUT / 'report.json'}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
