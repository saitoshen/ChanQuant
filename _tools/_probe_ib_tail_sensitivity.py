# -*- coding: utf-8 -*-
"""sbbox 末态对「帧尾差一根」有多敏感 —— 这决定了重新加载为什么会变。

用户 2026-12-04 报：sbbox多品种波段1h 每次重新加载，理论仓会变（手数轻微变，
或某些品种空仓↔有仓互换）。

`_seed_theo()` 把理论仓摆成「状态机重放到最后一根时，最近一笔还没平的开仓」。
所以只要**喂进去的最后一根**不同，结论就可能不同。而帧尾在三处会差一根：
`live_tail`（尾根还在走）、`not open_now`（非交易时段）、以及加载时刻实时序列
还没到齐。这里量一下：`df / df[:-1] / df[:-2]` 三种喂法下，多少品种会变。

    python _tools/_probe_ib_tail_sensitivity.py 1h
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pandas as pd  # noqa: E402

from ttrade import strategy_runner as SR  # noqa: E402
from ttrade import tqdata  # noqa: E402
from ttrade.backtest import BacktestConfig  # noqa: E402
from ttrade.strategies import run_strategy  # noqa: E402

PERIOD = sys.argv[1] if len(sys.argv) > 1 else "1h"
SYMS = [
    ("AG", "SHFE"), ("AU", "SHFE"), ("RB", "SHFE"), ("HC", "SHFE"), ("SN", "SHFE"),
    ("CU", "SHFE"), ("AL", "SHFE"), ("ZN", "SHFE"), ("NI", "SHFE"), ("SS", "SHFE"),
    ("I", "DCE"), ("J", "DCE"), ("JM", "DCE"), ("A", "DCE"), ("C", "DCE"),
    ("M", "DCE"), ("Y", "DCE"), ("P", "DCE"), ("L", "DCE"), ("V", "DCE"),
    ("MA", "CZCE"), ("TA", "CZCE"), ("FG", "CZCE"), ("SA", "CZCE"), ("CF", "CZCE"),
]


def outcome(df: pd.DataFrame) -> str:
    rule = run_strategy(df, "sbbox_ib", {})
    bt = BacktestConfig(initial_cash=40000.0, sizing="risk",
                        risk_amount=40000.0 * 0.031, stop_mult=1.0, stop_atr_n=14,
                        multiplier=10.0, tick_size=1.0, fee_per_lot=0.0, slippage=0.0)
    got = SR.ib_open_trade(
        df, bt,
        rule["entry_long"].to_numpy(float), rule["entry_short"].to_numpy(float),
        rule["exit_long"].to_numpy(float), rule["exit_short"].to_numpy(float),
        rule["stop_dist"])
    if got is None:
        return "空仓"
    i, px, lots = got
    return f"{df.index[i]:%m-%d %H:%M} {lots:+.0f}手"


def main() -> int:
    print(f"{PERIOD}：帧尾差一根对 sbbox 末态的影响\n")
    print(f"{'品种':10s} {'带尾根':22s} {'切1根':22s} {'切2根':22s} 变化")
    flips = 0
    total = 0
    for sym, ex in SYMS:
        try:
            d = tqdata.load_main(sym, ex, PERIOD, adjust="qfq")
        except Exception as exc:                     # noqa: BLE001
            print(f"{sym:10s} 取数失败 {type(exc).__name__}")
            continue
        if len(d) < 500:
            continue
        a = outcome(d)
        b = outcome(d.iloc[:-1])
        c = outcome(d.iloc[:-2])
        total += 1
        changed = not (a == b == c)
        if changed:
            flips += 1
        print(f"{sym:10s} {a:22s} {b:22s} {c:22s} {'←变' if changed else ''}")
    print(f"\n{flips}/{total} 个品种对「帧尾差一根」敏感")
    if flips:
        print("⇒ 重新加载时只要帧尾那根不同（在走/没走、实时到没到齐），"
              "这些品种的理论仓就会变。")
    else:
        print("⇒ 帧尾差一根不影响任何品种，问题在别处（看 SEED 行的 tail 字段）。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
