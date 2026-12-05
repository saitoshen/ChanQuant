# -*- coding: utf-8 -*-
"""因子面板参数：切页 / 重启都要保留（用户 2026-12-05）。

两个失效点：
1. `_switch_page(PAGE_FACTOR)` 每次都调 `set_market()`，它以前会 `_fill_symbols()`
   把下拉重建 → 品种/因子回到第一项；
2. 关掉程序再开，全回默认（没有存档）。

这个脚本会**临时改真实的 `factor_panel.json`，跑完恢复**。

    python _tools/_check_factor_panel_persist.py
"""
import os
import shutil
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

BAD = []


def ok(cond, msg):
    if not cond:
        BAD.append(msg)
    print(("  OK   " if cond else "  FAIL ") + msg)


def main() -> int:
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])  # noqa: F841
    from gui.app import MARKETS, DataStore
    from gui.factor_panel import FactorPanel, _settings_path

    path = _settings_path()
    bak = path + ".bak_test"
    if os.path.exists(path):
        shutil.copy2(path, bak)
    try:
        stores = {k: DataStore(k) for k in MARKETS}
        p1 = FactorPanel(stores)
        # 挑一个和默认不同的组合
        i = p1.cb_symbol.findData("RB_SHFE")
        if i >= 0:
            p1.cb_symbol.setCurrentIndex(i)
        p1.cb_period.setCurrentIndex(p1.cb_period.findData("1h"))
        p1.cb_factor.setCurrentIndex(p1.cb_factor.findData("vol_20"))
        p1.sp_window.setValue(300)
        p1.sp_entry.setValue(1.2)
        p1.cb_method.setCurrentIndex(p1.cb_method.findData("rank"))
        p1.cb_orient.setCurrentIndex(p1.cb_orient.findData("long_high"))
        p1.cb_range.set_value(2, "", "")
        want = p1._snapshot()

        # ① 切页：`set_market` 同市场不该重建
        p1.set_market("cn")
        ok(p1.cb_symbol.currentData() == want["symbol"], "切页回来品种还在")
        ok(p1.cb_factor.currentData() == want["factor"], "切页回来因子还在")

        # ② 重启：新建一个面板，参数应恢复
        p2 = FactorPanel(stores)
        got = p2._snapshot()
        for k in ("symbol", "period", "factor", "window", "entry",
                  "method", "orient", "range_years"):
            ok(got.get(k) == want.get(k),
               f"重启后 {k} = {got.get(k)!r}（应 {want.get(k)!r}）")
    finally:
        if os.path.exists(bak):
            shutil.move(bak, path)
        elif os.path.exists(path):
            os.remove(path)

    print()
    if BAD:
        print(f"FAIL（{len(BAD)} 项）")
        for m in BAD:
            print("  -", m)
        return 1
    print("OK  参数跨页 / 跨重启都保留")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
