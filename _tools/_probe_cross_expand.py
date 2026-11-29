"""验收「截面策略可展开逐品种看持仓」（2026-11-24）。

不启界面：只验三件事
  1. 截面配置现在被识别成可展开；
  2. 引擎快照里每个截面腿都带 `cross_w`（权重）；
  3. 界面子行的「仓位」文案按权重/名义额写，不再套「本金 ÷ 品种数」。
"""
import sys

sys.path.insert(0, r"D:/ChanQuant-Dev")

from gui import portfolio_page as PP
from ttrade import strategy_runner as SR
from ttrade import strategy_store as S

keys = ["RB_SHFE", "HC_SHFE"]
cfg = S.StrategyConfig(
    sid="xexpand", name="截面展开验收", family="cross", period="1d",
    multi_symbols=list(keys), cross_mode="hedge", cross_rebalance=5,
    cross_rebalance_unit="bar", cross_top_pct=50, cross_bot_pct=50,
    cross_weight="equal", factor_mode="multi", factor_keys=["mom_20"],
    principal=1_000_000, sizing="capital", capital_pct=100)

assert PP._is_multi_cfg(cfg), "截面策略没被识别成可展开"
txt = PP._cross_child_size_text(cfg, {"cross_w": 0.35})
print("子行仓位文案:", txt)
assert "多 +0.350" in txt and "35.0 万" in txt
txt_short = PP._cross_child_size_text(cfg, {"cross_w": -0.25})
print("空腿文案:", txt_short)
assert "空 -0.250" in txt_short and "25.0 万" in txt_short

r = SR.PortfolioRunner(spec=None)
r.add(cfg)
kids = r._groups.get(cfg.sid) or []
assert len(kids) == 2
for i, sid in enumerate(kids):
    st = r.get(sid)
    st.cross_w = 0.35 if i == 0 else -0.25
    st.target = 7 if i == 0 else -5
    st.running = True

snap = r.snapshot()
by_sid = {s["sid"]: s for s in snap["slots"]}
for i, sid in enumerate(kids):
    got = by_sid[sid]["cross_w"]
    want = 0.35 if i == 0 else -0.25
    print(f"腿 {sid} cross_w={got:+.3f} theo={by_sid[sid]['theo']:+d}")
    assert abs(got - want) < 1e-9
assert by_sid[cfg.sid]["multi"] == 2
print("✅ 截面展开的识别 / 快照权重 / 子行文案全部通过")
