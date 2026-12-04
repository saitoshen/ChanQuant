# -*- coding: utf-8 -*-
"""复现：油脂截面对冲 bt_start 越晚、交易记录反而越早。

分别设 2024-12-01 / 2025-12-01，走 replay.run_cross（组合页口径），
打印窗口首根、分数首根、净值首根、首笔交易日期。
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ttrade import replay
from ttrade import strategy_store as SS
from ttrade import tqdata

path = os.path.join(os.environ["LOCALAPPDATA"], "ChanQuant", "portfolio.json")
all_cfg = json.load(open(path, encoding="utf-8"))
raw = next(x for x in all_cfg if "油脂" in x.get("name", "") and "截面" in x.get("name", ""))
base = SS.StrategyConfig.from_dict(raw)
mk = replay.market_of(base)

frames_all = {}
for key in base.symbols:
    sym, ex = replay.split_key(key, mk)
    try:
        df = tqdata.load_main(sym, ex, base.period, adjust="qfq")
    except Exception as exc:
        print("LOAD FAIL", key, exc)
        continue
    if df is not None and not df.empty:
        frames_all[key] = df
print("CFG", base.name, base.sid, "period", base.period,
      "symbols", len(frames_all), "range", base.range_years,
      "old_bt_start", repr(base.bt_start), "bt_end", repr(base.bt_end))

for start in ("2024-12-01", "2025-12-01"):
    cfg = SS.StrategyConfig.from_dict(raw)
    cfg.range_years = 0.0
    cfg.bt_start = start
    cfg.bt_end = ""
    yrs, s, e = replay.range_of(cfg)
    win = replay.window_of(next(iter(frames_all.values())), cfg)
    rp = replay.run_cross(cfg, frames_all, market=mk)
    print("\n=== START", start, "range", (yrs, s, e))
    print("  WINDOW first", win.index[0], "last", win.index[-1], "len", len(win))
    print("  OK", rp.ok, "ERR", rp.error)
    if not rp.ok:
        continue
    res = rp.res
    sc = getattr(rp, "cross", (None, None, None))[2]
    print("  SCORE first", None if sc is None or sc.empty else sc.index[0],
          "len", 0 if sc is None else len(sc))
    print("  EQUITY first", res.equity.index[0], "len", len(res.equity),
          "last", res.equity.index[-1])
    tr = sorted(res.trades, key=lambda t: (t.entry_date, t.exit_date))
    print("  TRADES", len(tr))
    for t in tr[:5]:
        print("   ", t.entry_date, "->", t.exit_date, t.symbol,
              "dir", t.direction, "lots", t.lots)
