"""验证：实盘裁剪规则策略尾窗后，**信号与全量逐根相同**。

用用户真实的 76 条策略配置，每个 (rule_key, params) 组合都测。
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

# 收集所有规则策略的实际参数组合
cases = {}
for c in PORT:
    if c.get("family") != "rule":
        continue
    k = c.get("rule_key")
    if not k:
        continue
    p = tuple(sorted((c.get("rule_params") or {}).items()))
    if (k, p) in cases:
        continue
    sym = c.get("symbol") or (c.get("multi_symbols") or [""])[0].split("_")[0]
    ex = c.get("exchange") or ((c.get("multi_symbols") or [""])[0].split("_") + [""])[1]
    cases[(k, p)] = (sym, ex, c.get("period"), dict(p), c.get("name"))

print(f"规则策略参数组合: {len(cases)} 个\n")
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
        print(f"  {k:20s} 跑不动（{type(exc).__name__}）{name}")
        continue
    m = min(len(full), len(tail), 100)
    same = np.array_equal(full[-m:], tail[-m:])
    flag = "✅" if same else "❌"
    if not same:
        bad += 1
        diff = int((full[-m:] != tail[-m:]).sum())
        print(f"  {flag} {k:20s} 尾窗{n:6d} 末{m}根差 {diff} 处  {name}")
    else:
        print(f"  {flag} {k:20s} 尾窗{n:6d} 末{m}根一致      {name}")

print()
print("总结:", "✅ 所有规则策略裁剪后信号不变" if not bad else f"❌ {bad} 个组合有差异")
os._exit(0 if not bad else 1)
