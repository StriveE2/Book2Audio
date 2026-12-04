# -*- coding: utf-8 -*-
"""把一段音乐做成交叉淡化的无缝循环，铺满指定时长。

为什么需要：FMA 上的免费曲目普遍只有 1-2 分钟，有声书一章 15-20 分钟，
直接首尾硬接会在接缝处出现「咔」声和突兀的段落跳跃。
这里把结尾 crossfade 秒与原开头叠加，得到一个首尾能自然衔接的循环体，
再循环铺满目标长度，最后整体淡入淡出。

用法：
    python tools/loop_music.py --src a.mp3 --duration 470 -o loop.wav
    python tools/loop_music.py --src a.mp3 b.mp3 c.mp3 --duration 470 -o loop.wav
"""
import argparse
import os
import subprocess
import sys
import wave

import numpy as np

SR = 24000


def load(path, sr=SR):
    """任意格式 → 单声道 float32。用 ffmpeg 解码，省得处理各种编码。"""
    import shutil
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise SystemExit("找不到 ffmpeg")
    tmp = path + ".tmp.wav"
    proc = subprocess.run([ffmpeg, "-hide_banner", "-nostats", "-y", "-i", path,
                           "-ar", str(sr), "-ac", "1", "-c:a", "pcm_s16le", tmp],
                          capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise SystemExit(f"解码失败 {path}: " + (proc.stderr or "")[-200:])
    w = wave.open(tmp)
    d = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
    w.close()
    os.remove(tmp)
    return d


def seamless(data, sr, crossfade=3.0):
    """尾与头交叉淡化，返回一个首尾可无缝衔接的循环体。"""
    cf = int(crossfade * sr)
    n = len(data)
    if cf * 2 >= n:
        return data
    body = data[:n - cf].copy()
    fi = np.linspace(0, 1, cf, dtype=np.float32) ** 1.5
    fo = 1.0 - fi
    body[:cf] = data[:cf] * fi + data[n - cf:] * fo
    return body


def build(sources, duration, sr=SR, crossfade=3.0, between=1.5):
    parts = [seamless(load(p, sr), sr, crossfade) for p in sources]
    if not parts:
        raise SystemExit("没有可用音源")
    # 多首曲目串成一个长循环体，段间留一点空隙避免硬切
    gap = np.zeros(int(between * sr), dtype=np.float32)
    unit = np.concatenate([np.concatenate([p, gap]) for p in parts])
    unit = seamless(unit, sr, crossfade)

    need = int(duration * sr)
    reps = int(np.ceil(need / len(unit)))
    out = np.tile(unit, reps)[:need].copy()

    fade = int(4.0 * sr)
    if fade * 2 < need:
        out[:fade] *= np.linspace(0, 1, fade) ** 2
        out[-fade:] *= np.linspace(1, 0, fade) ** 2
    return out


def main():
    ap = argparse.ArgumentParser(description="生成无缝循环背景音轨")
    ap.add_argument("--src", nargs="+", required=True, help="一个或多个音源")
    ap.add_argument("--duration", type=float, required=True, help="目标时长（秒）")
    ap.add_argument("--crossfade", type=float, default=3.0, help="循环接缝交叉淡化秒数")
    ap.add_argument("-o", "--out", required=True)
    args = ap.parse_args()

    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass

    data = build(args.src, args.duration, crossfade=args.crossfade)
    os.makedirs(os.path.dirname(os.path.abspath(args.out)) or ".", exist_ok=True)
    with wave.open(args.out, "wb") as h:
        h.setnchannels(1)
        h.setsampwidth(2)
        h.setframerate(SR)
        h.writeframes((np.clip(data, -1, 1) * 32767).astype(np.int16).tobytes())

    rms = float(np.sqrt((data ** 2).mean()))
    print(f"已生成: {args.out}")
    print(f"  {len(args.src)} 个音源 | {len(data)/SR:.0f}s | "
          f"峰值 {20*np.log10(max(np.abs(data).max(),1e-9)):.1f} dBFS | "
          f"RMS {20*np.log10(max(rms,1e-9)):.1f} dBFS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
