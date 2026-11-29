"""逐品种对拍（第二版）：**完全照实盘那条路**取帧、算信号、拿理论手数，
再和同一帧上的回测 `Trade.lots` 比。

关键差别（相对 `_probe_cmp.py`）：
  ① 帧不是 `tail(1500)`，而是 `load_main(全量)` + `replay.window(range_years)` ——
     和 `_signal_frame()` 同一刀；
  ② 传 `exit_long/exit_short` 进去（状态机要它们才知道什么时候平仓）；
  ③ 理论手数由 `ib_open_trade()` 状态机给，不再从 signal 段起点倒推。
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
COLS = ("stop_dist", "entry_long", "entry_short", "exit_long", "exit_short")


class Fake:
    _terms = staticmethod(SR.PortfolioRunner._terms)
    _size = SR.PortfolioRunner._size
    _volume_multiple = SR.PortfolioRunner._volume_multiple
    _ib_open_trade = SR.PortfolioRunner._ib_open_trade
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
parent.principal = 1_000_000.0
n = len(parent.symbols)
per = parent.per_symbol_principal(n)
print(f"配置 {parent.name}：{n} 品种，principal={parent.principal:,.0f}，"
      f"每品种 {per:,.0f}；risk_pct={parent.risk_pct}% sizing={parent.sizing} "
      f"stop_atr_n={parent.stop_atr_n} stop_mult={parent.stop_mult} "
      f"range_years={parent.range_years}")

f = Fake()
rows = []
for key in parent.symbols:
    sym, ex = replay.split_key(key, parent.market)
    one = parent.clone(symbol=sym, exchange=ex, multi_symbols=[], cross_symbols=[])
    one.principal = per
    full = tqdata.load_main(sym, ex, parent.period, adjust="qfq")
    df = replay.window(full, getattr(one, "range_years", 0) or 0)
    rule = run_strategy(df, one.rule_key, one.rule_params,
                        reverse=bool(one.rule_reverse))
    frame = df.assign(signal=rule["signal"],
                      **{c: rule[c] for c in COLS if c in rule.columns})
    st = SR.SlotState(cfg=one)
    f._note_theo_entry(st, frame, rule["signal"],
                       rule.get("stop_dist"), rule.get("entry_long"),
                       rule.get("entry_short"), rule.get("exit_long"),
                       rule.get("exit_short"))
    st.signal = int(rule["signal"].iloc[-1])
    theo = f._theo_qty(st) if f._ib_on(st) else f._theo_lots_qty(st)

    bt = replay.make_bt(parent.market, replay.resolve_allow_short(one), one)
    res = BT.run_backtest(frame, bt)
    t = res.trades[-1] if res.trades else None
    rows.append((key, int(rule["signal"].iloc[-1]), int(st.theo_lots), int(theo),
                 int(t.lots) if t else 0,
                 f"{t.entry_date:%m-%d %H:%M}" if t else "—",
                 bool(t.open_position) if t else False,
                 f"{df.index[0]:%Y-%m-%d %H:%M}", len(df),
                 t is not None and int(t.lots) == int(st.theo_lots)))

print(f"\n{'品种':<10}{'信号':>4}{'theo手':>7}{'理论':>6}{'回测手':>7}"
      f"{'一致':>5}   回测开仓      起始bar         根数")
for r in rows:
    print(f"{r[0]:<10}{r[1]:>4}{r[2]:>7}{r[3]:>6}{r[4]:>7}{'  ✓' if r[9] else '  ✗':>5}   "
          f"{r[5]:<13}{r[7]:<16}{r[8]:>6}{'（未平）' if r[6] else ''}")
print(f"\n一致 {sum(1 for r in rows if r[9])}/{len(rows)}")
