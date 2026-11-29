# -*- coding: utf-8 -*-
"""实拍交易页账户卡，确认新增的「导入 / 导出」按钮完整显示、不挤掉页签。

    python _tools/_shot_trade_accounts.py

禁 offscreen（中文字形缺失），QSS 自己挂（正常由 gui.app.main() 挂）。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.pop("QT_QPA_PLATFORM", None)

from PySide6.QtCore import Qt, QObject, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QApplication, QLabel, QPushButton, QWidget

from gui.app import STYLE_SHEET
from gui.trade_page import TradePage
from ttrade import tqlive

HERE = os.path.dirname(os.path.abspath(__file__))


class _FakeLive(QObject):
    state = Signal(object)
    failed = Signal(str)
    log = Signal(str)
    started = Signal(str)
    stopped = Signal(str)
    sessions = Signal(object)
    order_sent = Signal(object)
    quote_got = Signal(object)

    def is_running(self, name):
        return False

    @property
    def running_names(self):
        return []


def main() -> int:
    app = QApplication.instance() or QApplication([])
    app.setStyleSheet(STYLE_SHEET)
    app.setFont(QFont("Microsoft YaHei", 9))

    # 不读真实 accounts.json / account_timer.json
    td = os.path.join(HERE, "_shot_tmp")
    os.makedirs(td, exist_ok=True)
    old_acc = tqlive.accounts_path
    import gui.trade_page as TP
    old_timer = TP.acc_timer_path
    tqlive.accounts_path = lambda: os.path.join(td, "accounts.json")
    TP.acc_timer_path = lambda: os.path.join(td, "account_timer.json")
    try:
        tqlive.save_accounts([
            tqlive.AccountSpec(name="快期模拟", kind="kq", user="demo"),
            tqlive.AccountSpec(name="SimNow", kind="ctp", account_id="123456"),
        ])
        for width in (1280, 1100):
            page = TradePage(_FakeLive())
            page.setAttribute(Qt.WA_DontShowOnScreen, True)
            page.resize(width, 900)
            page.show()
            app.processEvents()

            for title, slug in (("账户", "accounts"), ("报价", "quotes")):
                card = None
                for c in page.findChildren(QWidget):
                    if c.objectName() != "Card":
                        continue
                    if any(isinstance(x, QLabel) and x.text() == title
                           for x in c.findChildren(QLabel)):
                        card = c
                        break
                if card is None:
                    raise RuntimeError(f"找不到{title}卡")

                out = os.path.join(HERE, f"_shot_trade_{slug}_{width}.png")
                card.grab().save(out)
                print(f"[{width}px] {title}卡 {card.width()} x {card.height()} → {out}")
                for b in card.findChildren(QPushButton):
                    g = b.geometry()
                    print(f"  {b.text():<8} x={g.x():>4} w={g.width():>3} "
                          f"min={b.minimumSizeHint().width():>3} tip={b.toolTip()}")
            page.close()
    finally:
        tqlive.accounts_path = old_acc
        TP.acc_timer_path = old_timer
    return 0


if __name__ == "__main__":
    sys.exit(main())
