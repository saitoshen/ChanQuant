# -*- coding: utf-8 -*-
"""近月持仓占比（c1/c2 口径）两源按年一致性。"""
import os
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ttrade import auxdata, factors, paths

GROUPS = {
    "黑色": [("RB", "SHFE"), ("HC", "SHFE"), ("I", "DCE")],
    "化工": [("MA", "CZCE"), ("PP", "DCE"), ("TA", "CZCE")],
}

for g, pairs in GROUPS.items():
    A, B = {}, {}
    for sym, ex in pairs:
        d = pd.read_csv(os.path.join(paths.data_dir("cn"), f"{sym}_{ex}.csv"),
                        encoding="utf-8-sig")
        d["date"] = pd.to_datetime(d["date"])
        d = d.set_index("date").sort_index()
        base = d[["open", "high", "low", "close", "volume"]]
        for src, out in (("tushare", A), ("tq", B)):
            f = auxdata.attach(base.copy(), sym, ex, auxdata._default_dir(),
                               curve_source=src)
            out[f"{sym}_{ex}"] = factors.raw(f, "near_oi_share")
    A, B = pd.DataFrame(A).sort_index(), pd.DataFrame(B).sort_index()
    common = A.dropna(how="all").index.intersection(B.dropna(how="all").index)
    byyear = {}
    for dt in common:
        m = pd.concat([A.loc[dt], B.loc[dt]], axis=1).dropna()
        if len(m) < 3:
            continue
        byyear.setdefault(dt.year, []).append(
            m.iloc[:, 0].corr(m.iloc[:, 1], method="spearman"))
    print(g, "near_oi_share 两源横截面秩相关（年中位）:")
    for y, v in sorted(byyear.items()):
        print(f"  {y}: {np.nanmedian(v):+.3f}  ({len(v)} 天)")
