# -*- coding: utf-8 -*-
"""把「日内额度」弹窗离屏渲染成 PNG，肉眼看排版。

2026-11-30 用户：「显示这个信息现在挤在这边看不全了，设置一个弹出对话框来显示」。
弹窗是纯展示、不连柜台，可以单独建一次看像素；**必须走真实平台**（`offscreen`
下没有中文字形，截出来整屏方块，看不出列宽和省略号）。

    python _tools/_shot_limit_dialog.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.pop("QT_QPA_PLATFORM", None)

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

import gui.portfolio_page as PP
from gui.app import STYLE_SHEET

HERE = os.path.dirname(os.path.abspath(__file__))

ROWS = [
    {"account": "Simnow091438 · CTP 柜台（SimNow / 期货公司）", "exchange": "SHFE",
     "orders": 312, "cancels": 500, "order_limit": 1000, "cancel_limit": 500},
    {"account": "Simnow091438 · CTP 柜台（SimNow / 期货公司）", "exchange": "CZCE",
     "orders": 96, "cancels": 128, "order_limit": 1000, "cancel_limit": 500},
    {"account": "Simnow091438 · CTP 柜台（SimNow / 期货公司）", "exchange": "DCE",
     "orders": 41, "cancels": 12, "order_limit": 1000, "cancel_limit": 500},
    {"account": "Simnow091438 · CTP 柜台（SimNow / 期货公司）", "exchange": "",
     "orders": 546, "cancels": 500, "order_limit": 1000, "cancel_limit": 500},
    {"account": "快期模拟 · 快期模拟（天勤账户自带）", "exchange": "INE",
     "orders": 3, "cancels": 0, "order_limit": 1000, "cancel_limit": 500},
    {"account": "融航zxqhmn01 · 融航资管中台（CTP 兼容接口）", "exchange": "CFFEX",
     "orders": 1, "cancels": 1, "order_limit": 1000, "cancel_limit": 500},
]


def main() -> None:
    app = QApplication.instance() or QApplication(sys.argv)
    app.setStyleSheet(STYLE_SHEET)          # QSS 是在 gui/app.py::main() 里挂的
    dlg = PP.LimitDialog(ROWS, parent=None)
    dlg.setAttribute(Qt.WA_DontShowOnScreen, True)
    dlg.show()
    app.processEvents()
    hint = dlg.sizeHint()
    # 弹窗自己定了 660 宽（六列表格），别被 sizeHint 缩回去 —— 那会把表头挤成
    # 「…」，看得出问题但看不出真实排版
    dlg.resize(max(660, hint.width()), max(hint.height(), 420))
    app.processEvents()
    out = os.path.join(HERE, "_shot_limit_dialog.png")
    dlg.grab().save(out)
    print(f"已存 {out}  {dlg.width()} x {dlg.height()}")
    print("状态栏那句：", PP.limit_rows_text(ROWS))


main()
