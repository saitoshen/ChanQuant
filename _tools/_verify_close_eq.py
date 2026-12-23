"""核对：账户表列 + 昨收盘权益 / 当日盈亏 公式（三档：正常 / 全今仓 / 缺数据）。"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtWidgets import QApplication

from gui.app import STYLE_SHEET
from gui.live import LiveController
from gui.trade_page import TradePage
from ttrade import closeeq

# 离线验证：别把测试桩写进真实用户目录
closeeq.close_equity = lambda *a, **k: (0.0, "", False)
closeeq.save = lambda *a, **k: None

app = QApplication(sys.argv)
app.setStyleSheet(STYLE_SHEET)
page = TradePage(LiveController())
print("表头：", [page.tbl_accts.horizontalHeaderItem(i).text()
                for i in range(page.tbl_accts.columnCount())])

# 昨日收盘价固定成 3028（RB 早于 12-09 的真实值），避免测到日线文件
page._prev_close_px = lambda *a: 3028.0

CASES = {
    "① 昨多120/今多20、昨结算3000": (
        {"balance": 1_000_000.0, "counter_today_pnl": 5_000.0,
         "pre_balance_equity": 995_000.0},
        [{"symbol": "SHFE.rb2601", "pos_long": 120, "pos_short": 0,
          "pos_long_today": 20, "pos_short_today": 0,
          "prev_settle": 3000.0, "mult": 10.0}]),
    "② 全今仓（没有昨仓，不该补价差）": (
        {"balance": 1_000_000.0, "counter_today_pnl": 5_000.0,
         "pre_balance_equity": 995_000.0},
        [{"symbol": "SHFE.rb2601", "pos_long": 20, "pos_short": 0,
          "pos_long_today": 20, "pos_short_today": 0,
          "prev_settle": 3000.0, "mult": 10.0}]),
    "③ 缺昨结算 ⇒ 整户退回柜台昨结算": (
        {"balance": 1_000_000.0, "counter_today_pnl": 5_000.0,
         "pre_balance_equity": 995_000.0},
        [{"symbol": "SHFE.rb2601", "pos_long": 120, "pos_short": 0,
          "pos_long_today": 20, "pos_short_today": 0,
          "prev_settle": 0.0, "mult": 10.0}]),
    "⑤ 柜台不给今日盈亏 ⇒ 退回昨结算": (
        {"balance": 1_000_000.0, "counter_today_pnl": None,
         "pre_balance_equity": 995_000.0}, []),
    "④ 连柜台昨结算都没有 ⇒ 画「—」": (
        {"balance": 0.0, "counter_today_pnl": None,
         "pre_balance_equity": 0.0}, []),
}

for title, (acc, pos) in CASES.items():
    row = dict(acc, name="A")
    # 每个场景独立：清掉日级定格缓存，否则后一档会沿用前一档的基准
    page._close_eq_cache.clear()
    page._prev_settle_cache.clear()
    page._close_eq([row], {"A": {"positions": pos}})
    base = row.get("close_equity") or 0.0
    day = row.get("day_profit")
    print(f"\n{title}")
    print(f"   昨收盘权益 = {base:,.2f}   来源 = {row.get('close_src')}   "
          f"价差补偿 = {(row.get('close_adj') or 0):+,.2f}")
    print(f"   当日盈亏   = {'—' if day is None else f'{day:+,.2f}'}")
