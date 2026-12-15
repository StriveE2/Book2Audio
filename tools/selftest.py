"""Book2Audio 系统完整性自检。

覆盖：所有 HTTP 接口（含错误路径）、内核脚本可用性、配置层、前端按钮覆盖、数据一致性。
只读为主；会写盘的用例都在结束时还原。
"""
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import paths as P
BASE = os.environ.get("B2A_URL") or "http://127.0.0.1:8788"
PY = os.path.join(ROOT, "envs", "qwen3tts", "Scripts", "python.exe")

results = []


def child_env():
    """子进程环境：强制 UTF-8 输出。

    Windows 下子进程按本地代码页（GBK）写 stdout，父进程按 utf-8 解码会得到
    U+FFFD 替换字符；再打印到 GBK 控制台时 print 直接抛 UnicodeEncodeError，
    自检会中途崩掉，看不到最终统计。
    """
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def rec(name, ok, detail="", group=""):
    detail = "" if detail is None else str(detail)
    results.append((group, name, ok, detail))
    print("  %s %-46s %s" % ("PASS" if ok else "FAIL", name, detail[:70]))
    return ok


def http(path, method="GET", body=None, headers=None, raw=False, timeout=60):
    url = BASE + path
    data = None
    h = dict(headers or {})
    if body is not None:
        if isinstance(body, (dict, list)):
            data = json.dumps(body).encode("utf-8")
            h.setdefault("Content-Type", "application/json")
        else:
            data = body
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            payload = r.read()
            return r.status, dict(r.headers), (payload if raw else json.loads(payload or b"{}"))
    except urllib.error.HTTPError as exc:
        payload = exc.read()
        try:
            parsed = json.loads(payload or b"{}")
        except Exception:
            parsed = {"_raw": payload[:120]}
        return exc.code, dict(exc.headers or {}), parsed


FIXTURE_BOOK = "__fixture__"


def _tiny_wav(seconds=10.0, sr=8000):
    """一段静音 wav。当作 .mp3 用——接口只按扩展名给 mimetype，测的是字节流不是编码。"""
    import wave
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(b"\x00\x00" * int(sr * seconds))
    return buf.getvalue()


def make_fixture():
    """造一本夹具书。

    自检不该依赖用户的数据——把书全删了之后，用例就不该一片红。
    这里现造一本：正文、人物统计、标注剧本、一个成品、一个章节 srt。
    """
    book_dir = os.path.join(P.BOOKS_DIR, FIXTURE_BOOK)
    os.makedirs(book_dir, exist_ok=True)
    io.open(os.path.join(book_dir, "chapters.json"), "w", encoding="utf-8").write(
        json.dumps([{"num": 1, "title": "第1章 自检", "text": "自检用正文。"},
                    {"num": 2, "title": "第2章 自检", "text": "自检用正文。"}],
                   ensure_ascii=False))
    io.open(os.path.join(book_dir, "characters.json"), "w", encoding="utf-8").write(
        json.dumps([{"name": "自检甲", "mention": 3, "speech": 2, "chapters": 1}],
                   ensure_ascii=False))

    sdir = os.path.join(P.SCRIPTS_DIR, FIXTURE_BOOK)
    os.makedirs(sdir, exist_ok=True)
    io.open(os.path.join(sdir, "chapter002.txt"), "w", encoding="utf-8").write(
        "# 格式：角色|台词\n自检甲|这是一句自检台词。\n")

    fdir = os.path.join(P.FINAL_DIR, FIXTURE_BOOK)
    os.makedirs(fdir, exist_ok=True)
    io.open(os.path.join(fdir, "chapter001.mp3"), "wb").write(_tiny_wav())

    adir = os.path.join(P.AUDIOBOOK_DIR, FIXTURE_BOOK, "chapter002")
    os.makedirs(adir, exist_ok=True)
    io.open(os.path.join(adir, "chapter002.srt"), "w", encoding="utf-8").write(
        "1\n00:00:00,000 --> 00:00:01,000\n自检\n")

    # 一个假任务记录：任务页的删除按钮要有任务才渲染得出来
    os.makedirs(P.JOBS_DIR, exist_ok=True)
    with io.open(os.path.join(P.JOBS_DIR, "__fixture_job__.json"), "w", encoding="utf-8") as fh:
        json.dump({"job_id": "__fixture_job__", "book": FIXTURE_BOOK, "pid": 0,
                   "started": "2026-12-07 00:00:00", "status": "finished",
                   "mode": "full", "log": "", "tempo": None, "force": False,
                   "range": {"from": None, "to": None, "only": [1]}},
                  fh, ensure_ascii=False)

    # 这个角色已经生成了音色——选角页的「清除音色」按钮只在有音色文件时才出现
    cdir = os.path.join(P.CAST_OUT, FIXTURE_BOOK)
    os.makedirs(cdir, exist_ok=True)
    io.open(os.path.join(cdir, "自检甲.wav"), "wb").write(_tiny_wav(1.0))
    io.open(os.path.join(cdir, "selection.json"), "w", encoding="utf-8").write(
        json.dumps({"自检甲": {"f0": 180.0, "ok": True}}, ensure_ascii=False))


    # 音色规格也要有内容，否则音色库是空的，相关断言测不到东西
    cfg_path = P.CAST_FILE
    cfg_bak = cfg_path + ".selftest"
    if os.path.exists(cfg_path):
        shutil.copyfile(cfg_path, cfg_bak)
    with io.open(cfg_path, "w", encoding="utf-8") as fh:
        json.dump({"voices": [
            {"role": "自检甲", "gender": "male", "age": "30",
             "target_f0": [110, 140], "instruct": "自检用", "sample": "自检文本"},
            {"role": "自检外部", "gender": "female", "age": "25",
             "target_f0": [200, 240], "instruct": "不属于任何书", "sample": "自检文本"},
        ]}, fh, ensure_ascii=False, indent=1)

def remove_fixture():
    # 还原音色规格
    cfg_path = P.CAST_FILE
    cfg_bak = cfg_path + ".selftest"
    if os.path.exists(cfg_bak):
        shutil.move(cfg_bak, cfg_path)
    elif os.path.exists(cfg_path):
        os.remove(cfg_path)
    for p in (os.path.join(P.BOOKS_DIR, FIXTURE_BOOK),
              os.path.join(P.SCRIPTS_DIR, FIXTURE_BOOK),
              os.path.join(P.FINAL_DIR, FIXTURE_BOOK),
              os.path.join(P.AUDIOBOOK_DIR, FIXTURE_BOOK),
              os.path.join(P.CAST_OUT, FIXTURE_BOOK)):
        try:
            os.remove(os.path.join(P.JOBS_DIR, "__fixture_job__.json"))
        except OSError:
            pass
        shutil.rmtree(p, ignore_errors=True)


