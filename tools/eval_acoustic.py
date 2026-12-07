"""对一章的分段音频做声学验证。

1. 按角色聚合 F0 中位数 —— 证明不同角色确实用了不同嗓音
2. 段时长 / 字数 的语速分布 —— 检测是否有段落被截断或异常拉伸
3. voice_fp 一致性 —— 同一角色是否始终命中同一音色指纹
"""
import io
import json
import os
import statistics as st
import sys

import numpy as np
import torchaudio

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import paths as P  # noqa: E402
BOOK = os.environ.get("B2A_BOOK", "旧朝风云")


def load(path, sr=16000):
    wav, orig = torchaudio.load(path)
    if wav.shape[0] > 1:
        wav = wav.mean(0, keepdim=True)
    if orig != sr:
        wav = torchaudio.functional.resample(wav, orig, sr)
    return wav.squeeze(0).numpy().astype(np.float32), orig


def f0_median(x, sr=16000, fmin=70, fmax=400, frame=1024, hop=256):
    """自相关法估基频，只取有声帧的中位数。"""
    if len(x) < frame * 2:
        return None
    vals = []
    lo = int(sr / fmax)
    hi = int(sr / fmin)
    for start in range(0, len(x) - frame, hop):
        fr = x[start:start + frame]
        if np.sqrt((fr ** 2).mean()) < 0.01:      # 静音/极轻
            continue
        fr = fr - fr.mean()
        ac = np.correlate(fr, fr, mode="full")[frame - 1:]
        if ac[0] <= 0:
            continue
        seg = ac[lo:hi]
        if len(seg) == 0:
            continue
        k = int(np.argmax(seg)) + lo
        if ac[k] / ac[0] < 0.3:                    # 周期性不足，判为清音
            continue
        vals.append(sr / k)
    return float(np.median(vals)) if len(vals) >= 5 else None


def main(chapter):
    d = os.path.join(P.AUDIOBOOK_DIR, BOOK, "chapter%03d" % chapter)
    mf = os.path.join(d, "manifest.json")
    if not os.path.exists(mf):
        print("找不到 manifest：", mf)
        return 1
    m = json.load(io.open(mf, encoding="utf-8"))
    segs = m.get("segments") or {}
    rows = []
    for fp, s in segs.items():
        f = s.get("file")
        if not f or not os.path.exists(f):
            continue
        try:
            x, sr = load(f)
        except Exception as exc:
            print("  读失败", os.path.basename(str(f)), repr(exc))
            continue
        f0 = f0_median(x)
        dur = s.get("dur") or (len(x) / 16000.0)
        text = (s.get("text") or "").strip()
        nchar = len(text.replace(" ", ""))
        rows.append({
            "role": s.get("role") or "?", "f0": f0, "dur": dur,
            "chars": nchar, "fp": s.get("voice_fp") or "",
            "rms": float(np.sqrt((x ** 2).mean())), "text": text,
        })

    print("第%d章  %d 段有音频（manifest 共 %d 段）" % (chapter, len(rows), len(segs)))

    print()
    print("按角色：F0 与语速")
    print("  %-8s %4s %10s %10s %10s %9s" % ("角色", "段数", "F0中位", "F0四分位", "字/秒", "音色指纹"))
    by = {}
    for r in rows:
        by.setdefault(r["role"], []).append(r)
    for role, rs in sorted(by.items(), key=lambda kv: -len(kv[1])):
        f0s = [r["f0"] for r in rs if r["f0"]]
        cps = [r["chars"] / r["dur"] for r in rs if r["dur"] > 0 and r["chars"] > 0]
        fps = {r["fp"] for r in rs if r["fp"]}
        f0t = "%.0f Hz" % st.median(f0s) if f0s else "-"
        if len(f0s) >= 4:
            q = np.percentile(f0s, [25, 75])
            f0q = "%.0f-%.0f" % (q[0], q[1])
        else:
            f0q = "-"
        print("  %-8s %4d %10s %10s %10s %9s" % (
            role, len(rs), f0t, f0q,
            "%.2f" % st.median(cps) if cps else "-",
            (str(len(fps)) + " 种") if fps else "-"))

    # 语速离群：太快说明被截断，太慢说明被拉伸
    cps_all = [(r["chars"] / r["dur"], r) for r in rows if r["dur"] > 0.3 and r["chars"] >= 4]
    if cps_all:
        vals = [c for c, _ in cps_all]
        med = st.median(vals)
        print()
        print("语速基准 %.2f 字/秒（有效段 %d）" % (med, len(vals)))
        out = [(c, r) for c, r in cps_all if c > med * 2.2 or c < med * 0.35]
        if out:
            print("  离群 %d 段：" % len(out))
            for c, r in sorted(out, key=lambda t: -t[0])[:6]:
                print("    %-6s %.2f 字/秒  %.1fs %d字  %s" % (
                    r["role"], c, r["dur"], r["chars"], r["text"][:32]))
        else:
            print("  无语速离群段")

    # 音量一致性
    print()
    rms = [20 * np.log10(max(r["rms"], 1e-6)) for r in rows]
    if rms:
        print("段级 RMS：中位 %.1f dBFS，%d%% 落在 ±6 dB 内" % (
            st.median(rms),
            round(sum(1 for v in rms if abs(v - st.median(rms)) <= 6) / len(rms) * 100)))
    return 0


if __name__ == "__main__":
    sys.exit(main(int(sys.argv[1]) if len(sys.argv) > 1 else 2))
