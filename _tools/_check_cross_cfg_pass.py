# -*- coding: utf-8 -*-
"""不变量：`replay.run_cross` 拼出来的 `CrossConfig` 必须和策略库里存的一致。

这是「同一条策略在组合页和研究页两个结果」的直接验收口 —— 逐字段比，
差一个就红。**不需要真的跑出净值**：`Replay.cross` 里就带着那份 ccfg。
"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import gui.app as GA
from ttrade import strategy_store as SS, replay
from ttrade import cross as cross_engine

PAIRS = [
    # (CrossConfig 字段, StrategyConfig 字段)
    ("mode", "cross_mode"),
    ("rebalance", "cross_rebalance"),
    ("rebalance_unit", "cross_rebalance_unit"),
    ("top_pct", "cross_top_pct"),
    ("bot_pct", "cross_bot_pct"),
    ("weight", "cross_weight"),
    ("weight_scope", "cross_weight_scope"),
    ("tiers", "cross_tiers"),
    ("pool_mode", "cross_pool_mode"),
    ("pool_keys", "cross_pool_keys"),
    ("pool_top_pct", "cross_pool_pct"),
    ("pool_reb", "cross_pool_reb"),
    ("pool_reb_unit", "cross_pool_reb_unit"),
    ("label_mode", "cross_label_mode"),
    ("factor_mode", "factor_mode"),
    ("factor_keys", "factor_keys"),
    ("timing_family", "timing_family"),
    ("timing_rule_key", "timing_rule_key"),
    ("timing_factor_mode", "timing_factor_mode"),
    ("timing_factor_keys", "timing_factor_keys"),
]


def main():
    lib = [c for c in SS.load_library() if getattr(c, "family", "") == "cross"]
    print(f"截面策略 {len(lib)} 条")
    bad_total = 0
    for cfg in lib:
        store = GA.DataStore(replay.market_of(cfg))
        frames = {}
        for k in list(cfg.symbols or []):
            df = store.get(k, cfg.period or "1d")
            if df is not None and not df.empty:
                frames[k] = df
        if len(frames) < cross_engine.MIN_CROSS:
            print(f"  [跳过] {cfg.title()}：只有 {len(frames)} 个品种有行情")
            continue
        # 第一步/第二步周期：按组合页 `_step_period_frames` 的规则取
        base = cfg.period or "1d"
        steps = []
        for name in ("cross_step1_period", "cross_step2_period"):
            p = str(getattr(cfg, name, "") or "")
            if not p or p == base:
                steps.append(None)
                continue
            got = {}
            for k in frames:
                df = store.get(k, p)
                if df is not None and not df.empty:
                    got[k] = df
            steps.append(got if len(got) >= cross_engine.MIN_CROSS else None)
        rp = replay.run_cross(cfg, frames, step1_frames=steps[0],
                              step2_frames=steps[1])
        if rp.error:
            print(f"  [失败] {cfg.title()}：{rp.error}")
            bad_total += 1
            continue
        ccfg = rp.cross[1]
        bad = []
        for a, b in PAIRS:
            got = getattr(ccfg, a)
            want = getattr(cfg, b)
            if isinstance(want, list):
                got, want = list(got or []), list(want or [])
            elif isinstance(want, (int, float)) and not isinstance(want, bool):
                try:
                    got, want = float(got or 0), float(want or 0)
                except (TypeError, ValueError):
                    pass
            elif isinstance(want, str):
                got, want = str(got or ""), str(want or "")
            if got != want:
                bad.append(f"{a}: {got!r} ≠ {want!r}")
        # 跨周期两项单独判：只有真拿到行情才该非空
        for a, b, fr in (("step1_period", "cross_step1_period", steps[0]),
                         ("step2_period", "cross_step2_period", steps[1])):
            got = getattr(ccfg, a) or ""
            want = (getattr(cfg, b) or "") if fr else ""
            if got != want:
                bad.append(f"{a}: {got!r} ≠ {want!r}")
        if bad:
            bad_total += 1
            print(f"  [不一致] {cfg.title()}")
            for x in bad:
                print("        ", x)
        else:
            print(f"  [OK] {cfg.title():16} pool_reb={ccfg.pool_reb}/{ccfg.pool_reb_unit}"
                  f" step1={ccfg.step1_period or '-'} step2={ccfg.step2_period or '-'}")
            print(f"        label = {rp.label}")
    print("不一致条数:", bad_total)
    return 1 if bad_total else 0


sys.exit(main())
