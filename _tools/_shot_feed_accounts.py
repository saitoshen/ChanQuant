# -*- coding: utf-8 -*-
"""行情源「配置」按钮 + 账户弹框实拍。

    python _tools/_shot_feed_accounts.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtCore import QTimer  # noqa: E402
from PySide6.QtWidgets import (QApplication, QHBoxLayout, QLabel,  # noqa: E402
                               QVBoxLayout, QWidget)

OUT_BAR = r"D:\ChanQuant-Dev\_tools\_shot_feed_cfg_bar.png"
OUT_DLG = r"D:\ChanQuant-Dev\_tools\_shot_feed_cfg_dialog.png"


def main() -> int:
    app = QApplication.instance() or QApplication(sys.argv)
    from gui.app import STYLE_SHEET
    from gui.feed_accounts_dialog import FeedAccountsDialog
    from gui.feed_bar import FeedBar

    app.setStyleSheet(STYLE_SHEET)

    rows = [
        {"key": "tq", "label": "天勤（默认）", "account": "天勤18051802657",
         "accounts": ["快期模拟", "天勤18051802657"], "ready": True,
         "active": True, "error": ""},
        {"key": "ctp", "label": "CTP · SimNow", "account": "Simnow091438",
         "accounts": ["Simnow091438", "Simnow091435"], "ready": False,
         "active": False, "error": ""},
        {"key": "rohon", "label": "融航", "account": "融航zxqhmn01",
         "accounts": ["融航zxqhmn01"], "ready": False, "active": False, "error": ""},
    ]

    w = QWidget()
    lay = QVBoxLayout(w)
    lay.setContentsMargins(16, 12, 16, 12)
    lay.addWidget(QLabel("账户透视和交易 · 行情源那一行（局部）"))
    bar_row = QHBoxLayout()
    bar_row.addStretch(1)
    bar_row.addWidget(FeedBar())
    lay.addLayout(bar_row)
    lay.addStretch(1)
    w.resize(900, 120)
    w.show()
    for _ in range(6):
        app.processEvents()

    def _dlg() -> None:
        w.grab().save(OUT_BAR)
        d = FeedAccountsDialog(rows, w)
        d.setAttribute(__import__("PySide6.QtCore", fromlist=["Qt"]).Qt.WA_DontShowOnScreen, True)
        d.show()
        for _ in range(6):
            app.processEvents()
        d.grab().save(OUT_DLG)
        print("saved", OUT_BAR, OUT_DLG)
        app.quit()

    QTimer.singleShot(400, _dlg)
    app.exec()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
