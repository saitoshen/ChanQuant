"""复现 lc-sbbox 今天的开仓信号消失（离线，不连账户）。

用法：python _tools/_probe_lc_sbbox.py
"""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pandas as pd

from ttrade import replay, strategy_store, tqdata


def load_cfg() -> object:
    p = os.path.join(os.environ["LOCALAPPDATA"], "ChanQuant", "portfolio.json")
    d = json.load(open(p, encoding="utf-8"))
    for one in d:
        if isinstance(one, dict) and one.get("name") == "sbbox多品种波段1h":
            return strategy_store.StrategyConfig(**one)
    raise SystemExit("没找到策略配置")


def main() -> int:
    cfg = load_cfg()
    print("参数:", cfg.rule_params)
    df = tqdata.load_main("LC", "GFEX", "1h")
    print("LC 1h 原始帧:", len(df), df.index[0], "->", df.index[-1])
    print("\n今天到现在的 1h bar（不复权口径）：")
    raw = tqdata.load_main("LC", "GFEX", "1h", adjust="none")
    print(raw.tail(8)[["open", "high", "low", "close", "volume"]])

    for cut in ("全部", "截至 11:00", "截至 13:00"):
        d = df
        if cut == "截至 11:00":
            d = df[df.index <= pd.Timestamp("2026-12-02 11:00")]
        elif cut == "截至 13:00":
            d = df[df.index <= pd.Timestamp("2026-12-02 13:00")]
        rp = replay.run(cfg, d, extra=None, with_bh=False)
        res = getattr(rp, "res", None)
        trades = list(getattr(res, "trades", None) or [])
        print(f"\n=== {cut}：末根 {d.index[-1]}，交易 {len(trades)} 笔")
        for t in trades[-4:]:
            print("   ", getattr(t, "entry_date", ""), "→",
                  getattr(t, "exit_date", ""), "dir", getattr(t, "direction", ""),
                  "lots", getattr(t, "lots", ""),
                  "still_open", getattr(t, "open_position", ""),
                  "px", round(float(getattr(t, "entry_price", 0) or 0), 1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