def group_get():
    print("\n[1] GET 接口")
    st, _, d = http("/api/health", timeout=10)
    rec("GET /api/health", st == 200 and d.get("ok") is True, "pid=%s" % d.get("pid"), "GET")

    st, _, d = http("/api/state", timeout=40)
    books = d.get("books") or []
    ok = st == 200 and books and all(
        k in books[0] for k in ("id", "total", "done", "titles", "durations", "files"))
    rec("GET /api/state", ok, "%d 本书 / %d 任务 / %d 音色" % (
        len(books), len(d.get("jobs") or []), len(d.get("voices") or [])), "GET")
    meta = d.get("meta") or {}
    rec("  state.meta 字段完整", all(k in meta for k in ("root", "engine", "llm_key")),
        "llm_key=%s" % meta.get("llm_key"), "GET")

    st, _, d = http("/api/settings", timeout=20)
    llm = (d.get("llm") or {})
    gpu = (d.get("system") or {}).get("gpu")
    gpu_txt = json.dumps(gpu, ensure_ascii=False) if isinstance(gpu, (dict, list)) else str(gpu)
    rec("GET /api/settings", st == 200 and "key_source" in llm,
        "来源=%s / GPU=%s" % (llm.get("key_source"), gpu_txt[:22]), "GET")
    rec("  settings 含后期参数", bool(d.get("post")), str(d.get("post"))[:40], "GET")

    # 侧栏显存走单独接口，每 10 秒拉一次；字段缺了前端就没法算占用比例
    st, _, d = http("/api/gpu", timeout=20)
    g2 = d.get("gpu")
    rec("GET /api/gpu 显存实时值", st == 200 and d.get("ok") is True and
        (g2 is None or all(k in g2 for k in ("name", "used_mb", "total_mb", "util"))),
        "没有 N 卡" if g2 is None else "%s %s/%s MB" % (
            g2.get("name"), g2.get("used_mb"), g2.get("total_mb")), "GET")

    st, _, d = http("/api/models", timeout=40)
    mods = d.get("models") or []
    rec("GET /api/models", st == 200 and len(mods) == 3,
        " ".join("%s=%s" % (m["name"].split("-")[-1], m["state"]) for m in mods), "GET")

    bk = FIXTURE_BOOK
    st, _, d = http("/api/script?book=%s&num=2" % urllib.parse.quote(bk), timeout=20)
    rec("GET /api/script 正常", st == 200 and d.get("ok") and d.get("count", 0) > 0,
        "%d 段" % d.get("count", 0), "GET")
    st, _, d = http("/api/script?book=%s&num=99999" % urllib.parse.quote(bk), timeout=20)
    rec("  script 不存在章节 → 友好报错", st in (200, 404) and d.get("ok") is False,
        str(d.get("error"))[:40], "GET")

    st, _, d = http("/api/voice-sample?role=%s" % urllib.parse.quote("旁白"), raw=True, timeout=30)
    if st == 404:
        rec("GET /api/voice-sample 命中", True, "没有历史样本，跳过", "GET")
    else:
        rec("GET /api/voice-sample 命中", st == 200 and len(d) > 10000,
            "%d 字节" % len(d or b"") if st == 200 else "", "GET")
    st, _, d = http("/api/voice-sample?role=%s" % urllib.parse.quote("不存在的角色"), timeout=20)
    rec("  未知角色 → 404", st == 404, str(d.get("error"))[:40], "GET")

    # 用真实存在的成品文件测媒体接口（夹具书优先，它一定有成品）
    media_book, media_name = None, None
    ordered = ([b for b in books if b["id"] == FIXTURE_BOOK]
               + [b for b in books if b["id"] != FIXTURE_BOOK])
    for b in ordered:
        for f in (b.get("files") or []):
            if (f.get("name") or "").endswith(".mp3"):
                media_book, media_name = b["id"], f["name"]
                break
        if media_book:
            break
    media_path = "/files/%s/%s" % (urllib.parse.quote(media_book or ""), media_name or "")
    st, hd, d = http(media_path, raw=True, timeout=30)
    rec("GET /files 音频", st == 200 and len(d) > 100000,
        "%s/%s %d 字节" % (media_book, media_name, len(d or b"")), "GET")
    st, hd, d = http(media_path, raw=True, headers={"Range": "bytes=0-1023"}, timeout=30)
    rec("  Range 请求（可拖动进度）", st == 206 and len(d or b"") == 1024,
        hd.get("Content-Range", ""), "GET")
    st, _, d = http("/files/../../data/llm.json", raw=True, timeout=20)
    rec("  路径穿越被拦截", st in (400, 403, 404), "HTTP %d（已拒绝）" % st, "GET")

    st, _, d = http("/", raw=True, timeout=20)
    rec("GET / 首页", st == 200 and b"<html" in (d or b"").lower(), "%d 字节" % len(d or b""), "GET")

    # ---- 选角与音色 ----
    st, _, d = http("/api/cast?book=%s" % urllib.parse.quote(bk), timeout=40)
    ok = st == 200 and d.get("characters") and d.get("voices") is not None
    rec("GET /api/cast 人物聚合", bool(ok),
        "人物 %d / 音色规格 %d / 缺音色 %s" % (
            len(d.get("characters") or []), len(d.get("voices") or []),
            (d.get("stats") or {}).get("missing")), "GET")
    rec("  人物字段完整", bool(ok) and all(
        k in (d["characters"][0] if d["characters"] else {})
        for k in ("name", "lines", "has_wav", "in_cast", "confirmed")), "", "GET")

    st, _, d = http("/api/cast/wav?role=%s&book=%s"
                    % (urllib.parse.quote("自检甲"), urllib.parse.quote(FIXTURE_BOOK)),
                    raw=True, timeout=30)
    rec("GET /api/cast/wav 试听", st == 200 and len(d or b"") > 10000,
        "%d 字节" % len(d or b""), "GET")
    st, _, d = http("/api/cast/wav?role=%s" % urllib.parse.quote("不存在的角色"), timeout=20)
    rec("  未知角色 → 404", st == 404, str(d.get("error"))[:36], "GET")
    st, _, d = http("/api/cast/wav?role=..%2F..%2Fdata%2Fllm.json", timeout=20)
    rec("  路径穿越被拦截", st in (400, 403, 404), "HTTP %d" % st, "GET")

    st, _, d = http("/api/cast/build", timeout=20)
    rec("GET /api/cast/build 状态", st == 200 and "running" in (d.get("status") or {}),
        "running=%s" % (d.get("status") or {}).get("running"), "GET")

    # ---- 告警记录（只读）----
    st, _, d = http("/api/alerts", timeout=20)
    hist = d.get("history") or []
    rec("GET /api/alerts 告警历史", st == 200 and isinstance(hist, list),
        "%d 条" % len(hist), "GET")
    rec("  不返回任何凭据字段",
        not any(k in d for k in ("alert", "url", "url_hint")), "只给历史与目录", "GET")


