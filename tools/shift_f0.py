# -*- coding: utf-8 -*-
"""把音色文件的基频移到目标值（音色底子不变）。

VoiceDesign 生成的男声基本落在 109-196 Hz，够不到更低沉的音区。
直接改描述收益有限，用 asetrate 改播放速率 + atempo 还原时长即可整体降调：
    asetrate = sr * r,  atempo = 1 / r   (r = 目标F0 / 当前F0)
共振峰一起下移，听感更像胸腔厚的成年男声。

用法：
    python tools/shift_f0.py --role 示例角色 --to 95
    python tools/shift_f0.py --role 另一位角色 --to 143 --dry-run
"""
import argparse
import os
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)

from f0_hps import f0_hps  # noqa: E402

CAST = os.path.join(ROOT, "outputs", "cast")


def shift(src, dst, ratio, sr=24000):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise SystemExit("找不到 ffmpeg")
    af = (f"asetrate={int(round(sr * ratio))},"
          f"atempo={1.0 / ratio:.6f},aresample={sr}")
    cmd = [ffmpeg, "-hide_banner", "-nostats", "-y", "-i", src,
           "-af", af, "-ar", str(sr), "-ac", "1", "-c:a", "pcm_s16le", dst]
    proc = subprocess.run(cmd, capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise SystemExit("ffmpeg 失败：" + (proc.stderr or "")[-300:])


def main():
    ap = argparse.ArgumentParser(description="按目标基频给音色降调/升调")
    ap.add_argument("--role", required=True)
    ap.add_argument("--to", type=float, required=True, help="目标基频 Hz")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass

    src = os.path.join(CAST, args.role + ".wav")
    if not os.path.exists(src):
        raise SystemExit(f"找不到 {src}")
    cur, n = f0_hps(src)
    if cur <= 0:
        raise SystemExit("测不出基频，放弃")
    ratio = args.to / cur
    semitones = 12 * (args.to / cur and __import__("math").log2(ratio))
    print(f"{args.role}: {cur:.0f} Hz → {args.to:.0f} Hz  "
          f"(ratio {ratio:.3f}, {semitones:+.1f} 半音)")
    if args.dry_run:
        return 0

    backup = os.path.join(ROOT, "outputs", "_archive", "cast_backup",
                          f"{args.role}_pre_shift.wav")
    os.makedirs(os.path.dirname(backup), exist_ok=True)
    shutil.copy2(src, backup)

    tmp = src + ".shift.wav"
    shift(src, tmp, ratio)
    os.replace(tmp, src)
    new, _ = f0_hps(src)
    print(f"  完成：实测 {new:.0f} Hz（备份 {os.path.basename(backup)}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
