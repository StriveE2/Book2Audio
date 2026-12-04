# -*- coding: utf-8 -*-
"""只重新拼接（不加载模型）。

用途：调整了 gap_after / trim_silence 等“拼接期”规则后，段音频不必重生成，
      用这个工具把已有 segments 按新规则重拼一遍，几十秒就能更新整章。

用法：
    python tools/remix.py --book 远行记 --chapters 2-7 [--post]
    python tools/remix.py --book 远行记 --all

规则与 qwen3_audiobook.synthesize_chapter 保持一致：章首尾留白 900ms、
逐段裁首尾静音、按标点决定段间停顿。
"""
import argparse
import glob
import json
import os
import sys
import wave

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)

import qwen3_audiobook as qa  # noqa: E402  （复用 gap_after / trim_silence / read_wav）


def ts(t):
    h_, r = divmod(t, 3600)
    m_, s_ = divmod(r, 60)
    return f"{int(h_):02d}:{int(m_):02d}:{int(s_):02d},{int((s_ % 1) * 1000):03d}"


def remix_one(ch_dir, no_trim=False):
    stem = os.path.basename(os.path.normpath(ch_dir))
    tl_path = os.path.join(ch_dir, stem + ".timeline.json")
    if not os.path.exists(tl_path):
        print(f"  跳过（无 timeline）：{ch_dir}")
        return None
    items = json.load(open(tl_path, encoding="utf-8"))
    if not items:
        return None

    segs = {}
    for p in glob.glob(os.path.join(ch_dir, "segments", "*.wav")):
        try:
            segs[int(os.path.basename(p).split("-")[0])] = p
        except ValueError:
            pass

    total_gap_before = sum(i.get("gap_ms", 0) for i in items)
    resolved = []
    for it in items:
        p = segs.get(it["index"])
        if not p:
            continue
        data, sr = qa.read_wav(p)
        data = qa.to_rate(data, sr)
        if not no_trim:
            data = qa.trim_silence(data, qa.SR_OUT)
        resolved.append({"index": it["index"], "role": it["role"],
                         "text": it["text"], "data": data})

    for idx, it in enumerate(resolved):
        nxt = resolved[idx + 1]["role"] if idx + 1 < len(resolved) else None
        it["gap_ms"] = qa.gap_after(it["text"], it["role"], nxt,
                                    is_last=(idx == len(resolved) - 1))
    total_gap_after = sum(i["gap_ms"] for i in resolved)

    chunks = [np.zeros(int(qa.SR_OUT * qa.CHAPTER_EDGE_MS / 1000), dtype=np.float32)]
    cursor = qa.CHAPTER_EDGE_MS / 1000.0
    for it in resolved:
        it["dur"] = round(len(it["data"]) / qa.SR_OUT, 3)
        it["start"] = round(cursor, 3)
        cursor += it["dur"] + it["gap_ms"] / 1000.0
        chunks.append(it["data"].astype(np.float32))
        chunks.append(np.zeros(int(qa.SR_OUT * it["gap_ms"] / 1000), dtype=np.float32))

    full = np.concatenate(chunks)
    peak = float(np.abs(full).max()) or 1.0
    if peak > 0.99:
        full = full * (0.95 / peak)
    wav_path = os.path.join(ch_dir, stem + ".wav")
    with wave.open(wav_path, "wb") as h:
        h.setnchannels(1)
        h.setsampwidth(2)
        h.setframerate(qa.SR_OUT)
        h.writeframes((np.clip(full, -1, 1) * 32767).astype(np.int16).tobytes())

    with open(os.path.join(ch_dir, stem + ".srt"), "w", encoding="utf-8") as f:
        for n, it in enumerate(resolved, 1):
            f.write(f"{n}\n{ts(it['start'])} --> {ts(it['start'] + it['dur'])}\n{it['text']}\n\n")

    new_tl = [{k: it[k] for k in ("index", "role", "text", "start", "dur", "gap_ms")}
              for it in resolved]
    with open(tl_path, "w", encoding="utf-8") as f:
        json.dump(new_tl, f, ensure_ascii=False, indent=1)

    dur = len(full) / qa.SR_OUT
    print(f"  {stem}: {len(resolved)} 段  {dur/60:.2f} 分钟  "
          f"停顿合计 {total_gap_before}ms → {total_gap_after}ms")
    return wav_path


def main():
    ap = argparse.ArgumentParser(description="按最新拼接规则重拼已有章节（不需要 GPU）")
    ap.add_argument("--book", required=True)
    ap.add_argument("--chapters", default="", help="如 2-7 或 3,5,9")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--no-trim", action="store_true", help="不裁段首尾静音")
    ap.add_argument("--post", action="store_true", help="重拼后顺便做响度标准化出 mp3")
    args = ap.parse_args()

    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass

    root = os.path.join(ROOT, "outputs", "qwen_audiobook", args.book)
    if not os.path.isdir(root):
        raise SystemExit(f"找不到 {root}")

    nums = set()
    if args.all:
        nums = {int(os.path.basename(p)[-3:]) for p in glob.glob(os.path.join(root, "chapter*"))
                if os.path.isdir(p)}
    else:
        for part in args.chapters.split(","):
            part = part.strip()
            if not part:
                continue
            if "-" in part:
                a, b = part.split("-")
                nums.update(range(int(a), int(b) + 1))
            else:
                nums.add(int(part))

    for n in sorted(nums):
        d = os.path.join(root, f"chapter{n:03d}")
        if not os.path.isdir(d):
            continue
        wav = remix_one(d, no_trim=args.no_trim)
        if wav and args.post:
            # 复用后期脚本，保证两遍 loudnorm 与正式流程一致
            import subprocess
            dst_dir = os.path.join(ROOT, "outputs", "final", args.book)
            os.makedirs(dst_dir, exist_ok=True)
            dst = os.path.join(dst_dir, f"chapter{n:03d}.mp3")
            proc = subprocess.run(
                [sys.executable, os.path.join(HERE, "postprocess_audio.py"),
                 "file", wav, "-o", dst],
                capture_output=True, text=True, encoding="utf-8", errors="replace")
            tl = [l for l in (proc.stdout or "").splitlines() if "结果" in l or "输出" in l]
            print("    " + (tl[-1].strip() if tl else f"后期失败 rc={proc.returncode}"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
