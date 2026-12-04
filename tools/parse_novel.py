#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""通用小说解析器：epub / txt → 分章 JSON + 全文 + 人物统计。

供「做新书」流程的第一步使用。不依赖第三方库。

用法：
    python tools\\parse_novel.py --input D:\\books\\某书.epub --out data\\books\\某书
    python tools\\parse_novel.py --input D:\\books\\某书.txt  --out data\\books\\某书

产出：
    chapters.json     [{"seq":1,"title":"第1章 ...","text":"..."}]
    fulltext.txt      便于人工检索与核对
    characters.json   人物提及统计（用于排选角优先级）
"""
import argparse
import json
import os
import re
import zipfile
from collections import defaultdict

SPEECH_TAG = re.compile(
    r"(?:^|[，。！？…”」』\s])([\u4e00-\u9fa5]{2,3})"
    r"(?:说道|问道|答道|喊道|叫道|骂道|笑道|哭道|叹道|低声道|轻声道|冷冷道|怒道"
    r"|急道|喃喃道|解释道|补充道|反问道|开口|回答|说|道)"
)

BAD_CHARS = set("不也就才早你我他她它没得可不很还又都便却则再才着了的")
STOP = {
    "他们", "她们", "我们", "你们", "自己", "有人", "别人", "大家", "众人", "两人",
    "对方", "这人", "那人", "女人", "男人", "孩子", "男孩", "女孩", "老师", "医生",
    "什么", "这个", "那个", "此时", "然后", "于是", "同时", "只是", "可是", "但是",
    "一面", "一边", "一直", "不由", "不禁", "轻声", "低声", "大声", "冷冷", "喃喃",
    "连忙", "赶紧", "急忙", "笑着", "哭着", "点头", "摇头", "接着", "电话", "声音",
    "心里", "眼中", "脸上", "手里", "身后", "门口", "窗外", "心想", "知道", "不知",
    "小声", "可以", "没有", "一个", "怎么", "已经", "现在", "这么", "有些", "这样",
    "那么", "如何", "为何", "什么", "起来", "出来", "过来", "下来", "上去", "回去",
    "知道", "觉得", "看见", "听见", "想着", "说着", "看着", "笑着", "接着", "跟着",
}
# 常见的「后缀动词」被误粘到名字上时剥掉
SUFFIX = ("笑道", "冷笑", "怒道", "急道", "低声道", "轻声道", "哭道", "叹道",
          "喃喃道", "解释道", "说道", "问道", "答道", "喊道", "叫道", "骂道")


def clean_name(name):
    for suf in SUFFIX:
        if name.endswith(suf) and len(name) > len(suf):
            name = name[: -len(suf)]
            break
    name = name.rstrip("笑冷怒急哭叹道说")
    if len(name) < 2 or name in STOP:
        return None
    if any(ch in BAD_CHARS for ch in name):
        return None
    return name


def read_epub(path):
    z = zipfile.ZipFile(path)
    names = z.namelist()
    opf_path = None
    if "META-INF/container.xml" in names:
        cf = z.read("META-INF/container.xml").decode("utf-8", "replace")
        m = re.search(r'full-path="([^"]+)"', cf)
        if m:
            opf_path = m.group(1)
    base = ""
    order, manifest = [], {}
    if opf_path and opf_path in names:
        opf = z.read(opf_path).decode("utf-8", "replace")
        base = os.path.dirname(opf_path)
        manifest = dict(re.findall(r'<item[^>]*id="([^"]+)"[^>]*href="([^"]+)"', opf))
        order = re.findall(r'<itemref[^>]*idref="([^"]+)"', opf)
    files = []
    if order:
        for idref in order:
            href = manifest.get(idref)
            if href:
                files.append(os.path.join(base, href).replace("\\", "/"))
    if not files:
        files = sorted(n for n in names if re.search(r"\.(x?html?|html)$", n, re.I))

    chapters = []
    for f in files:
        if f not in names:
            continue
        raw = z.read(f).decode("utf-8", "replace")
        # 章节名优先取 h1/h2/h3，最后才退回 <title>。
        # 很多 epub（如《远行记》）的 <title> 是空的，标题只在 h2 里。
        heading = None
        for tag in ("h1", "h2", "h3"):
            m = re.search(rf"<{tag}[^>]*>(.*?)</{tag}>", raw, re.S)
            if m:
                t = re.sub(r"<[^>]+>", "", m.group(1)).strip()
                if t:
                    heading = t
                    break
        title = re.search(r"<title>(.*?)</title>", raw, re.S)
        body = re.search(r"<body[^>]*>(.*?)</body>", raw, re.S)
        if not body:
            continue
        body_html = body.group(1)
        # 去掉脚注区（<div ... 内含 <a id="fN">），否则脚注会被当正文朗读
        body_html = re.sub(r'<div[^>]*(?:footnote|notes?)[^>]*>.*?</div>', "", body_html,
                           flags=re.S | re.I)
        # 内联脚注标记 <sup><a ...>[1]</a></sup> 连同方括号一起去掉
        body_html = re.sub(r"<sup[^>]*>.*?</sup>", "", body_html, flags=re.S)
        paras = []
        for p in re.findall(r"<p[^>]*>(.*?)</p>", body_html, re.S):
            if re.search(r'<a[^>]*id="f\d+"', p):
                continue      # 脚注条目本身
            t = re.sub(r"<[^>]+>", "", p)
            t = (t.replace("&nbsp;", " ").replace("&amp;", "&")
                  .replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"').strip())
            t = re.sub(r"\[\d{1,3}\]", "", t).strip()
            if t:
                paras.append(t)
        if not paras:
            block = re.sub(r"<[^>]+>", "\n", body_html)
            paras = [x.strip() for x in block.splitlines() if x.strip()]
        text = "\n".join(paras)
        if not text:
            continue
        name = heading or (title.group(1).strip() if title else "") or os.path.basename(f)
        # 无标题且很短的，多为封面/版权/目录等前置件，跳过
        if not heading and len(text) < 500:
            continue
        chapters.append({"title": name, "text": text})
    return chapters


def read_txt(path):
    raw = open(path, "rb").read()
    for enc in ("utf-8-sig", "utf-8", "gb18030", "big5"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise SystemExit("无法识别编码，请先转成 UTF-8")

    pattern = re.compile(r"^\s*(第\s*[0-9零一二三四五六七八九十百千]+\s*[章节回]|序章|楔子|尾声|后记)[^\n]{0,40}$",
                         re.M)
    marks = [(m.start(), m.group(0).strip()) for m in pattern.finditer(text)]
    chapters = []
    if len(marks) >= 2:
        for i, (pos, title) in enumerate(marks):
            end = marks[i + 1][0] if i + 1 < len(marks) else len(text)
            body = text[pos:end]
            body = body.split("\n", 1)[1] if "\n" in body else body
            body = "\n".join(x.strip() for x in body.splitlines() if x.strip())
            if body:
                chapters.append({"title": title, "text": body})
    else:
        paras = [x.strip() for x in text.splitlines() if x.strip()]
        buf, chunk, n = [], [], 1
        for p in paras:
            buf.append(p)
            if sum(len(x) for x in buf) > 2500:
                chapters.append({"title": f"第{n}节", "text": "\n".join(buf)})
                buf, n = [], n + 1
        if buf:
            chapters.append({"title": f"第{n}节", "text": "\n".join(buf)})
    return chapters


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", required=True, help="epub 或 txt 文件")
    ap.add_argument("--out", required=True, help="输出目录")
    args = ap.parse_args()

    ext = os.path.splitext(args.input)[1].lower()
    chapters = read_epub(args.input) if ext == ".epub" else read_txt(args.input)
    if not chapters:
        raise SystemExit("未解析出任何章节")

    os.makedirs(args.out, exist_ok=True)
    for i, ch in enumerate(chapters, 1):
        ch["seq"] = i
    json.dump(chapters, open(os.path.join(args.out, "chapters.json"), "w", encoding="utf-8"),
              ensure_ascii=False, indent=1)

    full = "\n\n".join(f"########## {c['title']} ##########\n{c['text']}" for c in chapters)
    open(os.path.join(args.out, "fulltext.txt"), "w", encoding="utf-8").write(full)

    # 人物统计：先用对话标记提候选，再在全文中统计提及次数
    cand = defaultdict(int)
    for ch in chapters:
        for m in SPEECH_TAG.finditer(ch["text"]):
            name = clean_name(m.group(1))
            if name:
                cand[name] += 1
    rows = []
    for name in cand:
        if cand[name] < 3:
            continue
        cnt = full.count(name)
        if cnt < 30:
            continue
        chs = sum(1 for c in chapters if name in c["text"])
        rows.append({"name": name, "mention": cnt, "speech": cand[name], "chapters": chs})
    rows.sort(key=lambda r: -r["mention"])
    json.dump(rows, open(os.path.join(args.out, "characters.json"), "w", encoding="utf-8"),
              ensure_ascii=False, indent=1)

    total = sum(len(c["text"]) for c in chapters)
    print(f"章节 {len(chapters)} | 总字数 {total} | 候选人物 {len(rows)}")
    print(f"{'姓名':<10}{'提及':>7}{'对话':>6}{'章数':>6}")
    for r in rows[:25]:
        print(f"{r['name']:<10}{r['mention']:>7}{r['speech']:>6}{r['chapters']:>6}")
    print(f"\n输出: {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