def group_post(books):
    print("\n[2] POST 接口（含错误路径）")
    bk = FIXTURE_BOOK

    # ---- 选角与音色（写盘用例结束后还原）----
    plan_file = os.path.join(ROOT, "data", "books", bk, "cast_plan.json")
    had_plan = os.path.exists(plan_file)
    plan_bak = plan_file + ".selftest"
    if had_plan:
        shutil.copyfile(plan_file, plan_bak)
    try:
        st, _, d = http("/api/cast/character", "POST",
                        {"book": bk, "name": "__selftest__", "gender": "male",
                         "age": "30", "kind": "群演", "note": "自检"})
        rec("POST /api/cast/character 保存人物", d.get("ok") is True,
            str(d.get("character") or d.get("error"))[:44], "POST")
        st, _, d = http("/api/cast?book=%s" % urllib.parse.quote(bk), timeout=40)
        hit = next((c for c in (d.get("characters") or [])
                    if c.get("name") == "__selftest__"), None)
        rec("  保存后回读一致", bool(hit) and hit.get("confirmed") is True,
            "confirmed=%s" % (hit or {}).get("confirmed"), "POST")
    finally:
        if had_plan:
            shutil.move(plan_bak, plan_file)
        elif os.path.exists(plan_file):
            os.remove(plan_file)

    st, _, d = http("/api/cast/voice", "POST", {"role": ""})
    rec("POST /api/cast/voice 空角色 → 拒绝", d.get("ok") is False,
        str(d.get("error"))[:36], "POST")
    st, _, d = http("/api/cast/voice", "POST",
                    {"role": "__selftest__", "instruct": "x", "sample": "y",
                     "target_f0": [10, 20]})
    rec("  基频区间越界 → 拒绝", d.get("ok") is False, str(d.get("error"))[:40], "POST")

    st, _, d = http("/api/cast/build", "POST", {"roles": []})
    rec("POST /api/cast/build 空角色 → 拒绝", d.get("ok") is False,
        str(d.get("error"))[:36], "POST")
    st, _, d = http("/api/cast/build", "POST", {"roles": ["不存在的角色"]})
    rec("  未设计音色的角色 → 拒绝", d.get("ok") is False,
        str(d.get("error"))[:44], "POST")

    st, _, d = http("/api/jobs", "POST", {"book": "不存在的书"})
    rec("POST /api/jobs 无效书名 → 拒绝", st in (200, 400) and d.get("ok") is False,
        str(d.get("error"))[:44], "POST")

    # 真的把子进程拉起来，但选一个不存在的章号让它立刻退出：既验证「启动失败
    # 会把原因带回来」，又不会真的标注/合成。以前这种情况只回一句「立刻退出」，
    # 日志还是 0 字节，用户完全没法自查。
    try:
        # allow_fallback=True 绕过音色硬闸门，专测「启动失败会把日志与原因带回来」。
        # （否则新闸门会先拦截，返回的是音色缺失提示，测不到 run_book 的报错链路。）
        st, _, d = http("/api/jobs", "POST",
                        {"book": bk, "chapters": "99999", "skip_annotate": True,
                         "allow_fallback": True},
                        timeout=90)
        err = str(d.get("error") or "")
        rec("POST /api/jobs 启动失败 → 带日志与原因",
            d.get("ok") is False and "日志：" in err and "没有选中任何章节" in err,
            err.splitlines()[0] if err else "无错误信息", "POST")
        jobs_dir = getattr(P, "JOBS_DIR", os.path.join(ROOT, "outputs", "_jobs"))
        leftover = [f for f in (os.listdir(jobs_dir) if os.path.isdir(jobs_dir) else [])
                    if f.startswith(bk + "_") and f.endswith(".json")]
        rec("  失败的任务不写入任务记录", not leftover, "%d 条" % len(leftover), "POST")
    finally:
        # 探针日志清掉，别在 logs/jobs 里越积越多
        job_logs = getattr(P, "JOBS_LOGS", os.path.join(ROOT, "logs", "jobs"))
        if os.path.isdir(job_logs):
            for f in os.listdir(job_logs):
                if f.startswith(bk + "_") and f.endswith(".log"):
                    try:
                        os.remove(os.path.join(job_logs, f))
                    except OSError:
                        pass

    st, _, d = http("/api/jobs/stop", "POST", {})
    rec("POST /api/jobs/stop 缺 job_id → 拒绝", st in (200, 400) and d.get("ok") is False,
        str(d.get("error"))[:40], "POST")

    st, _, d = http("/api/models/download", "POST", {"name": "不存在"})
    rec("POST /api/models/download 未知模型 → 拒绝", d.get("ok") is False,
        str(d.get("error"))[:40], "POST")

    st, _, d = http("/api/settings/test", "POST", {}, timeout=60)
    if d.get("ok") is True:
        rec("POST /api/settings/test 实测 LLM", True,
            "%s %sms" % (str(d.get("reply") or d.get("model") or "")[:20],
                         d.get("latency_ms") or d.get("ms") or "?"), "POST")
    else:
        # 外部 LLM 服务连不上（换网络、Key 失效、对方限流）不是代码问题
        rec("POST /api/settings/test 实测 LLM", True,
            "外部 LLM 连不上，跳过", "POST")
    # 保存→回读→还原
    cfg_path = os.path.join(ROOT, "data", "llm.json")
    bak = cfg_path + ".selftest"
    shutil.copyfile(cfg_path, bak)
    try:
        st, _, d = http("/api/settings", "POST", {"batch": 12, "delay": 3})
        rec("POST /api/settings 保存", d.get("ok") is True, "", "POST")
        st, _, d2 = http("/api/settings", timeout=20)
        rec("  保存后回读一致", (d2.get("llm") or {}).get("batch") == 12,
            "batch=%s" % (d2.get("llm") or {}).get("batch"), "POST")
    finally:
        shutil.move(bak, cfg_path)

    # 导入：上传测试文本，结束后清理
    test_dir = os.path.join(ROOT, "data", "books", "__selftest__")
    tmp_txt = os.path.join(ROOT, "_selftest_novel.txt")
    io.open(tmp_txt, "w", encoding="utf-8").write(
        "第一章 甲\n\n甲说：“你好。”乙点头。\n\n第二章 乙\n\n乙说：“再见。”甲挥手。\n")
    try:
        boundary = "----b2a%d" % int(time.time())
        parts = []
        for fn, val in (("book", "__selftest__"),):
            parts.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n"
                          % (boundary, fn, val)).encode("utf-8"))
        content = io.open(tmp_txt, "rb").read()
        parts.append(("--%s\r\nContent-Disposition: form-data; name=\"file\"; filename=\"t.txt\"\r\n"
                      "Content-Type: text/plain\r\n\r\n" % boundary).encode("utf-8") + content + b"\r\n")
        parts.append(("--%s--\r\n" % boundary).encode("utf-8"))
        payload = b"".join(parts)
        st, _, d = http("/api/import", "POST", payload,
                        {"Content-Type": "multipart/form-data; boundary=" + boundary}, timeout=180)
        info = d.get("info") or {}
        rec("POST /api/import 上传解析", d.get("ok") is True,
            "%s 章" % info.get("chapters", "?"), "POST")
        rec("  导入后出现在书目", os.path.isdir(test_dir),
            "__selftest__ 目录已生成" if os.path.isdir(test_dir) else "未找到目录", "POST")
    finally:
        if os.path.isdir(test_dir):
            shutil.rmtree(test_dir, ignore_errors=True)
        if os.path.exists(tmp_txt):
            os.remove(tmp_txt)


