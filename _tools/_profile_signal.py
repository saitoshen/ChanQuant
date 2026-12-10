"""拆解 `_refresh_signal` 的耗时：2~3 秒到底花在哪。

现场：`多品种定时突破日内-no ML`（cta_break，27 品种 5m，0 因子）单次 2~3 秒，
但实测 `build_frame` 只要 1ms、`cta_break` 在 26 万根上只要 181ms。
差一个数量级，必须找出来。
"""
import os
import sys
import time
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pandas as pd

from ttrade import frame_build as FB
from ttrade import strategies as S
from ttrade import tqdata
from ttrade.strategy_store import StrategyConfig

PARAMS = {"ratio": 0.5, "check_min": 640, "atr_n": 20,
          "stop_mult": 5.0, "exit_min": 575, "hold_bars": 96}


def t(label, fn, n=3):
    best = 1e9
    for _ in range(n):
        t0 = time.monotonic()
        out = fn()
        best = min(best, time.monotonic() - t0)
    print(f"  {label:38s} {best*1000:9.1f} ms")
    return out


print("AG 5m:")
for sym, ex in (("AG", "SHFE"), ("CU", "SHFE"), ("RB", "SHFE")):
    df = tqdata.load_main(sym, ex, "5m", adjust="qfq")
    if df is None or df.empty:
        continue
    print(f"\n[{sym}] 共 {len(df)} 根")
    t("load_main(前复权)", lambda: tqdata.load_main(sym, ex, "5m", adjust="qfq"))
    t("build_frame(纯历史)", lambda: FB.build_frame(FB.FrameReq(
        symbol=sym, exchange=ex, period="5m", live=None,
        live_mode=False, need_feed=False)))
    t("run_strategy(cta_break 全量)",
      lambda: S.run_strategy(df, "cta_break", PARAMS))
    t("run_strategy(tail 3000)",
      lambda: S.run_strategy(df.tail(3000), "cta_break", PARAMS))
    t("run_strategy(tail 500)",
      lambda: S.run_strategy(df.tail(500), "cta_break", PARAMS))
    # 只看最后一根要多久？—— 这才是「新 bar 算一次」的真实需求
    t("df.copy()", lambda: df.copy())

os._exit(0)
