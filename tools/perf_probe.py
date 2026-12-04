# -*- coding: utf-8 -*-
"""性能诊断：全新 worker 的 RTF / 显存 / GPU 频率。

只跑 N 段固定文本（旁白），每段记录：
  - 生成耗时与 RTF
  - torch 的 allocated / reserved / peak
  - nvidia-smi 的 SM 频率与利用率（采样线程）
"""
import subprocess
import sys
import threading
import time

import numpy as np

HERE = "tools"
sys.path.insert(0, HERE)
import qwen3_audiobook as qa  # noqa: E402

SR_OUT = 24000
TEXTS = [
    "石桥两侧都是店铺，两个小混混也不敢在街上明目张胆地动手。",
    "其中一个过来照着林深的大腿踢了一脚。",
    "这是给你一个警告，以后在学校别那么拽。",
    "林深坐起来，后背疼得快要喘不过气，胳膊也疼得厉害。",
    "他扶着桥边石栏站了起来，往下面看了一眼。",
    "天色渐晚，林深一手提着鞋，裤子撸到了膝盖上面。",
]


class ClockSampler(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True)
        self.samples = []
        self.stop = False

    def run(self):
        while not self.stop:
            try:
                out = subprocess.run(
                    ["nvidia-smi", "--query-gpu=clocks.sm,utilization.gpu,power.draw",
                     "--format=csv,noheader,nounits"],
                    capture_output=True, text=True, timeout=4)
                if out.returncode == 0:
                    sm, util, pw = [x.strip() for x in out.stdout.strip().split(",")]
                    self.samples.append((int(sm), int(util), float(pw)))
            except Exception:
                pass
            time.sleep(0.5)


def vram():
    import torch
    return (torch.cuda.memory_allocated() / 1024 ** 3,
            torch.cuda.memory_reserved() / 1024 ** 3,
            torch.cuda.max_memory_allocated() / 1024 ** 3)


def main():
    t0 = time.time()
    model = qa.load_model()
    print(f"模型加载 {time.time()-t0:.0f}s")
    cast = qa.load_cast()
    path, text = qa.ref_spec("旁白", cast)
    wav, sr = qa.read_wav(path)
    ref = (qa.to_rate(wav, sr), SR_OUT)
    prompt = model.create_voice_clone_prompt(ref_audio=ref, ref_text=text)

    import torch
    sampler = ClockSampler()
    sampler.start()
    print(f"{'#':<3} {'音频s':>7} {'生成s':>7} {'RTF':>6} "
          f"{'allocGB':>8} {'resvGB':>7} {'peakGB':>7} {'SM时钟':>8} {'GPU%':>6} {'功耗W':>6}")
    for i, text in enumerate(TEXTS, 1):
        torch.cuda.reset_peak_memory_stats()
        t1 = time.time()
        wavs, sr = model.generate_voice_clone(
            text=text, language="Chinese", voice_clone_prompt=prompt)
        gen = time.time() - t1
        dur = len(np.squeeze(wavs[0])) / sr
        a, r, p = vram()
        sms = sampler.samples[-3:] or [(0, 0, 0)]
        sm = int(np.mean([s[0] for s in sms]))
        util = int(np.mean([s[1] for s in sms]))
        pw = np.mean([s[2] for s in sms])
        print(f"{i:<3} {dur:7.2f} {gen:7.1f} {gen/dur:6.2f} "
              f"{a:8.2f} {r:7.2f} {p:7.2f} {sm:8d} {util:6d} {pw:6.0f}")
    sampler.stop = True
    print("\n结论要点：")
    print("  - RTF 稳定在 1.x-2.x → 慢是累积性的（分配器碎片/上下文膨胀）")
    print("  - RTF 一开始就 4.x → 系统性慢（驱动状态/后台占用/电源策略）")


if __name__ == "__main__":
    main()
