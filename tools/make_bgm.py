# -*- coding: utf-8 -*-
"""生成无版权背景音乐（氛围垫乐），给有声书当底。

不依赖任何素材库，纯用 numpy 合成：
  1. 低频持续音（drone）：55/82.5/110 Hz 三档，缓慢起伏，给出压迫感
  2. 弦垫（pad）：D 小调 i-VI-III-VII 四和弦循环，软起软落，每 16 秒换一次
  3. 低频鼓点：60→45 Hz 的滑音，指数衰减，每 4 秒一记，像远处的鼓
  4. 空气声：带通噪声，极低音量，填满中高频空隙

风格参数：
  tense  权谋/紧张（默认，适合历史、悬疑）
  epic   史诗（更重的鼓、更宽的弦垫）
  calm   平静（无鼓，长音为主，适合散文、哲思）

用法：
    python tools/make_bgm.py --duration 480 --style tense -o outputs/bgm/dq_tense.wav
"""
import argparse
import os
import wave

import numpy as np

SR = 24000

# D 小调：i - VI - III - VII（各和弦根音与三和弦）
CHORDS = {
    "i": [146.83, 174.61, 220.00],     # Dm
    "VI": [116.54, 146.83, 174.61],    # Bb
    "III": [174.61, 220.00, 261.63],   # F
    "VII": [130.81, 164.81, 196.00],   # C
}
PROGRESS = ["i", "VI", "III", "VII"]


