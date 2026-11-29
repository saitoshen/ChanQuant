"""逐品种对拍：组合页「理论」手数 vs 仓位列 vs 回测同一笔 Trade.lots。

用用户那条真实配置（sbbox多品种波段1h 基本面空，7 品种，risk 2.8%）。
"""
import json

import pandas as pd

from ttrade import backtest as BT
from ttrade import replay
from ttrade import strategy_runner as SR
from ttrade import strategy_store as SStore
from ttrade import tqdata
from ttrade.strategies import run_strategy

P = r"C:\Users\Administrator\AppData\Local\ChanQuant\portfolio.json"
SID = "1a797dc69879"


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
    _log = lambda self, *a, **k: None          # noqa: E731


def cfg_from(d):
    keys = set(SStore.StrategyConfig.__dataclass_fields__)
    return SStore.StrategyConfig(**{k: v for k, v in d.items() if k in keys})


raw = next(s for s in json.load(open(P, encoding="utf-8")) if s["sid"] == SID)
parent = cfg_from(raw)
parent.principal = 1_000_000.0   # 用户：principal 是 100 万（配置里存的 1000 万被组合页覆盖）
n = len(parent.symbols)
print(f"配置 {parent.name}：{n} 品种，principal={parent.principal:,.0f}，"
      f"risk_pct={parent.risk_pct}%，sizing={parent.sizing}，"
      f"stop_atr_n={parent.stop_atr_n} stop_mult={parent.stop_mult}")
per = parent.per_symbol_principal(n)
print(f"每品种本金 {per:,.0f}，risk_amount {parent.risk_amount:,.0f} → "
      f"每品种 {per * parent.risk_pct / 100:,.0f}")

f = Fake()
rows = []
for key in parent.symbols:
    sym, ex = replay.split_key(key, parent.market)
    one = parent.clone(symbol=sym, exchange=ex, multi_symbols=[], cross_symbols=[])
    one.principal = per
    try:
        df = tqdata.load_main(sym, ex, parent.period).tail(1500)
        rule = run_strategy(df, one.rule_key, one.rule_params,
                            reverse=bool(one.rule_reverse))
    except Exception as exc:                 # noqa: BLE001
        print(f"  {key} 读不到行情：{exc}")
        continue
    sig = rule["signal"]
    st = SR.SlotState(cfg=one)
    f._note_theo_entry(st, df, sig, rule.get("stop_dist"),
                       rule.get("entry_long"), rule.get("entry_short"))
    st.signal = int(sig.iloc[-1])
    theo = f._theo_qty(st) if f._ib_on(st) else f._theo_lots_qty(st)
    # 仓位列：当前这根按现价 / 现 ATR 算
    mark = float(df["close"].iloc[-1])
    lots_now = f._size(st, mark, SR.atr(df, one.stop_atr_n))[0]
    # 回测：逐品种跑（本金按 per）
    bt = BT.BacktestConfig(
        initial_cash=per, sizing=one.sizing,
        risk_amount=per * one.risk_pct / 100.0,
        stop_atr_n=one.stop_atr_n, stop_mult=one.stop_mult,
        multiplier=SR.PortfolioRunner._volume_multiple(f, st),
        margin_rate=0.10, fee_rate=0.0, fee_per_lot=0.0,
        tick_size=0.0, slippage_ticks=0.0, slippage=0.0,
        bars_per_year=244.0 * 6, short_only=True)
    res = BT.run_backtest(df.assign(
        signal=sig, **{c: rule[c] for c in
                       ("stop_dist", "entry_long", "entry_short",
                        "exit_long", "exit_short") if c in rule.columns}), bt)
    t = res.trades[-1] if res.trades else None
    rows.append((key, sig.iloc[-1], st.theo_lots, theo, lots_now,
                 int(t.lots) if t else 0,
                 f"{t.entry_date.strftime('%m-%d %H:%M') if t else '—'}",
                 bool(t.open_position) if t else False,
                 one.stop_atr_n))

print(f"\n{'品种':<10}{'信号':>4}{'theo手':>7}{'理论':>6}{'仓位列':>7}"
      f"{'回测手':>7}  回测开仓")
for r in rows:
    print(f"{r[0]:<10}{r[1]:>4}{r[2]:>7}{r[3]:>6}{r[4]:>7}{r[5]:>7}  {r[6]}"
          f"{'（未平）' if r[7] else ''}")
