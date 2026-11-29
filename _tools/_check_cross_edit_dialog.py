# -*- coding: utf-8 -*-
"""组合页「设置参数」里那块截面参数的往返校验。

不看像素，只断言：**打开对话框 → 什么都不改 → apply_to**，截面字段逐个不变。
这条一旦红，用户就是「点开看一下、保存一下，策略参数被悄悄改了」。
"""
import os, sys, copy
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from ttrade import strategy_store as SS
import gui.portfolio_page as PP

FIELDS = [
    "cross_pool_mode", "cross_pool_keys", "cross_pool_reverse", "cross_pool_pct",
    "cross_pool_reb", "cross_pool_reb_unit", "cross_step1_period",
    "cross_step2_period", "cross_rebalance", "cross_rebalance_unit",
    "cross_top_pct", "cross_bot_pct", "cross_weight", "cross_weight_scope",
    "cross_tiers", "cross_tier_units", "factor_mode", "factor_keys",
    "factor_reverse", "cross_mode", "cross_label_mode", "principal", "sizing",
]


def main():
    app = QApplication.instance() or QApplication([])
    lib = [c for c in SS.load_library() if getattr(c, "family", "") == "cross"]
    print(f"截面策略 {len(lib)} 条")
    bad = 0
    for cfg in lib:
        before = copy.deepcopy(cfg)
        dlg = PP.EditDialog(cfg, [], None, universe=None)
        dlg.apply_to(cfg)
        diff = []
        for f in FIELDS:
            a, b = getattr(before, f, None), getattr(cfg, f, None)
            if isinstance(a, list) or isinstance(b, list):
                a, b = list(a or []), list(b or [])
            if a != b:
                diff.append(f"{f}: {a!r} -> {b!r}")
        if diff:
            bad += 1
            print(f"  [变样] {cfg.title()}")
            for d in diff:
                print("        ", d)
        else:
            print(f"  [OK] {cfg.title():18} 筛池={cfg.cross_pool_mode}"
                  f"/{len(cfg.cross_pool_keys)}个/{cfg.cross_pool_pct:g}%"
                  f"/每{cfg.cross_pool_reb}{cfg.cross_pool_reb_unit}"
                  f" 步1={cfg.cross_step1_period or '-'}"
                  f" 步2={cfg.cross_step2_period or '-'}"
                  f" 分配={cfg.cross_weight}/{cfg.cross_weight_scope}"
                  f" 因子={len(cfg.factor_keys)}个")
        dlg.deleteLater()
    print("变样条数:", bad)
    return 1 if bad else 0


sys.exit(main())
