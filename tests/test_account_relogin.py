"""Disconnect and reconnect without a broker or real account."""
import unittest
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

from ttrade import ctp_client as c
from ttrade.ctp_live import CtpHub
from gui.live import HubSet


class ChannelBinding(unittest.TestCase):
    def test_proxy_repair_is_local(self):
        for name in ("CThostFtdcMdApi", "CThostFtdcTraderApi"):
            standard = type(name, (), {"channel": "ctp"})
            rohon = type(name, (), {"channel": "rohon"})
            proxy = rohon()
            pointer = proxy.this = object()
            with patch("ttrade.eventlog.emit") as log:
                self.assertIs(c._bind_api_proxy(proxy, standard), proxy)
                self.assertIs(proxy.this, pointer)
                self.assertIs(type(proxy), standard)
                self.assertEqual(rohon().channel, "rohon")
                self.assertIs(c._bind_api_proxy(proxy, standard), proxy)
                log.assert_called_once()

    @unittest.skipUnless(sys.platform == "win32", "融航 DLL 仅适用于 Windows")
    def test_native_mixed_reopen(self):
        from ttrade import ctp_channel
        for kind in ("ctp", "rohon"):
            ok, reason = ctp_channel.available(kind)
            if not ok:
                self.skipTest(reason)
        # 各装载顺序独立进程。空 SPI，不提交账户信息，只连本机监听端口。
        code = """
import socket, sys, tempfile
from ttrade import ctp_client as c
class TD(c.TraderClient):
    def _make_spi(self):
        return self._td.CThostFtdcTraderSpi()
class MD(c.MdClient):
    def _make_spi(self):
        return self._md.CThostFtdcMdSpi()
with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp, socket.socket() as server:
    c._flow_dir = lambda: temp
    server.bind(("127.0.0.1", 0))
    server.listen()
    server.settimeout(4)
    url = "tcp://127.0.0.1:" + str(server.getsockname()[1])
    for cycle in range(2):
        pool = []
        try:
            for kind in sys.argv[1:]:
                cfg = c.CtpConfig(channel=kind, td_front=url, md_front=url)
                for client in (TD(cfg), MD(cfg)):
                    client.start()
                    want = (client._td.CThostFtdcTraderApi if isinstance(client, TD)
                            else client._md.CThostFtdcMdApi)
                    if type(client.api) is not want:
                        raise AssertionError((cycle, kind, type(client.api), want))
                    pool.append((client, server.accept()[0]))
        finally:
            for client, conn in reversed(pool):
                client.stop()
                conn.close()
"""
        for order in (("ctp", "rohon"), ("rohon", "ctp")):
            with self.subTest(order=order):
                run = subprocess.run([sys.executable, "-c", code, *order],
                                     cwd=Path(__file__).resolve().parents[1],
                                     env=dict(os.environ, CHANQUANT_NO_EVENTLOG="1"),
                                     capture_output=True, timeout=60)
                self.assertEqual(run.returncode, 0, run.stderr[-1500:])


class SessionFiles(unittest.TestCase):
    def test_disconnect_log(self):
        from gui.live import _account_log
        from ttrade import eventlog
        with TemporaryDirectory() as tmp, patch.object(eventlog, "log_dir", return_value=tmp), \
                patch.object(eventlog, "muted", return_value=False):
            _account_log("sample", "请求登出并断开连接")
            self.assertIn("账户「sample」请求登出并断开连接",
                          Path(eventlog.log_path("system")).read_text("utf8"))

    def test_flow_paths(self):
        with TemporaryDirectory() as tmp, patch.object(c, "_flow_dir", return_value=tmp):
            paths = [c._new_flow_dir(k) for k in ("td", "md", "td")]
            self.assertEqual(len(set(paths)), 3)
            for path in paths:
                self.assertTrue(os.path.isdir(path))
                self.assertEqual(Path(path + "DialogRsp.con").parent, Path(path))


class AccountRelogin(unittest.TestCase):
    def setUp(self):
        events = patch("ttrade.eventlog.emit")
        self.emit = events.start()
        self.addCleanup(events.stop)
        self.cfg = c.CtpConfig(name="sample", td_front="local", md_front="",
                               user_id="test", password="dummy")
        self.hub = CtpHub([self.cfg])
        self.hub.check_deps = Mock()
        self.hub.make_config = lambda spec: spec
        self.hub.login_wait_sec = lambda: 0
        self.first, self.second = self.client(False), self.client(True)
        self.hub.make_trader = Mock(side_effect=[self.first, self.second])

    def client(self, success):
        t = c.TraderClient(self.cfg)
        t.start = Mock()
        t.stop = Mock()
        t.wait_ready = Mock(return_value=success)
        t.query_positions = Mock()
        return t

    def test_release_on_init_error(self):
        t = c.TraderClient(self.cfg)
        t._md_api = object()
        t._td_api = Mock()
        t._make_spi = Mock(return_value=None)
        api = t._td_api.CThostFtdcTraderApi.CreateFtdcTraderApi.return_value
        api.Init.side_effect = RuntimeError("init failed")
        self.hub.make_trader = Mock(return_value=t)
        with patch.object(c, "_new_flow_dir", return_value="dummy"), self.assertRaisesRegex(
                RuntimeError, "init failed"):
            self.hub.start_account(lambda: False)
        api.Release.assert_called_once()
        self.assertIsNone(t.api)

    def test_retry_only_before_front(self):
        self.second.start.side_effect = lambda: self.first.stop.assert_called_once()
        self.hub.start_account(lambda: False)
        self.assertIs(self.hub.trader, self.second)
        self.second.query_positions.assert_called_once()

    def test_failed_twice(self):
        self.second.wait_ready.return_value = False
        with self.assertRaisesRegex(c.CtpError, "前置=✗"):
            self.hub.start_account(lambda: False)
        self.second.stop.assert_called_once()
        self.assertEqual(self.hub.make_trader.call_count, 2)

    def test_no_retry_after_front_disconnect(self):
        self.first.front_seen = True
        with self.assertRaises(c.CtpError):
            self.hub.start_account(lambda: False)
        self.second.start.assert_not_called()

    def test_no_retry_on_auth_error(self):
        self.first.last_error = "认证失败"
        with self.assertRaisesRegex(c.CtpError, "认证失败"):
            self.hub.start_account(lambda: False)
        self.second.start.assert_not_called()

    def test_cancel(self):
        with self.assertRaisesRegex(c.CtpError, "取消"):
            self.hub.start_account(lambda: self.first.start.called)
        self.first.stop.assert_called_once()
        self.second.start.assert_not_called()

    def test_shared_then_final_disconnect(self):
        t = self.hub.trader = c.TraderClient(self.cfg)
        t._td_api = NS(CThostFtdcUserLogoutField=NS, CThostFtdcTraderSpi=object)
        t._md_api = object()
        t.logged_in.set()
        t.settled.set()
        api = t.api = Mock()
        spi = t._make_spi()
        def ack(req, seq):
            self.assertFalse(t.settled.is_set())
            spi.OnRspUserLogout(req, None, seq, True)
            return 0
        api.ReqUserLogout.side_effect = ack
        for last in (False, True):
            hs = HubSet({"ctp": self.hub}, feed="ctp")
            hs.account_name = self.cfg.name
            with patch("gui.live.hubreg.release", return_value=last):
                hs.close()
            self.assertEqual(api.Release.call_count, int(last))
            self.assertEqual(api.ReqUserLogout.call_count, int(last))
        self.assertIn("共享连接仍保留", str(self.emit.call_args_list))
        self.assertIn("柜台已确认", str(self.emit.call_args_list))
