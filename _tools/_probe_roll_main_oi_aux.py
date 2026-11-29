# -*- coding: utf-8 -*-
"""验收：训练侧挂上衍生列后 roll_main_oi 能算出来（用户 2026-11-25）。"""
import sys

sys.path.insert(0, r"D:/ChanQuant-Dev")

import pandas as pd

from ttrade import auxdata, factors, replay, tqdata

KEYS = ["A_DCE", "B_DCE", "C_DCE", "CS_DCE", "M_DCE",
        "P_DCE", "Y_DCE", "OI_CZCE", "RM_CZCE"]


def frames(with_aux: bool):
    out = {}
    for key in KEYS:
        sym, exn = replay.split_key(key, "cn")
        df = tqdata.load_main(sym, exn, "1d_tq", adjust="qfq")
        if df is None or df.empty:
            print(f"  {key}: 无行情")
            continue
        if with_aux:
            try:
                df = auxdata.attach_for_period(df, sym, exn, "1d_tq")
            except Exception as exc:
                print(f"  {key}: attach 失败 {exc}")
        out[key] = df
    return out


for mode in (False, True):
    print(f"\n=== 挂衍生列={mode} ===")
    fs = frames(mode)
    avail = []
    for k, df in fs.items():
        ok = factors.filter_available(df, ["roll_main_oi"])
        f = factors.factor_frame(df, ["roll_main_oi"], window=20) if ok else None
        n = int(f["roll_main_oi"].notna().sum()) if f is not None else 0
        print(f"  {k}: 展期列={'o6_1_close' in df.columns or 'o3_1_close' in df.columns}"
              f" 可用={bool(ok)} 非空={n}")
        if ok:
            avail.append(k)
    print(f"  → {len(avail)}/{len(fs)} 个品种能算 roll_main_oi")

    # 截面 ML 取交集：只有全部品种都有才行
    print(f"  → 交集: {'有 roll_main_oi' if len(avail) == len(fs) and fs else '无（会被剔除）'}")
