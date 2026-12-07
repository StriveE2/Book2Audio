# -*- coding: utf-8 -*-
"""项目路径唯一定义处。

以前 outputs/ 下的路径在十几个脚本里各写一遍，改一次目录要改十几处，
迟早漏掉其中某一个——「文件放到哪儿了」就成了没人能回答的问题。
现在统一到这里：后端（web/server.py）和内核脚本都从这里取，要挪目录只改这一处。

目录分工（详见 docs/项目布局规范.md）：

  data/     输入与配置，人工维护，git 追踪
  outputs/  产物，机器生成，不入 git
  logs/     运行日志与告警
  scripts/  标注剧本（章节级）
  tools/    内核脚本
  web/      Web 控制台
"""
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOLS = os.path.join(ROOT, "tools")
WEB = os.path.join(ROOT, "web")

# ---------- 输入与配置（data/）----------
DATA = os.path.join(ROOT, "data")
BOOKS_DIR = os.path.join(DATA, "books")       # 每本书一个目录
CAST_FILE = os.path.join(DATA, "cast.json")   # 音色规格，各书共用
LLM_FILE = os.path.join(DATA, "llm.json")     # LLM 配置（DPAPI 加密）
VOICES_DIR = os.path.join(DATA, "voices")      # 历史参考样本，不参与生产

# ---------- 产物（outputs/）----------
OUTPUTS = os.path.join(ROOT, "outputs")
FINAL_DIR = os.path.join(OUTPUTS, "final")              # 成品 mp3/srt/lrc
AUDIOBOOK_DIR = os.path.join(OUTPUTS, "qwen_audiobook")  # 章节中间产物
CAST_OUT = os.path.join(OUTPUTS, "cast")                # 参考音色，按书分目录
BGM_DIR = os.path.join(OUTPUTS, "bgm")                  # BGM 素材
STATE_DIR = os.path.join(OUTPUTS, "_state")              # 章节进度
JOBS_DIR = os.path.join(OUTPUTS, "_jobs")                # 任务记录
TRASH_DIR = os.path.join(OUTPUTS, "_trash")              # 回收站
ARCHIVE_DIR = os.path.join(OUTPUTS, "_archive")          # 归档

# ---------- 运行痕迹（logs/、scripts/）----------
LOGS = os.path.join(ROOT, "logs")
JOBS_LOGS = os.path.join(LOGS, "jobs")
ALERTS_DIR = os.path.join(LOGS, "alerts")
SCRIPTS_DIR = os.path.join(ROOT, "scripts")

# ---------- 目录用途 ----------
# 设置页的「目录结构」区块直接显示这张表：界面上的说明和代码里的路径同源。
LAYOUT = [
    {"path": "data", "kind": "输入", "desc": "书稿、音色规格、LLM 配置等人工维护的输入"},
    {"path": "data/books/<书名>", "kind": "输入", "desc": "正文、分章、人物统计、选角计划"},
    {"path": "data/cast.json", "kind": "配置", "desc": "音色规格（描述与基频区间），各书共用"},
    {"path": "outputs/final/<书名>", "kind": "产物", "desc": "成品 mp3/srt/lrc —— 成品库读它"},
    {"path": "outputs/qwen_audiobook/<书名>", "kind": "产物", "desc": "章节中间产物（合成输出）"},
    {"path": "outputs/cast/<书名>", "kind": "产物", "desc": "参考音色 wav 与实测基频 —— 音色库读它"},
    {"path": "outputs/bgm", "kind": "素材", "desc": "BGM 素材"},
    {"path": "outputs/_state", "kind": "状态", "desc": "章节进度 —— 书目页读它"},
    {"path": "outputs/_jobs", "kind": "状态", "desc": "任务记录 —— 任务页读它"},
    {"path": "outputs/_trash", "kind": "状态", "desc": "回收站，保留 7 天"},
    {"path": "outputs/_archive", "kind": "归档", "desc": "手工归档，不参与生产"},
    {"path": "scripts/<书名>", "kind": "产物", "desc": "标注剧本（章节级）"},
    {"path": "logs/jobs", "kind": "日志", "desc": "任务运行日志"},
    {"path": "logs/alerts", "kind": "日志", "desc": "告警记录（只读展示）"},
]

