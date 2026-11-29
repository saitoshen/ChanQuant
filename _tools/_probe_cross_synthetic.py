"""把即将加进全量自检的「截面实盘」用例单独跑一遍（界面开着时不能跑全量自检）。"""
import inspect
import sys

import numpy as np
import pandas as pd
sys.path.insert(0, r"D:/ChanQuant-Dev")

from ttrade import cross as CX
from ttrade import cross_live as XL
from ttrade import replay as RP
from ttrade import strategy_runner as SR
from ttrade import strategy_store as SS

keys = [f"S{i}_SHFE" for i in range(6)]
idx = pd.date_range("2025-01-01", periods=420, freq="B")
rng = np.random.default_rng(24)
frames = {}
for j, key in enumerate(keys):
    px = 3000.0 * np.exp(np.cumsum(rng.normal(0, 0.01, len(idx))))
    frames[key] = pd.DataFrame({"open": px, "high": px * 1.005,
                                "low": px * 0.995, "close": px,
                                "volume": np.full(len(idx), 1000.0)}, index=idx)
cfg = SS.StrategyConfig(
    sid="xselftest", name="截面实盘自检", family="cross", period="1d",
    multi_symbols=list(keys), cross_mode="hedge", cross_rebalance=5,
    cross_rebalance_unit="bar", cross_top_pct=30, cross_bot_pct=30,
    cross_weight="equal", cross_weight_scope="pooled",
    factor_mode="multi", factor_keys=["mom_20"],
    principal=1_000_000, sizing="capital", capital_pct=30)
bt = RP.make_bt(RP.market_of(cfg), RP.resolve_allow_short(cfg), cfg)
out = CX.run(frames, RP.cross_config(cfg, bt, period="1d"), bt)
print("回测 ok", out.ok, out.error, "行数", len(out.weights), "step", out.step)
assert out.ok, out.error
step = out.step
last = ((len(out.weights) - 1) // step) * step
want = out.weights.iloc[last]
bar = out.weights.index[last]
cut = {k: v.loc[:bar] for k, v in frames.items()}
x = XL.CrossLive(cfg, bt)
got, note = x.decide(cut)
print("实盘", None if got is None else float(got.abs().sum()), note)
assert got is not None, note
d = float(np.abs(want.reindex(got.index).fillna(0).to_numpy() - got.to_numpy()).max())
print("maxΔ", d)
assert d < 1e-9

# 2026-11-24 放宽到 2 个品种：回测 / 实盘都要能跑，且正好一多一空
assert CX.MIN_CROSS == 2
keys2 = keys[:2]
cfg2 = SS.StrategyConfig(
    sid="xsynthetic2", name="截面实盘自检-2品种", family="cross", period="1d",
    multi_symbols=list(keys2), cross_mode="hedge", cross_rebalance=5,
    cross_rebalance_unit="bar", cross_top_pct=30, cross_bot_pct=30,
    cross_weight="equal", cross_weight_scope="pooled",
    factor_mode="multi", factor_keys=["mom_20"],
    principal=1_000_000, sizing="capital", capital_pct=30)
XL.check_support(cfg2)
bt2 = RP.make_bt(RP.market_of(cfg2), RP.resolve_allow_short(cfg2), cfg2)
frames2 = {k: frames[k] for k in keys2}
out2 = CX.run(frames2, RP.cross_config(cfg2, bt2, period="1d"), bt2)
print("2 品种回测 ok", out2.ok, out2.error, "腿数",
      int((out2.weights.iloc[-1].abs() > 0).sum()))
assert out2.ok, out2.error
step2 = out2.step
last2 = ((len(out2.weights) - 1) // step2) * step2
bar2 = out2.weights.index[last2]
want2 = out2.weights.iloc[last2]
cut2 = {k: v.loc[:bar2] for k, v in frames2.items()}
x2 = XL.CrossLive(cfg2, bt2)
got2, note2 = x2.decide(cut2)
assert got2 is not None, note2
d2 = float(np.abs(want2.reindex(got2.index).fillna(0).to_numpy() - got2.to_numpy()).max())
print("2 品种 maxΔ", d2)
assert d2 < 1e-9
assert int((want2.abs() > 0).sum()) == 2

pool = pd.DataFrame(rng.normal(size=(len(idx), len(keys))), index=idx, columns=keys)
score = pool.copy()
pcfg = CX.CrossConfig(pool_mode="multi", pool_keys=[], pool_top_pct=60,
                      pool_reb=3, pool_reb_unit="day")
staged = XL.CrossLive(cfg, bt)
w2 = CX._apply_pool(score, pool, 60, 0, reb=3, reb_unit="day")
g2 = pd.DataFrame([staged._pool_apply(score.iloc[:i + 1], pool.iloc[:i + 1],
                                      pcfg).iloc[-1]
                   for i in range(len(idx))], index=idx, columns=keys)
dd = (w2 - g2).abs()
one_na = w2.isna() ^ g2.isna()
print("筛池 one_na", int(one_na.to_numpy().sum()),
      "gt", int((dd > 1e-9).fillna(False).to_numpy().sum()))
assert not one_na.to_numpy().any()
assert not (dd > 1e-9).fillna(False).to_numpy().any()

assert XL.round_lots(0.49, 0) == 0
assert XL.round_lots(0.5, 0) == 1
assert XL.round_lots(2.5, 0) == 3
assert XL.round_lots(-1.5, 0) == -2
assert XL.round_lots(0.45, 2) == 0
assert XL.round_lots(float("nan"), 2) == 2
ww = pd.Series({"A": 0.2, "B": -0.1, "C": 0.1})
tg = XL.targets_from_weights(ww, [("A", 0), ("B", 0), ("C", 5)], 1_000_000,
                             lambda k: 3000 if k == "A" else (4000 if k == "B" else 0),
                             lambda k: 10.0)
print("手数", tg)
assert tg["A"] > 0 and tg["B"] < 0 and tg["C"] == 5

for c in (SS.StrategyConfig(family="cross", factor_keys=["mom_20"], multi_symbols=keys[:1]),
          SS.StrategyConfig(family="cross", factor_keys=["mom_20"],
                            factor_mode="ml", multi_symbols=keys)):
    try:
        XL.check_support(c)
        raise AssertionError("没拦住")
    except XL.CrossRefused as e:
        print("拦截:", str(e)[:40])

src = inspect.getsource(SR.PortfolioRunner.enable)
assert "截面策略暂不支持实盘" not in src and "cross_live.check_support" in src
assert "self._cross_refresh()" in inspect.getsource(SR.PortfolioRunner.tick)
src3 = inspect.getsource(
    __import__("gui.portfolio_page", fromlist=["PortfolioPage"]).PortfolioPage._live_plan)
assert "n_cross" not in src3
print("✅ 新增自检用例的所有断言通过")
