#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""全书人物统计：从对话标记与出场频次推断主要角色。

用途：有声书选角必须按"出场重要度"分配音色，而不是按前两章的印象。
输出：
  - corpus/ 下每章纯文本
  - characters.json  姓名 → 出现次数、对话次数、首次/末次章节
"""
import json
import os
import re
import zipfile
from collections import defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
EPUB = os.environ.get("B2A_EPUB", os.path.join(ROOT, "data", "books", "归途灯火", "source.epub"))
OUT_DIR = os.path.join(ROOT, "data", "corpus")

# 中文小说里"说的话"的典型标记，捕获说话人
SPEECH_TAGS = re.compile(
    r"(?:^|[，。！？…”」』\s])"
    r"([\u4e00-\u9fa5]{2,3})"
    r"(?:说道|说|道|问道|答道|喊道|叫道|骂道|笑道|哭道|叹道|低声道|轻声道|大声道|"
    r"冷冷道|怒道|急道|喃喃道|嘀咕道|解释道|补充道|反问道|接口道|开口|回答)"
)

# 常见非人名，避免误统计
STOP = {
    "他们", "她们", "我们", "你们", "自己", "有人", "别人", "大家", "众人", "两人",
    "对方", "这人", "那人", "女人", "男人", "孩子", "男孩", "女孩", "老师", "医生",
    "什么", "这个", "那个", "此时", "然后", "于是", "同时", "只是", "可是", "但是",
    "一面", "一边", "一直", "不由", "不禁", "忍不", "轻声", "低声", "大声", "冷冷",
    "喃喃", "嘀咕", "连忙", "赶紧", "急忙", "笑着", "哭着", "点头", "摇头", "接着",
    "电话", "声音", "心里", "眼中", "脸上", "手里", "身后", "门口", "窗外", "心想",
    "不知", "知道", "才知", "早知", "也知", "就知", "我知", "你知", "他知", "她知",
    "林深知", "苏晚知", "但他知", "还不知", "跟林深", "跟他", "我跟你", "林深笑",
    "小声说", "小声", "可以", "没有", "不得", "不得不", "林深没", "边知", "又知",
}

# 姓名里不应出现的虚词字符，用于剔除「不知道」「才知」这类误匹配
BAD_CHARS = set("不也就才早你我他她它没得可不很还又都便却则再才")

# 「X知道」「X说」这类结构：捕获名后需再校验
KNOW_PAT = re.compile(r"知[道了]")


def read_chapters():
    z = zipfile.ZipFile(EPUB)
    opf = z.read("OEBPS/content.opf").decode("utf-8", "replace")
    ids = re.findall(r'<itemref[^>]*idref="([^"]+)"', opf)
    manifest = dict(re.findall(r'<item[^>]*id="([^"]+)"[^>]*href="([^"]+)"', opf))
    chapters = []
    for idref in ids:
        href = manifest.get(idref)
        if not href:
            continue
        try:
            raw = z.read("OEBPS/" + href).decode("utf-8", "replace")
        except KeyError:
            continue
        m = re.search(r"<title>(.*?)</title>", raw, re.S)
        title = m.group(1).strip() if m else ""
        body = re.search(r"<body[^>]*>(.*?)</body>", raw, re.S)
        if not body:
            continue
        paras = []
        for p in re.findall(r"<p[^>]*>(.*?)</p>", body.group(1), re.S):
            t = re.sub(r"<[^>]+>", "", p)
            t = (t.replace("&nbsp;", " ").replace("&amp;", "&")
                  .replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"'))
            t = t.strip()
            if t:
                paras.append(t)
        text = "\n".join(paras)
        if text:
            chapters.append({"title": title, "text": text})
    return chapters


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    chapters = read_chapters()
    print(f"章节数：{len(chapters)}  总字数：{sum(len(c['text']) for c in chapters)}")

    # 落盘全文，供后续检索与人工核对
    full = []
    for i, ch in enumerate(chapters, 1):
        full.append(f"########## {ch['title']} ##########\n{ch['text']}")
    with open(os.path.join(OUT_DIR, "fulltext.txt"), "w", encoding="utf-8") as f:
        f.write("\n\n".join(full))

    stats = defaultdict(lambda: {"speech": 0, "mention": 0,
                                "first": None, "last": None, "chapters": set()})
    for idx, ch in enumerate(chapters, 1):
        text = ch["text"]
        for m in SPEECH_TAGS.finditer(text):
            name = m.group(1)
            if name in STOP or len(name) < 2:
                continue
            s = stats[name]
            s["speech"] += 1
            s["chapters"].add(idx)
            if s["first"] is None:
                s["first"] = idx
            s["last"] = idx
        # 全书提及次数（任意位置出现）
        for name in list(stats.keys()):
            c = text.count(name)
            if c:
                stats[name]["mention"] += c
                stats[name]["chapters"].add(idx)
                stats[name]["last"] = max(stats[name]["last"] or 0, idx)
                stats[name]["first"] = min(stats[name]["first"] or 999, idx)

    rows = []
    for name, s in stats.items():
        rows.append({
            "name": name,
            "speech": s["speech"],
            "mention": s["mention"],
            "chapters": len(s["chapters"]),
            "first": s["first"],
            "last": s["last"],
        })
    rows.sort(key=lambda r: (-r["speech"], -r["chapters"], -r["mention"]))
    rows = [r for r in rows if r["speech"] >= 3 or r["chapters"] >= 20]

    with open(os.path.join(OUT_DIR, "characters.json"), "w", encoding="utf-8") as f:
        json.dump(rows, f, ensure_ascii=False, indent=2)

    print(f"\n候选角色 {len(rows)} 个（按对话次数排序，取前 40）\n")
    print(f"{'#':<4}{'姓名':<8}{'对话':>6}{'提及':>7}{'章数':>6}{'首章':>6}{'末章':>6}")
    for i, r in enumerate(rows[:40], 1):
        print(f"{i:<4}{r['name']:<8}{r['speech']:>6}{r['mention']:>7}"
              f"{r['chapters']:>6}{r['first']:>6}{r['last']:>6}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
