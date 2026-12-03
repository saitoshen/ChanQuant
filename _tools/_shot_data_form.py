"""拍数据页左栏两种数据源，验「周期 / 本地设置」的显隐与顺序（不进自检）。

用法：python _tools/_shot_data_form.py
产物：_tools/_shot_data_form_tq.png / _shot_data_form_ts.png
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from gui.app import STYLE_SHEET
from gui.data_page import SRC_TQ, SRC_TUSHARE, DataPage


def shot(page: DataPage, out: str) -> None:
    page.show()
    QApplication.instance().processEvents()
    page.form_card.grab().save(out)
    print("saved", out)


def main() -> int:
    app = QApplication.instance() or QApplication(sys.argv)
    app.setStyleSheet(STYLE_SHEET)
    page = DataPage()
    page.setAttribute(Qt.WA_DontShowOnScreen, True)
    page.resize(1280, 900)
    page._apply_market("cn", "国内期货", "")
    here = os.path.dirname(os.path.abspath(__file__))

    page.cb_source.setCurrentIndex(page.cb_source.findData(SRC_TQ))
    app.processEvents()
    shot(page, os.path.join(here, "_shot_data_form_tq.png"))
    page.cfg_card.grab().save(os.path.join(here, "_shot_data_cfg.png"))
    print("saved cfg")

    page.cb_source.setCurrentIndex(page.cb_source.findData(SRC_TUSHARE))
    app.processEvents()
    shot(page, os.path.join(here, "_shot_data_form_ts.png"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
