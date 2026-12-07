# -*- coding: utf-8 -*-
"""查看批量生成进度（只读，跑批过程中可随时执行）。

用法：双击 check-progress.cmd，或
    envs\\qwen3tts\\Scripts\\python.exe tools\\progress.py

当前阶段以日志里的 [合成]/[标注] 行为准，而不是状态文件——
状态文件在进程被强杀时会残留 “synthesizing”，直接读会误报。
"""
import argparse
import glob
import json
import os
import re
import subprocess
import sys
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import paths as P

LABEL = {
    "done": "已完成",
    "synthesizing": "合成中",
    "annotating": "标注中",
    "annotated": "待合成",
    "posting": "后期中",
    "needs_cast": "缺音色",
    "failed": "失败",
    "annotate_degraded": "标注降级",
    "pending": "待跑",
}
OPEN_STATES = {"synthesizing", "annotating", "annotated", "posting", "pending"}

RE_SYNTH = re.compile(r"^\[合成\]\s*第(\d+)章")
RE_ANNOT = re.compile(r"^\[标注\]\s*第(\d+)章")
RE_SEG = re.compile(r"\[\s*(\d+)/(\d+)\]")
RE_GEN = re.compile(r"生成\s*([\d.]+)s")


def latest_log(logs_dir, book=None):
    """优先取本书名命名的日志，否则取全目录最新的日志。

    早期脚本只认 run_*.log，导致自定义命名的日志（如 siddha_2_12.log）被忽略，
    进度显示成上一本书的旧数据。
    """
    files = glob.glob(os.path.join(logs_dir, "*.log"))
    if not files:
        return None
    if book:
        named = [f for f in files if book in os.path.basename(f)]
        if named:
            return max(named, key=os.path.getmtime)
    return max(files, key=os.path.getmtime)


def read_tail(path, limit=400_000):
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - limit))
            return fh.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return []


def gpu_line():
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.used,memory.total,utilization.gpu",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=10)
        if out.returncode != 0:
            return None
        used, total, util = [x.strip() for x in out.stdout.strip().split(",")[:3]]
        return f"显存 {used}/{total} MiB ({int(used) * 100 // int(total)}%)   GPU 利用率 {util}%"
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def last_phase(lines, pattern):
    """返回 (章号, 该行之后的行)。找不到返回 (None, [])。"""
    for i in range(len(lines) - 1, -1, -1):
        m = pattern.match(lines[i].strip())
        if m:
            return int(m.group(1)), lines[i:]
    return None, []


