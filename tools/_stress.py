import time
import torch
a = torch.randn(6144, 6144, device='cuda', dtype=torch.bfloat16)
b = torch.randn(6144, 6144, device='cuda', dtype=torch.bfloat16)
t0 = time.time()
while time.time() - t0 < 90:
    c = a @ b
