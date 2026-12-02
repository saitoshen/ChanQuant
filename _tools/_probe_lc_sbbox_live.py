"""用「本地库 + 天勤今天实时那几根」拼出和界面一样的 LC 1h 帧，跑 sbbox_ib。

用法：python _tools/_probe_lc_sbbox_live.py [n_last]
"""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pandas as pd

from ttrade import replay, strategy_store, tqdata, tqfetch


def load_cfg() -> object:
    p = os.path.join(os.environ["LOCALAPPDATA"], "ChanQuant", "portfolio.json")
    d = json.load(open(p, encoding="utf-8"))
    for one in d:
        if isinstance(one, dict) and one.get("name") == "sbbox多波段1h" \
                or isinstance(one, dict) and one.get("name") == "sbbox多品种波段1h":
            return strategy_store.StrategyConfig(**one)
    raise SystemExit("没找到策略配置")


def tq_1h(sym: str = "LC", ex: str = "GFEX", n: int = 60) -> pd.DataFrame:
    from ttrade import tqsdk_symbols as TS
    code = TS.tq_product(sym, ex)          # GFEX/DCE/SHFE/INE 是小写
    api = tqfetch.make_api()
    try:
        kl = api.get_kline_serial(f"KQ.m@{ex}.{code}", 3600, n)
        api.wait_update()
        rows = kl.to_dict("records")
    finally:
        try:
            api.close()
        except Exception:                                 # noqa: BLE001
            pass
    out = pd.DataFrame(rows)
    idx = pd.DatetimeIndex(pd.to_datetime(out["datetime"])) + pd.Timedelta(hours=8)
    out.index = idx
    out.index.name = "dt"
    return out[["open", "high", "low", "close", "volume", "open_oi", "close_oi"]]


def main() -> int:
    cfg = load_cfg()
    base = tqdata.load_main("LC", "GFEX", "1h")        # qfq，和界面一致
    live = tq_1h()
    print("本地末根:", base.index[-1], " 天勤末根:", live.index[-1])
    print("\n天勤最近 6 根 1h：")
    print(live.tail(6).round(1))

    add = live[live.index > base.index[-1]]
    print("\n本地缺的 :", list(add.index))
    merged = pd.concat([base[["open", "high", "low", "close", "volume",
                              "open_oi", "close_oi"]], add])
    merged = merged[~merged.index.duplicated(keep="last")].sort_index()

    for label, d in (("本地库", base), ("本地库+今天", merged)):
        rp = replay.run(cfg, d, extra=None, with_bh=False)
        trades = list(getattr(getattr(rp, "res", None), "trades", None) or [])
        print(f"\n=== {label}：末根 {d.index[-1]}，交易 {len(trades)} 笔")
        for t in trades[-3:]:
            print("   ", getattr(t, "entry_date", ""), "→",
                  getattr(t, "exit_date", ""), "dir", getattr(t, "direction", ""),
                  "lots", getattr(t, "lots", ""),
                  "open", getattr(t, "open_position", ""),
                  "px", round(float(getattr(t, "entry_price", 0) or 0), 1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
