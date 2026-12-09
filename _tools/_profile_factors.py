"""量一量：因子策略每条新 bar 到底多慢、慢在哪一步。"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pandas as pd

from ttrade import factor_strategy as FS
from ttrade import factors as F
from ttrade import replay, tqdata

df = tqdata.load_main("RB", "SHFE", "1h", adjust="qfq")
print("行情:", len(df), "根，", df.index[0], "→", df.index[-1])

KEYS = ["mom_20", "mom_60", "vol_20", "rsi_14", "ma_slope_20", "obv_slope"]
cfg = replay.factor_config({})

t0 = time.monotonic()
m, raw, kept, gone, miss = FS.factor_matrix(df, KEYS, cfg)
t1 = time.monotonic()
print(f"① 因子矩阵（{len(kept)} 个因子）: {(t1-t0)*1000:.0f}ms")

t0 = time.monotonic()
pack = FS.build_score(df, "single", KEYS, cfg)
t1 = time.monotonic()
print(f"② build_score:              {(t1-t0)*1000:.0f}ms")

t0 = time.monotonic()
out = FS.run_factor_strategy(df, "single", KEYS, cfg)
t1 = time.monotonic()
print(f"③ run_factor_strategy:      {(t1-t0)*1000:.0f}ms  （每条新 bar 都要跑一次）")

# 只算最后一根要多久？对比「整段 vs 尾窗」
tail = df.tail(600)
t0 = time.monotonic()
FS.run_factor_strategy(tail, "single", KEYS, cfg)
t1 = time.monotonic()
print(f"④ 同一套因子在 600 根尾窗上: {(t1-t0)*1000:.0f}ms")

# 拆开：raw（真实增量）vs standardize（滚动全量）
t0 = time.monotonic()
for k in KEYS:
    F.raw(df, k)
t1 = time.monotonic()
print(f"⑤ 只算 raw（理论上可增量）:  {(t1-t0)*1000:.0f}ms")
t0 = time.monotonic()
for k in KEYS:
    F.standardize(F.raw(df, k), window=252, method="z")
t1 = time.monotonic()
print(f"⑥ raw + standardize:        {(t1-t0)*1000:.0f}ms")
print()
print(f"结论：每根 bar 花在「整段重算」上的时间约 {(t1-t0):.2f}s / 策略")
print(f"      100 条策略 × 每根 bar ≈ {100*(t1-t0):.1f}s")
os._exit(0)
