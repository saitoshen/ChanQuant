"""端到端：`_signal()` 每条新 bar 的耗时，接入 cache 前后对比。"""
import os
import sys
import time
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ttrade import factor_cache as FC
from ttrade import factors as F
from ttrade import replay, tqdata

df = tqdata.load_main("RB", "SHFE", "1h", adjust="qfq")
keys = [k for k in list(F.FACTORS)[:72]]
cfg = replay.factor_config({})

# 模拟 _signal 里跑的那一段（不含 _with_aux，那是另一个话题）
def run(keys, cache=None):
    fmat = (cache.raw(df, keys) if cache is not None
            else F.raw_frame(df, keys))
    cols = {}
    for k in keys:
        cols[k] = F.standardize(fmat[k], window=cfg.window, method="z")
    return cols

# 全量
t0 = time.monotonic()
run(keys)
t1 = time.monotonic()
full = t1 - t0
print(f"全量（现状）: {full*1000:6.0f}ms / 条策略 / 根 bar")

# 增量：先暖一次，再多一根
c = FC.FactorCache()
run(keys, c)
run(keys, c)
t0 = time.monotonic()
run(keys, c)
t1 = time.monotonic()
inc = t1 - t0
print(f"增量（含标准化）: {inc*1000:6.0f}ms  → {full/inc:.1f}×")
print(f"  cache stats: {c.stats}")
print()
print(f"100 条策略每根 bar：{full*100:.0f}s → {inc*100:.0f}s，省 {(full-inc)*100:.0f}s")
os._exit(0)
