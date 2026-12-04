# -*- coding: utf-8 -*-
"""sbbox（K 线内）重新加载后「理论仓会变」到底是怎么变的。

用户 2026-12-04：sbbox多品种波段1h 每次重新加载，理论仓会变 —— 要么手数轻微变，
要么某些品种空仓↔有仓互换。

`_seed_theo()` 冷启动把「理论」摆成**回测末态**，也就是
`ib_open_trade()` 照状态机走一遍、取最近一笔还没平的开仓。所以问题等价于：
**同一份行情，换个喂法，状态机的结论会不会变？** 这里逐个试三种"喂法"：

1. 窗口起点不同（近 1 年 / 近 2 年 / 全部）—— 区间是相对的，每次加载起点都在滑；
2. 末尾多一根（正在走的那根被切 / 没切）—— 加载时刻不同，裁剪就不同；
3. 用实时原始价替代库里的前复权（降级帧）。

只打印，不下结论；结论写在报告里。

    python _tools/_probe_ib_reload.py RB SHFE 1h
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pandas as pd  # noqa: E402

from ttrade import strategy_runner as SR  # noqa: E402
from ttrade import tqdata  # noqa: E402
from ttrade.backtest import BacktestConfig  # noqa: E402
from ttrade.strategies import run_strategy  # noqa: E402

SYM, EX, PERIOD = (sys.argv[1], sys.argv[2], sys.argv[3]) if len(sys.argv) > 3 else ("RB", "SHFE", "1h")

# 和组合页那一行同口径：risk 口径、止损 3.1%、每品种 4 万
BT = BacktestConfig(initial_cash=40000.0, sizing="risk", risk_amount=40000.0 * 0.031,
                    stop_mult=1.0, stop_atr_n=14, multiplier=10.0,
                    tick_size=1.0, fee_per_lot=0.0, slippage=0.0)


def probe(df: pd.DataFrame, label: str) -> None:
    """照 `_note_theo_entry` 的走法，拿「最近一笔未平仓」的开仓手数。"""
    rule = run_strategy(df, "sbbox_ib", {})
    got = SR.ib_open_trade(
        df, BT,
        rule["entry_long"].to_numpy(float), rule["entry_short"].to_numpy(float),
        rule["exit_long"].to_numpy(float), rule["exit_short"].to_numpy(float),
        rule["stop_dist"])
    if got is None:
        print(f"  {label:28s} → 空仓")
        return
    i, px, lots = got
    print(f"  {label:28s} → 开仓 idx={i} ({df.index[i]}) 价={px:.2f} 手数={lots:+.0f}"
          f"  stop_dist={float(rule['stop_dist'].iloc[i]):.4f}")


def main() -> int:
    d = tqdata.load_main(SYM, EX, PERIOD, adjust="qfq")
    print(f"{SYM} {PERIOD}：{len(d)} 根，{d.index[0]} → {d.index[-1]}\n")

    print("① 窗口起点不同（区间是相对的，每次加载都在滑）")
    probe(d, "全部")
    for yrs in (4, 3, 2, 1):
        cut = d.index[-1] - pd.Timedelta(days=int(365 * yrs))
        probe(d[d.index >= cut], f"近 {yrs} 年")
    # 起点再随机挪几根：模拟「今天加载 vs 明天加载」
    for shift in (1, 5, 20, 60):
        probe(d.iloc[shift:], f"全部但起点后移 {shift} 根")

    print("\n② 末尾多一根 / 少一根（盘中那根切不切）")
    probe(d, "带最后一根")
    probe(d.iloc[:-1], "切掉最后一根")
    probe(d.iloc[:-2], "切掉最后两根")

    print("\n③ 降级帧：用实时原始价（未复权）")
    raw = tqdata.load_main(SYM, EX, PERIOD)
    probe(raw, "未复权（原始价）")

    print("\n判读：①/②/③ 之间只要不一样，重新加载就会变 —— "
          "差异来自「喂进去的帧」，不是策略本身。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
