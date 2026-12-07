#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""用一段参考音频克隆出一个角色的音色。

和 build_cast.py 的 VoiceDesign 生成是两条路：
  - VoiceDesign：给一段文字描述，让模型「想象」一个声音
  - 声音克隆：给一段真实录音，让模型「学」这个人的声音

克隆出来的音色和 VoiceDesign 生成的一样用：存到 outputs/cast/<书名>/<角色>.wav，
并在 data/cast.json 里登记规格（sample 填参考文本，合成时用它固化克隆提示）。

用法：
    envs\\qwen3tts\\Scripts\\python.exe tools\\clone_voice.py \
        --role 林深 --book 归途灯火 --ref 参考.wav --ref-text "参考音频里念的那句话"
"""
import argparse
import json
import os
import sys

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)

import paths as P  # noqa: E402
from f0_hps import f0_array  # noqa: E402
from qwen3_audiobook import SR_OUT, load_model, read_wav, to_rate  # noqa: E402
from qwen3tts_test import save_wav  # noqa: E402


def upsert_spec(role, ref_text, f0, ref_name):
    """把克隆出来的角色登记进音色规格。

    sample 必须是参考音频里实际念的文本——合成时靠它把克隆提示固定下来，
    文本对不上会出现口型/韵律不对的问题。
    """
    path = P.CAST_FILE
    try:
        with open(path, encoding="utf-8") as fh:
            cfg = json.load(fh)
    except (OSError, ValueError):
        cfg = {}
    if not isinstance(cfg, dict):
        cfg = {}
    voices = cfg.get("voices")
    if not isinstance(voices, list):
        voices = []
    lo = max(60.0, (f0 or 180.0) - 5.0)
    hi = min(400.0, (f0 or 180.0) + 5.0)
    entry = {
        "role": role,
        "gender": "",
        "age": "",
        "target_f0": [round(lo, 1), round(hi, 1)],
        "instruct": "声音克隆（参考音频：%s）" % ref_name,
        "sample": ref_text,
        "cloned": True,
    }
    hit = None
    for i, v in enumerate(voices):
        if isinstance(v, dict) and v.get("role") == role:
            hit = i
            break
    if hit is None:
        voices.append(entry)
    else:
        # 保留用户填过的性别年龄，只换描述与参考文本
        old = voices[hit]
        old.update(entry)
        old["gender"] = old.get("gender") or entry["gender"]
        old["age"] = old.get("age") or entry["age"]
    cfg["voices"] = voices
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def save_selection(book, role, f0):
    """实测基频记到该书的 selection.json 里，音色库会显示「实测 F0」。"""
    folder = os.path.join(P.CAST_OUT, book) if book else P.CAST_OUT
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, "selection.json")
    try:
        with open(path, encoding="utf-8") as fh:
            sel = json.load(fh)
    except (OSError, ValueError):
        sel = {}
    if not isinstance(sel, dict):
        sel = {}
    sel[role] = {"take": 0, "f0": round(float(f0), 1), "ok": True,
                  "source": "clone"}
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(sel, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--role", required=True, help="角色名")
    ap.add_argument("--book", default="", help="归属书名（决定存到哪个目录）")
    ap.add_argument("--ref", required=True, help="参考音频 wav 路径")
    ap.add_argument("--ref-text", required=True, help="参考音频里念的文本")
    ap.add_argument("--say", default="", help="生成时念的文本，默认与参考文本相同")
    args = ap.parse_args()

    if not os.path.isfile(args.ref):
        print("参考音频不存在：%s" % args.ref)
        return 2

    out_dir = os.path.join(P.CAST_OUT, args.book) if args.book else P.CAST_OUT
    os.makedirs(out_dir, exist_ok=True)
    out_path = os.path.join(out_dir, args.role + ".wav")

    print("加载模型…")
    model = load_model()
    audio, sr = read_wav(args.ref)
    audio = to_rate(audio, sr)
    print("固化克隆提示（参考 %.1fs）…" % (len(audio) / float(SR_OUT)))
    prompt = model.create_voice_clone_prompt(ref_audio=(audio, SR_OUT),
                                             ref_text=args.ref_text)
    print("生成音色…")
    wavs, sr = model.generate_voice_clone(text=args.say or args.ref_text,
                                          language="Chinese",
                                          voice_clone_prompt=prompt)
    arr = np.squeeze(wavs[0])
    save_wav(out_path, arr, sr)

    f0 = f0_array(arr, sr)
    try:
        mid = float(np.median(np.atleast_1d(f0)))
    except (TypeError, ValueError):
        mid = 0.0
    upsert_spec(args.role, args.ref_text, mid, os.path.basename(args.ref))
    save_selection(args.book, args.role, mid)

    print("完成：%s（实测 F0 %.1f Hz）" % (out_path, mid))
    return 0


if __name__ == "__main__":
    sys.exit(main())