def main():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass

    ap = argparse.ArgumentParser(description="查看批量生成进度")
    ap.add_argument("--book", default="归途灯火")
    ap.add_argument("--state-dir", default=P.STATE_DIR)
    ap.add_argument("--final-dir", default=None,
                    help="成品目录，默认 outputs\\final\\<书名>")
    ap.add_argument("--logs-dir", default=os.path.join(ROOT, "logs"))
    ap.add_argument("--window", type=int, default=12, help="显示最后多少章")
    args = ap.parse_args()

    if not args.final_dir:
        args.final_dir = os.path.join(P.FINAL_DIR, args.book)
    state_path = os.path.join(args.state_dir, args.book + ".json")
    if not os.path.exists(state_path):
        print(f"没有找到状态文件：{state_path}")
        return 1
    with open(state_path, encoding="utf-8") as fh:
        chapters = json.load(fh).get("chapters") or {}

    log = latest_log(args.logs_dir, args.book)
    lines = read_tail(log) if log else []
    log_age = int(datetime.now().timestamp() - os.path.getmtime(log)) if log else None
    running = log_age is not None and log_age < 180

    cur_synth, synth_tail = last_phase(lines, RE_SYNTH)
    cur_annot, _ = last_phase(lines, RE_ANNOT)

    # 合成进度与速度
    seg_done = seg_total = 0
    speeds = []
    for line in synth_tail:
        m = RE_SEG.search(line)
        if m:
            seg_done, seg_total = int(m.group(1)), int(m.group(2))
        g = RE_GEN.search(line)
        if g:
            speeds.append(float(g.group(1)))

    mp3_have = {os.path.basename(p)[7:10] for p in glob.glob(
        os.path.join(args.final_dir, "chapter*.mp3"))}

    keys = sorted(chapters, key=int)
    done = [k for k in keys if chapters[k].get("status") == "done"]
    bad = [k for k in keys if chapters[k].get("status") == "failed"]
    cast = [k for k in keys if chapters[k].get("status") == "needs_cast"]
    deg = [k for k in keys if chapters[k].get("status") == "annotate_degraded"]

    now = datetime.now().strftime("%H:%M:%S")
    print()
    print("=" * 64)
    print(f"  《{args.book}》    {now}    {('运行中' if running else '已停止')}")
    print("=" * 64)

    show = keys[-args.window:] if len(keys) > args.window else keys
    for k in show:
        c = chapters[k]
        st = c.get("status", "pending")
        label = LABEL.get(st, st)

        # 用日志事实纠正状态残留：进程被强杀时状态会停在 synthesizing/annotating
        if st in OPEN_STATES:
            if int(k) == cur_synth and running:
                label = "合成中"
            elif int(k) == cur_annot and running:
                label = "标注中"
            else:
                label = "排队中" if running else "中断"

        dur = c.get("duration")
        dur_s = f"{dur / 60:.2f} 分" if isinstance(dur, (int, float)) else "-"
        segs = c.get("segments") or "-"
        has_mp3 = f"{int(k):03d}" in mp3_have
        mark = "mp3" if has_mp3 else ("wav" if st == "done" else "")
        print(f"  第{k:>4} 章  {label:<5} {dur_s:>7}  {str(segs):>4} 段  {mark}")

    print("-" * 64)
    line = f"  状态：已完成 {len(done)} 章 | 成品 mp3 {len(mp3_have)} 个"
    if cast:
        line += f" | 缺音色 {','.join(cast)}"
    if bad:
        line += f" | 失败 {','.join(bad)}"
    if deg:
        line += f" | 标注降级 {','.join(deg)}"
    print(line)

    if running and cur_synth:
        pct = seg_done * 100 // max(seg_total, 1)
        extra = ""
        avg = None
        if speeds:
            avg = sum(speeds[-12:]) / len(speeds[-12:])
            remain = (seg_total - seg_done) * avg / 60
            extra = f"   均速 {avg:.1f}s/段   本章还需 {remain:.0f} 分钟"
        print(f"  合成：第{cur_synth}章  {seg_done}/{seg_total} 段 ({pct}%){extra}")
        if cur_annot and cur_annot != cur_synth:
            print(f"  标注：第{cur_annot}章（与合成并行，不额外占时间）")

        # 整批剩余：本章剩余 + 后面还没开始的章
        after = [k for k in keys
                 if int(k) > cur_synth and chapters[k].get("status") != "done"]
        if after and avg:
            segs_done = [chapters[k]["segments"] for k in done if chapters[k].get("segments")]
            per_ch = sum(segs_done) / len(segs_done) if segs_done else 75
            total_min = (seg_total - seg_done) * avg / 60 + len(after) * per_ch * avg / 60
            h, m = int(total_min // 60), int(total_min % 60)
            span = f"{h} 小时 {m} 分" if h else f"{m} 分钟"
            print(f"  整批：还剩 {1 + len(after)} 章（{cur_synth}–{after[-1]}），预计 {span}")

    gl = gpu_line()
    if gl:
        print(f"  {gl}")
    if log:
        print(f"  日志：{os.path.relpath(log, ROOT)}  （{log_age} 秒前更新）")

    print()
    print("  最近动静：")
    for line in lines[-12:]:
        if "pad_token_id" in line:
            continue
        s = line.strip()
        if not s or re.fullmatch(r"\S+\s+\d+", s):  # 跳过「林深  6」这类统计行
            continue
        print("    " + s[:96])
    if bad or cast:
        print()
        todo = sorted(set(bad) | set(cast), key=int)
        print(f"  待补章节：{','.join(todo)}   →   run-book.cmd {todo[0]} {todo[-1]}")
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
