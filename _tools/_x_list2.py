import json, os
p = r"C:/Users/Administrator/AppData/Local/ChanQuant/portfolio.json"
d = json.load(open(p, encoding="utf-8"))
print("top keys:", list(d)[:10])
def walk(o, depth=0):
    if isinstance(o, dict):
        if o.get("family") == "cross":
            yield o
        for v in o.values():
            yield from walk(v, depth+1)
    elif isinstance(o, list):
        for v in o:
            yield from walk(v, depth+1)
seen = {}
for c in walk(d):
    seen[c.get("sid")] = c
print("cross count:", len(seen))
for sid, c in seen.items():
    print("---", sid, "|", c.get("name"))
    for k in ("cross_mode","cross_rebalance","cross_rebalance_unit","cross_top_pct","cross_bot_pct",
              "cross_weight","cross_weight_scope","factor_mode","cross_pool_mode",
              "cross_pool_pct","cross_pool_reb","cross_pool_reb_unit","cross_step1_period",
              "cross_step2_period","period","range_years","principal","sizing","enabled",
              "timing_family","timing_rule_key"):
        print("   ", k, "=", repr(c.get(k))[:90])
    print("   factor_keys", len(c.get("factor_keys") or []), (c.get("factor_keys") or [])[:8])
    print("   pool_keys", len(c.get("cross_pool_keys") or []), (c.get("cross_pool_keys") or [])[:5])
    print("   symbols", len(c.get("multi_symbols") or c.get("cross_symbols") or []))
