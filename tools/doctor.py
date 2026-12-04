#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Book2Audio 环境自检与自动修复。

解决什么
--------
venv 里存着 base python 的**绝对路径**（pyvenv.cfg 的 home）。项目目录一改名，
这条路径就失效，报错却完全指不到原因：
  - 旧式 uv trampoline：`uv trampoline failed to spawn Python child process`
  - 直接跑：`No Python at 'D:\\...'`
以前的结论是「只能重建 venv」，于是要重装几个 GB 的 torch。实测（uv 0.13.10 +
CPython 3.10）后发现这个结论是错的：

  1. 新版 uv 生成的 Scripts/python.exe（约 260KB）**不再内嵌 venv 自身路径**，
     整个 venv 目录改名后仍能正常工作（sys.prefix 自动跟随）；
  2. 但 pyvenv.cfg 的 home **必须是绝对路径**，写成 `..\\..\\python\\...` 会直接
     报 No Python at；
  3. 所以真正会坏的只有「base python 的绝对路径」这一条线。

结论：项目改名后跑一次本脚本，把 home 指回项目内的 python/ 即可，不需要重装。
只有在 venv 的 launcher 本身是旧式（内嵌了路径）时，才需要用 uv 重建外壳——
那也是秒级操作，site-packages 原样保留。

用法
----
    python tools\\doctor.py            # 检查并自动修复
    python tools\\doctor.py --check    # 只检查不动手
    python tools\\doctor.py --deep     # 额外验证 torch / CUDA（慢）
