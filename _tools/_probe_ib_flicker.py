# -*- coding: utf-8 -*-
"""诊断：sbbox_ib 的信号随 bar 推进是否闪变（用户 2026-11-25 报「信号变动触发交易又变回」）。"""
import sys

sys.path.insert(0, r"D:/ChanQuant-Dev")

import pandas as pd

from ttrade import replay, strategies


def probe(key: str):
    sym, ex = replay.split_key(key, "cn")
    df = tqdata_load(sym, ex)
    if df is None:
        return
    print(f"\n===== {key}: {len(df)} 根, 末 {df.index[-1]} =====")
    # 逐根推进：每次喂到 i，算最后一根 signal + 下一根触发价
    tail = df.tail(40).copy()
    rows = []
    for i in range(2, len(tail) + 1):
        cut = tail.iloc[:i]
        out = strategies.run_strategy(cut, "sbbox_ib", None)
        sig = out["signal"].iloc[-1] if "signal" in out else 0
        sig = 0 if pd.isna(sig) else int(sig)
        lv = strategies.next_levels(cut, "sbbox_ib", None)
        rows.append((cut.index[-1], sig,
                     lv.get("entry_long"), lv.get("entry_short"),
                     bool(lv.get("exit_long")), bool(lv.get("exit_short"))))
    for r in rows:
        print(f"  {r[0]}  sig={r[1]:+d}  el={r[2]} es={r[3]} exitL={r[4]} exitS={r[5]}")
    # 统计闪变：相邻两根 sig 从非0变0又变回同号
    flips = 0
    for a, b, c in zip(rows, rows[1:], rows[2:]):
        if a[1] and not b[1] and c[1] == a[1]:
            flips += 1
            print(f"  ⚠️ 闪变: {a[0]} {a[1]:+d} → {b[0]} 0 → {c[0]} {c[1]:+d}")


def tqdata_load(sym, ex):
    from ttrade import tqdata
    return tqdata.load_main(sym, ex, "1h", adjust="qfq")


for k in ("V_DCE", "HC_SHFE"):
    probe(k)
