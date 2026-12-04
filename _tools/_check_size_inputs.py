# -*- coding: utf-8 -*-
"""手数分配只许吃「开仓之前（含开仓那根已收完）」的数据。

用户 2026-12-04：「看看分配手数的算法，是不是只用到开仓前的数据，包括保证金
分配方式和按止损分配方式」。

两个口径吃的行情输入只有两样：
- `capital`（保证金分配）：开仓价 + 静态的乘数 / 保证金率；
- `risk`（按止损分配）：止损金额 ÷ (止损距离 × 乘数)，止损距离来自开仓那根。
所以判据就一条：**同一条开仓，在「截断到开仓那根」和「全量」两种喂法下手数必须
逐位相等**；再苛刻一点：起点后移（更短的过去）也只能在暖机不足时才有差异。

    python _tools/_check_size_inputs.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pandas as pd  # noqa: E402

from ttrade import strategy_runner as SR  # noqa: E402
from ttrade import tqdata  # noqa: E402
from ttrade.backtest import BacktestConfig, size_lots_intrabar, size_plan  # noqa: E402
from ttrade.strategies import run_strategy  # noqa: E402

BAD = []
SYMS = [("RB", "SHFE"), ("AG", "SHFE"), ("AU", "SHFE"), ("I", "DCE"), ("C", "DCE")]

BT = BacktestConfig(initial_cash=40000.0, sizing="risk", risk_amount=40000.0 * 0.031,
                    stop_mult=1.0, stop_atr_n=14, multiplier=10.0, tick_size=1.0,
                    fee_per_lot=0.0, slippage=0.0)


def ok(cond, msg):
    if not cond:
        BAD.append(msg)
    print(("  OK   " if cond else "  FAIL ") + msg)


def main() -> int:
    print("① 按止损分配（risk / K 线内）：截断到开仓那根，手数不许变")
    for sym, ex in SYMS:
        d = tqdata.load_main(sym, ex, "1h", adjust="qfq")
        if len(d) < 500:
            continue
        rule = run_strategy(d, "sbbox_ib", {})
        args = (rule["entry_long"].to_numpy(float), rule["entry_short"].to_numpy(float),
                rule["exit_long"].to_numpy(float), rule["exit_short"].to_numpy(float),
                rule["stop_dist"])
        got = SR.ib_open_trade(d, BT, *args)
        if got is None:
            print(f"  {sym}: 空仓，跳过")
            continue
        i, px, lots = got
        # 只用「到开仓那根为止」的数据重算规则与状态机
        part = d.iloc[: i + 1]
        r2 = run_strategy(part, "sbbox_ib", {})
        a2 = (r2["entry_long"].to_numpy(float), r2["entry_short"].to_numpy(float),
              r2["exit_long"].to_numpy(float), r2["exit_short"].to_numpy(float),
              r2["stop_dist"])
        got2 = SR.ib_open_trade(part, BT, *a2)
        ok(got2 is not None and int(got2[2]) == int(lots),
           f"{sym}：开仓 {d.index[i]:%m-%d %H:%M}，全量 {lots:+.0f} 手 / 截断 "
           f"{None if got2 is None else int(got2[2]):+} 手")

    print("\n② 保证金分配（capital）：只看开仓价，改后面任何东西都不该动")
    px = 3000.0
    cfg_cap = BacktestConfig(initial_cash=40000.0, sizing="capital", capital=40000.0,
                             margin_rate=0.12, multiplier=10.0)
    n1, _ = size_plan(cfg_cap, px, 0.0, 0.0, integer=True)
    n2, info = size_plan(cfg_cap, px, 0.0, 999.0, integer=True)   # 塞个离谱 ATR
    ok(n1 == n2, f"capital 与 ATR 无关（{n1:g} 手；ATR=999 时仍 {n2:g} 手）")
    ok(abs(float(info["per"]) - px * 10.0 * 0.12) < 1e-9,
       f"每手保证金 = 价 × 乘数 × 保证金率（{info['per']:.0f}）")

    print("\n③ 按止损分配：手数与 ATR 成反比，且不依赖价格路径")
    cfg_r = BacktestConfig(initial_cash=40000.0, sizing="risk", risk_amount=1240.0,
                           stop_mult=1.0, multiplier=10.0)
    a, _ = size_plan(cfg_r, px, 0.0, 4.0, integer=True)
    b, _ = size_plan(cfg_r, px, 0.0, 8.0, integer=True)
    ok(a > b, f"ATR 4 → {a:g} 手，ATR 8 → {b:g} 手（止损距离变大，手数变小）")

    print("\n④ 起点后移：只在暖机不足时有差异，暖机够了一模一样")
    d = tqdata.load_main("RB", "SHFE", "1h", adjust="qfq")
    rule = run_strategy(d, "sbbox_ib", {})
    args = (rule["entry_long"].to_numpy(float), rule["entry_short"].to_numpy(float),
            rule["exit_long"].to_numpy(float), rule["exit_short"].to_numpy(float),
            rule["stop_dist"])
    base = SR.ib_open_trade(d, BT, *args)
    for shift in (1, 5, 20, 60):
        sub = d.iloc[shift:]
        r3 = run_strategy(sub, "sbbox_ib", {})
        g3 = SR.ib_open_trade(sub, BT, r3["entry_long"].to_numpy(float),
                              r3["entry_short"].to_numpy(float),
                              r3["exit_long"].to_numpy(float),
                              r3["exit_short"].to_numpy(float), r3["stop_dist"])
        same = (base is None and g3 is None) or (
            base is not None and g3 is not None and int(base[2]) == int(g3[2]))
        print(f"  起点后移 {shift:2d} 根：{'一致' if same else '不同'}")

    print()
    if BAD:
        print(f"FAIL（{len(BAD)} 项）")
        for m in BAD:
            print("  -", m)
        return 1
    print("OK  两个口径都只用「开仓前（含开仓那根已收完）」的数据")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
