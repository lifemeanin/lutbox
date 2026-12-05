# -*- coding: utf-8 -*-
"""LUT 库与内置风格自检。"""
from __future__ import annotations

import json
import shutil
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "src"))

from core import colorscience as cs
from core import library as lib

OUT = HERE / "out" / "library"
RESULTS: list[dict] = []


def check(name, ok, detail="", value=None):
    RESULTS.append({"name": name, "ok": bool(ok), "detail": detail, "value": value})
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"  ({detail})" if detail else ""))


def main():
    print("=" * 60)
    print("LUT 库 / 内置风格自检")
    print("=" * 60)
    if OUT.exists():
        shutil.rmtree(OUT)
    OUT.mkdir(parents=True)

    # 1. 内置风格生成
    t0 = time.time()
    paths = lib.ensure_builtin_luts(33)
    dt = time.time() - t0
    check("生成全部内置风格 LUT", len(paths) == len(lib.BUILTIN_STYLES) and
          all(p.exists() for p in paths.values()),
          f"{len(paths)} 个, {dt:.1f}s")

    # 2. 每个风格都能被解析，且确实是「有变化」的 LUT
    #    用多个取样点判断：轻微的风格在中灰上变化很小，但在色彩上能看出来
    bad = []
    samples = [(0.5, 0.5, 0.5), (0.72, 0.35, 0.30), (0.25, 0.45, 0.62),
               (0.85, 0.82, 0.78), (0.12, 0.12, 0.12)]
    for key, p in paths.items():
        try:
            lut = cs.load_cube(p)
        except Exception as e:
            bad.append(f"{key}: 解析失败 {e}")
            continue
        if lut.size != 33:
            bad.append(f"{key}: 尺寸 {lut.size}")
            continue
        max_delta = 0.0
        for s in samples:
            out = lut.sample(*s)
            max_delta = max(max_delta,
                            max(abs(out[i] - s[i]) for i in range(3)))
        if max_delta < 0.002:
            bad.append(f"{key}: 几乎无变化 {max_delta:.5f}")
    check("所有内置风格可解析且产生可见效果", not bad, "; ".join(bad[:3]))

    # 3. 黑白风格必须去色
    bw = cs.load_cube(paths["sony_bw"])
    samples_c = [(0.8, 0.2, 0.2), (0.2, 0.8, 0.3), (0.1, 0.2, 0.9)]
    max_chroma = 0.0
    for s in samples_c:
        o = bw.sample(*s)
        max_chroma = max(max_chroma, max(o) - min(o))
    check("黑白风格输出为灰阶", max_chroma < 2 / 255, f"最大色度 {max_chroma:.4f}", max_chroma)

    # 4. 对比度风格：单调性 + 端点
    v = cs.load_cube(paths["fuji_velvia"])
    mono = True
    prev = -1
    for i in range(101):
        o = v.sample(i / 100, i / 100, i / 100)
        if o[0] < prev - 1e-6:
            mono = False
        prev = o[0]
    check("高对比风格保持灰阶单调", mono)
    check("黑位不被抬得太高", v.sample(0, 0, 0)[0] < 0.02, f"{v.sample(0,0,0)[0]:.4f}")

    # 5. 库索引
    data_root = OUT / "data"
    luts = lib.LutLibrary(data_root)
    luts.load()
    n1 = len(luts.sorted_entries())
    check("库自动收录内置 LUT", n1 >= len(lib.BUILTIN_STYLES), f"{n1} 条")
    # 运动相机风格必须标记为仅视频
    media_v = [e for e in luts.sorted_entries() if e.media == "video"]
    check("运动相机风格标记为仅视频", len(media_v) >= 3,
          f"{len(media_v)} 个: " + ", ".join(e.name for e in media_v[:3]))

    # 6. 导入用户 LUT
    custom = cs.build_lut(17, lambda r, g, b: (r, g, b ** 1.1), "My Custom Look")
    custom_p = cs.write_cube(custom, OUT / "import_custom.cube")
    e = luts.import_file(custom_p)
    check("导入用户 LUT", e is not None and Path(e.path).exists(), f"id={e.id} name={e.name}")
    check("库识别用户 LUT 尺寸", e.size == 17, f"size={e.size}")
    n2 = len(luts.sorted_entries())
    check("库条目增加", n2 == n1 + 1, f"{n1} -> {n2}")

    # 7. 缩略图
    tp = lib.preview_path_for(e)
    from core import library as _lib
    got = _lib.make_lut_preview(Path(e.path), tp, 192)
    check("生成 LUT 缩略图", got is not None and got.exists(),
          f"{tp.stat().st_size/1024:.0f}KB" if got and tp.exists() else "失败")

    # 8. 索引持久化
    luts.save()
    luts2 = lib.LutLibrary(data_root)
    luts2.load()
    check("索引持久化（重新加载）", len(luts2.sorted_entries()) == n2,
          f"{len(luts2.sorted_entries())} 条")

    # 9. 删除
    ok = luts2.delete(e.id, delete_file=True)
    check("删除 LUT", ok and e.id not in {x.id for x in luts2.sorted_entries()})

    failed = [r for r in RESULTS if not r["ok"]]
    print("=" * 60)
    print(f"共 {len(RESULTS)} 项，通过 {len(RESULTS)-len(failed)}，失败 {len(failed)}")
    for r in failed:
        print(f"  FAIL: {r['name']} ({r['detail']})")
    (OUT / "report.json").write_text(json.dumps(RESULTS, ensure_ascii=False, indent=2),
                                     encoding="utf-8")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
