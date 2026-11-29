"""验收账户定时 → 策略整批启停（2026-11-24）。

不连柜台、不启真界面：直接把 TradePage 的信号接出来，打两个到点事件，
看登录是不是「连上之后才启动」、登出是不是「先停策略再断账户」。
"""
import sys
from unittest.mock import patch

sys.path.insert(0, r"D:/ChanQuant-Dev")

from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication

from gui import trade_page as TP

app = QApplication.instance() or QApplication([])

cfg = dict(TP.ACC_DEFAULTS)
cfg.update(enabled=True, start_all_on_login=True, stop_all_on_logout=True)

dlg = TP.AccountTimerDialog(cfg)
got = dlg.result_cfg()
print("对话框配置:", got)
assert got["start_all_on_login"] is True
assert got["stop_all_on_logout"] is True


class _Feed:
    def currentData(self):
        return ""


class _Live(QObject):
    state = Signal(object)
    failed = Signal(str)
    log = Signal(str)
    started = Signal(str)
    stopped = Signal()
    order_sent = Signal(str)
    quote_got = Signal(object)
    sessions = Signal(object)

    running = True
    running_names = {"A_SHFE"}

    @staticmethod
    def is_running(_name):
        return False


live = _Live()
page = TP.TradePage(live)
page._acc_cfg = cfg
page._acc_last = ""
page._acc_start_all_pending = False
_Spec = type("_Spec", (), {"name": "A_SHFE"})
page._checked_specs = lambda: [_Spec()]
page.on_log = lambda msg: print("  日志:", msg)

events = []
page.connect_requested.connect(lambda x: events.append("connect"))
page.disconnect_requested.connect(lambda: events.append("disconnect"))
page.start_all_requested.connect(lambda: events.append("start_all"))
page.stop_all_requested.connect(lambda: events.append("stop_all"))

with patch.object(TP, "acc_due", return_value=("login", "日盘", "2026-11-24 08:55")):
    page._acc_tick()
print("登录到点:", events, "pending", page._acc_start_all_pending)
assert events == ["connect"]
assert page._acc_start_all_pending is True
page._on_started("A_SHFE")
assert events == ["connect", "start_all"]
assert page._acc_start_all_pending is False

events.clear()
with patch.object(TP, "acc_due", return_value=("logout", "日盘", "2026-11-24 15:20")):
    page._acc_tick()
print("登出到点:", events, "pending", page._acc_start_all_pending)
assert events == ["stop_all", "disconnect"], "必须先停策略再断账户"
assert page._acc_start_all_pending is False

print("✅ 账户定时联动策略启停通过")
