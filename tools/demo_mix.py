# -*- coding: utf-8 -*-
"""从已生成的分段文件拼一个试听片段，不用等整章跑完。

用途：音色/语速/停顿调整后想立刻听效果，但整章还要十几分钟。
      直接拿磁盘上已有的 segments，按当前拼接规则拼前 N 段。

用法：
    python tools/demo_mix.py --book 远行记 --chapter 1 --segments 40 --tempo 0.9
    python tools/demo_mix.py --book 远行记 --chapter 1 --segments 40 --tempo 0.9 --mp3

规则与 qwen3_audiobook.synthesize_chapter 一致：章首尾留白、逐段裁首尾静音、
按标点决定停顿、按 tempo 变速（停顿做 1/tempo 预补偿）。
"""
import argparse
import glob
import os
import subprocess
import sys
import wave

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)

import qwen3_audiobook as qa  # noqa: E402
from build_audiobook import parse_script  # noqa: E402


def pick_segments(seg_dir, count):
    """按序号取最新的一份段文件。

    同一个 index 可能有多个 key（改过切分/音色后旧文件不会删），
    取修改时间最新的，才是当前规则生成的那一份。
    """
    by_index = {}
    for p in glob.glob(os.path.join(seg_dir, "*.wav")):
        head = os.path.basename(p).split("-")[0]
        try:
            idx = int(head)
        except ValueError:
            continue
        if idx not in by_index or os.path.getmtime(p) > os.path.getmtime(by_index[idx]):
            by_index[idx] = p
    return {i: by_index[i] for i in range(1, count + 1) if i in by_index}


def main():
    ap = argparse.ArgumentParser(description="用已有分段拼试听片段（不需要 GPU）")
    ap.add_argument("--book", required=True)
    ap.add_argument("--chapter", type=int, required=True)
    ap.add_argument("--segments", type=int, default=40, help="拼前 N 段")
    ap.add_argument("--tempo", type=float, default=1.0, help="语速倍率，<1 更慢")
    ap.add_argument("--max-line-chars", type=int, default=90)
    ap.add_argument("--mp3", action="store_true", help="顺便转 mp3（做响度标准化）")
    ap.add_argument("-o", "--out", default=None)
    args = ap.parse_args()

    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass

    ch_dir = os.path.join(ROOT, "outputs", "qwen_audiobook", args.book,
                          f"chapter{args.chapter:03d}")
    script = os.path.join(ROOT, "scripts", args.book, f"chapter{args.chapter:03d}.txt")
    if not os.path.isdir(ch_dir) or not os.path.exists(script):
        raise SystemExit(f"缺目录或剧本：{ch_dir} / {script}")

    lines, _ = parse_script(open(script, encoding="utf-8-sig").read(),
                            default_role="旁白", default_language="ZH",
                            max_line_chars=args.max_line_chars)
    segs = pick_segments(os.path.join(ch_dir, "segments"), args.segments)

    timeline = []
    for i, ln in enumerate(lines[:args.segments], 1):
        p = segs.get(i)
        if not p:
            continue
        data, sr = qa.read_wav(p)
        data = qa.to_rate(data, sr)
        data = qa.trim_silence(data, qa.SR_OUT)
        timeline.append({"index": i, "role": ln.role, "text": ln.speech_text, "data": data})
    if not timeline:
        raise SystemExit("没有可用的段文件")

    tempo = args.tempo or 1.0
    for idx, it in enumerate(timeline):
        nxt = timeline[idx + 1]["role"] if idx + 1 < len(timeline) else None
        gap = qa.gap_after(it["text"], it["role"], nxt, is_last=(idx == len(timeline) - 1))
        it["gap_ms"] = gap / tempo

    edge = int(qa.SR_OUT * (qa.CHAPTER_EDGE_MS / tempo) / 1000)
    chunks = [np.zeros(edge, dtype=np.float32)]
    for it in timeline:
        chunks.append(it["data"].astype(np.float32))
        chunks.append(np.zeros(int(qa.SR_OUT * it["gap_ms"] / 1000), dtype=np.float32))

    full = np.concatenate(chunks)
    peak = float(np.abs(full).max()) or 1.0
    if peak > 0.99:
        full = full * (0.95 / peak)

    out = args.out or os.path.join(ROOT, "outputs", "_demo",
                                   f"{args.book}_ch{args.chapter:03d}_{len(timeline)}seg.wav")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with wave.open(out, "wb") as h:
        h.setnchannels(1)
        h.setsampwidth(2)
        h.setframerate(qa.SR_OUT)
        h.writeframes((np.clip(full, -1, 1) * 32767).astype(np.int16).tobytes())

    dur = len(full) / qa.SR_OUT
    if tempo != 1.0:
        new_dur = qa.apply_tempo(out, tempo)
        if new_dur:
            dur = new_dur

    chars = sum(len(it["text"]) for it in timeline)
    print(f"试听片段: {out}")
    print(f"  {len(timeline)} 段  {dur:.1f}s ({dur/60:.2f} 分)  "
          f"{chars} 字  {chars/dur:.2f} 字/秒  (tempo {tempo:g}x)")

    if args.mp3:
        dst = os.path.splitext(out)[0] + ".mp3"
        proc = subprocess.run(
            [sys.executable, os.path.join(HERE, "postprocess_audio.py"),
             "file", out, "-o", dst],
            capture_output=True, text=True, encoding="utf-8", errors="replace")
        tail = [l for l in (proc.stdout or "").splitlines() if "结果" in l]
        print("  " + (tail[-1].strip() if tail else f"后期失败 rc={proc.returncode}"))
        print(f"  mp3: {dst}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
