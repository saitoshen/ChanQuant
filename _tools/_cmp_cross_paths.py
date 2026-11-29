# -*- coding: utf-8 -*-
"""对比「策略研究页」与「策略交易和组合页」跑同一条截面策略的结果。

用法：python _tools/_cmp_cross_paths.py [sid]
默认跑策略库里叫「全品种截面对冲」的那条。
"""
import sys, os, copy
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import gui.app as GA
from ttrade import strategy_store as SS, replay, cross as cross_engine
from ttrade import factor_strategy as fstrat
from ttrade.backtest import bars_per_year


def load_cfg(sid=""):
    lib = SS.load_library()
    if sid:
        return [x for x in lib if x.sid == sid][0]
    for x in lib:
        if x.title() == "全品种截面对冲":
            return x
    raise SystemExit("策略库里找不到这条策略")


def frames_of(cfg):
    store = GA.DataStore(replay.market_of(cfg))
    out, miss = {}, []
    for k in list(cfg.symbols or []):
        try:
            df = store.get(k, cfg.period or "1d")
        except Exception as exc:                       # noqa: BLE001
            miss.append(f"{k}({exc})")
            continue
        if df is None or df.empty:
            miss.append(k)
            continue
        out[k] = df
    print(f"取到 {len(out)} 个品种，缺 {len(miss)}")
    return out, miss


def show(tag, res):
    m = res.metrics if hasattr(res, "metrics") else res
    keys = ["initial", "n_trades", "total_return", "cagr", "max_dd", "sharpe"]
    print(f"[{tag}] " + "  ".join(
        f"{k}={m.get(k)}" for k in keys if k in m))
    eq = getattr(res, "equity", None)
    if eq is not None and len(eq):
        print(f"        equity 首/末 = {float(eq.iloc[0]):.0f} / {float(eq.iloc[-1]):.0f}"
              f"  倍数 = {float(eq.iloc[-1]) / max(1e-9, float(eq.iloc[0])):.3f}"
              f"  末值/本金 = {float(eq.iloc[-1]) / 300000.0:.3f}")


def main():
    cfg = load_cfg(sys.argv[1] if len(sys.argv) > 1 else "")
    print("策略:", cfg.title(), "sid=", cfg.sid, "period=", cfg.period)
    print("cross_pool_mode=%r keys=%r pct=%r reb=%r/%r" % (
        cfg.cross_pool_mode, cfg.cross_pool_keys, cfg.cross_pool_pct,
        cfg.cross_pool_reb, cfg.cross_pool_reb_unit))
    print("step1=%r step2=%r scope=%r sizing=%r principal=%r" % (
        cfg.cross_step1_period, cfg.cross_step2_period,
        cfg.cross_weight_scope, cfg.sizing, cfg.principal))
    frames, _miss = frames_of(cfg)

    # ---------- 路径 B：组合页（replay.run_cross）----------
    rp = replay.run_cross(cfg, frames)
    if rp.error:
        print("[组合页] 出错:", rp.error)
    else:
        print("[组合页] label =", rp.label)
        show("组合页", rp.res)

    # ---------- 路径 A：研究页（自己拼 CrossConfig）----------
    panel = cross_engine.close_panel(frames)
    bt = copy.copy(replay.make_bt(replay.market_of(cfg),
                                  replay.resolve_allow_short(cfg), cfg))
    bt.bars_per_year = bars_per_year(panel.index)
    p2 = cfg.cross_step2_period or ""
    p1 = cfg.cross_step1_period or ""
    fc = replay.factor_config(getattr(cfg, "factor_cfg", {}) or {})
    factor_extra = {}
    for _k in frames:
        ex = fstrat.period_frames(fc, list(cfg.factor_keys or []),
                                  p2 or cfg.period,
                                  lambda p, _k=_k: None)
        if ex:
            factor_extra[_k] = ex
    ccfg = cross_engine.CrossConfig(
        mode=cfg.cross_mode,
        rebalance=int(cfg.cross_rebalance),
        rebalance_unit=cfg.cross_rebalance_unit,
        step1_period="", step2_period="",          # 这条策略两项都是空
        top_pct=float(cfg.cross_top_pct), bot_pct=float(cfg.cross_bot_pct),
        long_only=bt.long_only, short_only=bt.short_only,
        weight=cfg.cross_weight, weight_scope=cfg.cross_weight_scope,
        tiers=int(cfg.cross_tiers or 0), tier_units=list(cfg.cross_tier_units or []),
        pool_mode=cfg.cross_pool_mode, pool_keys=list(cfg.cross_pool_keys or []),
        pool_reverse=dict(cfg.cross_pool_reverse or {}),
        pool_top_pct=float(cfg.cross_pool_pct),
        pool_reb=int(cfg.cross_pool_reb or 1),
        pool_reb_unit=cfg.cross_pool_reb_unit,
        label_mode=cfg.cross_label_mode, period=cfg.period,
        factor_mode=cfg.factor_mode, factor_keys=list(cfg.factor_keys or []),
        factor_reverse=dict(cfg.factor_reverse or {}),
        factor_cfg=dict(cfg.factor_cfg or {}),
        timing_family=cfg.timing_family, timing_rule_key=cfg.timing_rule_key,
        timing_rule_params=dict(cfg.timing_rule_params or {}),
        timing_factor_mode=cfg.timing_factor_mode,
        timing_factor_keys=list(cfg.timing_factor_keys or []),
        timing_factor_reverse=dict(cfg.timing_factor_reverse or {}),
        timing_factor_cfg=dict(cfg.timing_factor_cfg or {}),
    )
    out = cross_engine.run(frames, ccfg, bt, profile=cfg.cost_profile or None,
                           label="研究页", factor_extra=factor_extra or None)
    if not out.ok:
        print("[研究页] 出错:", out.error)
        return
    res = cross_engine.to_result(out, label="研究页", step=out.step,
                                 bpy=bt.bars_per_year, initial_cash=bt.initial_cash)
    lev = float(cross_engine.leverage_vector(frames, bt).mean() or 1.0)
    print(f"[研究页] pool_reb={ccfg.pool_reb}/{ccfg.pool_reb_unit} 杠杆×{lev:.2f}")
    show("研究页", res)


main()
