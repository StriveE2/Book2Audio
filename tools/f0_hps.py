# -*- coding: utf-8 -*-
"""基于谐波积谱（HPS）的基频估计，比自相关更抗倍频误判。

自相关容易把 2 倍频或 1/2 频当基频（旁白实测 100Hz，频谱却在 139/277 有峰，
说明真实基频是 139，100 是错的）。HPS 对各次谐波做乘积，基频处得分最高。
"""
import wave

import numpy as np


def _load(path):
    w = wave.open(path)
    sr = w.getframerate()
    n = w.getnframes()
    d = np.frombuffer(w.readframes(n), dtype=np.int16).astype(np.float32) / 32768.0
    w.close()
    if d.ndim > 1:
        d = d.mean(axis=1)
    return d, sr


def f0_array(d, sr, fmin=70, fmax=350, harmonics=5):
    """对内存中的波形数组求基频（中位数）。d 为 float，任意量纲。"""
    d = np.asarray(d, dtype=np.float32).squeeze()
    if d.ndim > 1:
        d = d.mean(axis=1)
    peak = float(np.abs(d).max()) or 1.0
    d = d / peak
    win = int(0.20 * sr)
    hop = max(1, win // 4)
    ests = []
    for i in range(0, max(1, len(d) - win), hop):
        seg = d[i:i + win]
        if len(seg) < win or np.sqrt((seg ** 2).mean()) < 0.006:
            continue
        spec = np.abs(np.fft.rfft(seg * np.hanning(win)))
        if spec.max() <= 0:
            continue
        hps = spec.copy()
        for h in range(2, harmonics + 1):
            dec = spec[::h]
            hps[:len(dec)] *= dec
        fr = np.fft.rfftfreq(win, 1 / sr)
        band = (fr >= fmin) & (fr <= fmax)
        if not band.any():
            continue
        sub = hps[band]
        idx = int(np.argmax(sub))
        if 0 < idx < len(sub) - 1:
            a, b, c = sub[idx - 1], sub[idx], sub[idx + 1]
            den = a - 2 * b + c
            off = 0.5 * (a - c) / den if abs(den) > 1e-12 else 0.0
        else:
            off = 0.0
        ests.append(fr[band][idx] + off * (fr[1] - fr[0]))
    return float(np.median(ests)) if len(ests) > 3 else 0.0


def f0_hps(path, fmin=70, fmax=350, harmonics=5):
    """返回 (中位基频, 有效窗口数)。"""
    d, sr = _load(path)
    win = int(0.20 * sr)
    hop = max(1, win // 4)
    ests = []
    for i in range(0, max(1, len(d) - win), hop):
        seg = d[i:i + win]
        if np.sqrt((seg ** 2).mean()) < 0.006:
            continue
        spec = np.abs(np.fft.rfft(seg * np.hanning(len(seg))))
        if spec.max() <= 0:
            continue
        # 谐波积谱
        hps = spec.copy()
        for h in range(2, harmonics + 1):
            dec = spec[::h]
            hps[:len(dec)] *= dec
        fr = np.fft.rfftfreq(len(seg), 1 / sr)
        band = (fr >= fmin) & (fr <= fmax)
        if not band.any():
            continue
        sub = hps[band]
        idx = int(np.argmax(sub))
        if 0 < idx < len(sub) - 1:
            a, b, c = sub[idx - 1], sub[idx], sub[idx + 1]
            den = a - 2 * b + c
            off = 0.5 * (a - c) / den if abs(den) > 1e-12 else 0.0
        else:
            off = 0.0
        ests.append(fr[band][idx] + off * (fr[1] - fr[0]))
    if not ests:
        return 0.0, 0
    return float(np.median(ests)), len(ests)


if __name__ == "__main__":
    import sys
    for p in sys.argv[1:]:
        f, n = f0_hps(p)
        print(f"{p.split(chr(92))[-1].split('/')[-1]:<20} F0≈{f:5.0f} Hz  ({n} 窗)")
