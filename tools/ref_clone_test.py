#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""用外部参考音频做零样本克隆的快速试听工具。

用途：改某个角色的音色前，先小样本验证「音色像不像」和「情绪会不会被参考带偏」，
避免直接重跑整章才发现不对。

用法：
    python tools\\ref_clone_test.py --spec ref_test.json --out outputs\\_ref_test

spec 格式（数组）：
[
  {"role":"林深","ref":"outputs/cast_ref/林深_src.wav",
   "ref_text":"我是张承琪，我一顿能吃三百个馒头。",
   "texts":["今天辛苦你了，早点休息吧。","李老师？"]}
]
"""
import argparse
import json
import os
import sys
import time

import numpy as np
import torch

HERE = os.path.dirname(os.path.abspath(__file__))
AUDIOBOOK_ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)

from qwen3tts_test import save_wav  # noqa: E402
from qwen3_audiobook import BASE_DIR, SR_OUT, read_wav, to_rate, log  # noqa: E402


def yin_f0(x, sr, fmin=60, fmax=500, W=1024, thr=0.15):
    f0s = []
    for i in range(0, len(x) - 2 * W, W // 2):
        fr = x[i:i + 2 * W]
        if np.sqrt((fr ** 2).mean()) < 0.01:
            continue
        tmin = max(2, int(sr / fmax))
        tmax = min(len(fr) // 2, int(sr / fmin))
        d = np.array([np.sum((fr[:W] - fr[t:t + W]) ** 2) for t in range(tmin, tmax)])
        cum = np.cumsum(d)
        cum[cum == 0] = 1e-9
        dn = d * np.arange(tmin, tmax) / cum
        idx = np.where(dn < thr)[0]
        if len(idx) == 0:
            continue
        t = idx[0]
        f0s.append(sr / (t + tmin))
    return np.array(f0s)


def f0_report(path):
    x, sr = read_wav(path)
    f = yin_f0(x, sr)
    if len(f) == 0:
        return None
    return float(np.median(f)), len(f)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--spec", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--model", default=BASE_DIR)
    args = ap.parse_args()

    os.makedirs(args.out, exist_ok=True)
    spec = json.load(open(args.spec, encoding="utf-8"))

    from qwen_tts import Qwen3TTSModel
    log("加载 Base 模型…")
    t0 = time.time()
    model = Qwen3TTSModel.from_pretrained(args.model, device_map="cuda:0",
                                          dtype=torch.bfloat16)
    log(f"  加载完成 {time.time()-t0:.1f}s")

    rows = []
    for item in spec:
        role = item["role"]
        ref = item["ref"]
        if not os.path.isabs(ref):
            ref = os.path.join(AUDIOBOOK_ROOT, ref)
        audio, sr = read_wav(ref)
        audio = to_rate(audio, sr)
        rf0 = f0_report(ref)
        log(f"\n[{role}] 参考 {os.path.basename(ref)} "
            f"{len(audio)/SR_OUT:.2f}s  F0≈{rf0[0]:.0f}Hz" if rf0 else f"\n[{role}] 参考")

        t1 = time.time()
        prompt = model.create_voice_clone_prompt(ref_audio=(audio, SR_OUT),
                                                 ref_text=item["ref_text"])
        log(f"  固化完成 {time.time()-t1:.1f}s")

        for i, text in enumerate(item["texts"], 1):
            t2 = time.time()
            wavs, sr2 = model.generate_voice_clone(
                text=text, language="Chinese", voice_clone_prompt=prompt)
            arr = np.squeeze(wavs[0])
            name = f"{role}_{i}.wav"
            path = os.path.join(args.out, name)
            save_wav(path, arr, sr2)
            rep = f0_report(path)
            dur = len(np.squeeze(arr)) / sr2
            rows.append({
                "角色": role, "序号": i, "文件": name,
                "时长": round(dur, 2),
                "F0": round(rep[0]) if rep else None,
                "参考F0": round(rf0[0]) if rf0 else None,
                "文本": text,
            })
            log(f"  [{i}] {dur:5.2f}s  F0≈{rep[0]:.0f}Hz  生成{time.time()-t2:.1f}s  {text[:20]}")

    with open(os.path.join(args.out, "report.json"), "w", encoding="utf-8") as fh:
        json.dump(rows, fh, ensure_ascii=False, indent=1)

    log("\n角色   序号  时长    F0    参考F0  文本")
    for r in rows:
        log(f"{r['角色']:<6}{r['序号']:>4}{r['时长']:>7}s{r['F0']:>6}{r['参考F0']:>7}  {r['文本'][:24]}")
    log(f"\n输出目录：{args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
