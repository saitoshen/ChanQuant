"""验证「理论手数 = 开仓那一根算的那个数」，并且与回测 Trade.lots 逐位相等。

用户 2026-11-23：「交易区理论列，需要按照开仓的手数来算，不能根据当前 k 线来算，
实际上应该就从开仓那边获取，而不是自己擅自计算，这样是很严重的 bug。」
"""
import sys

import pandas as pd

from ttrade import backtest as BT
from ttrade import strategy_runner as SR
from ttrade import strategy_store as SStore
from ttrade.strategies import run_strategy

CSV = "data_futures/RB_SHFE.csv"


class Fake:
    """只借与手数 / 理论建仓价有关的几个方法，不碰行情、不碰柜台。"""

    _terms = staticmethod(SR.PortfolioRunner._terms)
    _size = SR.PortfolioRunner._size
    _volume_multiple = SR.PortfolioRunner._volume_multiple
    _entry_lots_at = SR.PortfolioRunner._entry_lots_at
    _note_theo_entry = SR.PortfolioRunner._note_theo_entry
    _theo_qty = SR.PortfolioRunner._theo_qty
    _theo_lots_qty = SR.PortfolioRunner._theo_lots_qty
    _latch_theo_lots = SR.PortfolioRunner._latch_theo_lots
    _latch_to_order = SR.PortfolioRunner._latch_to_order
    _theo_rank = staticmethod(SR.PortfolioRunner._theo_rank)
    _side_cost_px = SR.PortfolioRunner._side_cost_px
    _put_theo = SR.PortfolioRunner._put_theo

    def _log(self, *a, **k):
        pass


