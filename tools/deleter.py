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
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths as P
TRASH_DIR = P.TRASH_DIR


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
        failed = []
        for act in live:
            path = act[1]
            try:
                if act[0] == "move":
                    if os.path.isdir(path):
                        shutil.rmtree(path)
                    else:
                        os.remove(path)
                else:
                    _write_json(path, act[3])
            except OSError as exc:
                # 文件被别的进程占着（Windows 0x20）就跳过这一项，
                # 不能因为一个文件占用就让整批清除失败
                failed.append({"rel": rel_path(path), "error": repr(exc)})
                continue
            removed.append(rel_path(path))
        msg = "已永久删除 %d 项" % len(removed)
        if failed:
            msg += "；%d 项没删掉（文件被占用）" % len(failed)
        return True, msg, {"removed": removed, "failed": failed}

    entry_id = time.strftime("%Y%m%d_%H%M%S") + "_" + os.urandom(3).hex()
    entry_dir = os.path.join(TRASH_DIR, entry_id)
    os.makedirs(os.path.join(entry_dir, "files"), exist_ok=True)
    meta = {"id": entry_id, "kind": kind, "label": label,
            "created": time.strftime("%Y-%m-%d %H:%M:%S"), "items": []}
    failed = []
    for act in live:
        path = act[1]
        rel = rel_path(path)
        dest = os.path.join(entry_dir, "files", *rel.split("/"))
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        try:
            if act[0] == "move":
                shutil.move(path, dest)
                meta["items"].append({"rel": rel, "op": "move"})
            else:
                shutil.copy2(path, dest)
                meta["items"].append({"rel": rel, "op": "edit"})
                _write_json(path, act[3])
        except OSError as exc:
            # 被占用的文件跳过，不能因为一个就让整批失败
            failed.append({"rel": rel, "error": repr(exc)})
    if not meta["items"]:
        shutil.rmtree(entry_dir, ignore_errors=True)
        return False, "没有可移动的内容%s" % ("（%d 项被占用）" % len(failed) if failed else ""), None
    _write_json(os.path.join(entry_dir, "meta.json"), meta)
    msg = "已移到回收站"
    if failed:
        msg += "；%d 项没移动（文件被占用）" % len(failed)
    return True, msg, {"entry": meta, "failed": failed}


# ------------------------------------------------------------------ 回收站

TRASH_KEEP_DAYS = 7   # 回收站保留天数，超过自动清理


def _parse_ts(text):
    """把 "2026-12-07 10:46:43" 解析成本地时间戳，失败返回 None。"""
    try:
        return time.mktime(time.strptime(str(text), "%Y-%m-%d %H:%M:%S"))
    except (TypeError, ValueError):
        return None


def trash_list(keep_days=TRASH_KEEP_DAYS):
    """回收站条目，新到旧。附带过期时间，前端要显示「几天后自动清理」。"""
    if not os.path.isdir(TRASH_DIR):
        return []
    out = []
    for name in sorted(os.listdir(TRASH_DIR), reverse=True):
        meta = _read_json(os.path.join(TRASH_DIR, name, "meta.json"), None)
        if not isinstance(meta, dict):
            continue
        meta["id"] = name
        ts = _parse_ts(meta.get("created"))
        if ts is not None:
            expire = ts + keep_days * 86400
            meta["expires_at"] = time.strftime("%Y-%m-%d %H:%M", time.localtime(expire))
            meta["days_left"] = max(0, int((expire - time.time()) // 86400))
        out.append(meta)
    return out


def trash_purge_expired(keep_days=TRASH_KEEP_DAYS):
    """清掉超过保留期的条目。回收站不能无限涨，误删的窗口期是有限的。"""
    if not os.path.isdir(TRASH_DIR):
        return 0
    limit = time.time() - keep_days * 86400
    n = 0
    for name in list(os.listdir(TRASH_DIR)):
        meta = _read_json(os.path.join(TRASH_DIR, name, "meta.json"), None)
        if not isinstance(meta, dict):
            continue
        ts = _parse_ts(meta.get("created"))
        if ts is None or ts >= limit:
            continue
        shutil.rmtree(os.path.join(TRASH_DIR, name), ignore_errors=True)
        n += 1
    return n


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

def _focus_explorer(path):
    """把刚打开的资源管理器窗口置到最前。

    os.startfile 只是打开窗口，窗口会压在浏览器后面，用户还得自己切过去。
    这里枚举顶层窗口，找到标题对得上的资源管理器窗口（类名 CabinetWClass），
    恢复它并置前。找不到就算了，不能因为置顶失败就不打开目录。
    """
    if os.name != "nt":
        return False
    try:
        import ctypes
        from ctypes import wintypes
    except Exception:
        return False
    try:
        user32 = ctypes.windll.user32
    except Exception:
        return False

    target = os.path.normpath(path)
    title = os.path.basename(target) or target
    hits = []
    proc = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

    def _cb(hwnd, _lparam):
        cls = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, cls, 256)
        if cls.value != "CabinetWClass":
            return True
        buf = ctypes.create_unicode_buffer(512)
        user32.GetWindowTextW(hwnd, buf, 512)
        if buf.value and buf.value.startswith(title):
            hits.append(hwnd)
        return True

    try:
        user32.EnumWindows(proc(_cb), 0)
    except Exception:
        return False
    for h in hits:
        try:
            user32.ShowWindow(h, 9)          # SW_RESTORE
            user32.SetForegroundWindow(h)
        except Exception:
            pass
    return bool(hits)


def open_folder(rel):
    """在文件管理器里打开目录，并把窗口置到最前。只接受项目内的真实目录。"""
    try:
        p = abs_path(rel)
    except ValueError as exc:
        return False, str(exc)
    if not os.path.isdir(p):
        return False, "目录不存在：%s" % rel
    try:
        if os.name == "nt":
            os.startfile(p)
            # 窗口刚起来时还没注册上，歇一下再找，最多试三次
            for _ in range(3):
                time.sleep(0.25)
                if _focus_explorer(p):
                    break
        elif sys.platform == "darwin":
            os.system('open "%s"' % p)
            os.system('osascript -e \'tell application "Finder" to activate\'')
        else:
            os.system('xdg-open "%s"' % p)
    except Exception as exc:
        return False, "打开失败：%r" % (exc,)
    return True, rel
