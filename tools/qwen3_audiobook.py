#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Qwen3-TTS 有声书合成流水线。

与 build_audiobook.py（IndexTTS 版）的差异：
- 不靠参考音频克隆任意音色，而是每个角色固定一条「设计音色参考」，
  固化为 clone prompt 后全书复用 —— 这是保证长篇音色一致的核心。
- 首章不套八维情绪向量（Qwen3-TTS 无此参数），情绪由文本与克隆参考决定。

两种运行方式：
  1. 单章模式（人工调试）
       python tools\\qwen3_audiobook.py scripts\\某书\\chapter001.txt
  2. 常驻模式（批量调度器使用，模型只加载一次，省每章约 60s 冷启动）
       python tools\\qwen3_audiobook.py --serve
     stdin 每行一个 JSON：
       {"chapter":"chapter001","script":"...","out":"outputs/qwen_audiobook/chapter001"}
     stdout 每行一个 JSON 结果（日志全部走 stderr，两者不混流）。

失败处理原则：任何一段合成失败都不再静默跳过。段级失败会记录进
status.json 并让退出码为 4，由调度器决定重跑或中止，避免「成品缺句
但流程显示成功」。
"""
import argparse
import hashlib
import json
import os
import re
import sys
import time
import wave

import numpy as np
import torch

HERE = os.path.dirname(os.path.abspath(__file__))
AUDIOBOOK_ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import paths as P
sys.path.insert(0, os.path.join(AUDIOBOOK_ROOT, "indextts25-desktop-t8"))

from qwen3tts_test import save_wav  # noqa: E402
from build_audiobook import parse_script, ScriptError  # noqa: E402,F401

BASE_DIR = os.path.join(AUDIOBOOK_ROOT, "models", "Qwen3-TTS", "Qwen3-TTS-12Hz-1.7B-Base")
CAST_OUT = P.CAST_OUT
# 当前合成的书名。参考音色按书存放（outputs/cast/<书名>/），这里决定去哪找。
BOOK = ""
DEFAULT_ROLE = "旁白"
# 旁白用清朗版（125Hz），文本与其参考音频必须一致
NARRATOR_VARIANT = "旁白_b_清朗"
NARRATOR_TEXT = "傍晚的风从街口吹过来，路灯一盏接一盏亮起，远处传来零星的脚步声。"
SR_OUT = 24000

# ---- 段间静音：按标点分级（参照技术选型报告 §5.2 ②）----
PAUSE = {
    "comma": 220,      # ，、；： 句内停顿
    "sentence": 520,   # 。！？ 句间停顿
    "ellipsis": 680,   # …… —— 欲言又止、留白
    "none": 400,       # 段末无标点（被截断的句子）
    "attribution": 130,  # 「林深道：」这类引出语，紧跟台词，不宜久停
    "list": 140,       # 、 列举项之间，短促换气
}
ROLE_CHANGE_BONUS_MS = 120   # 换人说话时额外留一点，帮助听众分清角色
CHAPTER_EDGE_MS = 900        # 章首、章尾留白
# 「某某道：」「他说：」这类前置引出语，本身是下一句台词的引子
ATTRIBUTION_RE = re.compile(
    r"(?:道|说|问|答|喊|叫|嚷|嘟囔|低语|开口|笑道|叹道|应道|想道)\s*[：:]\s*$")
PAUSE_MARKER_RE = re.compile(r"(?:<|\[)\s*(?:pause|停顿)\s*(?:=|:)\s*[^>\]]*(?:>|\])")

EXIT_OK = 0
EXIT_UNDEFINED_ROLE = 3
EXIT_SEGMENT_FAILED = 4


def log(*args, **kwargs):
    """日志一律走 stderr：stdout 留给 --serve 的 JSON 协议。"""
    kwargs.setdefault("flush", True)
    print(*args, file=sys.stderr, **kwargs)


def gap_after(text, role, next_role=None, is_last=False):
    """根据句末标点决定该段之后的静音时长（毫秒）。"""
    if is_last:
        return CHAPTER_EDGE_MS
    cleaned = PAUSE_MARKER_RE.sub("", text).strip()
    # 前置引出语（「林深道：」）后面紧跟的就是台词，留白太大会让句子断开，
    # 也不加换人加成——它们是同一句话的两半。
    if cleaned and ATTRIBUTION_RE.search(cleaned):
        return PAUSE["attribution"]
    if not cleaned:
        base = PAUSE["none"]
    else:
        tail = cleaned[-1]
        if tail in "。！？!?”\"'」』":
            base = PAUSE["sentence"]
        elif tail == "、":
            base = PAUSE["list"]
        elif tail in "，、；：,;:":
            base = PAUSE["comma"]
        elif tail in "…—-.~～":
            base = PAUSE["ellipsis"]
        else:
            base = PAUSE["none"]
    if next_role and next_role != role:
        base += ROLE_CHANGE_BONUS_MS
    return base


def load_cast():
    cast_path = os.path.join(AUDIOBOOK_ROOT, "data", "cast.json")
    try:
        cast = json.load(open(cast_path, encoding="utf-8"))
    except (OSError, ValueError):
        # 没有音色规格确实没法合成，但错误信息要能指导下一步，
        # 而不是甩一个 FileNotFoundError 堆栈给用户。
        raise RuntimeError(
            "音色规格缺失：%s\n"
            "  先到「音色库」设计或克隆音色（也可以从回收站恢复被清掉的规格）。" % cast_path)
    return {v["role"]: v for v in cast["voices"]}


_FP_CACHE = {}


def voice_fingerprint(path):
    """音色文件内容指纹。

    manifest 的缓存 key 必须包含它：否则换了某个角色的 wav 之后，
    文本与角色名没变，key 也不变，会继续复用旧音色的音频，
    出现「换了音色但成品没换」的假象。
    """
    if path in _FP_CACHE:
        return _FP_CACHE[path]
    h = hashlib.sha1()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    fp = h.hexdigest()[:12]
    _FP_CACHE[path] = fp
    return fp


class UndefinedRole(Exception):
    def __init__(self, roles):
        self.roles = roles
        super().__init__("未定义音色的角色：" + ", ".join(roles))


def find_cast_wav(role, book=""):
    """参考音色文件的查找顺序：

      1. outputs/cast/<书名>/<角色>.wav   这本书自己的（按书存放）
      2. outputs/cast/<角色>.wav          旧结构，兼容存量
      3. outputs/cast/*/<角色>.wav        别的书目录里的同一份（跨书共用角色）
      4. outputs/_archive/cast_flat/     迁移前的归档

    找不到就返回第一个应该存在的路径，交给调用方报错——
    报错信息里要写清楚去哪儿看。
    """
    book = book or BOOK
    first = os.path.join(CAST_OUT, book, role + ".wav") if book \
        else os.path.join(CAST_OUT, role + ".wav")
    cands = []
    if book:
        cands.append(os.path.join(CAST_OUT, book, role + ".wav"))
    cands.append(os.path.join(CAST_OUT, role + ".wav"))
    if os.path.isdir(CAST_OUT):
        for name in sorted(os.listdir(CAST_OUT)):
            if name.startswith("."):
                continue
            p = os.path.join(CAST_OUT, name, role + ".wav")
            if os.path.isfile(p):
                cands.append(p)
    cands.append(os.path.join(P.ARCHIVE_DIR, "cast_flat", role + ".wav"))
    for c in cands:
        if os.path.isfile(c):
            return c
    return first


def narrator_spec(book=""):
    path = find_cast_wav(NARRATOR_VARIANT, book)
    if not os.path.exists(path):
        raise RuntimeError(f"旁白音色文件缺失：{path}")
    return path, NARRATOR_TEXT


def ref_spec(role, cast, allow_fallback=False, book=""):
    """返回 (参考音频路径, 参考文本)。

    关键约束：cast.json 里有定义、但对应 wav 不存在时，**直接报错**。
    旧实现会静默回退到旁白音色，导致该角色变成旁白的声音（多数情况性别都错），
    而日志里一点痕迹都没有。
    """
    if role in (NARRATOR_VARIANT, DEFAULT_ROLE):
        return narrator_spec(book)
    item = cast.get(role)
    path = find_cast_wav(role, book)
    if item is None:
        if allow_fallback:
            log(f"  [WARN] 角色「{role}」未登记，按 --allow-fallback 借用旁白音色")
            return narrator_spec(book)
        raise UndefinedRole([role])
    if not os.path.exists(path):
        raise RuntimeError(
            f"角色「{role}」在 cast.json 有定义，但音色文件缺失：{path}\n"
            f"  请重新生成：envs\\qwen3tts\\Scripts\\python.exe tools\\build_cast.py --only \"{role}\"")
    if not item.get("sample"):
        raise RuntimeError(f"角色「{role}」缺少参考文本 sample 字段，无法固化克隆提示")
    return path, item["sample"]


def read_wav(path):
    w = wave.open(path, "rb")
    d = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32)
    sr = w.getframerate()
    w.close()
    return d / 32768.0, sr


def to_rate(data, sr, target=SR_OUT):
    """采样率归一。拼接时零填充按 SR_OUT 计算，源采样率不一致会导致变速变调。"""
    if sr == target or len(data) == 0:
        return data
    n = int(round(len(data) * target / sr))
    if n <= 1:
        return data
    src = np.arange(len(data), dtype=np.float64)
    dst = np.linspace(0, len(data) - 1, n)
    return np.interp(dst, src, data).astype(np.float32)


def trim_silence(data, sr, keep_ms=30):
    """裁掉段首尾静音，但保留 keep_ms 的气口。

    TTS 每段输出两端各有约 200-300 ms 空白。若直接拼接，实际停顿 =
    段尾静音 + 设定间隔 + 段首静音，会把按标点算好的节奏整体拉长一倍，
    听感发拖。裁到只剩 30 ms 后，段间停顿才等于规则值。
    """
    if len(data) == 0:
        return data
    peak = float(np.abs(data).max())
    thr = max(0.0015, peak * 0.008)
    loud = np.where(np.abs(data) > thr)[0]
    if len(loud) == 0:
        return data
    keep = int(sr * keep_ms / 1000)
    start = max(0, loud[0] - keep)
    end = min(len(data), loud[-1] + keep)
    return data[start:end]


def apply_tempo(wav_path, tempo):
    """按 tempo 改写 wav 的语速（<1 更慢），音高不变。返回新的时长（秒）。

    Qwen3-TTS 的 generate_voice_clone 没有语速参数，克隆会连参考音频的节奏
    一起学走，想整体放慢只能在成品上做时间伸缩。ffmpeg 的 atempo 是 WSOLA，
    0.85–1.15 区间几乎听不出损伤；超出这个范围要串联多级处理。
    """
    import shutil
    import subprocess

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return None
    tmp = wav_path + ".tempo.wav"
    cmd = [ffmpeg, "-hide_banner", "-nostats", "-y", "-i", wav_path,
           "-filter:a", f"atempo={tempo:g}",
           "-ar", str(SR_OUT), "-ac", "1", "-c:a", "pcm_s16le", tmp]
    proc = subprocess.run(cmd, capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    if proc.returncode != 0 or not os.path.exists(tmp):
        log("  [WARN] ffmpeg atempo 失败:", (proc.stderr or "")[-200:])
        return None
    os.replace(tmp, wav_path)
    data, sr = read_wav(wav_path)
    return len(data) / float(sr)


def write_json_atomic(path, obj):
    """原子写 + 重试，避免 Windows 偶发占用把整章进度打掉。"""
    tmp = path + ".tmp"
    last = None
    for i in range(5):
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(obj, fh, ensure_ascii=False, indent=1)
            os.replace(tmp, path)
            return
        except PermissionError as exc:
            last = exc
            time.sleep(0.4 * (i + 1))
    raise last


def load_model():
    from qwen_tts import Qwen3TTSModel
    log("加载 Base 模型…")
    t0 = time.time()
    model = Qwen3TTSModel.from_pretrained(BASE_DIR, device_map="cuda:0", dtype=torch.bfloat16)
    log(f"  加载完成 {time.time()-t0:.1f}s")
    return model


def ensure_prompts(model, prompts, roles, cast, allow_fallback=False):
    """按需固化克隆提示，跨章复用。"""
    todo = [r for r in ([NARRATOR_VARIANT] + list(roles)) if r not in prompts]
    for role in todo:
        path, text = ref_spec(role, cast, allow_fallback, BOOK)
        audio, sr = read_wav(path)
        audio = to_rate(audio, sr)
        t1 = time.time()
        prompts[role] = model.create_voice_clone_prompt(ref_audio=(audio, SR_OUT), ref_text=text)
        log(f"  固化 {role:<10} {os.path.basename(path)}  {time.time()-t1:.1f}s")
    return prompts


_EVENT_SINK = None


def emit_event(**kw):
    """段级进度事件，只在常驻模式下启用。

    为什么走 stdout 而不是另开文件/管道：父进程此刻正阻塞在 readline 上等
    本章的返回值，这条通道是唯一「已经在被监听」的通道，多开文件反而要额外
    进程轮询。协议用 event 键与响应区分——响应一定带 status、事件一定带
    event 且不带 status，父进程据此分流，不会把进度行当成章节结果。
    """
    if _EVENT_SINK is None:
        return
    try:
        _EVENT_SINK(json.dumps({"event": kw}, ensure_ascii=False))
    except Exception:
        pass


def synthesize_chapter(model, prompts, cast, script_path, out_dir, args):
    """合成一章，返回状态字典。前置错误（角色缺音色）以异常抛出。"""
    t_start = time.time()
    stem = os.path.splitext(os.path.basename(script_path))[0]
    seg_dir = os.path.join(out_dir, "segments")
    os.makedirs(seg_dir, exist_ok=True)

    content = open(script_path, encoding="utf-8-sig").read()
    lines, warnings = parse_script(content, default_role=DEFAULT_ROLE,
                                   default_language="ZH",
                                   max_line_chars=args.max_line_chars)
    for w in warnings[:5]:
        log("  [WARN]", w)
    if len(warnings) > 5:
        log(f"  [WARN] 另有 {len(warnings)-5} 条解析告警")
    if args.limit:
        lines = lines[:args.limit]

    roles = sorted({ln.role for ln in lines} - {DEFAULT_ROLE, NARRATOR_VARIANT})
    missing = [r for r in roles if r not in cast]
    if missing and not args.allow_fallback:
        raise UndefinedRole(missing)

    ensure_prompts(model, prompts, roles, cast, args.allow_fallback)
    log(f"共 {len(lines)} 段 | 角色 {', '.join(roles) if roles else '（仅旁白）'}")

    manifest_path = os.path.join(out_dir, "manifest.json")
    manifest = {"script": os.path.abspath(script_path), "engine": "qwen3-tts-base",
                "segments": {}}
    if os.path.exists(manifest_path):
        try:
            manifest = json.load(open(manifest_path, encoding="utf-8"))
        except Exception:
            pass
    manifest.setdefault("segments", {})

    timeline, failures = [], []
    speakable = sum(1 for ln in lines if ln.speech_text.strip()) or 1
    _done = [0]

    def seg_ev(role, dur=0.0, cached=0, failed=0):
        _done[0] += 1
        emit_event(kind="segment", done=_done[0], total=speakable, role=role,
                   dur=round(dur, 2), cached=cached, failed=failed,
                   ts=time.strftime("%H:%M:%S"))

    emit_event(kind="chapter_start", chapter=stem, total=speakable,
               cached=0, ts=time.strftime("%H:%M:%S"))
    t_seg = time.time()
    for i, ln in enumerate(lines, 1):
        role_key = ln.role if ln.role in prompts else NARRATOR_VARIANT
        text = ln.speech_text
        if not text.strip():
            continue
        ref_path = find_cast_wav(NARRATOR_VARIANT if role_key == NARRATOR_VARIANT
                                 else role_key, BOOK)
        vfp = voice_fingerprint(ref_path) if os.path.exists(ref_path) else "narr"
        key = hashlib.sha1(
            f"{text}|{role_key}|{ln.duration_factor}|{vfp}".encode("utf-8")).hexdigest()[:16]
        seg_path = os.path.join(seg_dir, f"{i:05d}-{key}.wav")
        rec = manifest["segments"].get(key)

        if os.path.exists(seg_path) and rec and rec.get("status") == "done":
            data, sr = read_wav(seg_path)
            data = to_rate(data, sr)
            dur = len(data) / SR_OUT
            seg_ev(ln.role, dur, cached=1)
        else:
            t1 = time.time()
            try:
                wavs, sr = model.generate_voice_clone(
                    text=text, language="Chinese", voice_clone_prompt=prompts[role_key])
                arr = np.squeeze(wavs[0])
                save_wav(seg_path, arr, sr)
                data, sr = read_wav(seg_path)
                data = to_rate(data, sr)
                dur = len(data) / SR_OUT
                manifest["segments"][key] = {
                    "role": ln.role, "file": seg_path, "status": "done",
                    "text": text, "dur": round(dur, 3), "voice_fp": vfp,
                }
                log(f"  [{i:3d}/{len(lines)}] {ln.role:<6} {dur:5.2f}s  "
                    f"生成{time.time()-t1:5.1f}s  {text[:24]}")
                seg_ev(ln.role, dur, cached=0)
                if len(manifest["segments"]) % 10 == 0:
                    write_json_atomic(manifest_path, manifest)
            except Exception as exc:
                failures.append({"index": i, "role": ln.role,
                                 "text": text[:40], "error": str(exc)[:160]})
                log(f"  [{i:3d}/{len(lines)}] {ln.role:<6} 失败: {exc}")
                seg_ev(ln.role, 0.0, failed=1)
                continue

        timeline.append({"index": i, "role": ln.role,
                         "text": ln.display_text() if callable(getattr(ln, "display_text", None)) else text,
                         "dur": round(dur, 3), "path": seg_path, "data": data})

    tempo = float(getattr(args, "tempo", 1.0) or 1.0)
    for idx, item in enumerate(timeline):
        nxt = timeline[idx + 1]["role"] if idx + 1 < len(timeline) else None
        gap = gap_after(item["text"], item["role"], nxt,
                        is_last=(idx == len(timeline) - 1))
        # 变速会把停顿一起压缩/拉长，所以先在「快域」里按 1/tempo 预补偿，
        # 变速之后的真实停顿仍等于 gap_after 设计值。
        item["gap_ms"] = gap / tempo if tempo != 1.0 else gap

    log("拼接…")
    emit_event(kind="phase", phase="concat", ts=time.strftime("%H:%M:%S"))
    edge = int(SR_OUT * (CHAPTER_EDGE_MS / tempo) / 1000)
    chunks = [np.zeros(edge, dtype=np.float32)]
    cursor = edge / float(SR_OUT)
    for item in timeline:
        data = item.pop("data", None)
        if data is None:
            if not os.path.exists(item["path"]):
                continue
            data, sr = read_wav(item["path"])
            data = to_rate(data, sr)
        if not args.no_trim:
            data = trim_silence(data, SR_OUT)
        item["dur"] = round(len(data) / SR_OUT, 3)
        item["start"] = round(cursor, 3)
        cursor += item["dur"] + item["gap_ms"] / 1000.0
        chunks.append(data.astype(np.float32))
        chunks.append(np.zeros(int(SR_OUT * item["gap_ms"] / 1000), dtype=np.float32))

    wav_path = os.path.join(out_dir, stem + ".wav")
    total = 0.0
    if chunks:
        full = np.concatenate(chunks)
        peak = float(np.abs(full).max()) or 1.0
        if peak > 0.99:
            full = full * (0.95 / peak)
        with wave.open(wav_path, "wb") as h:
            h.setnchannels(1)
            h.setsampwidth(2)
            h.setframerate(SR_OUT)
            h.writeframes((np.clip(full, -1, 1) * 32767).astype(np.int16).tobytes())
        total = len(full) / SR_OUT

        # 整体变速（音高不变）。哲理类文本需要更慢的语速，但 TTS 接口没有
        # 语速参数，只能在拼接后统一 atempo。atempo 是 WSOLA 时间伸缩，
        # 0.85–1.15 范围内几乎不可闻损伤。
        if tempo != 1.0:
            slow = apply_tempo(wav_path, tempo)
            if slow:
                total = slow
            else:
                log("  [WARN] 变速失败，保留原速成品")

        log(f"成品: {wav_path}  {total/60:.2f} 分钟"
            + (f"（语速 {tempo:g}x）" if tempo != 1.0 else ""))

        # 时间轴是在「快域」里累加的，变速后要换算回真实播放时间，
        # 否则 SRT 整体会提前。
        if tempo != 1.0:
            for item in timeline:
                item["start"] = round(item["start"] / tempo, 3)
                item["dur"] = round(item["dur"] / tempo, 3)
                item["gap_ms"] = round(item["gap_ms"] * tempo, 1)

        def ts(t):
            h_, r = divmod(t, 3600)
            m_, s_ = divmod(r, 60)
            return f"{int(h_):02d}:{int(m_):02d}:{int(s_):02d},{int((s_ % 1) * 1000):03d}"

        with open(os.path.join(out_dir, stem + ".srt"), "w", encoding="utf-8") as f:
            for n, item in enumerate(timeline, 1):
                start = item["start"]
                f.write(f"{n}\n{ts(start)} --> {ts(start + item['dur'])}\n{item['text']}\n\n")

        tl = [{k: item[k] for k in ("index", "role", "text", "start", "dur", "gap_ms")}
              for item in timeline]
        write_json_atomic(os.path.join(out_dir, stem + ".timeline.json"), tl)
    else:
        write_json_atomic(os.path.join(out_dir, stem + ".timeline.json"), [])

    write_json_atomic(manifest_path, manifest)

    result = {
        "chapter": stem, "status": "ok" if not failures else "incomplete",
        "out": out_dir, "wav": wav_path,
        "segments": len(timeline), "expected": len(lines),
        "failed_segments": failures, "duration": round(total, 2),
        "elapsed": round(time.time() - t_start, 1),
        "finished_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    write_json_atomic(os.path.join(out_dir, "status.json"), result)
    log(f"\n完成 {len(timeline)}/{len(lines)} 段，失败 {len(failures)} 段，"
        f"耗时 {result['elapsed']}s")
    return result


def vram_stats():
    """显存三件套（单位 GB）。

    已分配 allocated = 真正存活的张量；
    已预留 reserved  = PyTorch 缓存分配器向驱动申请的额度（含碎片）。
    两者差得多，说明占的是分配器缓存而不是模型真的需要那么多。
    """
    try:
        if not torch.cuda.is_available():
            return None
        return {
            "alloc": torch.cuda.memory_allocated() / 1024 ** 3,
            "resv": torch.cuda.memory_reserved() / 1024 ** 3,
            "peak": torch.cuda.max_memory_allocated() / 1024 ** 3,
        }
    except Exception:
        return None


def serve(args):
    """常驻模式：模型只加载一次，按 stdin 的 JSON 行逐章合成。"""
    global _EVENT_SINK
    # 协议固定 UTF-8：父进程按 UTF-8 写、按 UTF-8 读。
    # 不显式指定时，Windows 在 cmd.exe 下会用 ANSI 代码页，中文路径会乱码。
    for stream in (sys.stdin, sys.stdout):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    cast = load_cast()
    model = load_model()
    prompts = {}
    log("就绪，等待任务（stdin JSON 行）")
    # 握手：父进程据此确认 worker 已就绪。
    # 必须先发这一行，否则 transformers 的启动警告（会打到 stdout）会被
    # 父进程当成第一个任务的返回值，导致 "worker 返回非 JSON"。
    print(json.dumps({"status": "ready"}), flush=True)
    _EVENT_SINK = lambda s: print(s, flush=True)
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            req = json.loads(raw)
        except json.JSONDecodeError as exc:
            print(json.dumps({"status": "error", "error": f"bad json: {exc}"}, ensure_ascii=False),
                  flush=True)
            continue
        if req.get("cmd") == "exit":
            break
        script = req.get("script")
        out_dir = req.get("out")
        chapter = req.get("chapter") or (
            os.path.splitext(os.path.basename(script))[0] if script else "?")
        saved_limit = args.limit
        if "limit" in req:
            args.limit = int(req.get("limit") or 0)
        try:
            if not script or not out_dir:
                raise ValueError("缺少 script / out 字段")
            res = synthesize_chapter(model, prompts, cast, script, out_dir, args)
        except UndefinedRole as exc:
            res = {"status": "undefined_role", "missing_roles": exc.roles, "error": str(exc)}
        except Exception as exc:
            res = {"status": "error", "error": str(exc)[:400]}
        finally:
            args.limit = saved_limit
            # 常驻模式下显存会随章节累积（CUDA 缓存碎片），实测连续跑 1 小时后
            # 单段耗时从 10s 涨到 33s、GPU 利用率掉到 27%。每章结束主动回收。
            before = vram_stats()
            try:
                torch.cuda.empty_cache()
            except Exception:
                pass
            after = vram_stats()
            if before:
                log(f"  显存：本章峰值 {before['peak']:.2f} GB，"
                    f"回收前 已分配 {before['alloc']:.2f} / 已预留 {before['resv']:.2f} GB，"
                    f"回收后 {after['resv']:.2f} GB")
                try:
                    torch.cuda.reset_peak_memory_stats()
                except Exception:
                    pass
        res["chapter"] = chapter
        print(json.dumps(res, ensure_ascii=False), flush=True)
    log("worker 退出")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("script", nargs="?", help="剧本文件路径（单章模式）")
    ap.add_argument("--serve", action="store_true", help="常驻模式，从 stdin 读任务")
    ap.add_argument("-o", "--out", default=None, help="输出目录")
    ap.add_argument("--limit", type=int, default=0, help="只跑前 N 段，0 表示全部")
    ap.add_argument("--max-line-chars", type=int, default=90,
                    help="单段文本上限，超长会按句/逗号切开；默认 90 "
                         "（实测 200 字一段时排比句会被一口气念完）")
    ap.add_argument("--allow-fallback", action="store_true",
                    help="允许未登记角色借用旁白音色（默认禁止）")
    ap.add_argument("--book", default="",
                    help="书名。参考音色按书存放（outputs/cast/<书名>/），"
                         "决定从哪个目录找音色文件")
    ap.add_argument("--no-trim", action="store_true",
                    help="不裁剪段首尾静音（默认裁剪，使段间停顿等于标点规则值）")
    ap.add_argument("--tempo", type=float, default=1.0,
                    help="整体语速倍率，1.0 原速，0.9 表示放慢到九成（音高不变）；"
                         "哲理、严肃类文本建议 0.88–0.92")
    args = ap.parse_args()

    global BOOK
    BOOK = (args.book or "").strip()

    if args.serve:
        serve(args)
        return EXIT_OK
    if not args.script:
        ap.error("需要剧本路径，或使用 --serve")

    stem = os.path.splitext(os.path.basename(args.script))[0]
    if args.limit and not args.out:
        # 冒烟测试绝不能污染正式目录：--limit 时自动隔离
        out_dir = os.path.join(P.OUTPUTS, "_smoke", stem)
        log(f"[WARN] --limit 模式，输出隔离到 {out_dir}，不写入正式产物")
    else:
        out_dir = args.out or os.path.join(P.AUDIOBOOK_DIR, stem)
    os.makedirs(out_dir, exist_ok=True)

    cast = load_cast()
    model = load_model()
    try:
        res = synthesize_chapter(model, {}, cast, args.script, out_dir, args)
    except UndefinedRole as exc:
        log(f"\n[ERROR] 以下角色未在 data\\cast.json 中定义音色：{', '.join(exc.roles)}")
        log("        直接合成会让它们借用旁白音色，导致性别错位。")
        log(f"        请先执行：build_cast.py --only \"{','.join(exc.roles)}\"")
        log("        确需临时使用旁白音色，请加 --allow-fallback")
        return EXIT_UNDEFINED_ROLE
    return EXIT_OK if res["status"] == "ok" else EXIT_SEGMENT_FAILED


if __name__ == "__main__":
    sys.exit(main())