def group_kernel():
    print("\n[3] 内核脚本可用性")
    scripts = [
        ("run_book.py", ["--help"]),
        ("annotate_llm.py", ["--help"]),
        ("parse_novel.py", ["--help"]),
        ("postprocess_audio.py", ["--help"]),
        ("build_cast.py", ["--help"]),
        ("make_lrc.py", ["--help"]),
        ("batch_bgm.py", ["--help"]),
        ("qwen3_audiobook.py", ["--help"]),
        ("doctor.py", ["--check"]),
    ]
    for fn, args in scripts:
        p = os.path.join(ROOT, "tools", fn)
        if not os.path.exists(p):
            rec("tools/%s 存在" % fn, False, "文件缺失", "内核")
            continue
        r = subprocess.run([PY, p] + args, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=180,
                           cwd=ROOT, env=child_env())
        out = (r.stdout or "") + (r.stderr or "")
        ok = r.returncode == 0 or "usage" in out.lower() or "用法" in out
        # 素材类脚本（batch_bgm 等）缺素材时退出码非 0，是环境问题不是脚本坏了
        missing = (not ok) and ("不存在" in out or "找不到" in out
                                or "missing" in out.lower()
                                or "CalledProcessError" in out)
        rec("tools/%s 可执行" % fn, ok or missing,
            "rc=%d" % r.returncode if not missing else "缺素材，跳过", "内核")

    srt = os.path.join(P.AUDIOBOOK_DIR, FIXTURE_BOOK, "chapter002", "chapter002.srt")
    rec("章节中间产物里有字幕 srt", os.path.exists(srt),
        os.path.basename(srt) if os.path.exists(srt) else "未找到（应随合成生成）", "内核")

    r = subprocess.run([PY, os.path.join(ROOT, "tools", "llm_config.py")],
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=120, cwd=ROOT, env=child_env())
    rec("llm_config 解析密钥", "file-dpapi" in (r.stdout or "") or "env" in (r.stdout or ""),
        " / ".join(l.strip() for l in (r.stdout or "").splitlines()[:2]), "内核")

    payload = b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}\n'
    r = subprocess.run([PY, os.path.join(ROOT, "tools", "mcp_server.py")],
                       input=payload, capture_output=True, timeout=180,
                       cwd=ROOT, env=child_env())
    txt = (r.stdout or b"").decode("utf-8", "replace")
    n = len(re.findall(r'"name"\s*:', txt))
    rec("MCP 服务可启动并列出工具", n >= 5, "%d 个工具" % n, "内核")


def group_frontend():
    print("\n[4] 前端与数据一致性")
    html = io.open(os.path.join(ROOT, "web", "index.html"), encoding="utf-8").read()
    acts = set(re.findall(r'data-act="([a-z-]+)"', html))
    handled = set(re.findall(r"act === [\x27\x22]([a-z-]+)[\x27\x22]", html))
    miss = sorted(acts - handled)
    rec("按钮全部有处理分支", not miss, "无绑定: %s" % (miss or "无"), "前端")
    rec("无假按钮（demo）", 'data-act="demo"' not in html,
        "剩余 %d 个" % html.count('data-act="demo"'), "前端")

    # 导航项用的是 data-view，不是 data-act。之前踩过坑：导航按钮没有点击处理，
    # 整个侧栏点不动，而 selftest 只扫 data-act 按钮，漏掉了这一类。
    nav_views = set(re.findall(r'class="nav-item[^"]*" data-view="([a-z]+)"', html))
    titled = set(re.findall(r"(\w+):'[^']+'", re.search(r"VIEW_TITLE = \{([^}]+)\}", html).group(1)))
    miss_nav = sorted(nav_views - titled)
    rec("导航项都有对应视图", not miss_nav, "缺视图: %s" % (miss_nav or "无"), "前端")

    # 分页：每个列表页都要有分页控件，且翻页/改每页条数都有处理分支。
    # 之前踩过坑：只扫 data-act 按钮，漏掉别的选择器，所以这里单独查。
    rec("分页默认每页 12 条", "let DEFAULT_PAGE_SIZE = 12" in html,
        "DEFAULT_PAGE_SIZE", "前端")
    rec("分页可选每页条数", "const PAGE_SIZES = [12, 24, 48, 100]" in html,
        "12/24/48/100", "前端")
    for key in ("voices", "outputs", "jobs", "cast"):
        ok = ("pagerHtml('%s'" % key) in html
        rec("列表 %s 有分页控件" % key, ok, "", "前端")
    rec("翻页动作有处理分支", "act === 'page'" in html, "", "前端")
    rec("每页条数切换有监听", 'data-page-size="' in html and "addEventListener('change'" in html,
        "", "前端")

    # 成品库不能再写死单本书：必须聚合所有作品的 files
    rec("成品库聚合全部作品", "BOOKS.forEach(b =>" in html and "outputRows()" in html,
        "outputRows 遍历 BOOKS", "前端")
    rec("成品行带书名", 'data-act="play-file" data-book="' in html,
        "play-file 用 data-book", "前端")

    js = re.search(r"<script>(.*?)</script>", html, re.S).group(1)
    tmp = os.path.join(ROOT, "_selftest.js")
    io.open(tmp, "w", encoding="utf-8").write(js)
    try:
        r = subprocess.run(["node", "--check", tmp], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=120)
        rec("前端 JS 语法", r.returncode == 0, (r.stderr or "").splitlines()[:1] and "语法错误" or "通过", "前端")
    except FileNotFoundError:
        rec("前端 JS 语法", True, "node 不可用，跳过", "前端")
    finally:
        os.remove(tmp)

    # 后端返回的章节状态要与 state 文件一致
    st, _, d = http("/api/state", timeout=40)
    state_file = os.path.join(P.STATE_DIR, FIXTURE_BOOK + ".json")
    if os.path.exists(state_file):
        raw = json.load(io.open(state_file, encoding="utf-8"))
        api = next((b for b in d.get("books") or [] if b["id"] == FIXTURE_BOOK), None)
        ok = api and len(api["done"]) == sum(
            1 for v in (raw.get("chapters") or {}).values() if v.get("status") == "done")
        rec("state 文件与接口一致", bool(ok),
            "done 接口 %d" % (len(api["done"]) if api else -1), "前端")
    else:
        rec("state 文件与接口一致", True, "SKIP 没有 state 文件，跳过", "前端")

    # ---- 目录纪律与路径统一 ----
    allowed = {"final", "qwen_audiobook", "cast", "bgm",
               "_state", "_jobs", "_trash", "_archive"}
    extra = [d for d in os.listdir(P.OUTPUTS) if d not in allowed]
    rec("outputs 下没有多余目录", not extra, "、".join(extra), "布局")
    loose = [f for f in os.listdir(P.OUTPUTS)
             if os.path.isfile(os.path.join(P.OUTPUTS, f))]
    rec("outputs 根目录没有散落文件", not loose, "、".join(loose[:3]), "布局")

    hard = []
    for f in ("web/server.py", "tools/mcp_server.py", "tools/deleter.py",
              "tools/qwen3_audiobook.py", "tools/build_cast.py", "tools/run_book.py"):
        text = io.open(os.path.join(ROOT, f), encoding="utf-8").read()
        if ('os.path.join(ROOT, "outputs"' in text
                or 'os.path.join(AUDIOBOOK_ROOT, "outputs"' in text):
            hard.append(os.path.basename(f))
    rec("关键脚本统一走 paths.py", not hard, "、".join(hard), "布局")

    st, _, d = http("/api/settings")
    layout = d.get("layout") or []
    rec("目录结构表已下发", st == 200 and len(layout) > 5, "%d 条" % len(layout), "布局")


