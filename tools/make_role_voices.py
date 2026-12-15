#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从演示视频生成多角色参考音色。

演示视频里只有 2-3 个真实说话人，不足以覆盖小说里的多角色。
这里用重采样变调（纯 numpy，不依赖 torchaudio 的 pitch_shift —— 它在 CPU 上会段错误）
把三个基础音色派生成九个角色音色。变调会同时改变共振峰，听感上确实像不同的人。
"""
import os
import sys
import wave

import numpy as np

SRC = "assets/IndexTTS2.mp4"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "samples", "roles")
SR = 24000


def grab(start_s: float, length_s: float) -> np.ndarray:
    import av

    container = av.open(SRC)
    stream = container.streams.audio[0]
    resampler = av.AudioResampler(format="s16", layout="mono", rate=SR)
    frames, total = [], 0
    target = SR * length_s
    skip = SR * start_s
    for frame in container.decode(stream):
        for piece in resampler.resample(frame):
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


def estimate_f0(x: np.ndarray, fmin: float = 70, fmax: float = 450) -> float:
    frame, hop, values = 1024, 512, []
    for i in range(0, len(x) - frame, hop):
        window = x[i:i + frame]
        if np.sqrt((window ** 2).mean()) < 300:
            continue
        window = window - window.mean()
        corr = np.correlate(window, window, "full")[frame - 1:]
        low, high = int(SR / fmax), int(SR / fmin)
        if high >= len(corr):
            continue
        peak = low + int(np.argmax(corr[low:high]))
        if corr[peak] > 0.3 * corr[0]:
            values.append(SR / peak)
    return float(np.median(values)) if values else 0.0


def pitch_shift_resample(x: np.ndarray, steps: float) -> np.ndarray:
    """变速即变调：音高乘 2^(steps/12)，时长按比例缩短或拉长。"""
    if abs(steps) < 1e-6:
        return x
    ratio = 2.0 ** (steps / 12.0)
    length = max(1, int(len(x) / ratio))
    positions = np.arange(length) * ratio
    return np.interp(positions, np.arange(len(x)), x).astype(np.float32)


def save(name: str, data: np.ndarray) -> str:
    peak = float(np.abs(data).max())
    if peak > 32000:
        data = data * (30000.0 / peak)
    path = os.path.join(OUT, name + ".wav")
    with wave.open(path, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(SR)
        handle.writeframes(np.clip(data, -32768, 32767).astype(np.int16).tobytes())
    return path


PLAN = [
    # 角色,      底版,      半音   设计意图
    ("旁白",    "male_low",  0.0),   # 146 Hz 中性成年男声，讲书底色
    ("方医生",  "male_low", -3.0),   # 123 Hz 中年沉稳
    ("林深",    "male_mid",  5.5),   # 约 212 Hz 变声期少年
    ("高悦",    "female",   -1.5),   # 约 278 Hz 虚弱母亲
    ("大婶",    "female",   -0.5),   # 约 295 Hz 中年邻里
    ("周静",    "female",    1.0),   # 约 320 Hz 三十出头、语气尖
    ("王梅",    "female",    2.5),   # 约 350 Hz 温和女教师
    ("方奶奶",  "female",   -4.0),   # 约 240 Hz 七十岁老人
    ("苏晚",    "female",    5.0),   # 约 405 Hz 十四岁少女
]


def main() -> int:
    os.makedirs(OUT, exist_ok=True)
    print("截取基础音色…")
    bases = {
        "male_low": grab(1, 7),
        "male_mid": grab(17, 6),
        "female": grab(49, 7),
    }
    for key, value in bases.items():
        print(f"  {key:<9} {len(value) / SR:5.2f}s  F0={estimate_f0(value):6.1f} Hz")

    print(f"\n{'角色':<6}{'半音':>6}{'时长':>8}{'F0':>10}")
    for name, base_key, steps in PLAN:
        audio = pitch_shift_resample(bases[base_key], steps)
        save(name, audio)
        print(f"{name:<6}{steps:>+6.1f}{len(audio) / SR:>7.2f}s{estimate_f0(audio):>9.0f} Hz")

    print(f"\n共 {len(PLAN)} 个音色 → {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
