#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""LLM 配置的唯一解析入口。

为什么必须单独一个模块
----------------------
api_key 有三个消费方，各自读配置必然分裂：

    annotate_llm.py   真正发请求的，原来只认环境变量和 --api-key
    mcp_server.py     启动任务前做前置校验
    web/server.py     设置页读写、连接测试

之前就踩过：设置页把 Key 加密写进 `data/llm.json`，Web 界面显示「已配置」，
但 Agent 侧 `mcp_server` 只查环境变量，直接拒绝启动并报「没有 LLM_API_KEY」。
这类不一致在联调时极难定位——两边都在说实话，只是看的不是同一个地方。

解析顺序只在这里定义一次：

    环境变量 LLM_API_KEY
      > data/llm.json 的 api_key_dpapi（DPAPI 密文，绑定当前 Windows 账户）
      > data/llm.json 的 api_key（旧版明文，向后兼容）

所有入口一律调 get_*()，禁止再自己读 os.environ 或 llm.json。
"""
import base64
import json
import os

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
CFG_PATH = os.path.join(ROOT, "data", "llm.json")


# ------------------------------------------------------------------ 读写

def read_config():
    try:
        with open(CFG_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_config(cfg):
    os.makedirs(os.path.dirname(CFG_PATH), exist_ok=True)
    tmp = CFG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, CFG_PATH)


# ------------------------------------------------------------------ DPAPI

def _blob_cls():
    import ctypes
    from ctypes import wintypes

    class BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD),
                    ("pbData", ctypes.POINTER(ctypes.c_char))]
    return BLOB


def dpapi_encrypt(text):
    """DPAPI 加密，密钥由 Windows 绑定「当前用户 + 当前机器」。

    返回 None 表示不可用（非 Windows 或调用失败），由调用方决定降级。
    密文即使被提交到公开仓库，换台机器也解不开。
    """
    if os.name != "nt" or not text:
        return None
    try:
        import ctypes

        blob = _blob_cls()
        raw = text.encode("utf-8")
        buf = ctypes.create_string_buffer(raw, len(raw))
        src = blob(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
        dst = blob()
        if not ctypes.windll.crypt32.CryptProtectData(
                ctypes.byref(src), None, None, None, None, 0, ctypes.byref(dst)):
            return None
        try:
            out = ctypes.string_at(dst.pbData, dst.cbData)
        finally:
            ctypes.windll.kernel32.LocalFree(dst.pbData)
        return base64.b64encode(out).decode("ascii")
    except Exception:
        return None


def dpapi_decrypt(token):
    if os.name != "nt" or not token:
        return None
    try:
        import ctypes

        blob = _blob_cls()
        raw = base64.b64decode(token)
        buf = ctypes.create_string_buffer(raw, len(raw))
        src = blob(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
        dst = blob()
        if not ctypes.windll.crypt32.CryptUnprotectData(
                ctypes.byref(src), None, None, None, None, 0, ctypes.byref(dst)):
            return None
        try:
            out = ctypes.string_at(dst.pbData, dst.cbData)
        finally:
            ctypes.windll.kernel32.LocalFree(dst.pbData)
        return out.decode("utf-8")
    except Exception:
        return None


# ------------------------------------------------------------------ 取值

def get_api_key():
    """返回 (key, source)，source ∈ env / file-dpapi / file-plain / none。

    注意：解不开密文（换了机器或用户）时**不抛异常**，而是继续尝试旧版明文，
    最后返回空——调用方据此给出「需要重新填写」的提示，而不是崩掉整个任务。
    """
    env = (os.environ.get("LLM_API_KEY") or "").strip()
    if env:
        return env, "env"

    cfg = read_config()
    token = str(cfg.get("api_key_dpapi") or "").strip()
    if token:
        plain = dpapi_decrypt(token)
        if plain:
            return plain, "file-dpapi"

    legacy = str(cfg.get("api_key") or "").strip()
    if legacy:
        return legacy, "file-plain"
    return "", "none"


def get_base_url():
    return (os.environ.get("LLM_BASE_URL") or read_config().get("base_url") or "").strip()


def get_model():
    return (os.environ.get("LLM_MODEL") or read_config().get("model") or "").strip()


def mask(key):
    if not key:
        return ""
    return "****" if len(key) <= 8 else key[:3] + "****" + key[-4:]


def describe():
    """一行摘要，供日志与 UI 复用。"""
    key, source = get_api_key()
    return {
        "has_key": bool(key),
        "source": source,
        "hint": mask(key),
        "base_url": get_base_url(),
        "model": get_model(),
    }


if __name__ == "__main__":
    # 直接跑一下看当前解析到哪一层，排查「为什么说没 Key」时很有用
    info = describe()
    print("配置文件：", CFG_PATH)
    print("  exists :", os.path.isfile(CFG_PATH))
    print("  api_key           :", "有" if read_config().get("api_key") else "无")
    print("  api_key_dpapi     :", "有" if read_config().get("api_key_dpapi") else "无")
    print("生效来源：", info["source"])
    print("  key    :", info["hint"] or "（空）")
    print("  base   :", info["base_url"] or "（空）")
    print("  model  :", info["model"] or "（空）")
