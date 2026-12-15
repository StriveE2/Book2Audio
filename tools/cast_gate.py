#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""选角闸门与「在册角色（roster）」判定的唯一来源。

为什么要单独一个模块
--------------------
「这本书的音色是否齐全」这件事有两个消费方：

    web/server.py        preflight(开始任务前的检查) / cast_payload(选角页数据)
    tools/mcp_server.py  tool_start_job(真正 spawn 合成任务之前的硬闸门)

两边各写一份判定必然分裂——Web 说「齐了」、Agent 侧说「缺音色」，联调时极难定位。
而 server.py 已经 import 了 mcp_server，反向 import 会成环。于是把**纯数据判定**
抽到这里：只依赖 paths + json + os，绝不 import web.server / mcp_server。

对外接口：
    is_plausible_role(name) -> bool   过滤 NER 噪声（如果/一会儿/跟林深…）
    roster_roles(book)      -> list   本书真正需要音色的角色（含旁白变体）
    gate_status(book)       -> dict   闸门判定：缺设计 / 缺音色 wav / 未确认
    infer_identity(...)              性别/年龄推断（供 auto_design 复用）
    f0_range(gender, age_cat)        按性别×年龄给合理基频区间
    narrator_name() / narrator_text() 旁白变体名与配音文本
"""
import json
import os
import re

import paths as P

# ------------------------------------------------------------------ 常量

# 合成时旁白实际用的是「清朗」变体（见 tools/qwen3_audiobook.py 的 NARRATOR_VARIANT）。
# 剧本里标注的角色名是「旁白」，但真正要生成/确认音色的是这个变体。
NARRATOR_ROLE = "旁白"
NARRATOR_VARIANT = "旁白_b_清朗"

# 与 qwen3_audiobook.NARRATOR_TEXT 保持一致；优先从源文件读取，读不到用这份兜底，
# 避免为了一个字符串 import 会拉起 torch 的重模块。
_DEFAULT_NARRATOR_TEXT = (
    "傍晚的风从街口吹过来，路灯一盏接一盏亮起，远处传来零星的脚步声。")

# 明确是虚词/短语（整词命中即判噪声）。真实人名不会命中这些。
_STOPWORDS = {
    "如果", "或者", "这句话", "这话", "一会儿", "突然", "于是", "但是",
    "只能", "闻言", "嘴里", "开口", "无奈", "赶忙", "这样", "那样",
    "此时", "现在", "然后", "因为", "所以", "可是", "不过", "而且",
    "已经", "还是", "就是", "只是", "一边", "这里", "那里", "心中",
    "心里", "眼中", "脸上", "声音", "目光", "似乎", "仿佛", "终于",
    "立刻", "马上", "顿时", "忽然", "急忙", "赶紧", "接着", "随即",
}

# 以这些字开头的，多是「介词/动作 + 人名」拼出来的噪声片段（跟林深/听林深…）
_BAD_START = set("跟和与对被把给在向听看见让叫冲朝往对替为随同")

# 以这些字结尾的，多是「人名 + 言说/心理动词」拼出来的噪声（林深想/林深说/林深知…）
_BAD_END = set("想说问知道着了看过完起来去")

# 亲属/称谓 → 性别（按结尾字判定，避免「孙悦」因含「孙」被误判成男）
_FEMALE_KIN_SUFFIX = set("妈姨姑婶奶婆姐妹嫂妻女")
_MALE_KIN_SUFFIX = set("爸父爹叔伯爷公哥弟舅")

# 常见名字用字 → 性别（只作辅助，命中越多越可信）
_FEMALE_NAME_CHARS = set("莹琪雪娜婷丽芳娟静敏燕霞玲苗悦婉倩薇萍媛玉琳欣怡雅莉妍妮朵柔洁梅兰")
_MALE_NAME_CHARS = set("军伟强刚勇峰涛磊明华建国河山林岩声顺远博奇水杰森武浩东亮斌鹏辉")

# 性别 × 年龄 → 基频区间（Hz）。全部落在 60–400 之间且 lo < hi。
_F0_TABLE = {
    ("male", "teen"): (180, 240),
    ("male", "adult"): (100, 140),
    ("male", "old"): (85, 115),
    ("female", "teen"): (240, 320),
    ("female", "adult"): (175, 225),
    ("female", "old"): (150, 195),
}

# 只有类别、没有具体年龄时，写进 cast.json 的代表年龄（用来落 instruct 分档）
_AGE_REP = {"teen": 16, "adult": 35, "old": 65}

_BAD_NAME_CHARS = re.compile(r"[^0-9A-Za-z\u4e00-\u9fa5_\-（）() ·]+")


# ------------------------------------------------------------------ 基础读写

def safe_book_name(name):
    """书名要当目录名用，必须挡掉 .. / \\ : 之类。与 web/server.py 同义。"""
    name = _BAD_NAME_CHARS.sub("", (name or "").strip()).strip(". ")
    return name[:60]


def _read_json(path, default):
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data
    except (OSError, ValueError):
        return default


def _books_dir():
    return P.BOOKS_DIR


def load_plan(book):
    """读 data/books/<书>/cast_plan.json（人工确认结果）。"""
    d = _read_json(os.path.join(_books_dir(), safe_book_name(book), "cast_plan.json"), {})
    return d if isinstance(d, dict) else {}


def load_cast():
    """读 data/cast.json（音色设计规格）。只读，不在这里写盘。"""
    d = _read_json(P.CAST_FILE, {}) or {}
    if not isinstance(d, dict):
        d = {}
    d.setdefault("voices", [])
    return d


def script_role_counts(book):
    """从已标注剧本统计每角色真实出场的段数（只认 chapterNNN.txt）。"""
    d = os.path.join(P.SCRIPTS_DIR, safe_book_name(book))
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


def first_line_of(book, role):
    """取该角色在剧本里第一句台词，用作 auto design 的 sample。取不到返回空串。"""
    d = os.path.join(P.SCRIPTS_DIR, safe_book_name(book))
    if not os.path.isdir(d) or not role:
        return ""
    for name in sorted(os.listdir(d)):
        if not re.fullmatch(r"chapter\d{3}\.txt", name):
            continue
        try:
            with open(os.path.join(d, name), encoding="utf-8") as fh:
                for raw in fh:
                    if raw.startswith("#") or not raw.strip():
                        continue
                    parts = raw.split("|")
                    if parts[0].strip() == role and len(parts) > 1:
                        text = parts[1].strip()
                        if text:
                            return text
        except OSError:
            continue
    return ""


def cast_wav_info():
    """角色 → 参考音色状态，按书分组。与 web/server.py:cast_wav_info 同义。

    返回 {角色: {"books": {书名: {size, mtime, f0, ok}}, "flat": {...}}}
    """
    out = {}
    cast_out = P.CAST_OUT

    def _add(role, book, path):
        try:
            st = os.stat(path)
        except OSError:
            return
        slot = out.setdefault(role, {"books": {}, "flat": {}})
        slot["books"][book] = {
            "size": st.st_size,
            "mtime": None,
        }

    if os.path.isdir(cast_out):
        for name in sorted(os.listdir(cast_out)):
            p = os.path.join(cast_out, name)
            if os.path.isdir(p):
                if name.startswith("."):
                    continue
                book = name
                sel = _read_json(os.path.join(p, "selection.json"), {}) or {}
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
                role = os.path.splitext(name)[0]
                _add(role, "", p)
    sel = _read_json(os.path.join(cast_out, "selection.json"), {}) or {}
    for role, v in sel.items():
        if role in out and isinstance(v, dict):
            out[role]["flat"]["f0"] = v.get("f0")
            out[role]["flat"]["ok"] = v.get("ok")
    return out


def wav_of(wavs, role, book=""):
    """取某本书里某角色的音色状态。

    闸门判定必须**按书隔离**：只用本书目录的 wav（外加旧结构 outputs/cast/<角色>.wav
    与归档），绝不借用别的书的目录。否则 A 书缺某个角色、却因 B 书有同名 wav 被误判
    「已有音色」，闸门形同虚设（测试夹具尤其容易踩到）。
    """
    slot = (wavs or {}).get(role) or {}
    books = slot.get("books") or {}
    if book and book in books:
        return books[book]
    if slot.get("flat"):
        return slot["flat"]
    return {}


# ------------------------------------------------------------------ 噪声过滤

def is_plausible_role(name):
    """判断一个字符串像不像「真实角色名」，用于剔除 NER 噪声。

    真实书名回归样本：如果/一会儿/突然/跟林深/跟苏晚/或者/林深想/林深知/这句话/林深问
    必须被剔除；林深/苏晚/周大海/高振国/舅妈/干爸/大舅/小陈/高雪/周正声/小姨/外公/
    陈川/冯志远/马强/赵峰/祝兰/纪婉清/老爷子/小虎/马安琳/王平/邓志远/王阿姨/于清河
    必须保留。
    """
    n = (name or "").strip()
    if not n:
        return False
    # 角色名长度：真实人物一般 1–4 字（含「王阿姨」这类三字称谓）
    if len(n) < 1 or len(n) > 4:
        return False
    # 整词是虚词/短语
    if n in _STOPWORDS:
        return False
    # 含明显的虚词片段（如「如果」里嵌在更长的噪声里）
    for w in ("如果", "或者", "这句话", "一会儿", "突然", "于是", "但是"):
        if w in n:
            return False
    # 介词/动作 + 人名（跟林深、听林深…）
    if n[0] in _BAD_START:
        return False
    # 人名 + 言说/心理动词（林深想、林深知…）
    if n[-1] in _BAD_END:
        return False
    return True


# ------------------------------------------------------------------ 性别/年龄推断

def narrator_name():
    return NARRATOR_VARIANT


def narrator_text():
    """取 qwen3_audiobook.NARRATOR_TEXT。优先解析源文件，避免 import torch。"""
    path = os.path.join(P.TOOLS, "qwen3_audiobook.py")
    try:
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        m = re.search(r'^NARRATOR_TEXT\s*=\s*"([^"]*)"', text, re.M)
        if m and m.group(1).strip():
            return m.group(1).strip()
    except OSError:
        pass
    return _DEFAULT_NARRATOR_TEXT


def age_category(age_val, default="adult"):
    """把「年龄值」归到 teen / adult / old 三档。"""
    if isinstance(age_val, str) and age_val.strip() in ("teen", "adult", "old"):
        return age_val.strip()
    try:
        n = int(str(age_val).strip())
    except (TypeError, ValueError):
        return default
    if n < 18:
        return "teen"
    if n >= 55:
        return "old"
    return "adult"


def guess_gender(role, kind=""):
    """按称谓词表 + 名字用字推断性别，返回 'male' / 'female' / ''（未知）。

    只做「结尾/整词」的亲属判定，避免「孙悦」因含「孙」被误判。
    """
    role = (role or "").strip()
    if not role:
        return ""
    if "旁白" in role or kind == "旁白":
        return "male"
    # ① 亲属/称谓：看结尾字
    if role[-1] in _FEMALE_KIN_SUFFIX:
        return "female"
    if role[-1] in _MALE_KIN_SUFFIX:
        return "male"
    # ② 名字用字投票
    f = sum(1 for ch in role if ch in _FEMALE_NAME_CHARS)
    m = sum(1 for ch in role if ch in _MALE_NAME_CHARS)
    if f > m:
        return "female"
    if m > f:
        return "male"
    return ""


def infer_identity(role, plan_entry=None, narrator=False):
    """推断一个角色的性别/年龄/身份。

    优先级：① cast_plan 已有值（人工填的，绝不覆盖）② 亲属/称谓词表
            ③ 名字用字词表 ④ 仍未知 → adult/male 兜底并标 gender_guess。

    返回 {gender, age_cat, age_num, kind, gender_guess}
    """
    plan_entry = plan_entry or {}
    kind = str(plan_entry.get("kind") or "").strip()
    if not kind and (narrator or (role or "").strip() == NARRATOR_VARIANT):
        kind = "旁白"

    gender_guess = False
    gender = str(plan_entry.get("gender") or "").strip().lower()
    if gender not in ("male", "female"):
        g = guess_gender(role, kind)
        if g:
            gender = g
        else:
            gender = "male"
            gender_guess = True
    else:
        # 人工填过性别，不算推测
        plan_entry_gender = plan_entry.get("gender")
        gender_guess = bool(plan_entry.get("gender_guess")) and not plan_entry_gender

    # 年龄
    plan_age = plan_entry.get("age")
    if plan_age not in (None, ""):
        cat = age_category(plan_age)
        try:
            num = int(str(plan_age).strip())
        except (TypeError, ValueError):
            num = _AGE_REP[cat]
    else:
        cat = "adult"
        num = _AGE_REP["adult"]

    return {"gender": gender, "age_cat": cat, "age_num": num,
            "kind": kind, "gender_guess": gender_guess}


def f0_range(gender, age_cat):
    """按性别×年龄给基频区间，保证落在 60–400 且 lo < hi。"""
    lo, hi = _F0_TABLE.get((gender, age_cat), _F0_TABLE[("male", "adult")])
    lo = max(60, min(400, lo))
    hi = max(60, min(400, hi))
    if lo >= hi:
        hi = min(400, lo + 20)
    return [lo, hi]


_INSTRUCT_TEMPLATES = {
    ("male", "teen"): "十三四岁少年的声音，清亮干净，略带稚嫩但懂事，语气真挚自然，情绪自然",
    ("male", "adult"): "三十多岁的成熟男性声音，音色沉稳清晰，语速平稳，富有生活感，情绪克制自然",
    ("male", "old"): "六十多岁的老年男性声音，嗓音浑厚略带沙哑，语速偏缓，语气苍劲，情绪自然",
    ("female", "teen"): "十几岁少女的声音，清甜明亮，略带稚嫩，语气真挚自然，情绪自然",
    ("female", "adult"): "三十岁左右的成熟女性声音，音色柔和温润，语速平稳，语气亲和，情绪自然",
    ("female", "old"): "六十多岁的老年女性声音，嗓音温厚和缓，语速偏慢，语气慈和，情绪自然",
}


def build_instruct(gender, age_cat, kind="", role=""):
    """按性别×年龄分档生成具体可读的 instruct，不写占位词。"""
    base = _INSTRUCT_TEMPLATES.get((gender, age_cat),
                                   _INSTRUCT_TEMPLATES[("male", "adult")])
    if kind and kind not in ("旁白", "") and kind in ("群演", "次要"):
        base = base + "，音色普通不抢戏"
    return base


# ------------------------------------------------------------------ roster

def _make_entry(role, speech, lines, mention, plan, voices, wavs, book,
                kind=None, narrator=False):
    p = plan.get(role) if isinstance(plan, dict) else None
    p = p if isinstance(p, dict) else {}
    v = voices.get(role)
    v = v if isinstance(v, dict) else {}
    w = wav_of(wavs, role, book)
    row_kind = str(p.get("kind") or "").strip() or (kind or "")
    if not row_kind and narrator:
        row_kind = "旁白"
    return {
        "name": role,
        "speech": int(speech or 0),
        "lines": int(lines or 0),
        "mention": int(mention or 0),
        "gender": p.get("gender") or v.get("gender") or "",
        "age": p.get("age") if p.get("age") not in (None, "") else v.get("age", ""),
        "kind": row_kind,
        "gender_guess": bool(p.get("gender_guess")),
        "confirmed": isinstance(plan.get(role), dict) if isinstance(plan, dict) else False,
        "voice_ok": bool(p.get("voice_ok")),
        "in_cast": bool(v),
        "has_wav": bool(w),
        "wav_size": w.get("size") or 0,
        "f0": w.get("f0"),
        "f0_ok": w.get("ok"),
        "narrator": bool(narrator),
        "roster": True,
    }


def roster_roles(book):
    """本书真正需要音色的角色（roster）。

    来源：characters.json 里 speech>0 的角色 ∪ 剧本里出现过的说话人（后者已在标注阶段
    由 LLM 判为真实说话人，最可信）。用 is_plausible_role 过滤 NER 噪声。
    另外旁白一定需要音色：以 kind="旁白" 体现一条「旁白_b_清朗」需求。
    """
    name = safe_book_name(book)
    chars = _read_json(os.path.join(_books_dir(), name, "characters.json"), []) or []
    if not isinstance(chars, list):
        chars = []
    plan = load_plan(name)
    cfg = load_cast()
    voices = {v.get("role"): v for v in cfg.get("voices", []) if isinstance(v, dict)}
    spoken = script_role_counts(name)
    wavs = cast_wav_info()

    # 收集候选人：characters(speech>0) ∪ 剧本说话人（映射到普通角色）
    candidates = {}
    for c in chars:
        if not isinstance(c, dict):
            continue
        role = (c.get("name") or "").strip()
        if not role or not is_plausible_role(role):
            continue
        if (c.get("speech") or 0) > 0:
            candidates.setdefault(role, {"speech": 0, "mention": 0})
            candidates[role]["speech"] = max(candidates[role]["speech"],
                                             int(c.get("speech") or 0))
            candidates[role]["mention"] = max(candidates[role]["mention"],
                                              int(c.get("mention") or 0))
    for role, n in spoken.items():
        if role in (NARRATOR_ROLE, NARRATOR_VARIANT):
            continue
        if not is_plausible_role(role):
            continue
        slot = candidates.setdefault(role, {"speech": 0, "mention": 0})
        slot["speech"] = slot.get("speech", 0)
        slot["mention"] = slot.get("mention", 0)

    roster = []
    for role in candidates:
        roster.append(_make_entry(
            role, candidates[role].get("speech", 0), spoken.get(role, 0),
            candidates[role].get("mention", 0), plan, voices, wavs, name))

    # 旁白：合成必用，务必进 roster（用真实生成/确认的变体名）
    nlines = spoken.get(NARRATOR_ROLE, 0)
    roster.append(_make_entry(NARRATOR_VARIANT, 0, nlines, 0, plan, voices, wavs,
                              name, kind="旁白", narrator=True))

    roster.sort(key=lambda r: (-r["lines"], -r["speech"], -r["mention"], r["name"]))
    return roster


def roster_names(book):
    return {r["name"] for r in roster_roles(book)}


def gate_status(book, roster=None):
    """闸门判定：每个 roster 角色都要「有 cast.json 设计 + 有 wav + plan.voice_ok=true」。

    每个角色只落进一个桶（缺设计 > 缺音色 > 未确认），方便给用户一句说清的话。
    返回 {ok, roster, missing_design, missing_wav, unconfirmed}
    """
    roster = roster if roster is not None else roster_roles(book)
    missing_design, missing_wav, unconfirmed = [], [], []
    for r in roster:
        if not r.get("in_cast"):
            missing_design.append(r["name"])
        elif not r.get("has_wav"):
            missing_wav.append(r["name"])
        elif not r.get("voice_ok"):
            unconfirmed.append(r["name"])
    ok = not (missing_design or missing_wav or unconfirmed)
    return {
        "ok": ok,
        "roster": roster,
        "missing_design": missing_design,
        "missing_wav": missing_wav,
        "unconfirmed": unconfirmed,
    }
