#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""按选角档案批量生成角色音色，每个角色多take择优。

关键发现：VoiceDesign 同一描述多次生成，基频会大幅漂移（林深实测过 186Hz 与 245Hz）。
因此必须：
1. 每个角色生成 K 个 take，按实测 F0 挑最接近目标中值的一个；
2. 用固定随机种子，保证重跑可复现；
3. 选定后应固化为克隆提示，避免后续台词再次漂移。

用法：
    envs\\qwen3tts\\Scripts\\python.exe tools\\build_cast.py [--takes 4]
"""
import argparse
import json
import os
import sys
import wave

import numpy as np
import torch

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
from f0_hps import f0_array  # noqa: E402
from qwen3tts_test import load_model, save_wav, DESIGN_DIR, OUT_DIR  # noqa: E402

CAST_PATH = os.path.join(ROOT, "data", "cast.json")
CAST_OUT = os.path.join(os.path.dirname(OUT_DIR), "cast")


def load_wav(path):
    w = wave.open(path, "rb")
    d = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32)
    sr = w.getframerate()
    w.close()
    return d, sr


def f0_median(x, sr, fmin=70, fmax=500):
    frame, hop, vals = 1024, 512, []
    for i in range(0, max(1, len(x) - frame), hop):
        seg = x[i:i + frame]
        if len(seg) < frame or np.sqrt((seg ** 2).mean()) < 300:
            continue
        seg = seg - seg.mean()
        corr = np.correlate(seg, seg, "full")[frame - 1:]
        lo, hi = int(sr / fmax), int(sr / fmin)
        if hi >= len(corr):
            continue
        peak = lo + int(np.argmax(corr[lo:hi]))
        if corr[peak] > 0.3 * corr[0]:
            vals.append(sr / peak)
    return float(np.median(vals)) if len(vals) > 3 else 0.0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--takes", type=int, default=4, help="每个角色生成几个候选")
    ap.add_argument("--seed", type=int, default=1000, help="基准随机种子")
    ap.add_argument("--only", default="", help="只处理指定角色，逗号分隔")
    ap.add_argument("--book", default="",
                    help="书名。音色按书存放，生成到 outputs\\cast\\<书名>\\；"
                         "不填则生成到 outputs\\cast\\ 根目录（旧结构）")
    args = ap.parse_args()
    only = {s.strip() for s in args.only.split(",") if s.strip()}

    # 音色按书存放：每本书一个目录，资源管理器里一眼看清哪本书有哪些音色
    out_dir = os.path.join(CAST_OUT, args.book.strip()) if args.book.strip() else CAST_OUT
    os.makedirs(out_dir, exist_ok=True)
    cast = json.load(open(CAST_PATH, encoding="utf-8"))
    model = load_model(DESIGN_DIR)

    print(f"{'角色':<8}{'目标F0':>12}{'各take实测':>26}{'选中':>8}  判定")
    chosen = {}
    for idx, v in enumerate(cast["voices"]):
        role, lo, hi = v["role"], *v["target_f0"]
        if only and role not in only:
            continue
        mid = (lo + hi) / 2
        best = None
        readings = []
        for k in range(args.takes):
            torch.manual_seed(args.seed + idx * 100 + k)
            wavs, sr = model.generate_voice_design(
                text=v["sample"], language="Chinese", instruct=v["instruct"])
            arr = np.squeeze(wavs[0]).astype(np.float32)
            if arr.max() > 1.05:
                arr = arr / max(float(np.abs(arr).max()), 1.0)
            f0 = f0_array(arr, sr)
            readings.append(f0)
            score = abs(f0 - mid) if f0 > 0 else 9999
            if best is None or score < best[0]:
                best = (score, k, f0, arr, sr)

        save_wav(os.path.join(out_dir, role + ".wav"), best[3], best[4])
        ok = lo <= best[2] <= hi
        chosen[role] = {"take": best[1], "f0": round(best[2], 1), "ok": ok}
        readings_s = "/".join(f"{r:.0f}" for r in readings)
        print(f"{role:<8}{lo:>5}-{hi:<6}{readings_s:>26}"
              f"{best[2]:>7.0f}  {'OK' if ok else 'off'}")

    miss = [r for r, v in chosen.items() if not v["ok"]]
    print(f"\n达标 {len(chosen)-len(miss)}/{len(chosen)}")
    if miss:
        print("未落区间的角色（需改描述或增加 take）：", ", ".join(miss))

    sel_path = os.path.join(out_dir, "selection.json")
    prev = {}
    if os.path.exists(sel_path):
        try:
            prev = json.load(open(sel_path, encoding="utf-8"))
        except Exception:
            prev = {}
    prev.update(chosen)
    with open(sel_path, "w", encoding="utf-8") as f:
        json.dump(prev, f, ensure_ascii=False, indent=2)
    print(f"输出目录: {out_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
