# -*- coding: utf-8 -*-
"""K 线内路径的手数：止损距离与成交价各自取的是哪一刻 —— 逐条钉住。

用户 2026-12-04 三连问：
  ① 分配手数是不是只用到开仓前的数据（保证金口径 / 止损口径）；
  ② K 线内路径应该用开仓那根之前的数据（T−1，因为开仓那根还没收盘）；
  ③ price 用的是哪个时刻的价格？

判据（都能逐位算，不靠眼力）：

A. **止损距离**：`stop_dist[i]` 必须等于 `stop_mult × ATR(bars ≤ i−1)`，
   也就是**只用开仓那根之前**的数据。等号成立 ⇒ 当根的高/低/收完全不参与。
B. **成交价**：K 线内 = `max(开盘价, 触发价)`（多头）/ `min(...)`（空头）——
   触发价由 T−1 的箱体算出，开盘价是开仓那根开盘瞬间就知道的 ⇒ 都是「开仓那一刻」。
C. **未来无关**：把开仓之后的行整段删掉，手数不变。

    python _tools/_check_ib_lots_use_tminus1.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ttrade import strategies as S  # noqa: E402
from ttrade import strategy_runner as SR  # noqa: E402
from ttrade import tqdata  # noqa: E402
from ttrade.backtest import BacktestConfig  # noqa: E402

BAD = []
BT = BacktestConfig(initial_cash=40000.0, sizing="risk", risk_amount=40000.0 * 0.031,
                    stop_mult=1.0, stop_atr_n=14, multiplier=10.0, tick_size=1.0,
                    fee_per_lot=0.0, slippage=0.0)
PARAMS = dict(S.STRATEGIES["sbbox_ib"].params)
ATR_N = int(PARAMS["atr_n"])
STOP_MULT = float(PARAMS["stop_mult"])          # 列名里的 `stop_mult` 是策略参数


def ok(cond, msg):
    if not cond:
        BAD.append(msg)
    print(("  OK   " if cond else "  FAIL ") + msg)


def lots_of(df):
    rule = S.run_strategy(df, "sbbox_ib", {})
    return SR.ib_open_trade(
        df, BT, rule["entry_long"].to_numpy(float), rule["entry_short"].to_numpy(float),
        rule["exit_long"].to_numpy(float), rule["exit_short"].to_numpy(float),
        rule["stop_dist"]), rule


def main() -> int:
    print(f"sbbox_ib 参数：atr_n={ATR_N} stop_mult={STOP_MULT}")
    for sym, ex in (("RB", "SHFE"), ("AU", "SHFE"), ("I", "DCE"), ("C", "DCE")):
        d = tqdata.load_main(sym, ex, "1h", adjust="qfq")
        got, rule = lots_of(d)
        if got is None:
            print(f"  {sym}: 空仓，跳过")
            continue
        i, px, lots = got
        # A. 止损距离只用 ≤ i-1
        a_prev = float(S.atr(d.iloc[:i], ATR_N).iloc[-1])
        sd_i = float(rule["stop_dist"].iloc[i])
        ok(abs(sd_i - STOP_MULT * a_prev) < 1e-9,
           f"{sym}：stop_dist[i]={sd_i:.6f} == {STOP_MULT:g}×ATR[T−1]="
           f"{STOP_MULT * a_prev:.6f}（当根不参与）")

        # B. 成交价 = max(开盘, 触发价) / min(...)
        o_i = float(d["open"].iloc[i])
        up_i = float(rule["entry_long"].iloc[i])
        dn_i = float(rule["entry_short"].iloc[i])
        want = max(o_i, up_i) if lots > 0 else min(o_i, dn_i)
        ok(abs(px - want) < 1e-9,
           f"{sym}：成交价 {px:.2f} == {'max' if lots > 0 else 'min'}"
           f"(开盘 {o_i:.2f}, 触发 {up_i if lots > 0 else dn_i:.2f})")

        # C. 删掉开仓之后的行，手数不变（未来无关）
        got2, _ = lots_of(d.iloc[: i + 1])
        ok(got2 is not None and int(got2[2]) == int(lots),
           f"{sym}：截到开仓那根 → {None if got2 is None else int(got2[2]):+} 手"
           f"（原 {int(lots):+}）")

    print()
    if BAD:
        print(f"FAIL（{len(BAD)} 项）")
        for m in BAD:
            print("  -", m)
        return 1
    print("OK  K 线内：止损距离取 T−1，成交价取开仓那一刻（触发价/开盘价）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
