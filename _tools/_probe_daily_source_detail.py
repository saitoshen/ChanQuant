# -*- coding: utf-8 -*-
"""定位日线两源差异的具体行，并对比展期因子的真实数值。"""
import os
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ttrade import auxdata, factors, paths, tqdata

PAIRS = {
    "黑色": [("RB", "SHFE"), ("HC", "SHFE"), ("I", "DCE")],
    "化工": [("MA", "CZCE"), ("PP", "DCE"), ("TA", "CZCE"), ("SA", "CZCE")],
}


def ts_load(sym, ex):
    d = pd.read_csv(os.path.join(paths.data_dir("cn"), f"{sym}_{ex}.csv"),
                    encoding="utf-8-sig")
    d["date"] = pd.to_datetime(d["date"])
    return d.set_index("date").sort_index()


def tq_load(sym, ex):
    return tqdata.load_main(sym, ex, "1d_tq", adjust="none")


print("=" * 110)
print("一、量比 ≈0.5 的样本（看两源选的是不是同一个主力合约）")
print("=" * 110)
for sym, ex in [("RB", "SHFE"), ("MA", "CZCE"), ("TA", "CZCE")]:
    ts, tq = ts_load(sym, ex), tq_load(sym, ex)
    idx = ts.index.intersection(tq.index)
    t, q = ts.loc[idx], tq.loc[idx]
    ratio = q["volume"] / t["volume"].replace(0, np.nan)
    bad = idx[(ratio < 0.6)][-5:]
    curve_ts = auxdata.load_curve(auxdata._default_dir(), sym, ex, "tushare")
    curve_tq = auxdata.load_curve(auxdata._default_dir(), sym, ex, "tq")
    print(f"\n{sym}_{ex}  量比<0.6 的天数 {int((ratio < 0.6).sum())} / {len(idx)}")
    for d in bad:
        c1t = curve_ts.loc[d, "c1_code"] if d in curve_ts.index else "-"
        c1q = curve_tq.loc[d, "c1_code"] if d in curve_tq.index else "-"
        print(f"  {d.date()}  TS量 {int(t.loc[d,'volume']):>10,} "
              f"TQ量 {int(q.loc[d,'volume']):>10,} "
              f"TS持仓 {int(t.loc[d,'open_interest']):>10,} "
              f"TQ持仓 {int(q.loc[d,'close_oi']):>10,} "
              f"TS主力 {c1t} TQ主力 {c1q} 同腿 {c1t == c1q}")

print()
print("=" * 110)
print("二、成交额单位：Tushare amount / (volume*close) = 合约乘数 / 1e4（万元）")
print("=" * 110)
for sym, ex in [("RB", "SHFE"), ("I", "DCE"), ("AU", "SHFE"),
                ("IF", "CFFEX"), ("MA", "CZCE")]:
    t = ts_load(sym, ex).tail(500)
    imp = (t["amount"] / (t["volume"] * t["close"])).replace(
        [np.inf, -np.inf], np.nan).dropna()
    print(f"{sym:<3} 隐含乘数/1e4 中位 {imp.median():.5f}  "
          f"⇒ 折合乘数 {imp.median() * 1e4:.1f}；"
          f"Tushare金额末值 {t['amount'].iloc[-1]:,.0f}（万元），"
          f"volume*close {t['volume'].iloc[-1] * t['close'].iloc[-1]:,.0f}（手×价）")

print()
print("=" * 110)
print("三、log_amount_20：两源同一品种的数值差（不是差一个全局常数）")
print("=" * 110)
for group, pairs in PAIRS.items():
    offsets = {}
    for sym, ex in pairs:
        t, q = ts_load(sym, ex), tq_load(sym, ex)
        a = np.log1p(t["amount"].rolling(20, min_periods=20).sum())
        b = np.log1p((q["volume"] * q["close"]).rolling(20, min_periods=20).sum())
        idx = a.index.intersection(b.index)
        offsets[f"{sym}_{ex}"] = float((b.loc[idx] - a.loc[idx]).median())
    print(group, "差(天勤−Tushare):",
          "  ".join(f"{k} {v:+.2f}" for k, v in offsets.items()))

print()
print("=" * 110)
print("四、roll_main_oi：两源数值差异与横截面排序一致性")
print("=" * 110)
for group, pairs in PAIRS.items():
    fac_ts, fac_tq, ret = {}, {}, {}
    for sym, ex in pairs:
        t = ts_load(sym, ex)
        raw = t[["open", "high", "low", "close", "volume"]].copy()
        a = auxdata.attach(raw.copy(), sym, ex, auxdata._default_dir(),
                           curve_source="tushare")
        b = auxdata.attach(raw.copy(), sym, ex, auxdata._default_dir(),
                           curve_source="tq")
        fac_ts[f"{sym}_{ex}"] = factors.raw(a, "roll_main_oi")
        fac_tq[f"{sym}_{ex}"] = factors.raw(b, "roll_main_oi")
        ret[f"{sym}_{ex}"] = np.log(t["close"]).shift(-5) - np.log(t["close"])
    A, B, Y = (pd.DataFrame(z).sort_index() for z in (fac_ts, fac_tq, ret))
    both = A.index.intersection(B.index)
    A, B = A.loc[both], B.loc[both]
    cross, ic_a, ic_b = [], [], []
    for dt in both:
        ma = pd.concat([A.loc[dt], B.loc[dt]], axis=1).dropna()
        if len(ma) >= 3:
            cross.append(ma.iloc[:, 0].corr(ma.iloc[:, 1], method="spearman"))
        if dt in Y.index:
            ya = pd.concat([A.loc[dt], Y.loc[dt]], axis=1).dropna()
            yb = pd.concat([B.loc[dt], Y.loc[dt]], axis=1).dropna()
            if len(ya) >= 3:
                ic_a.append(ya.iloc[:, 0].corr(ya.iloc[:, 1], method="spearman"))
            if len(yb) >= 3:
                ic_b.append(yb.iloc[:, 0].corr(yb.iloc[:, 1], method="spearman"))
    print(f"{group}: 逐品种中位绝对差 "
          + "  ".join(f"{k} {float((A[k]-B[k]).abs().median()):.4f}" for k in A.columns))
    print(f"    横截面秩相关 中位 {np.nanmedian(cross):.3f} / 均值 {np.nanmean(cross):.3f}"
          f"（{len(cross)} 天）；IC(TS) {np.nanmean(ic_a):+.4f} "
          f"IC(天勤) {np.nanmean(ic_b):+.4f}")
