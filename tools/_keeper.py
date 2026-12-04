import sys, time
import torch
a = torch.randn(4096, 4096, device='cuda', dtype=torch.bfloat16)
b = torch.randn(4096, 4096, device='cuda', dtype=torch.bfloat16)
on, off = float(sys.argv[1]), float(sys.argv[2])
t_end = time.time() + float(sys.argv[3])
while time.time() < t_end:
    t0 = time.time()
    while time.time() - t0 < on:
        c = a @ b
    time.sleep(off)
