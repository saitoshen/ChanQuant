"""拍一张「数据管理 → 合成方式」的实图，验排版（不进自检）。

用法：python _tools/_shot_data_resample.py
产物：_tools/_shot_data_resample.png
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from gui.app import STYLE_SHEET
from gui.data_page import DataPage


def main() -> int:
    app = QApplication.instance() or QApplication(sys.argv)
    app.setStyleSheet(STYLE_SHEET)
    page = DataPage()
    page.setAttribute(Qt.WA_DontShowOnScreen, True)
    page.resize(1280, 860)
    page._apply_market("cn", "国内期货", "")
    from gui.data_page import SRC_TQ
    page.cb_source.setCurrentIndex(page.cb_source.findData(SRC_TQ))
    page.show()
    app.processEvents()
    out = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                       "_shot_data_resample.png")
    page.grab().save(out)
    print("saved", out, "mode =", page.cb_resample.currentData())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
