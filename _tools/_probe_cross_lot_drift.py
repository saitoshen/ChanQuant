# -*- coding: utf-8 -*-
"""复现：截面 risk 权重下，重新加载（末尾多几根 bar）导致目标手数漂移。

同一调仓行 row 不变时，分数锁定在 score.iloc[[row]]，
但实盘波动率取 vol_panel(...).iloc[[-1]]（最新 bar）→ 权重随末尾 bar 变化。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np
import pandas as pd

from ttrade import cross as CX
from ttrade import cross_live as XL
from ttrade import replay as RP
from ttrade import strategy_store as SS

keys = [f"S{i}_SHFE" for i in range(6)]
idx = pd.date_range("2025-01-01", periods=430, freq="B")
rng = np.random.default_rng(7)
frames = {}
for j, key in enumerate(keys):
    px = 3000.0 * np.exp(np.cumsum(rng.normal(0, 0.008 + 0.004 * j, len(idx))))
    frames[key] = pd.DataFrame({
        "open": px, "high": px * 1.005, "low": px * 0.995,
        "close": px, "volume": np.full(len(idx), 1000.0),
    }, index=idx)

cfg = SS.StrategyConfig(
    sid="xdrift", name="漂移探针", family="cross", period="1d",
    multi_symbols=list(keys), cross_mode="hedge", cross_rebalance=5,
    cross_rebalance_unit="bar", cross_top_pct=30, cross_bot_pct=30,
    cross_weight="risk", cross_weight_scope="pooled",
    factor_mode="multi", factor_keys=["mom_20"],
    principal=1_000_000, sizing="capital", capital_pct=30)
bt = RP.make_bt(RP.market_of(cfg), RP.resolve_allow_short(cfg), cfg)

# 两次加载都停在同一调仓行 row=420（L=421 与 L=423 的 (L-1)//5*5 都是 420）
for n in (421, 423):
    cut = {k: v.iloc[:n] for k, v in frames.items()}
    x = XL.CrossLive(cfg, bt)
    w, note = x.decide(cut)
    vol = CX.vol_panel(cut, CX.close_panel(cut).index)
    print(f"N={n} row={x.at_row} note={note}")
    print("  w   =", {k: round(float(v), 6) for k, v in w.items()})
    print("  vol[-1]=", {k: round(float(v), 8) for k, v in vol.iloc[-1].items()})
    print("  vol[row]=", {k: round(float(v), 8) for k, v in vol.iloc[420].items()})

# 直接对比：同一 score 行，vol 取 [-1] vs [row] 的权重差
cut_a = {k: v.iloc[:421] for k, v in frames.items()}
ccfg = RP.cross_config(cfg, bt, period="1d")
score = CX.score_panel(cut_a, list(cfg.factor_keys), cfg.factor_reverse,
                       mode=cfg.factor_mode, fcfg=CX._factor_cfg(ccfg)).dropna(how="all")
row = (len(score) - 1) // 5 * 5
last = score.iloc[[row]]
vp = CX.vol_panel(cut_a, score.index)
w_last = CX._hedge_weights(last, ccfg, vp.iloc[[-1]], step=1).iloc[-1]
w_row = CX._hedge_weights(last, ccfg, vp.iloc[[row]], step=1).iloc[-1]
d = float((w_last - w_row).abs().max())
print(f"\nscore row={row} len(score)={len(score)}")
print("w(vol[-1]) =", {k: round(float(v), 6) for k, v in w_last.items()})
print("w(vol[row])=", {k: round(float(v), 6) for k, v in w_row.items()})
print("maxΔ =", d)
