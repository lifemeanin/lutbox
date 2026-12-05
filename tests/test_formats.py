# -*- coding: utf-8 -*-
"""导出格式验证：图片 4 种 + 视频 4 种，每种都要真的能出片、能被解码。

用户需求：改完 RAW 后要能选导出格式，视频也要能选。所以这里逐一实测，
而不是只看代码分支。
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

OUT = HERE / "out" / "formats"
OUT.mkdir(parents=True, exist_ok=True)
RESULTS: list[dict] = []


def check(name, ok, detail="", value=None):
    RESULTS.append({"name": name, "ok": bool(ok), "detail": detail, "value": value})
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"  ({detail})" if detail else ""))


def probe(path: Path) -> tuple[str, str]:
    """返回 (类型/编码描述, 尺寸描述)。"""
    info = ff.require_ffmpeg()
    _, out, err = ff._run_capture(str(info.path), ["-hide_banner", "-i", str(path)], timeout=20)
    text = out + err
    import re
    m = re.search(r"Video:\s*(\w+)", text)
    codec = m.group(1) if m else "?"
    m2 = re.search(r"(\d{2,5})x(\d{2,5})", text)
    dims = f"{m2.group(1)}x{m2.group(2)}" if m2 else "?"
    return codec, dims


def make_photo() -> Path:
    px = bytearray()
    for y in range(240):
        for x in range(320):
            px += bytes((x * 255 // 319, y * 255 // 239, (x + y) % 256))
    return mio.write_ppm(OUT / "photo.ppm", 320, 240, bytes(px))


def make_video() -> Path:
    info = ff.require_ffmpeg()
    enc, eargs = info.video_encoder()
    src = OUT / "clip.mp4"
    r = ff.run_ffmpeg(["-y", "-f", "lavfi", "-i",
                       "testsrc2=size=640x480:rate=25:duration=1",
                       "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
                       "-c:v", enc, *eargs, "-pix_fmt", "yuv420p",
                       "-c:a", "aac", "-shortest", str(src)])
    if not r.ok:
        raise RuntimeError(r.stderr_tail[-300:])
    return src


def main():
    print("=" * 62)
    print("导出格式验证")
    print("=" * 62)
    info = ff.find_ffmpeg()
    if info is None:
        print("缺少 ffmpeg")
        return 1

    photo = make_photo()
    lut = cs.write_cube(cs.build_lut(17, lambda r, g, b: (r * 0.95, g, b * 1.03), "t"),
                        OUT / "t.cube")
    recipe = pl.Recipe("srgb", lut, 0.9, adjust={"contrast": 20, "vignette": 15})

    # ---------- 图片格式 ----------
    print("\n--- 图片格式 ---")
    for key, spec in pl.PHOTO_FORMATS.items():
        out = OUT / f"photo_{key}{spec['ext']}"
        if out.exists():
            out.unlink()
        r = pl.render_photo(photo, out, recipe, quality=2)
        exists = out.exists() and out.stat().st_size > 500
        codec, dims = probe(out) if exists else ("?", "?")
        kb = round(out.stat().st_size / 1024) if exists else 0
        check(f"图片导出 {spec['label']:5s}", r.ok and exists and dims == "320x240",
              f"{codec} {dims} {kb}KB", kb)

    # 无损格式必须真的无损（同一 LUT 出两次，逐字节相同）
    a = OUT / "lossless_a.png"
    b = OUT / "lossless_b.png"
    pl.render_photo(photo, a, recipe, quality=2)
    pl.render_photo(photo, b, recipe, quality=2)
    check("PNG 两次导出逐字节一致（无损确定性）",
          a.exists() and b.exists() and a.read_bytes() == b.read_bytes())

    # JPG 质量档位应该有可见的体积差异
    q_hi = OUT / "q_hi.jpg"
    q_lo = OUT / "q_lo.jpg"
    pl.render_photo(photo, q_hi, recipe, quality=2)
    pl.render_photo(photo, q_lo, recipe, quality=12)
    check("JPG 质量档影响体积（高 > 低）",
          q_hi.exists() and q_lo.exists() and q_hi.stat().st_size > q_lo.stat().st_size,
          f"{q_hi.stat().st_size//1024}KB vs {q_lo.stat().st_size//1024}KB")

    # ---------- 视频格式 ----------
    print("\n--- 视频格式 ---")
    clip = make_video()
    for key, spec in pl.VIDEO_FORMATS.items():
        out = OUT / f"video_{key}{spec['ext']}"
        if out.exists():
            out.unlink()
        opts = pl.VideoExport(out=out, crf_quality="中", container=key)
        r = pl.render_video(clip, out, recipe, opts)
        exists = out.exists() and out.stat().st_size > 2000
        codec, dims = probe(out) if exists else ("?", "?")
        kb = round(out.stat().st_size / 1024) if exists else 0
        check(f"视频导出 {spec['label']:7s}", r.ok and exists,
              f"{codec} {dims} {kb}KB {round(r.seconds,1)}s", kb)

    # ProRes 应是 10bit 4:2:2（用 pix_fmt 判断）
    pr = OUT / "video_prores.mov"
    if pr.exists():
        _, o, e = ff._run_capture(str(info.path), ["-hide_banner", "-i", str(pr)], timeout=20)
        txt = o + e
        check("ProRes 产物为 4:2:2 10bit", "yuv422p10le" in txt,
              next((l.strip() for l in txt.splitlines() if "Video:" in l), "")[:90])

    # MP4/MOV 必须能被解码（时长接近）
    for key, ext in (("mp4", ".mp4"), ("mov", ".mov")):
        p = OUT / f"video_{key}{ext}"
        if p.exists():
            vi = pl.probe_video(p)
            check(f"{key.upper()} 可解码且时长≈1s", 0.8 <= vi.duration <= 1.3,
                  f"{vi.width}x{vi.height} {vi.duration:.2f}s")

    failed = [r for r in RESULTS if not r["ok"]]
    print("\n" + "=" * 62)
    print(f"共 {len(RESULTS)} 项，通过 {len(RESULTS)-len(failed)}，失败 {len(failed)}")
    for r in failed:
        print(f"  FAIL: {r['name']} ({r['detail']})")
    (OUT / "report.json").write_text(json.dumps(RESULTS, ensure_ascii=False, indent=2),
                                     encoding="utf-8")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
