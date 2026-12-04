#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""VoiceDesign 试音工具：不写 cast.json，直接在指定目录产出候选音色。

用途：某个角色的「气质」不对（比如要阳光但出来是尖），需要换描述重造，
而不是改参考音频的频率。改频率只会变尖，不会变开朗。

spec 格式（数组）：
[
  {"name":"苏晚_清亮","instruct":"...","sample":"台词","takes":3}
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
from qwen3_audiobook import log  # noqa: E402
from ref_clone_test import f0_report  # noqa: E402

VD_DIR = os.path.join(AUDIOBOOK_ROOT, "models", "Qwen3-TTS",
                      "Qwen3-TTS-12Hz-1.7B-VoiceDesign")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--spec", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--seed", type=int, default=1000)
    args = ap.parse_args()

    os.makedirs(args.out, exist_ok=True)
    spec = json.load(open(args.spec, encoding="utf-8"))

    from qwen_tts import Qwen3TTSModel
    log("加载 VoiceDesign 模型…")
    t0 = time.time()
    model = Qwen3TTSModel.from_pretrained(VD_DIR, device_map="cuda:0",
                                          dtype=torch.bfloat16)
    log(f"  加载完成 {time.time()-t0:.1f}s")

    rows = []
    for item in spec:
        name = item["name"]
        instruct = item["instruct"]
        sample = item["sample"]
        takes = int(item.get("takes", 3))
        log(f"\n[{name}] takes={takes}\n  描述：{instruct}")
        for i in range(takes):
            torch.manual_seed(args.seed + i)
            t1 = time.time()
            try:
                wavs, sr = model.generate_voice_design(
                    text=sample, language="Chinese", instruct=instruct)
            except Exception as exc:
                log(f"  [{i+1}] 失败：{exc}")
                continue
            arr = np.squeeze(wavs[0])
            fname = f"{name}_{i+1}.wav"
            path = os.path.join(args.out, fname)
            save_wav(path, arr, sr)
            rep = f0_report(path)
            dur = len(arr) / sr
            rows.append({"组": name, "take": i + 1, "文件": fname,
                         "时长": round(dur, 2),
                         "F0": round(rep[0]) if rep else None})
            log(f"  [{i+1}] {dur:5.2f}s  F0≈{rep[0]:.0f}Hz  {time.time()-t1:.1f}s")

    with open(os.path.join(args.out, "report.json"), "w", encoding="utf-8") as fh:
        json.dump(rows, fh, ensure_ascii=False, indent=1)

    log("\n组            take  时长    F0")
    for r in rows:
        log(f"{r['组']:<14}{r['take']:>4}{r['时长']:>7}s{r['F0']:>6}")
    log(f"\n输出：{args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
