# -*- coding: utf-8 -*-
"""实拍组合页顶部那条工具条，检查「日内额度」按钮有没有把别人挤掉。

2026-11-30 用户：「显示这个信息现在挤在这边看不全了，设置一个弹出对话框来显示」。
原来那一格是 QLabel，把每个账户的 `报单 x/1000 · 撤单 y/500` 全拼进去，账户一多
就被截断；现在换成一只短按钮（`⚠ SHFE 撤单 500/500 已满`）+ 弹窗看明细。
换控件会改变 sizeHint，必须实拍确认：按钮没被压成省略号、右边的行情条还在。

    python _tools/_shot_limit_bar.py

禁 offscreen（无中文字形 ⇒ 整屏方块）；QSS 必须自己挂（在 gui/app.py::main() 里）。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.pop("QT_QPA_PLATFORM", None)

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QApplication

from gui.app import STYLE_SHEET
from gui.portfolio_page import PortfolioPage, limit_rows_text

HERE = os.path.dirname(os.path.abspath(__file__))

# 状态栏那句在不同用量下的样子：正常 / 快满 / 已满 / 还没记录
CASES = {
    "normal": [{"account": "A", "exchange": "SHFE", "orders": 120, "cancels": 45,
                "order_limit": 1000, "cancel_limit": 500}],
    "near": [{"account": "A", "exchange": "CZCE", "orders": 400, "cancels": 470,
              "order_limit": 1000, "cancel_limit": 500}],
    "full": [{"account": "Simnow091438 · CTP 柜台（SimNow / 期货公司）",
              "exchange": "SHFE", "orders": 546, "cancels": 500,
              "order_limit": 1000, "cancel_limit": 500}],
    "empty": [],
}


def main() -> int:
    app = QApplication.instance() or QApplication([])
    app.setStyleSheet(STYLE_SHEET)
    app.setFont(QFont("Microsoft YaHei", 9))

    for key, rows in CASES.items():
        page = PortfolioPage()
        page.setAttribute(Qt.WA_DontShowOnScreen, True)
        page._items = []
        page._limit_rows = rows
        text, full = limit_rows_text(rows)
        page.btn_limit.setText(text)
        page.btn_limit.setVisible(bool(text))
        page.resize(1280, 900)
        page.show()
        app.processEvents()

        btn = page.btn_limit
        # 🔴 sizeHint 必须在所有控件都摆好之后读，早读时它还是空控件
        need = btn.sizeHint()
        print(f"[{key}] 文字={text!r} 已满={full}")
        print(f"      按钮 size={btn.width()}x{btn.height()} "
              f"sizeHint={need.width()}x{need.height()}")
        if btn.width() < need.width():
            print("      ⚠ 按钮比 sizeHint 窄 ⇒ 文字会被省略")
        out = os.path.join(HERE, f"_shot_limit_bar_{key}.png")
        page.grab().save(out)
        print(f"      已存 {out}")
        page.close()
        page.deleteLater()
    return 0


if __name__ == "__main__":
    sys.exit(main())
