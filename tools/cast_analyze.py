#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""角色分析引擎：从全书正文抽取每个角色的真实台词证据，交给大模型判性别/年龄/
身份/性格/音色，产出可直接用于音色设计的结论。

为什么必须有它：
    rules-only 的 cast_gate 只能靠「亲属称谓 + 名字用字」猜，猜不出性格、也读不到
    角色在书里到底怎么说话。多人有声书要「声音贴人物」，必须让大模型读原文台词。

分工（重要）：
    规则（cast_gate.roster_roles / is_plausible_role）只做「初筛」——把 NER 噪声剔掉、
    圈定出场角色；真正的分析一律由本模块调大模型完成。无 LLM Key 时才退回规则兜底。

数据落点：
    data/books/<书名>/cast_analysis.json  逐角色分析缓存（可重跑、可强制刷新）
    不写 characters.json（只读解析产物）。

命令行：
    python tools/cast_analyze.py --book "书名"            # 分析全书出场角色
    python tools/cast_analyze.py --book "书名" --only "林深,苏晚"
    python tools/cast_analyze.py --book "书名" --force    # 忽略缓存重跑
"""
import argparse
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import paths as P          # noqa: E402
import cast_gate as CG     # noqa: E402

ANALYSIS_FILE = "cast_analysis.json"

EVIDENCE_MAX_SNIPPETS = 14
EVIDENCE_MAX_CHARS = 1600

# 证据打分用：角色名附近出现这些动词/标点，说明这句更像是「说话」而不是旁白提及
_SPEAK_HINTS = ("说", "问", "道", "答", "喊", "叫", "笑", "嘟囔", "低声",
                "开口", "嘟", "嚷", "回", "：", ":")
_QUOTE_RE = re.compile(r"[“「『]([^”」』]{3,120})[”」』]")


# ------------------------------------------------------------------ 路径
def analysis_path(book):
    return os.path.join(CG._books_dir(), CG.safe_book_name(book), ANALYSIS_FILE)


def load_analysis(book):
    p = analysis_path(book)
    d = CG._read_json(p, {}) or {}
    if not isinstance(d, dict):
        d = {}
    d.setdefault("roles", {})
    return d


def save_analysis(book, data):
    p = analysis_path(book)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, p)


# ------------------------------------------------------------------ 证据抽取
def load_book_text(book):
    chapters = CG._read_json(
        os.path.join(CG._books_dir(), CG.safe_book_name(book), "chapters.json"), [])
    if not isinstance(chapters, list):
        return ""
    parts = []
    for c in chapters:
        if isinstance(c, dict):
            parts.append(str(c.get("text") or ""))
    return "\n".join(parts)


def _clean(s):
    return re.sub(r"\s+", " ", s or "").strip()


def extract_evidence(book, role, max_snippets=EVIDENCE_MAX_SNIPPETS,
                     max_chars=EVIDENCE_MAX_CHARS, text=None):
    """抽取某角色的出场证据。

    返回 {count, snippets:[...], dialogues:[...]}：
      snippets  —— 名字附近的原句窗口（帮助模型判断身份/关系）
      dialogues —— 窗口里真正的引号台词（帮助判断性格与音色）
    纯本地、不联网；不依赖是否已标注剧本。
    """
    role = (role or "").strip()
    if not role:
        return {"count": 0, "snippets": [], "dialogues": []}
    if text is None:
        text = load_book_text(book)

    count = 0
    scored = []          # (score, snippet)
    dialogues = []
    start = 0
    rlen = len(role)
    while True:
        i = text.find(role, start)
        if i < 0:
            break
        count += 1
        start = i + rlen
        lo = max(0, i - 80)
        hi = min(len(text), i + rlen + 120)
        win = _clean(text[lo:hi])
        if not win:
            continue
        # 引号台词
        for q in _QUOTE_RE.findall(win):
            q = _clean(q)
            if len(q) >= 3 and q not in dialogues:
                dialogues.append(q)
        # 打分
        score = 0
        near = _clean(text[max(0, i - 6): i + rlen + 8])
        if any(h in near for h in _SPEAK_HINTS):
            score += 3
        if "“" in win or "「" in win:
            score += 1
        scored.append((score, win))

    # 高分在前、去重（按前 24 字判重）
    scored.sort(key=lambda x: -x[0])
    snippets, seen, used = [], set(), 0
    for _score, snip in scored:
        key = snip[:24]
        if key in seen:
            continue
        seen.add(key)
        if used + len(snip) + 1 > max_chars and snippets:
            break
        snippets.append(snip)
        used += len(snip) + 1
        if len(snippets) >= max_snippets:
            break

    # 台词按长度取前若干（越长越能体现语气）
    dialogues.sort(key=lambda q: -len(q))
    own = _own_lines(text, role)
    return {"count": count, "snippets": snippets,
            "dialogues": dialogues[:10], "own_lines": own[:8]}


def _own_lines(text, role, limit=8):
    """抽「这个角色本人说的话」——形如 林深说：“……” 或 “……”林深道。

    之前用「名字附近的引号」会把旁人台词也混进来（实测林深的样本抓成了他妈在骂人），
    样本句直接进 TTS 定音色，串味会毁掉整个角色，所以必须按归属抽。
    """
    if not role:
        return []
    r = re.escape(role)
    pats = [
        # 林深说：“……”，林深道：“……”
        re.compile(r + r"[^。！？\n“”「」]{0,4}?(?:说|问|道|答|喊|叫|笑|嘟囔|开口|低声|嚷)?\s*[:：]?\s*[“「]([^”」]{2,120})[”」]"),
        # “……”林深说。
        re.compile(r"[“「]([^”」]{2,120})[”」]\s*" + r + r"(?:说|问|道|答|喊|叫|笑|嘟囔|开口|低声)?"),
    ]
    out, seen = [], set()
    for pat in pats:
        for m in pat.finditer(text):
            line = _clean(m.group(1))
            if not (6 <= len(line) <= 90):
                continue
            # 以「名字+逗号」开头的是别人在称呼他（“林深，是这样吗？”），不是他本人说
            if line.startswith(role) and len(line) > len(role) and line[len(role)] in "，,、：:":
                continue
            key = line[:16]
            if key in seen:
                continue
            seen.add(key)
            out.append(line)
            if len(out) >= limit * 3:
                break
    # 优先「第一人称」且中等长度：更像本人在说话
    out.sort(key=lambda s: (0 if ("我" in s or "你" in s) else 1, abs(len(s) - 28)))
    return out[:limit]


# ------------------------------------------------------------------ LLM
_SYSTEM = (
    "你是资深有声书配音导演。你会拿到某本中文小说里一个人物的名字，以及他在正文中"
    "反复出现的原句片段（可能夹着他的台词）。请只根据这些证据，判断这个人物的性别、"
    "大致年龄、身份关系、性格，以及适合的嗓音特征与说话方式。\n"
    "要求：\n"
    "1. 只输出一个 JSON 对象，不要任何解释、不要 markdown 代码块。\n"
    "2. 字段：gender(male/female)、age(整数，估计年龄)、identity(身份关系，如"
    "“林深的母亲/初中同学/邻居大爷”)、personality(性格关键词，2-4 个，如"
    "“内向敏感、倔强、嘴硬心软”)、voice(嗓音特征，如“偏沙哑的少年音、清亮但发紧”)、"
    "style(说话方式/语速语气，如“话少、语速偏慢、闷”)、confidence(0-1)。\n"
    "3. 证据不足也要给出最可能的判断，并在 confidence 上体现不确定。\n"
    "4. 若证据显示这根本不是一个人物（是副词/动词/短语被误当成人名），"
    "把 is_character 设为 false，其余字段给 null。\n"
    "输出务必是合法 JSON。"
)


def _build_messages(role, book_title, evidence):
    snips = "\n".join("- " + s for s in evidence.get("snippets", []))
    dlg = "\n".join("- " + d for d in evidence.get("dialogues", []))
    user = (
        "书名：《%s》\n人物名字：%s\n\n"
        "【名字附近原句片段】\n%s\n\n【其中的引号台词】\n%s\n\n"
        "请判断并输出 JSON。"
        % (book_title, role, snips or "（无）", dlg or "（无）")
    )
    return [{"role": "system", "content": _SYSTEM},
            {"role": "user", "content": user}]


def parse_json_obj(text):
    """从模型输出里抠出第一个 JSON 对象。容忍 ```json 包裹和前后噪声。"""
    if not text:
        return None
    s = re.sub(r"```(?:json)?", "", text).strip()
    try:
        return json.loads(s)
    except (ValueError, TypeError):
        pass
    # 退化：找第一个 { 到最后一个 }
    lo, hi = s.find("{"), s.rfind("}")
    if lo >= 0 and hi > lo:
        try:
            return json.loads(s[lo:hi + 1])
        except (ValueError, TypeError):
            return None
    return None


