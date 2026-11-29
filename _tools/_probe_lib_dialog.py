# -*- coding: utf-8 -*-
"""量「加载策略」弹窗现在的实际尺寸（用来算 2× / 2.5× 到底是多少）。

    python _tools/_probe_lib_dialog.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.pop("QT_QPA_PLATFORM", None)

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QApplication

from gui.app import STYLE_SHEET
from gui.portfolio_page import LibraryDialog
from ttrade import strategy_store as SStore

app = QApplication.instance() or QApplication([])
app.setStyleSheet(STYLE_SHEET)
app.setFont(QFont("Microsoft YaHei", 9))

lib = SStore.library_view()
print("库里条数:", len(lib))
dlg = LibraryDialog(lib, None, title="加载策略",
                    hint="选一条模板，把它的品种、周期、策略和参数灌回左边。")
dlg.setAttribute(Qt.WA_DontShowOnScreen, True)
dlg.show()
app.processEvents()
print(f"实际: {dlg.width()} x {dlg.height()}")
print(f"sizeHint: {dlg.sizeHint().width()} x {dlg.sizeHint().height()}")
print(f"minimumSizeHint: {dlg.minimumSizeHint().width()} x "
      f"{dlg.minimumSizeHint().height()}")
print(f"列表视口: {dlg.lst.viewport().width()} x {dlg.lst.viewport().height()}")
print(f"行高: {dlg.lst.sizeHintForRow(0) if dlg.lst.count() else 0}")
out = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_shot_lib_dialog.png")
dlg.grab().save(out)
print("截图:", out)
dlg.close()
