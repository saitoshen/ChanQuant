# -*- coding: utf-8 -*-
"""白银：加不加 11-20 那根，11-19 及之前的 score/signal 到底变没变。"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pandas as pd

from ttrade import auxdata, factor_strategy as fstrat
from ttrade import replay, tqdata

PF = r"C:/Users/Administrator/AppData/Local/ChanQuant/portfolio.json"


def build(s):
    fc = replay.factor_config(s["factor_cfg"] or {})
    keys = list(s["factor_keys"] or [])
    extra = fstrat.period_frames(
        fc, keys, s["period"],
        lambda p: tqdata.load_main(s["symbol"], s["exchange"], p, adjust="qfq"))
    return fc, keys, extra


def show(tag, s, fc, keys, extra, df):
    out = fstrat.run_factor_strategy(df, s["factor_mode"], keys, fc,
                                     extra=extra, base_period=s["period"])
    o = out.df
    print(f"\n=== {tag}  末根 {df.index[-1].date()}  帧 {len(df)} 根")
    print(o.tail(7)[["close", "factor_score", "signal"]].to_string())
    if "exit_note" in o.columns:
        nz = o["exit_note"].tail(7).fillna("").astype(str)
        print("  出场原因:", [x[:24] for x in nz])


def main():
    d = json.load(open(PF, encoding="utf-8"))
    s = next(x for x in d if "白银" in x["name"])
    fc, keys, extra = build(s)
    print(f"entry_z={fc.entry_z} exit_z={fc.exit_z} mode={fc.exit_mode} "
          f"sl={fc.exit_sl}/{fc.exit_sl_atr} tiers={fc.exit_tiers}")
    raw = tqdata.load_main(s["symbol"], s["exchange"], s["period"], adjust="qfq")
    a = auxdata.attach_for_period(raw, s["symbol"], s["exchange"], s["period"])
    show("不补 11-20（库里止于 11-19）", s, fc, keys, extra, a)

    cols = raw.columns.tolist()
    px = 10030.0
    row = {"open": px + 60, "high": px + 120, "low": px - 120, "close": px,
           "volume": 1_300_000.0}
    for c in cols:
        row.setdefault(c, float("nan"))
    bar = pd.DataFrame([row], index=pd.DatetimeIndex([pd.Timestamp("2026-11-20")]))
    b = auxdata.attach_for_period(pd.concat([raw, bar]), s["symbol"], s["exchange"],
                                  s["period"])
    show("补上 11-20（close=10030）", s, fc, keys, extra, b)
    print("\n同一根 11-19 的 aux 是否被补的这根改动了：")
    for c in ("c1_close", "c2_close", "iv_near"):
        if c in a.columns and c in b.columns:
            print(f"  {c}: 不补={a[c].iloc[-1]}  补后={b[c].iloc[-2]}")


if __name__ == "__main__":
    main()
