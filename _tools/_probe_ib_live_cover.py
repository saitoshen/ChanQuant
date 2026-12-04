# -*- coding: utf-8 -*-
"""模拟「重新加载时实时段长短不同」，看 sbbox 的末态持仓/手数会不会变。

`_signal_frame()` = 本地前复权历史 + 实时段（`barclock.live_len()`，默认 10 个
交易日），`merge_live()` 用实时 OHLC **覆盖重叠段**。所以每次加载时，实时序列
攒了多长、覆盖到哪一根，都可能不一样 —— 而 `ib_open_trade()` 是拿这份合并帧
重放状态机的。如果最近一笔开仓正好落在被覆盖的那一段里，成交价 / 止损距离就会
跟着覆盖值走 ⇒ 手数变、甚至止损判定变（空仓↔有仓）。

    python _tools/_probe_ib_live_cover.py RB SHFE 1h
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pandas as pd  # noqa: E402

from ttrade import strategy_runner as SR  # noqa: E402
from ttrade import tqdata  # noqa: E402
from ttrade.backtest import BacktestConfig  # noqa: E402
from ttrade.strategies import run_strategy  # noqa: E402
from ttrade.tqlive import merge_live  # noqa: E402

SYM, EX, PERIOD = (sys.argv[1], sys.argv[2], sys.argv[3]) if len(sys.argv) > 3 else ("RB", "SHFE", "1h")

BT = BacktestConfig(initial_cash=40000.0, sizing="risk", risk_amount=40000.0 * 0.031,
                    stop_mult=1.0, stop_atr_n=14, multiplier=10.0,
                    tick_size=1.0, fee_per_lot=0.0, slippage=0.0)


def one(df: pd.DataFrame, label: str) -> None:
    rule = run_strategy(df, "sbbox_ib", {})
    got = SR.ib_open_trade(
        df, BT,
        rule["entry_long"].to_numpy(float), rule["entry_short"].to_numpy(float),
        rule["exit_long"].to_numpy(float), rule["exit_short"].to_numpy(float),
        rule["stop_dist"])
    if got is None:
        print(f"  {label:24s} → 空仓")
        return
    i, px, lots = got
    print(f"  {label:24s} → 开仓 {df.index[i]:%m-%d %H:%M} 价={px:.2f} "
          f"手数={lots:+.0f} stop_dist={float(rule['stop_dist'].iloc[i]):.4f}")


def main() -> int:
    base = tqdata.load_main(SYM, EX, PERIOD, adjust="qfq")
    one(base, "只有本地库（不叠实时）")

    # 实时段：天生是「未复权原始价」，用原始序列模拟
    raw = tqdata.load_main(SYM, EX, PERIOD, adjust="none")   # 真·未复权（默认是 qfq！）
    print(f"\n本地 {len(base)} 根，原始序列 {len(raw)} 根")
    for k in (24, 50, 100, 200, 480, 900):
        live = raw.iloc[-k:].copy()
        merged = merge_live(base, live)
        one(merged, f"实时段 {k} 根 ({k / 7:.0f} 天)")

    # 覆盖值本身抖动：把实时段最后几根的最高/最低各撑大一点（模拟未收完的 bar）
    live = raw.iloc[-480:].copy()
    jitter = live.copy()
    jitter.iloc[-6:, jitter.columns.get_loc("high")] *= 1.002
    jitter.iloc[-6:, jitter.columns.get_loc("low")] *= 0.998
    print()
    one(merge_live(base, live), "实时段 480 根（原样）")
    one(merge_live(base, jitter), "实时段 480 根（末 6 根影线各撑 0.2%）")

    print("\n判读：不同 k 之间只要开仓时间/手数不同 ⇒ 重新加载时「实时段多长」就会"
          "改变理论仓（不是策略本身在变）。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
