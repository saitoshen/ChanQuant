"""实拍：策略研究页侧边栏加宽后，因子表 24 行放得下、6 列不挤。

    python _tools/_shot_sidebar.py
产物：_tools/_shot_sidebar.png（整个窗口）、_tools/_shot_sidebar_only.png（侧栏）
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtCore import Qt                        # noqa: E402
from PySide6.QtWidgets import QApplication            # noqa: E402

from gui.app import STYLE_SHEET, MainWindow           # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))


def main() -> int:
    app = QApplication.instance() or QApplication(sys.argv)
    app.setStyleSheet(STYLE_SHEET)

    win = MainWindow()
    win.setAttribute(Qt.WA_DontShowOnScreen, True)
    win.resize(1440, 900)
    win.show()
    for _ in range(8):
        app.processEvents()

    # 研究页 + 因子策略 + 多因子组合：因子表就在这一屏
    win._switch_page(0)
    win.cb_family.setCurrentIndex(win.cb_family.findData("factor"))
    win.cb_fmode.setCurrentIndex(win.cb_fmode.findData("multi"))
    win._sync_factor_panel()
    for _ in range(12):
        app.processEvents()

    tbl = win.tbl_fmulti
    print("侧栏宽 =", win.sidebar.width(),
          "| 滚动视口 =", win.sidebar.findChild(
              __import__("PySide6.QtWidgets", fromlist=["QScrollArea"]).QScrollArea,
              "SideScroll").viewport().width())
    print("因子表 =", tbl.width(), "x", tbl.height(),
          "| 行数", tbl.rowCount(), "| 行高", tbl.verticalHeader().defaultSectionSize(),
          "| 能露行数 ≈", tbl.viewport().height() // 21)
    print("列宽", [tbl.columnWidth(c) for c in range(6)])
    print("横向滚动条可见 =", tbl.horizontalScrollBar().isVisible(),
          "| 最大 =", tbl.horizontalScrollBar().maximum())

    win.grab().save(os.path.join(HERE, "_shot_sidebar.png"))
    win.sidebar.grab().save(os.path.join(HERE, "_shot_sidebar_only.png"))

    from PySide6.QtWidgets import QScrollArea

    sc = win.sidebar.findChild(QScrollArea, "SideScroll")
    # 滚到「因子表顶部对齐视口顶部」：验证 24 行 + 6 列都在视野里
    bar = sc.verticalScrollBar()
    y = tbl.mapTo(sc.widget(), tbl.rect().topLeft()).y()
    bar.setValue(max(0, y - 40))
    for _ in range(6):
        app.processEvents()
    visible = sc.viewport().height()
    print(f"滚到因子表：y={y} 视口高={visible} 表高={tbl.height()} "
          f"max={bar.maximum()}")
    win.sidebar.grab().save(os.path.join(HERE, "_shot_sidebar_bottom.png"))

    print("saved", os.path.join(HERE, "_shot_sidebar.png"))
    sys.stdout.flush()
    os._exit(0)          # closeEvent 是硬退出，别走它


if __name__ == "__main__":
    raise SystemExit(main())
