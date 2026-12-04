#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""对比自动标注与人工标注的差异，计算角色归因准确率。

匹配方式：按归一化文本（去标点空格）做精确匹配，匹配不上则用最长公共子串近似。
"""
import json
import re
import sys
from collections import Counter


def norm(s):
    return re.sub(r"[\s，。！？、；：“”「」…—－\-·]", "", s)


def load(path):
    rows = []
    for line in open(path, encoding="utf-8"):
        line = line.rstrip("\n")
        if not line or line.startswith("#") or "|" not in line:
            continue
        parts = line.split("|")
        if len(parts) >= 2:
            rows.append((parts[0].strip(), parts[1].strip()))
    return rows


def similarity(a, b):
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    if short in long_:
        return len(short) / len(long_)
    # 最长公共子串比例
    best = 0
    for i in range(len(short)):
        for j in range(len(short), i + best, -1):
            if short[i:j] in long_:
                best = max(best, j - i)
                break
    return best / len(long_)


def main():
    truth_path, auto_path = sys.argv[1], sys.argv[2]
    truth, auto = load(truth_path), load(auto_path)
    print(f"人工 {len(truth)} 段 | 自动 {len(auto)} 段")

    used = set()
    matched, correct = 0, 0
    conf_matrix = Counter()
    errors = []
    for role_t, text_t in truth:
        nt = norm(text_t)
        best, bi = 0.0, -1
        for i, (role_a, text_a) in enumerate(auto):
            if i in used:
                continue
            s = similarity(nt, norm(text_a))
            if s > best:
                best, bi = s, i
        if bi >= 0 and best >= 0.8:
            used.add(bi)
            matched += 1
            role_a = auto[bi][0]
            if role_a == role_t:
                correct += 1
            else:
                conf_matrix[(role_t, role_a)] += 1
                errors.append((text_t[:34], role_t, role_a, round(best, 2)))

    print(f"可匹配 {matched} 段 | 角色正确 {correct} 段 | "
          f"准确率 {correct/matched*100 if matched else 0:.1f}%")
    if conf_matrix:
        print("\n混淆（人工 → 自动）:")
        for (t, a), c in conf_matrix.most_common(10):
            print(f"  {t} → {a}: {c} 段")
    if errors:
        print("\n错分样例:")
        for text, t, a, s in errors[:12]:
            print(f"  {text}  [{t} → {a}]  sim={s}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
