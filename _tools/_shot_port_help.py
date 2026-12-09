"""实拍：组合页底部那十几行说明收成按钮了没、日内额度挪到追单栏了没。

    python _tools/_shot_port_help.py
产物：_tools/_shot_port_help.png（整页）、_tools/_shot_port_help_popup.png（弹窗）
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtCore import Qt, QTimer                 # noqa: E402
from PySide6.QtWidgets import QApplication            # noqa: E402

from gui.app import PAGE_PORT, STYLE_SHEET, MainWindow  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))


def pump(app, n: int = 12) -> None:
    for _ in range(n):
        app.processEvents()


def main() -> int:
    app = QApplication.instance() or QApplication(sys.argv)
    app.setStyleSheet(STYLE_SHEET)

    win = MainWindow()
    win.setAttribute(Qt.WA_DontShowOnScreen, True)
    win.resize(1440, 900)
    win.show()
    pump(app, 10)

    win._switch_page(PAGE_PORT)
    pump(app, 20)

    pg = win.portfolio_page
    btn = pg.btn_help
    lim = pg.btn_limit
    print("说明按钮：文字 =", btn.text())
    print("          几何 =", btn.geometry().getRect(),
          "| 可见", btn.isVisible(), "| 父 =", type(btn.parent()).__name__)
    print("          与策略表垂直距离 =",
          btn.mapTo(pg, btn.rect().topLeft()).y()
          - pg.tbl_strat.mapTo(pg, pg.tbl_strat.rect().bottomLeft()).y(), "px")
    print("日内额度：几何 =", lim.geometry().getRect(),
          "| 可见", lim.isVisible())
    print("          在追单栏里 =", lim.parent() is pg.chk_market.parent(),
          "| 紧跟在「最后一次用市价」右边 =",
          lim.mapTo(pg, lim.rect().topLeft()).x()
          > pg.chk_market.mapTo(pg, pg.chk_market.rect().topRight()).x())
    print("          文字 =", lim.text()[:40])

    win.grab().save(os.path.join(HERE, "_shot_port_help.png"))

    # 没启动策略时 `_refresh_limits` 会把它藏起来（没数据不占位）。造一份假的
    # 快照文案，专门拍「有额度时它落在哪」。
    lim.setText("日内额度 SHFE 报单 12/1000")
    lim.setStyleSheet("background: #2563eb; color: #ffffff; font-size: 11px;")
    lim.setVisible(True)
    pump(app, 8)
    print("   [造假数据后] 几何 =", lim.geometry().getRect(),
          "| chk_market 右边缘 =",
          pg.chk_market.mapTo(pg, pg.chk_market.rect().topRight()).x(),
          "| limit 左边缘 =", lim.mapTo(pg, lim.rect().topLeft()).x())
    win.grab().save(os.path.join(HERE, "_shot_port_help2.png"))

    # 弹窗：`_show_help` 是 `exec()` 阻塞的，用 0ms 定时器先拍再关
    def _shot_dialog() -> None:
        from PySide6.QtWidgets import QDialog

        for w in app.topLevelWidgets():
            if isinstance(w, QDialog) and w.isVisible():
                w.grab().save(os.path.join(HERE, "_shot_port_help_popup.png"))
                print("弹窗尺寸 =", w.size().toTuple())
                w.accept()
                return
        print("!! 没抓到弹窗")

    QTimer.singleShot(600, _shot_dialog)
    btn.click()

    sys.stdout.flush()
    os._exit(0)


if __name__ == "__main__":
    sys.exit(main())
