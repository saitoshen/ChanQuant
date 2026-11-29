# -*- coding: utf-8 -*-
"""诊断2：完整模拟引擎 _cross_step 的权重折手数，看 target 为什么是 0。"""
import json
import os
import sys
import math

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pandas as pd
from ttrade import strategy_store as SStore
from ttrade import replay, cross_live
from ttrade.strategy_runner import PortfolioRunner

P = "C:/Users/Administrator/AppData/Local/ChanQuant/portfolio.json"
d = json.load(open(P, encoding="utf-8"))
item = next(x for x in d if x.get("name") == "黑色截面对冲")
cfg = SStore.StrategyConfig(**{k: v for k, v in item.items()
                               if k in SStore.StrategyConfig.__dataclass_fields__})
object.__setattr__(cfg, "period", "1d") if hasattr(cfg, "__dataclass_fields__") else setattr(cfg, "period", "1d")
keys = list(cfg.symbols or [])

# 行情
frames = {}
for k in keys:
    p = f"D:/ChanQuant-Dev/data_futures/{k}.csv"
    df = pd.read_csv(p)
    df["date"] = pd.to_datetime(df["date"])
    df = df.set_index("date").sort_index().tail(400)
    frames[k] = df

bt = replay.make_bt(replay.market_of(cfg), replay.resolve_allow_short(cfg), cfg)
x = cross_live.CrossLive(cfg, bt)
w, note = x.decide(frames)
print("decide:", note)
print("w:\n", w.round(4).to_string())

# 乘数
mults = cross_live.CX.mult_vector(frames)
print("\nmults:", {k: mults.get(k) for k in keys})

# 模拟引擎折手数
principal = float(getattr(cfg, "principal", 0) or 0)
print("\nprincipal:", principal)
print("\n手数 = principal * w / (price * mult):")
for k in keys:
    px = float(frames[k]["close"].iloc[-1])
    mult = float(mults.get(k, 0) or 0)
    ww = float(w.get(k, 0) or 0)
    raw = principal * ww / (px * mult) if mult > 0 and px > 0 else 0
    lots = cross_live.round_lots(raw, 0)
    print(f"  {k}: w={ww:+.3f} px={px:.1f} mult={mult} raw={raw:.3f} -> {lots} 手")
