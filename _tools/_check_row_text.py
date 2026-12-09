"""打印账户表每行的「最新权益 / 昨收盘权益 / 当日盈亏」实际文本（走真实取数）。"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtWidgets import QApplication

from gui.app import STYLE_SHEET
from gui.live import LiveController, _Session
from gui.trade_page import TradePage
from ttrade.tqlive import AccountSpec, LiveState

app = QApplication(sys.argv)
app.setStyleSheet(STYLE_SHEET)
page = TradePage(LiveController())
NAME = "天勤18051802657"
page._accounts = [AccountSpec(name=NAME, kind="kq", user="18051802657",
                              password="x", account_id="18051802657")]
page._checked = {NAME}
page._reload_accounts()

acc = {"name": NAME, "platform": "快期模拟（天勤账户自带）",
       "account_id": "18051802657", "balance": 1_007_253.89,
       "pre_balance_equity": 999_465.56, "counter_today_pnl": 7_788.33,
       "net_leverage": 0.29, "gross_leverage": 0.42, "available": 716_711.69,
       "turnover": 0.0, "margin": 290_542.20, "commission": 0.0,
       "positions": 1, "orders": 0}
pos = {"symbol": "SHFE.ag2702", "pos": 100, "pos_long": 120, "pos_short": 20,
       "pos_long_today": 20, "pos_short_today": 0, "open_price_long": 10400.0,
       "open_price_short": 10400.0, "float_profit": 28800.0,
       "float_profit_long": 28800.0, "float_profit_short": 0.0,
       "position_profit": 5600.0, "margin": 290_542.20, "last_price": 0.0,
       "prev_settle": 10264.0, "mult": 15.0, "variety": "AG"}
st = LiveState(connected=True, accounts=[acc],
               by_account={NAME: {"spec": {}, "account": acc,
                                  "positions": [pos],
                                  "orders": [], "trades": []}})
s = _Session(NAME, None, "tq")
s.ready = True
s.state = st
page.live._sessions[NAME] = s
page.on_state(st, force=True)

t = page.tbl_accts
print("表头:", [t.horizontalHeaderItem(c).text() for c in range(t.columnCount())])
row = [i for i in range(t.rowCount()) if t.item(i, 0) and t.item(i, 0).text() == NAME][0]
for c in range(t.columnCount()):
    it = t.item(row, c)
    print(f"  {t.horizontalHeaderItem(c).text():8s} = {it.text() if it else ''}")
print()
print("tooltip:", t.item(row, 5).toolTip() if t.item(row, 5) else "")
sys.stdout.flush()
os._exit(0)