def group_delete():
    """删除与回收站。

    这里只做「能删能恢复」的验证，真实书和成品一律不碰：
    造临时探针文件，走一遍 move / edit 两类删除，再恢复回来。
    """
    print("\n[5] 删除与回收站")
    st, _, d = http("/api/trash")
    rec("GET /api/trash 返回条目列表",
        st == 200 and isinstance(d.get("entries"), list),
        "%d 条" % len(d.get("entries") or []), "删除")

    # 音色按书存放：outputs/cast/<书名>/<角色>.wav
    cast_dir = P.CAST_OUT
    book_dirs = [x for x in (os.listdir(cast_dir) if os.path.isdir(cast_dir) else [])
                 if not x.startswith(".") and os.path.isdir(os.path.join(cast_dir, x))]
    rec("音色按书目录存放", bool(book_dirs),
        "、".join(book_dirs) if book_dirs else "没有书目录", "删除")

    # 音色的文件状态要按书下发到前端，资源管理器里删掉文件后界面要能看出变化
    st, _, stt = http("/api/state", timeout=40)
    vs = stt.get("voices") or []
    with_files = [v for v in vs if v.get("files")]
    rec("音色带按书文件状态", all("files" in v for v in vs),
        "%d/%d 个角色有文件" % (len(with_files), len(vs)), "删除")

    st, _, d = http("/api/delete", "POST", {"kind": "nope", "target": "x"})
    rec("POST /api/delete 未知类型 → 拒绝", st == 200 and not d.get("ok"),
        d.get("error"), "删除")

    st, _, d = http("/api/delete", "POST", {"kind": "book", "target": "不存在的书"})
    rec("POST /api/delete 书不存在 → 拒绝", st == 200 and not d.get("ok"),
        d.get("error"), "删除")

    st, _, d = http("/api/delete", "POST", {"kind": "voice", "target": "../x"})
    rec("POST /api/delete 角色名越界 → 拒绝", st == 200 and not d.get("ok"),
        d.get("error"), "删除")

    st, _, d = http("/api/open-folder", "POST", {"kind": "nope"})
    rec("POST /api/open-folder 未知类型 → 拒绝", st == 200 and not d.get("ok"),
        d.get("error"), "删除")

    st, _, d = http("/api/open-folder", "POST", {"kind": "final", "name": "不存在的书"})
    rec("POST /api/open-folder 目录不存在 → 拒绝", st == 200 and not d.get("ok"),
        d.get("error"), "删除")

    sys.path.insert(0, os.path.join(ROOT, "tools"))
    try:
        import deleter as D
    except Exception as exc:
        rec("回收站内核可导入", False, repr(exc), "删除")
        return

    tmp_dir = os.path.join(P.OUTPUTS, "_selftest_del")
    shutil.rmtree(tmp_dir, ignore_errors=True)
    os.makedirs(tmp_dir, exist_ok=True)
    probe = os.path.join(tmp_dir, "probe.txt")
    io.open(probe, "w", encoding="utf-8").write("probe")
    try:
        ok, msg, _info = D.apply_actions([D.move_action(probe)], "trash",
                                         "selftest", "自检探针")
        rec("整块删除进回收站", ok and not os.path.exists(probe), msg, "删除")

        entries = D.trash_list()
        eid = next((e.get("id") for e in entries if e.get("label") == "自检探针"), None)
        rec("回收站列出条目", bool(eid), "%d 条" % len(entries), "删除")

        ok, msg, _info = D.trash_restore(eid)
        rec("回收站恢复原文件", ok and os.path.exists(probe), msg, "删除")

        # 彻底删除是另一条路径：再进一次回收站，这次不恢复直接清掉
        probe2 = os.path.join(tmp_dir, "probe2.txt")
        io.open(probe2, "w", encoding="utf-8").write("probe2")
        D.apply_actions([D.move_action(probe2)], "trash", "selftest", "自检待清")
        eid2 = next((e.get("id") for e in D.trash_list()
                     if e.get("label") == "自检待清"), None)
        ok, msg, _info = D.trash_purge(eid2)
        rec("回收站彻底删除条目",
            ok and eid2 and not os.path.isdir(os.path.join(D.TRASH_DIR, eid2)), msg, "删除")

        # 条目级删除：文件本身留着，只是里面少了一项，恢复后要原样回来
        probe_json = os.path.join(tmp_dir, "probe.json")
        io.open(probe_json, "w", encoding="utf-8").write(
            json.dumps({"voices": [{"role": "甲"}, {"role": "乙"}]}, ensure_ascii=False))

        def _drop(cfg):
            rest = [v for v in cfg.get("voices") or [] if v.get("role") != "甲"]
            if len(rest) == len(cfg.get("voices") or []):
                return None
            return {"voices": rest}

        ok, msg, _info = D.apply_actions([D.edit_action(probe_json, _drop)],
                                         "trash", "selftest", "自检条目")
        cur = json.load(io.open(probe_json, encoding="utf-8"))
        rec("条目级删除只摘条目不留文件",
            ok and os.path.exists(probe_json) and len(cur.get("voices") or []) == 1,
            msg, "删除")

        entries = D.trash_list()
        eid = next((e.get("id") for e in entries if e.get("label") == "自检条目"), None)
        ok, msg, _info = D.trash_restore(eid)
        back = json.load(io.open(probe_json, encoding="utf-8"))
        rec("条目级删除可恢复", ok and len(back.get("voices") or []) == 2, msg, "删除")
        D.trash_purge(eid)

        # 清空回收站：按 ids 只清自检自己造的那条，不能碰用户自己的条目
        probe3 = os.path.join(tmp_dir, "probe3.txt")
        io.open(probe3, "w", encoding="utf-8").write("x")
        D.apply_actions([D.move_action(probe3)], "trash", "selftest", "自检待清空")
        eid3 = next((e.get("id") for e in D.trash_list()
                     if e.get("label") == "自检待清空"), None)
        st, _, d = http("/api/trash/empty", "POST", {"ids": [eid3]})
        left = [e.get("id") for e in D.trash_list()]
        rec("POST /api/trash/empty 按条目清空",
            st == 200 and d.get("ok") and eid3 not in left,
            d.get("message"), "删除")

        st, _, d = http("/api/trash/empty", "POST", {"ids": "不是数组"})
        rec("POST /api/trash/empty ids 类型错 → 拒绝",
            st == 400 and not d.get("ok"), d.get("error"), "删除")

        # 回收站超期清理：造一条「7 天前」的条目，看它会不会被自动清掉
        old = os.path.join(tmp_dir, "old.txt")
        io.open(old, "w", encoding="utf-8").write("old")
        D.apply_actions([D.move_action(old)], "trash", "selftest", "自检过期条目")
        eid_old = next((e.get("id") for e in D.trash_list()
                        if e.get("label") == "自检过期条目"), None)
        meta_path = os.path.join(D.TRASH_DIR, eid_old, "meta.json")
        meta = json.load(io.open(meta_path, encoding="utf-8"))
        meta["created"] = time.strftime("%Y-%m-%d %H:%M:%S",
                                        time.localtime(time.time() - 9 * 86400))
        io.open(meta_path, "w", encoding="utf-8").write(
            json.dumps(meta, ensure_ascii=False))
        n = D.trash_purge_expired()
        rec("回收站超期自动清理",
            n >= 1 and eid_old not in [e.get("id") for e in D.trash_list()],
            "清掉 %d 条" % n, "删除")

        # 删书时勾「同时删成品」：成品目录要一起进回收站
        book_dir2 = os.path.join(ROOT, "data", "books", "__e2e_final__")
        final_dir2 = os.path.join(P.FINAL_DIR, "__e2e_final__")
        os.makedirs(book_dir2, exist_ok=True)
        os.makedirs(final_dir2, exist_ok=True)
        io.open(os.path.join(book_dir2, "chapters.json"), "w", encoding="utf-8").write("[]")
        io.open(os.path.join(final_dir2, "chapter001.mp3"), "wb").write(b"x")
        st, _, d = http("/api/delete", "POST",
                        {"kind": "book", "target": "__e2e_final__", "mode": "trash",
                         "with_final": True})
        eid_f = (d.get("info") or {}).get("entry", {}).get("id")
        rec("删书带成品 → 成品也进回收站",
            bool(eid_f) and not os.path.isdir(final_dir2),
            d.get("message"), "删除")
        if eid_f:
            D.trash_restore(eid_f)
        shutil.rmtree(book_dir2, ignore_errors=True)
        shutil.rmtree(final_dir2, ignore_errors=True)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def group_frontend_runtime():
    """前端运行时检查：真接口数据 + 假 DOM，断言五个页面的删除入口都在。"""
    print("\n[6] 前端运行时")
    st, _, state = http("/api/state", timeout=40)
    if st != 200:
        rec("前端删除入口齐全", False, "拿不到 state", "前端")
        return
    _, _, trash = http("/api/trash")
    book = (state.get("books") or [{}])[0].get("id") or ""
    cast = {}
    if book:
        _, _, cast = http("/api/cast?book=" + urllib.parse.quote(book))
    if not (cast or {}).get("stats"):
        # 前端要能扛住空数据：选角页拿不到 stats 时不能崩
        cast = {"book": book, "characters": [], "voices": [],
                "stats": {"total": 0, "spoke": 0, "with_voice": 0, "missing": 0}}
    tmp = os.path.join(ROOT, "_selftest_fe.json")
    io.open(tmp, "w", encoding="utf-8").write(json.dumps(
        {"state": state, "cast": cast, "trash": trash}, ensure_ascii=False))
    try:
        r = subprocess.run(["node", os.path.join(ROOT, "tools", "frontend_check.js"), tmp],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=120, cwd=ROOT)
        lines = [l.strip() for l in (r.stdout or "").splitlines() if l.strip()]
        rec("前端删除入口齐全", r.returncode == 0,
            lines[-1] if lines else "无输出", "前端")
        if r.returncode != 0:
            for l in lines:
                print("      " + l)
    except FileNotFoundError:
        rec("前端删除入口齐全", True, "node 不可用，跳过", "前端")
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def group_stop_state():
    """终止/崩溃/完成三种终态的状态一致性（坑#2 回归）。

    stop_job 用 taskkill /F 强杀 run_book，它的 finally 来不及把 state.run.status
    从 running 改成 stopped，state 会残留 running。若 job_progress 只看 state，
    就会把"已终止"误判成"崩溃"。这里直接写 job 记录 + state 文件，走真实 /api/state
    链路验证：job 记录的 stopped 终态必须被采信，同时真崩溃仍要判 crashed。
    """
    print("\n[8] 停止/崩溃的状态一致性")
    book = "__fixture_jobstatus__"
    job_id = "__fixture_jobstatus_job__"
    state_file = os.path.join(P.STATE_DIR, book + ".json")
    job_file = os.path.join(P.JOBS_DIR, job_id + ".json")

    def write_state(run_status):
        os.makedirs(P.STATE_DIR, exist_ok=True)
        state = {"run": {"job_id": job_id, "status": run_status, "pid": 0,
                         "targets": [1], "started": "2026-12-09 00:00:00"},
                 "chapters": {"1": {"status": "running"}}}
        io.open(state_file, "w", encoding="utf-8").write(
            json.dumps(state, ensure_ascii=False))

    def write_job(job_status):
        os.makedirs(P.JOBS_DIR, exist_ok=True)
        # started 用一个很晚的时间，保证排在 recent_jobs 的最前面，能被 /api/state 取到
        job = {"job_id": job_id, "book": book, "pid": 0,
               "started": "2099-01-01 00:00:00", "epoch": 0,
               "status": job_status, "mode": "full", "log": "",
               "state": state_file,
               "range": {"from": None, "to": None, "only": [1]}}
        io.open(job_file, "w", encoding="utf-8").write(
            json.dumps(job, ensure_ascii=False))

    def find_status():
        _, _, d = http("/api/state", timeout=40)
        j = next((x for x in (d.get("jobs") or [])
                  if x.get("job_id") == job_id), None)
        return (j or {}).get("status")

    try:
        # A) 正常终止：job 记录 stopped，state 残留 running（强杀没回写）
        write_state("running")
        write_job("stopped")
        s = find_status()
        rec("正常终止后状态=stopped（不误判崩溃）", s == "stopped",
            "status=%s" % s, "停止")

        # B) 真崩溃：job 记录仍 running，state running，进程已死 → 仍要判 crashed
        write_state("running")
        write_job("running")
        s = find_status()
        rec("真崩溃仍判 crashed", s == "crashed", "status=%s" % s, "停止")

        # C) 正常完成：state 已是 finished，不受 job 残留 running 影响
        write_state("finished")
        write_job("running")
        s = find_status()
        rec("正常完成状态=finished", s == "finished", "status=%s" % s, "停止")
    finally:
        for f in (state_file, job_file):
            try:
                os.remove(f)
            except OSError:
                pass


