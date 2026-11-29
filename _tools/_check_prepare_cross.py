# -*- coding: utf-8 -*-
"""组合页 `_prepare()` 对截面策略：必须取到第一步/第二步周期的行情，并给出三元组。"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pandas as pd
from ttrade import strategy_store as SS
import gui.portfolio_page as PP

idx_d = pd.date_range("2024-01-01", periods=60, freq="B")
idx_h = pd.date_range("2024-01-01 09:00", periods=60, freq="h")
PERIODS = {"5m": idx_d, "1d_tq": idx_d, "1h": idx_h}


def loader(market, key, period):
    ix = PERIODS.get(period)
    if ix is None:
        return None
    return pd.DataFrame({"open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0,
                         "volume": 1.0}, index=ix)


def mk(s1, s2, period="5m"):
    return SS.StrategyConfig(
        family="cross", period=period, exchange="SHFE", symbol="RB",
        cross_symbols=["A_SHFE", "B_SHFE", "C_SHFE"],
        factor_mode="multi", factor_keys=["mom_20", "vol_20"],
        cross_step1_period=s1, cross_step2_period=s2,
        cross_pool_mode="single", cross_pool_keys=["log_amount_20"],
        cross_pool_reb=200, cross_pool_reb_unit="day",
    )


page = PP.PortfolioPage.__new__(PP.PortfolioPage)
page._loader = loader

cases = [
    ("两步都配（5m 策略 / 步1日线 / 步2小时）", mk("1d_tq", "1h")),
    ("只配第一步", mk("1d_tq", "")),
    ("都不配", mk("", "")),
    ("配了但和策略周期相同（视为不换）", mk("5m", "5m")),
]
bad = 0
for name, cfg in cases:
    kind, payload, why = page._prepare(cfg)
    assert kind == "cross", (kind, why)
    assert isinstance(payload, tuple) and len(payload) == 3, f"{name}: payload 不是三元组"
    frames, extra, steps = payload
    s1, s2 = steps
    print(f"  {name}: 品种 {len(frames)}｜step1={'有' if s1 else '无'}"
          f"｜step2={'有' if s2 else '无'}")
    want1 = bool(cfg.cross_step1_period) and cfg.cross_step1_period != cfg.period
    want2 = bool(cfg.cross_step2_period) and cfg.cross_step2_period != cfg.period
    if bool(s1) != want1 or bool(s2) != want2:
        bad += 1
        print(f"    [不一致] 期望 step1={want1} step2={want2}")
print("不一致条数:", bad)
sys.exit(1 if bad else 0)