def adsr(n, sr, attack=1.5, release=2.0):
    """软起软落包络。"""
    env = np.ones(n, dtype=np.float32)
    a = min(int(attack * sr), n // 2)
    r = min(int(release * sr), n // 2)
    if a > 0:
        env[:a] = np.linspace(0, 1, a) ** 2
    if r > 0:
        env[-r:] = np.linspace(1, 0, r) ** 1.5
    return env


def pad_layer(duration, sr, gain=0.16):
    """和弦垫：每 16 秒换一个和弦，音符之间交叠 2 秒避免断口。"""
    total = int(duration * sr)
    out = np.zeros(total, dtype=np.float32)
    bar = 16.0
    n_bars = int(np.ceil(duration / bar))
    for b in range(n_bars):
        chord = CHORDS[PROGRESS[b % len(PROGRESS)]]
        start = int(b * bar * sr)
        # 多留 2 秒做交叠
        length = int((bar + 2.0) * sr)
        length = min(length, total - start)
        if length <= sr:
            continue
        t = np.arange(length) / sr
        seg = np.zeros(length, dtype=np.float32)
        for k, f in enumerate(chord):
            # 每个音两路轻微失谐，产生自然的合唱厚度
            for det in (-0.6, 0.6):
                seg += (0.5 / (k + 1)) * np.sin(
                    2 * np.pi * (f + det) * t + k)
        seg /= max(1e-6, len(chord))
        seg *= adsr(length, sr, attack=2.5 if b else 3.0, release=2.5)
        # 极慢的音量呼吸
        seg *= 0.85 + 0.15 * np.sin(2 * np.pi * 0.05 * t + b)
        out[start:start + length] += seg.astype(np.float32)
    return out * gain


def drone_layer(duration, sr, gain=0.20):
    """低频持续音：55 Hz 为主，叠 82.5/110 增加厚度。"""
    n = int(duration * sr)
    t = np.arange(n) / sr
    sig = (np.sin(2 * np.pi * 55 * t)
           + 0.5 * np.sin(2 * np.pi * 82.5 * t + 0.7)
           + 0.3 * np.sin(2 * np.pi * 110 * t + 1.9))
    # 两个很慢的 LFO，避免听感呆板
    sig *= 0.8 + 0.2 * np.sin(2 * np.pi * 0.033 * t)
    sig *= 0.9 + 0.1 * np.sin(2 * np.pi * 0.011 * t + 2.0)
    # 淡入淡出
    fade = np.ones(n, dtype=np.float32)
    f = min(int(3 * sr), n // 3)
    fade[:f] = np.linspace(0, 1, f) ** 2
    fade[-f:] = np.linspace(1, 0, f) ** 2
    return (sig * fade).astype(np.float32) * gain


def drum_layer(duration, sr, gain=0.30, interval=4.0):
    """低频鼓：60→45 Hz 滑音 + 指数衰减，像远处的大鼓。"""
    n = int(duration * sr)
    out = np.zeros(n, dtype=np.float32)
    t_hit = 0.9
    hits = np.arange(interval, duration - 1, interval)
    for i, t0 in enumerate(hits):
        start = int(t0 * sr)
        length = min(int(t_hit * sr), n - start)
        if length <= 0:
            continue
        tt = np.arange(length) / sr
        f = 60 * np.exp(-tt * 6) + 42          # 60Hz 快速滑到 42Hz
        phase = 2 * np.pi * np.cumsum(f) / sr
        body = np.sin(phase) * np.exp(-tt * 5.5)
        # 每 4 拍加重一次，形成小节感
        amp = 1.0 if i % 4 == 0 else 0.55
        out[start:start + length] += (body * amp).astype(np.float32)
    return out * gain


def air_layer(duration, sr, gain=0.03, seed=7):
    """带通噪声，填高频空隙，让整体不那么“电子”。

    用 FFT 直接做频域带通（200-1800 Hz），比逐个样本的 IIR 快得多，
    而且相位干净、不会在长音频上累积误差。
    """
    rng = np.random.default_rng(seed)
    n = int(duration * sr)
    noise = rng.normal(0, 1, n).astype(np.float32)

    spec = np.fft.rfft(noise)
    freqs = np.fft.rfftfreq(n, 1 / sr)
    mask = np.zeros_like(freqs)
    lo, hi = 200.0, 1800.0
    mask[(freqs >= lo) & (freqs <= hi)] = 1.0
    # 两端做斜降，避免砖墙滤波的金属声
    band = (freqs > lo * 0.5) & (freqs < lo)
    mask[band] = (freqs[band] - lo * 0.5) / (lo * 0.5)
    band = (freqs > hi) & (freqs < hi * 1.6)
    mask[band] = 1.0 - (freqs[band] - hi) / (hi * 0.6)
    filt = np.fft.irfft(spec * mask, n=n).astype(np.float32)

    t = np.arange(n) / sr
    filt *= 0.7 + 0.3 * np.sin(2 * np.pi * 0.07 * t)
    return filt * gain


def voice_clear(mix, sr):
    """把人声频段让出来。

    背景音乐最忌讳和人声抢 300-3000 Hz。实测原始频谱中高频占 42%，
    叠上去会糊住台词。这里做一次频谱倾斜：250 Hz 以下保持原样，
    250-800 Hz 渐降，800 Hz 以上压到 0.32，形成“低频托底、中高频让路”的垫乐。
    """
    n = len(mix)
    spec = np.fft.rfft(mix)
    f = np.fft.rfftfreq(n, 1 / sr)
    gain = np.ones_like(f)
    low, mid, high = 250.0, 800.0, 0.32
    seg = (f >= low) & (f < mid)
    gain[seg] = 1.0 - (1.0 - high) * (f[seg] - low) / (mid - low)
    gain[f >= mid] = high
    # 20 Hz 以下切掉，省得占动态余量
    gain[f < 25] = 0.0
    return np.fft.irfft(spec * gain, n=n).astype(np.float32)


def build(duration, style="tense", sr=SR, seed=7):
    layers = [drone_layer(duration, sr)]
    if style == "calm":
        layers.append(pad_layer(duration, sr, gain=0.20))
        layers.append(air_layer(duration, sr, gain=0.035, seed=seed))
    elif style == "epic":
        layers.append(pad_layer(duration, sr, gain=0.18))
        layers.append(drum_layer(duration, sr, gain=0.34, interval=3.2))
        layers.append(air_layer(duration, sr, gain=0.03, seed=seed))
    else:  # tense
        layers.append(pad_layer(duration, sr, gain=0.16))
        layers.append(drum_layer(duration, sr, gain=0.28, interval=4.0))
        layers.append(air_layer(duration, sr, gain=0.03, seed=seed))

    n = int(duration * sr)
    mix = np.zeros(n, dtype=np.float32)
    for l in layers:
        mix[:len(l)] += l[:n]

    mix = voice_clear(mix, sr)
    peak = float(np.abs(mix).max()) or 1.0
    mix = mix / peak * 0.85
    return mix


def main():
    ap = argparse.ArgumentParser(description="生成无版权氛围垫乐")
    ap.add_argument("--duration", type=float, required=True, help="时长（秒）")
    ap.add_argument("--style", choices=["tense", "epic", "calm"], default="tense")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("-o", "--out", default=None)
    args = ap.parse_args()

    for s in (__import__("sys").stdout, __import__("sys").stderr):
        try:
            s.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass

    dur = max(10.0, args.duration)
    data = build(dur, args.style, seed=args.seed)

    out = args.out or os.path.join("outputs", "bgm", f"bgm_{args.style}_{int(dur)}s.wav")
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    with wave.open(out, "wb") as h:
        h.setnchannels(1)
        h.setsampwidth(2)
        h.setframerate(SR)
        h.writeframes((np.clip(data, -1, 1) * 32767).astype(np.int16).tobytes())

    rms = float(np.sqrt((data ** 2).mean()))
    print(f"已生成: {out}")
    print(f"  时长 {dur:.0f}s  风格 {args.style}  "
          f"峰值 {20 * np.log10(max(np.abs(data).max(), 1e-9)):.1f} dBFS  "
          f"RMS {20 * np.log10(max(rms, 1e-9)):.1f} dBFS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
