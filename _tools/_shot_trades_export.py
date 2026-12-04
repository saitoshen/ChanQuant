# -*- coding: utf-8 -*-
"""实拍交易记录页：确认「导出 CSV」按钮没把上面那行提示挤断。

用户 2026-12-04 要求加导出。按钮贴在提示行右侧 —— 提示是 `setWordWrap(True)`
的 QLabel，塞进 QHBoxLayout 之后宽度被按钮吃掉一块，得实拍看它在窄窗口下还剩
几行、有没有把表格挤下去。

    python _tools/_shot_trades_export.py

禁 offscreen（那套字体没有中文字形，整屏方块，看不出截断）。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.pop("QT_QPA_PLATFORM", None)

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtGui import QFont  # noqa: E402
from PySide6.QtWidgets import QApplication, QTableWidgetItem  # noqa: E402

from gui.app import STYLE_SHEET  # noqa: E402
from gui.result_view import ResultView  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))

ROWS = [
    # 单策略报告的列：# 方向 开仓 开仓价 平仓 平仓价 手数 收益 成本 累计盈亏
    #                   持仓K线 备注（**没有「策略」那列**，组合报告才有）
    ["1", "买入开多", "2026-10-22 09:00", "3,150", "2026-11-05 14:00", "3,280",
     "5", "+3,200", "80", "+3,120", "42",
     "进场：突破 20 日高 ｜ 出场：跌回 MA10"],
    ["2", "卖出开空", "2026-10-28 21:00", "7,120", "2026-11-03 10:00", "7,050",
     "3", "+2,100", "60", "+2,040", "18", "进场：跌破前低 ｜ 出场：止损"],
]


def main() -> int:
    app = QApplication.instance() or QApplication([])
    app.setStyleSheet(STYLE_SHEET)
    app.setFont(QFont("Microsoft YaHei", 9))

    for width, height in ((1180, 640), (860, 560)):
        view = ResultView("single")
        page = view._build_trades_page()
        page.setAttribute(Qt.WA_DontShowOnScreen, True)
        view.lbl_trades.setText(
            "共 2 笔（已平 2 笔，持仓中 0 笔） · 盈利 2 笔 / 亏损 0 笔"
            " · 平均盈利 +2.15% / 平均亏损 +0.00% · 累计盈亏 +5,160 元"
            " · 成本合计 140 元（双边计，含持仓中那笔的浮动）")
        tbl = view.tbl_trades
        tbl.setRowCount(len(ROWS))
        for r, row in enumerate(ROWS):
            for c, v in enumerate(row):
                if c < tbl.columnCount():
                    tbl.setItem(r, c, QTableWidgetItem(v))
        page.resize(width, height)
        page.show()
        app.processEvents()

        out = os.path.join(HERE, f"_shot_trades_exp_{width}.png")
        page.grab().save(out)
        print(f"[{width}x{height}] {out}")
        print(f"  lbl_trades: {view.lbl_trades.width()}x{view.lbl_trades.height()} "
              f"sizeHint={view.lbl_trades.sizeHint().width()}x{view.lbl_trades.sizeHint().height()}")
        btn = view.btn_trades_csv
        print(f"  btn: {btn.width()}x{btn.height()} 文本={btn.text()!r} "
              f"右边距={page.width() - btn.mapTo(page, btn.rect().bottomRight()).x()}")
        print(f"  tbl: y={tbl.y()} h={tbl.height()}")
        need = view.lbl_trades.fontMetrics().height()
        if view.lbl_trades.height() < need:
            print(f"  ⚠ 提示行高度 {view.lbl_trades.height()} < 一行字高 {need} ⇒ 被截断")
        if btn.width() < btn.sizeHint().width():
            print("  ⚠ 按钮被压窄了")
        page.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
