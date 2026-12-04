# -*- coding: utf-8 -*-
"""批量为已合成章节配背景音乐。

每章从同一条长循环中截取不同起点，降低跨章的听觉重复感；
截取长度等于该章时长，因此不会在章内出现循环接缝。
"""
import glob
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
PY = os.path.join(ROOT, "envs", "qwen3tts", "Scripts", "python.exe")
SRC = ["outputs/bgm/india/indian_ambience.mp3",
       "outputs/bgm/india/sacred_india.mp3",
       "outputs/bgm/india/mumbai_mood.mp3"]
MASTER = os.path.join(ROOT, "outputs", "bgm", "india", "_master_2400.wav")
OUT_DIR = os.path.join(ROOT, "outputs", "final", "远行记_bgm")
WAV_DIR = os.path.join(ROOT, "outputs", "qwen_audiobook", "远行记")


def probe(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                          "-of", "csv=p=0", path], capture_output=True, text=True).stdout.strip()
    try:
        return float(out)
    except ValueError:
        return 0.0


def main():
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass

    os.makedirs(OUT_DIR, exist_ok=True)

    # 1) 先做一条足够长的母带，避免每章重复生成
    if not os.path.exists(MASTER):
        subprocess.run([PY, os.path.join(ROOT, "tools", "loop_music.py"),
                        "--src", *SRC, "--duration", "2400", "-o", MASTER], check=True)

    wavs = sorted(glob.glob(os.path.join(WAV_DIR, "chapter*", "chapter*.wav")))
    total = len(wavs)
    for i, wav in enumerate(wavs, 1):
        num = int(os.path.basename(wav)[7:10])
        dst = os.path.join(OUT_DIR, f"chapter{num:03d}.mp3")
        if os.path.exists(dst):
            print(f"[{i}/{total}] 第{num}章 已存在，跳过")
            continue
        dur = probe(wav) or 900.0
        # 每章换一个起点，跨度 137 秒（互质，避免同一段反复出现）
        span = max(1.0, 2400.0 - dur - 10)
        offset = ((num - 1) * 137.0) % span
        seg = os.path.join(ROOT, "outputs", "bgm", "india", f"_seg_ch{num:03d}.wav")
        subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-y", "-ss", f"{offset:.1f}",
                        "-i", MASTER, "-t", f"{dur:.2f}",
                        "-ar", "24000", "-ac", "1", "-c:a", "pcm_s16le", seg],
                       capture_output=True)
        print(f"[{i}/{total}] 第{num}章 {dur/60:.1f}分 起点{offset:.0f}s …", flush=True)
        proc = subprocess.run([PY, os.path.join(ROOT, "tools", "add_bgm.py"),
                               "--voice", wav, "--bgm", seg, "--gain", "-21", "-o", dst],
                              capture_output=True, text=True, encoding="utf-8", errors="replace")
        tail = [l for l in (proc.stdout or "").splitlines() if "结果" in l]
        print("    " + (tail[-1].strip() if tail else f"失败 rc={proc.returncode}"))
        if os.path.exists(seg):
            os.remove(seg)
    print("全部完成")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
