#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Qwen3-TTS 备用引擎验证：VoiceDesign 造少年音 + CustomVoice 预置音色对照。

背景：IndexTTS 靠参考音频克隆，拿不到真实少年男声就只能变调，变调必然失真。
Qwen3-TTS 的 VoiceDesign 直接按文字描述生成音色，是少年音的正解。

用法（需先停掉 IndexTTS 服务释放显存）：
    envs\qwen3tts\Scripts\python.exe tools\qwen3tts_test.py
"""
import os
import sys
import time
import wave

import numpy as np
import torch

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import paths as P  # noqa: E402
MODEL_ROOT = os.path.join(ROOT, "models", "Qwen3-TTS")
OUT_DIR = os.path.join(P.OUTPUTS, "qwen3")
DESIGN_DIR = os.path.join(MODEL_ROOT, "Qwen3-TTS-12Hz-1.7B-VoiceDesign")
CUSTOM_DIR = os.path.join(MODEL_ROOT, "Qwen3-TTS-12Hz-1.7B-CustomVoice")

SAMPLE_LINE = "今天的晚饭很丰盛，你也多吃一点。"
NARRATION = "傍晚的风从街口吹过来，路灯一盏接一盏亮起，远处传来零星的脚步声。"

# 林深的三个文字描述方向
DESIGN_CASES = [
    ("demo_1_清亮少年",
     "十三四岁少年，音色清亮单薄，尚未完全变声，说话干净利落，音量中等。"),
    ("demo_2_偏瘦弱少年",
     "十四岁男孩，声线偏细偏轻，带着一点拘谨和小心翼翼，语速略慢。"),
    ("demo_3_少年后期",
     "十七岁少年，声线开始变稳，中低音区有轻微胸腔共鸣，语气平静克制。"),
]


def load_model(path):
    from qwen_tts import Qwen3TTSModel

    return Qwen3TTSModel.from_pretrained(
        path,
        device_map="cuda:0",
        dtype=torch.bfloat16,
    )


def save_wav(path, arr, sr):
    data = np.asarray(arr, dtype=np.float32)
    if data.ndim > 1:
        data = np.squeeze(data)
    peak = float(np.abs(data).max()) or 1.0
    if peak > 1.0:
        data = data / peak
    with wave.open(path, "wb") as h:
        h.setnchannels(1)
        h.setsampwidth(2)
        h.setframerate(int(sr))
        h.writeframes((data * 32767).astype(np.int16).tobytes())


def dynamic_db(path):
    w = wave.open(path, "rb")
    d = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32)
    sr = w.getframerate()
    win = int(sr * 0.03)
    frames = np.array([np.sqrt((d[i:i + win] ** 2).mean())
                       for i in range(0, max(1, len(d) - win), win)])
    frames = frames[frames > 0]
    w.close()
    if len(frames) < 2:
        return 0.0
    return float(20 * np.log10(np.percentile(frames, 90) / max(np.percentile(frames, 10), 1)))


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    vram_before = torch.cuda.memory_allocated() / 1024 ** 2 if torch.cuda.is_available() else 0
    print(f"CUDA 可用: {torch.cuda.is_available()} | 已占用 {vram_before:.0f} MiB")

    print("\n=== VoiceDesign：按文字造少年音 ===")
    model = load_model(DESIGN_DIR)
    for tag, instruct in DESIGN_CASES:
        t0 = time.time()
        wavs, sr = model.generate_voice_design(
            text=SAMPLE_LINE, language="Chinese", instruct=instruct)
        out = os.path.join(OUT_DIR, tag + ".wav")
        save_wav(out, wavs[0], sr)
        dur = len(np.squeeze(wavs[0])) / sr
        print(f"  {tag:<20} {dur:5.2f}s  动态{dynamic_db(out):4.0f}dB  "
              f"耗时{time.time()-t0:5.1f}s  sr={sr}")

    # 旁白用同一句对比
    t0 = time.time()
    wavs, sr = model.generate_voice_design(
        text=NARRATION, language="Chinese",
        instruct="四十岁男性旁白，音色沉稳中性，语速平缓，语调自然不过度起伏，适合长篇讲书。")
    out = os.path.join(OUT_DIR, "narration_design.wav")
    save_wav(out, wavs[0], sr)
    print(f"  {'narration_design':<20} {len(np.squeeze(wavs[0]))/sr:5.2f}s  "
          f"动态{dynamic_db(out):4.0f}dB  耗时{time.time()-t0:5.1f}s")

    del model
    torch.cuda.empty_cache()

    print("\n=== CustomVoice：预置音色 ===")
    model = load_model(CUSTOM_DIR)
    try:
        speakers = model.get_supported_speakers()
        print("  可用音色:", speakers)
    except Exception as exc:
        print("  无法读取音色列表:", exc)
        speakers = []

    for spk in ["Dylan", "Uncle_Fu", "Serena", "Vivian"]:
        if speakers and spk not in speakers:
            continue
        try:
            t0 = time.time()
            wavs, sr = model.generate_custom_voice(
                text=SAMPLE_LINE, language="Chinese", speaker=spk)
            out = os.path.join(OUT_DIR, f"custom_{spk}.wav")
            save_wav(out, wavs[0], sr)
            print(f"  {spk:<10} {len(np.squeeze(wavs[0]))/sr:5.2f}s  "
                  f"动态{dynamic_db(out):4.0f}dB  耗时{time.time()-t0:5.1f}s")
        except Exception as exc:
            print(f"  {spk:<10} 失败: {exc}")

    print(f"\n输出目录: {OUT_DIR}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
