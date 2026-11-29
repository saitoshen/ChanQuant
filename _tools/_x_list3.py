import json
p = r"C:/Users/Administrator/AppData/Local/ChanQuant/portfolio.json"
raw = json.load(open(p, encoding="utf-8"))
print("type:", type(raw).__name__, "len:", len(raw) if hasattr(raw,'__len__') else '')
items = raw if isinstance(raw, list) else (raw.get("strategies") or raw.get("items") or [])
if isinstance(raw, dict):
    print("keys:", list(raw))
cs = [c for c in items if isinstance(c, dict) and c.get("family") == "cross"]
print("cross:", len(cs))
for c in cs:
    syms = c.get("multi_symbols") or c.get("cross_symbols") or []
    print("---", c.get("sid"), "|", c.get("name"), "| enabled", c.get("enabled"), "| 账户", c.get("accounts"))
    print("   period", c.get("period"), "range", c.get("range_years"), "principal", c.get("principal"),
          "sizing", c.get("sizing"), "capital_pct", c.get("capital_pct"))
    print("   mode", c.get("cross_mode"), "reb", c.get("cross_rebalance"), c.get("cross_rebalance_unit"),
          "| top", c.get("cross_top_pct"), "bot", c.get("cross_bot_pct"),
          "| w", c.get("cross_weight"), c.get("cross_weight_scope"), "tiers", c.get("cross_tiers"))
    print("   fmode", c.get("factor_mode"), "nfac", len(c.get("factor_keys") or []), (c.get("factor_keys") or [])[:10])
    print("   pool", c.get("cross_pool_mode"), len(c.get("cross_pool_keys") or []),
          "pool_pct", c.get("cross_pool_pct"), "reb", c.get("cross_pool_reb"), c.get("cross_pool_reb_unit"))
    print("   step1/2", repr(c.get("cross_step1_period")), repr(c.get("cross_step2_period")))
    print("   timing", c.get("timing_family"), repr(c.get("timing_rule_key")), len(c.get("timing_factor_keys") or []))
    print("   nsym", len(syms), syms[:8])
