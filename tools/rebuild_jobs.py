# -*- coding: utf-8 -*-
"""从运行日志重建任务历史记录。

任务记录（outputs/_jobs/<id>.json）本身不在 git 里，日志在。
记录丢了一样，任务历史就没了——这个脚本按日志把记录补回来。

能重建的：书名、开始时间、跑过的章节、结束状态、日志路径、状态文件路径。
重建不了的：原始 pid、精确的章节范围表达式（按日志里出现过的章号近似）。

用法：envs\\qwen3tts\\Scripts\\python.exe -u tools\\rebuild_jobs.py [--dry]
"""
import glob
import io
import json
import os
import re
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths as P
JOBS_DIR = P.JOBS_DIR
LOGS_DIR = P.JOBS_LOGS
STATE_DIR = P.STATE_DIR
PY = os.path.join(ROOT, "envs", "qwen3tts", "Scripts", "python.exe")
RUN_BOOK = os.path.join(ROOT, "tools", "run_book.py")

NAME_RE = re.compile(r"^(?P<book>.+)_(?P<date>\d{8})_(?P<time>\d{6})$")
CHAP_RE = re.compile(r"^\s*\[.+\]\s*第(\d+)章")


def parse_log(path):
    text = io.open(path, encoding="utf-8", errors="replace").read()
    lines = [l for l in text.splitlines() if l.strip()]
    chapters = sorted({int(m) for m in CHAP_RE.findall(text)})
    sel = re.search(r"选中\s*(\d+)\s*章", text)
    wanted = int(sel.group(1)) if sel else len(chapters)
    # 跑完了会有「运行报告」收尾；停在生成中间的是被终止的
    finished = any("运行报告" in l for l in lines[-6:])
    return {"chapters": chapters, "wanted": wanted, "finished": finished}


def build(job_id, log_path):
    m = NAME_RE.match(job_id)
    if not m:
        return None
    book = m["book"]
    started = "%s-%s-%s %s:%s:%s" % (m["date"][0:4], m["date"][4:6], m["date"][6:8],
                                    m["time"][0:2], m["time"][2:4], m["time"][4:6])
    info = parse_log(log_path)
    only = info["chapters"]
    job = {
        "job_id": job_id,
        "book": book,
        "pid": 0,
        "started": started,
        "epoch": time.mktime(time.strptime(started, "%Y-%m-%d %H:%M:%S")),
        "status": "finished" if info["finished"] else "stopped",
        "mode": "full",
        "cmd": [PY, RUN_BOOK,
                "--chapters", os.path.join(ROOT, "data", "books", book, "chapters.json"),
                "--book", book, "--job-id", job_id,
                "--only", ",".join(str(c) for c in only)],
        "log": log_path,
        "isolation": "breakaway",
        "state": os.path.join(STATE_DIR, book + ".json"),
        "range": {"from": None, "to": None, "only": only},
        "tempo": None,
        "force": False,
        "reconstructed": True,
    }
    if not info["finished"]:
        job["stopped"] = time.strftime("%Y-%m-%d %H:%M:%S",
                                       time.localtime(os.path.getmtime(log_path)))
    return job


def main():
    dry = "--dry" in sys.argv
    os.makedirs(JOBS_DIR, exist_ok=True)
    made, skipped = [], []
    for log_path in sorted(glob.glob(os.path.join(LOGS_DIR, "*.log"))):
        job_id = os.path.splitext(os.path.basename(log_path))[0]
        target = os.path.join(JOBS_DIR, job_id + ".json")
        if os.path.exists(target):
            skipped.append(job_id)
            continue
        job = build(job_id, log_path)
        if not job:
            skipped.append(job_id)
            continue
        made.append(job)
        print("重建 %-28s %s %s" % (job_id, job["book"],
                                    "完成" if job["status"] == "finished" else "被终止"))
    if dry:
        print("\n--dry：只看不写")
        return 0
    for job in made:
        with open(os.path.join(JOBS_DIR, job["job_id"] + ".json"), "w",
                  encoding="utf-8") as fh:
            json.dump(job, fh, ensure_ascii=False, indent=1)
    print("\n已重建 %d 条，跳过 %d 条（已存在）" % (len(made), len(skipped)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
