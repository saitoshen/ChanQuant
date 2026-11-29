# -*- coding: utf-8 -*-
"""白银：研究页说 11-20 收盘空仓，实盘说 −1。逐层剥。

库里还没有 AG 的 11-20（末根 11-19），所以这里手工造一根 11-20 补上去扫一遍。
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pandas as pd

from ttrade import auxdata, factor_strategy as fstrat
from ttrade import replay, tqdata

PF = r"C:/Users/Administrator/AppData/Local/ChanQuant/portfolio.json"


def sig_of(s, fc, keys, df, extra):
    out = fstrat.run_factor_strategy(df, s.get("factor_mode") or "single", keys, fc,
                                     extra=extra, base_period=s["period"])
    o = out.df
    return (int(pd.to_numeric(o["signal"], errors="coerce").fillna(0).iloc[-1]),
            float(pd.to_numeric(o["factor_score"], errors="coerce").iloc[-1]),
            o.index[-1])


def main():
    d = json.load(open(PF, encoding="utf-8"))
    s = next(x for x in d if "白银" in x["name"])
    fc = replay.factor_config(s["factor_cfg"] or {})
    keys = list(s["factor_keys"] or [])
    raw = tqdata.load_main(s["symbol"], s["exchange"], s["period"], adjust="qfq")
    same = auxdata.attach_for_period(raw, s["symbol"], s["exchange"], s["period"])
    extra = fstrat.period_frames(
        fc, keys, s["period"],
        lambda p: tqdata.load_main(s["symbol"], s["exchange"], p, adjust="qfq"))

    print("库里末根", raw.index[-1].date(), "close=", raw["close"].iloc[-1])
    for tag, df in (("同日/全览", same),
                    ("同日/最近493", same.iloc[-493:]),
                    ("同日/最近300", same.iloc[-300:])):
        sg, sc, ix = sig_of(s, fc, keys, df, extra)
        print(f"  {tag:<14} {len(df):>5} 根  末根 {ix.date()}  score={sc:+.4f} sig={sg:+d}")

    # 造一根 11-20：用 live.log 里看到的成交价 ~10030，OHLC 给个合理区间
    for px in (10030.0, 10080.0, 10200.0, 10400.0):
        bar = pd.DataFrame({"open": [px + 60], "high": [px + 120], "low": [px - 120],
                            "close": [px], "volume": [1_300_000.0],
                            "open_interest": [float(raw["open_interest"].iloc[-1])
                                              if "open_interest" in raw.columns else 0.0]},
                           index=pd.DatetimeIndex([pd.Timestamp("2026-11-20")]))
        d2 = pd.concat([same, bar])
        from ttrade.auxdata import attach_for_period
        d2 = attach_for_period(d2, s["symbol"], s["exchange"], s["period"])
        for n in (0, 493):
            df = d2 if not n else d2.iloc[-n:]
            sg, sc, ix = sig_of(s, fc, keys, df, extra)
            print(f"  补11-20 close={px:<8} {'全览' if not n else '493'}  "
                  f"score={sc:+.4f} sig={sg:+d}")


if __name__ == "__main__":
    main()
