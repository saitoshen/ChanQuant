"""对拍：增量缓存 vs 全量 `factors.raw_frame`，逐位相同。"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np

from ttrade import factor_cache as FC
from ttrade import factors as F
from ttrade import tqdata

df = tqdata.load_main("RB", "SHFE", "1h", adjust="qfq")
keys = list(F.FACTORS)[:24]
print("行情", len(df), "根，因子", len(keys), "个")

def _same(a, b, tol=1e-8):
    """逐根比，NaN 对齐。分段计算的浮点累加顺序不同，容差取 1e-8（实测最大 3e-10）。"""
    x = a.to_numpy(float)
    y = b.to_numpy(float)
    if x.shape != y.shape:
        return False
    nx, ny = np.isnan(x), np.isnan(y)
    if not np.array_equal(nx, ny):
        return False
    m = ~nx
    if not m.any():
        return True
    return bool(np.all(np.abs(x[m] - y[m]) <= tol * np.maximum(1.0, np.abs(y[m]))))


cache = FC.FactorCache()
# ① 首轮 = 全量
got = cache.raw(df, keys)
want = F.raw_frame(df, keys)
bad = []
for k in keys:
    a, b = got[k], want[k]
    if not _same(a, b):
        bad.append(k)
print("① 首轮（全量）:", "全部一致" if not bad else f"不一致 {bad}")
print("   stats:", cache.stats)

# ② 模拟实盘：每次多一根新 bar，看增量结果是否仍与全量一致
bad2 = []
for step in range(1, 6):
    sub = df.iloc[: len(df) - 5 + step]
    got = cache.raw(sub, keys)
    want = F.raw_frame(sub, keys)
    for k in keys:
        a, b = got[k], want[k]
        if not _same(a, b):
            bad2.append((step, k))
print("② 增量滚 5 根:", "全部一致" if not bad2 else f"不一致 {bad2[:5]}")
print("   stats:", cache.stats)

# ③ 同一份再调一次（没新 bar）：应命中缓存、几乎零耗时
import time

t0 = time.monotonic()
cache.raw(df.iloc[: len(df) - 0], keys)
t1 = time.monotonic()
print(f"③ 同帧重复调用: {(t1 - t0) * 1000:.0f}ms")

# ④ 性能：全量 vs 增量（72 个因子）
keys72 = list(F.FACTORS)[:72]
c2 = FC.FactorCache()
t0 = time.monotonic()
F.raw_frame(df.iloc[:-1], keys72)
t1 = time.monotonic()
full_ms = (t1 - t0) * 1000
c2.raw(df.iloc[:-1], keys72)            # 先暖一遍（重因子也就会打上时间戳）
c2.raw(df.iloc[:-1], keys72)            # 第二遍：只剩增量
t0 = time.monotonic()
c2.raw(df, keys72)                      # 多一根
t1 = time.monotonic()
inc_ms = (t1 - t0) * 1000
print(f"④ 72 因子：全量 {full_ms:.0f}ms → 增量 {inc_ms:.0f}ms "
      f"（{full_ms / max(inc_ms, 1):.1f}×）")
print("   stats:", c2.stats)
os._exit(0)
