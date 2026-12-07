#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""整本书批量调度器：标注 → 音色闸门 → 合成 → 后期，一条命令跑完。

为什么要单独一个调度器：
- annotate_llm.py 一次只能标一章（--seq 是单个整数），合成脚本一次只吃一个剧本。
  461 章意味着手工 900 多次调用，中途断了没人接得上。
- 标注走外部 LLM（网络 IO，不占 GPU），合成占满 GPU，两者资源正交，可以流水线并行：
  合成第 N 章的同时标注第 N+1 章。全书规模下标注的 6.5 小时会被 100 小时合成完全掩盖。

关键行为：
1. **断点续跑**：每章状态写 outputs/_state/<book>.json，中断后重跑自动跳过已完成章节。
2. **致命错误即停**：外部 LLM 欠费 / Key 失效时，立刻停止派发新任务，当前章合成完成后
   退出（进度不丢），并写告警。绝不降级继续跑。
3. **音色闸门**：标注发现的未知角色若超过阈值，该章不合成，列入待补清单，
   避免用旁白声音念出男性角色这种事故。
4. **合成常驻**：worker 进程只加载一次模型，省掉每章约 60s 冷启动。

用法：
    # 先跑 10 章压测
    python tools\\run_book.py --from 1 --to 10
    # 补跑指定章节
    python tools\\run_book.py --only 37,38,41
    # 只做标注，不合成
    python tools\\run_book.py --from 1 --to 20 --skip-synth
