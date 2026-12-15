#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Book2Audio 本地 Web 服务。

设计原则：
1. **零依赖**：只用标准库，不开 docker，不装 flask。双击 bat 就能跑。
2. **数据整形在服务端**：前端拿到的结构就是渲染用的结构，不在浏览器里再算一遍，
   后续换成真后端（POST /jobs + SSE）时前端几乎不用改。
3. **复用 MCP 层的判定逻辑**：任务进度、进程存活、章节状态全部 import mcp_server，
   避免 Web 与 Agent 两套行为不一致——这是本项目最容易踩的坑。

启动：
    envs\\qwen3tts\\Scripts\\python.exe web\\server.py
    或直接双击「启动Web控制台.bat」
"""
import io
import json
import mimetypes
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
import zipfile
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, unquote, quote

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
TOOLS = os.path.join(ROOT, "tools")
sys.path.insert(0, TOOLS)
import paths as P

try:
    import mcp_server as M
    import llm_config
    import deleter as D
    import cast_gate as CG
    import cast_analyze as CA
    from run_book import build_tasks
except Exception as exc:  # pragma: no cover - 环境坏了要给出人能看懂的提示
    sys.stderr.write(
        "[FATAL] 无法导入 tools 下的内核模块：%r\n"
        "        请确认用的是项目自带的解释器：\n"
        "        envs\\qwen3tts\\Scripts\\python.exe web\\server.py\n" % (exc,))
    raise

BOOKS_DIR = P.BOOKS_DIR
STATE_DIR = P.STATE_DIR
FINAL_DIR = P.FINAL_DIR
CAST_FILE = P.CAST_FILE
LLM_CFG = P.LLM_FILE
VENV_DIR = os.path.join(ROOT, "envs", "qwen3tts")
HF_CLI = os.path.join(VENV_DIR, "Scripts", "hf.exe")
MODEL_ROOT = os.path.join(ROOT, "models", "Qwen3-TTS")

_CHAPTERS_CACHE = {}


def log(msg):
    sys.stderr.write("[web] %s\n" % msg)
    sys.stderr.flush()


def child_env():
    """子进程环境：强制 UTF-8 输出。

    Windows 下子进程 stdout 默认按本地代码页（GBK）写，父进程再按 utf-8 解码
    就会出现 U+FFFD 替换字符，报错信息全是乱码，等于失去可诊断性。
    """
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


# ------------------------------------------------------------------ 数据整形

def load_chapters(book):
    """按 mtime+size 缓存 chapters.json 的解析结果。

    旧朝风云 3MB 的正文每次请求都重新解析要 300ms 以上，轮询时会把服务拖死。
    """
    path = os.path.join(BOOKS_DIR, book, "chapters.json")
    st = os.stat(path)
    key = (st.st_mtime_ns, st.st_size)
    hit = _CHAPTERS_CACHE.get(book)
    if hit and hit[0] == key:
        return hit[1]
    data = M.load_json(path, []) or []
    _CHAPTERS_CACHE[book] = (key, data)
    return data


def strip_chapter_prefix(title, num):
    """把「第3章 林志远的悔恨」压成「林志远的悔恨」，前端自己加章号。"""
    t = re.sub(r"^\s*第\s*\d+\s*章\s*", "", (title or "").strip())
    return t or ("第 %d 章" % num)


def book_payload(name, tempo=None, alive=False):
    chapters = load_chapters(name)
    tasks = build_tasks(chapters)
    total = len(tasks)
    titles = {t["num"]: strip_chapter_prefix(t["title"], t["num"]) for t in tasks}

    state = M.load_json(os.path.join(STATE_DIR, "%s.json" % name), {}) or {}
    chs = state.get("chapters") or {}
    failures = state.get("failures") or {}

    done, synth, interrupted, failed, missing = [], [], [], {}, {}
    durations = []
    dur_map = {}
    for k, rec in chs.items():
        try:
            num = int(k)
        except (TypeError, ValueError):
            continue
        if not isinstance(rec, dict):
            continue
        status = rec.get("status")
        if status == "done":
            done.append(num)
            if isinstance(rec.get("duration"), (int, float)) and rec["duration"] > 0:
                durations.append(rec["duration"])
                dur_map[num] = round(rec["duration"], 1)
        elif status == "synthesizing":
            # state 里的 synthesizing 只在进程活着时可信。任务被 kill 或断电后，
            # 这一章会永远停在 synthesizing，界面上就成了「永久合成中」。
            # 没有活着的任务时按「中断」报，让用户知道要续跑而不是等。
            (synth if alive else interrupted).append(num)
        elif status in ("failed", "fatal"):
            detail = rec.get("error") or ""
            if not detail:
                f = failures.get(str(num)) or {}
                detail = f.get("kind") or "合成失败"
            failed[num] = str(detail)[:120]
        elif status == "needs_cast":
            f = failures.get(str(num)) or {}
            roles = f.get("missing_roles") or rec.get("missing_roles")
            if isinstance(roles, list) and roles:
                missing[num] = "缺少音色：" + "、".join(str(r) for r in roles[:4])
            else:
                missing[num] = "出场角色尚未分配音色"

    final_dir = os.path.join(FINAL_DIR, name)
    files = []
    if os.path.isdir(final_dir):
        for f in sorted(os.listdir(final_dir)):
            if not f.lower().endswith(".mp3"):
                continue
            m = re.match(r"chapter0*(\d+)", f, re.I)
            files.append({
                "name": f,
                "num": int(m.group(1)) if m else None,
                "size": os.path.getsize(os.path.join(final_dir, f)),
            })
    mp3 = len(files)

    cast = M.load_json(CAST_FILE, {}) or {}
    voice_count = len(cast.get("voices") or []) if isinstance(cast, dict) else 0

    # 这本书涉及哪些角色：解析出的人物 + 选角计划里登记的角色。
    # 音色库按书筛选要用——全局 cast.json 是三本书共用的，混在一起看不出谁是谁的。
    roles = []
    chars = M.load_json(os.path.join(BOOKS_DIR, name, "characters.json"), []) or []
    if isinstance(chars, list):
        for c in chars:
            r = (c.get("name") or "").strip() if isinstance(c, dict) else ""
            if r and r not in roles:
                roles.append(r)
    for r in (load_plan(name) or {}):
        if r and r not in roles:
            roles.append(r)

    # 真实章号可能是稀疏的（缺章），用最大值当网格宽度，前端按 num 定位
    span = max(titles) if titles else total

    return {
        "id": name,
        "total": total,
        "span": span,
        "done": sorted(done),
        "synth": sorted(synth),
        "interrupted": sorted(interrupted),
        "failed": {str(k): v for k, v in sorted(failed.items())},
        "cast": {str(k): v for k, v in sorted(missing.items())},
        "mp3": mp3,
        "files": files,
        "durations": {str(k): v for k, v in sorted(dur_map.items())},
        "voiceCount": voice_count,
        "roles": roles,
        "roleCount": len(roles),
        "tempo": tempo,
        "avgDur": round(sum(durations) / len(durations)) if durations else 0,
        "titles": {str(k): v for k, v in sorted(titles.items())},
        "updated": (state.get("run") or {}).get("finished") or "",
    }


def job_payload(job):
    p = M.job_progress(job)
    return {
        "job_id": p["job_id"],
        "book": p["book"],
        "status": p["status"],
        "alive": p["alive"],
        "reconstructed": bool(p.get("reconstructed")),
        "mode": p["mode"],
        "started": p["started"],
        "finished": p["finished"],
        "targets": p["targets_count"],
        "done": len(p["done"]),
        "failed": p["failed"],
        "current": p["current"],
        "segment": p["segment"],
        "worker": p["worker"],
        "log": os.path.relpath(p["log"], ROOT) if p.get("log") else "",
    }


def _selection_f0():
    """实测并择优的基频，比设计区间更能说明成品。

    selection.json 现在按书存（outputs/cast/<书名>/selection.json），
    旧结构（根目录一份）仍然认，这里合并。
    """
    out = {}

    def _merge(sel):
        if not isinstance(sel, dict):
            return
        for role, v in sel.items():
            if isinstance(v, dict) and role not in out:
                out[role] = v

    if os.path.isdir(CAST_OUT):
        for name in sorted(os.listdir(CAST_OUT)):
            p = os.path.join(CAST_OUT, name)
            if os.path.isdir(p):
                _merge(M.load_json(os.path.join(p, "selection.json"), {}) or {})
    _merge(M.load_json(os.path.join(CAST_OUT, "selection.json"), {}) or {})
    return out


def voices_payload(limit=54):
    cast = M.load_json(CAST_FILE, {}) or {}
    sel = _selection_f0()
    wavs = cast_wav_info()
    out = []
    for v in (cast.get("voices") or [])[:limit]:
        role = v.get("role")
        m = sel.get(role) or {}
        slot = (wavs or {}).get(role) or {}
        out.append({
            "role": role,
            "gender": v.get("gender"),
            "age": v.get("age"),
            "f0": v.get("target_f0") or [],
            "f0_measured": m.get("f0") if isinstance(m, dict) else None,
            "f0_ok": m.get("ok") if isinstance(m, dict) else None,
            "instruct": v.get("instruct") or "",
            "sample": v.get("sample") or "",
            # 每个角色在哪些书目录里有音色文件、文件多大、什么时候生成的。
            # 资源管理器里手动删掉文件后，前端刷新要立刻看得出「文件没了」。
            "files": slot.get("books") or {},
            "has_file": bool((slot.get("books") or {}) or slot.get("flat")),
        })
    return out


# ------------------------------------------------------------------ 配置

# DPAPI 实现只保留在 tools/llm_config.py —— 那是 annotate_llm、mcp_server、
# web/server 三个消费方共用的唯一入口，这里不再重复实现。
def dpapi_encrypt(text):
    return llm_config.dpapi_encrypt(text)


def dpapi_decrypt(token):
    return llm_config.dpapi_decrypt(token)


def persist_user_env(name, value):
    """把值写进用户环境变量（HKCU\\Environment）。

    不直接调 setx：命令行参数会短暂出现在进程列表里，等于把 Key 露给同机用户。
    写完广播 WM_SETTINGCHANGE，新开的终端才能读到。
    """
    if os.name != "nt":
        return False, "仅支持 Windows"
    try:
        import winreg
        handle = winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0,
                                winreg.KEY_SET_VALUE)
        try:
            winreg.SetValueEx(handle, name, 0, winreg.REG_SZ, value)
        finally:
            winreg.CloseKey(handle)
        try:
            import ctypes
            ctypes.windll.user32.SendMessageTimeoutW(
                0xFFFF, 0x001A, 0, "Environment", 0x0002, 3000,
                ctypes.byref(ctypes.c_ulong()))
        except Exception:
            pass
        os.environ[name] = value
        return True, "已写入用户环境变量"
    except Exception as exc:
        return False, str(exc)


def load_llm_cfg():
    return llm_config.read_config()


def save_llm_cfg(patch):
    """把设置页的改动合并回 data/llm.json。

    合并而不是覆盖：文件里还有 batching 之类的内核字段，直接重写会丢。
    api_key 传空字符串表示「保持不变」，要清空必须显式 clear_key。
    """
    cfg = load_llm_cfg()
    for key in ("base_url", "model"):
        if key in patch and patch[key] is not None:
            cfg[key] = str(patch[key]).strip()

    if "api_key" in patch:
        value = str(patch.get("api_key") or "").strip()
        if value:
            token = dpapi_encrypt(value)
            if token:
                cfg["api_key_dpapi"] = token
                cfg.pop("api_key", None)   # 顺手清掉可能残留的旧明文
            else:
                cfg["api_key"] = value     # DPAPI 不可用时只能明文
        elif patch.get("clear_key"):
            cfg.pop("api_key", None)
            cfg.pop("api_key_dpapi", None)

    batching = cfg.get("batching") if isinstance(cfg.get("batching"), dict) else {}
    if patch.get("batch") not in (None, ""):
        try:
            batching["size"] = int(patch["batch"])
        except (TypeError, ValueError):
            pass
    if patch.get("delay") not in (None, ""):
        try:
            batching["delay_seconds"] = float(patch["delay"])
        except (TypeError, ValueError):
            pass
    if batching:
        cfg["batching"] = batching

    os.makedirs(os.path.dirname(LLM_CFG), exist_ok=True)
    tmp = LLM_CFG + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, LLM_CFG)
    return cfg


def mask_key(key):
    if not key:
        return ""
    if len(key) <= 8:
        return "****"
    return key[:3] + "****" + key[-4:]


def effective_llm_key():
    """来源由 llm_config 统一决定：环境变量 > DPAPI 密文 > 旧版明文。

    Agent 侧 mcp_server 走的是同一个函数，所以「页面配好了 Agent 却说没 Key」
    这类分裂不会再出现。
    """
    return llm_config.get_api_key()


@contextmanager
def inject_llm_env():
    """启动子任务前把配置文件里的 key 注入进程环境。

    annotate_llm 现在自己会通过 llm_config 读 data/llm.json，所以这一步是双保险：
    万一将来某个子脚本仍然只认环境变量，也不会因为「文件里有 Key」而失败。

    注意 source 的取值是 file-dpapi / file-plain，不能写死等于 "file"——
    这里曾经因为条件不匹配而静默不注入。
    """
    key, source = effective_llm_key()
    old = os.environ.get("LLM_API_KEY")
    # 用同一个布尔变量控制「注入」和「还原」。这里踩过坑：注入条件写
    # startswith("file")、还原条件却写 == "file"，file-dpapi 只进不出，
    # 进程环境被永久污染，之后 key_source 一直显示 env。
    injected = bool(key and source.startswith("file"))
    if injected:
        os.environ["LLM_API_KEY"] = key
    try:
        yield source
    finally:
        if injected:
            if old is None:
                os.environ.pop("LLM_API_KEY", None)
            else:
                os.environ["LLM_API_KEY"] = old


def post_defaults():
    """后期的响度参数是内核常量，这里按源码读，避免 UI 显示的值与真实行为不符。"""
    out = {"target_i": -16.0, "target_tp": -1.5, "target_lra": 11.0}
    path = os.path.join(TOOLS, "postprocess_audio.py")
    try:
        text = open(path, encoding="utf-8").read()
        for name, key in (("TARGET_I", "target_i"), ("TARGET_TP", "target_tp"),
                          ("TARGET_LRA", "target_lra")):
            m = re.search(r"^%s\s*=\s*(-?\d+(?:\.\d+)?)" % name, text, re.M)
            if m:
                out[key] = float(m.group(1))
    except OSError:
        pass
    return out


def gpu_info():
    try:
        proc = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.used,memory.total,utilization.gpu",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5)
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        parts = [p.strip() for p in proc.stdout.strip().splitlines()[0].split(",")]
        return {
            "name": parts[0],
            "used_mb": int(float(parts[1])),
            "total_mb": int(float(parts[2])),
            "util": int(float(parts[3])),
        }
    except Exception:
        return None


def settings_payload():
    cfg = load_llm_cfg()
    key, source = effective_llm_key()
    batching = cfg.get("batching") if isinstance(cfg.get("batching"), dict) else {}
    env_override = bool((os.environ.get("LLM_API_KEY") or "").strip())

    disk = shutil.disk_usage(ROOT)
    return {
        "llm": {
            "base_url": cfg.get("base_url") or "",
            "model": cfg.get("model") or "",
            "batch": batching.get("size", 12),
            "delay": batching.get("delay_seconds", 3),
            "batching_note": batching.get("note", ""),
            "has_key": bool(key),
            "key_source": source,          # env / file-dpapi / file-plain / none
            "key_hint": mask_key(key),
            "key_storage": {
                "env": "环境变量",
                "file-dpapi": "DPAPI 加密文件",
                "file-plain": "明文文件（建议重新保存以加密）",
                "none": "未配置",
            }.get(source, source),
            "can_encrypt": os.name == "nt",
            "env_override": env_override,  # 环境变量在时，文件里的 key 不生效
            "cfg_path": os.path.relpath(LLM_CFG, ROOT),
        },
        "post": post_defaults(),
        "layout": layout_payload(),
        "system": {
            "root": ROOT,
            "engine": "Qwen3-TTS-12Hz-1.7B-VoiceDesign",
            "python": sys.version.split()[0],
            "executable": sys.executable,
            "disk_free_gb": round(disk.free / 1024 ** 3, 1),
            "disk_total_gb": round(disk.total / 1024 ** 3, 1),
            "gpu": gpu_info(),
            "llm_key_env": env_override,
        },
    }


def test_llm(base_url, api_key, model):
    """发一个最小请求验证连通性。只回一行文本，省 token 也省等待。"""
    body = {
        "model": model,
        "messages": [{"role": "user", "content": "ping，只需回复两个字符：正常"}],
        "temperature": 0,
        "max_tokens": 8,
        "stream": False,
    }
    req = urllib.request.Request(
        base_url.rstrip("/") + "/chat/completions",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + api_key})
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        ms = int((time.time() - t0) * 1000)
        reply = ""
        try:
            reply = data["choices"][0]["message"]["content"].strip()
        except (KeyError, IndexError, TypeError):
            reply = "(响应结构异常)"
        return {"ok": True, "ms": ms, "reply": reply[:60],
                "model": data.get("model") or model}
    except urllib.error.HTTPError as exc:
        try:
            detail = exc.read().decode("utf-8", "replace")[:200]
        except Exception:
            detail = str(exc)
        return {"ok": False, "ms": int((time.time() - t0) * 1000),
                "error": "HTTP %d" % exc.code, "detail": detail}
    except urllib.error.URLError as exc:
        return {"ok": False, "ms": int((time.time() - t0) * 1000),
                "error": "连接失败", "detail": str(getattr(exc, "reason", exc))[:200]}
    except Exception as exc:
        return {"ok": False, "ms": int((time.time() - t0) * 1000),
                "error": type(exc).__name__, "detail": str(exc)[:200]}


# ------------------------------------------------------------------ 模型权重

MODEL_SPECS = [
    {"name": "Qwen3-TTS-12Hz-1.7B-Base",
     "repo": "Qwen/Qwen3-TTS-12Hz-1.7B-Base",
     "size": 4541000000, "role": "音色克隆，主力引擎"},
    {"name": "Qwen3-TTS-12Hz-1.7B-VoiceDesign",
     "repo": "Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign",
     "size": 4520000000, "role": "用文字描述造新音色"},
    {"name": "Qwen3-TTS-12Hz-1.7B-CustomVoice",
     "repo": "Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice",
     "size": 4520000000, "role": "预置音色"},
]

_downloads = {}   # name -> {"thread","state","done","total","started","error","file"}

MS_API = "https://modelscope.cn/api/v1/models/{repo}/repo/files?Revision=master&Recursive=true"
MS_FILE = "https://modelscope.cn/models/{repo}/resolve/master/{path}"


def _ms_list_files(repo):
    """列模型仓库里的文件。只要 blob，跳过目录节点。"""
    req = urllib.request.Request(MS_API.format(repo=repo),
                                 headers={"User-Agent": "Book2Audio/1.0"})
    with urllib.request.urlopen(req, timeout=40) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    files = ((data.get("Data") or {}).get("Files")) or []
    out = []
    for f in files:
        if f.get("Type") != "blob":
            continue
        out.append({"path": f["Path"], "size": int(f.get("Size") or 0)})
    return out


def _ms_download(name, repo, target):
    """从 ModelScope 逐个文件拉取。

    不走 hf CLI 的原因：huggingface.co 国内直连不通，hf-mirror 又在限流（实测 429）。
    ModelScope 直链实测正常，且不需要额外安装 modelscope 包——只用它的 HTTP 接口。

    已存在且大小一致的文件直接跳过，所以中断后重新点「下载」会接着下。
    """
    state = _downloads[name]
    state.update(state="running", done=0, total=0, error=None, file="")
    try:
        files = _ms_list_files(repo)
        if not files:
            raise RuntimeError("仓库没有返回文件列表")
        total = sum(f["size"] for f in files) or 1
        state["total"] = total
        done = 0
        for f in files:
            dest = os.path.join(target, *f["path"].split("/"))
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            if os.path.isfile(dest) and os.path.getsize(dest) == f["size"]:
                done += f["size"]
                state.update(done=done, file=f["path"])
                continue

            state["file"] = f["path"]
            url = MS_FILE.format(repo=repo, path=quote(f["path"]))
            req = urllib.request.Request(url, headers={"User-Agent": "Book2Audio/1.0"})
            with urllib.request.urlopen(req, timeout=180) as resp, open(dest, "wb") as fh:
                while True:
                    chunk = resp.read(512 * 1024)
                    if not chunk:
                        break
                    fh.write(chunk)
                    done += len(chunk)
                    state["done"] = done
            got = os.path.getsize(dest)
            if f["size"] and got != f["size"]:
                raise RuntimeError("大小不符 %s：期望 %d 实际 %d" % (f["path"], f["size"], got))
            done = sum(
                os.path.getsize(os.path.join(target, *x["path"].split("/")))
                for x in files
                if os.path.isfile(os.path.join(target, *x["path"].split("/")))
            )
            state["done"] = done
        state.update(state="done", done=total)
        log("模型下载完成 %s" % name)
    except Exception as exc:
        state.update(state="error", error="%r" % (exc,))
        log("模型下载失败 %s：%r" % (name, exc))
    finally:
        state["file"] = ""


def dir_size(path, cap=12 * 1024 ** 3):
    """目录体积。模型目录只有一层、十来个文件，实测毫秒级，可以每次请求都算。"""
    total = 0
    try:
        for root, _dirs, files in os.walk(path):
            for f in files:
                try:
                    total += os.path.getsize(os.path.join(root, f))
                except OSError:
                    pass
                if total > cap:
                    return total
    except OSError:
        pass
    return total


def log_tail_short(path, lines=3):
    if not path or not os.path.isfile(path):
        return []
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - 4096))
            data = fh.read().decode("utf-8", "replace")
        return [ln.strip() for ln in data.splitlines() if ln.strip()][-lines:]
    except OSError:
        return []


def model_status():
    out = []
    for spec in MODEL_SPECS:
        path = os.path.join(MODEL_ROOT, spec["name"])
        exists = os.path.isdir(path)
        files = os.listdir(path) if exists else []
        has_cfg = "config.json" in files
        weights = [f for f in files if f.lower().endswith((".safetensors", ".bin"))]
        has_index = "model.safetensors.index.json" in files
        size = dir_size(path) if exists else 0
        dl = _downloads.get(spec["name"]) or {}
        state = dl.get("state") or "idle"
        running = state == "running"
        # 下载中优先用线程上报的字节数（含正在写的文件），比目录统计更贴近真实进度
        if running and dl.get("total"):
            seen, expect = dl.get("done") or 0, dl["total"]
        else:
            seen, expect = size, spec["size"]
        # 体积到 85% 且配置与权重都在，才认为可用——避免「下了一半就显示就绪」
        ready = bool(has_cfg and (weights or has_index) and size >= spec["size"] * 0.85)
        out.append({
            "name": spec["name"],
            "repo": spec["repo"],
            "role": spec["role"],
            "expect_bytes": expect,
            "bytes": seen,
            "percent": round(min(seen / expect * 100, 100), 1) if expect else 0.0,
            "path": os.path.relpath(path, ROOT),
            "exists": exists,
            "has_config": has_cfg,
            "has_weights": bool(weights or has_index),
            "ready": ready,
            "downloading": running,
            "state": state,
            "error": dl.get("error"),
            "current_file": dl.get("file") or "",
            "started": dl.get("started"),
        })
    return out


def start_model_download(name):
    spec = next((s for s in MODEL_SPECS if s["name"] == name), None)
    if not spec:
        return False, "未知模型：" + str(name)
    dl = _downloads.get(name) or {}
    if dl.get("state") == "running":
        return False, "该模型正在下载中"

    target = os.path.join(MODEL_ROOT, spec["name"])
    try:
        os.makedirs(target, exist_ok=True)
    except OSError as exc:
        return False, "无法创建目录：%r" % (exc,)

    # 先占位再起线程，避免连点两次按钮起两个下载
    _downloads[name] = {"state": "running", "done": 0, "total": 0, "error": None,
                        "file": "", "thread": None,
                        "started": time.strftime("%Y-%m-%d %H:%M:%S")}
    th = threading.Thread(target=_ms_download, args=(name, spec["repo"], target),
                          daemon=True)
    _downloads[name]["thread"] = th
    th.start()
    log("开始下载模型 %s（ModelScope）" % name)
    return True, name


def final_only_payload(known):
    out = []
    if not os.path.isdir(FINAL_DIR):
        return out
    for name in sorted(os.listdir(FINAL_DIR)):
        if name in known:
            continue
        d = os.path.join(FINAL_DIR, name)
        if not os.path.isdir(d):
            continue
        files = []
        for f in sorted(os.listdir(d)):
            if not f.lower().endswith(".mp3"):
                continue
            m = re.match(r"chapter0*(\d+)", f, re.I)
            files.append({"name": f, "num": int(m.group(1)) if m else None,
                          "size": os.path.getsize(os.path.join(d, f))})
        if not files:
            continue
        out.append({"id": name, "files": files, "orphan": True})
    return out


def _dir_stats(path):
    """目录里的文件数与总字节。"""
    n, total = 0, 0
    if not os.path.isdir(path):
        return 0, 0
    for base, _dirs, files in os.walk(path):
        for f in files:
            n += 1
            try:
                total += os.path.getsize(os.path.join(base, f))
            except OSError:
                pass
    return n, total


def layout_payload():
    """目录结构说明 + 实际占用。

    说明表来自 tools/paths.py —— 界面上的文字和代码里的路径同源，
    不会出现「文档说一个地方、代码放另一个地方」。
    """
    out = []
    for item in P.LAYOUT:
        rel = item["path"]
        base = rel.split("<")[0].rstrip("/\\")
        p = os.path.join(ROOT, base)
        files, size = _dir_stats(p)
        out.append({"path": rel, "kind": item["kind"], "desc": item["desc"],
                    "base": base, "files": files, "size": size,
                    "exists": os.path.isdir(p)})
    return out


def state_payload():
    # 语速只存在 job 记录里，state 没有这个字段；按书取最近一次实际用过的值。
    raw_jobs = M.recent_jobs(20)
    tempos = {}
    for j in raw_jobs:
        if j.get("tempo") and j.get("book") not in tempos:
            tempos[j["book"]] = j["tempo"]
    # 哪些书此刻真有一个活着的任务进程——决定 synthesizing 该显示「合成中」还是「已中断」
    alive_books = {j.get("book") for j in raw_jobs if j.get("pid") and M.pid_alive(j.get("pid"))}

    books = []
    # data/books 在开源仓库里是空的（正文有版权，被 .gitignore 排除），
    # 别人 clone 下来直接启动不能崩，所以这里必须容忍目录为空或不存在。
    names = sorted(os.listdir(BOOKS_DIR)) if os.path.isdir(BOOKS_DIR) else []
    for name in names:
        if not os.path.exists(os.path.join(BOOKS_DIR, name, "chapters.json")):
            continue
        try:
            books.append(book_payload(name, tempos.get(name), name in alive_books))
        except Exception as exc:
            log("跳过 %s：%r" % (name, exc))
    jobs = [job_payload(j) for j in M.recent_jobs(10)]
    return {
        "books": books,
        "jobs": jobs,
        "voices": voices_payload(),
        "finalOnly": final_only_payload({b["id"] for b in books}),
        "meta": {
            "root": ROOT,
            "engine": "Qwen3-TTS-12Hz-1.7B-VoiceDesign",
            "llm_key": bool(llm_config.get_api_key()[0]),
            "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "trash": len(D.trash_list()),
        },
    }


# ------------------------------------------------------------------ HTTP 层

def clean_log_lines(lines):
    """过滤日志里的噪音行。

    合成进程的 stdio 里混着 SoX / flash-attn 的启动警告，还有 cmd 代码页不匹配
    产生的替换字符（\\ufffd）。这些对定位问题没用，却会把真正有用的尾部几行
    挤出可视区，所以在服务端就清掉。
    """
    noise = (
        "SoX could not be found",
        "sox.sourceforge.net",
        "If you do not have SoX",
        "If you do (or think",
        "path variables",
        "Please install flash_attn",
    )
    out = []
    for ln in lines:
        s = ln.strip()
        if not s:
            continue
        if "\ufffd" in s:
            continue
        if any(n.lower() in s.lower() for n in noise):
            continue
        # 纯符号行（分隔线、进度条之类）
        if len(s) >= 6 and not re.search(r"[\w\u4e00-\u9fa5]", s):
            continue
        out.append(ln.rstrip())
    return out


# ------------------------------------------------------------------ 导入新书

_import_lock = threading.Lock()
_BAD_NAME_CHARS = re.compile(r"[^0-9A-Za-z\u4e00-\u9fa5_\-（）() ·]+")


def safe_book_name(name):
    """书名要当目录名用，必须挡掉 .. / \\ : 之类。"""
    name = _BAD_NAME_CHARS.sub("", (name or "").strip()).strip(". ")
    return name[:60]


def parse_multipart(body, boundary):
    """极简 multipart/form-data 解析。

    Python 3.13 移除了 cgi 模块，而项目不想为了一个上传引入 Web 框架。
    这里只需要「一个文件 + 少量文本字段」，按 boundary 切分足够可靠。
    """
    delim = b"--" + boundary
    parts = []
    for chunk in body.split(delim):
        if not chunk or chunk[:2] == b"--":
            continue
        if chunk.startswith(b"\r\n"):
            chunk = chunk[2:]
        head, sep, data = chunk.partition(b"\r\n\r\n")
        if not sep:
            continue
        if data.endswith(b"\r\n"):
            data = data[:-2]
        meta = head.decode("utf-8", "replace")
        m = re.search(r'name="([^"]*)"', meta)
        field = m.group(1) if m else ""
        fm = re.search(r'filename="([^"]*)"', meta)
        parts.append((field, fm.group(1) if fm else None, data))
    return parts


_WIN_RC_HINT = {
    2: "找不到文件（ERROR_FILE_NOT_FOUND）。",
    3: "找不到路径（ERROR_PATH_NOT_FOUND）。",
    5: "系统拒绝访问（ERROR_ACCESS_DENIED）。常见原因：杀毒软件拦截、文件被占用、"
       "解释器所在目录无执行权限。",
}


def _parse_failure(proc):
    """把 parse_novel 的失败整理成可诊断的报错。

    旧版只取 stderr/stdout 末 4 行，子进程在解释器层面就没起来时（两侧输出都为空）
    报错是「解析失败：」后面一片空白，排查必须临时插桩。这里把退出码、解释器路径、
    两侧输出和已知退出码的含义都带上，失败当下就能定位。
    """
    rc = proc.returncode
    err = (proc.stderr or "").strip()
    out = (proc.stdout or "").strip()
    lines = ["解析失败（退出码 %r，解释器 %s）" % (rc, sys.executable)]
    hint = _WIN_RC_HINT.get(rc)
    if hint:
        lines.append("提示：" + hint)
    if not err and not out:
        lines.append("子进程没有任何输出：解释器未正常启动，不是脚本逻辑问题。")
    if err:
        lines.append("stderr 末尾：")
        lines.extend(err.splitlines()[-6:])
    if out:
        lines.append("stdout 末尾：")
        lines.extend(out.splitlines()[-4:])
    msg = "\n".join(lines)
    log("导入解析失败：" + msg.replace("\n", " | "))
    return msg


def import_book(filename, payload, want_name=None):
    """把上传的书落盘，再调 parse_novel 分章。返回 (ok, message, info)。"""
    if not payload:
        return False, "文件是空的", None
    ext = os.path.splitext(filename or "")[1].lower()
    if ext not in (".epub", ".txt"):
        return False, "只支持 .epub / .txt（收到 %s）" % (ext or "未知扩展名"), None

    name = safe_book_name(want_name) or safe_book_name(os.path.splitext(filename)[0])
    if not name:
        return False, "书名不合法，换一个吧", None

    target = os.path.join(BOOKS_DIR, name)
    if os.path.isfile(os.path.join(target, "chapters.json")):
        return False, "《%s》已经存在，换个书名，或先删掉 data/books/%s" % (name, name), None

    if not _import_lock.acquire(blocking=False):
        return False, "已有导入任务在进行，请等它结束", None
    try:
        os.makedirs(target, exist_ok=True)
        src = os.path.join(target, "source" + ext)
        with open(src, "wb") as fh:
            fh.write(payload)

        proc = subprocess.run(
            [sys.executable, os.path.join(TOOLS, "parse_novel.py"),
             "--input", src, "--out", target],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=900, cwd=ROOT, env=child_env())
        if proc.returncode != 0:
            return False, _parse_failure(proc), None

        chapters = M.load_json(os.path.join(target, "chapters.json"), []) or []
        chars = M.load_json(os.path.join(target, "characters.json"), []) or []
        try:
            total = len(build_tasks(chapters))
        except Exception:
            total = len(chapters)
        log("导入《%s》：%d 章 / %d 个候选角色" % (name, total, len(chars)))
        return True, "导入成功", {
            "book": name, "chapters": total, "characters": len(chars),
            "lines": (proc.stdout or "").strip().splitlines()[:6],
        }
    except subprocess.TimeoutExpired:
        return False, "解析超时（超过 15 分钟），文件可能过大", None
    except Exception as exc:
        return False, "导入出错：%r" % (exc,), None
    finally:
        _import_lock.release()


def read_script(book, num):
    """读某章剧本，返回 (ok, 段落列表 或 错误信息)。

    剧本格式：角色|台词|情感|语速
    """
    name = safe_book_name(book)
    try:
        n = int(num)
    except (TypeError, ValueError):
        return False, "章号不合法"
    path = os.path.join(ROOT, "scripts", name, "chapter%03d.txt" % n)
    if not os.path.isfile(path):
        return False, "还没有这一章的剧本（未标注）"
    lines = []
    try:
        with open(path, encoding="utf-8") as fh:
            for raw in fh:
                raw = raw.rstrip("\n")
                if not raw.strip() or raw.startswith("#"):
                    # 旧剧本头部的 "# 格式：角色|台词…" 是元信息，不能当台词显示
                    continue
                parts = raw.split("|")
                lines.append({
                    "role": parts[0] if parts else "",
                    "text": parts[1] if len(parts) > 1 else raw,
                    "emotion": parts[2] if len(parts) > 2 else "",
                    "rate": parts[3] if len(parts) > 3 else "",
                })
    except OSError as exc:
        return False, "读取失败：%r" % (exc,)
    return True, lines


# ------------------------------------------------------------------ 选角与音色
#
# 三个数据源，各管一件事，不要混：
#   data/books/<书>/characters.json  解析产物（提及次数），重新解析会被覆盖 → 只读
#   data/books/<书>/cast_plan.json   人工确认结果（性别/年龄/身份）→ 本模块新建
#   data/cast.json                   音色设计规格（instruct + target_f0）→ 三本书共用
#   outputs/cast/<角色>.wav          合成时真正用的参考音色

CAST_OUT = P.CAST_OUT

_cast_build = {"proc": None, "started": None, "log": None, "roles": [], "takes": 0, "ok": None}

# 角色大模型分析（读全书正文→判性别/年龄/身份/性格/音色）的进行态。
# 分析是纯 LLM 调用、不吃 GPU，放在后台线程里跑，网页轮询进度。
# 规则（cast_gate.roster_roles）只做初筛——圈定出场角色、剔 NER 噪声；
# 真正的「音色贴人物」由这里的分析结果驱动，无 LLM Key 时才退回规则兜底。
_cast_analyze = {"running": False, "book": "", "total": 0, "done": 0,
                 "current": "", "started": None, "model": "", "ok": 0,
                 "errors": {}, "finished": None}


def cast_analyze_status():
    return dict(_cast_analyze)


def _llm_ready():
    """有没有可用的大模型配置（给前端判断能不能点「分析」）。"""
    try:
        got = llm_config.get_api_key()
        key = got[0] if isinstance(got, (tuple, list)) else got
    except Exception:
        key = ""
    return bool(key and llm_config.get_base_url() and llm_config.get_model())


def _invalidate_wav(book, role):
    """设计被改写后，旧 wav 已不代表新设计：挪到 .stale/ 留档并删掉 selection 条目。

    这样闸门会把它算作「待生成」，逼一次重新生成，避免用户把旧音频当成新设计确认掉。
    """
    name = safe_book_name(book)
    try:
        p = cast_wav_path(role, name)
        if p and os.path.isfile(p):
            stale_dir = os.path.join(CAST_OUT, name, ".stale")
            os.makedirs(stale_dir, exist_ok=True)
            dst = os.path.join(stale_dir, "%s_%s.wav"
                               % (role, time.strftime("%Y%m%d_%H%M%S")))
            try:
                os.replace(p, dst)
            except OSError:
                import shutil
                shutil.move(p, dst)
            log("设计已重写，旧音色移到 .stale：%s" % role)
        for sp in (os.path.join(CAST_OUT, name, "selection.json"),
                   os.path.join(CAST_OUT, "selection.json")):
            if os.path.isfile(sp):
                sel = M.load_json(sp, {}) or {}
                if isinstance(sel, dict) and role in sel:
                    sel.pop(role, None)
                    tmp = sp + ".tmp"
                    with open(tmp, "w", encoding="utf-8") as fh:
                        json.dump(sel, fh, ensure_ascii=False, indent=1)
                    os.replace(tmp, sp)
    except Exception as exc:      # noqa: BLE001
        log("失效旧音色失败 %s：%r" % (role, exc))


def apply_analysis_role(book, role):
    """把某个角色的分析结论落成音色设计：写 cast.json 设计 + 写 plan 元信息。

    分析重设了设计 → 旧 wav 就算有也已过时，故 voice_ok 置 False，逼一次重新生成+确认。
    """
    name = safe_book_name(book)
    data = CA.load_analysis(name)
    rec = (data.get("roles") or {}).get(role) or {}
    res = rec.get("result")
    des = CA.build_design(role, res, book=name)
    if not des:
        return False, "没有可用的分析结论"
    ok, info = upsert_voice(role, {
        "gender": des["gender"], "age": des["age"],
        "instruct": des["instruct"], "sample": des["sample"],
        "target_f0": des["target_f0"],
    })
    if not ok:
        return False, info
    plan = load_plan(name)
    e = plan.get(role)
    if not isinstance(e, dict):
        e = {}
    e.update({"gender": des["gender"], "age": des["age"],
              "personality": des.get("personality") or "",
              "identity": des.get("identity") or "",
              "analysis_source": "llm",
              "analysis_model": rec.get("model") or "",
              "voice_ok": False})
    plan[role] = e
    save_plan(name, plan)
    # 设计已换，旧音频作废：挪走并清 selection，让闸门判「待生成」
    _invalidate_wav(name, role)
    return True, des


def _run_cast_analyze(book, roles, force):
    name = safe_book_name(book)

    def prog(evt):
        _cast_analyze["done"] = evt.get("done", _cast_analyze.get("done", 0))
        _cast_analyze["total"] = evt.get("total", _cast_analyze.get("total", 0))
        _cast_analyze["current"] = evt.get("role", "")
        role = evt.get("role")
        if evt.get("error"):
            _cast_analyze["errors"][role] = evt["error"]
        if evt.get("phase") in ("done", "cached") and not evt.get("error"):
            _cast_analyze["ok"] = _cast_analyze.get("ok", 0) + 1
            try:
                apply_analysis_role(name, role)
            except Exception as exc:      # noqa: BLE001
                log("分析结果落库失败 %s：%r" % (role, exc))

    try:
        ok, info = CA.analyze_book(name, roles=roles, force=force, on_progress=prog)
        if not ok:
            _cast_analyze["errors"]["_fatal"] = info
    except Exception as exc:              # noqa: BLE001
        _cast_analyze["errors"]["_fatal"] = repr(exc)
    finally:
        _cast_analyze["running"] = False
        _cast_analyze["current"] = ""
        _cast_analyze["finished"] = time.strftime("%Y-%m-%d %H:%M:%S")


def start_cast_analyze(book, roles=None, force=False):
    """启动全书角色的大模型分析（后台线程）。返回 (ok, status|err)。"""
    name = safe_book_name(book or "")
    if not name or not os.path.exists(os.path.join(BOOKS_DIR, name, "chapters.json")):
        return False, "找不到《%s》" % (name or book)
    if _cast_analyze.get("running"):
        return False, "已有分析任务在进行，等它结束"
    if not _llm_ready():
        return False, "未配置大模型（设置页的 base_url / model / Key），无法分析人物性格"
    if roles is None:
        roles = [r["name"] for r in roster_roles(name)]
    _cast_analyze.update({"running": True, "book": name, "total": len(roles),
                          "done": 0, "current": "", "ok": 0, "errors": {},
                          "started": time.strftime("%Y-%m-%d %H:%M:%S"),
                          "finished": None,
                          "model": llm_config.get_model()})
    th = threading.Thread(target=_run_cast_analyze, args=(name, roles, force),
                          daemon=True)
    th.start()
    log("开始大模型分析《%s》%d 个角色 model=%s"
        % (name, len(roles), _cast_analyze["model"]))
    return True, dict(_cast_analyze)



def plan_path(book):
    return os.path.join(BOOKS_DIR, safe_book_name(book), "cast_plan.json")


def load_plan(book):
    d = M.load_json(plan_path(book), {}) or {}
    return d if isinstance(d, dict) else {}


def save_plan(book, plan):
    p = plan_path(book)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(plan, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, p)


def load_cast():
    d = M.load_json(CAST_FILE, {}) or {}
    if not isinstance(d, dict):
        d = {}
    d.setdefault("voices", [])
    return d


def save_cast(cfg):
    tmp = CAST_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, CAST_FILE)


def cast_wav_info():
    """角色 → 参考音色状态，按书分组。

    目录结构：outputs/cast/<书名>/<角色>.wav，每本书一份、互不影响。
    同一角色在多本书里都会各存一份，删哪本书的不影响另一本——
    资源管理器里按书管理，比 50 多个 wav 挤在一个目录里清楚得多。

    selection.json 也按书存（<书名>/selection.json），里面是实测并择优的基频。
    旧结构（outputs/cast/<角色>.wav、outputs/cast/selection.json）仍然认，
    存量迁移前的文件不会突然「消失」。

    返回 {角色: {"books": {书名: {size, mtime, f0, ok}}, "flat": {...}}}
    """
    out = {}

    def _add(role, book, path):
        try:
            st = os.stat(path)
        except OSError:
            return
        slot = out.setdefault(role, {"books": {}, "flat": {}})
        rec = {
            "size": st.st_size,
            "mtime": time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime)),
        }
        slot["books"][book] = rec

    if os.path.isdir(CAST_OUT):
        for name in sorted(os.listdir(CAST_OUT)):
            p = os.path.join(CAST_OUT, name)
            if os.path.isdir(p):
                if name.startswith("."):
                    # .gitkeep 之类的目录：里面放的是被 gitignore 的历史文件，不是书
                    continue
                book = name
                sel = M.load_json(os.path.join(p, "selection.json"), {}) or {}
                for f in sorted(os.listdir(p)):
                    if not f.lower().endswith(".wav"):
                        continue
                    role = os.path.splitext(f)[0]
                    _add(role, book, os.path.join(p, f))
                    s = sel.get(role)
                    if isinstance(s, dict):
                        out[role]["books"][book]["f0"] = s.get("f0")
                        out[role]["books"][book]["ok"] = s.get("ok")
            elif name.lower().endswith(".wav"):
                # 旧结构：outputs/cast/<角色>.wav
                role = os.path.splitext(name)[0]
                _add(role, "", p)
    sel = M.load_json(os.path.join(CAST_OUT, "selection.json"), {}) or {}
    for role, v in sel.items():
        if role in out and isinstance(v, dict):
            out[role]["flat"]["f0"] = v.get("f0")
            out[role]["flat"]["ok"] = v.get("ok")
    return out


def wav_of(wavs, role, book=""):
    """取某本书里某角色的音色状态。

    先看这本书自己的目录；没有就退回旧结构和其他书——
    存量文件还没迁移、或这个角色是跨书共用时，合成不能因此断掉。
    """
    slot = (wavs or {}).get(role) or {}
    books = slot.get("books") or {}
    if book and book in books:
        return books[book]
    if slot.get("flat"):
        return slot["flat"]
    for b in sorted(books):
        if books[b].get("size"):
            return books[b]
    return {}


def cast_wav_path(role, book=""):
    """参考音色文件的实际路径。试听和合成都要用同一套查找规则。"""
    for cand in ([os.path.join(CAST_OUT, book, role + ".wav")] if book else []) + \
                 [os.path.join(CAST_OUT, role + ".wav"),
                  os.path.join(P.ARCHIVE_DIR, "cast_flat", role + ".wav")]:
        if cand and os.path.isfile(cand):
            return cand
    if os.path.isdir(CAST_OUT) and book:
        for name in sorted(os.listdir(CAST_OUT)):
            if name.startswith("."):
                continue
            p = os.path.join(CAST_OUT, name, role + ".wav")
            if os.path.isfile(p):
                return p
    return os.path.join(CAST_OUT, book, role + ".wav") if book \
        else os.path.join(CAST_OUT, role + ".wav")


def script_role_counts(book):
    """从已标注剧本统计每个角色真实出场的段数——比 characters.json 的提及次数更可信。

    只认 `chapterNNN.txt`（流水线产物）。目录里还躺着早期的 `chapter01.txt`
    和 `auto_chapterNN.txt`，它们带 `# 格式：角色|台词…` 这类注释头，
    混进来会把注释当角色算出一条「# 格式：角色」的假人物。
    """
    d = os.path.join(ROOT, "scripts", safe_book_name(book))
    counts = {}
    if not os.path.isdir(d):
        return counts
    for name in os.listdir(d):
        if not re.fullmatch(r"chapter\d{3}\.txt", name):
            continue
        try:
            with open(os.path.join(d, name), encoding="utf-8") as fh:
                for raw in fh:
                    if raw.startswith("#") or not raw.strip():
                        continue
                    role = raw.split("|", 1)[0].strip()
                    if role:
                        counts[role] = counts.get(role, 0) + 1
        except OSError:
            continue
    return counts


def roster_roles(book):
    """本书真正需要音色的角色（含旁白变体）——统一判定委托给 tools/cast_gate.py。

    之所以委托：Web 的 preflight / cast_payload 与 MCP 的 tool_start_job 必须用
    同一份「谁需要音色」的判定，否则两边会分裂。cast_gate 只依赖 paths+json。
    """
    return CG.roster_roles(safe_book_name(book))


def _first_line_of(book, role):
    return CG.first_line_of(book, role)


def auto_design_role(book, role, plan_entry=None):
    """给缺设计（data/cast.json 里没有）的角色自动补 instruct/target_f0/sample。

    性别/年龄优先级：cast_plan 已有值 > 亲属称谓词表 > 名字用字 > adult/male 兜底。
    绝不覆盖已有设计。返回 (ok, entry_or_err)。
    """
    role = (role or "").strip()
    if not role:
        return False, "角色名为空"
    cfg = load_cast()
    have = {v.get("role"): v for v in cfg.get("voices", []) if isinstance(v, dict)}
    if role in have:
        # 已经有设计：不动它（人工调过的描述可能更贴角色）
        return True, have[role]

    # 优先用大模型分析结论（读原文台词得出的性别/年龄/性格/音色）——规则只兜底
    try:
        rec = (CA.load_analysis(safe_book_name(book)).get("roles") or {}).get(role) or {}
        des = CA.build_design(role, rec.get("result"), book=safe_book_name(book))
        if des:
            ok, info = upsert_voice(role, {
                "gender": des["gender"], "age": des["age"],
                "instruct": des["instruct"], "sample": des["sample"],
                "target_f0": des["target_f0"],
            })
            return ok, info
    except Exception as exc:      # noqa: BLE001
        log("auto_design 用分析结果失败 %s：%r，回退规则" % (role, exc))

    ident = CG.infer_identity(role, plan_entry or {},
                              narrator=(role == CG.NARRATOR_VARIANT))
    lo, hi = CG.f0_range(ident["gender"], ident["age_cat"])
    instruct = CG.build_instruct(ident["gender"], ident["age_cat"],
                                 ident.get("kind", ""), role)
    if role == CG.NARRATOR_VARIANT or ident.get("kind") == "旁白":
        sample = CG.narrator_text()
    else:
        sample = _first_line_of(book, role) or "这件事，我得先想想。"
    ok, info = upsert_voice(role, {
        "gender": ident["gender"],
        "age": ident["age_num"],
        "instruct": instruct,
        "sample": sample,
        "target_f0": [lo, hi],
    })
    return ok, info


def prepare_book_cast(book, generate=True, takes=4):
    """一键准备全书音色：补 plan 条目 + 补 cast.json 设计 (+ 触发 build 子进程)。

    只负责「补设计 + 起 build」，**不等待合成完成**。返回 (ok, payload|err)。
    """
    name = safe_book_name(book)
    if not os.path.exists(os.path.join(BOOKS_DIR, name, "chapters.json")):
        return False, "找不到《%s》" % name
    roster = roster_roles(name)
    plan = load_plan(name)
    changed = False

    # ① 补 plan 条目 + 补设计
    for r in roster:
        role = r["name"]
        entry = plan.get(role)
        if not isinstance(entry, dict):
            entry = {}
            plan[role] = entry
            changed = True
        # 只补缺的性别/年龄/身份，人工填过的不动
        need_ident = (not entry.get("gender")) or (entry.get("age") in (None, ""))
        if need_ident:
            ident = CG.infer_identity(role, entry,
                                      narrator=(role == CG.NARRATOR_VARIANT))
            if not entry.get("gender"):
                entry["gender"] = ident["gender"]
                if ident["gender_guess"]:
                    entry["gender_guess"] = True
            if entry.get("age") in (None, ""):
                entry["age"] = ident["age_num"]
            if not entry.get("kind") and ident.get("kind"):
                entry["kind"] = ident["kind"]
            changed = True
        if "voice_ok" not in entry:
            entry["voice_ok"] = False
            changed = True
    if changed:
        save_plan(name, plan)

    designed = 0
    for r in roster:
        role = r["name"]
        cfg = load_cast()
        if role not in {v.get("role") for v in cfg.get("voices", [])
                        if isinstance(v, dict)}:
            ok, _info = auto_design_role(name, role, plan.get(role) or {})
            if ok:
                designed += 1

    # ② 重新算「有设计但缺 wav」的角色（按书隔离，用 cast_gate 的 roster 重算）
    roster2 = CG.roster_roles(name)
    need_generate = [r["name"] for r in roster2 if r.get("in_cast") and not r.get("has_wav")]

    started = None
    message = "已补设计 %d 个，待生成 %d 个" % (designed, len(need_generate))
    if generate and need_generate:
        ok, info = start_cast_build(need_generate, takes=takes, book=name)
        if ok:
            started = info
            message = "已补设计 %d 个，开始生成 %d 个角色的音色" % (
                designed, len(need_generate))
        else:
            message = "已补设计 %d 个；音色生成未启动：%s" % (designed, info)
    elif not need_generate:
        message = "已补设计 %d 个，音色已齐全，无需生成" % designed

    return True, {
        "ok": True,
        "book": name,
        "roster": len(roster),
        "designed": designed,
        "need_generate": len(need_generate),
        "started": started,
        "message": message,
    }


def cast_payload(book):
    name = safe_book_name(book)
    chars = M.load_json(os.path.join(BOOKS_DIR, name, "characters.json"), []) or []
    if not isinstance(chars, list):
        chars = []
    plan = load_plan(name)
    cfg = load_cast()
    voices = {v.get("role"): v for v in cfg["voices"] if isinstance(v, dict)}
    wavs = cast_wav_info()
    spoken = script_role_counts(name)
    # roster = 本书真正需要音色的角色（含旁白变体），与闸门判定同源
    roster_list = CG.roster_roles(name)
    roster_map = {r["name"]: r for r in roster_list}
    roster_set = set(roster_map)

    rows = []
    for c in chars:
        if not isinstance(c, dict):
            continue
        role = (c.get("name") or "").strip()
        if not role:
            continue
        p = plan.get(role) or {}
        v = voices.get(role)
        w = wav_of(wavs, role, name)
        rows.append({
            "name": role,
            "mention": c.get("mention") or 0,
            "speech": c.get("speech") or 0,
            "chapters": c.get("chapters") or 0,
            "lines": spoken.get(role, 0),
            "gender": p.get("gender") or (v or {}).get("gender") or "",
            "age": p.get("age") or (v or {}).get("age") or "",
            "kind": p.get("kind") or "",
            "note": p.get("note") or "",
            "confirmed": role in plan,
            "voice_ok": bool(p.get("voice_ok")) if isinstance(p, dict) else False,
            "in_cast": bool(v),
            "has_wav": bool(w),
            "wav_size": w.get("size") or 0,
            "wav_mtime": w.get("mtime") or "",
            "f0": w.get("f0"),
            "f0_ok": w.get("ok"),
        })
    # 剧本里出现、但 characters.json 没收录的角色也要露出来，否则会「缺音色却找不到人」
    known = {r["name"] for r in rows}
    for role, n in spoken.items():
        if role not in known and role not in ("旁白",):
            v = voices.get(role)
            w = wav_of(wavs, role, name)
            rows.append({
                "name": role, "mention": 0, "speech": 0, "chapters": 0, "lines": n,
                "gender": (v or {}).get("gender") or "", "age": (v or {}).get("age") or "",
                "kind": "", "note": "", "confirmed": role in plan,
                "voice_ok": bool((plan.get(role) or {}).get("voice_ok")) if isinstance(plan.get(role), dict) else False,
                "in_cast": bool(v), "has_wav": bool(w), "wav_size": w.get("size") or 0,
                "wav_mtime": w.get("mtime") or "", "f0": w.get("f0"), "f0_ok": w.get("ok"),
            })
    # 人工新增的人物只在 cast_plan.json 里，既不在解析结果也不在剧本中。
    # 不补这一段的话，用户手工加的角色保存后会从列表里消失。
    known = {r["name"] for r in rows}
    for role, p in plan.items():
        if role in known or not isinstance(p, dict):
            continue
        v = voices.get(role)
        w = wav_of(wavs, role, name)
        rows.append({
            "name": role, "mention": 0, "speech": 0, "chapters": 0,
            "lines": spoken.get(role, 0),
            "gender": p.get("gender") or (v or {}).get("gender") or "",
            "age": p.get("age") or (v or {}).get("age") or "",
            "kind": p.get("kind") or "", "note": p.get("note") or "",
            "confirmed": True, "voice_ok": bool(p.get("voice_ok")),
            "in_cast": bool(v), "has_wav": bool(w),
            "wav_size": w.get("size") or 0, "wav_mtime": w.get("mtime") or "",
            "f0": w.get("f0"), "f0_ok": w.get("ok"),
        })
    # 旁白：合成一定用「旁白_b_清朗」变体，把它也作为一行露出来，方便用户试听确认。
    known = {r["name"] for r in rows}
    narr = roster_map.get(CG.NARRATOR_VARIANT)
    if narr and CG.NARRATOR_VARIANT not in known:
        rows.append({
            "name": CG.NARRATOR_VARIANT, "mention": 0, "speech": 0, "chapters": 0,
            "lines": spoken.get(CG.NARRATOR_ROLE, 0),
            "gender": narr.get("gender") or "",
            "age": narr.get("age") if narr.get("age") not in (None, "") else "",
            "kind": "旁白", "note": "",
            "confirmed": bool(narr.get("confirmed")),
            "voice_ok": bool(narr.get("voice_ok")),
            "in_cast": bool(narr.get("in_cast")),
            "has_wav": bool(narr.get("has_wav")),
            "wav_size": narr.get("wav_size") or 0, "wav_mtime": "",
            "f0": narr.get("f0"), "f0_ok": narr.get("f0_ok"),
            "gender_guess": False,
        })

    # 统一标记：roster（是否真正需要音色）/ noise（NER 噪声，默认折叠）/ 推测性别
    for r in rows:
        p = plan.get(r["name"]) if isinstance(plan, dict) else None
        r["roster"] = r["name"] in roster_set
        # 旁白变体名（旁白_b_清朗）不是 NER 噪声，别把它标成噪声折叠掉
        r["noise"] = (r["name"] != CG.NARRATOR_VARIANT
                      and not CG.is_plausible_role(r["name"]))
        r["gender_guess"] = bool(p.get("gender_guess")) if isinstance(p, dict) else \
            bool(r.get("gender_guess"))
        # roster 行以 cast_gate（按书隔离）为准，保证与闸门、stats 完全一致
        if r["name"] in roster_map:
            rr = roster_map[r["name"]]
            r["has_wav"] = bool(rr.get("has_wav"))
            r["wav_size"] = rr.get("wav_size") or 0
            r["f0"] = rr.get("f0")
            r["f0_ok"] = rr.get("f0_ok")
            r["in_cast"] = bool(rr.get("in_cast"))
            r["voice_ok"] = bool(rr.get("voice_ok"))

    # 大模型分析结论（性格/身份/来源），用于表格与详情展示
    an = CA.load_analysis(name)
    an_roles = an.get("roles") or {}
    for r in rows:
        rec = an_roles.get(r["name"]) or {}
        res = rec.get("result") or {}
        p = plan.get(r["name"]) if isinstance(plan, dict) else None
        r["personality"] = (res.get("personality") if isinstance(res, dict) else "") or \
            (p.get("personality") if isinstance(p, dict) else "") or ""
        r["identity"] = (res.get("identity") if isinstance(res, dict) else "") or \
            (p.get("identity") if isinstance(p, dict) else "") or ""
        r["analyzed"] = bool(isinstance(res, dict) and res)
        r["analysis_source"] = "llm" if r["analyzed"] else ("rule" if r["in_cast"] else "")
        r["analysis_model"] = rec.get("model") or \
            (p.get("analysis_model") if isinstance(p, dict) else "") or ""

    rows.sort(key=lambda r: (-r["lines"], -max(r["speech"], 0), -r["mention"]))
    # 旁白固定音色、不参与大模型分析，分母要排除它，否则「已分析」永远差一个
    analyze_roles = [r for r in roster_list
                     if r["name"] not in (CG.NARRATOR_ROLE, CG.NARRATOR_VARIANT)]
    analyzed_n = sum(1 for r in analyze_roles
                     if (an_roles.get(r["name"]) or {}).get("result"))
    return {
        "book": name,
        "characters": rows,
        "voices": [v for v in cfg["voices"] if isinstance(v, dict)],
        "stats": {
            "total": len(rows),
            "spoke": sum(1 for r in rows if r["lines"] > 0),
            "with_voice": sum(1 for r in rows if r["has_wav"]),
            "missing": sum(1 for r in rows if r["lines"] > 0 and not r["has_wav"]),
            # 选角页顶部三项：出场 N / 已确认 M / 待生成 W
            "roster": len(roster_list),
            "confirmed": sum(1 for r in roster_list if r.get("voice_ok")),
            "pending_gen": sum(1 for r in roster_list if not r.get("has_wav")),
            # 大模型分析：已分析 / 共需分析，以及是否具备分析能力
            "analyzed": analyzed_n,
            "llm_ready": _llm_ready(),
        },
        "analysis": {"model": an.get("model") or "",
                     "analyzed": analyzed_n, "total": len(analyze_roles),
                     "running": bool(_cast_analyze.get("running")
                                     and _cast_analyze.get("book") == name)},
        "cast_dir": os.path.relpath(CAST_OUT, ROOT),
    }


def upsert_voice(role, patch):
    """把一次音色设计写进 data/cast.json。没有就追加，有就更新。"""
    cfg = load_cast()
    role = (role or "").strip()
    if not role:
        return False, "角色名为空"
    entry = None
    for v in cfg["voices"]:
        if isinstance(v, dict) and v.get("role") == role:
            entry = v
            break
    if entry is None:
        entry = {"role": role}
        cfg["voices"].append(entry)
    for k in ("gender", "age", "instruct", "sample"):
        if k in patch and patch[k] not in (None, ""):
            entry[k] = patch[k] if k != "age" else int(patch[k])
    if patch.get("target_f0"):
        try:
            lo, hi = patch["target_f0"]
            lo, hi = int(lo), int(hi)
            if lo > hi:
                lo, hi = hi, lo
            if not (60 <= lo <= 400 and 60 <= hi <= 400):
                return False, "基频区间要在 60–400 Hz 之间"
            entry["target_f0"] = [lo, hi]
        except (TypeError, ValueError):
            return False, "target_f0 必须是 [低, 高]"
    for k in ("instruct", "sample", "target_f0"):
        if k not in entry:
            return False, "缺少 %s，无法生成音色" % k
    save_cast(cfg)
    return True, entry


def cast_build_status():
    proc = _cast_build.get("proc")
    running = bool(proc and proc.poll() is None)
    log_path = _cast_build.get("log")
    lines = M.log_tail(log_path, 80) if log_path else []
    # 每个角色一行判定，用行数估算完成度
    done = sum(1 for l in lines if (" OK" in l or " off" in l) and "目标F0" not in l)
    return {
        "running": running,
        "roles": _cast_build.get("roles") or [],
        "takes": _cast_build.get("takes") or 0,
        "started": _cast_build.get("started"),
        "done_roles": done,
        "total_roles": len(_cast_build.get("roles") or []),
        "exit": None if running else (_cast_build.get("proc").returncode
                                     if _cast_build.get("proc") else None),
        "lines": clean_log_lines(lines)[-40:],
    }


def start_cast_build(roles, takes=4, seed=1000, book=""):
    if not roles:
        return False, "没有选中角色"
    proc = _cast_build.get("proc")
    if proc and proc.poll() is None:
        return False, "已有音色生成任务在跑，等它结束"
    cfg = load_cast()
    have = {v.get("role") for v in cfg["voices"] if isinstance(v, dict)}
    missing = [r for r in roles if r not in have]
    if missing:
        return False, "这些角色还没有音色设计（先填描述）：%s" % ", ".join(missing)

    takes = max(1, min(int(takes or 4), 8))
    log_dir = os.path.join(ROOT, "logs")
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, "cast_build_%s.log" % time.strftime("%Y%m%d_%H%M%S"))
    cmd = [sys.executable, os.path.join(ROOT, "tools", "build_cast.py"),
           "--takes", str(takes), "--seed", str(seed),
           "--only", ",".join(roles)]
    if book:
        # 音色按书存放：生成到 outputs/cast/<书名>/
        cmd += ["--book", safe_book_name(book)]
    env = child_env()
    try:
        with open(log_path, "ab", buffering=0) as fh:
            p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=fh, stderr=fh,
                                 cwd=ROOT, env=env, close_fds=True)
    except Exception as exc:
        return False, "启动失败：%r" % (exc,)
    _cast_build.update({"proc": p, "started": time.strftime("%Y-%m-%d %H:%M:%S"),
                        "log": log_path, "roles": roles, "takes": takes})
    log("开始生成音色 %s takes=%d pid=%s" % (",".join(roles), takes, p.pid))
    return True, {"pid": p.pid, "roles": roles, "takes": takes}


def alerts_payload():
    """告警历史。告警由内核写文件（logs/alerts/*.json），这里只读。"""
    alert_dir = P.ALERTS_DIR
    history = []
    if os.path.isdir(alert_dir):
        names = sorted((n for n in os.listdir(alert_dir) if n.endswith(".json")),
                       reverse=True)[:30]
        for n in names:
            rec = M.load_json(os.path.join(alert_dir, n), {}) or {}
            if not isinstance(rec, dict):
                continue
            history.append({
                "file": n,
                "kind": rec.get("kind") or "",
                "level": rec.get("level") or "",
                "message": (rec.get("message") or "")[:300],
                "at": rec.get("at") or "",
                "chapter": rec.get("chapter") or "",
                "book": rec.get("book") or "",
            })
    return {"history": history, "dir": os.path.relpath(alert_dir, ROOT)}


# ------------------------------------------------------------------ 删除
#
# 五个模块的删除语义各不相同，但去向统一由用户在弹窗里选：
#   trash → 进回收站（outputs/_trash），之后能在设置页恢复
#   purge → 永久删除
#
# 具体删什么，按模块拆开写清楚，别让一个通用函数猜。

def _drop_role_from_plan(plan, role):
    """从选角计划里摘掉某个角色的音色确认标记。

    只清 voice_ok，性别/年龄/身份这些人工设定留着——删的是音色，不是设定。
    """
    hit = plan.get(role)
    if not isinstance(hit, dict):
        return None
    hit = dict(hit)
    hit["voice_ok"] = False
    plan[role] = hit
    return plan


def _plan_book(name, with_final=False):
    """删一本书：书稿、标注剧本、章节音频与制作进度都清掉。

    成品 mp3 默认保留——它在成品库里还要用；要一起删由用户在弹窗里勾选。
    """
    acts = [
        D.move_action(os.path.join(BOOKS_DIR, name)),
        D.move_action(os.path.join(ROOT, "scripts", name)),
        D.move_action(os.path.join(P.AUDIOBOOK_DIR, name)),
        D.move_action(os.path.join(STATE_DIR, "%s.json" % name)),
        D.move_action(os.path.join(STATE_DIR, "%s.events.jsonl" % name)),
    ]
    detail = [
        "data\\books\\%s\\（正文 / 分章 / 人物统计）" % name,
        "scripts\\%s\\（标注剧本）" % name,
        "outputs\\qwen_audiobook\\%s\\（章节音频）" % name,
        "outputs\\_state\\%s.json（制作进度）" % name,
    ]
    if with_final:
        acts.append(D.move_action(os.path.join(FINAL_DIR, name)))
        detail.append("outputs\\final\\%s\\（成品 mp3 与字幕）" % name)
    else:
        detail.append("成品 mp3 保留在 outputs\\final\\%s" % name)
    return "《%s》" % name, acts, detail


def _cast_book_dirs():
    """outputs/cast 下按书目分的子目录。"""
    if not os.path.isdir(CAST_OUT):
        return []
    return [os.path.join(CAST_OUT, n) for n in sorted(os.listdir(CAST_OUT))
            if not n.startswith(".") and os.path.isdir(os.path.join(CAST_OUT, n))]


def _plan_voice(role):
    """删一个音色：规格、各书目录里的参考音色、历史样本一起清，彻底重做这个角色。"""
    acts = [
        D.edit_action(CAST_FILE, lambda cfg: _without_voice(cfg, role)),
    ]
    # 各书目录下的参考音色与实测记录
    for d in _cast_book_dirs():
        acts.append(D.move_action(os.path.join(d, role + ".wav")))
        acts.append(D.edit_action(os.path.join(d, "selection.json"),
                                  lambda sel, r=role: _without_key(sel, r)))
    # 旧结构
    acts.append(D.move_action(os.path.join(CAST_OUT, role + ".wav")))
    acts.append(D.edit_action(os.path.join(CAST_OUT, "selection.json"),
                              lambda sel, r=role: _without_key(sel, r)))
    # 历史样本：data/voices/audio/<角色>-<hash>.wav
    audio_dir = os.path.join(ROOT, "data", "voices", "audio")
    if os.path.isdir(audio_dir):
        for f in sorted(os.listdir(audio_dir)):
            if f.lower().endswith(".wav") and f.startswith(role + "-"):
                acts.append(D.move_action(os.path.join(audio_dir, f)))
    # 其他书里这个角色的音色确认要作废，否则界面还会显示「已确认」
    if os.path.isdir(BOOKS_DIR):
        for b in sorted(os.listdir(BOOKS_DIR)):
            p = os.path.join(BOOKS_DIR, b, "cast_plan.json")
            if os.path.isfile(p):
                acts.append(D.edit_action(
                    p, lambda plan, r=role: _drop_role_from_plan(plan, r)))
    return role, acts, [
        "音色规格：data\\cast.json 里的「%s」" % role,
        "参考音色：outputs\\cast\\<书名>\\%s.wav（各书目录）" % role,
        "历史样本：data\\voices\\audio\\%s-*.wav" % role,
        "其他书里该角色的音色确认会作废，需重新生成",
    ]


def _plan_cast(book, role):
    """选角页清除音色：删掉已生成的参考音色，规格保留，可直接重新生成。

    规格是全局共享的，同一个角色在多本书里各有一份音色文件；
    只删一本书的，其他书还在，重新生成时又会被回退用到旧文件，
    等于没清干净——所以这里把所有书目录里的这份都清掉。
    """
    acts = []
    for d in _cast_book_dirs():
        acts.append(D.move_action(os.path.join(d, role + ".wav")))
        acts.append(D.edit_action(os.path.join(d, "selection.json"),
                                  lambda sel, r=role: _without_key(sel, r)))
    acts.append(D.move_action(os.path.join(CAST_OUT, role + ".wav")))
    acts.append(D.edit_action(os.path.join(CAST_OUT, "selection.json"),
                              lambda sel, r=role: _without_key(sel, r)))
    acts.append(D.edit_action(plan_path(book),
                              lambda plan: _drop_role_from_plan(plan, role)))
    return "%s / %s" % (book, role), acts, [
        "参考音色：outputs\\cast\\<书名>\\%s.wav（各书目录）" % role,
        "音色设计（描述与基频区间）保留，可直接重新生成",
    ]


def _plan_output(work, name):
    """删成品库里的一章：mp3 + srt + lrc 成组删，别的章节不动。"""
    folder = os.path.join(FINAL_DIR, work)
    base = os.path.splitext(name)[0]
    acts = [D.move_action(os.path.join(folder, base + ext))
            for ext in (".mp3", ".srt", ".lrc")]
    return "%s / %s" % (work, base), acts, [
        "成品：outputs\\final\\%s\\%s.{mp3,srt,lrc}" % (work, base),
    ]


def _plan_output_book(work):
    """删整部作品的成品目录。"""
    return "《%s》成品" % work, [
        D.move_action(os.path.join(FINAL_DIR, work))], [
        "整个成品目录：outputs\\final\\%s" % work,
    ]


def _plan_job(job_id):
    """删任务记录：日志和已产出章节都留着。"""
    return job_id, [D.move_action(os.path.join(P.JOBS_DIR, job_id + ".json"))], [
        "任务记录：outputs\\_jobs\\%s.json" % job_id,
        "运行日志与已产出章节保留",
    ]


def _without_voice(cfg, role):
    """从 cast.json 里摘掉一个角色，保留其余配置。"""
    if not isinstance(cfg, dict):
        return None
    voices = cfg.get("voices")
    if not isinstance(voices, list):
        return None
    rest = [v for v in voices if not (isinstance(v, dict) and v.get("role") == role)]
    if len(rest) == len(voices):
        return None
    cfg = dict(cfg)
    cfg["voices"] = rest
    return cfg


def _without_key(d, key):
    """从一个字典里摘掉某个键，没有就返回 None 表示不用改。"""
    if not isinstance(d, dict) or key not in d:
        return None
    d = dict(d)
    d.pop(key, None)
    return d


def delete_plan(kind, target, book=None, with_final=False):
    """按 kind 给出删除计划：(标题, 动作列表, 明细行)。"""
    if kind == "book":
        name = safe_book_name(target)
        return _plan_book(name, with_final)
    if kind == "voice":
        role = (target or "").strip()
        return _plan_voice(role)
    if kind == "cast":
        return _plan_cast(safe_book_name(book or ""), (target or "").strip())
    if kind == "output":
        work = safe_book_name(book or "")
        return _plan_output(work, os.path.basename(target or ""))
    if kind == "outputBook":
        work = safe_book_name(target or "")
        return _plan_output_book(work)
    if kind == "job":
        return _plan_job(os.path.basename(target or ""))
    return None, [], ["未知的删除类型"]


def handle_delete(body):
    """统一删除入口。mode: trash（进回收站）/ purge（永久删除）。"""
    kind = str(body.get("kind") or "").strip()
    target = str(body.get("target") or "").strip()
    book = str(body.get("book") or "").strip()
    mode = str(body.get("mode") or "trash").strip()
    with_final = bool(body.get("with_final"))

    if kind == "job":
        # 运行中的任务不能删：记录删了进程还在跑，状态会飘
        for j in M.recent_jobs(50):
            if j.get("job_id") == target and j.get("pid") and M.pid_alive(j.get("pid")):
                return False, "这个任务还在跑，先终止再删", None
    if kind == "book":
        name = safe_book_name(target)
        if not os.path.isdir(os.path.join(BOOKS_DIR, name)):
            return False, "找不到这本书", None
    if kind == "voice" or kind == "cast":
        role = (target or "").strip()
        if "/" in role or "\\" in role or ".." in role or not role:
            return False, "角色名不合法", None

    label, acts, detail = delete_plan(kind, target, book, with_final)
    if not acts:
        return False, "不支持的删除类型：%s" % kind, None
    ok, msg, info = D.apply_actions(acts, mode, kind, label)
    if not ok:
        return False, msg, None
    log("删除 %s（%s）：%s" % (label, kind, mode))
    return True, msg, {"kind": kind, "label": label, "detail": detail,
                       "mode": mode, "entry": (info or {}).get("entry"),
                       "removed": (info or {}).get("removed") or []}


# 各模块的「打开文件夹」白名单：前端只传种类和名字，路径由后端拼，避免越界
_FOLDER_KINDS = {
    "book": lambda name: os.path.join("data", "books", safe_book_name(name)),
    "cast": (lambda name: os.path.join("outputs", "cast", safe_book_name(name))
             if name else os.path.join("outputs", "cast")),
    "final": lambda name: os.path.join("outputs", "final", safe_book_name(name)),
    "jobs": lambda name: os.path.join("logs", "jobs"),
    "scripts": lambda name: os.path.join("scripts", safe_book_name(name)),
    "trash": lambda name: os.path.join("outputs", "_trash"),
    # 「目录结构」区块的打开按钮：只允许 layout 里列出的目录
    "layout": (lambda name: name if name in
               {i["path"].split("<")[0].rstrip("/\\") for i in P.LAYOUT} else ""),
}


def reset_preview():
    """清除前给用户看一眼会清掉多少东西。"""
    def count(path, only_dirs=False):
        if not os.path.isdir(path):
            return 0
        n = 0
        for name in os.listdir(path):
            if name == ".gitkeep":
                continue
            full = os.path.join(path, name)
            if only_dirs and not os.path.isdir(full):
                continue
            n += 1
        return n

    def deep_files(path):
        n = 0
        if not os.path.isdir(path):
            return 0
        for _b, _d, fs in os.walk(path):
            n += len(fs)
        return n

    return {
        "books": count(P.BOOKS_DIR),
        "scripts": count(P.SCRIPTS_DIR),
        "final": deep_files(os.path.join(P.OUTPUTS, "final")),
        "audiobook": deep_files(os.path.join(P.OUTPUTS, "qwen_audiobook")),
        "cast": deep_files(os.path.join(P.OUTPUTS, "cast")),
        "bgm": deep_files(os.path.join(P.OUTPUTS, "bgm")),
        "state": count(P.STATE_DIR),
        "jobs": count(P.JOBS_DIR),
        "logs": count(P.LOGS),
        "trash": count(P.TRASH_DIR),
        "specs": len((M.load_json(P.CAST_FILE, {}) or {}).get("voices") or []),
    }


def preflight(book, mode="full"):
    """开始任务前的检查清单。

    任务会连着跑标注→合成，缺一样就白跑一遍：
    - 没有分章数据：任务没法开始
    - 没有人物解析：标注只能靠猜，整章台词可能标错
    - 没有音色：合成必然失败（角色未在 cast.json 里定义 / 没有 wav / 未确认）

    音色是**硬闸门**（block=True）：只有当 mode=="annotate_only"（纯标注，不合成）
    时才降级为警告——否则用户没法先把全书标完再统一准备音色。
    """
    name = safe_book_name(book or "")
    mode = (mode or "full").strip()
    items = []

    chapters = M.load_json(os.path.join(BOOKS_DIR, name, "chapters.json"), []) or []
    items.append({"key": "chapters", "label": "书稿与分章", "ok": bool(chapters),
                  "detail": ("%d 章" % len(chapters)) if chapters else "没有分章数据，先导入书稿",
                  "block": True})

    chars = M.load_json(os.path.join(BOOKS_DIR, name, "characters.json"), []) or []
    roles = [c.get("name") for c in chars if isinstance(c, dict) and c.get("name")]
    items.append({"key": "characters", "label": "人物解析", "ok": len(roles) >= 2,
                  "detail": ("%d 个角色" % len(roles)) if roles else "还没解析人物，标注质量会差",
                  "block": True})

    # 音色闸门：以 roster（本书真正需要音色的角色 + 旁白）为准
    try:
        gs = CG.gate_status(name)
        g_ok = gs["ok"]
        parts = []
        if gs["missing_design"]:
            parts.append("缺设计 %d 个：%s" % (
                len(gs["missing_design"]), "、".join(gs["missing_design"][:6])))
        if gs["missing_wav"]:
            parts.append("缺音色 %d 个：%s" % (
                len(gs["missing_wav"]), "、".join(gs["missing_wav"][:6])))
        if gs["unconfirmed"]:
            parts.append("未确认 %d 个：%s" % (
                len(gs["unconfirmed"]), "、".join(gs["unconfirmed"][:6])))
        if g_ok:
            detail = "全部已设计并确认（共 %d 个角色，含旁白）" % len(gs["roster"])
        elif not gs["roster"]:
            detail = "没有需要音色的角色"
        else:
            detail = "；".join(parts) + "。去『选角』页点『一键准备全书音色』并逐个确认"
    except Exception as exc:  # 判定失败不能把整个 preflight 拖垮
        g_ok = False
        detail = "音色判定出错：%r" % (exc,)
    items.append({"key": "voices", "label": "角色音色", "ok": g_ok,
                  "detail": detail, "block": mode != "annotate_only"})

    sdir = os.path.join(P.SCRIPTS_DIR, name)
    done = len([f for f in os.listdir(sdir) if f.endswith(".txt")]) if os.path.isdir(sdir) else 0
    items.append({"key": "scripts", "label": "标注剧本", "ok": done > 0,
                  "detail": ("%d 章已标注" % done) if done else "还没标注，任务会先标注",
                  "block": False})

    return {"book": name, "mode": mode, "items": items,
            "blocked": any(i["block"] and not i["ok"] for i in items),
            "warnings": [i for i in items if not i["ok"] and not i["block"]]}

def handle_reset(body):
    """清除所有数据，回到初始状态。

    清掉的东西全部移到回收站（一个 reset 条目），可以在回收站里整体恢复——
    「一键清空」最怕的就是点错了没回头路。
    保留 data/llm.json 等配置与 envs/models/python 环境。
    """
    targets = []

    # 音色规格是流水线的必需输入：不存在就先建个空骨架，后面才有东西可清，
    # 用户清完也能直接接着跑任务。
    if not os.path.exists(P.CAST_FILE):
        try:
            with open(P.CAST_FILE, "w", encoding="utf-8") as fh:
                json.dump({"voices": []}, fh, ensure_ascii=False, indent=1)
        except OSError:
            pass

    def add_dir(path, keep=(".gitkeep",)):
        if not os.path.isdir(path):
            return
        for name in sorted(os.listdir(path)):
            if name not in keep:
                targets.append(os.path.join(path, name))

    def add_file(path):
        if os.path.isfile(path):
            targets.append(path)

    add_dir(P.BOOKS_DIR)                       # 书稿与选角计划
    add_dir(P.SCRIPTS_DIR)                     # 标注剧本
    for sub in ("final", "qwen_audiobook", "cast", "bgm"):
        add_dir(os.path.join(P.OUTPUTS, sub))  # 成品 / 章节产物 / 音色 / BGM
    add_dir(P.STATE_DIR)                       # 进度
    add_dir(P.JOBS_DIR)                        # 任务记录
    add_dir(P.LOGS, keep=(".gitkeep", "server.err.log", "server.out.log"))
    for sub in ("audio", "emotion", "speaker"):
        add_dir(os.path.join(P.VOICES_DIR, sub))
    add_dir(os.path.join(ROOT, "samples"))
    if body.get("with_specs"):
        # 清空音色规格，但文件必须留着：标注和合成都要读它，直接删会让整条流水线崩
        # （曾经就这么崩过）。用空骨架覆盖，原内容由回收站备份，可以恢复。
        targets.append(D.edit_action(
            P.CAST_FILE,
            lambda cfg: {"voices": []}
            if isinstance(cfg, dict) and cfg.get("voices") else None))

    # 回收站里之前删掉的东西单独挪到归档：不能往回收站自己里面搬
    # （目标是它的子目录，shutil.move 会直接报错）。
    archived = []
    if os.path.isdir(P.TRASH_DIR):
        reset_id = time.strftime("%Y%m%d_%H%M%S")
        arc = os.path.join(P.ARCHIVE_DIR, "reset_" + reset_id)
        for name in sorted(os.listdir(P.TRASH_DIR)):
            src = os.path.join(P.TRASH_DIR, name)
            dst = os.path.join(arc, name)
            try:
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.move(src, dst)
                archived.append(name)
            except OSError as exc:
                log("回收站条目 %s 归档失败：%r" % (name, exc))

    if not targets:
        return False, "没有可清除的数据（已经是初始状态）", None
    acts = [D.move_action(t) for t in targets]
    ok, msg, info = D.apply_actions(acts, "trash", "reset", "清除所有数据")
    if not ok:
        return False, msg, None
    log("清除所有数据：%d 项已移入回收站" % len(targets))
    failed = (info or {}).get("failed") or []
    msg = "已清除 %d 项，全部移入回收站（可整体恢复）" % len(targets)
    if failed:
        msg += "；%d 项被文件占用没清掉" % len(failed)
    return True, msg, {
        "count": len(targets), "entry": (info or {}).get("entry"), "failed": failed}


_clone_job = {"proc": None, "started": None, "log": None, "role": "", "book": "",
              "status": "", "error": ""}


def start_clone(role, book, ref, ref_text):
    """启动一次声音克隆（后台进程，GPU 占用大不能阻塞 HTTP）。"""
    global _clone_job
    proc = _clone_job.get("proc")
    if proc and proc.poll() is None:
        return False, "已经有一个克隆任务在跑", None
    if not role or "/" in role or "\\" in role or ".." in role:
        return False, "角色名不合法", None
    if not ref or not os.path.isfile(ref):
        return False, "参考音频不存在", None
    if not (ref_text or "").strip():
        return False, "必须填参考文本（参考音频里念的那句话）", None

    log_dir = os.path.join(P.LOGS, "jobs")
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, "clone_%s_%s.log"
                            % (role, time.strftime("%Y%m%d_%H%M%S")))
    cmd = [sys.executable, os.path.join(P.TOOLS, "clone_voice.py"),
           "--role", role, "--ref", ref, "--ref-text", ref_text]
    if book:
        cmd += ["--book", book]
    env = child_env()
    try:
        with open(log_path, "ab", buffering=0) as fh:
            p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=fh,
                                 stderr=fh, cwd=ROOT, env=env, close_fds=True)
    except Exception as exc:
        return False, "启动失败：%r" % (exc,), None
    _clone_job.update({"proc": p, "started": time.strftime("%Y-%m-%d %H:%M:%S"),
                       "log": log_path, "role": role, "book": book,
                       "status": "running", "error": ""})
    log("开始克隆音色 %s（参考 %s）" % (role, os.path.basename(ref)))
    return True, "已开始克隆", {"pid": p.pid, "role": role, "book": book}


def clone_status():
    p = _clone_job.get("proc")
    running = bool(p and p.poll() is None)
    lines = M.log_tail(_clone_job.get("log"), 60) if _clone_job.get("log") else []
    return {
        "running": running,
        "role": _clone_job.get("role") or "",
        "book": _clone_job.get("book") or "",
        "started": _clone_job.get("started") or "",
        "exit": None if running else (p.returncode if p else None),
        "error": _clone_job.get("error") or "",
        "lines": clean_log_lines(lines)[-12:],
    }


def available_voices():
    """可供选角页直接使用的音色：所有书目录下的 wav（标注来自哪本书）。"""
    out = []
    if not os.path.isdir(P.CAST_OUT):
        return out
    for name in sorted(os.listdir(P.CAST_OUT)):
        if name.startswith("."):
            continue
        folder = os.path.join(P.CAST_OUT, name)
        if not os.path.isdir(folder):
            continue
        sel = M.load_json(os.path.join(folder, "selection.json"), {}) or {}
        for f in sorted(os.listdir(folder)):
            if not f.lower().endswith(".wav"):
                continue
            role = os.path.splitext(f)[0]
            try:
                size = os.path.getsize(os.path.join(folder, f))
            except OSError:
                continue
            s = sel.get(role) if isinstance(sel, dict) else None
            out.append({"role": role, "book": name, "size": size,
                        "f0": (s or {}).get("f0") if isinstance(s, dict) else None})
    return out


def assign_voice(book, role, src_book, src_role):
    """把已有音色指给某本书的某个角色（复制文件 + 登记规格）。"""
    src = os.path.join(P.CAST_OUT, src_book, src_role + ".wav")
    if not os.path.isfile(src):
        return False, "源音色文件不存在", None
    dst_dir = os.path.join(P.CAST_OUT, book)
    os.makedirs(dst_dir, exist_ok=True)
    dst = os.path.join(dst_dir, role + ".wav")
    try:
        shutil.copy2(src, dst)
    except OSError as exc:
        return False, "复制失败：%r" % (exc,), None

    # 规格跟着走：目标角色没有规格时，抄一份源的
    try:
        with open(P.CAST_FILE, encoding="utf-8") as fh:
            cfg = json.load(fh)
    except (OSError, ValueError):
        cfg = {}
    voices = cfg.get("voices") if isinstance(cfg, dict) else None
    if not isinstance(voices, list):
        voices = []
    if not any(isinstance(v, dict) and v.get("role") == role for v in voices):
        for v in voices:
            if isinstance(v, dict) and v.get("role") == src_role:
                import copy
                voices.append(copy.deepcopy(v))
                voices[-1]["role"] = role
                break
        cfg["voices"] = voices
        tmp = P.CAST_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, P.CAST_FILE)

    # 实测记录也跟着走
    src_sel = M.load_json(os.path.join(P.CAST_OUT, src_book, "selection.json"), {}) or {}
    s = src_sel.get(src_role)
    if isinstance(s, dict):
        dst_sel_path = os.path.join(dst_dir, "selection.json")
        dst_sel = M.load_json(dst_sel_path, {}) or {}
        if not isinstance(dst_sel, dict):
            dst_sel = {}
        dst_sel[role] = s
        tmp = dst_sel_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(dst_sel, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, dst_sel_path)
    log("音色指派：%s ← %s/%s" % (book + "/" + role, src_book, src_role))
    return True, "已把《%s》的%s音色指给《%s》的%s" % (src_book, src_role, book, role), {
        "book": book, "role": role, "path": dst}


def handle_open_folder(body):
    """在文件管理器里打开目录。"""
    kind = str(body.get("kind") or "").strip()
    name = str(body.get("name") or "").strip()
    fn = _FOLDER_KINDS.get(kind)
    if not fn:
        return False, "不支持的目录类型：%s" % kind, None
    rel = fn(name)
    ok, msg = D.open_folder(rel)
    if not ok:
        return False, msg, None
    return True, msg, {"path": rel}


class Handler(BaseHTTPRequestHandler):
    server_version = "Book2Audio/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        log(fmt % args)

    # ---------- 输出
    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _file(self, path, ctype=None, download=False):
        if not os.path.isfile(path):
            self._json({"ok": False, "error": "文件不存在"}, 404)
            return
        size = os.path.getsize(path)
        ctype = ctype or mimetypes.guess_type(path)[0] or "application/octet-stream"
        # 音频要支持 Range，否则浏览器进度条不能拖
        start, end = 0, size - 1
        rng = self.headers.get("Range")
        partial = False
        if rng and rng.startswith("bytes="):
            part = rng[6:].split(",")[0]
            a, _, b = part.partition("-")
            try:
                if a:
                    start = int(a)
                    if b:
                        end = min(int(b), size - 1)
                elif b:
                    start = max(0, size - int(b))
                partial = True
            except ValueError:
                start, end = 0, size - 1
                partial = False
        length = end - start + 1
        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", ctype)
        # 前端是单文件应用，改完必须马上生效，不能让浏览器拿缓存的旧 JS
        self.send_header("Cache-Control", "no-store, must-revalidate")
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if partial:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        if download:
            self.send_header("Content-Disposition", 'attachment; filename="%s"' %
                             os.path.basename(path))
        self.end_headers()
        with open(path, "rb") as fh:
            fh.seek(start)
            left = length
            while left > 0:
                chunk = fh.read(min(65536, left))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b"{}"
            return json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            return {}

    def _handle_clone_upload(self):
        """/api/cast/clone —— multipart：file（参考 wav）+ role + book + ref_text。"""
        ctype = self.headers.get("Content-Type") or ""
        m = re.search(r'boundary=(?:"([^"]+)"|([^;]+))', ctype)
        if "multipart/form-data" not in ctype or not m:
            self._json({"ok": False, "error": "需要 multipart/form-data"}, 400)
            return
        boundary = (m.group(1) or m.group(2)).strip().encode("utf-8")
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if n <= 0:
            self._json({"ok": False, "error": "请求体为空"}, 400)
            return
        if n > 100 * 1024 * 1024:
            self._json({"ok": False, "error": "参考音频超过 100 MB"}, 400)
            return

        body = self.rfile.read(n)
        filename, payload = "", b""
        fields = {"role": "", "book": "", "ref_text": ""}
        for field, fname, data in parse_multipart(body, boundary):
            if field == "file" and fname is not None:
                filename, payload = fname, data
            elif field in fields:
                fields[field] = data.decode("utf-8", "replace").strip()
        if not filename or not payload:
            self._json({"ok": False, "error": "没有收到参考音频（字段名应为 file）"}, 400)
            return
        if not filename.lower().endswith(".wav"):
            self._json({"ok": False, "error": "参考音频只支持 .wav"}, 400)
            return

        # 参考音频留档：同一个参考可能要给多个角色用
        refs = os.path.join(P.VOICES_DIR, "refs")
        os.makedirs(refs, exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        safe_role = re.sub(r'[\\/:*?"<>|]', "_", fields["role"] or "ref")
        ref_path = os.path.join(refs, "%s_%s_%s" % (stamp, safe_role,
                                                   os.path.basename(filename)))
        with open(ref_path, "wb") as fh:
            fh.write(payload)

        ok, msg, info = start_clone(fields["role"], fields["book"], ref_path,
                                    fields["ref_text"])
        if not ok:
            self._json({"ok": False, "error": msg}, 400)
            return
        self._json({"ok": True, "message": msg, "info": info or {},
                    "ref": os.path.relpath(ref_path, ROOT)})

    def _handle_import(self):
        """/api/import —— multipart 上传，字段 file（文件）+ book（书名，可省）。"""
        ctype = self.headers.get("Content-Type") or ""
        m = re.search(r'boundary=(?:"([^"]+)"|([^;]+))', ctype)
        if "multipart/form-data" not in ctype or not m:
            self._json({"ok": False, "error": "需要 multipart/form-data"}, 400)
            return
        boundary = (m.group(1) or m.group(2)).strip().encode("utf-8")
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if n <= 0:
            self._json({"ok": False, "error": "请求体为空"}, 400)
            return
        if n > 300 * 1024 * 1024:
            self._json({"ok": False, "error": "文件超过 300 MB，请先拆分"}, 400)
            return

        body = self.rfile.read(n)
        filename, payload, book_name = "", b"", ""
        for field, fname, data in parse_multipart(body, boundary):
            if field == "file" and fname is not None:
                filename, payload = fname, data
            elif field == "book":
                book_name = data.decode("utf-8", "replace")
        if not filename:
            self._json({"ok": False, "error": "没有收到文件（字段名应为 file）"}, 400)
            return

        log("导入 %s（%d KB），书名=%s" % (filename, len(payload) // 1024,
                                     book_name or "(取自文件名)"))
        ok, msg, info = import_book(filename, payload, book_name)
        # 导入成功后立刻把「大模型分析人物」排进后台：规则只做初筛圈角色，
        # 音色/分角要靠 LLM 读原文来定（这是长期能力，不是一次性脚本）。
        if ok and info:
            try:
                if _llm_ready():
                    started, st = start_cast_analyze(info["book"])
                    if started:
                        msg = "%s，已在后台用大模型分析人物（去选角页看进度）" % msg
                    else:
                        msg = "%s；自动分析未启动：%s" % (msg, st)
                else:
                    msg = ("%s；未配置大模型，先用规则初筛，"
                           "配好 Key 后可在选角页点「大模型分析人物」" % msg)
            except Exception as exc:      # noqa: BLE001
                log("导入后自动分析失败：%r" % (exc,))
        self._json({"ok": True, "message": msg, "info": info} if ok
                   else {"ok": False, "error": msg})

    # ---------- 路由
    def do_GET(self):
        path = urlparse(self.path).path
        try:
            if path in ("/", "/index.html"):
                self._file(os.path.join(HERE, "index.html"), "text/html; charset=utf-8")
                return
            if path == "/api/state":
                self._json(state_payload())
                return
            if path == "/api/settings":
                self._json(settings_payload())
                return
            if path == "/api/models":
                self._json({"models": model_status(), "source": "ModelScope"})
                return
            if path == "/api/health":
                self._json({"ok": True, "root": ROOT, "pid": os.getpid()})
                return
            if path.startswith("/api/log"):
                q = urlparse(self.path).query
                m = re.search(r"job=([^&]+)", q)
                if not m:
                    self._json({"ok": False, "error": "缺少 job 参数"}, 400)
                    return
                job_id = unquote(m.group(1))
                job = M.load_job(job_id)
                if not job:
                    self._json({"ok": False, "error": "找不到该 job"}, 404)
                    return
                self._json({"ok": True, "lines": clean_log_lines(M.log_tail(job.get("log"), 400))[-70:]})
                return
            if path.startswith("/api/script"):
                q = urlparse(self.path).query
                params = dict(p.split("=", 1) for p in q.split("&") if "=" in p)
                book = unquote(params.get("book", ""))
                num = params.get("num", "")
                ok, data = read_script(book, num)
                if ok:
                    self._json({"ok": True, "lines": data, "count": len(data)})
                else:
                    self._json({"ok": False, "error": data}, 404 if "剧本" in str(data) else 400)
                return
            if path.startswith("/api/export"):
                q = urlparse(self.path).query
                params = dict(p.split("=", 1) for p in q.split("&") if "=" in p)
                name = safe_book_name(unquote(params.get("book", "")))
                folder = os.path.join(FINAL_DIR, name)
                if not name or not os.path.isdir(folder):
                    self._json({"ok": False, "error": "这本书还没有成品目录"}, 404)
                    return
                wanted = (".mp3", ".srt", ".lrc")
                files = [f for f in sorted(os.listdir(folder))
                         if f.lower().endswith(wanted)]
                if not files:
                    self._json({"ok": False, "error": "成品目录里没有 mp3/字幕文件"}, 404)
                    return
                # mp3 本身已压缩，用 STORED 省 CPU（打包 60MB 也就一两秒）
                buf = io.BytesIO()
                with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as zf:
                    for f in files:
                        zf.write(os.path.join(folder, f), f)
                data = buf.getvalue()
                log("打包《%s》%d 个文件 / %.1f MB" % (name, len(files), len(data) / 1024 ** 2))
                self.send_response(200)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Content-Disposition",
                                 "attachment; filename*=UTF-8''%s" % quote(name + ".zip"))
                self.end_headers()
                self.wfile.write(data)
                return
            if path.startswith("/api/voice-sample"):
                q = urlparse(self.path).query
                params = dict(p.split("=", 1) for p in q.split("&") if "=" in p)
                role = unquote(params.get("role", "")).strip()
                audio_dir = os.path.join(ROOT, "data", "voices", "audio")
                hit = None
                if role and os.path.isdir(audio_dir):
                    # 命名规则：<角色>-<hash>.wav。用前缀精确匹配，避免「林深」命中「林深2」
                    for f in sorted(os.listdir(audio_dir)):
                        if f.lower().endswith(".wav") and f.startswith(role + "-"):
                            hit = os.path.join(audio_dir, f)
                            break
                if not hit:
                    self._json({"ok": False, "error": "这个角色还没有音色样本"}, 404)
                    return
                self._file(hit, "audio/wav")
                return
            if path.startswith("/api/alerts"):
                self._json(alerts_payload())
                return
            if path.startswith("/api/reset/preview"):
                self._json({"ok": True, "preview": reset_preview()})
                return
            if path.startswith("/api/gpu"):
                # 侧栏显存每 10 秒拉一次。单独开一个轻接口，避免为了一个数字
                # 反复生成整份设置负载（里面还要读配置、算磁盘）。
                self._json({"ok": True, "gpu": gpu_info()})
                return
            if path.startswith("/api/preflight"):
                q = urlparse(self.path).query
                params = dict(p.split("=", 1) for p in q.split("&") if "=" in p)
                self._json({"ok": True,
                            "preflight": preflight(unquote(params.get("book", "")),
                                                   unquote(params.get("mode", "full"))
                                                   or "full")})
                return
            if path.startswith("/api/trash"):
                # 顺手清掉超过保留期的条目，回收站不能无限涨
                D.trash_purge_expired()
                self._json({"ok": True, "entries": D.trash_list(),
                            "dir": "outputs/_trash",
                            "keep_days": D.TRASH_KEEP_DAYS})
                return
            if path.startswith("/api/cast/wav"):
                # 合成真正吃的是 outputs/cast/<书名>/<角色>.wav，试听必须听这一份，
                # 不能用 data/voices/audio 里的历史样本（那里只有 23 个，容易听错）
                q = urlparse(self.path).query
                params = dict(p.split("=", 1) for p in q.split("&") if "=" in p)
                role = unquote(params.get("role", "")).strip()
                book = unquote(params.get("book", "")).strip()
                if not role or "/" in role or "\\" in role or ".." in role:
                    self._json({"ok": False, "error": "角色名不合法"}, 400)
                    return
                hit = cast_wav_path(role, safe_book_name(book) if book else "")
                if not os.path.isfile(hit):
                    self._json({"ok": False, "error": "还没有生成这个角色的音色"}, 404)
                    return
                self._file(hit, "audio/wav")
                return
            if path.startswith("/api/cast/build"):
                self._json({"ok": True, "status": cast_build_status()})
                return
            if path.startswith("/api/cast/clone/status"):
                self._json({"ok": True, "status": clone_status()})
                return
            if path.startswith("/api/cast/avail"):
                self._json({"ok": True, "voices": available_voices()})
                return
            if path.startswith("/api/cast/analyze"):
                q = urlparse(self.path).query
                params = dict(p.split("=", 1) for p in q.split("&") if "=" in p)
                book = unquote(params.get("book", "")).strip()
                summary = {}
                if book:
                    an = CA.load_analysis(book)
                    roles = an.get("roles") or {}
                    summary = {"analyzed": sum(1 for v in roles.values()
                                               if isinstance(v, dict) and v.get("result")),
                               "total": len(roles), "model": an.get("model") or ""}
                self._json({"ok": True, "status": cast_analyze_status(),
                            "summary": summary, "llm_ready": _llm_ready()})
                return
            if path.startswith("/api/cast"):
                q = urlparse(self.path).query
                params = dict(p.split("=", 1) for p in q.split("&") if "=" in p)
                book = unquote(params.get("book", "")).strip()
                if not book:
                    self._json({"ok": False, "error": "缺少 book"}, 400)
                    return
                self._json(cast_payload(book))
                return
            if path.startswith("/files/"):
                self._serve_media(path[len("/files/"):])
                return
            # 其余视为 web 目录下的静态资源
            rel = unquote(path.lstrip("/"))
            target = os.path.normpath(os.path.join(HERE, rel))
            if not target.startswith(HERE):
                self._json({"ok": False, "error": "非法路径"}, 403)
                return
            self._file(target)
        except Exception as exc:
            log("GET %s 出错：%r" % (path, exc))
            self._json({"ok": False, "error": str(exc)}, 500)

    def _serve_media(self, rel):
        """/files/<book>/chapterNNN.mp3  → outputs/final/<book>/..."""
        parts = [unquote(p) for p in rel.split("/") if p]
        if len(parts) != 2:
            self._json({"ok": False, "error": "路径应为 /files/<书名>/<文件名>"}, 400)
            return
        book, fname = parts
        if fname != os.path.basename(fname):
            self._json({"ok": False, "error": "非法文件名"}, 403)
            return
        base = os.path.normpath(os.path.join(FINAL_DIR, book))
        if not base.startswith(FINAL_DIR):
            self._json({"ok": False, "error": "非法书名"}, 403)
            return
        # ?download=1 时加 Content-Disposition，浏览器才会存盘而不是内联播放
        q = urlparse(self.path).query
        self._file(os.path.join(base, fname), download=("download=1" in q))

    def do_POST(self):
        path = urlparse(self.path).path
        # 上传接口要吃原始字节流，必须先于 _body() 处理（那个会把 stream 读完）
        if path == "/api/import":
            self._handle_import()
            return
        if path == "/api/cast/clone":
            self._handle_clone_upload()
            return
        body = self._body()
        try:
            if path == "/api/jobs":
                self._start_job(body)
                return
            if path == "/api/settings":
                save_llm_cfg(body)
                self._json({"ok": True, "settings": settings_payload()})
                return
            if path == "/api/settings/env":
                key, _source = effective_llm_key()
                if not key:
                    self._json({"ok": False, "error": "当前没有可写入的 Key，请先保存"}, 400)
                    return
                if len(key) > 1000:
                    self._json({"ok": False, "error": "Key 超过 1000 字符，环境变量存不下"}, 400)
                    return
                good, msg = persist_user_env("LLM_API_KEY", key)
                self._json({"ok": True, "message": msg} if good
                           else {"ok": False, "error": msg})
                return
            if path == "/api/models/download":
                name = str(body.get("name") or "").strip()
                ok, info = start_model_download(name)
                self._json({"ok": True, "info": info} if ok
                           else {"ok": False, "error": info})
                return
            if path == "/api/settings/test":
                cfg = load_llm_cfg()
                base_url = str(body.get("base_url") or cfg.get("base_url") or "").strip()
                model = str(body.get("model") or cfg.get("model") or "").strip()
                api_key = str(body.get("api_key") or "").strip()
                if not api_key:
                    api_key, _ = effective_llm_key()
                if not base_url or not model:
                    self._json({"ok": False, "error": "缺少 base_url 或 model"}, 400)
                    return
                if not api_key:
                    self._json({"ok": False, "error": "没有可用的 API Key"}, 400)
                    return
                log("测试 LLM 连接 %s model=%s" % (base_url, model))
                self._json(test_llm(base_url, api_key, model))
                return
            if path == "/api/cast/analyze":
                book = str(body.get("book") or "").strip()
                if not book:
                    self._json({"ok": False, "error": "缺少 book"}, 400)
                    return
                roles = body.get("roles")
                if isinstance(roles, str):
                    roles = [r.strip() for r in roles.split(",") if r.strip()]
                if not isinstance(roles, list) or not roles:
                    roles = None
                force = bool(body.get("force"))
                ok, info = start_cast_analyze(book, roles=roles, force=force)
                self._json({"ok": True, "status": info} if ok
                           else {"ok": False, "error": info})
                return
            if path == "/api/cast/character":
                book = str(body.get("book") or "").strip()
                role = str(body.get("name") or "").strip()
                if not book or not role:
                    self._json({"ok": False, "error": "缺少 book 或 name"}, 400)
                    return
                plan = load_plan(book)
                entry = plan.get(role) or {}
                for k in ("gender", "kind", "note"):
                    if k in body:
                        entry[k] = str(body.get(k) or "").strip()
                if "age" in body:
                    age = str(body.get("age") or "").strip()
                    entry["age"] = int(age) if age.isdigit() else ""
                if "voice_ok" in body:
                    entry["voice_ok"] = bool(body.get("voice_ok"))
                plan[role] = entry
                save_plan(book, plan)
                self._json({"ok": True, "character": entry})
                return
            if path == "/api/cast/voice":
                role = str(body.get("role") or "").strip()
                ok, info = upsert_voice(role, body)
                self._json({"ok": True, "voice": info} if ok
                           else {"ok": False, "error": info}, 200 if ok else 400)
                return
            if path == "/api/cast/prepare":
                book = str(body.get("book") or "").strip()
                if not book:
                    self._json({"ok": False, "error": "缺少 book"}, 400)
                    return
                generate = body.get("generate")
                generate = True if generate is None else bool(generate)
                takes = body.get("takes") or 4
                try:
                    ok, info = prepare_book_cast(book, generate=generate, takes=takes)
                except Exception as exc:
                    log("prepare 出错：%r" % (exc,))
                    self._json({"ok": False, "error": "准备音色失败：%r" % (exc,)}, 400)
                    return
                self._json(info if ok else {"ok": False, "error": info},
                           200 if ok else 400)
                return
            if path == "/api/cast/build":
                roles = body.get("roles")
                if isinstance(roles, str):
                    roles = [r.strip() for r in roles.split(",") if r.strip()]
                roles = [str(r).strip() for r in (roles or []) if str(r).strip()]
                ok, info = start_cast_build(roles, body.get("takes") or 4,
                                            book=str(body.get("book") or "").strip())
                self._json({"ok": True, "info": info} if ok
                           else {"ok": False, "error": info}, 200 if ok else 400)
                return
            if path == "/api/cast/assign":
                ok, msg, info = assign_voice(
                    str(body.get("book") or "").strip(),
                    str(body.get("role") or "").strip(),
                    str(body.get("src_book") or "").strip(),
                    str(body.get("src_role") or "").strip())
                self._json({"ok": True, "message": msg, "info": info or {}} if ok
                           else {"ok": False, "error": msg}, 200 if ok else 400)
                return
            if path == "/api/jobs/stop":
                job_id = (body.get("job_id") or "").strip()
                if not job_id:
                    self._json({"ok": False, "error": "缺少 job_id"}, 400)
                    return
                text = M.tool_stop_job({"job_id": job_id})
                self._json({"ok": True, "message": text})
                return
            if path == "/api/delete":
                ok, msg, info = handle_delete(body)
                self._json({"ok": True, "message": msg, "info": info or {}} if ok
                           else {"ok": False, "error": msg})
                return
            if path == "/api/trash/restore":
                entry_id = str(body.get("id") or "").strip()
                if not entry_id:
                    self._json({"ok": False, "error": "缺少 id"}, 400)
                    return
                ok, msg, info = D.trash_restore(entry_id)
                self._json({"ok": True, "message": msg, "info": info or {}} if ok
                           else {"ok": False, "error": msg})
                return
            if path == "/api/trash/purge":
                entry_id = str(body.get("id") or "").strip()
                if not entry_id:
                    self._json({"ok": False, "error": "缺少 id"}, 400)
                    return
                ok, msg, _info = D.trash_purge(entry_id)
                self._json({"ok": True, "message": msg} if ok
                           else {"ok": False, "error": msg})
                return
            if path == "/api/trash/empty":
                # ids 给了就只清这几条，不给就整个清空
                ids = body.get("ids")
                if ids is not None and not isinstance(ids, list):
                    self._json({"ok": False, "error": "ids 必须是数组"}, 400)
                    return
                n = D.trash_purge_all(ids)
                self._json({"ok": True, "message": "已清空回收站（%d 项）" % n,
                            "info": {"purged": n}})
                return
            if path == "/api/reset":
                ok, msg, info = handle_reset(body)
                self._json({"ok": True, "message": msg, "info": info or {}} if ok
                           else {"ok": False, "error": msg})
                return
            if path == "/api/open-folder":
                ok, msg, info = handle_open_folder(body)
                self._json({"ok": True, "message": msg, "info": info or {}} if ok
                           else {"ok": False, "error": msg})
                return
            self._json({"ok": False, "error": "未知接口"}, 404)
        except Exception as exc:
            log("POST %s 出错：%r" % (path, exc))
            self._json({"ok": False, "error": str(exc)}, 500)

    def _start_job(self, body):
        args = {
            "book": body.get("book"),
            "chapters": body.get("chapters") or "",
            "force": bool(body.get("force")),
            "annotate_only": bool(body.get("annotate_only")),
            "skip_annotate": bool(body.get("skip_annotate")),
            # 音色闸门逃生口：默认严格拦截，显式传 allow_fallback 才放行（借用旁白音色）
            "allow_fallback": bool(body.get("allow_fallback")),
        }
        if body.get("tempo") not in (None, ""):
            args["tempo"] = body.get("tempo")
        with inject_llm_env():
            text = M.tool_start_job(args)
        m = re.search(r"job_id：(\S+)", text)
        if m:
            self._json({"ok": True, "job_id": m.group(1), "message": text})
        else:
            self._json({"ok": False, "error": text}, 400)


def find_port(host, prefer):
    """端口被占用就往后找，别让用户去改配置。"""
    for port in range(prefer, prefer + 20):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind((host, port))
                return port
            except OSError:
                continue
    raise SystemExit("[FATAL] %d-%d 端口都被占用" % (prefer, prefer + 20))


def main():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    host = "127.0.0.1"
    # 8765 常被 IDE 的沙箱进程占用，默认换一个不容易撞的端口
    prefer = int(os.environ.get("B2A_PORT") or 8788)
    open_browser = True
    argv = sys.argv[1:]
    for i, a in enumerate(argv):
        if a == "--port" and i + 1 < len(argv):
            prefer = int(argv[i + 1])
        elif a == "--host" and i + 1 < len(argv):
            host = argv[i + 1]
        elif a == "--no-browser":
            open_browser = False

    port = find_port(host, prefer)
    if port != prefer:
        # 静默换端口会让人以为「程序没起来」：浏览器还开着旧地址，连到的是别的程序
        log("=" * 62)
        log("[WARN] 端口 %d 已被其他程序占用，本次改用 %d" % (prefer, port))
        log("[WARN] 请访问 http://%s:%d/ ，不要用旧地址" % (host, port))
        log("=" * 62)
    url = "http://%s:%d/" % (host, port)
    httpd = ThreadingHTTPServer((host, port), Handler)
    httpd.daemon_threads = True

    log("Book2Audio Web 控制台")
    log("项目根目录 %s" % ROOT)
    log("监听 %s" % url)
    # 看实际生效的配置，而不是只看环境变量——Key 可能加密存在 data/llm.json 里
    _key, _src = llm_config.get_api_key()
    if _key:
        log("LLM Key：已配置（来源 %s，%s）" % (_src, llm_config.mask(_key)))
    else:
        log("提示：还没有 LLM Key，启动任务时标注会失败（请到设置页填写）")
    log("按 Ctrl+C 停止服务")

    if open_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        log("收到中断，正在关闭…")
    finally:
        httpd.server_close()
        log("已停止")


if __name__ == "__main__":
    main()
