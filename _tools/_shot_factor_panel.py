# -*- coding: utf-8 -*-
"""因子面板实拍：布局只能看，不能靠听说（本机没有 CJK 字形的 offscreen 会全是方块）。

    python _tools/_shot_factor_panel.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtCore import QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

OUT = r"D:\ChanQuant-Dev\_tools\_shot_factor_panel.png"
OUT_DBL = r"D:\ChanQuant-Dev\_tools\_shot_factor_panel_dbl.png"


def main() -> int:
    app = QApplication.instance() or QApplication(sys.argv)
    from gui.app import MARKETS, STYLE_SHEET, DataStore
    from gui.factor_panel import FactorPanel

    app.setStyleSheet(STYLE_SHEET)
    stores = {k: DataStore(k) for k in MARKETS}
    p = FactorPanel(stores)
    p.setAttribute(__import__("PySide6.QtCore", fromlist=["Qt"]).Qt.WA_DontShowOnScreen, True)
    p.resize(1680, 940)
    p.show()
    for _ in range(6):
        app.processEvents()

    def _done() -> None:
        p.view.pages()
        for _ in range(6):
            app.processEvents()
        p.grab().save(OUT_DBL)
        print("saved", OUT_DBL, "| 当前单因子:", p.cb_factor.currentData())
        app.quit()

    # 点一次分析（后台线程）→ 双击表格里第 3 行 → 抓图（验证联动）
    p.analyze()

    def _dbl() -> None:
        print("[shot] analyze done? rows =", p.view.tbl_factor.rowCount(), flush=True)
        tbl = p.view.tbl_factor
        if tbl.rowCount() > 2:
            p._on_factor_row(2, 0)
            for _ in range(8):
                app.processEvents()
        QTimer.singleShot(1200, _done)

    QTimer.singleShot(20000, _dbl)
    # 兜底：算不出来也别把脚本挂死（Bash 侧会 SIGTERM，看不出卡在哪）
    QTimer.singleShot(90000, app.quit)
    app.exec()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
