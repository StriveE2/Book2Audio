"""对成品 mp3 做客观评估：时长、响度(LUFS)、真峰值、声道、码率、静音比例、角色分布。"""
import io
import json
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import paths as P  # noqa: E402
BOOK = os.environ.get("B2A_BOOK", "旧朝风云")
FINAL = os.path.join(P.FINAL_DIR, BOOK)
SCRIPTS = os.path.join(P.SCRIPTS_DIR, BOOK)


def ffprobe(path):
    p = subprocess.run(["ffprobe", "-v", "error", "-show_format", "-show_streams",
                        "-of", "json", path], capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    if p.returncode:
        return {}
    d = json.loads(p.stdout or "{}")
    a = next((s for s in d.get("streams", []) if s.get("codec_type") == "audio"), {})
    return {
        "dur": float(d.get("format", {}).get("duration") or 0),
        "size": int(d.get("format", {}).get("size") or 0),
        "bitrate": int(d.get("format", {}).get("bit_rate") or 0),
        "ch": a.get("channels"),
        "rate": a.get("sample_rate"),
        "codec": a.get("codec_name"),
    }


def loudness(path):
    p = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", path,
                        "-af", "ebur128=peak=true", "-f", "null", "-"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    txt = p.stderr or ""
    out = {}
    i = txt.rfind("Integrated loudness")
    seg = txt[i:] if i > 0 else txt
    m = re.search(r"\bI:\s*(-?[\d.]+)\s*LUFS", seg) or \
        re.search(r"\bI:\s*(-?[\d.]+)\s*LUFS", txt)
    if m:
        out["I"] = float(m.group(1))
    m = re.search(r"LRA:\s*(-?[\d.]+)\s*LU", seg) or \
        re.search(r"LRA:\s*(-?[\d.]+)\s*LU", txt)
    if m:
        out["LRA"] = float(m.group(1))
    m = re.search(r"Peak:\s*(-?[\d.]+)\s*dBFS", seg) or \
        re.search(r"TPK:\s*(-?[\d.]+)", txt)
    if m:
        out["peak"] = float(m.group(1))
    return out


def silence_seconds(path):
    p = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", path,
                        "-af", "silencedetect=n=-40dB:d=1.0", "-f", "null", "-"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    total = 0.0
    for m in re.finditer(r"silence_duration:\s*([\d.]+)", p.stderr or ""):
        total += float(m.group(1))
    return total


def script_stats(num):
    f = os.path.join(SCRIPTS, "chapter%03d.txt" % num)
    if not os.path.exists(f):
        return None
    roles, lines, chars, bad = {}, 0, 0, 0
    for ln in io.open(f, encoding="utf-8"):
        ln = ln.rstrip("\n")
        if not ln.strip():
            continue
        lines += 1
        parts = ln.split("|")
        if len(parts) < 2:
            bad += 1
            continue
        roles[parts[0]] = roles.get(parts[0], 0) + 1
        chars += len(parts[1])
    return {"lines": lines, "roles": roles, "chars": chars, "malformed": bad}


def main(nums):
    print("《%s》成品客观指标" % BOOK)
    print("%-4s %7s %8s %10s %5s %9s %8s %7s" % (
        "章", "时长", "大小MB", "码率kbps", "声道", "响度LUFS", "峰值dB", "静音s"))
    print("-" * 74)
    rows = []
    for n in nums:
        f = os.path.join(FINAL, "chapter%03d.mp3" % n)
        if not os.path.exists(f):
            print("%-4d  (缺文件)" % n)
            continue
        info = ffprobe(f)
        ld = loudness(f)
        sil = silence_seconds(f)
        dur = info.get("dur", 0)
        print("%-4d %7s %8.2f %10d %5s %9s %8s %7.1f" % (
            n, "%d:%02d" % (int(dur) // 60, int(dur) % 60),
            info.get("size", 0) / 1048576, info.get("bitrate", 0) // 1000,
            info.get("ch"), ld.get("I", "-"), ld.get("peak", "-"), sil))
        rows.append(dict(num=n, **info, **ld, silence=round(sil, 1)))

    print()
    print("剧本质量")
    for n in nums:
        s = script_stats(n)
        if not s:
            print("  ch%03d  无剧本" % n)
            continue
        tot = sum(s["roles"].values()) or 1
        top = sorted(s["roles"].items(), key=lambda x: -x[1])[:6]
        print("  ch%03d  %d 段 %d 字  畸形行 %d  角色 %d 个" % (
            n, s["lines"], s["chars"], s["malformed"], len(s["roles"])))
        print("         " + "  ".join("%s %.0f%%" % (r, c / tot * 100) for r, c in top))
    return rows


if __name__ == "__main__":
    nums = [int(x) for x in sys.argv[1:]] or [1]
    main(nums)