"""
import argparse
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
AUDIOBOOK_ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
from annotate_llm import raise_alert, log  # noqa: E402

PY = sys.executable
ANNOTATE_PY = os.path.join(HERE, "annotate_llm.py")
SYNTH_PY = os.path.join(HERE, "qwen3_audiobook.py")
POST_PY = os.path.join(HERE, "postprocess_audio.py")

EXIT_OK = 0
EXIT_FATAL = 5

FRONT_MATTER = ("简介", "前言", "序章", "序言", "引子", "楔子")


def now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def load_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return default


def save_json_atomic(path, obj):
    """原子写 + 重试。

    Windows 上杀软/索引服务偶发占用 .tmp 句柄，一次 PermissionError 就让
    整批 2 小时的进度记录崩掉，代价太大。这里重试几次再放弃。
    """
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    last = None
    for i in range(5):
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(obj, fh, ensure_ascii=False, indent=1)
            os.replace(tmp, path)
            return
        except PermissionError as exc:
            last = exc
            time.sleep(0.4 * (i + 1))
    raise last


class EventLog:
    """结构化事件流：outputs/_state/<book>.events.jsonl。

    为什么不再靠日志：progress.py 用正则从日志里抓「[合成] 第N章」，日志措辞
    一改就失效，而且拿不到段级进度、分不清是本次运行还是上次残留。事件流
    一行一个 JSON，追加写、崩溃安全，任何前端（MCP / Web / 终端）都直接消费。

    文件会随跑批无限增长（一本 461 章约 10 万行），启动时裁到尾部上限即可——
    前端本来就只关心最近这次运行。
    """

    def __init__(self, path, max_lines=6000):
        self.path = path
        self.max_lines = max_lines
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self._compact()

    def _compact(self):
        try:
            if not os.path.exists(self.path):
                return
            with open(self.path, encoding="utf-8", errors="replace") as fh:
                rows = fh.readlines()
            if len(rows) <= self.max_lines:
                return
            with open(self.path, "w", encoding="utf-8") as fh:
                fh.writelines(rows[-self.max_lines:])
        except OSError:
            pass

    def emit(self, event, **kw):
        # 位置参数叫 event 而不是 kind：调用处会带 kind="failed" 这类业务字段，
        # 若形参同名会直接 TypeError（已踩过）。
        rec = {"ts": now(), "kind": event}
        rec.update(kw)
        try:
            # 逐条 open/append 而不常驻句柄：跑批进程随时可能被杀，
            # 缓冲里的事件丢了就等于前端进度倒退。
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError:
            pass


def build_tasks(chapters):
    """把 chapters.json 变成任务列表，并算出真实章号。

    注意本书 chapters.json 的第 1 项是「简介」，所以 seq 与章号错位 1。
    这里优先从标题里的「第N章」解析章号，解析不到才用 seq 推算。

    踩过的坑：曾把「序章」当作前置内容关键词做子串匹配，结果
    「第417章 所有过往，皆为序章」被整章丢掉。凡标题里带明确章号的一律
    按章号处理，只有「没有章号」的才可能是简介/前言。
    """
    has_front = bool(chapters) and any(k in chapters[0].get("title", "") for k in FRONT_MATTER)
    offset = 1 if has_front else 0
    tasks, seen, conflicts = [], set(), []
    for idx, ch in enumerate(chapters):
        seq = ch.get("seq", idx + 1)
        title = (ch.get("title") or "").strip()
        m = re.search(r"第\s*(\d+)\s*章", title)
        if m:
            num = int(m.group(1))
        else:
            if idx == 0 and any(k in title for k in FRONT_MATTER):
                continue
            num = seq - offset
        if num <= 0:
            continue
        if num in seen:
            conflicts.append((num, title))
            continue
        seen.add(num)
        tasks.append({"num": num, "seq": seq, "title": title})
    if conflicts:
        log(f"[WARN] 章号重复，已跳过：{conflicts[:5]}")
    tasks.sort(key=lambda t: t["num"])
    return tasks


def chapter_dirname(num):
    return f"chapter{num:03d}"


def utf8_env():
    """子进程统一用 UTF-8 stdio。

    cmd.exe 下 Python 默认用 ANSI 代码页（GBK）读写 stdio，而本脚本按 UTF-8
    读写子进程，中文路径与中文日志都会乱码/找不到文件。显式固定成 UTF-8。
    """
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def run_annotate(task, args):
    """调用标注器。返回 (returncode, script, meta)。"""
    script = os.path.join(args.scripts_dir, chapter_dirname(task["num"]) + ".txt")
    os.makedirs(args.scripts_dir, exist_ok=True)
    cmd = [PY, ANNOTATE_PY,
           "--chapters", args.chapters,
           "--seq", str(task["seq"]),
           "--out", script,
           "--delay", str(args.delay)]
    if args.cast:
        cmd += ["--cast", args.cast]
    proc = subprocess.run(cmd, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", cwd=AUDIOBOOK_ROOT,
                          env=utf8_env())
    for line in (proc.stderr or "").rstrip().splitlines():
        log("    " + line)
    meta_path = os.path.splitext(script)[0] + ".meta.json"
    meta = load_json(meta_path, {}) or {}
    return proc.returncode, script, meta


class SynthWorker:
    """常驻合成子进程。日志走 stderr 直接进控制台，stdout 只传 JSON 协议。"""

    def __init__(self, args, on_event=None):
        self.args = args
        self.on_event = on_event or (lambda ev: None)
        self.proc = None

    def _read_json(self):
        """读一行协议。跳过非 JSON 噪声，把进度事件转交给回调。

        transformers 首次生成时会往 stdout 打 "Setting pad_token_id..." 之类的
        提示，直接 json.loads 会炸，而且这些行不属于任何一章的返回值。

        事件与响应的区分靠键：响应一定带 status，事件一定带 event 且没有
        status。worker 在合成过程中可以在同一个通道里穿插进度行，父进程
        不会把进度误判成本章结果。
        """
        while True:
            line = self.proc.stdout.readline()
            if not line:
                return None
            s = line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
            except json.JSONDecodeError:
                log(f"  [worker] 忽略非协议输出：{s[:100]}")
                continue
            if isinstance(obj, dict) and "event" in obj and "status" not in obj:
                try:
                    self.on_event(obj["event"])
                except Exception:
                    pass
                continue
            return obj

    def start(self):
        cmd = [PY, SYNTH_PY, "--serve",
               "--max-line-chars", str(self.args.max_line_chars),
               "--tempo", f"{getattr(self.args, 'tempo', 1.0):g}"]
        # 参考音色按书存放，worker 要知道去哪本书的目录里找
        book = getattr(self.args, "book", "") or ""
        if book:
            cmd += ["--book", book]
        if self.args.allow_fallback:
            cmd.append("--allow-fallback")
        # worker 的 stdio 必须显式指定 UTF-8。
        # 否则在 cmd.exe 里启动时（默认 ANSI 代码页），Python 会用 GBK 解 stdin，
        # 而父进程写的是 UTF-8，中文路径（scripts\归途灯火\...）会被解码成乱码，
        # 表现为 "No such file or directory" 但文件其实存在。
        env = utf8_env()
        self.proc = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=None,
            text=True, encoding="utf-8", bufsize=1, cwd=AUDIOBOOK_ROOT, env=env)
        hello = self._read_json()
        if not hello or hello.get("status") != "ready":
            log(f"  [worker] 未收到 ready 握手：{hello}")
        return self

    def run_chapter(self, task, script, out_dir):
        if self.proc is None or self.proc.poll() is not None:
            log("  [worker] 进程不在，重启")
            self.start()
        req = {"chapter": chapter_dirname(task["num"]), "script": script, "out": out_dir}
        try:
            self.proc.stdin.write(json.dumps(req, ensure_ascii=False) + "\n")
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            return {"status": "error", "error": f"worker 写入失败：{exc}"}
        res = self._read_json()
        if res is None:
            return {"status": "error", "error": "worker 无响应（进程可能已崩溃）"}
        return res

    def close(self):
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.stdin.write(json.dumps({"cmd": "exit"}) + "\n")
                self.proc.stdin.flush()
                self.proc.wait(timeout=20)
            except Exception:
                self.proc.kill()


def unknown_of(meta, min_hits=3):
    """返回 (需要补音色的角色, 全部未知角色)。

    出现 1-2 次的多半是「后座一个叫王勇的」这种一次性路人，为它挡掉整章
    不划算——旁白音色也是男声，串音色但不串性别。阈值以上才值得停机补音色。
    """
    unk = (meta or {}).get("unknown_speakers") or {}
    blocking = {k: v for k, v in unk.items() if v >= min_hits}
    return blocking, unk


def postprocess_chapter(wav, num, args):
    """合成完成后做响度标准化，产出 outputs/final/chapterNNN.mp3。

    失败不改变本章「已完成」的判定（wav 已经在了，可随时手动重做后期）。
    """
    os.makedirs(args.final_dir, exist_ok=True)
    dst = os.path.join(args.final_dir, chapter_dirname(num) + ".mp3")
    if os.path.exists(dst) and os.path.getmtime(dst) >= os.path.getmtime(wav):
        log("  [后期] 已有更新的成品，跳过")
        return dst
    log("  [后期] 响度标准化…")
    try:
        proc = subprocess.run([PY, POST_PY, "file", wav, "-o", dst],
                              capture_output=True, text=True, encoding="utf-8",
                              errors="replace", cwd=AUDIOBOOK_ROOT, env=utf8_env())
    except OSError as exc:
        log(f"  [后期] 启动失败：{exc}")
        return None
    tail = (proc.stdout or proc.stderr or "").rstrip().splitlines()
    for line in tail[-3:]:
        log("    " + line.strip())
    if proc.returncode != 0 or not os.path.exists(dst):
        log(f"  [后期] 失败（码 {proc.returncode}），wav 保留可用")
        return None
    return dst


def main():
    # 自身输出也固定 UTF-8：日志被重定向到文件时，Windows 默认按 GBK 写，
    # 中文日志会变成乱码，排查时无从下手。
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(description="整本有声书批量调度")
    ap.add_argument("--chapters", default=os.path.join(
        AUDIOBOOK_ROOT, "data", "books", "归途灯火", "chapters.json"))
    ap.add_argument("--book", default=None, help="书名，默认取 chapters.json 所在目录名")
    ap.add_argument("--from", dest="start", type=int, default=None, help="起始章号（含）")
    ap.add_argument("--to", dest="end", type=int, default=None, help="结束章号（含）")
    ap.add_argument("--only", default=None, help="只跑这些章号，逗号分隔，如 37,38,41")
    ap.add_argument("--scripts-dir", default=None, help="剧本输出目录")
    ap.add_argument("--out-root", default=None,
                    help="合成产物目录，默认 outputs\\qwen_audiobook\\<书名>")
    ap.add_argument("--state-dir", default=os.path.join(AUDIOBOOK_ROOT, "outputs", "_state"))
    ap.add_argument("--final-dir", default=None,
                    help="成品 mp3 输出目录，默认 outputs\\final\\<书名>")
    ap.add_argument("--skip-post", action="store_true",
                    help="跳过后期响度标准化（只留 wav，不出 mp3）")
    ap.add_argument("--cast", default=os.path.join(AUDIOBOOK_ROOT, "data", "cast.json"))
    ap.add_argument("--delay", type=float, default=3.0, help="标注批次间隔（秒）")
    ap.add_argument("--max-line-chars", type=int, default=90,
                    help="单段最长字数，超出按句/逗号切分；默认 90，太长会让排比句没有换气点")
    ap.add_argument("--tempo", type=float, default=1.0,
                    help="整体语速倍率，1.0 原速，0.9 表示放慢到九成（音高不变）。"
                         "哲理/严肃文本建议 0.88–0.92；段间停顿会自动补偿，不受影响")
    ap.add_argument("--skip-annotate", action="store_true", help="跳过标注，直接用已有剧本")
    ap.add_argument("--skip-synth", action="store_true", help="只标注不合成")
    ap.add_argument("--job-id", default=None,
                    help="外部调度器（MCP/Web）传入的任务号，仅写入 state 便于关联查询。"
                         "不能用 pid 关联：envs 里的 python.exe 是 uv 的启动器，"
                         "它另起真实解释器，Popen 拿到的 pid 与 os.getpid() 不一致")
    ap.add_argument("--force", action="store_true", help="忽略 state，重跑所有选中章节")
    ap.add_argument("--allow-fallback", action="store_true",
                    help="允许未登记角色借用旁白音色（默认禁止）")
    ap.add_argument("--unknown-policy", choices=["skip", "synth", "stop"], default="skip",
                    help="标注发现未知角色时：skip=跳过该章待补音色（默认），"
                         "synth=照常合成（会串性别），stop=整本书停下")
    ap.add_argument("--unknown-min-hits", type=int, default=3,
                    help="未知角色出现多少句才触发闸门，默认 3；1-2 句的路人按旁白处理")
    ap.add_argument("--restart-every", type=int, default=5,
                    help="合成 worker 每处理 N 章重启一次，默认 5；0 表示不重启。"
                         "原本设 3 是为了防显存累积，实测 empty_cache 后预留稳定回落到 4.11 GB "
                         "且三章无递增，重启代价约 20 秒（模型加载），故放宽到 5")
    args = ap.parse_args()

    if not os.path.exists(args.chapters):
        raise SystemExit(f"[ERROR] 找不到 {args.chapters}")
    book = args.book or os.path.basename(os.path.dirname(os.path.abspath(args.chapters)))
    args.scripts_dir = args.scripts_dir or os.path.join(AUDIOBOOK_ROOT, "scripts", book)
    # 每本书独立目录：否则不同书的 chapter001 会互相覆盖（已踩过）
    args.out_root = args.out_root or os.path.join(AUDIOBOOK_ROOT, "outputs", "qwen_audiobook", book)
    args.final_dir = args.final_dir or os.path.join(AUDIOBOOK_ROOT, "outputs", "final", book)
    os.makedirs(args.scripts_dir, exist_ok=True)
    os.makedirs(args.out_root, exist_ok=True)
    os.makedirs(args.final_dir, exist_ok=True)
    os.makedirs(args.state_dir, exist_ok=True)

    chapters = load_json(args.chapters, [])
    all_tasks = build_tasks(chapters)
    if not all_tasks:
        raise SystemExit("[ERROR] chapters.json 里没有可用章节")

    # 选中范围
    if args.only:
        want = {int(x) for x in args.only.replace("，", ",").split(",") if x.strip()}
        tasks = [t for t in all_tasks if t["num"] in want]
    else:
        lo = args.start if args.start is not None else all_tasks[0]["num"]
        hi = args.end if args.end is not None else all_tasks[-1]["num"]
        tasks = [t for t in all_tasks if lo <= t["num"] <= hi]
    if not tasks:
        raise SystemExit("[ERROR] 没有选中任何章节")

    state_path = os.path.join(args.state_dir, f"{book}.json")
    state = load_json(state_path, {}) or {}
    state.setdefault("book", book)
    state.setdefault("chapters", {})
    # 这三个字段是给外部消费者（MCP / Web）看的，不是给断点续跑用的：
    # 断点只看 chapters[*].status。没有 run 块的话，前端无法区分「上次跑了一半
    # 留下的状态」和「现在正在跑的」，也判断不了进程是不是还活着。
    state["run"] = {
        "pid": os.getpid(), "started": now(), "status": "running",
        "job_id": getattr(args, "job_id", None),
        "mode": "annotate_only" if args.skip_synth else "full",
        "range": {"only": args.only, "from": args.start, "to": args.end},
        "tempo": float(getattr(args, "tempo", 1.0) or 1.0),
        "force": bool(args.force),
    }
    state["worker"] = {"alive": False, "restarts": 0, "pid": None}
    state["current"] = None
    state.setdefault("failures", {})
    events = EventLog(os.path.join(args.state_dir, f"{book}.events.jsonl"))

    def st(num):
        return state["chapters"].setdefault(str(num), {"num": num, "status": "pending"})

    done_states = {"done"} | ({"annotated"} if args.skip_synth else set())
    todo = []
    for t in tasks:
        rec = st(t["num"])
        if not args.force and rec.get("status") in done_states:
            continue
        todo.append(t)

    state["run"]["targets"] = [t["num"] for t in todo]
    state["run"]["selected"] = len(tasks)
    save_json_atomic(state_path, state)
    events.emit("run_start", book=book, targets=len(todo), selected=len(tasks),
                mode=state["run"]["mode"], tempo=state["run"]["tempo"],
                pid=os.getpid())

    log(f"《{book}》 选中 {len(tasks)} 章，待处理 {len(todo)} 章"
        f"（已完成 {len(tasks)-len(todo)} 章自动跳过）")
    if not todo:
        log("没有需要处理的章节。")
        state["run"].update(status="nothing_to_do", finished=now())
        save_json_atomic(state_path, state)
        events.emit("run_end", status="nothing_to_do")
        return EXIT_OK

    stop = threading.Event()
    fatal = {}
    q = queue.Queue(maxsize=2)
    summary = {"ok": [], "needs_cast": [], "degraded": [], "failed": [], "skipped": []}
    unknown_all = {}
    t_start = time.time()

    def annotator():
        for t in todo:
            if stop.is_set():
                break
            rec = st(t["num"])
            if args.skip_annotate:
                script = os.path.join(args.scripts_dir, chapter_dirname(t["num"]) + ".txt")
                if not os.path.exists(script):
                    rec.update(status="failed", title=t["title"],
                               error="缺少剧本且指定了 --skip-annotate")
                    summary["failed"].append(t["num"])
                    save_json_atomic(state_path, state)
                    continue
                meta = {}
                rc = 0
                rec.update(script=script, title=t["title"])
            else:
                rec.update(status="annotating", title=t["title"], ts=now())
                save_json_atomic(state_path, state)
                log(f"\n[标注] {t['title']}")
                rc, script, meta = run_annotate(t, args)

                if rc == EXIT_FATAL:
                    fatal["msg"] = f"外部 LLM 不可用，第{t['num']}章标注中止"
                    stop.set()
                    rec.update(status="fatal", error="LLM 欠费/鉴权失败")
                    save_json_atomic(state_path, state)
                    events.emit("fatal", chapter=t["num"], detail=fatal["msg"])
                    break
                if rc == 4:
                    rec.update(status="annotate_degraded",
                               degraded_reason=meta.get("degraded_reason"))
                    summary["degraded"].append(t["num"])
                elif rc != 0:
                    rec.update(status="failed", error=f"标注退出码 {rc}")
                    summary["failed"].append(t["num"])
                    save_json_atomic(state_path, state)
                    continue

                rec.update(script=script, annotate_mode=meta.get("mode", "?"))
                save_json_atomic(state_path, state)

            blocking, all_unk = unknown_of(meta, args.unknown_min_hits)
            for k, v in all_unk.items():
                unknown_all[k] = max(unknown_all.get(k, 0), v)
            if all_unk and not blocking:
                detail = ", ".join(f"{k}×{v}" for k, v in sorted(all_unk.items(), key=lambda x: -x[1]))
                log(f"  [提示] 路人角色 {detail}，未达 {args.unknown_min_hits} 句阈值，按旁白处理，不阻断")
            unk = blocking

            # 音色闸门：未知角色意味着会用旁白声音念别人的台词
            if unk and not args.allow_fallback:
                detail = ", ".join(f"{k}×{v}" for k, v in sorted(unk.items(), key=lambda x: -x[1]))
                if args.unknown_policy == "stop":
                    fatal["msg"] = f"第{t['num']}章出现未知角色：{detail}"
                    stop.set()
                    rec.update(status="needs_cast", unknown_speakers=unk)
                    save_json_atomic(state_path, state)
                    break
                if args.unknown_policy == "skip":
                    log(f"  [闸门] 第{t['num']}章出现未知角色 {detail}，跳过合成，待补音色")
                    rec.update(status="needs_cast", unknown_speakers=unk)
                    state["failures"][str(t["num"])] = {
                        "chapter": t["num"], "kind": "needs_cast",
                        "missing_roles": sorted(unk), "ts": now()}
                    summary["needs_cast"].append(t["num"])
                    save_json_atomic(state_path, state)
                    events.emit("chapter_skipped", chapter=t["num"], title=t["title"],
                                reason="needs_cast", detail=sorted(unk))
                    continue

            while not stop.is_set():
                try:
                    q.put(t, timeout=1)
                    break
                except queue.Full:
                    continue
        try:
            q.put(None, timeout=5)
        except queue.Full:
            pass

    th = threading.Thread(target=annotator, daemon=True)
    th.start()

    def on_worker_event(ev):
        """worker 的段级进度 → 事件流。

        state.json 不跟着每段写：一章几百段，原子写 + PermissionError 重试
        的开销会明显拖慢合成，而段号对断点续跑毫无用处（断点粒度是章）。
        段只进事件流；state.current 只标「哪一章在合成」。
        """
        kind = ev.get("kind")
        cur = state.get("current") or {}
        if kind == "chapter_start":
            events.emit("chapter_start", chapter=cur.get("num"),
                        title=cur.get("title"), segments=ev.get("total"))
        elif kind == "segment":
            events.emit("segment", chapter=cur.get("num"),
                        done=ev.get("done"), total=ev.get("total"),
                        role=ev.get("role"), dur=ev.get("dur"),
                        cached=ev.get("cached"), failed=ev.get("failed"))
        elif kind == "phase":
            events.emit("phase", chapter=cur.get("num"), phase=ev.get("phase"))

    worker = None
    handled = 0
    if not args.skip_synth:
        log("\n启动合成 worker（模型只加载一次）…")
        worker = SynthWorker(args, on_worker_event).start()
        state["worker"] = {"alive": worker.proc is not None and worker.proc.poll() is None,
                           "restarts": 0, "pid": getattr(worker.proc, "pid", None)}
        save_json_atomic(state_path, state)

    try:
        while True:
            try:
                item = q.get(timeout=1)
            except queue.Empty:
                # 哨兵可能因队列满而没能放进（annotator 的 put 有超时），
                # 这里靠线程存活状态兜底，避免主循环永久阻塞。
                if not th.is_alive():
                    break
                continue
            if item is None:
                break
            if stop.is_set() and fatal:
                log("  [停止] 收到致命错误，不再开始新章节合成")
                break
            rec = st(item["num"])
            # state 里可能残留改名前的旧绝对路径。早期直接信任它，结果项目目录
            # 改名后重跑已有剧本的章节时，子进程拿到一个不存在的路径，报「剧本
            # 读不到」而不是「路径过期」，很难定位。这里做存在性校验并回退。
            script = rec.get("script")
            if not script or not os.path.exists(script):
                script = os.path.join(
                    args.scripts_dir, chapter_dirname(item["num"]) + ".txt")
            out_dir = os.path.join(args.out_root, chapter_dirname(item["num"]))
            os.makedirs(out_dir, exist_ok=True)

            rec.update(status="synthesizing", ts=now())
            state["current"] = {"num": item["num"], "title": item["title"],
                                "since": now(),
                                "stage": "annotate" if args.skip_synth else "synth"}
            save_json_atomic(state_path, state)
            events.emit("chapter_begin", chapter=item["num"], title=item["title"],
                        stage=state["current"]["stage"])
            log(f"\n[{'标注完成' if args.skip_synth else '合成'}] {item['title']}")

            if args.skip_synth:
                rec.update(status="annotated")
                state["current"] = None
                save_json_atomic(state_path, state)
                summary["ok"].append(item["num"])
                events.emit("chapter_done", chapter=item["num"], title=item["title"],
                            stage="annotate")
                continue

            res = worker.run_chapter(item, script, out_dir)
            handled += 1
            if args.restart_every and handled >= args.restart_every:
                log(f"  [worker] 已连续处理 {handled} 章，重启以释放显存")
                worker.close()
                worker = SynthWorker(args, on_worker_event).start()
                handled = 0
                state["worker"] = {"alive": True,
                                   "restarts": state["worker"].get("restarts", 0) + 1,
                                   "pid": getattr(worker.proc, "pid", None)}
            status = res.get("status")
            if status == "ok":
                rec.pop("error", None)
                rec.pop("failed_segments", None)
                rec.pop("degraded_reason", None)
                rec.update(status="done", duration=res.get("duration"),
                           segments=res.get("segments"), elapsed=res.get("elapsed"),
                           wav=res.get("wav"), ts=now())
                state["current"] = None
                state["failures"].pop(str(item["num"]), None)
                summary["ok"].append(item["num"])
                log(f"  第{item['num']}章完成：{res.get('duration')}s / "
                    f"{res.get('segments')} 段 / {res.get('elapsed')}s")
                events.emit("chapter_done", chapter=item["num"], title=item["title"],
                            duration=res.get("duration"), segments=res.get("segments"),
                            elapsed=res.get("elapsed"))
                if not args.skip_post and res.get("wav"):
                    mp3 = postprocess_chapter(res["wav"], item["num"], args)
                    if mp3:
                        rec["mp3"] = mp3
                    save_json_atomic(state_path, state)
            elif status == "undefined_role":
                rec.update(status="needs_cast", missing_roles=res.get("missing_roles"))
                state["current"] = None
                state["failures"][str(item["num"])] = {
                    "chapter": item["num"], "kind": "needs_cast",
                    "missing_roles": res.get("missing_roles"), "ts": now()}
                summary["needs_cast"].append(item["num"])
                log(f"  第{item['num']}章角色缺音色，跳过：{res.get('missing_roles')}")
                events.emit("chapter_failed", chapter=item["num"], title=item["title"],
                            reason="needs_cast", detail=res.get("missing_roles"))
            else:
                rec.update(status="failed", error=str(res.get("error"))[:300],
                           failed_segments=res.get("failed_segments"))
                state["current"] = None
                state["failures"][str(item["num"])] = {
                    "chapter": item["num"], "kind": "failed",
                    "error": str(res.get("error"))[:300],
                    "failed_segments": res.get("failed_segments"), "ts": now()}
                summary["failed"].append(item["num"])
                log(f"  第{item['num']}章失败：{res.get('error')}")
                events.emit("chapter_failed", chapter=item["num"], title=item["title"],
                            reason="failed", detail=str(res.get("error"))[:200],
                            failed_segments=res.get("failed_segments"))
            save_json_atomic(state_path, state)
    finally:
        if worker:
            worker.close()
        state["updated"] = now()
        # 退出时必须显式把这些字段置为终态：进程被 Ctrl-C 或异常打断时，
        # 外部只能靠 state 判断「还在跑」还是「已经死了」，留着 running 会让
        # 前端永远转圈。
        state["worker"] = {"alive": False,
                           "restarts": (state.get("worker") or {}).get("restarts", 0),
                           "pid": None}
        state["current"] = None
        state["run"].update(status="stopped" if fatal else "finished", finished=now())
        save_json_atomic(state_path, state)
        events.emit("run_end", status=state["run"]["status"],
                    ok=len(summary["ok"]), failed=len(summary["failed"]),
                    needs_cast=len(summary["needs_cast"]), fatal=fatal.get("msg"))

    elapsed = time.time() - t_start
    report = {
        "book": book, "at": now(), "elapsed_sec": round(elapsed, 1),
        "selected": len(tasks), "processed": len(todo),
        "ok": summary["ok"], "needs_cast": summary["needs_cast"],
        "degraded": summary["degraded"], "failed": summary["failed"],
        "unknown_speakers": unknown_all, "fatal": fatal.get("msg"),
    }
    stamp = time.strftime("%Y%m%d_%H%M%S")
    report_path = os.path.join(AUDIOBOOK_ROOT, "logs", "runs", f"run_{book}_{stamp}.json")
    save_json_atomic(report_path, report)

    log("\n" + "=" * 60)
    log(f"完成 {len(summary['ok'])} 章 | 待补音色 {len(summary['needs_cast'])} 章 | "
        f"降级 {len(summary['degraded'])} 章 | 失败 {len(summary['failed'])} 章")
    log(f"耗时 {elapsed/60:.1f} 分钟")
    if summary["needs_cast"]:
        log(f"待补音色章节：{summary['needs_cast']}")
        if unknown_all:
            log(f"涉及角色：{', '.join(unknown_all)}")
            log(f"补音色：build_cast.py --only \"{','.join(unknown_all)}\"")
    if summary["degraded"]:
        log(f"质量降级章节（规则版）：{summary['degraded']}")
    if summary["failed"]:
        log(f"失败章节：{summary['failed']}")
        log(f"重跑：python tools\\run_book.py --only {','.join(map(str, summary['failed']))}")
    log(f"状态文件：{state_path}")
    log(f"运行报告：{report_path}")
    log("=" * 60)

    if fatal:
        raise_alert("pipeline_fatal", f"流水线已停止：{fatal['msg']}\n"
                                      f"已完成 {len(summary['ok'])} 章，进度已保存。",
                    {"book": book, "report": report_path, "state": state_path})
        return EXIT_FATAL
    return EXIT_OK if not summary["failed"] else 4


if __name__ == "__main__":
    sys.exit(main())
