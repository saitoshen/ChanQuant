"""Exercise the Qt login queue without any broker, market feed or order API."""
import time
import unittest
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

from PySide6.QtCore import QCoreApplication, QObject, QThread, Signal, Slot

from gui import live
from gui.trade_page import TradePage
from gui.app import MainWindow
from gui.portfolio_page import PortfolioPage


class FakeWorker(live.LiveWorker):
    @Slot()
    def run(self):
        if self.spec.name.startswith("bad"):
            self.failed.emit("simulated failure")
        elif self.spec.name != "pending":
            self.ready.emit("LC_GFEX")


class Page(QObject):
    connect_requested = Signal(object)
    disconnect_requested = Signal()
    start_all_requested = Signal()
    stop_all_requested = Signal()
    _acc_tick = TradePage._acc_tick
    _on_feed_ready = TradePage._on_feed_ready
    _on_all_ready = TradePage._on_all_ready
    _log_batch_result = TradePage._log_batch_result
    _cancel_scheduled_start = TradePage._cancel_scheduled_start
    _start_authorized = TradePage._start_authorized


class Window(QObject):
    _switch_finished = MainWindow._switch_finished
    _on_switch_fetched = MainWindow._on_switch_fetched
    _on_switch_fetch_failed = MainWindow._on_switch_fetch_failed
    _start_all_now = MainWindow._start_all_now
    _finish_switch_prefetch = MainWindow._finish_switch_prefetch
    _on_switch_fetch_timeout = MainWindow._on_switch_fetch_timeout
    _on_scheduled_start_all = MainWindow._on_scheduled_start_all


