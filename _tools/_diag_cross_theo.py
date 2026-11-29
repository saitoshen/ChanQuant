# -*- coding: utf-8 -*-
"""诊断：用真实工作区配置 + 真实行情，复现截面理论仓为 0 的问题。"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ttrade import strategy_store as SStore
from ttrade import replay, cross_live, cross

P = "C:/Users/Administrator/AppData/Local/ChanQuant/portfolio.json"
d = json.load(open(P, encoding="utf-8"))

for name in ("黑色截面对冲", "化工截面对冲"):
    item = next(x for x in d if x.get("name") == name)
    print(f"\n===== {name} =====")
    cfg = SStore.StrategyConfig(**{k: v for k, v in item.items()
                                   if k in SStore.StrategyConfig.__dataclass_fields__})
    # 本地只有日线 CSV，用 1d 近似天勤 1d_tq（只为看权重/手数口径）
    object.__setattr__(cfg, "period", "1d") if hasattr(cfg, "__dataclass_fields__") else setattr(cfg, "period", "1d")
    keys = list(cfg.symbols or [])
    print("symbols:", keys)
    try:
        cross_live.check_support(cfg)
        print("check_support: OK")
    except Exception as exc:
        print("check_support FAILED:", type(exc).__name__, exc)
        continue

    # 读各品种行情（1d_tq）
    frames = {}
    for k in keys:
        p = f"D:/ChanQuant-Dev/data_futures/{k}.csv"
        if not os.path.exists(p):
            print(f"  [no file] {k}")
            continue
        import pandas as pd
        df = pd.read_csv(p)
        dc = "date" if "date" in df.columns else df.columns[0]
        df[dc] = pd.to_datetime(df[dc])
        df = df.set_index(dc).sort_index()
        df = df.tail(400)  # 只取尾部足够算因子
        frames[k] = df
    if not frames:
        print("  no frames")
        continue
    print("frames:", len(frames), "rows:", {k: len(v) for k, v in list(frames.items())[:3]})

    bt = replay.make_bt(replay.market_of(cfg), replay.resolve_allow_short(cfg), cfg)
    x = cross_live.CrossLive(cfg, bt)
    try:
        due, why = x.due(frames)
        print("due:", due, why)
        w, note = x.decide(frames)
        if w is None:
            print("decide: None ->", note)
        else:
            print("decide note:", note)
            print("weights (nonzero):")
            print(w[w.abs() > 1e-9].round(4).to_string())
            print("sum|w| =", float(w.abs().sum()))
    except Exception as exc:
        import traceback
        traceback.print_exc()