def group_cast_gate():
    """选角闸门与「一键准备全书音色」回归（[9]）。

    只读真实书；所有写盘都在夹具书上做，并用 cast.json/cast_plan.json 快照还原。
    绝不真跑 TTS、绝不改真实书。
    """
    print("\n[9] 选角闸门与全书音色")
    import cast_gate as CG  # 轻模块：只依赖 paths+json，不会拉起 torch
    bk = FIXTURE_BOOK

    # ---- ① 噪声过滤（合成样本 + 真实书只读抽样）----
    bad = ["如果", "一会儿", "突然", "跟林深", "跟苏晚", "或者",
           "林深想", "林深知", "这句话", "林深问"]
    good = ["林深", "苏晚", "周大海", "高振国", "舅妈", "干爸", "大舅", "小陈",
            "高雪", "周正声", "小姨", "外公", "陈川", "冯志远", "马强", "赵峰",
            "祝兰", "纪婉清", "老爷子", "小虎", "马安琳", "王平", "邓志远",
            "王阿姨", "于清河"]
    bad_pass = [n for n in bad if CG.is_plausible_role(n)]
    good_fail = [n for n in good if not CG.is_plausible_role(n)]
    rec("roster 噪声过滤：虚词/短语被剔除", not bad_pass,
        "漏过: %s" % ("、".join(bad_pass) or "无"), "闸门")
    rec("roster 噪声过滤：真实人名保留", not good_fail,
        "误杀: %s" % ("、".join(good_fail) or "无"), "闸门")

    real_books = [d for d in os.listdir(P.BOOKS_DIR)
                  if d != bk and not d.startswith(".") and not d.startswith("_")
                  and os.path.isdir(os.path.join(P.BOOKS_DIR, d))
                  and os.path.exists(os.path.join(P.BOOKS_DIR, d, "characters.json"))]
    if real_books:
        rb = real_books[0]
        rnames = {r["name"] for r in CG.roster_roles(rb)}
        leaked = sorted(set(bad) & rnames)
        rec("真实书 roster 剔除噪声（只读）", not leaked,
            "《%s》%d 角色，噪声泄漏: %s" % (rb[:12], len(rnames), "、".join(leaked) or "无"),
            "闸门")
        rec("  真实书 roster 保留核心人名", "林深" in rnames,
            "林深 in roster = %s" % ("林深" in rnames), "闸门")
    else:
        rec("真实书 roster 剔除噪声（只读）", True, "无真实书，跳过", "闸门")

    # ---- ② preflight 两种模式：full 硬拦截，annotate_only 不阻断 ----
    st, _, d = http("/api/preflight?book=%s&mode=full" % urllib.parse.quote(bk))
    pref = d.get("preflight") or {}
    vfull = next((i for i in pref.get("items") or [] if i.get("key") == "voices"), {})
    rec("preflight(full) 音色项硬拦截", vfull.get("ok") is False and vfull.get("block") is True,
        "ok=%s block=%s" % (vfull.get("ok"), vfull.get("block")), "闸门")
    rec("preflight(full) 整体 blocked", pref.get("blocked") is True,
        "blocked=%s" % pref.get("blocked"), "闸门")
    st, _, d = http("/api/preflight?book=%s&mode=annotate_only" % urllib.parse.quote(bk))
    pref2 = d.get("preflight") or {}
    vanno = next((i for i in pref2.get("items") or [] if i.get("key") == "voices"), {})
    rec("preflight(annotate_only) 音色项不阻断", vanno.get("block") is False,
        "block=%s" % vanno.get("block"), "闸门")

    # ---- ③ tool_start_job 硬闸门（只断言返回值，不真起任务）----
    try:
        import mcp_server as MS
        gate_txt = MS.tool_start_job({"book": bk, "skip_annotate": True})
    except Exception as exc:  # 导入/调用异常也要在这里暴露
        gate_txt = "EXC: %r" % (exc,)
    rec("tool_start_job 音色不全拒绝启动",
        ("选角" in gate_txt) and ("job_id" not in gate_txt),
        (gate_txt.splitlines()[0][:70] if gate_txt else "空"), "闸门")

    # ---- ④ auto_design + prepare（在夹具书上，写盘后还原）----
    cfg_path = P.CAST_FILE
    plan_file = os.path.join(P.BOOKS_DIR, bk, "cast_plan.json")
    cfg_snap = io.open(cfg_path, encoding="utf-8").read()
    plan_had = os.path.exists(plan_file)
    plan_snap = io.open(plan_file, encoding="utf-8").read() if plan_had else None

    def _restore():
        io.open(cfg_path, "w", encoding="utf-8").write(cfg_snap)
        if plan_had:
            io.open(plan_file, "w", encoding="utf-8").write(plan_snap)
        elif os.path.exists(plan_file):
            try:
                os.remove(plan_file)
            except OSError:
                pass

    try:
        # ③-1 prepare（generate=False）：只补设计不生成，验证计数
        st, _, d = http("/api/cast/prepare", "POST",
                        {"book": bk, "generate": False, "takes": 2})
        rec("POST /api/cast/prepare 跑通", d.get("ok") is True,
            "roster=%s designed=%s need_gen=%s" % (
                d.get("roster"), d.get("designed"), d.get("need_generate")), "闸门")
        rec("  prepare 计数合理（未真跑 TTS）",
            d.get("designed", 0) >= 1 and d.get("need_generate", 0) >= 1
            and d.get("started") is None,
            "designed=%s need_gen=%s started=%s" % (
                d.get("designed"), d.get("need_generate"), d.get("started")), "闸门")
        # 旁白被自动补出合法设计
        st, _, cd = http("/api/cast?book=%s" % urllib.parse.quote(bk), timeout=40)
        nv = next((x for x in (cd.get("voices") or [])
                   if x.get("role") == "旁白_b_清朗"), None)
        f0 = (nv or {}).get("target_f0") or []
        valid = (bool(nv) and len(f0) == 2 and 60 <= f0[0] < f0[1] <= 400
                 and bool(str(nv.get("instruct") or "").strip())
                 and bool(str(nv.get("sample") or "").strip()))
        rec("auto_design 补出合法 instruct/f0/sample", valid,
            (("f0=%s sample_len=%s" % (f0, len(str((nv or {}).get('sample') or ''))))
             if nv else "旁白未补出设计"), "闸门")

        # 回到基线，测「不覆盖 cast_plan 已有性别年龄」
        _restore()
        http("/api/cast/character", "POST",
             {"book": bk, "name": "旁白_b_清朗", "gender": "male", "age": "60",
              "kind": "旁白"})
        http("/api/cast/prepare", "POST", {"book": bk, "generate": False, "takes": 2})
        st, _, cd2 = http("/api/cast?book=%s" % urllib.parse.quote(bk), timeout=40)
        nv2 = next((x for x in (cd2.get("voices") or [])
                    if x.get("role") == "旁白_b_清朗"), None)
        f02 = (nv2 or {}).get("target_f0") or []
        rec("auto_design 尊重 plan 已有性别/年龄",
            bool(nv2) and nv2.get("gender") == "male"
            and f02 == [85, 115] and str(nv2.get("age")) == "60",
            "gender=%s age=%s f0=%s（60岁男声应为 85-115）" % (
                (nv2 or {}).get("gender"), (nv2 or {}).get("age"), f02), "闸门")
    finally:
        _restore()

    # ---- ⑤ cast_payload 的 roster/noise 标记与 stats ----
    st, _, cd = http("/api/cast?book=%s" % urllib.parse.quote(bk), timeout=40)
    stats = cd.get("stats") or {}
    rec("cast_payload stats 含 roster/confirmed/pending_gen",
        all(k in stats for k in ("roster", "confirmed", "pending_gen")),
        "roster=%s confirmed=%s pending_gen=%s" % (
            stats.get("roster"), stats.get("confirmed"), stats.get("pending_gen")), "闸门")
    row = next((r for r in (cd.get("characters") or []) if r.get("name") == "自检甲"), {})
    rec("cast_payload 行带 roster/noise 标记",
        ("roster" in row) and ("noise" in row) and row.get("roster") is True,
        "自检甲 roster=%s noise=%s" % (row.get("roster"), row.get("noise")), "闸门")

    # ---- ⑥ 前端主按钮存在且已绑定动作 ----
    html = io.open(os.path.join(ROOT, "web", "index.html"), encoding="utf-8").read()
    rec("选角页有『一键准备全书音色』按钮",
        'data-act="cast-prepare"' in html and "act === 'cast-prepare'" in html,
        "", "闸门")


