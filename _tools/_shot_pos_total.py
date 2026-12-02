"""拍一张「持仓框 + 合计行」的实图，验排版（不进自检）。

用法：python _tools/_shot_pos_total.py
产物：_tools/_shot_pos_total.png
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget

from gui.app import STYLE_SHEET
from gui.trade_page import TradePage

ROWS = [
    dict(account="快期模拟", symbol="MA701", pos=4, pos_long=4, pos_short=0,
         pos_long_today=4, pos_short_today=0, open_price_long=3340.0,
         open_price_short=0.0, float_profit=640.0, position_profit=640.0,
         margin=9203.60),
    dict(account="快期模拟", symbol="PK703", pos=-7, pos_long=0, pos_short=7,
         pos_long_today=0, pos_short_today=0, open_price_long=0.0,
         open_price_short=7598.0, float_profit=910.0, position_profit=-280.0,
         margin=18556.30),
    dict(account="快期模拟", symbol="lc2701", pos=1, pos_long=1, pos_short=0,
         pos_long_today=1, pos_short_today=0, open_price_long=85980.0,
         open_price_short=float("nan"), float_profit=-20.0,
         position_profit=-20.0, margin=12624.00),
    dict(account="快期模拟", symbol="nr2701", pos=-2, pos_long=0, pos_short=2,
         pos_long_today=0, pos_short_today=0, open_price_long=float("nan"),
         open_price_short=16463.33, float_profit=-3333.33,
         position_profit=-3603.0, margin=29241.00),
    dict(account="快期模拟", symbol="p2701", pos=-2, pos_long=0, pos_short=2,
         pos_long_today=0, pos_short_today=0, open_price_long=float("nan"),
         open_price_short=8479.0, float_profit=1080.0, position_profit=float("nan"),
         margin=13428.80),
    dict(account="快期模拟", symbol="pb2701", pos=9, pos_long=9, pos_short=0,
         pos_long_today=0, pos_short_today=0, open_price_long=15396.54,
         open_price_short=float("nan"), float_profit=830.77,
         position_profit=830.77, margin=76155.75),
]


class _Live:
    """TradePage 只往外接信号、不往里推 —— 拿真的 `LiveController`（纯 QObject，
    构造不发任何网络请求），但**不 start**，所以一张单都不会发。"""

    def __new__(cls):
        from gui.live import LiveController
        return LiveController()


def main() -> int:
    app = QApplication.instance() or QApplication(sys.argv)
    app.setStyleSheet(STYLE_SHEET)
    page = TradePage(_Live())
    page.setAttribute(Qt.WA_DontShowOnScreen, True)
    page.resize(1100, 900)
    page._fill_positions(ROWS)
    page.show()
    app.processEvents()
    out = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                       "_shot_pos_total.png")
    page.grab().save(out)
    print("saved", out, "rows =", page.tbl_pos.rowCount())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
