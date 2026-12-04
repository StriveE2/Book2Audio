#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""有声书后期：响度标准化（EBU R128 两遍法）+ 多章合并 + M4B 封装。

为什么必须两遍：
  一遍法的 loudnorm 是「边测边压」，对最长 7-8 分钟的整章音频会给不出稳定结果，
  且动态较大的段落会被压得失真。两遍法是先精确测量整章的真实响度，
  再把测量值喂回滤镜做线性增益，音质损失最小。

为什么不能在合成阶段做：
  TTS 每段是独立生成的，段与段之间响度有 1-3 dB 的天然差异。
  响度标准化必须放在「整章拼接完成之后」，否则测的是单段而非成品的响度。

用法：
    # 单个文件
    python tools\\postprocess_audio.py file outputs\\qwen_audiobook\\chapter01\\chapter01.wav

    # 整本书：批量标准化 + 合并 + M4B
    python tools\\postprocess_audio.py book --root outputs\\qwen_audiobook --out outputs\\final --m4b
"""
import argparse
import functools
import json
import os
import re
import shutil
import subprocess
import sys

# 有声书标准：-16 LUFS，真峰值 -1.5 dBTP
TARGET_I = -16.0
TARGET_TP = -1.5
TARGET_LRA = 11.0

# book 模式只认「像章节」的目录名，避免 smoke / unknown_role / 备份目录混进全书
CHAPTER_DIR_RE = re.compile(r"^(?:chapter|第)?\s*0*(\d+)\s*(?:章)?$", re.IGNORECASE)


def find_ffmpeg():
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    guess = os.path.expandvars(
        r"%LOCALAPPDATA%\Microsoft\WinGet\Packages\Gyan.FFmpeg_Microsoft.Winget.Source_8wekyb3d8bbwe"
        r"\ffmpeg-9.1-full_build\bin\ffmpeg.exe")
    if os.path.exists(guess):
        return guess
    raise SystemExit("[ERROR] 找不到 ffmpeg。请执行 winget install Gyan.FFmpeg")


def run(cmd):
    proc = subprocess.run(cmd, capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


@functools.lru_cache(maxsize=8)
def find_ffprobe(ffmpeg=None):
    """优先用与 ffmpeg 同目录的 ffprobe。

    winget 安装的 ffmpeg 未必把 bin 目录加进 PATH，此时 shutil.which 找不到
    ffprobe，probe_duration 会静默返回 0.0，导致所有章节被 min-duration 误杀。
    """
    if ffmpeg:
        cand = os.path.join(os.path.dirname(ffmpeg),
                            "ffprobe.exe" if os.name == "nt" else "ffprobe")
        if os.path.exists(cand):
            return cand
    return shutil.which("ffprobe")


def measure(ffmpeg, path, I=TARGET_I, TP=TARGET_TP, LRA=TARGET_LRA):
    """第一遍：只测不处理，返回 loudnorm 的测量 JSON。"""
    af = f"loudnorm=I={I}:TP={TP}:LRA={LRA}:print_format=json"
    code, out = run([ffmpeg, "-hide_banner", "-nostats", "-i", path,
                     "-af", af, "-f", "null", "-"])
    m = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", out, re.S)
    if not m:
        raise SystemExit(f"[ERROR] 测量失败（{os.path.basename(path)}）：\n{out[-600:]}")
    data = json.loads(m.group(0))
    out = {}
    for k, v in data.items():
        try:
            out[k] = float(v)
        except (TypeError, ValueError):
            out[k] = v          # normalization_type 这类字符串字段原样保留
    return out


def normalize(ffmpeg, src, dst, I=TARGET_I, TP=TARGET_TP, LRA=TARGET_LRA,
              fmt="mp3", quiet=False):
    """两遍法：先测，再按测量值做线性增益。"""
    mm = measure(ffmpeg, src, I, TP, LRA)
    # loudnorm 线性增益后真峰值可能超出目标，末尾加限制器。
    # 限制器作用在「样本峰值」上，而验收看的是「真峰值（intersample）」，
    # 两者通常差 0.3-0.5 dB，因此再留 1 dB 余量才能稳定压到目标内。
    limit_lin = 10 ** ((TP - 1.0) / 20.0)
    af = (f"loudnorm=I={I}:TP={TP}:LRA={LRA}"
          f":measured_I={mm['input_i']}:measured_TP={mm['input_tp']}"
          f":measured_LRA={mm['input_lra']}:measured_thresh={mm['input_thresh']}"
          f":offset={mm['target_offset']}:linear=true,"
          f"alimiter=limit={limit_lin:.4f}:level=false:attack=5:release=50")

    os.makedirs(os.path.dirname(os.path.abspath(dst)) or ".", exist_ok=True)
    if fmt == "mp3":
        codec = ["-ar", "24000", "-ac", "1", "-c:a", "libmp3lame", "-q:a", "2"]
    else:
        codec = ["-ar", "24000", "-ac", "1", "-c:a", "pcm_s16le"]

    code, out = run([ffmpeg, "-hide_banner", "-nostats", "-y", "-i", src,
                     "-af", af] + codec + [dst])
    if code != 0 or not os.path.exists(dst):
        raise SystemExit(f"[ERROR] 处理失败（{os.path.basename(src)}）：\n{out[-600:]}")

    if not quiet:
        print(f"  {os.path.basename(src)}: "
              f"输入 {mm['input_i']:.1f} LUFS / TP {mm['input_tp']:.1f} dBTP"
              f" → 目标 {I} LUFS")
    return mm


def verify(ffmpeg, path, I=TARGET_I, TP=TARGET_TP):
    """验收必须同时看响度与真峰值。

    只查 LUFS 会漏掉「响度达标但真峰值超标」的情况——之前实测出现过
    -1.1 dBTP 超标的成品，光看 -16 LUFS 是合格的，但播放器会削波。
    """
    mm = measure(ffmpeg, path, I, TP)
    ok_i = abs(mm["input_i"] - I) <= 1.5
    ok_tp = mm["input_tp"] <= TP + 0.2      # 留 0.2 dB 测量容差
    return mm, (ok_i and ok_tp)


def concat(ffmpeg, files, dst, fmt="mp3"):
    """按顺序拼接。全部经过标准化，参数一致，可直接 copy。"""
    list_path = os.path.join(os.path.dirname(os.path.abspath(dst)), "_concat_list.txt")
    with open(list_path, "w", encoding="utf-8") as f:
        for p in files:
            f.write("file '" + os.path.abspath(p).replace("\\", "/").replace("'", r"'\''") + "'\n")
    code, out = run([ffmpeg, "-hide_banner", "-nostats", "-y",
                     "-f", "concat", "-safe", "0", "-i", list_path,
                     "-c", "copy", dst])
    os.remove(list_path)
    if code != 0:
        raise SystemExit(f"[ERROR] 合并失败：\n{out[-600:]}")
    return dst


def write_ffmetadata(files, dst, title=None, ffmpeg=None):
    """生成 M4B 章节标记用的 ffmetadata。"""
    lines = [";FFMETADATA1"]
    if title:
        lines.append(f"title={title}")
    cursor = 0
    ffprobe = find_ffprobe(ffmpeg)
    for p in files:
        # 用 ffprobe 拿时长；没有 ffprobe 就跳过
        dur_ms = 0
        if ffprobe:
            code, out = run([ffprobe, "-v", "error", "-show_entries", "format=duration",
                             "-of", "default=nw=1:nk=1", p])
            try:
                dur_ms = int(float(out.strip()) * 1000)
            except Exception:
                dur_ms = 0
        name = os.path.splitext(os.path.basename(p))[0]
        lines += ["[CHAPTER]", "TIMEBASE=1/1000",
                  f"START={cursor}", f"END={cursor + dur_ms}", f"title={name}"]
        cursor += dur_ms
    with open(dst, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return dst


def cmd_file(args):
    ffmpeg = find_ffmpeg()
    src = args.input
    if not os.path.exists(src):
        raise SystemExit(f"[ERROR] 文件不存在：{src}")
    stem = os.path.splitext(os.path.basename(src))[0]
    dst = args.out or os.path.join(os.path.dirname(src), f"{stem}_loud.{args.format}")
    print(f"两遍法响度标准化 → {args.format.upper()}")
    mm = normalize(ffmpeg, src, dst, args.I, args.TP, args.LRA, args.format)
    after, ok = verify(ffmpeg, dst, args.I, args.TP)
    size = os.path.getsize(dst) / 1024 / 1024
    print(f"\n输出: {dst}  ({size:.1f} MB)")
    print(f"结果: {after['input_i']:.1f} LUFS / TP {after['input_tp']:.1f} dBTP "
          f"→ {'达标' if ok else '偏差偏大，建议检查源文件'}")
    return 0 if ok else 5


def probe_duration(ffmpeg, path):
    ffprobe = find_ffprobe(ffmpeg)
    if not ffprobe:
        return 0.0
    code, out = run([ffprobe, "-v", "error", "-show_entries", "format=duration",
                     "-of", "default=nw=1:nk=1", path])
    try:
        return float(out.strip())
    except Exception:
        return 0.0


def pick_chapter_wav(d, name):
    """在一个章节目录里挑出该用哪个 wav。

    旧实现取 os.listdir 里第一个 .wav，顺序由文件系统决定；一旦目录里出现
    chapter001_backup.wav 这类文件，可能整章用错源。现在优先取与目录同名的，
    多个候选时直接报错让人处理，不猜。
    """
    wavs = sorted(x for x in os.listdir(d) if x.lower().endswith(".wav"))
    if not wavs:
        return None
    exact = [x for x in wavs if os.path.splitext(x)[0] == name]
    if exact:
        return os.path.join(d, exact[0])
    if len(wavs) > 1:
        raise SystemExit(
            f"[ERROR] {d} 下有 {len(wavs)} 个 wav，无法确定用哪个：\n  "
            + "\n  ".join(wavs)
            + f"\n  请只保留与目录同名的 {name}.wav，其余移走后再跑。")
    return os.path.join(d, wavs[0])


def cmd_book(args):
    ffmpeg = find_ffmpeg()
    root = args.root
    chapters, skipped, ignored = [], [], []
    for name in sorted(os.listdir(root)):
        d = os.path.join(root, name)
        if not os.path.isdir(d):
            continue
        if not args.all_dirs and not CHAPTER_DIR_RE.match(name):
            ignored.append(name)
            continue
        cand = pick_chapter_wav(d, name)
        if not cand:
            continue
        dur = probe_duration(ffmpeg, cand)
        if dur < args.min_duration:
            skipped.append((name, round(dur, 1)))
            continue
        chapters.append(cand)

    if not chapters:
        raise SystemExit(f"[ERROR] 在 {root} 下没找到可用章节（最短时长阈值 {args.min_duration}s）")

    if ignored:
        print(f"已忽略非章节目录（加 --all-dirs 可关闭过滤）：{', '.join(ignored)}")

    # 按章号数字排序，避免 chapter10 排在 chapter2 前面
    def key(p):
        m = re.search(r"(\d+)", os.path.basename(os.path.dirname(p)))
        return int(m.group(1)) if m else 0

    # 同一章号只保留一份：chapter01 与 chapter001 是新旧命名并存时的典型重复，
    # 不去重会导致全书里同一章出现两遍。保留修改时间更新的那个。
    by_num, dup = {}, []
    for p in chapters:
        num = key(p)
        if num == 0:
            by_num[os.path.dirname(p)] = p
            continue
        if num in by_num:
            old = by_num[num]
            newer = p if os.path.getmtime(p) > os.path.getmtime(old) else old
            dup.append((num, os.path.basename(os.path.dirname(old)),
                        os.path.basename(os.path.dirname(p)),
                        os.path.basename(os.path.dirname(newer))))
            by_num[num] = newer
        else:
            by_num[num] = p
    if dup:
        print("同章号重复，已按修改时间取新（请确认）：")
        for num, a, b, chosen in dup:
            print(f"  第{num}章：{a} / {b} → 采用 {chosen}")
        print()
    chapters = list(by_num.values())
    chapters.sort(key=key)

    if skipped:
        print("已跳过（时长不足，疑似未完成的半成品）：")
        for name, dur in skipped:
            print(f"  {name}  {dur}s")
        print()

    print(f"共 {len(chapters)} 章，开始标准化")
    outs, used = [], {}
    for p in chapters:
        # 输出名用「目录名」而不是文件名，否则不同目录下的同名 wav 会互相覆盖
        base = os.path.basename(os.path.dirname(p))
        if base in used:
            base = f"{base}_{len(used)}"
        used[base] = True
        dst = os.path.join(args.out, f"{base}.{args.format}")
        normalize(ffmpeg, p, dst, args.I, args.TP, args.LRA, args.format)
        outs.append(dst)

    title = args.title or os.path.basename(os.path.abspath(root))
    full = os.path.join(args.out, f"{title}_full.{args.format}")
    concat(ffmpeg, outs, full, args.format)

    # 拼接校验：MP3 按帧拼接，出错时会静默丢帧，只靠耳朵发现太晚
    expect = sum(probe_duration(ffmpeg, p) for p in outs)
    actual = probe_duration(ffmpeg, full)
    tol = max(2.0, expect * 0.005)
    print(f"\n合并完成: {full}  ({os.path.getsize(full)/1024/1024:.1f} MB)")
    if expect and actual and abs(actual - expect) > tol:
        raise SystemExit(
            f"[ERROR] 合并时长异常：各章之和 {expect:.1f}s，实际 {actual:.1f}s，"
            f"差 {abs(actual-expect):.1f}s（容差 {tol:.1f}s）")
    print(f"时长校验通过：{actual:.1f}s（各章之和 {expect:.1f}s）")

    rc = 0
    if args.m4b:
        meta = write_ffmetadata(outs, os.path.join(args.out, "_chapters.txt"), title,
                                ffmpeg=ffmpeg)
        m4b = os.path.join(args.out, f"{title}.m4b")
        code, out = run([ffmpeg, "-hide_banner", "-nostats", "-y",
                         "-i", full, "-i", meta, "-map_metadata", "1",
                         "-c:a", "aac", "-b:a", "64k", "-movflags", "+faststart", m4b])
        if code == 0:
            print(f"M4B: {m4b}  ({os.path.getsize(m4b)/1024/1024:.1f} MB，含章节标记)")
        else:
            print(f"[ERROR] M4B 封装失败：{out[-300:]}")
            rc = 5

    after, ok = verify(ffmpeg, full, args.I, args.TP)
    print(f"全书响度: {after['input_i']:.1f} LUFS / TP {after['input_tp']:.1f} dBTP "
          f"→ {'达标' if ok else '需复查'}")
    if not ok:
        rc = rc or 5
    return rc


def main():
    ap = argparse.ArgumentParser(description="有声书后期：响度标准化 / 合并 / M4B")
    sub = ap.add_subparsers(dest="cmd", required=True)

    f = sub.add_parser("file", help="处理单个文件")
    f.add_argument("input")
    f.add_argument("-o", "--out", default=None)
    f.add_argument("--I", type=float, default=TARGET_I, help="目标响度 LUFS，默认 -16")
    f.add_argument("--TP", type=float, default=TARGET_TP, help="真峰值上限 dBTP，默认 -1.5")
    f.add_argument("--LRA", type=float, default=TARGET_LRA, help="响度范围，默认 11")
    f.add_argument("--format", choices=["mp3", "wav"], default="mp3")
    f.set_defaults(func=cmd_file)

    b = sub.add_parser("book", help="批量处理整本书并合并")
    b.add_argument("--root", required=True, help="包含各章节目录的根目录")
    b.add_argument("--out", required=True, help="输出目录")
    b.add_argument("--title", default=None, help="书名，用于输出文件名与元数据")
    b.add_argument("--m4b", action="store_true", help="额外封装带章节标记的 M4B")
    b.add_argument("--min-duration", type=float, default=60.0,
                   help="章节最短时长（秒），低于此值视为未完成的半成品并跳过，默认 60")
    b.add_argument("--all-dirs", action="store_true",
                   help="不做目录名过滤，处理 root 下所有含 wav 的子目录（默认只认 chapterNN / 第N章）")
    b.add_argument("--I", type=float, default=TARGET_I)
    b.add_argument("--TP", type=float, default=TARGET_TP)
    b.add_argument("--LRA", type=float, default=TARGET_LRA)
    b.add_argument("--format", choices=["mp3", "wav"], default="mp3")
    b.set_defaults(func=cmd_book)

    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
