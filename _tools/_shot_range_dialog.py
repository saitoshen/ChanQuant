# -*- coding: utf-8 -*-
"""实拍组合页「设置参数」对话框（自定义回测区间状态）。"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.pop("QT_QPA_PLATFORM", None)

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QApplication

from gui.app import STYLE_SHEET
import gui.portfolio_page as PP
from ttrade import strategy_store as SS

HERE = os.path.dirname(os.path.abspath(__file__))

app = QApplication.instance() or QApplication([])
app.setStyleSheet(STYLE_SHEET)
app.setFont(QFont("Microsoft YaHei", 9))

cfg = next((c for c in SS.load_library() if getattr(c, "family", "") == "rule"),
           SS.StrategyConfig(name="测试"))
cfg.bt_start, cfg.bt_end = "2025-11-30", ""
dlg = PP.EditDialog(cfg, ["快期模拟"], None, universe=None)
dlg.setAttribute(Qt.WA_DontShowOnScreen, True)
dlg.show()
app.processEvents()
hint = dlg.sizeHint()
dlg.resize(max(dlg.minimumWidth(), hint.width()), hint.height())
app.processEvents()
dlg.grab().save(os.path.join(HERE, "_shot_range_dialog.png"))
print(f"设置参数对话框 {dlg.width()}x{dlg.height()}  "
      f"区间={dlg.cb_range.summary()}")
dlg.close()
