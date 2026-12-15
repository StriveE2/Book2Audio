#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""旁白音质对照实验。

问题定位：原旁白参考音频取自演示视频 1-8s，该区间是带 BGM 的片头
（低频能量占比 52%，动态范围仅 8dB），克隆会把伴奏一起学进去。
本脚本从 36-100s 的纯语音演示区重新取参考，并对同一句话渲染多种配置。
"""
import json
import os
import sys
import urllib.request
import wave

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "indextts25-desktop-t8", "assets", "IndexTTS2.mp4")
REF_DIR = os.path.join(ROOT, "samples", "ab")
OUT_DIR = os.path.join(ROOT, "outputs", "ab")
API = "http://127.0.0.1:7860/api/v1/speech"
KEY = "local-dev-key-t8star-indextts-2-5"
SR = 24000

NARRATION = "傍晚的风从街口吹过来，路灯一盏接一盏亮起，远处传来零星的脚步声。"

# 候选参考：(名称, 起点秒, 时长秒, 说明)
CANDIDATES = [
    ("ab_m99", 98.5, 6.0, "男 125Hz，36-100s 纯语音区，低频 5%"),
    ("ab_m58", 57.8, 5.0, "男 158Hz，低频 19% 仍有少量 BGM"),
    ("ab_f86", 85.8, 6.5, "女 260Hz，低频 5%"),
    ("ab_f82", 82.0, 6.0, "女 350Hz，低频 4%，最干净"),
]


def extract(path, start, length):
    import av

    container = av.open(path)
    stream = container.streams.audio[0]
    rs = av.AudioResampler(format="s16", layout="mono", rate=SR)
    frames, total, skip = [], 0, int(SR * start)
    target = int(SR * length)
    for frame in container.decode(stream):
        for piece in rs.resample(frame):
            arr = np.squeeze(piece.to_ndarray())
            if skip > 0:
                if arr.shape[-1] <= skip:
                    skip -= arr.shape[-1]
                    continue
                arr = arr[..., skip:]
                skip = 0
            frames.append(arr)
            total += arr.shape[-1]
        if total >= target:
            break
    container.close()
    return np.concatenate(frames)[..., :target].astype(np.float32)


def save_wav(path, data):
    peak = float(np.abs(data).max()) or 1.0
    if peak > 30000:
        data = data * (30000.0 / peak)
    with wave.open(path, "wb") as h:
        h.setnchannels(1)
        h.setsampwidth(2)
        h.setframerate(SR)
        h.writeframes(np.clip(data, -32768, 32767).astype(np.int16).tobytes())


def shift(data, steps):
    if abs(steps) < 1e-6:
        return data
    ratio = 2.0 ** (steps / 12.0)
    n = max(1, int(len(data) / ratio))
    return np.interp(np.arange(n) * ratio, np.arange(len(data)), data).astype(np.float32)


def report(path):
    w = wave.open(path, "rb")
    d = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32)
    sr = w.getframerate()
    win = int(sr * 0.03)
    frames = np.array([np.sqrt((d[i:i + win] ** 2).mean())
                       for i in range(0, len(d) - win, win)])
    frames = frames[frames > 0]
    dyn = 20 * np.log10(np.percentile(frames, 90) / max(np.percentile(frames, 10), 1))
    w.close()
    return len(d) / sr, int(np.abs(d).max()), dyn


def synth(voice, text, **kw):
    body = {"model": "tts-1", "input": text, "voice": voice,
            "response_format": "wav", "language": "ZH",
            "temperature": 0.8, "top_p": 0.8, "top_k": 30, "num_beams": 3,
            "text_normalization": True}
    body.update(kw)
    req = urllib.request.Request(
        API, data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {KEY}"})
    with urllib.request.urlopen(req, timeout=600) as resp:
        return resp.read()


def main():
    os.makedirs(REF_DIR, exist_ok=True)
    os.makedirs(OUT_DIR, exist_ok=True)

    sys.path.insert(0, os.path.join(ROOT, "indextts25-desktop-t8"))
    from desktop_voice_library import VoiceLibrary

    lib = VoiceLibrary(os.path.join(ROOT, "data"))

    print("=== 提取候选参考音频 ===")
    for name, start, length, note in CANDIDATES:
        data = extract(SRC, start, length)
        path = os.path.join(REF_DIR, name + ".wav")
        save_wav(path, data)
        lib.save(name, path, language="ZH", tags="AB测试")
        print(f"  {name:<8} {start:5.1f}s+{length:.1f}s  {note}")

    # 林深候选：男声 +3.5 半音，约 155Hz
    demo = shift(extract(SRC, 98.5, 6.0), 3.5)
    p = os.path.join(REF_DIR, "ab_demo.wav")
    save_wav(p, demo)
    lib.save("ab_demo", p, language="ZH", tags="AB测试")
    print("  ab_demo 男 155Hz（由 ab_m99 +3.5 半音）")

    CASES = [
        ("A_旧旁白_带BGM_情绪向量", "旁白", {"emotion_mode": "vector",
                                          "emotion_vector": [0, 0, 0, 0, 0, 0, 0, 1.0],
                                          "emotion_strength": 0.7}),
        ("B_旧旁白_带BGM_无情绪", "旁白", {"emotion_mode": "inherit"}),
        ("C_新旁白_干净_无情绪", "ab_m99", {"emotion_mode": "inherit"}),
        ("D_新旁白_干净_清晰化", "ab_m99", {"emotion_mode": "inherit",
                                        "postprocess_preset": "clear_narration",
                                        "postprocess_strength": 0.6}),
        ("E_男158Hz_轻BGM_无情绪", "ab_m58", {"emotion_mode": "inherit"}),
    ]

    print("\n=== 渲染对照 ===")
    rows = []
    for tag, voice, kw in CASES:
        out = os.path.join(OUT_DIR, tag + ".wav")
        try:
            data = synth(voice, NARRATION, **kw)
            open(out, "wb").write(data)
            dur, peak, dyn = report(out)
            rows.append((tag, voice, dur, peak, dyn))
            print(f"  {tag:<26} {dur:5.2f}s  峰值{peak:6d}  动态{dyn:4.0f}dB")
        except Exception as exc:
            print(f"  {tag:<26} 失败：{exc}")

    print("\n=== 林深台词对照 ===")
    line = "今天的晚饭很丰盛，你也多吃一点。"
    for tag, voice, steps in [("F_林深_旧+5.5半音", "林深", 0),
                              ("G_林深_干净+3.5半音", "ab_demo", 0)]:
        out = os.path.join(OUT_DIR, tag + ".wav")
        try:
            data = synth(voice, line, emotion_mode="inherit")
            open(out, "wb").write(data)
            dur, peak, dyn = report(out)
            print(f"  {tag:<22} {dur:5.2f}s  峰值{peak:6d}  动态{dyn:4.0f}dB")
        except Exception as exc:
            print(f"  {tag:<22} 失败：{exc}")

    print(f"\n输出目录：{OUT_DIR}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
