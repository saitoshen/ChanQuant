# -*- coding: utf-8 -*-
"""实拍组合页策略表上方的说明文字，检查新增的「合计只算一个交易日」有没有
把说明区撑高、或者把表格挤下去 / 文字被截断。

    python _tools/_shot_portfolio_hint.py

禁 offscreen（那套字体没有中文字形，整屏方块，看不出省略号）；
QSS 必须自己挂：它在 gui/app.py::main() 里才挂到全局。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.pop("QT_QPA_PLATFORM", None)

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QApplication, QLabel

from gui.app import STYLE_SHEET
from gui.portfolio_page import PortfolioPage

HERE = os.path.dirname(os.path.abspath(__file__))


def main() -> int:
    app = QApplication.instance() or QApplication([])
    app.setStyleSheet(STYLE_SHEET)
    app.setFont(QFont("Microsoft YaHei", 9))

    for width, height in ((1280, 900), (1100, 820)):
        page = PortfolioPage()
        page.setAttribute(Qt.WA_DontShowOnScreen, True)
        page._items = []
        page.resize(width, height)
        page.show()
        app.processEvents()

        out = os.path.join(HERE, f"_shot_pf_hint_{width}.png")
        page.grab().save(out)
        print(f"[{width}x{height}] {out}")
        for lb in page.findChildren(QLabel):
            txt = lb.text() or ""
            if "双击一行" not in txt:
                continue
            # readonly 之后才是最终尺寸
            print(f"  hint: size={lb.width()}x{lb.height()} "
                  f"sizeHint={lb.sizeHint().width()}x{lb.sizeHint().height()} "
                  f"minimumSizeHint={lb.minimumSizeHint().height()}")
            print(f"  wordWrap={lb.wordWrap()} 行数≈{txt.count(chr(10)) + 1}")
            if lb.height() < lb.sizeHint().height():
                print("  ⚠ 高度小于 sizeHint ⇒ 文字被截断")
            print(f"  tbl_strat: y={page.tbl_strat.y()} h={page.tbl_strat.height()}")
        page.close()
        page.deleteLater()
    return 0


if __name__ == "__main__":
    sys.exit(main())
