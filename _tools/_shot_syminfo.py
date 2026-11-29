# -*- coding: utf-8 -*-
"""实拍「品种信息」弹窗，看说明文字有没有把表格挤小。

    python _tools/_shot_syminfo.py

禁 offscreen（那套字体没有中文字形，整屏方块）；QSS 必须自己挂 ——
它在 gui/app.py::main() 里才挂到全局。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.pop("QT_QPA_PLATFORM", None)

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QApplication

from gui.app import STYLE_SHEET
from gui.info_dialogs import SymbolInfoDialog
from ttrade import futures

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(os.path.dirname(HERE), "data_futures")


def main() -> int:
    app = QApplication.instance() or QApplication([])
    app.setStyleSheet(STYLE_SHEET)
    app.setFont(QFont("Microsoft YaHei", 9))

    # 真实本地清单（78 个品种的量级），和「数据管理 → 品种信息」打开时同一份
    items = futures.list_local(DATA, min_amount=0)
    print(f"品种数 {len(items)}")

    dlg = SymbolInfoDialog(items, DATA)
    dlg.setAttribute(Qt.WA_DontShowOnScreen, True)
    dlg.show()
    app.processEvents()
    app.processEvents()

    out = os.path.join(HERE, "_shot_syminfo.png")
    dlg.grab().save(out)
    print(f"dialog {dlg.width()}x{dlg.height()} → {out}")
    tb = dlg.tip_box
    inner = tb.widget()
    print(f"  说明框: {tb.width()}x{tb.height()}  内容高={inner.height()} "
          f"需要高≈{inner.heightForWidth(inner.width())} "
          f"滚动条={'有' if tb.verticalScrollBar().maximum() > 0 else '无'}")
    t = dlg.tbl
    print(f"  表格:   {t.width()}x{t.height()}  可见行数≈"
          f"{max(1, (t.height() - t.horizontalHeader().height()) // max(1, t.rowHeight(0)))}")
    dlg.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