"""
import glob
import json
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
VENV = os.path.join(ROOT, "envs", "qwen3tts")
VENV_PY = os.path.join(VENV, "Scripts", "python.exe")
PYVENV_CFG = os.path.join(VENV, "pyvenv.cfg")
UV = os.path.join(HERE, "uv.exe")
MCP_JSON = os.path.join(os.path.expanduser("~"), ".workbuddy", "mcp.json")

CHECK_ONLY = "--check" in sys.argv
DEEP = "--deep" in sys.argv
problems = []
fixed = []


def head(msg):
    print("\n" + "=" * 66)
    print("  " + msg)
    print("=" * 66)


def ok(msg):
    print("  [ OK ] " + msg)


def warn(msg):
    print("  [WARN] " + msg)


def bad(msg):
    print("  [FAIL] " + msg)
    problems.append(msg)


def done(msg):
    print("  [FIX ] " + msg)
    fixed.append(msg)


def run(exe, args, timeout=90, cwd=None):
    """跑一个命令，返回 (rc, 输出)。绝不抛异常——诊断脚本自己崩了最难查。"""
    try:
        p = subprocess.run([exe] + list(args), capture_output=True, text=True,
                           encoding="utf-8", errors="replace",
                           timeout=timeout, cwd=cwd)
        return p.returncode, ((p.stdout or "") + (p.stderr or "")).strip()
    except FileNotFoundError:
        return -2, "文件不存在"
    except subprocess.TimeoutExpired:
        return -3, "执行超时"
    except Exception as exc:
        return -1, repr(exc)


def read_cfg():
    if not os.path.isfile(PYVENV_CFG):
        return None
    try:
        with open(PYVENV_CFG, encoding="utf-8") as fh:
            return fh.read()
    except OSError:
        return None


def cfg_home(text):
    if not text:
        return None
    m = re.search(r"^home\s*=\s*(.+)$", text, re.M)
    return m.group(1).strip() if m else None


def write_home(home):
    text = read_cfg() or ""
    lines = [ln for ln in text.splitlines() if not ln.strip().lower().startswith("home")]
    lines.insert(0, "home = " + home)
    with open(PYVENV_CFG, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(lines) + "\n")


def find_base_python():
    """按可信度依次尝试：pyvenv.cfg 的 home → 项目内 python/ 下的解释器。"""
    home = cfg_home(read_cfg())
    if home:
        cand = os.path.join(home, "python.exe")
        if os.path.isfile(cand):
            return cand, "pyvenv.cfg"
    found = sorted(glob.glob(os.path.join(ROOT, "python", "cpython-*-windows-x86_64-none", "python.exe")))
    # 优先带完整版本号的目录（cpython-3.10.22-... 是真实安装，
    # cpython-3.10-... 常是空壳残留）
    found.sort(key=lambda p: p.count("."), reverse=True)
    if found:
        return found[0], "python/ 目录"
    return None, None


def python_alive(exe):
    rc, out = run(exe, ["-c", "import sys;print(sys.version.split()[0]);print(sys.prefix)"], timeout=30)
    return rc == 0, out


def main():
    head("Book2Audio 环境自检")
    print("  项目根目录：" + ROOT)
    print("  模式：" + ("只检查" if CHECK_ONLY else "检查并修复"))

    # ---------- 1. 基础存在性 ----------
    if not os.path.isdir(VENV):
        bad("找不到虚拟环境目录 envs\\qwen3tts")
        print("\n  这个目录是必需的。请确认项目完整，或按 README 重建环境。")
        return 1
    ok("虚拟环境目录存在")

    if not os.path.isfile(VENV_PY):
        bad("缺少 envs\\qwen3tts\\Scripts\\python.exe")
        return 1

    # ---------- 2. 解释器能否启动 ----------
    print("\n-- 解释器 --")
    alive, out = python_alive(VENV_PY)
    if alive:
        lines = [l for l in out.splitlines() if l.strip()]
        ok("venv 解释器可用（Python %s）" % (lines[0] if lines else "?"))
        if len(lines) > 1:
            print("         prefix: " + lines[1])
    else:
        bad("venv 解释器启动失败")
        tail = out.splitlines()[-1] if out else ""
        if tail:
            print("         报错：" + tail[:150])
        if "os error 32" in tail or "另一个程序" in tail or "being used" in tail:
            print("\n  提示：python.exe 正被占用（可能是 Web 服务还开着）。")
            print("        关掉那个窗口后重跑本脚本。")
            return 1
        if CHECK_ONLY:
            print("\n  去掉 --check 可自动修复。")
            return 1
        _repair_launcher()

        alive, out = python_alive(VENV_PY)
        if alive:
            ok("修复后解释器可用")
        else:
            bad("自动修复后仍无法启动，请检查上面的输出")
            return 1

    # ---------- 3. pyvenv.cfg 的 home ----------
    print("\n-- pyvenv.cfg --")
    home = cfg_home(read_cfg())
    base, source = find_base_python()
    if not home:
        bad("pyvenv.cfg 里没有 home 字段")
    elif os.path.isdir(home) and os.path.isfile(os.path.join(home, "python.exe")):
        ok("home 有效：" + home)
    else:
        bad("home 指向不存在的目录：" + home)
        if base and not CHECK_ONLY:
            write_home(os.path.dirname(base))
            done("已把 home 改写为：" + os.path.dirname(base))
            home = os.path.dirname(base)
        elif base:
            warn("可自动修复为：" + os.path.dirname(base))
        else:
            warn("项目内也没找到可用的 base python（python\\cpython-*\\python.exe）")

    print("         base python 来源：" + (source or "未找到"))

    # ---------- 4. site-packages 是否还在 ----------
    print("\n-- 依赖 --")
    sp = os.path.join(VENV, "Lib", "site-packages")
    if os.path.isdir(sp):
        pkgs = [d for d in os.listdir(sp) if os.path.isdir(os.path.join(sp, d))]
        ok("site-packages 存在，%d 个包目录" % len(pkgs))
    else:
        bad("缺少 Lib\\site-packages，环境需要重建")

    if DEEP:
        rc, out = run(VENV_PY, ["-c",
            "import torch;print(torch.__version__);print(torch.cuda.is_available())"], timeout=180)
        if rc == 0:
            lines = [l for l in out.splitlines() if l.strip()]
            ok("torch %s，CUDA %s" % (lines[0], lines[-1] if len(lines) > 1 else "?"))
        else:
            bad("torch 导入失败：" + (out.splitlines()[-1][:150] if out else ""))

    # ---------- 5. MCP 配置 ----------
    print("\n-- MCP 配置 --")
    if not os.path.isfile(MCP_JSON):
        warn("没有找到 ~/.workbuddy/mcp.json，跳过")
    else:
        try:
            with open(MCP_JSON, encoding="utf-8") as fh:
                conf = json.load(fh)
            srv = (conf.get("mcpServers") or {}).get("audiobook")
            if not srv:
                warn("mcp.json 里没有 audiobook 这一项")
            else:
                cmd = srv.get("command") or ""
                args = " ".join(srv.get("args") or [])
                stale = [p for p in (cmd, args) if p and not os.path.exists(p)]
                if not stale and ROOT.lower() in (cmd + args).lower():
                    ok("指向当前项目路径")
                else:
                    warn("mcp.json 里的路径不是当前目录：")
                    print("         " + cmd)
                    print("         需要改成：" + os.path.join(VENV, "Scripts", "python.exe"))
                    print("         （这个文件由客户端管理，脚本不自动改，改完要重启客户端）")
        except Exception as exc:
            warn("解析 mcp.json 失败：%r" % (exc,))

    # ---------- 6. 残留的硬编码路径 ----------
    print("\n-- 脚本里的硬编码路径 --")
    hits = []
    for name in ("run-book.cmd", "check-progress.cmd", "run-siddhartha.cmd"):
        p = os.path.join(ROOT, name)
        if not os.path.isfile(p):
            continue
        try:
            text = open(p, "rb").read().decode("utf-8", "ignore")
        except OSError:
            continue
        for ln in text.splitlines():
            if re.search(r"cd\s+/d\s+[a-z]:", ln, re.I):
                hits.append((name, ln.strip()))
    if hits:
        for name, ln in hits:
            warn("%s: %s" % (name, ln))
        print("         建议改成：cd /d \"%~dp0\"")
    else:
        ok("未发现写死的盘符路径")

    # ---------- 7. 总结 ----------
    head("结果")
    if not problems:
        print("  环境正常，可以直接用「启动Web控制台.bat」启动。")
        if fixed:
            print("  本次自动修复 %d 处：" % len(fixed))
            for f in fixed:
                print("   · " + f)
        return 0
    print("  发现 %d 个问题：" % len(problems))
    for p in problems:
        print("   · " + p)
    if fixed:
        print("  已自动修复 %d 处：" % len(fixed))
        for f in fixed:
            print("   · " + f)
    return 1


def _repair_launcher():
    """venv 的 python.exe 起不来时，重建 venv 外壳（保留 site-packages）。"""
    base, _ = find_base_python()
    if not base:
        bad("找不到 base python，无法重建 venv 外壳")
        return

    # 老 shim 的内嵌路径指向某个已不存在的目录
    stem = os.path.dirname(base)
    if os.path.dirname(PYVENV_CFG) and os.path.isfile(PYVENV_CFG):
        cur = cfg_home(read_cfg())
        if cur and not os.path.isdir(cur):
            if CHECK_ONLY:
                warn("home 失效：" + cur)
                return
            write_home(stem)
            done("先把 home 改回：" + stem)
            alive, _ = python_alive(VENV_PY)
            if alive:
                return

    if not os.path.isfile(UV):
        bad("缺少 tools\\uv.exe，无法重建 venv 外壳")
        print("         也可以手动执行：python -m venv --upgrade envs\\qwen3tts")
        return

    warn("尝试用 uv 重建 venv 外壳（site-packages 会保留）…")
    rc, out = run(UV, ["venv", "--allow-existing", "--python", base, VENV],
                  timeout=180, cwd=ROOT)
    if rc == 0:
        done("venv 外壳已重建")
    else:
        bad("uv 重建失败")
        for ln in out.splitlines()[-4:]:
            print("         " + ln[:150])


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
