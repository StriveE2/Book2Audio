# -*- coding: utf-8 -*-
"""给人声加背景音乐（带自动闪避）。

做法：
  1. 背景音乐循环铺满人声长度
  2. 用 sidechaincompress 让旁白一开口就把音乐压下去（闪避），说完自动抬回来
  3. 混音后再做响度标准化（复用 postprocess_audio 的两遍 loudnorm）

单独合成完的成品（outputs/final/<书>/chapterNNN.mp3）也可以直接加，不用重跑 TTS。

用法：
    # 已经有配乐
    python tools/add_bgm.py --voice 有声音.wav --bgm BGM.wav -o 带配乐.mp3
    # 现场生成一条（无版权，程序合成）
    python tools/add_bgm.py --voice 有声音.wav --make-bgm tense -o 带配乐.mp3
"""
import argparse
import json
import os
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import paths as P


def find_ffmpeg():
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    base = os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WinGet\Packages")
    if os.path.isdir(base):
        for name in os.listdir(base):
            if name.lower().startswith("gyan.ffmpeg"):
                p = os.path.join(base, name)
                for sub, _, files in os.walk(p):
                    if "ffmpeg.exe" in files:
                        return os.path.join(sub, "ffmpeg.exe")
    raise SystemExit("找不到 ffmpeg")


def probe_duration(path):
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return 0.0
    out = subprocess.run([ffprobe, "-v", "error", "-show_entries",
                          "format=duration", "-of", "csv=p=0", path],
                         capture_output=True, text=True).stdout.strip()
    try:
        return float(out)
    except ValueError:
        return 0.0


def make_bgm(duration, style, out):
    from make_bgm import build
    import wave
    import numpy as np
    data = build(duration + 4.0, style)
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    with wave.open(out, "wb") as h:
        h.setnchannels(1)
        h.setsampwidth(2)
        h.setframerate(24000)
        h.writeframes((np.clip(data, -1, 1) * 32767).astype(np.int16).tobytes())
    print(f"  配乐已生成: {out}  ({duration + 4:.0f}s, {style})")
    return out


def mix(voice, bgm, out, gain_db=-19.0, duck=True, tail=2.5):
    ffmpeg = find_ffmpeg()
    dur = probe_duration(voice)
    # 闪避参数：旁白一响就压下去，说完慢慢抬回来
    if duck:
        chain = (f"[1:a]volume={gain_db}dB[bg];"
                 f"[bg][0:a]sidechaincompress="
                 f"threshold=0.02:ratio=9:attack=12:release=650:makeup=1[duck];"
                 f"[0:a][duck]amix=inputs=2:duration=first:normalize=0,"
                 f"alimiter=limit=0.95,apad=pad_dur={tail}[out]")
    else:
        chain = (f"[1:a]volume={gain_db}dB[bg];"
                 f"[0:a][bg]amix=inputs=2:duration=first:normalize=0,"
                 f"alimiter=limit=0.95,apad=pad_dur={tail}[out]")

    cmd = [ffmpeg, "-hide_banner", "-nostats", "-y",
           "-i", voice, "-stream_loop", "-1", "-i", bgm,
           "-filter_complex", chain, "-map", "[out]",
           "-ar", "24000", "-ac", "1",
           "-c:a", "pcm_s16le", out]
    proc = subprocess.run(cmd, capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise SystemExit("混音失败：" + (proc.stderr or "")[-400:])
    return out, dur


def main():
    ap = argparse.ArgumentParser(description="给人声加背景音乐（自动闪避）")
    ap.add_argument("--voice", required=True, help="人声文件（wav/mp3）")
    ap.add_argument("--bgm", default=None, help="已有配乐文件")
    ap.add_argument("--make-bgm", dest="make", choices=["tense", "epic", "calm"],
                    default=None, help="现场合成一条配乐（无版权）")
    ap.add_argument("--gain", type=float, default=-19.0,
                    help="配乐音量（dB，相对人声），默认 -19；越接近 0 越响")
    ap.add_argument("--no-duck", action="store_true", help="不闪避（音乐持续同音量）")
    ap.add_argument("-o", "--out", required=True)
    args = ap.parse_args()

    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass

    if not os.path.exists(args.voice):
        raise SystemExit(f"找不到人声文件：{args.voice}")

    bgm = args.bgm
    if args.make and not bgm:
        dur = probe_duration(args.voice) or 300.0
        bgm = os.path.join(P.BGM_DIR,
                           f"bgm_{args.make}_{int(dur)}s.wav")
        if not os.path.exists(bgm):
            bgm = make_bgm(dur, args.make, bgm)
    if not bgm or not os.path.exists(bgm):
        raise SystemExit("需要 --bgm 或 --make-bgm")

    os.makedirs(os.path.dirname(os.path.abspath(args.out)) or ".", exist_ok=True)
    tmp = os.path.splitext(args.out)[0] + "_mix.wav"
    mix(args.voice, bgm, tmp, gain_db=args.gain, duck=not args.no_duck)
    print(f"  混音完成: {tmp}")

    # 标准化到有声书口径（-16 LUFS / -1.5 dBTP），与无配乐版保持一致
    post = os.path.join(HERE, "postprocess_audio.py")
    proc = subprocess.run([sys.executable, post, "file", tmp, "-o", args.out],
                          capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    line = [l for l in (proc.stdout or "").splitlines() if "结果" in l]
    print("  " + (line[-1].strip() if line else f"后期 rc={proc.returncode}"))
    if os.path.exists(tmp):
        os.remove(tmp)
    print(f"  输出: {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
