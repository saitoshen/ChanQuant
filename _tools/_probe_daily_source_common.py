# -*- coding: utf-8 -*-
"""同区间对比：两源因子排序一致性与 IC 按年份分布。"""
import os
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ttrade import auxdata, factors, paths, tqdata

GROUPS = {
    "黑色": [("RB", "SHFE"), ("HC", "SHFE"), ("I", "DCE"),
             ("J", "DCE"), ("JM", "DCE")],
    "化工": [("MA", "CZCE"), ("PP", "DCE"), ("L", "DCE"),
             ("TA", "CZCE"), ("SA", "CZCE")],
}


def ts_load(sym, ex):
    d = pd.read_csv(os.path.join(paths.data_dir("cn"), f"{sym}_{ex}.csv"),
                    encoding="utf-8-sig")
    d["date"] = pd.to_datetime(d["date"])
    return d.set_index("date").sort_index()


def tq_load(sym, ex):
    return tqdata.load_main(sym, ex, "1d_tq", adjust="none")


def cs_ic(fmat, ret):
    out = {}
    for dt in fmat.index.intersection(ret.index):
        m = pd.concat([fmat.loc[dt], ret.loc[dt]], axis=1).dropna()
        if len(m) >= 3:
            out[dt] = m.iloc[:, 0].corr(m.iloc[:, 1], method="spearman")
    return pd.Series(out).dropna()


def report(name, A, B, R, common):
    A, B, R = A.loc[common], B.loc[common], R.loc[common]
    ia, ib = cs_ic(A, R), cs_ic(B, R)
    both = ia.index.intersection(ib.index)
    rank = []
    for dt in common:
        m = pd.concat([A.loc[dt], B.loc[dt]], axis=1).dropna()
        if len(m) >= 3:
            rank.append(m.iloc[:, 0].corr(m.iloc[:, 1], method="spearman"))
    rank = pd.Series(rank, index=common[:len(rank)]).dropna()
    print(f"  {name}: 同区间 IC(TS) {ia.mean():+.4f} / IC(天勤) {ib.mean():+.4f} "
          f"| 两源横截面秩相关 中位 {rank.median():.3f}（{len(rank)} 天）")
    yr = pd.DataFrame({"ts": ia, "tq": ib}).dropna()
    yr["year"] = yr.index.year
    g = yr.groupby("year").mean()
    print("     分年 IC(TS / 天勤):",
          "  ".join(f"{y} {r.ts:+.3f}/{r.tq:+.3f}" for y, r in g.iterrows()))


for group, pairs in GROUPS.items():
    fa_ts, fa_tq, fr_ts, fr_tq, ret = {}, {}, {}, {}, {}
    for sym, ex in pairs:
        t, q = ts_load(sym, ex), tq_load(sym, ex)
        key = f"{sym}_{ex}"
        fa_ts[key] = np.log1p(t["amount"].rolling(20, min_periods=20).sum())
        fa_tq[key] = np.log1p(q["amount"].rolling(20, min_periods=20).sum())
        base = t[["open", "high", "low", "close", "volume"]].copy()
        a = auxdata.attach(base.copy(), sym, ex, auxdata._default_dir(),
                           curve_source="tushare")
        b = auxdata.attach(base.copy(), sym, ex, auxdata._default_dir(),
                           curve_source="tq")
        fr_ts[key] = factors.raw(a, "roll_main_oi")
        fr_tq[key] = factors.raw(b, "roll_main_oi")
        ret[key] = np.log(t["close"]).shift(-5) - np.log(t["close"])
    A, B, C, D, Y = (pd.DataFrame(z).sort_index() for z in
                     (fa_ts, fa_tq, fr_ts, fr_tq, ret))
    # 共同区间：两源因子都存在的日期（天勤展期 2019 年起才有）
    common_A = A.index.intersection(B.index)
    common_C = C.dropna(how="all").index.intersection(
        D.dropna(how="all").index)
    # IC 必须用「未来收益」在当天对齐，Y 已经 shift(-5)，不能再挪
    print(f"\n【{group}】共同日：log_amount {len(common_A)} 天，"
          f"roll_main_oi {len(common_C)} 天")
    report("log_amount_20", A, B, Y, common_A)
    report("roll_main_oi", C, D, Y, common_C)
