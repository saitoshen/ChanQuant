"""K 线内那一族（sbbox_ib）的开仓手数：理论值 vs 回测 Trade.lots。"""
import pandas as pd

from ttrade import backtest as BT
from ttrade import strategy_runner as SR
from ttrade import strategy_store as SStore
from ttrade import tqdata
from ttrade.strategies import run_strategy


class Fake:
    _terms = staticmethod(SR.PortfolioRunner._terms)
    _size = SR.PortfolioRunner._size
    _volume_multiple = SR.PortfolioRunner._volume_multiple
    _ib_entry_bar = SR.PortfolioRunner._ib_entry_bar
    _entry_lots_at = SR.PortfolioRunner._entry_lots_at
    _note_theo_entry = SR.PortfolioRunner._note_theo_entry
    _theo_qty = SR.PortfolioRunner._theo_qty
    _theo_lots_qty = SR.PortfolioRunner._theo_lots_qty
    _ib_on = staticmethod(SR.PortfolioRunner._ib_on)
    _latch_theo_lots = SR.PortfolioRunner._latch_theo_lots
    _latch_to_order = SR.PortfolioRunner._latch_to_order
    _theo_rank = staticmethod(SR.PortfolioRunner._theo_rank)
    _side_cost_px = SR.PortfolioRunner._side_cost_px
    _put_theo = SR.PortfolioRunner._put_theo

    def _log(self, *a, **k):
        pass


df = tqdata.load_main("RB", "SHFE", "1h").tail(1500)
rule = run_strategy(df, "sbbox_ib", {})
if "stop_dist" not in rule.columns:
    raise SystemExit("sbbox_ib 没给 stop_dist 列，这条探针跑不了")
sig, sd = rule["signal"], rule["stop_dist"]
print(f"{len(df)} 根 1h，末根信号 {int(sig.iloc[-1]):+d}")

st = SR.SlotState(cfg=SStore.StrategyConfig(
    sid="ib", name="ib", symbol="RB", exchange="SHFE", period="1h",
    family="rule", rule_key="sbbox_ib", sizing="risk",
    principal=1_000_000.0, risk_pct=1.0, stop_atr_n=14, stop_mult=2.0))
f = Fake()
f._note_theo_entry(st, df, sig, sd, rule["entry_long"], rule["entry_short"])
st.signal = int(sig.iloc[-1])
print(f"理论：{f._theo_qty(st):+d} 手（theo_lots={st.theo_lots}, src={st.theo_lots_src}）")

bcfg = BT.BacktestConfig(
    initial_cash=1_000_000.0, sizing="risk", risk_amount=10_000.0,
    stop_atr_n=14, stop_mult=2.0, multiplier=10.0, margin_rate=0.10,
    fee_rate=0.0, fee_per_lot=0.0, tick_size=0.0, slippage_ticks=0.0,
    slippage=0.0, bars_per_year=244.0 * 6)
res = BT.run_backtest(df.assign(signal=sig, stop_dist=sd,
                               entry_long=rule["entry_long"],
                               entry_short=rule["entry_short"],
                               exit_long=rule["exit_long"],
                               exit_short=rule["exit_short"]), bcfg)
print(f"回测 {len(res.trades)} 笔，最后 3 笔：")
for t in res.trades[-3:]:
    print(f"  {t.entry_date} 开 {t.direction:+d} 手数 {t.lots:.0f} "
          f"开仓价 {t.entry_price:.1f} 持仓K线 {t.bars}")
print(f"理论手数 {st.theo_lots}；回测未平那笔 "
      f"{res.trades[-1].lots:.0f}")
# 不要求相等（触发那根的止损距离和信号起点那根不同），但必须在同一量级
r = st.theo_lots / max(res.trades[-1].lots, 1)
print(f"比值 {r:.2f}")
if not (0.4 <= r <= 2.5):
    raise SystemExit("[FAIL] 差太远")
print("[OK] 同一量级")
