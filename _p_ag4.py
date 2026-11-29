# -*- coding: utf-8 -*-
"""11-12 那天，六个因子的标准化值在「补/不补 11-20」两种帧下差多少。

分数（−0.327 → −1.385）被一根 11-20 的 bar 改了一个多点，一定是某个因子的
标准化用了全样本或者未来窗口。逐个因子摊开。
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import numpy as np
import pandas as pd

from ttrade import factor_strategy as fstrat
from ttrade import replay, tqdata

PF = r"C:/Users/Administrator/AppData/Local/ChanQuant/portfolio.json"
DAY = pd.Timestamp("2026-11-12")


def main():
    d = json.load(open(PF, encoding="utf-8"))
    s = next(x for x in d if "白银" in x["name"])
    fc = replay.factor_config(s["factor_cfg"] or {})
    keys = list(s["factor_keys"] or [])
    extra = fstrat.period_frames(
        fc, keys, s["period"],
        lambda p: tqdata.load_main(s["symbol"], s["exchange"], p, adjust="qfq"))
    raw = tqdata.load_main(s["symbol"], s["exchange"], s["period"], adjust="qfq")

    cols = raw.columns.tolist()
    px = 10030.0
    row = {"open": px + 60, "high": px + 120, "low": px - 120, "close": px,
           "volume": 1_300_000.0}
    for c in cols:
        row.setdefault(c, float("nan"))
    bar = pd.DataFrame([row], index=pd.DatetimeIndex([pd.Timestamp("2026-11-20")]))

    res = {}
    for tag, df in (("不补", raw), ("补上", pd.concat([raw, bar]))):
        m, rawf, ks, gone, miss = fstrat.factor_matrix(df, keys, fc,
                                                       extra=extra, base_period=s["period"])
        res[tag] = (m, ks, gone)
    (m1, ks1, gone1), (m2, ks2, gone2) = res["不补"], res["补上"]
    print("不补保留因子:", ks1, "| 剔除:", gone1)
    print("补后保留因子:", ks2, "| 剔除:", gone2)
    print(f"\n{DAY.date()} 那行的标准化值（factor_matrix 输出）：")
    for k in m1.columns:
        v1 = m1[k].get(DAY, float("nan"))
        v2 = m2[k].get(DAY, float("nan")) if k in m2.columns else float("nan")
        flag = "  ← 变了" if abs(np.nan_to_num(v1) - np.nan_to_num(v2)) > 1e-9 else ""
        print(f"  {k:<16} 不补={v1:+.4f}   补后={v2:+.4f}{flag}")
    print(f"\n帧长：不补 {len(m1)} 根，补后 {len(m2)} 根")
    # 逐因子再往前看：是不是整段都变了
    k0 = next((k for k in m1.columns if abs(np.nan_to_num(m1[k].get(DAY, 0.0))
                                            - np.nan_to_num(m2[k].get(DAY, 0.0))) > 1e-9), None)
    if k0:
        print(f"\n{k0} 最近 6 根（不补 vs 补后）：")
        for i in range(6, 0, -1):
            dt = m1.index[-i]
            print(f"  {dt.date()}  {m1[k0].iloc[-i]:+.4f}  vs  {m2[k0].iloc[-i]:+.4f}")


if __name__ == "__main__":
    main()