def main() -> int:
    from ttrade import tqdata

    df = tqdata.load_main("RB", "SHFE", "1d")
    df = df[[c for c in ("open", "high", "low", "close", "adj_factor")
             if c in df.columns]].dropna()
    df = df.tail(1200)
    print(f"数据 {len(df)} 根，{df.index[0]} → {df.index[-1]}")

    rule = run_strategy(df, "ma_cross", {})
    sig = rule["signal"]
    arr = sig.to_numpy()
    n = len(arr)
    # 最后一波非零信号的起点 / 进场那根
    sig0 = int(arr[-1])
    assert sig0, "末根信号是 0，换一段数据"
    k = n - 1
    while k > 0 and int(arr[k - 1]) == sig0:
        k -= 1
    filled = k + 1 <= n - 1
    j = min(k + 1, n - 1)
    print(f"末波信号 {sig0:+d}：起点第 {k} 根，进场第 {j} 根"
          f"（{'已成交' if filled else '还没成交'}）")

    # ---- 1. 实盘口径：手数由「开仓那一根」算出来 ----
    st = SR.SlotState(cfg=SStore.StrategyConfig(
        sid="p", name="p", symbol="RB", exchange="SHFE", period="1d",
        family="rule", rule_key="ma_cross", sizing="risk",
        principal=1_000_000.0, risk_pct=1.0, stop_atr_n=14, stop_mult=2.0))
    f = Fake()
    st.signal = sig0
    f._note_theo_entry(st, df, sig)
    got = SR.PortfolioRunner._theo_lots_qty(f, st)
    print(f"实盘口径 theo = {got:+d} 手（theo_lots={st.theo_lots}，"
          f"src={st.theo_lots_src}）")

    # ---- 2. 回测口径：同一根开仓，同一套输入 ----
    mult = 10.0            # RB 10 吨/手
    bcfg = BT.BacktestConfig(
        initial_cash=1_000_000.0, sizing="risk", risk_amount=10_000.0,
        stop_atr_n=14, stop_mult=2.0, multiplier=mult, margin_rate=0.10,
        fee_rate=0.0, fee_per_lot=0.0, tick_size=0.0, slippage_ticks=0.0,
        slippage=0.0, bars_per_year=244.0)
    px = float(df["open"].iloc[j])
    a = SR.atr(df.iloc[: j + 1], 14)
    exp = BT.size_lots(bcfg, px, bcfg.initial_cash, a)
    print(f"回测 size_lots(开仓价 {px:.1f}, ATR {a:.2f}) = {exp:.0f} 手")

    res = BT.run_backtest(df.assign(signal=sig), bcfg, label="ma_cross")
    last = res.trades[-1]
    print(f"回测最后一笔：{last.entry_date} 开 {last.direction:+d} "
          f"手数 {last.lots:.0f} 开仓价 {last.entry_price:.1f} "
          f"持仓K线 {last.bars} {'（未平）' if last.open_position else ''}")

    bad = []
    if abs(got) != int(exp):
        bad.append(f"实盘 theo={abs(got)} ≠ 回测 size_lots={int(exp)}")
    if abs(got) != int(last.lots):
        bad.append(f"实盘 theo={abs(got)} ≠ 回测最后一笔 Trade.lots={int(last.lots)}")
    if (got > 0) != (last.direction > 0):
        bad.append(f"方向不一致：实盘 {got:+d}，回测 {last.direction:+d}")

    # ---- 3. 反漂移：后面接 6 根剧烈波动的 K 线，手数必须一动不动 ----
    before = (st.theo_lots, st.theo_lots_sig)
    last_row = df.iloc[-1]
    rows, idx6 = [], []
    for m in range(6):
        row = last_row.copy()
        row["open"] = last_row["close"]
        row["high"] = last_row["close"] * 1.25      # 波幅放大一倍
        row["low"] = last_row["close"] * 0.75
        row["close"] = last_row["close"]
        rows.append(row)
        idx6.append(df.index[-1] + pd.Timedelta(days=m + 1))
    df2 = pd.concat([df, pd.DataFrame(rows, index=idx6)])
    assert len(df2) == len(df) + 6, f"造数据失败：{len(df)} → {len(df2)}"
    sig_all = pd.concat([sig, pd.Series([sig0] * 6, index=df2.index[-6:])])
    assert len(sig_all) == len(df2), f"信号长度 {len(sig_all)} ≠ {len(df2)}"
    st.signal = sig0
    f._note_theo_entry(st, df2, sig_all)
    after = (st.theo_lots, st.theo_lots_sig)
    print(f"接 6 根波幅翻倍的 K 线之后：theo_lots {before[0]} → {after[0]}")
    if after != before:
        bad.append(f"波动一变手数就跟着变（{before[0]} → {after[0]}）—— 又回到"
                   "「按当前 K 线算」了")
    # 对照：按当前这根 K 线重算会是多少（说明以前为什么会漂）
    drifted = f._size(st, float(df2["close"].iloc[-1]), SR.atr(df2, 14))[0]
    print(f"（对照：按当前 K 线重算会是 {drifted} 手 —— 这就是以前那个 bug）")
    if drifted == before[0]:
        bad.append(f"对照组没造出差异（{drifted} == {before[0]}）—— "
                   "这条测试证明不了什么，换一段波动更大的数据")

    # ---- 4. 翻方向必须重算 ----
    flip = pd.concat([sig, pd.Series([-sig0] * 6, index=df2.index[-6:])])
    st.signal = -sig0
    f._note_theo_entry(st, df2, flip)
    print(f"翻到 {-sig0:+d} 之后：theo_lots={st.theo_lots} "
          f"sig={st.theo_lots_sig} src={st.theo_lots_src}")
    if st.theo_lots_sig != -sig0:
        bad.append("翻方向之后手数没有重算（theo_lots_sig 没跟着翻）")

    if bad:
        print("\n[FAIL]")
        for b in bad:
            print("  -", b)
        return 1
    print("\n[OK] 理论手数 = 开仓那一根算的数，与回测 Trade.lots 逐位相等；"
          "ATR 翻倍也不漂；翻方向才重算")
    return 0


if __name__ == "__main__":
    sys.exit(main())
