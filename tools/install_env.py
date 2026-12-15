#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Book2Audio 首次安装：安装依赖并做导入自检。

由 首次安装.bat 在创建好 envs\\qwen3tts 之后调用。本脚本只负责：

  1) 用 tools\\uv.exe 安装 requirements.txt（含 CUDA 12.8 索引）；
  2) 验证关键依赖能否导入；
  3) 打印后续步骤（下模型、配 Key、启动）。

它**不负责**创建 venv（交给 bat 里的 uv）也**不下载模型**——模型请在
Web「设置」页点下载，避免大文件在安装脚本里卡死。

用法：
    envs\\qwen3tts\\Scripts\\python.exe -u tools\\install_env.py
"""
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
UV = os.path.join(HERE, "uv.exe")
VENV_PY = os.path.join(ROOT, "envs", "qwen3tts", "Scripts", "python.exe")
REQ = os.path.join(ROOT, "requirements.txt")
REQ_LOCK = os.path.join(ROOT, "requirements.lock.txt")

# 关键依赖：任一导入失败都说明环境没装对。
CHECK_MODULES = [
    "torch", "torchaudio", "transformers", "soundfile", "librosa",
    "numpy", "scipy", "qwen_tts", "accelerate", "safetensors",
    "huggingface_hub",
]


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


def install_deps():
    """用 uv 安装 requirements.txt。输出直接透传到控制台，便于看进度。"""
    head("安装依赖")
    cmd = [UV, "pip", "install", "-r", REQ, "--python", VENV_PY]
    print("  执行：" + " ".join(cmd))
    print("  首次安装约 7.7 GB，视网络可能较久……\n")
    try:
        rc = subprocess.run(cmd).returncode
    except OSError as exc:
        bad("无法启动 uv.exe：" + str(exc))
        return 1
    if rc != 0:
        bad("依赖安装失败（uv 退出码 %d）" % rc)
        print("\n  可能原因：")
        print("   - 网络无法访问 PyPI / PyTorch 源，或有代理未设置；")
        print("   - 版本冲突：改用锁文件复现整套环境：")
        if os.path.isfile(REQ_LOCK):
            print("       tools\\uv.exe pip install -r requirements.lock.txt --python envs\\qwen3tts\\Scripts\\python.exe")
        else:
            print("       （仓库内未找到 requirements.lock.txt）")
        return 1
    ok("依赖安装完成")
    return 0


def verify_imports():
    """在 venv 里逐个导入关键包，报告版本。"""
    head("导入自检")
    code = (
        "import importlib, sys\n"
        "mods = %r\n"
        "bad = []\n"
        "for m in mods:\n"
        "    try:\n"
        "        mod = importlib.import_module(m)\n"
        "        v = getattr(mod, '__version__', '?')\n"
        "        print('  [ OK ] %%s %%s' %% (m, v))\n"
        "    except Exception as e:\n"
        "        bad.append(m)\n"
        "        print('  [FAIL] %%s -> %%r' %% (m, e))\n"
        "try:\n"
        "    import torch\n"
        "    print('  [INFO] CUDA available: %%s' %% torch.cuda.is_available())\n"
        "except Exception:\n"
        "    pass\n"
        "sys.exit(1 if bad else 0)\n"
    ) % (CHECK_MODULES,)
    proc = subprocess.run([VENV_PY, "-c", code])
    if proc.returncode != 0:
        bad("有依赖导入失败，见上面 [FAIL] 行")
        return 1
    ok("全部关键依赖可导入")
    return 0


def main():
    head("Book2Audio 首次安装")
    print("  项目根目录：" + ROOT)

    if not os.path.isfile(REQ):
        bad("找不到 requirements.txt，目录结构不完整")
        return 1
    if not os.path.isfile(VENV_PY):
        bad("找不到 envs\\qwen3tts\\Scripts\\python.exe")
        print("        请用 首次安装.bat 运行（它会先创建 venv），不要直接用系统 Python。")
        return 1

    if install_deps() != 0:
        return 1
    if verify_imports() != 0:
        return 1

    head("完成")
    print("  环境已就绪。接下来：")
    print("  1) 双击 启动Web控制台.bat 启动服务（浏览器打开 http://127.0.0.1:8788/）")
    print("  2) 进「设置」页下载 3 个模型权重（合计 12.7 GB）")
    print("  3) 在同一页填 LLM 的 Base URL / 模型 / API Key，点「测试连接」")
    print("  4) 到「书目」页放一本书、解析、开始制作")
    print("\n  若之后项目目录被改名/搬动，运行 修复环境.bat 修一下 venv 路径即可。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
