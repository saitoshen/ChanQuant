# -*- coding: utf-8 -*-
"""临时：从真实用户工作区里把截面策略的关键配置打出来，定位理论仓/ML 报错。"""
import json
import os

P = "C:/Users/Administrator/AppData/Local/ChanQuant/portfolio.json"
d = json.load(open(P, encoding="utf-8"))
FIELDS = (
    "sid", "name", "family", "period", "factor_mode", "factor_keys",
    "cross_mode", "cross_rebalance", "cross_rebalance_unit",
    "cross_weight", "cross_weight_scope", "cross_top_pct", "cross_bot_pct",
    "cross_pool_mode", "cross_pool_keys", "factor_cfg", "principal",
    "sizing", "capital_pct", "note", "enabled", "running",
)
for i, item in enumerate(d):
    if not isinstance(item, dict):
        continue
    if item.get("family") != "cross" and "cross" not in str(item.get("name", "")):
        continue
    print(f"=== [{i}] {item.get('name')} ===")
    for k in FIELDS:
        if k in item:
            v = item[k]
            if isinstance(v, dict) and k == "factor_cfg":
                v = {kk: v[kk] for kk in ("model", "window", "horizon", "train_window", "step", "min_train") if kk in v}
            print(f"  {k} = {v}")
    print(f"  #multi_symbols = {len(item.get('multi_symbols') or [])}")
    print()