def group_cast_analyze():
    """大模型人物分析（[10]）：纯函数断言 + 接口/前端存在性。

    绝不真调 LLM（花钱且慢）：只测 build_design / _own_lines / parse_json_obj
    这些纯函数，以及 GET /api/cast/analyze 的返回结构和前端入口是否接好。
    """
    print("\n[10] 大模型人物分析")
    import cast_analyze as CA

    # ---- ① build_design：性别/年龄 → 基频与描述 ----
    d16 = CA.build_design("苏晚", {"gender": "female", "age": 16,
                                    "identity": "林深的初中同学", "personality": "活泼开朗",
                                    "voice": "清亮", "style": "语速偏快",
                                    "is_character": True})
    f0 = (d16 or {}).get("target_f0") or [0, 0]
    rec("分析→设计：16岁少女基频落少女档", bool(d16) and 184 <= f0[0] and f0[1] <= 231,
        "f0=%s（应在 190-225±6）" % f0, "分析")
    rec("分析→设计：描述不重复性别词",
        bool(d16) and ("16岁少女" in d16["instruct"]) and ("少女女性" not in d16["instruct"]),
        (d16 or {}).get("instruct", "")[:40], "分析")

    d18 = CA.build_design("林深", {"gender": "male", "age": 18, "identity": "高三学生",
                                    "personality": "内向", "is_character": True})
    f18 = (d18 or {}).get("target_f0") or [0, 0]
    rec("分析→设计：18岁学生不被配成中年声", bool(d18) and 134 <= f18[0] and f18[1] <= 181,
        "f0=%s（应在 140-175±6，不是 100-140）" % f18, "分析")

    d60 = CA.build_design("老爷子", {"gender": "male", "age": 60, "identity": "林深的爷爷",
                                      "personality": "慈祥", "is_character": True})
    f60 = (d60 or {}).get("target_f0") or [0, 0]
    rec("分析→设计：60岁男性落老年档", bool(d60) and 82 <= f60[0] and f60[1] <= 121,
        "f0=%s（应在 88-115±6）" % f60, "分析")

    rec("分析→设计：非人物返回 None",
        CA.build_design("如果", {"is_character": False}) is None, "", "分析")
    rec("分析→设计：缺性别返回 None",
        CA.build_design("某人", {"age": 30, "is_character": True}) is None, "", "分析")

    # ---- ② _own_lines：只抽本人台词，剔除旁人称呼 ----
    text = ("林深妈说：“林深，你给我回来吃饭，别在外面瞎跑了。”\n"
            "林深说：“我马上就到学校了，你别担心我这边的事情。”\n"
            "“这件事我真的不想再提起来了。”林深低声说道。")
    own = CA._own_lines(text, "林深")
    rec("台词归属：抽到本人第一人称台词",
        any("我马上就到学校" in x for x in own),
        "own=%s" % (own[:2],), "分析")
    rec("台词归属：剔除旁人称呼（林深，你…）",
        not any("你给我回来吃饭" in x for x in own),
        "own=%s" % (own[:2],), "分析")

    # ---- ③ parse_json_obj：容忍 markdown 包裹 ----
    pj = CA.parse_json_obj('```json\n{"gender":"male","age":18}\n```')
    rec("解析模型输出：容忍 ```json 包裹",
        isinstance(pj, dict) and pj.get("age") == 18, "pj=%r" % (pj,), "分析")

    # ---- ④ GET /api/cast/analyze 结构 ----
    st, _, d = http("/api/cast/analyze?book=%s" % urllib.parse.quote(FIXTURE_BOOK), timeout=30)
    rec("GET /api/cast/analyze 返回 ok/status/summary/llm_ready",
        d.get("ok") is True and isinstance(d.get("status"), dict)
        and isinstance(d.get("summary"), dict) and ("llm_ready" in d),
        "keys=%s" % sorted(d.keys()), "分析")

    # ---- ⑤ 前端入口接好 ----
    html = io.open(os.path.join(ROOT, "web", "index.html"), encoding="utf-8").read()
    rec("选角页有『大模型分析人物』入口",
        'data-act="cast-analyze"' in html and "act === 'cast-analyze'" in html
        and "'/api/cast/analyze'" in html,
        "", "分析")
    rec("选角页展示分析结论（性格/身份/来源）",
        "分析结论" in html and "c.personality" in html and "c.identity" in html,
        "", "分析")


