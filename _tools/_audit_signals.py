"""最关键的验证：**用真实策略跑一遍，看信号是否逐根相同**。

前面查的是「因子值逐位相同」；这里查「信号逐根相同」—— 才是用户真正关心的。
用全部因子组合成因子策略，连续滚 20 根，每根都比对 signal。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np

from ttrade import factor_cache as FC
from ttrade import factor_strategy as FS
from ttrade import factors as F
from ttrade import replay, tqdata

CASES = [
    ("RB", "SHFE", "1h", list(F.FACTORS)[:72]),
    ("I", "DCE", "5m", [k for k in F.FACTORS if not k.startswith("season")][:72]),
    ("AG", "SHFE", "1d_tq", list(F.FACTORS)[:72]),
]


def signals(df, keys, cache):
    cfg = replay.factor_config({})
    out = FS.run_factor_strategy(df, "single", keys, cfg, raw_cache=cache)
    return out.df["signal"].to_numpy(int)


total_bad = 0
for sym, ex, per, keys in CASES:
    df = tqdata.load_main(sym, ex, per, adjust="qfq")
    if df is None or len(df) < 600:
        continue
    cache = FC.FactorCache()
    keys = [k for k in keys if F.is_factor(k)]
    bad = 0
    diffs = []
    for cut in range(1, 21):
        sub = df.iloc[: len(df) - 20 + cut]
        a = signals(sub, keys, None)          # 全量
        b = signals(sub, keys, cache)         # 增量（第 1 次暖）
        if not np.array_equal(a, b):
            n = int((a != b).sum())
            bad += n
            diffs.append((cut, n, list(np.where(a != b)[0][:3])))
    total_bad += bad
    print(f"{sym} {per:7s} {len(keys):3d} 因子 滚20根: "
          + ("信号逐根相同 ✅" if not bad else f"❌ {bad} 处不同 {diffs[:3]}"))

print()
print("总结:", "✅ 所有策略信号与全量完全一致" if not total_bad
      else f"❌ 共 {total_bad} 处信号不同")
os._exit(0 if not total_bad else 1)
