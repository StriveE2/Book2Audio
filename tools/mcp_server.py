#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MCP 工具服务：把整本有声书流水线暴露成 agent 可直接调用的工具。

为什么不干脆让 agent 跑命令行：
- 跑批动辄几小时，agent 的 tool call 早超时了。这里把 run_book.py **detach**
  出去（独立进程组、stdio 全部重定向到文件），tool call 立刻返回 job_id，
  之后靠 job_status 轮询。客户端关掉、对话结束都不影响任务继续跑。
- 参数必须结构化，模型填 "from=1, to=10" 比拼 "--from 1 --to 10" 靠谱得多。
- 返回结构化状态而不是几百行日志，否则上下文一次就被刷爆。

协议：MCP over stdio，一行一个 JSON-RPC 消息。
**stdout 只允许出现协议消息**，任何日志必须走 stderr——污染一行，
客户端解析就断了。子进程的 stdio 也必须显式重定向，不能继承本进程的 stdout。

手动试：
    echo {"jsonrpc":"2.0","id":1,"method":"tools/list"} | python tools/mcp_server.py
"""
import ctypes
import json
import os
import re
import signal
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import paths as P

import llm_config  # noqa: E402  与 annotate_llm / Web 共用同一套配置解析
import cast_gate    # noqa: E402  与 Web 共用的选角闸门判定（只依赖 paths+json）

def _resolve_python():
    """跑批必须用项目自己的解释器。

    踩过的坑：MCP 客户端可能用系统 Python 拉起本服务，而 torch/numpy 只装在
    envs/qwen3tts 里。直接用 sys.executable 派生 run_book，worker 会在
    `import numpy` 就崩，表现为「write failed: Invalid argument」——因为管道
    另一端的进程早就死了，这个错误信息完全指不到真原因。
    """
    forced = os.environ.get("AUDIOBOOK_PYTHON")
    if forced and os.path.exists(forced):
        return forced
    for cand in (os.path.join(ROOT, "envs", "qwen3tts", "Scripts", "python.exe"),
                 os.path.join(ROOT, "envs", "qwen3tts", "bin", "python")):
        if os.path.exists(cand):
            return cand
    return sys.executable


PY = _resolve_python()
RUN_BOOK = os.path.join(HERE, "run_book.py")
BOOKS_DIR = os.path.join(ROOT, "data", "books")
STATE_DIR = P.STATE_DIR
JOBS_DIR = P.JOBS_DIR
LOGS_DIR = P.JOBS_LOGS

PROTOCOL = "2024-11-05"
SERVER_NAME = "audiobook-pipeline"
SERVER_VERSION = "1.0.0"


def log(msg):
    """日志一律走 stderr。stdout 是协议通道，写错一个字连接就废。"""
    sys.stderr.write(f"[mcp] {msg}\n")
    sys.stderr.flush()


def emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def load_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return default


def save_json(path, obj):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def pid_alive(pid):
    """进程是否还活着。

    不能靠 os.kill(pid, 0)：Windows 上它对已死进程也可能抛 PermissionError，
    而 taskkill 又要起子进程太慢。直接问内核拿退出码最准。
    """
    if not pid:
        return False
    pid = int(pid)
    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        handle = ctypes.windll.kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def chapter_count(chapters):
    """真实章节数（要跳过简介/前言这类前置项）。"""
    try:
        from run_book import build_tasks
        return len(build_tasks(chapters))
    except Exception:
        return len(chapters)


def human_dur(sec):
    if sec is None:
        return "?"
    sec = int(sec)
    if sec < 60:
        return f"{sec} 秒"
    if sec < 3600:
        return f"{sec // 60} 分 {sec % 60} 秒"
    return f"{sec // 3600} 时 {sec % 3600 // 60} 分"


def fmt_size(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024.0
    return f"{n:.1f}TB"


def read_events_tail(book, limit=400):
    """读事件流尾部。

    一本 461 章的书事件文件能有十几万行，全量读会让每次轮询都卡几百毫秒。
    从文件尾部倒着读固定字节数，够定位最近状态就行。
    """
    path = os.path.join(STATE_DIR, f"{book}.events.jsonl")
    if not os.path.exists(path):
        return []
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            start = max(0, size - 96 * 1024)
            fh.seek(start)
            data = fh.read().decode("utf-8", "replace")
    except OSError:
        return []
    lines = [ln for ln in data.splitlines() if ln.strip().startswith("{")]
    if start > 0 and lines:
        lines = lines[1:]
    out = []
    for ln in lines[-limit:]:
        try:
            out.append(json.loads(ln))
        except json.JSONDecodeError:
            continue
    return out


def parse_chapter_spec(spec):
    """把 "1-10" / "3,7,9" / "2-4,8" 解析成 (from, to, only_set, error)。

    纯范围走 --from/--to（461 章全跑时命令行放不下 461 个数字），
    混合写法展开成集合走 --only。
    """
    if not spec or not str(spec).strip():
        return None, None, None, None
    s = str(spec).strip().replace("，", ",").replace("－", "-").replace("—", "-")
    s = re.sub(r"\s+", "", s)
    single = re.fullmatch(r"(\d+)-(\d+)", s)
    if single:
        a, b = int(single.group(1)), int(single.group(2))
        if a > b:
            a, b = b, a
        return a, b, None, None
    nums = set()
    for part in s.split(","):
        if not part:
            continue
        if "-" in part:
            try:
                a, b = part.split("-", 1)
                a, b = int(a), int(b)
            except ValueError:
                return None, None, None, f"无法解析的章节范围：{part}"
            if a > b:
                a, b = b, a
            nums.update(range(a, b + 1))
        else:
            try:
                nums.add(int(part))
            except ValueError:
                return None, None, None, f"无法解析的章节号：{part}"
    if not nums:
        return None, None, None, "章节参数为空"
    return None, None, sorted(nums), None


def relocate(path):
    """把历史记录里的失效绝对路径按新根目录重新定位。

    踩过的坑：项目目录改过名后，_jobs 和 _state 里
    存的绝对路径全部指向一个不存在的目录。表现不是报错，而是「日志是空的」
    「剧本明明写过却又要重标」——因为 os.path.exists 一律返回 False。
    这里从路径尾部按已知锚点切开，拼到当前 ROOT 上；仍然找不到就原样返回，
    让上层按「文件确实不存在」处理。
    """
    if not path or os.path.exists(path):
        return path
    norm = str(path).replace("\\", "/")
    for anchor in ("/logs/", "/outputs/", "/scripts/", "/data/"):
        i = norm.find(anchor)
        if i < 0:
            continue
        cand = os.path.join(ROOT, *norm[i + 1:].split("/"))
        if os.path.exists(cand):
            return cand
    return path


def load_job(job_id):
    job = load_json(os.path.join(JOBS_DIR, f"{job_id}.json"))
    if job and job.get("log"):
        job["log"] = relocate(job["log"])
    return job


def recent_jobs(limit=5):
    if not os.path.isdir(JOBS_DIR):
        return []
    rows = []
    for name in os.listdir(JOBS_DIR):
        if not name.endswith(".json"):
            continue
        rec = load_json(os.path.join(JOBS_DIR, name)) or {}
        if rec.get("job_id"):
            if rec.get("log"):
                rec["log"] = relocate(rec["log"])
            rows.append(rec)
    rows.sort(key=lambda r: r.get("started", ""), reverse=True)
    return rows[:limit]


def job_progress(job):
    """汇总一个 job 的真实进度。

    进度基准来自 state.run.targets（run_book 启动时写入本次要跑的章号），
    而不是 state 里全部章节——否则补跑 3 章会显示"3/461 完成"。

    关联方式必须是 **job_id 而不是 pid**：envs/qwen3tts/Scripts/python.exe 是
    uv 的启动器，它再起真实解释器，Popen 返回的 pid 与 run_book 自己的
    os.getpid() 差一个进程。早期用 pid 匹配，导致任务跑完了还被判成
    "exited_early"，stop_job 也杀错了对象。
    """
    book = job.get("book")
    state = load_json(os.path.join(STATE_DIR, f"{book}.json"), {}) or {}
    run = state.get("run") or {}
    chs = state.get("chapters") or {}
    same_job = bool(run.get("job_id")) and run.get("job_id") == job.get("job_id")
    targets = run.get("targets") or [] if same_job else []

    runner_pid = run.get("pid") if same_job else None
    launcher_alive = pid_alive(job.get("pid"))
    alive = launcher_alive or (pid_alive(runner_pid) if runner_pid else False)
    # job 记录或 state 已到终态，却仍探测到「存活」，只能是 pid 被系统复用到别的
    # 进程上了。这种误报会让「已终止」的任务一直显示运行中。job 记录里的 stopped
    # 是 stop_job 明确写下的终态，最可信，必须一并采信。
    job_terminal = job.get("status") in ("stopped", "finished", "failed")
    if job_terminal or (same_job and run.get("status") in
                        ("finished", "stopped", "nothing_to_do")):
        alive = False

    done = [n for n in targets if (chs.get(str(n)) or {}).get("status") == "done"]
    # 「只标注」模式（annotate_only）跑完写的是 annotated，不是 done。
    # 之前这里只认 done，导致任务实际成功、UI 却显示「完成 0 章」，看着像失败。
    if job.get("mode") == "annotate_only":
        done = [n for n in targets
                if (chs.get(str(n)) or {}).get("status") in ("done", "annotated")]
    failed = [n for n in targets if (chs.get(str(n)) or {}).get("status") in
              ("failed", "needs_cast", "fatal")]
    pending = [n for n in targets if n not in done and n not in failed]

    cur = state.get("current") if same_job else None
    seg = None
    events = read_events_tail(book, 120)
    if cur:
        for ev in reversed(events):
            if ev.get("kind") == "segment" and ev.get("chapter") == cur.get("num"):
                seg = {"done": ev.get("done"), "total": ev.get("total"),
                       "role": ev.get("role"), "ts": ev.get("ts")}
                break

    age = time.time() - float(job.get("epoch") or 0)
    if same_job:
        status = run.get("status") or "unknown"
        if job.get("status") == "stopped" and not alive:
            # 正常 stop_job：job 记录已写 stopped。run_book 被 taskkill /F 强杀，
            # 它的 finally 来不及把 state.run.status 从 running 改成 stopped，于是
            # state 残留 running。若只看 state 会误判成 crashed（任务页显示"已崩溃"）。
            # 这里以 job 记录的终态为准，正常终止才和真崩溃区分得开。
            status = "stopped"
        elif status == "running" and not alive:
            # 进程没了但状态还写着 running：被强杀或崩溃，run_book 的 finally
            # 没机会执行。不能让它一直显示"运行中"，否则前端永远转圈。
            status = "crashed"
    elif alive:
        # 进程活着但 state 里还没有本次 job 记录：正在 import / 解析章节
        status = "starting"
    elif run.get("started") and str(run.get("started")) >= str(job.get("started") or ""):
        status = "superseded"
    elif age < 60:
        status = "starting"
    else:
        # 启动后立刻退出、连 state 都没写：参数错误（章号不存在等）最常见
        status = "exited_early"

    return {
        "job_id": job.get("job_id"), "book": book,
        "pid": job.get("pid"), "runner_pid": runner_pid,
        "alive": alive, "status": status, "mode": job.get("mode"),
        "targets": targets, "targets_count": len(targets),
        "done": done, "failed": failed, "pending": pending,
        "current": cur, "segment": seg,
        "failures": state.get("failures") or {},
        "worker": state.get("worker") or {},
        "started": job.get("started"), "finished": run.get("finished"),
        "log": job.get("log"),
        # 记录丢了之后按日志重建的，界面上要标出来，别当成原始记录看
        "reconstructed": bool(job.get("reconstructed")),
    }


def render_progress(p):
    total = p["targets_count"] or 0
    got = len(p["done"])
    pct = f"{got * 100 // total}%" if total else "?"
    alive = "进程存活" if p["alive"] else "进程已退出"
    lines = [
        f"《{p['book']}》 job {p['job_id']}",
        f"状态：{p['status']}（{alive}）  模式：{p['mode']}",
        f"进度：{got}/{total} 章完成（{pct}）",
    ]
    if p["status"] == "starting":
        lines.append("任务正在启动（加载模型 / 解析章节），稍后再查。")
    if p["status"] == "exited_early":
        lines.append("注意：进程启动后立刻退出且没有写入运行记录，通常是参数错误"
                     "（章号不存在、书名不对），请看日志尾部。")
    if p["status"] == "crashed":
        lines.append("注意：进程已不存在但状态停在运行中，可能被强制终止或崩溃。"
                     "重新 start_job 会从断点继续。")
    if p["status"] == "stopped":
        lines.append("任务已终止，已完成章节保留，重新 start_job 会断点续跑。")
    if p["status"] == "superseded":
        lines.append("注意：这本书后来又有新任务运行过，本任务的进度已被覆盖，请查最新 job。")
    if p["current"]:
        c = p["current"]
        line = f"当前：第 {c.get('num')} 章 {c.get('title') or ''}"
        if p["segment"] and p["segment"].get("total"):
            s = p["segment"]
            line += f" — 段 {s['done']}/{s['total']}（{int(s['done']) * 100 // int(s['total'])}%）"
        lines.append(line.strip())
    if p["failed"]:
        lines.append(f"跳过/失败：{p['failed']}")
        for num, rec in list(p["failures"].items())[:5]:
            detail = rec.get("missing_roles") or rec.get("error") or ""
            lines.append(f"  · 第{num}章 {rec.get('kind')}：{detail}")
    if p["pending"]:
        preview = p["pending"][:12]
        more = "…" if len(p["pending"]) > 12 else ""
        lines.append(f"待跑：{preview}{more}")
    w = p["worker"]
    if w:
        lines.append(f"合成进程：{'在线' if w.get('alive') else '离线'}"
                     f"（重启 {w.get('restarts', 0)} 次，pid {w.get('pid') or '—'}）")
    lines.append(f"开始：{p['started']}" + (f"  结束：{p['finished']}" if p["finished"] else ""))
    if p["log"]:
        lines.append(f"日志：{os.path.relpath(p['log'], ROOT)}")
    return "\n".join(lines)


def log_tail(path, n=12):
    if not path or not os.path.exists(path):
        return []
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - 24 * 1024))
            data = fh.read().decode("utf-8", "replace")
    except OSError:
        return []
    return [ln for ln in data.splitlines() if ln.strip()][-n:]


def python_probe():
    """子进程一个字没吐就死了：单独跑一次解释器，把「解释器本身起不来」
    和「脚本/参数不对」区分开。前者常见于杀软拦截、DLL 初始化失败、系统资源不足，
    错误信息往往不是 Python 给的，只能靠这一句自检定位。"""
    try:
        proc = subprocess.run(
            [PY, "-c", "import sys;print(sys.version.split()[0])"],
            capture_output=True, text=True, timeout=20,
            cwd=ROOT, env=os.environ.copy())
    except Exception as exc:          # noqa: BLE001  自检失败也要能报出来
        return "解释器自检失败：%r" % (exc,)
    if proc.returncode == 0:
        return ("解释器自检正常（Python %s），说明子进程是在启动瞬间被外部终止的——"
                "常见于杀毒软件拦截或系统资源不足，可以直接再点一次启动。"
                % proc.stdout.strip())
    return ("解释器自检失败（退出码 %s）：%s"
            % (proc.returncode, (proc.stderr or proc.stdout).strip()[:400] or "（无输出）"))


# ---------------------------------------------------------------- 工具实现

def tool_list_books(_args):
    if not os.path.isdir(BOOKS_DIR):
        return "没有找到 data/books 目录。"
    rows = []
    for name in sorted(os.listdir(BOOKS_DIR)):
        cj = os.path.join(BOOKS_DIR, name, "chapters.json")
        if not os.path.exists(cj):
            continue
        chapters = load_json(cj, []) or []
        total = chapter_count(chapters)
        state = load_json(os.path.join(STATE_DIR, f"{name}.json"), {}) or {}
        chs = state.get("chapters") or {}
        done = [int(k) for k, v in chs.items() if (v or {}).get("status") == "done"]
        bad = [int(k) for k, v in chs.items()
               if (v or {}).get("status") in ("failed", "needs_cast", "fatal")]
        final_dir = os.path.join(P.FINAL_DIR, name)
        mp3 = len([f for f in os.listdir(final_dir)
                   if f.endswith(".mp3")]) if os.path.isdir(final_dir) else 0
        miss = sorted(set(range(1, total + 1)) - set(done) - set(bad))
        rows.append({
            "book": name, "chapters": total, "done": len(done),
            "mp3": mp3, "problem": sorted(bad), "not_done_head": miss[:15],
            "not_done_count": len(miss),
        })
    if not rows:
        return "data/books 下没有可跑的书。"
    out = [f"共 {len(rows)} 本书："]
    for r in rows:
        out.append(f"\n· 《{r['book']}》{r['chapters']} 章，已完成 {r['done']} 章，成品 mp3 {r['mp3']} 个")
        if r["problem"]:
            out.append(f"  待处理章节（失败/缺音色）：{r['problem']}")
        if r["not_done_count"]:
            head = ",".join(map(str, r["not_done_head"]))
            more = "…" if r["not_done_count"] > len(r["not_done_head"]) else ""
            out.append(f"  未完成 {r['not_done_count']} 章：{head}{more}")
    return "\n".join(out)


def tool_start_job(args):
    book = (args.get("book") or "").strip()
    if not book:
        return "错误：必须提供 book（书名，即 data/books 下的目录名）。"
    if not os.path.exists(PY):
        return ("错误：找不到 Python 解释器 %s\n"
                "先运行项目根目录的「修复环境.bat」把 venv 修好，再启动任务。" % PY)
    if not os.path.exists(RUN_BOOK):
        return "错误：找不到流水线入口 %s（项目文件不完整）。" % RUN_BOOK
    cj = os.path.join(BOOKS_DIR, book, "chapters.json")
    if not os.path.exists(cj):
        available = [d for d in os.listdir(BOOKS_DIR)
                     if os.path.exists(os.path.join(BOOKS_DIR, d, "chapters.json"))]
        return f"错误：找不到《{book}》。可选：{', '.join(available)}"

    lo, hi, only, err = parse_chapter_spec(args.get("chapters"))
    if err:
        return f"错误：{err}"

    tempo = args.get("tempo")
    if tempo is not None:
        try:
            tempo = float(tempo)
        except (TypeError, ValueError):
            return "错误：tempo 必须是数字（如 0.9）。"
        if not 0.7 <= tempo <= 1.3:
            return "错误：tempo 只允许 0.7–1.3，超出这个范围 atempo 会有可闻失真。"

    skip_synth = bool(args.get("annotate_only"))
    skip_annotate = bool(args.get("skip_annotate"))
    if skip_synth and skip_annotate:
        return "错误：annotate_only 与 skip_annotate 不能同时为真（那就什么都不做了）。"

    running = [j for j in recent_jobs(20)
               if j.get("book") == book and pid_alive(j.get("pid"))]
    if running:
        return (f"错误：《{book}》已有任务在跑（job {running[0]['job_id']}）。"
                f"同一本书并发跑会互相覆盖剧本与 state。先 job_status 或 stop_job。")

    # Key 只在环境变量里查是不够的：设置页把 Key 加密写进 llm.json 后，
    # 这里仍然会说「没有 LLM_API_KEY」，导致 Agent 无法使用页面上配好的配置。
    # 统一走 llm_config，顺序是 环境变量 > DPAPI 密文 > 旧版明文。
    if not skip_annotate:
        api_key, key_source = llm_config.get_api_key()
        if not api_key:
            return ("错误：没有可用的 LLM API Key，标注会立刻失败。\n"
                    "请二选一：①在 Web 设置页填写并保存（DPAPI 加密存到 data\\llm.json）；"
                    "②设置环境变量 LLM_API_KEY 后重启客户端。\n"
                    "若剧本已存在，可传 skip_annotate=true 直接合成。")
        log(f"使用 API Key（来源 {key_source}，{llm_config.mask(api_key)}）")

    # ---- 音色硬闸门：只在「本次会做合成」时执行（纯标注 annotate_only 放行）----
    # 判定与 Web 的 preflight 同源（tools/cast_gate.py），避免 Web 说齐、Agent 说缺。
    if not skip_synth:
        try:
            gs = cast_gate.gate_status(book)
        except Exception as exc:  # 判定本身出错不能把任务拦死，但要留痕
            log(f"音色闸门判定出错，放行：{exc!r}")
            gs = {"ok": True}
        if not gs.get("ok"):
            if args.get("allow_fallback"):
                log("音色未齐全，但传入 allow_fallback=true，放行（缺音色角色将借用旁白音色）")
            else:
                lines = ["错误：《%s》的音色还没准备齐全，无法开始合成：" % book]
                if gs.get("missing_design"):
                    lines.append("  · 缺设计（data/cast.json 里没有 instruct/sample）："
                                 + "、".join(gs["missing_design"]))
                if gs.get("missing_wav"):
                    lines.append("  · 缺音色（还没生成 wav）："
                                 + "、".join(gs["missing_wav"]))
                if gs.get("unconfirmed"):
                    lines.append("  · 未确认音色（选角页试听后未点『确认音色』）："
                                 + "、".join(gs["unconfirmed"]))
                lines.append("")
                lines.append("请到 Web 控制台『选角』页：点『一键准备全书音色』生成，"
                             "试听后逐个『确认音色』，全部确认后再开始任务。")
                lines.append("（确需临时绕过可传 allow_fallback=true，但缺音色角色会借用旁白音色，"
                             "可能串性别。）")
                return "\n".join(lines)

    job_id = f"{book}_{time.strftime('%Y%m%d_%H%M%S')}"
    cmd = [PY, RUN_BOOK, "--chapters", cj, "--book", book, "--job-id", job_id]
    if lo is not None:
        cmd += ["--from", str(lo), "--to", str(hi)]
    elif only:
        cmd += ["--only", ",".join(map(str, only))]
    if tempo:
        cmd += ["--tempo", f"{tempo:g}"]
    if args.get("force"):
        cmd.append("--force")
    if skip_synth:
        cmd.append("--skip-synth")
    if skip_annotate:
        cmd.append("--skip-annotate")
    if args.get("allow_fallback"):
        cmd.append("--allow-fallback")

    os.makedirs(LOGS_DIR, exist_ok=True)
    log_path = os.path.join(LOGS_DIR, f"{job_id}.log")
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"

    # 启动头先落盘。子进程如果死在解释器初始化阶段（杀软拦截、DLL 初始化失败、
    # 系统资源不足），一个字都不会吐；以前这种情况只剩下一个 0 字节日志，
    # 查不出是谁、用什么解释器、哪条命令起的。
    header = ("[启动] %s 创建任务 %s\n[启动] 解释器 %s\n[启动] 命令 %s\n"
              % (now(), job_id, PY, subprocess.list2cmdline(cmd))).encode("utf-8")

    def _spawn(kw):
        with open(log_path, "ab", buffering=0) as fh:
            return subprocess.Popen(
                cmd, stdin=subprocess.DEVNULL, stdout=fh, stderr=fh,
                cwd=ROOT, env=env, close_fds=True, **kw)

    # DETACHED_PROCESS 只脱离控制台，进程**仍是父进程 job object 的成员**。
    # 宿主（终端、IDE、某些 shell）一旦用 job object 管子进程，父进程退出时
    # 整个 job 被关掉，子进程跟着被杀——实测在 Git Bash 里就是这样，表现为
    # 日志写到一半突然没有下文、进程查不到。
    # CREATE_BREAKAWAY_FROM_JOB 能真正脱离，但要求 job 本身允许 breakaway，
    # 大多数宿主不给，实测直接 WinError 5。所以逐个降级，并把实际拿到的
    # 隔离级别记下来，让调用方知道这任务绑在谁身上。
    if os.name == "nt":
        attempts = [
            ("breakaway", 0x00000008 | 0x00000200 | 0x01000000),
            ("detached", 0x00000008 | 0x00000200),
            ("none", 0),
        ]
    else:
        attempts = [("new_session", "posix"), ("none", "noop")]

    def _launch():
        proc, isolation, last_err = None, "none", None
        for label, flag in attempts:
            try:
                if os.name == "nt":
                    proc = _spawn({"creationflags": flag})
                elif flag == "posix":
                    proc = _spawn({"start_new_session": True})
                else:
                    proc = _spawn({})
                isolation = label
                break
            except OSError as exc:
                last_err = exc
        return proc, isolation, last_err

    def _wait_first_output(proc, base_bytes, seconds=5.0):
        """等子进程吐第一行日志，或者退出。

        以前固定 sleep 1.2 秒：慢一点的机器上 run_book 还在读 chapters.json（几百 KB
        到几 MB），会被误判成「没起来」；而真正起不来的进程又只留一句空日志。
        改成「有输出就算起来，退出就算失败」，两头都不拍脑袋。
        """
        deadline = time.time() + seconds
        while time.time() < deadline:
            if proc.poll() is not None:
                return
            try:
                if os.path.getsize(log_path) > base_bytes:
                    return
            except OSError:
                pass
            time.sleep(0.15)

    proc, isolation, last_err = None, "none", None
    for attempt in range(2):
        try:
            with open(log_path, "ab", buffering=0) as fh:
                fh.write(header)
        except OSError as exc:
            return "错误：写不了任务日志 %s：%r" % (log_path, exc)
        base = os.path.getsize(log_path)

        proc, isolation, last_err = _launch()
        if proc is None:
            return ("错误：启动失败 %s\n命令：%s"
                    % (last_err, subprocess.list2cmdline(cmd)))

        started_at = time.time()
        _wait_first_output(proc, base)
        # 已经有输出也别立刻算成功：起来就秒退的进程（参数非法、缺文件）会在
        # 吐完一行错误后马上退出，必须再观察一小会儿才敢把 job_id 交给调用方。
        while proc.poll() is None and time.time() < started_at + 1.5:
            time.sleep(0.15)
        if proc.poll() is None:
            break

        # 进程醒了就死、且除了启动头一个字都没写：这是解释器层面没起来。
        # 这类失败是瞬时的（杀软扫描、DLL 初始化争用），隔半秒重试一次通常能过；
        # 两次都这样就带上自检结果，别只说「立刻退出」。
        if attempt == 0 and os.path.getsize(log_path) <= base:
            log("%s 的子进程无输出退出，重试一次" % job_id)
            time.sleep(0.5)
            continue

        tail = log_tail(log_path, 10)
        detail = ("\n".join(tail) if os.path.getsize(log_path) > base
                  else python_probe())
        return ("错误：任务启动后立刻退出（退出码 %s），没有真正开始。\n"
                "日志：%s\n%s" % (proc.returncode, log_path, detail))

    job = {
        "job_id": job_id, "book": book, "pid": proc.pid, "started": now(),
        "epoch": time.time(),
        "status": "running", "mode": "annotate_only" if skip_synth else "full",
        "cmd": cmd, "log": log_path, "isolation": isolation,
        "state": os.path.join(STATE_DIR, f"{book}.json"),
        "range": {"from": lo, "to": hi, "only": only},
        "tempo": tempo, "force": bool(args.get("force")),
    }
    save_json(os.path.join(JOBS_DIR, f"{job_id}.json"), job)
    log(f"已启动 {job_id} pid={proc.pid} isolation={isolation}")

    scope = "全部未完成章" if lo is None and not only else (
        f"第 {lo}–{hi} 章" if lo is not None else f"{len(only)} 个指定章")
    if isolation == "breakaway":
        note = "任务已完全脱离当前进程，关闭客户端也不会中断。"
    else:
        note = ("任务已转入后台；关闭对话不影响，但整个客户端退出时可能被一并终止"
                "（宿主未允许进程完全脱离）。真被终止也不丢进度，重新 start_job 会断点续跑。")
    return (f"已启动：《{book}》{scope}"
            f"{'（语速 %gx）' % tempo if tempo else ''}\n"
            f"job_id：{job_id}　pid：{proc.pid}\n"
            f"{note}\n"
            f"用 job_status(job_id=\"{job_id}\") 查进度，或用 job_status 看最近任务。")


def tool_job_status(args):
    job_id = (args.get("job_id") or "").strip()
    if job_id:
        job = load_job(job_id)
        if not job:
            return f"错误：找不到 job {job_id}。"
        p = job_progress(job)
        text = render_progress(p)
        tail = log_tail(p["log"], 10)
        if tail:
            text += "\n\n日志尾部：\n" + "\n".join(tail)
        return text

    jobs = recent_jobs(5)
    if not jobs:
        return "还没有任何任务记录。用 start_job 开始跑一本书。"
    out = []
    for job in jobs:
        p = job_progress(job)
        total = p["targets_count"] or 0
        out.append(f"· {job['job_id']}  {p['status']}  "
                   f"{len(p['done'])}/{total} 章  {'存活' if p['alive'] else '已退出'}"
                   f"  起 {job.get('started')}")
    return "最近任务：\n" + "\n".join(out) + "\n\n用 job_status(job_id=...) 看详情。"


def tool_list_outputs(args):
    book = (args.get("book") or "").strip()
    if not book:
        return "错误：必须提供 book。"
    kind = (args.get("kind") or "mp3").lower()
    final_dir = os.path.join(P.FINAL_DIR, book)
    if not os.path.isdir(final_dir):
        return f"《{book}》还没有成品目录（outputs/final/{book}）。"
    exts = {"mp3": (".mp3",), "srt": (".srt",), "lrc": (".lrc",),
            "all": (".mp3", ".srt", ".lrc", ".wav")}
    want = exts.get(kind, (".mp3",))
    files = sorted(f for f in os.listdir(final_dir) if f.lower().endswith(want))
    if not files:
        return f"《{book}》成品目录里没有 {kind} 文件。"
    out = [f"《{book}》 成品 {len(files)} 个（{kind}）："]
    for f in files[:60]:
        path = os.path.join(final_dir, f)
        out.append(f"  {f}  {fmt_size(os.path.getsize(path))}")
    if len(files) > 60:
        out.append(f"  … 另有 {len(files) - 60} 个")
    out.append(f"目录：{os.path.relpath(final_dir, ROOT)}")
    return "\n".join(out)


def tool_stop_job(args):
    job_id = (args.get("job_id") or "").strip()
    if not job_id:
        return "错误：必须提供 job_id。"
    job = load_job(job_id)
    if not job:
        return f"错误：找不到 job {job_id}。"
    pid = job.get("pid")
    if not pid_alive(pid):
        return f"job {job_id} 的进程（pid {pid}）已经不在运行了。"
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           capture_output=True, timeout=30)
        else:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
    except Exception as exc:
        return f"停止失败：{exc}"
    time.sleep(1.5)
    job.update(status="stopped", stopped=now())
    save_json(os.path.join(JOBS_DIR, f"{job_id}.json"), job)

    # 双保险之二：顺手把 state 的 run.status 也改成 stopped。run_book 被 taskkill /F
    # 强杀时它的 finally 来不及执行，state.run.status 会一直停在 running；不回写的话，
    # 任何只看 state 的消费者（前端、MCP 文本）都会把它当成"崩溃"。只在 state 确实
    # 属于本任务时回写，避免覆盖后来新任务写下的状态。
    state_path = job.get("state") or os.path.join(
        STATE_DIR, f"{job.get('book')}.json")
    state = load_json(state_path, None)
    if isinstance(state, dict):
        run = state.get("run") or {}
        if not run.get("job_id") or run.get("job_id") == job_id:
            run["status"] = "stopped"
            run["stopped"] = run.get("stopped") or now()
            run["finished"] = run.get("finished") or now()
            state["run"] = run
            save_json(state_path, state)

    ok = "已终止" if not pid_alive(pid) else "仍未退出，请检查"
    return (f"job {job_id}（pid {pid}）：{ok}。\n"
            f"已完成的章节不会丢，下次启动会自动从断点继续。")


TOOLS = [
    {
        "name": "list_books",
        "description": "列出 data/books 下所有可制作的书，显示总章数、已完成章数、成品 mp3 数量、"
                       "待处理（失败/缺音色）章节、未完成章节号。开始任何任务前先调这个确认书名。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "start_job",
        "description": "启动一本书的批量制作（标注→音色校验→合成→响度标准化→出 mp3）。"
                       "任务在后台独立进程运行，调用后立刻返回 job_id，关闭对话不会中断。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "book": {"type": "string",
                         "description": "书名，即 data/books 下的目录名，如「远行记」「旧朝风云」"},
                "chapters": {"type": "string",
                             "description": "章节范围，可为 \"1-10\"、\"3,7,9\"、\"2-4,8\"；"
                                            "不填表示所有未完成章节"},
                "tempo": {"type": "number",
                          "description": "整体语速倍率，1.0 原速。哲理/严肃文本建议 0.88-0.92，"
                                         "网文 1.0。只允许 0.7-1.3"},
                "force": {"type": "boolean",
                          "description": "忽略断点强制重跑选中章节（换音色后重跑时必须为 true）"},
                "annotate_only": {"type": "boolean",
                                  "description": "只做剧本标注，不合成音频（省 GPU 时间）"},
                "skip_annotate": {"type": "boolean",
                                  "description": "跳过标注直接用已有剧本合成"},
                "allow_fallback": {"type": "boolean",
                                   "description": "危险：音色未齐全时仍强行合成，缺音色角色会借用旁白音色"
                                                  "（可能串性别）。默认 false，严格拦截。"},
            },
            "required": ["book"],
            "additionalProperties": False,
        },
    },
    {
        "name": "job_status",
        "description": "查询任务进度：完成章数、当前在第几章第几段、失败章节及原因、合成进程是否存活、"
                       "日志尾部。不传 job_id 时列出最近 5 个任务。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {"type": "string", "description": "start_job 返回的 job_id，可省略"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "list_outputs",
        "description": "列出某本书的成品文件（mp3 / srt / lrc）。用于确认字幕、音频是否齐全。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "book": {"type": "string", "description": "书名"},
                "kind": {"type": "string", "enum": ["mp3", "srt", "lrc", "all"],
                         "description": "要列的文件类型，默认 mp3"},
            },
            "required": ["book"],
            "additionalProperties": False,
        },
    },
    {
        "name": "stop_job",
        "description": "终止一个正在运行的任务（连同 worker 与 ffmpeg 整个进程树）。"
                       "已完成章节保留，下次启动自动断点续跑。",
        "inputSchema": {
            "type": "object",
            "properties": {"job_id": {"type": "string", "description": "要停止的 job_id"}},
            "required": ["job_id"],
            "additionalProperties": False,
        },
    },
]

HANDLERS = {
    "list_books": tool_list_books,
    "start_job": tool_start_job,
    "job_status": tool_job_status,
    "list_outputs": tool_list_outputs,
    "stop_job": tool_stop_job,
}


# ---------------------------------------------------------------- 协议层

def handle(msg):
    method = msg.get("method")
    mid = msg.get("id")
    params = msg.get("params") or {}

    if method == "initialize":
        return {
            "protocolVersion": params.get("protocolVersion") or PROTOCOL,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            "instructions": (
                "有声书制作流水线。典型用法：先 list_books 确认书名与进度，"
                "再 start_job 启动（返回 job_id 后立刻返回，任务在后台独立运行），"
                "之后用 job_status 轮询。任务耗时按章计算，一章通常 1-3 分钟，"
                "不要连续密集轮询，间隔至少 30 秒。"
            ),
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        fn = HANDLERS.get(name)
        if not fn:
            return {"content": [{"type": "text", "text": f"未知工具：{name}"}],
                    "isError": True}
        try:
            text = fn(args)
        except Exception as exc:
            log(f"工具 {name} 抛异常：{exc!r}")
            return {"content": [{"type": "text", "text": f"工具执行出错：{exc}"}],
                    "isError": True}
        return {"content": [{"type": "text", "text": text}]}
    return None


def main():
    for stream in (sys.stdin, sys.stdout):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    log(f"启动，root={ROOT}")
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            emit({"jsonrpc": "2.0", "id": None,
                  "error": {"code": -32700, "message": "parse error"}})
            continue
        method = msg.get("method")
        has_id = "id" in msg and msg.get("id") is not None
        try:
            result = handle(msg)
        except Exception as exc:
            log(f"处理 {method} 失败：{exc!r}")
            if has_id:
                emit({"jsonrpc": "2.0", "id": msg.get("id"),
                      "error": {"code": -32603, "message": str(exc)}})
            continue
        if result is None:
            if has_id:
                emit({"jsonrpc": "2.0", "id": msg.get("id"),
                      "error": {"code": -32601,
                                "message": f"method not found: {method}"}})
            continue
        # 通知（没有 id）不回包；客户端发来的 notifications/initialized 就走这里
        if has_id:
            emit({"jsonrpc": "2.0", "id": msg.get("id"), "result": result})
    log("stdin 关闭，退出")


if __name__ == "__main__":
    main()
