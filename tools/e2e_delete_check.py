# -*- coding: utf-8 -*-
"""删除/恢复的真实数据端到端验证（手工跑，不进自检）。

为什么单独一个脚本：自检只碰临时探针文件，验证的是内核逻辑；
这个脚本动的是真实书稿、成品和音色，用哈希比对确认「删了能原样恢复」。

⚠️ 会真的删除再恢复真实数据。跑之前确保 Web 服务在运行、回收站为空。
   恢复失败会立刻报错并把备份留在 _backup_e2e/ 目录里，不要直接删那个目录。

用法：envs\\qwen3tts\\Scripts\\python.exe -u tools\\e2e_delete_check.py
"""
import hashlib
import json
import os
import shutil
import sys
import urllib.request

BASE = os.environ.get("B2A_URL") or "http://127.0.0.1:8788"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import paths as P
BACKUP = os.path.join(ROOT, "_backup_e2e")
fails = []


def http(path, method="GET", body=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.loads(r.read() or b"{}")


def sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def snapshot(path):
    """目录 → {相对路径: sha}；文件 → sha。"""
    if os.path.isfile(path):
        return {"<file>": sha(path)}
    out = {}
    for base, _dirs, files in os.walk(path):
        for f in files:
            p = os.path.join(base, f)
            out[os.path.relpath(p, path)] = sha(p)
    return out


def check(name, ok, detail=""):
    print(("  PASS " if ok else "  FAIL ") + name + ("  " + str(detail) if detail else ""))
    if not ok:
        fails.append(name)


def do_delete(kind, target, book=None):
    r = http("/api/delete", "POST",
             {"kind": kind, "target": target, "book": book, "mode": "trash"})
    if not r.get("ok"):
        print("    删除失败：", r)
        return None
    return (r.get("info") or {}).get("entry", {}).get("id")


def do_restore(eid):
    return http("/api/trash/restore", "POST", {"id": eid})


def backup(*paths):
    os.makedirs(BACKUP, exist_ok=True)
    for p in paths:
        if not os.path.exists(p):
            continue
        dst = os.path.join(BACKUP, os.path.relpath(p, ROOT).replace("\\", "__"))
        if os.path.isdir(p):
            shutil.copytree(p, dst, dirs_exist_ok=True)
        else:
            shutil.copy2(p, dst)


def main():
    backup("data/cast.json", "outputs/cast", "outputs/final", "data/books",
           "data/voices/audio", "outputs/_jobs")

    # ---------- 1. 删书 ----------
    test_book = "__e2e_book__"
    book_dir = os.path.join(ROOT, "data", "books", test_book)
    os.makedirs(book_dir, exist_ok=True)
    with open(os.path.join(book_dir, "chapters.json"), "w", encoding="utf-8") as fh:
        json.dump([{"num": 1, "title": "测试章", "text": "正文"}], fh, ensure_ascii=False)
    with open(os.path.join(book_dir, "characters.json"), "w", encoding="utf-8") as fh:
        json.dump([{"name": "甲", "mention": 1, "speech": 1, "chapters": 1}], fh,
                  ensure_ascii=False)
    before = snapshot(book_dir)
    eid = do_delete("book", test_book)
    check("删书：目录消失", bool(eid) and not os.path.isdir(book_dir))
    ids = [b.get("id") for b in http("/api/state").get("books") or []]
    check("删书：书目里不再出现", test_book not in ids)
    do_restore(eid)
    check("删书：恢复后文件一致",
          os.path.isdir(book_dir) and snapshot(book_dir) == before)
    shutil.rmtree(book_dir, ignore_errors=True)

    # ---------- 2. 成品单章 ----------
    work = "远行记"
    final_dir = os.path.join(P.FINAL_DIR, work)
    target = "chapter012.mp3"
    if os.path.isfile(os.path.join(final_dir, target)):
        before = snapshot(final_dir)
        eid = do_delete("output", target, book=work)
        check("删单章：mp3 消失", bool(eid) and not os.path.exists(os.path.join(final_dir, target)))
        check("删单章：字幕一起消失",
              not os.path.exists(os.path.join(final_dir, "chapter012.srt")))
        do_restore(eid)
        check("删单章：恢复后目录一致", snapshot(final_dir) == before)

    # ---------- 3. 成品整本 ----------
    work2 = "远行记_bgm"
    final2 = os.path.join(P.FINAL_DIR, work2)
    if os.path.isdir(final2):
        before = snapshot(final2)
        eid = do_delete("outputBook", work2)
        check("删整本：目录消失", bool(eid) and not os.path.isdir(final2))
        do_restore(eid)
        check("删整本：恢复后目录一致",
              os.path.isdir(final2) and snapshot(final2) == before)

    # ---------- 4. 音色（规格 + wav）----------
    # 音色按书存放：outputs/cast/<书名>/<角色>.wav
    cast_dir = P.CAST_OUT
    cfg_all = json.load(open(os.path.join(ROOT, "data", "cast.json"), encoding="utf-8"))
    spec_roles = [v.get("role") for v in cfg_all.get("voices") or []]
    role, book_dir = None, None
    for d in sorted(os.listdir(cast_dir)):
        p = os.path.join(cast_dir, d)
        if not os.path.isdir(p) or d.startswith("."):
            continue
        for r in spec_roles:
            if os.path.exists(os.path.join(p, r + ".wav")):
                role, book_dir = r, d
                break
        if role:
            break

    def _wavs_of(r):
        """这个角色在各书目录里的 wav（外加旧结构根目录）。"""
        hits = []
        for d in sorted(os.listdir(cast_dir)):
            p = os.path.join(cast_dir, d, r + ".wav")
            if os.path.isfile(p):
                hits.append(p)
        flat = os.path.join(cast_dir, r + ".wav")
        if os.path.isfile(flat):
            hits.append(flat)
        return hits

    if role:
        wav = os.path.join(cast_dir, book_dir, role + ".wav")
        cfg_path = os.path.join(ROOT, "data", "cast.json")
        cfg_before = sha(cfg_path)
        sel_path = os.path.join(cast_dir, book_dir, "selection.json")
        sel_before = snapshot(sel_path)
        eid = do_delete("voice", role)
        check("删音色：wav 消失", bool(eid) and not _wavs_of(role))
        cfg = json.load(open(cfg_path, encoding="utf-8"))
        check("删音色：规格里摘掉了该角色",
              not any(v.get("role") == role for v in cfg.get("voices") or []))
        do_restore(eid)
        check("删音色：cast.json 恢复一致", sha(cfg_path) == cfg_before)
        check("删音色：wav 回来", os.path.exists(wav))
        check("删音色：selection.json 恢复一致", snapshot(sel_path) == sel_before)

    # ---------- 5. 选角清除音色（保留规格）----------
    if role:
        cfg_path = os.path.join(ROOT, "data", "cast.json")
        cfg_before = sha(cfg_path)
        eid = do_delete("cast", role, book=book_dir)
        check("清音色：wav 消失", bool(eid) and not _wavs_of(role))
        cfg = json.load(open(cfg_path, encoding="utf-8"))
        check("清音色：规格保留",
              any(v.get("role") == role for v in cfg.get("voices") or []))
        do_restore(eid)
        check("清音色：wav 回来", bool(_wavs_of(role)))
        check("清音色：规格未被动过", sha(cfg_path) == cfg_before)

    # ---------- 6. 任务记录 ----------
    # 用临时探针，不用真实任务记录：测试脚本不该动用户的历史。
    # （早期版本这里删的是真实记录，某次恢复失败后被「清空回收站」永久清掉，
    #   六条任务历史就这么没了。现在只碰自己造的探针。）
    jobs_dir = P.JOBS_DIR
    probe_job = os.path.join(jobs_dir, "__e2e_probe__.json")
    with open(probe_job, "w", encoding="utf-8") as fh:
        json.dump({"job_id": "__e2e_probe__", "book": "归途灯火", "pid": 0,
                   "started": "2026-12-07 00:00:00", "status": "finished",
                   "mode": "full", "log": "", "tempo": None, "force": False,
                   "range": {"from": None, "to": None, "only": [1]}},
                  fh, ensure_ascii=False)
    before = sha(probe_job)
    eid = do_delete("job", "__e2e_probe__")
    check("删任务：记录消失", bool(eid) and not os.path.exists(probe_job))
    do_restore(eid)
    check("删任务：恢复后一致", os.path.exists(probe_job) and sha(probe_job) == before)
    os.remove(probe_job)

    # ---------- 回收站清空 ----------
    # 只清自己造的那条（走 ids），不碰用户放在回收站里的东西。
    # 「全清」是不可恢复的，不该由测试脚本替用户做主。
    sys.path.insert(0, os.path.join(ROOT, "tools"))
    import deleter as D
    probe_dir = os.path.join(P.OUTPUTS, "_e2e_probe")
    os.makedirs(probe_dir, exist_ok=True)
    probe = os.path.join(probe_dir, "x.txt")
    with open(probe, "w", encoding="utf-8") as fh:
        fh.write("x")
    D.apply_actions([D.move_action(probe)], "trash", "e2e", "清空测试条目")
    eid = next((e.get("id") for e in D.trash_list()
                if e.get("label") == "清空测试条目"), None)
    r = http("/api/trash/empty", "POST", {"ids": [eid]})
    left = [e.get("id") for e in http("/api/trash").get("entries") or []]
    # 只清自己造的那条：回收站里可能有用户自己删的东西，不该被测试顺手清掉
    check("清空回收站（指定条目）", bool(r.get("ok")) and eid not in left,
          r.get("message"))
    shutil.rmtree(probe_dir, ignore_errors=True)

    print("\n端到端：%d 项失败" % len(fails))
    for f in fails:
        print("  失败：" + f)
    if fails:
        print("备份留在：%s（先别删，用于手工还原）" % BACKUP)
    else:
        shutil.rmtree(BACKUP, ignore_errors=True)
        print("全部通过，备份已清理")
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
