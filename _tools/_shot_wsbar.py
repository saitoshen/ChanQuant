# -*- coding: utf-8 -*-
"""实拍组合页顶部栏，确认 5 个按钮（启动/停止 全部/工作区 + 账户）不挤掉。

    python _tools/_shot_wsbar.py

禁 offscreen（中文字形缺失），QSS 自己挂（正常由 gui.app.main() 挂），
不读真实 portfolio/accounts（redirect 到临时目录）。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.pop("QT_QPA_PLATFORM", None)

from PySide6.QtCore import Qt, QObject
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QApplication, QLabel, QPushButton, QWidget

from gui.app import STYLE_SHEET
from gui import portfolio_page as PP
from ttrade import strategy_store as SStore
from ttrade import workspace_store as WS
from ttrade import tqlive

HERE = os.path.dirname(os.path.abspath(__file__))


class _FakeCtl(QObject):
    snapshot = object()
    log = object()
    failed = object()
    stopped = object()

    def keys(self):
        return []


def main() -> int:
    app = QApplication.instance() or QApplication([])
    app.setStyleSheet(STYLE_SHEET)
    app.setFont(QFont("Microsoft YaHei", 9))

    td = os.path.join(HERE, "_shot_tmp")
    os.makedirs(td, exist_ok=True)
    old_acc = tqlive.accounts_path
    SStore.set_store_dir(td, seed=True)
    tqlive.accounts_path = lambda: os.path.join(td, "accounts.json")
    try:
        # 造两条策略让 cb_acct 有内容，不需要真行情
        for width in (1280, 1100):
            page = PP.PortfolioPage()
            page.setAttribute(Qt.WA_DontShowOnScreen, True)
            page.resize(width, 900)
            page.show()
            app.processEvents()

            card = page.findChild(QWidget, "Card")
            # 顶部卡是第一个 Card：含「默认账户」标签
            for c in page.findChildren(QWidget):
                if c.objectName() != "Card":
                    continue
                if any(isinstance(x, QLabel) and x.text() == "默认账户"
                       for x in c.findChildren(QLabel)):
                    card = c
                    break
            if card is None:
                raise RuntimeError("找不到顶部卡")

            out = os.path.join(HERE, f"_shot_wsbar_{width}.png")
            card.grab().save(out)
            print(f"[{width}px] 顶部卡 {card.width()} x {card.height()} → {out}")
            for b in card.findChildren(QPushButton):
                g = b.geometry()
                hint = b.minimumSizeHint().width()
                print(f"  {b.text():<8} x={g.x():>4} w={g.width():>3} "
                      f"min={hint:>3} {'✗ 被压缩' if g.width() < hint else ''}")
            page.close()
    finally:
        tqlive.accounts_path = old_acc
    return 0


if __name__ == "__main__":
    sys.exit(main())
