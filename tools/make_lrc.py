# -*- coding: utf-8 -*-
"""把章节的 SRT / timeline 转成 LRC 歌词格式。

LRC 特点：
- 时间戳格式 [mm:ss.xx]，只有起点没有终点（与 SRT 不同）
- 支持 ID3 风格的 [ar:] [ti:] [al:] [by:] 元信息标签
- 播放器按时间轴高亮当前行，适合音乐/有声书同步显示

支持两种模式：
  simple   只写台词（默认）
  role     台词前加角色名，形如 [远行记]台词，便于区分说话人

用法：
    python tools/make_lrc.py --book 远行记
    python tools/make_lrc.py --book 远行记 --role --dest outputs/final/远行记_bgm
"""
import argparse
import glob
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import paths as P


def ts_lrc(seconds):
    """秒 → [mm:ss.xx]，LRC 标准是两位百分秒。"""
    m, s = divmod(max(0.0, seconds), 60.0)
    return f"[{int(m):02d}:{s:05.2f}]"


def parse_srt(path):
    """兜底：从 SRT 解析 (起点秒, 文本)。"""
    text = open(path, encoding="utf-8").read().strip()
    out = []
    for block in re.split(r"\n\s*\n", text):
        lines = block.splitlines()
        if len(lines) < 3:
            continue
        m = re.match(r"(\d\d):(\d\d):(\d\d),(\d\d\d)\s*-->\s*", lines[1])
        if not m:
            continue
        h, mi, s, ms = map(int, m.groups())
        sec = h * 3600 + mi * 60 + s + ms / 1000.0
        out.append((sec, "\n".join(lines[2:])))
    return out


def load_entries(ch_dir, stem, prefer_timeline=True):
    """优先读 timeline.json（含角色），否则退回 SRT。"""
    tl_path = os.path.join(ch_dir, stem + ".timeline.json")
    if prefer_timeline and os.path.exists(tl_path):
        tl = json.load(open(tl_path, encoding="utf-8"))
        if tl:
            return [(float(t["start"]), t.get("role", ""), t["text"]) for t in tl]
    srt = os.path.join(ch_dir, stem + ".srt")
    if os.path.exists(srt):
        return [(sec, "", txt) for sec, txt in parse_srt(srt)]
    return []


def main():
    ap = argparse.ArgumentParser(description="SRT / timeline → LRC 字幕")
    ap.add_argument("--book", required=True)
    ap.add_argument("--role", action="store_true", help="台词前加 [角色名]")
    ap.add_argument("--dest", default=None,
                    help="输出目录，默认 outputs/final/<书名>")
    ap.add_argument("--artist", default="", help="LRC 的 [ar:] 标签")
    ap.add_argument("--title", default=None, help="整本标题，写进每章 [al:]")
    args = ap.parse_args()

    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass

    src_root = os.path.join(P.AUDIOBOOK_DIR, args.book)
    dest = args.dest or os.path.join(P.FINAL_DIR, args.book)
    os.makedirs(dest, exist_ok=True)

    ch_dirs = sorted(glob.glob(os.path.join(src_root, "chapter*")))
    total = 0
    for ch in ch_dirs:
        stem = os.path.basename(ch)
        if not os.path.isdir(ch):
            continue
        entries = load_entries(ch, stem)
        if not entries:
            print(f"跳过 {stem}：无 timeline / srt")
            continue

        # LRC 元信息
        meta = [f"[ar:{args.artist}]"] if args.artist else []
        meta.append(f"[al:{args.title or args.book}]")
        meta.append(f"[ti:{stem}]")
        meta.append(f"[by:Book2Audio]")

        lines = []
        for sec, role, text in entries:
            text = re.sub(r"\s+", " ", text).strip()
            if not text:
                continue
            if args.role and role:
                text = f"[{role}]{text}"
            lines.append(ts_lrc(sec) + text)

        out = os.path.join(dest, stem + ".lrc")
        with open(out, "w", encoding="utf-8") as f:
            f.write("\n".join(meta + lines) + "\n")
        total += len(lines)
        print(f"{stem}.lrc  {len(lines)} 条")

    print(f"\n完成：{len(ch_dirs)} 章，共 {total} 条 → {dest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
