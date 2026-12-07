# -*- coding: utf-8 -*-
"""删除与回收站内核。

要删的东西分两类，处理方式不一样：

  move  整个文件或目录搬走，原处不再有它；恢复时原样搬回来。
  edit  只删了某个 JSON 文件里的一个条目，文件本身还得留着继续用；
        这类操作先进回收站前把原文件整份备份一份，恢复时用备份覆盖回去。

删除去向有两种：

  trash  移到 outputs/_trash/<条目>/，之后可以在设置页恢复。
  purge  永久删除，不留后路。

回收站里一律按「相对项目根目录」的路径存放，恢复时不依赖绝对路径，
项目整个挪了位置也不会失效。
"""
import json
import os
import shutil
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TRASH_DIR = os.path.join(ROOT, "outputs", "_trash")


# ------------------------------------------------------------------ 路径工具

def rel_path(path):
    """绝对路径 → 相对项目根的路径（统一用 / 分隔）。"""
    return os.path.relpath(os.path.normpath(path), ROOT).replace("\\", "/")


def abs_path(rel):
    """相对项目根的路径 → 绝对路径，挡住越界。"""
    p = os.path.normpath(os.path.join(ROOT, rel.replace("/", os.sep)))
    if p != ROOT and not p.startswith(ROOT + os.sep):
        raise ValueError("路径越界：%s" % rel)
    return p


def _read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def _write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


# ------------------------------------------------------------------ 动作构造

def move_action(path):
    """整个文件或目录搬走。"""
    return ("move", os.path.normpath(path))


def edit_action(path, mutator):
    """改写 JSON：mutator 拿到旧内容，返回新内容；返回 None 表示不动。"""
    return ("edit", os.path.normpath(path), mutator)


# ------------------------------------------------------------------ 执行删除

def _plan(actions):
    """把动作列表算成「真正要动」的目标。

    文件不在的跳过；edit 类先跑一遍 mutator，返回 None 的也跳过——
    否则回收站里会留下空条目，恢复时还可能拿备份覆盖回没被改过的文件。
    """
    live = []
    for act in actions:
        path = act[1]
        if act[0] == "move":
            if os.path.exists(path):
                live.append(act)
            continue
        if not os.path.isfile(path):
            continue
        data = _read_json(path, None)
        if data is None:
            continue
        # 深拷贝一份给 mutator 试算，避免它就地改污染原对象
        new = act[2](json.loads(json.dumps(data)))
        if new is None:
            continue
        live.append((act[0], path, act[2], new))
    return live


def apply_actions(actions, mode, kind, label):
    """执行一批删除动作。

    mode: "trash"（进回收站）或 "purge"（永久删除）。
    返回 (ok, message, info)。
    """
    if mode not in ("trash", "purge"):
        return False, "未知的删除方式：%s" % mode, None

    live = _plan(actions)
    if not live:
        return False, "没有可删除的内容", None

    if mode == "purge":
        removed = []
        for act in live:
            path = act[1]
            if act[0] == "move":
                if os.path.isdir(path):
                    shutil.rmtree(path)
                else:
                    os.remove(path)
            else:
                _write_json(path, act[3])
            removed.append(rel_path(path))
        return True, "已永久删除 %d 项" % len(removed), {"removed": removed}

    entry_id = time.strftime("%Y%m%d_%H%M%S") + "_" + os.urandom(3).hex()
    entry_dir = os.path.join(TRASH_DIR, entry_id)
    os.makedirs(os.path.join(entry_dir, "files"), exist_ok=True)
    meta = {"id": entry_id, "kind": kind, "label": label,
            "created": time.strftime("%Y-%m-%d %H:%M:%S"), "items": []}
    for act in live:
        path = act[1]
        rel = rel_path(path)
        dest = os.path.join(entry_dir, "files", *rel.split("/"))
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        if act[0] == "move":
            shutil.move(path, dest)
            meta["items"].append({"rel": rel, "op": "move"})
        else:
            shutil.copy2(path, dest)
            meta["items"].append({"rel": rel, "op": "edit"})
            _write_json(path, act[3])
    _write_json(os.path.join(entry_dir, "meta.json"), meta)
    return True, "已移到回收站", {"entry": meta}


