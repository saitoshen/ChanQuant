"""实拍：走真实取数路径（本地合约日线 → 天勤补），带超时兜底。"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from gui.app import STYLE_SHEET
from gui.live import LiveController, _Session
from gui.trade_page import TradePage
from ttrade.tqlive import AccountSpec, LiveState

app = QApplication(sys.argv)
app.setStyleSheet(STYLE_SHEET)
page = TradePage(LiveController())
page._accounts = [AccountSpec(name="天勤18051802657", kind="kq",
                              user="18051802657", password="x",
                              account_id="18051802657")]
page._checked = {"天勤18051802657"}
page._reload_accounts()

acc = {"name": "天勤18051802657", "platform": "快期模拟（天勤账户自带）",
       "account_id": "18051802657", "balance": 1_007_253.89,
       "pre_balance_equity": 999_465.56, "counter_today_pnl": 7_788.33,
       "net_leverage": 0.29, "gross_leverage": 0.42, "available": 716_711.69,
       "turnover": 0.0, "margin": 290_542.20, "commission": 0.0,
       "positions": 1, "orders": 0}
# 持仓：ag2702 昨多 120 / 今多 20，昨结算 10000，乘数 15（真实值）
pos = {"symbol": "SHFE.ag2702", "pos": 100, "pos_long": 120, "pos_short": 20,
       "pos_long_today": 20, "pos_short_today": 0, "open_price_long": 10400.0,
       "open_price_short": 10400.0, "float_profit": 28800.0,
       "float_profit_long": 28800.0, "float_profit_short": 0.0,
       "position_profit": 5600.0, "margin": 290_542.20, "last_price": 0.0,
       "prev_settle": 10000.0, "mult": 15.0, "variety": "AG"}
st = LiveState(connected=True, accounts=[acc],
               by_account={"天勤18051802657": {"spec": {}, "account": acc,
                                              "positions": [pos],
                                              "orders": [], "trades": []}})
s = _Session("天勤18051802657", None, "tq")
s.ready = True
s.state = st
page.live._sessions["天勤18051802657"] = s
page.on_state(st, force=True)
page._sync_conn_buttons()
page._sync_conn_label()
page.resize(1700, 300)
page.setAttribute(Qt.WA_DontShowOnScreen, True)
page.show()
app.processEvents()
print("昨收档位:", acc.get("close_px_src"), "| 补偿:", acc.get("close_adj"),
      "| 昨收盘权益:", round(acc.get("close_equity") or 0, 2),
      "| 当日盈亏:", round(acc.get("day_profit") or 0, 2))
page.tbl_accts.selectRow(0)
# 表格只有 150px 高：把窗口裁到账户表那一块再拍，别让下面的卡片把行挤没
page.tbl_accts.setMinimumHeight(120)
page.tbl_accts.setMaximumHeight(400)
for i in range(page.tbl_accts.columnCount()):
    page.tbl_accts.resizeColumnToContents(i)
page.tbl_accts.grab().save(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "_shot_close_eq2.png"))
print("saved")
sys.stdout.flush()
os._exit(0)
