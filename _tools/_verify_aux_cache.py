"""验证 `_with_aux` 接上缓存后：结果一字不差，且真的更快。"""
import os
import sys
import time
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pandas as pd

from ttrade import strategy_runner as SR
from ttrade import tqdata
from ttrade.strategy_store import StrategyConfig

cfg = StrategyConfig(sid="__aux_t", name="aux", symbol="AG", exchange="SHFE",
                     period="5m", family="rule", rule_key="turtle",
                     account="")
st = types.SimpleNamespace(cfg=cfg, _aux_why="", _aux_fresh_at={},
                           _note=[], underlying="AG",
                           sid="__aux_t")

r = SR.PortfolioRunner.__new__(SR.PortfolioRunner)
r._aux_cache = {}
r.feed = None
r._live_aux = {}
r._aux_warned = set()
r._aux_fresh_at = {}
r._data_need = {}
r._notes = {}
r._log = lambda *a, **k: None
r._diagw = lambda *a, **k: None
st._note_once = lambda s, m: None

df = tqdata.load_main("AG", "SHFE", "5m", adjust="qfq").tail(3000)

# ① 第一次（未命中）
t0 = time.monotonic()
a = SR.PortfolioRunner._with_aux(r, st, df.copy())
t1 = time.monotonic()
first = t1 - t0

# ② 第二次（命中）
t0 = time.monotonic()
b = SR.PortfolioRunner._with_aux(r, st, df.copy())
t1 = time.monotonic()
second = t1 - t0

print(f"首次 {first*1000:6.1f}ms   命中 {second*1000:6.1f}ms   加速 {first/max(second,1e-9):.1f}×")
print(f"列数: {len(a.columns)} vs {len(b.columns)}")

# ③ 内容逐位相同
same = True
for c in a.columns:
    if c not in b.columns:
        same = False
        print("缺列", c)
        continue
    x, y = a[c], b[c]
    if x.dtype.kind in "fi" and y.dtype.kind in "fi":
        import numpy as np
        xa, ya = x.to_numpy(float), y.to_numpy(float)
        nx, ny = np.isnan(xa), np.isnan(ya)
        if not np.array_equal(nx, ny):
            same = False
            print(f"  {c}: NaN 位置不同")
            continue
        m = ~nx
        if m.any() and not np.allclose(xa[m], ya[m], rtol=0, atol=0):
            same = False
            print(f"  {c}: 数值不同")
    elif not x.equals(y):
        same = False
        print(f"  {c}: 不同")

print()
print("结果:", "✅ 命中缓存后与原结果逐位相同" if same else "❌ 有差异")

# ④ 换一根 bar 必须失效
df2 = tqdata.load_main("AG", "SHFE", "5m", adjust="qfq").tail(3001)
t0 = time.monotonic()
SR.PortfolioRunner._with_aux(r, st, df2.copy())
t1 = time.monotonic()
print(f"换一根 bar（应失效重算）: {(t1-t0)*1000:.1f}ms")
os._exit(0 if same else 1)
