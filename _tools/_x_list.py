import sys, json
sys.path.insert(0, r"D:/ChanQuant-Dev")
from ttrade import strategy_store as S
print("dir:", S._path(""))
items = S.load_strategies() if hasattr(S, "load_strategies") else []
print("n:", len(items))
for c in items:
    if getattr(c, "family", "") == "cross":
        print("---", c.sid, "|", c.title())
        print("   mode", c.cross_mode, "reb", c.cross_rebalance, c.cross_rebalance_unit,
              "top/bot", c.cross_top_pct, c.cross_bot_pct, "w", c.cross_weight, c.cross_weight_scope)
        print("   keys", c.factor_mode, len(c.factor_keys or []), (c.factor_keys or [])[:6])
        print("   pool", c.cross_pool_mode, len(c.cross_pool_keys or []), c.cross_pool_pct,
              "reb", c.cross_pool_reb, c.cross_pool_reb_unit)
        print("   step1/2", repr(c.cross_step1_period), repr(c.cross_step2_period))
        print("   syms", len(c.symbols or []), "period", c.period, "range", c.range_years,
              "principal", c.principal, "sizing", c.sizing, "enabled", c.enabled)
        print("   timing", c.timing_family, c.timing_rule_key or len(c.timing_factor_keys or []))
