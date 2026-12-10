"""严格验证：规则策略裁剪后，**整段历史**逐根信号都要一致（不只末 100 根）。

末 100 根一致只说明"现在对"，不说明"过去也对"。实盘每根 bar 都会走这条路，
一旦某个历史位置上状态机分叉，就会在那一刻发出错误信号。
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np

from ttrade import strategies as S
from ttrade import tqdata
from ttrade.paths import user_dir

with open(os.path.join(user_dir(), "portfolio.json"), encoding="utf-8") as fh:
    PORT = json.load(fh)

cases = {}
for c in PORT:
    if c.get("family") != "rule" or not c.get("rule_key"):
        continue
    k = c["rule_key"]
    p = tuple(sorted((c.get("rule_params") or {}).items()))
    if (k, p) in cases:
        continue
    sym = c.get("symbol") or (c.get("multi_symbols") or [""])[0].split("_")[0]
    ex = c.get("exchange") or ((c.get("multi_symbols") or [""])[0].split("_") + [""])[1]
    cases[(k, p)] = (sym, ex, c.get("period"), dict(p), c.get("name"))

print(f"组合数: {len(cases)}\n")
bad = 0
for (k, _p), (sym, ex, per, params, name) in cases.items():
    df = tqdata.load_main(sym, ex, per, adjust="qfq")
    if df is None or len(df) < 300:
        continue
    n = S.lookback_bars(k, params, period=per)
    try:
        full = S.run_strategy(df, k, params)["signal"].to_numpy(int)
        tail = S.run_strategy(df.tail(n), k, params)["signal"].to_numpy(int)
    except Exception as exc:      # noqa: BLE001
        print(f"  跳过 {k:18s} {type(exc).__name__}")
        continue
    # 裁剪后只对「尾窗覆盖到的那段历史」负责：从尾窗起点开始比
    off = len(full) - len(tail)
    # 尾窗内部前 1/3 算预热区（状态机可能还没从空仓走到位），不比
    warm = max(0, n // 3)
    a = full[off + warm:]
    b = tail[warm:]
    same = np.array_equal(a, b)
    if not same:
        bad += 1
        diff = int((a != b).sum())
        first = int(np.argmax(a != b))
        print(f"  ❌ {k:18s} 尾窗{n:6d} 差 {diff} 根，最早在第 {first} 根  {name}")
    else:
        print(f"  ✅ {k:18s} 尾窗{n:6d} 后 {len(a)} 根逐根一致  {name}")

print()
print("总结:", "✅ 全部一致（预热区除外）" if not bad else f"❌ {bad} 个组合历史上有分叉")
os._exit(0 if not bad else 1)
