#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""规则版剧本标注器：小说原文 → 角色|台词 剧本。

归因信号按可信度排序（与选型报告 §4.2 一致）：
  1. 显式标记   ……，林深说。 / 林深道：“……”
  2. 对话轮次   连续两段引号之间无标记时，交替说话人
  3. 人名匹配   段落内出现的人物名 → 优先取离引号最近的
  4. 兜底       沿用上一说话人（并标为低置信）；全无上下文则归旁白

输出两份文件：
  <name>.txt          剧本，可直接交给 qwen3_audiobook.py
  <name>.review.json  低置信行清单，供人工复核

用法：
    python tools\\annotate.py --chapters data\\books\\某书\\chapters.json --seq 1 --out scripts\\某书\\chapter01.txt
    python tools\\annotate.py --chapters ... --seq 1 --cast data\\cast.json
"""
import argparse
import json
import os
import re

# 引号：中文双引号、直角引号、英文双引号
QUOTE_RE = re.compile(r"“([^”]{1,400})”|「([^」]{1,400})」")

# 说话标记：名字 + 言语动词
TAG_RE = re.compile(
    r"([\u4e00-\u9fa5]{2,3})"
    r"(?=说道|问道|答道|喊道|叫道|骂道|笑道|哭道|叹道|怒道|急道|冷冷道|低声道"
    r"|轻声道|沉声道|开口道|回答道|解释道|补充道|反问道|说|道|问|答|喊|叫|骂)"
)

SENT_END = "。！？…"


def load_names(cast_path):
    if not cast_path or not os.path.exists(cast_path):
        return set()
    data = json.load(open(cast_path, encoding="utf-8"))
    return {v["role"] for v in data.get("voices", [])}


def split_quotes(para):
    """把段落切成 [(is_quote, text), ...]

    只有「独立成句的引号」才算对白。像 内在的“我”中 这种嵌在句子里的引用
    （前后都是正文、且很短）算旁白，否则会把单个字判成一句台词。
    """
    parts, pos = [], 0
    for m in QUOTE_RE.finditer(para):
        before = para[:m.start()].rstrip()
        after = para[m.end():].lstrip()
        inner = (m.group(1) or m.group(2)).strip()
        inline = bool(before) and bool(after)
        # 前面是冒号/逗号引出，或紧跟在说话动词后 → 仍算对白
        introduced = before.endswith(("：", ":", "道", "说", "问", "喊", "叫"))
        if inline and not introduced and len(inner) <= 8:
            continue                      # 行内引用，整段留给旁白处理
        if before:
            seg = para[pos:m.start()].strip()
            if seg:
                parts.append((False, seg))
        parts.append((True, inner))
        pos = m.end()
    if pos < len(para):
        seg = para[pos:].strip()
        if seg:
            parts.append((False, seg))
    return parts or [(False, para.strip())]


def find_tag(para, quote_span=None):
    """在段落中找说话人标记，返回 (name, 位置)。优先取离引号最近的。"""
    hits = [(m.group(1), m.start()) for m in TAG_RE.finditer(para)]
    if not hits:
        return None, -1
    if quote_span is None:
        return hits[0]
    q_start, q_end = quote_span
    hits.sort(key=lambda h: min(abs(h[1] - q_end), abs(h[1] - q_start)))
    return hits[0]


def names_in(para, known):
    """返回段落中出现的已知人名及位置，按出现顺序。"""
    found = []
    for name in known:
        for m in re.finditer(re.escape(name), para):
            found.append((m.start(), name))
    found.sort()
    return [n for _, n in found]


def is_short_tag_para(para):
    """判断是否是「林深问。」这类独立的说话标记段。"""
    stripped = para.strip("　 \n")
    return len(stripped) <= 12 and bool(TAG_RE.search(stripped))


TITLES = ("妈", "爸", "娘", "叔", "姨", "舅", "奶奶", "爷爷", "老师", "医生",
          "哥", "姐", "妹", "弟", "师傅", "老板")
VOCATIVE_RE = re.compile(r"^([\u4e00-\u9fa5]{1,3})[，,、]")


def name_near(para, quote_span, known, window=14, after=True):
    """引号后（或前）紧邻窗口内出现的已知人名 —— 中文小说最强的说话人信号。"""
    if after:
        seg = para[quote_span[1]:quote_span[1] + window]
    else:
        seg = para[max(0, quote_span[0] - window):quote_span[0]]
    found = names_in(seg, known)
    if not found:
        return None
    return found[0] if after else found[-1]


def vocative_addressee(text):
    """判断引号开头是否在呼唤对方（妈、周姨……），返回 True 表示首个人名是听者。"""
    m = VOCATIVE_RE.match(text)
    if not m:
        return False
    term = m.group(1)
    return term in TITLES or term.endswith(TITLES) or any(t in term for t in TITLES)


def is_onomatopoeia(seg):
    """短促且无标点的引号内容，通常是拟声词（"咚咚咚""嗡——"），应归旁白。"""
    s = seg.strip()
    if len(s) > 6:
        return False
    if any(c in s for c in "。！？…，,?"):
        return False
    return bool(re.fullmatch(r"[\u4e00-\u9fa5]{2,6}", s)) or bool(re.fullmatch(r"[^\u4e00-\u9fa5]{2,6}", s))


def addressee_in_quote(seg, known):
    """引号开头直接喊人名（「林深，你疼不疼？」）→ 该人名是听者，不是说话人。"""
    for name in known:
        if seg.startswith(name) and len(seg) > len(name):
            nxt = seg[len(name)]
            if nxt in "，,、啊呀":
                return name
    return None


def annotate_chapter(text, known, default_role="旁白"):
    paras = [p.strip() for p in text.splitlines() if p.strip()]
    out, review = [], []
    last_speaker = None
    recent = []
    window_names = []     # 最近 3 段出现的人名（越靠后越新）
    prev_names = []       # 紧邻上一段（叙述）提到的人名

    def push(role, line, conf, reason):
        line = line.strip("　 \n")
        if len(line) < 2:
            return
        out.append((role, line))
        if conf < 0.6:
            review.append({"role": role, "text": line[:40], "conf": round(conf, 2),
                           "reason": reason})

    for idx, para in enumerate(paras):
        parts = split_quotes(para)
        has_quote = any(p[0] for p in parts)

        if not has_quote:
            push(default_role, para, 1.0, "narration")
            found = names_in(para, known)
            if found:
                window_names.extend(found)
                window_names = window_names[-6:]
                prev_names = found[-3:]
            else:
                prev_names = []
            continue

        ctx_name = None
        name, _ = find_tag(para)
        if name and name in known:
            ctx_name = name
        else:
            for j in (idx + 1, idx - 1):
                if 0 <= j < len(paras) and is_short_tag_para(paras[j]):
                    nm, _ = find_tag(paras[j])
                    if nm in known:
                        ctx_name = nm
                        break

        offset = 0
        for is_quote, seg in parts:
            if not is_quote:
                push(default_role, seg, 1.0, "narration")
                offset += len(seg)
                continue

            start = para.find(seg, offset)
            span = (start, start + len(seg))
            if is_onomatopoeia(seg):
                push(default_role, seg, 0.9, "onomatopoeia")
                offset = span[1]
                continue
            local, _ = find_tag(para, span)
            addr = vocative_addressee(seg)

            n_after = name_near(para, span, known, after=True)
            n_before = name_near(para, span, known, after=False)
            # 引号开头喊的人名是听者，从候选里剔除
            listener = addressee_in_quote(seg, known)
            cands = [n for n in window_names if n != last_speaker and n != listener]

            if n_after:
                role, conf, reason = n_after, 0.95, "name-after-quote"
            elif local in known:
                role, conf, reason = local, 0.9, "local-tag"
            elif n_before and n_before != last_speaker and n_before != listener:
                role, conf, reason = n_before, 0.85, "name-before-quote"
            elif ctx_name and ctx_name != listener:
                role, conf, reason = ctx_name, 0.8, "adjacent-tag"
            elif prev_names and last_speaker in prev_names and listener != last_speaker:
                # 上一段旁白刚在讲这个人，下一句引号很可能是他说的
                role, conf, reason = last_speaker, 0.72, "narration-continuation"
            elif listener and cands:
                role, conf, reason = cands[-1], 0.72, "addressee-excluded"
            elif addr and cands:
                role, conf, reason = cands[-1], 0.7, "vocative-alt"
            elif len(recent) >= 2 and cands:
                role, conf, reason = cands[-1], 0.55, "alternation"
            elif last_speaker and not addr:
                role, conf, reason = last_speaker, 0.5, "continuation"
            elif window_names:
                role, conf, reason = window_names[-1], 0.45, "window"
            else:
                role, conf, reason = default_role, 0.3, "fallback"

            push(role, seg, conf, reason)
            last_speaker = role
            recent.append(role)
            recent = recent[-6:]
            if role not in window_names:
                window_names.append(role)
                window_names = window_names[-6:]
            offset = span[1]

    return out, review


def detect_unknown_speakers(text, known, min_hits=2):
    """统计「引号后紧跟但不在 cast 里」的人名，提示遗漏角色。"""
    from collections import Counter
    cnt = Counter()
    for m in re.finditer(r"[”」]\s*([\u4e00-\u9fa5]{2,3})", text):
        name = m.group(1)
        # 剥掉粘连的虚词/介词：「林深把」→「林深」
        name = name.rstrip("把在被让给和跟对向着了的又还就都才")
        if len(name) < 2 or name in known:
            continue
        if any(ch in name for ch in "不也就才早你我他她它没得可不很还又都便却则"):
            continue
        if name in ("然后", "接着", "于是", "只是", "说道", "开口", "回答", "心里", "声音"):
            continue
        cnt[name] += 1
    return [(n, c) for n, c in cnt.most_common(8) if c >= min_hits]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--chapters", required=True, help="parse_novel.py 产出的 chapters.json")
    ap.add_argument("--seq", type=int, required=True, help="章节序号，从 1 开始")
    ap.add_argument("--cast", default=os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "cast.json"))
    ap.add_argument("--out", required=True, help="输出剧本路径")
    ap.add_argument("--default-role", default="旁白")
    args = ap.parse_args()

    chapters = json.load(open(args.chapters, encoding="utf-8"))
    if not (1 <= args.seq <= len(chapters)):
        raise SystemExit(f"章节序号超出范围：1-{len(chapters)}")
    ch = chapters[args.seq - 1]

    known = load_names(args.cast)
    lines, review = annotate_chapter(ch["text"], known, args.default_role)

    os.makedirs(os.path.dirname(os.path.abspath(args.out)) or ".", exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        for role, text in lines:
            f.write(f"{role}|{text}|ZH|1.0\n")

    rv_path = os.path.splitext(args.out)[0] + ".review.json"
    json.dump(review, open(rv_path, "w", encoding="utf-8"), ensure_ascii=False, indent=1)

    from collections import Counter
    cnt = Counter(r for r, _ in lines)
    total = len(lines)
    print(f"《{ch['title']}》 共 {total} 段 → {args.out}")
    print(f"{'角色':<8}{'段数':>6}{'占比':>8}")
    for r, c in cnt.most_common():
        print(f"{r:<8}{c:>6}{c/total*100:>7.0f}%")
    low = len(review)
    print(f"\n低置信 {low} 段（{low/total*100:.0f}%），见 {rv_path}")
    for item in review[:8]:
        print(f"  [{item['conf']}] {item['role']:<6} {item['text']}")
    unknown = [r for r in cnt if r not in known and r != args.default_role]
    if unknown:
        print(f"\n[WARN] 以下角色不在 cast.json：{', '.join(unknown)}")

    suspects = detect_unknown_speakers(ch["text"], known)
    if suspects:
        print("\n[WARN] 疑似遗漏的说话人（引号后高频出现、未登记音色）：")
        for name, c in suspects:
            print(f"  {name}  {c} 次")
        print("       如确认是角色，请先执行 build_cast.py --only \"" +
              ",".join(n for n, _ in suspects[:4]) + "\"")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
