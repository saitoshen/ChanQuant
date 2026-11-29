"""离线复核 sbbox_ib 在 A_DCE 1h 上 2026-11-26 09:00 的出场标志。"""
from __future__ import annotations

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import pandas as pd

from ttrade import tqdata
from ttrade.strategies import next_levels, strat_sbbox_ib

P = dict(entry_n=20, exit_n=60, vol_ratio=0.4, range_n=1,
         atr_n=20, stop_mult=1.5)

df = tqdata.load_main("a", "DCE", "1h", adjust="qfq")
print("rows", len(df), "tail", df.index[-1])
out = strat_sbbox_ib(df, **P)
sel = out.loc["2026-11-25 19:00":]
for ts, row in sel.iterrows():
    print(ts, "close", round(float(row["close"]), 1),
          "xs", row["exit_short"], "xl", row["exit_long"],
          "dn", round(float(row["entry_short"]), 1))
lv = next_levels(df, "sbbox_ib", P)
print("next_levels(live):", lv)
print("last completed bar:", df.index[-2],
      "exit_short:", bool(out["exit_short"].iloc[-2]))
