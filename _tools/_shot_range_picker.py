# -*- coding: utf-8 -*-
"""实拍「回测区间」控件：年份档 / 自定义起止日两种状态。

    python _tools/_shot_range_picker.py

真平台 + WA_DontShowOnScreen（offscreen 没中文字形，截出来全方块）。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.pop("QT_QPA_PLATFORM", None)

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QApplication, QFormLayout, QLabel, QWidget

from gui.app import STYLE_SHEET
from gui.range_picker import RangePicker

HERE = os.path.dirname(os.path.abspath(__file__))


def main():
    app = QApplication.instance() or QApplication([])
    app.setStyleSheet(STYLE_SHEET)
    app.setFont(QFont("Microsoft YaHei", 9))

    host = QWidget()
    host.setAttribute(Qt.WA_DontShowOnScreen, True)
    form = QFormLayout(host)
    form.addRow(QLabel("策略名称"), QLabel("这是一条用来看排版的配置"))
    p = RangePicker()
    form.addRow("回测区间", p)
    form.addRow(QLabel("交易成本"), QLabel("中性档"))
    host.show()
    app.processEvents()
    host.resize(host.sizeHint())
    app.processEvents()
    host.grab().save(os.path.join(HERE, "_shot_range_years.png"))
    print(f"年份档 {host.width()}x{host.height()}  value={p.value()}")

    p.set_value(0.0, "2025-11-30", "")
    app.processEvents()
    host.resize(host.sizeHint())
    app.processEvents()
    host.grab().save(os.path.join(HERE, "_shot_range_custom.png"))
    print(f"自定义 {host.width()}x{host.height()}  value={p.value()} "
          f"sum={p.summary()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