def analyze_role(book, role, evidence, base_url, api_key, model,
                 timeout=90, retries=3):
    """对单个角色调用大模型分析。返回结果 dict（含原始 evidence_count）。"""
    import annotate_llm as AL
    title = CG.safe_book_name(book)
    raw = AL.call_llm(base_url, api_key, model,
                      _build_messages(role, title, evidence),
                      timeout=timeout, retries=retries)
    obj = parse_json_obj(raw)
    if not isinstance(obj, dict):
        raise ValueError("模型未返回合法 JSON：%s" % (raw or "")[:160])
    if obj.get("is_character") is False:
        obj["is_character"] = False
    else:
        obj["is_character"] = True
    obj["evidence_count"] = evidence.get("count", 0)
    obj["model"] = model
    obj["book"] = title
    obj["role"] = role
    return obj


def _norm_gender(g):
    g = str(g or "").strip().lower()
    if g in ("male", "m", "男", "男性"):
        return "male"
    if g in ("female", "f", "女", "女性"):
        return "female"
    return ""


def _norm_age(a):
    try:
        n = int(str(a).strip())
    except (TypeError, ValueError):
        return None
    return max(3, min(95, n))


# ------------------------------------------------------------------ 设计
def build_design(role, res, book="", jitter=True):
    """把一条分析结果转成音色设计。返回 dict 或 None（非人物/缺关键字段）。

    字段：gender, age, instruct, sample, target_f0, personality, identity
    """
    if not isinstance(res, dict) or res.get("is_character") is False:
        return None
    gender = _norm_gender(res.get("gender"))
    age = _norm_age(res.get("age"))
    if not gender or age is None:
        return None
    identity = _clean(str(res.get("identity") or ""))
    personality = _clean(str(res.get("personality") or ""))
    voice = _clean(str(res.get("voice") or ""))
    style = _clean(str(res.get("style") or ""))

    if age <= 19:
        age_cn = "%d岁%s" % (age, "少年" if gender == "male" else "少女")
    elif age >= 55:
        age_cn = "%d岁上下、上了年纪的%s" % (age, "男性" if gender == "male" else "女性")
    else:
        age_cn = "%d岁左右的%s" % (age, "男性" if gender == "male" else "女性")

    seg = [age_cn]
    if identity:
        seg.append(identity)
    if personality:
        seg.append("性格%s" % personality)
    if voice:
        seg.append("嗓音%s" % voice)
    if style:
        seg.append("说话%s" % style)
    seg.append("贴合人物，自然不出戏")
    instruct = "，".join(seg[:-1]) + "；" + seg[-1]

    cat = CG.age_category(age)
    # 20 岁以下单列「少年/少女」档：CG.f0_range 的 teen 只在 <18，
    # 18-19 岁的学生若按 adult 配会被配成三十岁男/女声，听感出戏。
    if gender == "male":
        if age < 20:
            lo, hi = 140, 175
        elif age >= 55:
            lo, hi = 88, 115
        else:
            lo, hi = 100, 140
    else:
        if age < 20:
            lo, hi = 190, 225
        elif age >= 55:
            lo, hi = 155, 185
        else:
            lo, hi = 175, 210
    if jitter:
        # 同档内做确定性微调，避免同性别同年龄完全撞声（-6..+6Hz）
        d = (sum(ord(ch) for ch in role) % 5 - 2) * 3
        lo, hi = lo + d, hi + d
        lo = max(60, min(lo, 380))
        hi = max(lo + 12, min(hi, 400))

    # 样本：优先用他本人真实说过的一句台词，其次剧本首句，再次兜底
    sample = ""
    own = res.get("_own_lines") or []
    if own:
        sample = _clean(own[0])
    if not sample and book:
        sample = CG.first_line_of(book, role) or ""
    if not sample:
        dlg = res.get("_dialogues") or []
        sample = _clean(dlg[0]) if dlg else "这件事，我们慢慢说。"

    return {
        "gender": gender,
        "age": age,
        "instruct": instruct,
        "sample": sample,
        "target_f0": [lo, hi],
        "personality": personality,
        "identity": identity,
    }