# ------------------------------------------------------------------ 回收站

def trash_list():
    """回收站条目，新到旧。"""
    if not os.path.isdir(TRASH_DIR):
        return []
    out = []
    for name in sorted(os.listdir(TRASH_DIR), reverse=True):
        meta = _read_json(os.path.join(TRASH_DIR, name, "meta.json"), None)
        if isinstance(meta, dict):
            meta["id"] = name
            out.append(meta)
    return out


def trash_restore(entry_id):
    """恢复一个条目。

    两类动作的恢复方式不一样：
      move  原位置没有东西才搬回去；有东西说明那边已经重建过，跳开不覆盖。
      edit  原文件一直都在（只是少了条目），要用备份覆盖回去才算恢复。
    """
    entry_dir = os.path.join(TRASH_DIR, os.path.basename(entry_id))
    meta = _read_json(os.path.join(entry_dir, "meta.json"), None)
    if not isinstance(meta, dict):
        return False, "回收站里没有这一条", None
    restored, conflicts = [], []
    for it in meta.get("items") or []:
        src = os.path.join(entry_dir, "files", *it["rel"].split("/"))
        if not os.path.exists(src):
            continue
        try:
            dst = abs_path(it["rel"])
        except ValueError:
            conflicts.append(it["rel"])
            continue
        if os.path.exists(dst):
            if it.get("op") == "move":
                conflicts.append(it["rel"])
                continue
            # edit 类：原文件还在，用备份覆盖回去
            shutil.copy2(src, dst)
            try:
                os.remove(src)
            except OSError:
                pass
        else:
            shutil.move(src, dst)
        restored.append(it["rel"])
    if restored and not conflicts:
        shutil.rmtree(entry_dir, ignore_errors=True)
    else:
        meta["items"] = [it for it in (meta.get("items") or [])
                         if it["rel"] not in restored]
        _write_json(os.path.join(entry_dir, "meta.json"), meta)
    msg = "已恢复 %d 项" % len(restored)
    if conflicts:
        msg += "；%d 项目标已存在未恢复：%s" % (
            len(conflicts), "、".join(conflicts[:3]))
    return True, msg, {"restored": restored, "conflicts": conflicts}


def trash_purge(entry_id):
    """彻底删除回收站里的一个条目，不可恢复。"""
    entry_dir = os.path.join(TRASH_DIR, os.path.basename(entry_id))
    if not os.path.isdir(entry_dir):
        return False, "回收站里没有这一条", None
    shutil.rmtree(entry_dir, ignore_errors=True)
    return True, "已彻底删除", None


def trash_purge_all(ids=None):
    """清空回收站。

    ids 给了就只清这几条（自检里用这个，避免清掉用户自己的东西）；
    不给就整个清空。返回清掉的条目数。
    """
    if not os.path.isdir(TRASH_DIR):
        return 0
    if ids is None:
        names = list(os.listdir(TRASH_DIR))
    else:
        names = [os.path.basename(str(i)) for i in ids]
    n = 0
    for name in names:
        p = os.path.join(TRASH_DIR, name)
        if not os.path.isdir(p):
            continue
        shutil.rmtree(p, ignore_errors=True)
        n += 1
    return n


# ------------------------------------------------------------------ 打开文件夹

def open_folder(rel):
    """在文件管理器里打开目录。只接受项目内的真实目录。"""
    try:
        p = abs_path(rel)
    except ValueError as exc:
        return False, str(exc)
    if not os.path.isdir(p):
        return False, "目录不存在：%s" % rel
    try:
        if os.name == "nt":
            os.startfile(p)
        elif sys.platform == "darwin":
            os.system('open "%s"' % p)
        else:
            os.system('xdg-open "%s"' % p)
    except Exception as exc:
        return False, "打开失败：%r" % (exc,)
    return True, rel