class ScheduledStart(unittest.TestCase):
    def setUp(self):
        self.app = QCoreApplication.instance() or QCoreApplication([])
        self.worker = patch.object(live, "LiveWorker", FakeWorker)
        self.worker.start()
        self.addCleanup(self.worker.stop)
        p = self.p = Page()
        c = self.c = p.live = live.LiveController()
        p._acc_cfg = dict(enabled=True, start_all_on_login=True, stop_all_on_logout=True)
        p._acc_last, p._acc_ticket, p._acc_targets = "", None, set()
        p._acc_start_all_pending = False
        p._accounts = []
        p._scan_accounts = Mock()
        p._checked_specs = lambda: p._accounts
        p.cb_feed = NS(currentData=lambda: "tq")
        p.on_log = Mock()
        w = self.w = Window()
        w.trade_page, w._closing, w._switch_thread = p, False, None
        w.study_live = NS(live_api=lambda: None)
        self.start = Mock(return_value={"test": [1]})
        w.portfolio_page = NS(_start_all=self.start, _track_scheduled_start=Mock())
        p.connect_requested.connect(lambda req: self.login(req[0]))
        p.disconnect_requested.connect(lambda: c.stop(wait=True))
        p.start_all_requested.connect(w._on_scheduled_start_all)
        c.feed_ready.connect(p._on_feed_ready)
        c.all_ready.connect(p._on_all_ready)
        self.events = []
        c.all_ready.connect(lambda: self.events.append("all"))
        c.feed_ready.connect(lambda: self.events.append("feed"))
        self.threads = []
        original = c._login_step_done
        def step(name):
            self.threads.append(QThread.currentThread() == self.app.thread())
            original(name)
        c._login_step_done = step

    def tearDown(self):
        self.c.stop(wait=True)
        self.app.processEvents()
        self.assertTrue(all(self.threads))

    def login(self, specs):
        self.c.start(specs, "LC", "GFEX", "5m", False)

    def wait(self, condition):
        deadline = time.monotonic() + 4
        while not condition() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(.005)
        self.assertTrue(condition())

    def tick(self, kind="login", session="日盘"):
        due = (kind, session, "2026-12-24 08:40") if kind else None
        with patch("gui.trade_page.acc_due", return_value=due):
            self.p._acc_tick()

    @patch("ttrade.eventlog.emit")
    def test_fast_relogin(self, emit):
        spec = NS(name="single", backend="ctp")
        self.login([spec])
        self.wait(lambda: "all" in self.events)
        self.c.stop_one(spec.name)
        self.login([spec])
        self.assertIn(spec.name, self.c._closing_threads)
        self.assertNotIn(spec.name, self.c._sessions)
        self.wait(lambda: self.events.count("all") == 2)
        self.assertIn(spec.name, self.c.ready_names)
        self.assertIn("请求登出", str(emit.call_args_list))
        self.assertIn("会话线程已退出", str(emit.call_args_list))

    @patch("ttrade.eventlog.emit")
    def test_single_failure_summary(self, emit):
        p = self.p
        p._accounts = [NS(name=f"bad{i}", backend="ctp") for i in range(6)]
        p._batch_names = {"bad0"}
        p._sync_conn_buttons = p._sync_conn_label = p._reload_accounts = p.on_state = Mock()
        p._sig = {}
        self.c.stopped.connect(lambda: TradePage._on_stopped(p))
        self.login(p._accounts[:1])
        self.wait(lambda: "all" in self.events)
        self.assertIn("0/1 户", str(p.on_log.call_args_list))
        self.assertIn("simulated failure", str(emit.call_args_list))

    def test_repeated_batches(self):
        for session, backends in (("日盘", ["ctp", "tq", "rohon"]),
                                  ("夜盘", ["tq"]), ("日盘", ["ctp"])):
            self.events.clear()
            self.start.reset_mock()
            self.p._accounts = [NS(name=b, backend=b) for b in backends]
            self.tick(session=session)
            self.wait(lambda: "all" in self.events)
            self.assertEqual(self.events, (["feed"] if "tq" in backends else []) + ["all"])
            self.p._on_all_ready()
            self.tick(None)
            self.start.assert_called_once()
            self.tick("logout")
            self.assertFalse(self.c.running)

    def test_failure_then_manual_login(self):
        self.p._accounts = [NS(name="bad", backend="ctp")]
        self.tick()
        self.wait(lambda: "all" in self.events)
        self.login([NS(name="good", backend="tq")])
        self.wait(lambda: self.events.count("all") == 2)
        self.start.assert_not_called()

    def test_partial_failure_and_missing_notification(self):
        self.p._accounts = [NS(name="bad", backend="ctp"), NS(name="good", backend="rohon")]
        self.c.all_ready.disconnect(self.p._on_all_ready)
        self.tick()
        self.wait(lambda: "all" in self.events)
        self.start.assert_not_called()
        self.tick(None)
        self.tick(None)
        self.start.assert_called_once()

    def test_cancel_pending_batch(self):
        self.p._accounts = [NS(name="pending", backend="ctp"), NS(name="next", backend="tq")]
        self.tick()
        self.tick("logout")
        self.app.processEvents()
        self.assertFalse(self.c.login_busy)
        self.assertFalse(self.c.running)
        self.start.assert_not_called()

    def test_night_timeout_and_late_completion(self):
        self.p._accounts = [NS(name="night", backend="tq")]
        self.p.start_all_requested.disconnect(self.w._on_scheduled_start_all)
        self.tick(session="夜盘")
        self.wait(lambda: "all" in self.events)
        self.w._switch_ticket = ticket = self.p._acc_ticket
        self.w._switch_prefetch_done = False
        self.w._on_switch_fetch_timeout(ticket)
        self.w._finish_switch_prefetch("late")
        self.start.assert_called_once()
        self.w._switch_prefetch_done = False
        self.tick("logout")
        self.w._finish_switch_prefetch("cancelled")
        self.start.assert_called_once()

    def test_two_nights_preflight(self):
        self.p._accounts = [NS(name="demo", backend="tq")]
        with patch.object(self.c, "live_api", return_value=object()), \
             patch("ttrade.tqstore.switch_symbols", return_value=[("LC", "GFEX")]), \
             patch("ttrade.tqfetch.update_switch", return_value={"added": 0}) as fetch:
            for i in range(2):
                self.tick(session="夜盘")
                self.wait(lambda: self.start.call_count == i + 1 and self.w._switch_thread is None)
                self.tick("logout")
            self.assertEqual(fetch.call_count, 2)

    def test_disabled_link_and_unrelated_session(self):
        self.p._acc_cfg["start_all_on_login"] = False
        self.p._accounts = [NS(name="manual", backend="tq")]
        self.tick()
        self.wait(lambda: "all" in self.events)
        self.p._acc_cfg["start_all_on_login"] = True
        self.p._accounts = [NS(name="bad", backend="ctp")]
        self.tick()
        self.wait(lambda: self.events.count("all") == 2)
        self.start.assert_not_called()

    def test_snapshot_counts_parent_once(self):
        page = NS(_snaps={}, _slot_multi={}, _slot_view={}, _render_ts=time.monotonic(),
                  RENDER_GAP=100)
        timers = []
        with patch("ttrade.eventlog.emit") as log, \
             patch("gui.portfolio_page.QTimer.singleShot", side_effect=lambda _, f: timers.append(f)):
            PortfolioPage._track_scheduled_start(page, {"demo": [NS(sid="a"), NS(sid="b")]})
            slots = [dict(sid="a#LC", running=True), dict(sid="a#SI", running=True),
                     dict(sid="b", running=False), dict(sid="other", running=True)]
            PortfolioPage._on_snapshot(page, "demo", {"slots": slots})
            timers[0]()
            self.assertIn("1/2", log.call_args.args[1])
            slots[2]["running"] = True
            PortfolioPage._on_snapshot(page, "demo", {"slots": slots})
            timers[1]()
            self.assertIn("2/2", log.call_args.args[1])