# ------------------------------------------------------------------ 批量
def analyze_book(book, roles=None, model=None, force=False,
                 on_progress=None, base_url=None, api_key=None, limit_chapters=None):
    """分析一本书的出场角色，结果写入 cast_analysis.json。

    roles 为空则用 cast_gate.roster_roles（规则初筛后的出场角色，含旁白）。
    旁白不分析（固定音色）。返回 (ok, summary|err)。
    on_progress(evt:dict) 会在每个角色开始/结束时回调，便于网页展示进度。
    """
    import llm_config
    name = CG.safe_book_name(book)
    base_url = base_url or llm_config.get_base_url()
    if not api_key:
        # get_api_key() 返回 (key, 来源) 元组，必须解包，否则会把整个元组当 Key
        got = llm_config.get_api_key()
        api_key = got[0] if isinstance(got, (tuple, list)) else got
    model = (model or llm_config.get_model() or "").strip()
    if not base_url or not api_key or not model:
        return False, "未配置大模型（base_url / api_key / model 缺一）"

    if roles is None:
        roster = CG.roster_roles(name)
        roles = [r["name"] for r in roster]
    roles = [r for r in (roles or [])
             if r and r not in (CG.NARRATOR_ROLE, CG.NARRATOR_VARIANT)]

    text = load_book_text(name)
    if limit_chapters:
        # 仅用于调试：截断正文
        text = text[: int(limit_chapters)]

    data = load_analysis(name)
    data["model"] = model
    data["book"] = name
    store = data["roles"]
    total = len(roles)
    done = 0
    ok_n = 0
    errors = {}

    for role in roles:
        cached = store.get(role)
        if cached and not force and cached.get("result"):
            done += 1
            ok_n += 1
            if on_progress:
                on_progress({"phase": "cached", "role": role,
                             "done": done, "total": total})
            continue
        if on_progress:
            on_progress({"phase": "start", "role": role,
                         "done": done, "total": total})
        ev = extract_evidence(name, role, text=text)
        try:
            res = analyze_role(name, role, ev, base_url, api_key, model)
            res["_dialogues"] = ev.get("dialogues", [])
            res["_own_lines"] = ev.get("own_lines", [])
            store[role] = {"result": res, "evidence_count": ev.get("count", 0),
                           "model": model}
            ok_n += 1
        except Exception as exc:       # noqa: BLE001 — 单角色失败不能拖垮整本
            errors[role] = str(exc)[:200]
            store[role] = {"result": None, "error": str(exc)[:200],
                           "evidence_count": ev.get("count", 0), "model": model}
        done += 1
        save_analysis(name, data)
        if on_progress:
            on_progress({"phase": "done", "role": role, "done": done,
                         "total": total, "error": errors.get(role)})

    save_analysis(name, data)
    return True, {"book": name, "total": total, "ok": ok_n,
                  "errors": errors, "model": model}


def main():
    ap = argparse.ArgumentParser(description="用大模型分析书中角色的音色/性格")
    ap.add_argument("--book", required=True)
    ap.add_argument("--only", default="", help="逗号分隔，只分析这些角色")
    ap.add_argument("--force", action="store_true", help="忽略缓存重跑")
    ap.add_argument("--model", default="")
    ap.add_argument("--limit-chapters", type=int, default=0, help="调试：截断正文字符数")
    args = ap.parse_args()
    roles = [s.strip() for s in args.only.split(",") if s.strip()] or None

    def prog(evt):
        print("[%s] %s (%s/%s)%s" % (
            evt.get("phase"), evt.get("role"), evt.get("done"), evt.get("total"),
            (" ERR:" + evt["error"]) if evt.get("error") else ""))

    ok, info = analyze_book(args.book, roles=roles, model=args.model or None,
                            force=args.force, on_progress=prog,
                            limit_chapters=args.limit_chapters or None)
    if not ok:
        print("失败：", info)
        return 2
    print("\n完成：%d/%d 成功" % (info["ok"], info["total"]))
    if info["errors"]:
        print("失败角色：")
        for r, e in info["errors"].items():
            print("  -", r, e)
    return 0


if __name__ == "__main__":
    sys.exit(main())
