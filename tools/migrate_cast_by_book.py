# -*- coding: utf-8 -*-
"""把 outputs/cast 根目录里的扁平音色文件迁移成「按书目存放」。

目标结构：
    outputs/cast/<书名>/<角色>.wav
    outputs/cast/<书名>/selection.json      该书的实测基频记录

迁移规则：
  1. 角色出现在哪些书的 characters.json / cast_plan.json 里，就复制到那些书的目录。
     跨书共用的角色（旁白等）每本书各有一份，各本书互不影响。
  2. 根目录的旧文件移到 outputs/_archive/cast_flat/ 存档，不删——
     出问题可以手动搬回去，合成侧也有这一级回退。
  3. 不属于任何书的历史文件留在原地。

用法：envs\\qwen3tts\\Scripts\\python.exe -u tools\\migrate_cast_by_book.py [--dry]
"""
import io
import json
import os
import shutil
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths as P
CAST_OUT = P.CAST_OUT
BOOKS_DIR = P.BOOKS_DIR
ARCHIVE = os.path.join(P.ARCHIVE_DIR, "cast_flat")

# 旁白不在任何书的 characters.json 里（它是每本书的默认角色），
# 但每本书都要用，所以每本书都放一份。
GLOBAL_ROLES = {"旁白", "旁白_b_清朗", "旁白_c_播音"}


def load_json(path, default):
    try:
        with io.open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def save_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with io.open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)


def books_of_role():
    """角色 → 用到它的书名列表。"""
    out = {}
    if not os.path.isdir(BOOKS_DIR):
        return out
    for book in sorted(os.listdir(BOOKS_DIR)):
        chars = load_json(os.path.join(BOOKS_DIR, book, "characters.json"), []) or []
        plan = load_json(os.path.join(BOOKS_DIR, book, "cast_plan.json"), {}) or {}
        names = set()
        if isinstance(chars, list):
            for c in chars:
                if isinstance(c, dict) and (c.get("name") or "").strip():
                    names.add(c["name"].strip())
        if isinstance(plan, dict):
            names |= {k for k in plan if k}
        for r in names:
            out.setdefault(r, []).append(book)
    return out


def main():
    dry = "--dry" in sys.argv
    owner = books_of_role()
    if not os.path.isdir(CAST_OUT):
        print("outputs/cast 不存在，没什么可迁移的")
        return 0

    flat = [f for f in sorted(os.listdir(CAST_OUT)) if f.lower().endswith(".wav")]
    copied, skipped = 0, []
    migrated = set()
    for f in flat:
        role = os.path.splitext(f)[0]
        books = owner.get(role) or []
        if role in GLOBAL_ROLES:
            books = sorted(os.listdir(BOOKS_DIR)) if os.path.isdir(BOOKS_DIR) else []
        if not books:
            skipped.append(role)
            continue
        for b in books:
            dst = os.path.join(CAST_OUT, b, f)
            if os.path.exists(dst):
                continue
            if not dry:
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.copy2(os.path.join(CAST_OUT, f), dst)
            copied += 1
        migrated.add(f)
        print("  %-12s → %s" % (role, "、".join(books)))

    # selection.json 按角色归属拆到各书目录
    sel = load_json(os.path.join(CAST_OUT, "selection.json"), {}) or {}
    if isinstance(sel, dict):
        all_books = sorted(os.listdir(BOOKS_DIR)) if os.path.isdir(BOOKS_DIR) else []
        for role, v in sel.items():
            books = owner.get(role) or []
            if role in GLOBAL_ROLES:
                books = all_books
            for b in books:
                path = os.path.join(CAST_OUT, b, "selection.json")
                cur = load_json(path, {}) or {}
                cur.setdefault(role, v)
                if not dry:
                    save_json(path, cur)

    if dry:
        print("\n--dry：没有真的写盘")
        return 0

    # 根目录旧文件归档，不删。只归档「已经复制到书目录」的：
    # 不属于任何书的历史文件留在原地——它们可能被老剧本引用着。
    if migrated or os.path.exists(os.path.join(CAST_OUT, "selection.json")):
        os.makedirs(ARCHIVE, exist_ok=True)
        for f in sorted(migrated):
            src = os.path.join(CAST_OUT, f)
            if os.path.exists(src):
                shutil.move(src, os.path.join(ARCHIVE, f))
        src_sel = os.path.join(CAST_OUT, "selection.json")
        if os.path.exists(src_sel):
            shutil.move(src_sel, os.path.join(ARCHIVE, "selection.json"))
        print("\n根目录旧文件已归档到 outputs/_archive/cast_flat/（没删，可搬回）")

    print("复制 %d 份；不属于任何书、留在原地的：%s"
          % (copied, "、".join(skipped) if skipped else "无"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
