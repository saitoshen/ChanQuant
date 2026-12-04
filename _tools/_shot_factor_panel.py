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
        p.grab().save(OUT)
        print("saved", OUT)
        app.quit()

    # 点一次分析（后台线程），5 秒后抓图
    p.analyze()
    QTimer.singleShot(6000, _done)
    app.exec()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