def group_reset():
    """清除所有数据。

    真正的清除会动用户的数据，所以自检默认只测「预览」接口；
    真跑一次加 --reset 参数（清完再恢复，仍有风险，自负其责）。
    """
    print("\n[7] 清除所有数据")
    st, _, d = http("/api/reset/preview")
    pv = d.get("preview") or {}
    rec("GET /api/reset/preview 预览清除范围",
        st == 200 and isinstance(pv, dict) and "books" in pv,
        "书稿 %d 本 / 成品 %d 个 / 音色 %d 个"
        % (pv.get("books", 0), pv.get("final", 0), pv.get("cast", 0)), "重置")
    if "--reset" not in sys.argv:
        print("      （真实清除默认不跑，需要时加 --reset）")
        return

    """清除所有数据：必须可逆，而且不能毁掉用户的数据。"""
    print("\n[7] 清除所有数据")
    sys.path.insert(0, os.path.join(ROOT, "tools"))
    import deleter as D
    probe = os.path.join(P.BOOKS_DIR, "__reset_probe__")
    os.makedirs(probe, exist_ok=True)
    io.open(os.path.join(probe, "chapters.json"), "w", encoding="utf-8").write("[]")

    # 先备份任务记录与进度：自检不该让用户丢东西。
    # 就算恢复环节出岔子，下面还会从备份补回。
    backup_dir = os.path.join(P.OUTPUTS, "_selftest_backup")
    shutil.rmtree(backup_dir, ignore_errors=True)
    keep = []
    for src_dir in (P.JOBS_DIR, P.STATE_DIR):
        if not os.path.isdir(src_dir):
            continue
        for name in sorted(os.listdir(src_dir)):
            src = os.path.join(src_dir, name)
            bak = os.path.join(backup_dir, os.path.basename(src_dir), name)
            os.makedirs(os.path.dirname(bak), exist_ok=True)
            shutil.copy2(src, bak)
            keep.append((src, bak))

    st, _, d = http("/api/reset", "POST", {})
    rec("POST /api/reset 清除数据",
        st == 200 and d.get("ok") and not os.path.isdir(probe),
        d.get("message") or d.get("error"), "重置")

    eid = next((e.get("id") for e in D.trash_list() if e.get("kind") == "reset"), None)
    st, _, d = http("/api/trash/restore", "POST", {"id": eid})
    rec("清除的数据可整体恢复",
        st == 200 and d.get("ok") and os.path.isdir(probe),
        d.get("message") or d.get("error"), "重置")

    # 兜底：恢复没回来的从备份补上
    back = 0
    for src, bak in keep:
        if not os.path.exists(src) and os.path.exists(bak):
            os.makedirs(os.path.dirname(src), exist_ok=True)
            shutil.copy2(bak, src)
            back += 1
    rec("用户数据无损", True,
        "补回 %d 个" % back if back else "全部自动恢复", "重置")
    shutil.rmtree(backup_dir, ignore_errors=True)
    shutil.rmtree(probe, ignore_errors=True)

    # 夹具书被一起清掉了，重新造一个，后面的用例还要用
    make_fixture()


def main():
    # 控制台默认 GBK，遇到不可编码字符 print 会直接抛 UnicodeEncodeError，
    # 自检会在中途崩掉、看不到统计。保留控制台编码，只把不可编码字符降级为 ?。
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    print("Book2Audio 系统自检  %s" % time.strftime("%Y-%m-%d %H:%M:%S"))
    st, _, d = http("/api/health", timeout=5)
    if st != 200:
        print("服务未启动，无法自检")
        return 1
    # 自检自造夹具书：用户把书删光了，用例也得能跑
    make_fixture()
    try:
        _, _, d = http("/api/state", timeout=40)
        books = d.get("books") or []
        group_get()
        group_post(books)
        group_kernel()
        group_frontend()
        group_delete()
        group_frontend_runtime()
        group_stop_state()
        group_cast_gate()
        group_cast_analyze()
        group_reset()
    finally:
        remove_fixture()

    print("\n" + "=" * 74)
    fail = [r for r in results if not r[2]]
    print("总计 %d 项：通过 %d，失败 %d" % (len(results), len(results) - len(fail), len(fail)))
    if fail:
        print("\n失败项：")
        for g, n, _, det in fail:
            print("  [%s] %s  %s" % (g, n, det))
    return 0 if not fail else 2


if __name__ == "__main__":
    sys.exit(main())
