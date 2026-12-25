"""Offline replay of scheduling and account-thread handoff. No market or trading SDK."""
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pandas as pd

from ttrade import live_compute as lc
from ttrade.strategy_runner import PortfolioRunner, SlotState
from ttrade.strategy_store import StrategyConfig


def bars(n=500):
    x = np.random.default_rng(33).normal(size=n).cumsum() + 100
    return pd.DataFrame(dict(open=x-.2, high=x+1, low=x-1, close=x,
                             volume=np.arange(n, dtype=float)+100),
                        index=pd.date_range("2024-01-02", periods=n, freq="5min"))


class Replay(PortfolioRunner):
    def __init__(self, parallel=True):
        self._parallel = parallel
        self._profile_enabled = False
        self.feed = SimpleNamespace(generation=1)
        self.api = object()
        self._slots, self._klines, self._quotes, self._cross, self._child_of = {}, {}, {}, {}, {}
        self._jobs, self._history, self._history_tried = {}, {}, set()
        self._qfq_base, self._qfq_stamp = {}, 1
        self._align_slot = SimpleNamespace(pending=[])
        self.owner = threading.get_ident()
        self.applied = []
        self.source = bars()
        self.n = 400
        self._log = lambda msg: None
        self._refresh_db_stamp = self._reanchor = lambda: None
        self._ensure_live_data = self._check_owner
        self._open_now = lambda cfg: True
        self._with_aux = lambda st, df: df
        self._period_extra = lambda st, fc: {}
        self._lots = lambda *args: 3
        self._mark_price = lambda *args: 100
        self._theo_lots_qty = lambda st: st.signal * 3
        self._note_target = self._note_target_trade = self._note_theo_entry = lambda *args: None
        self._note_frame_trade = self._note_dropped = self._sync_theo_entry = lambda *args: None
        self._intrabar_tick = self._chase = self._subscribe = self._check_owner

    def add_test(self, name, family="factor", mode="multi", based=True):
        cfg = StrategyConfig(sid=name, name=name, symbol=name, exchange="DCE",
                             period="5m", family=family, rule_key="donchian", note="short",
                             factor_mode=mode, factor_keys=["mom_20", "mom_60", "rev_5"],
                             factor_cfg=dict(orient="long_high", window_unit="bar", window=60))
        st = self._slots[name] = SlotState(cfg=cfg, running=True, based=based)
        key = self._skey(cfg)
        self._klines[key] = pd.DataFrame(dict(datetime=[1, 2], close=[10., 11.]))
        self._qfq_base[key] = self.source
        return st

    def _check_owner(self, *args):
        assert threading.get_ident() == self.owner

    def _signal_frame_cached(self, st, kl):
        self._check_owner()
        st.frame_ok = True
        return self.source.iloc[:self.n]

    def _rebalance(self, st):
        self._check_owner()
        self.applied.append((st.cfg.sid, st.signal, st.target, st.based_target))


class Scheduling(unittest.TestCase):
    def setUp(self):
        pool = lc.Pool(4, "test-signal", 2)
        self.addCleanup(pool._executor.shutdown)
        mock = patch.object(lc, "SIGNALS", pool)
        mock.start()
        self.addCleanup(mock.stop)

    def tick(self, r):
        r.tick()
        for st in r._slots.values():
            self.assertFalse(st.error, st.error)

    def drain(self, r):
        until = time.monotonic() + 10
        while r._jobs and time.monotonic() < until:
            time.sleep(.002)
            self.tick(r)
        self.assertFalse(r._jobs)

    def test_parity(self):
        for family, mode in [("rule", ""), ("factor", "multi"), ("rule", "multi")]:
            sync, live = Replay(False), Replay()
            for r in (sync, live):
                r.add_test("a", family, mode, based=False)
            for n in (400, 401, 410, 411):
                for r in (sync, live):
                    r.n = n
                    next(iter(r._klines.values())).iloc[-1, 0] = n
                    self.tick(r)
                self.assertIn("a", live._jobs)
                self.drain(live)
                self.assertEqual(sync.applied, live.applied)
                self.assertEqual(live.applied[0][2], live.applied[0][3])
                self.assertEqual(sync._slots["a"].factor_signal_cache.held_bars,
                                 live._slots["a"].factor_signal_cache.held_bars)

    @patch("ttrade.strategy_runner.expected_last_bar", return_value=None)
    @patch("ttrade.strategy_runner.barclock.tail_is_live", return_value=True)
    @patch("ttrade.strategy_runner.PortfolioRunner._roll_table", return_value=None)
    @patch("ttrade.strategy_runner.PortfolioRunner._switch_between", return_value=False)
    @patch("ttrade.auxdata.attach_for_period", side_effect=lambda df, *a, **kw: df)
    def test_frame_worker(self, *_):
        from ttrade.strategy_runner import _FrameWork

        class RealFrame(Replay):
            _signal_frame_cached = PortfolioRunner._signal_frame_cached

        sync, live = RealFrame(False), RealFrame()
        for r in (sync, live):
            del r._with_aux, r._period_extra
            r._aux_warned, r._notes, r._gap_note, r._live_frame_prefix = set(), {}, {}, {}
            st = r.add_test("a")
            key = r._skey(st.cfg)
            r.source["open_oi"] = r.source["close_oi"] = 2.
            r._qfq_base[key] = r.source.iloc[:390].copy()
        orig = _FrameWork._signal_frame
        threads = []
        def record(work, *args):
            threads.append(threading.get_ident())
            return orig(work, *args)
        with patch.object(_FrameWork, "_signal_frame", record):
            for n in (400, 401, 405):
                for r in (sync, live):
                    kl = r.source.iloc[387:n].copy()
                    kl["datetime"] = [t.value for t in kl.index - pd.Timedelta(hours=8)]
                    r._klines[key] = kl
                    self.tick(r)
                job = live._jobs["a"]
                self.assertIsInstance(job.inputs, _FrameWork)
                self.assertIs(job.inputs._qfq_base[key], live._qfq_base[key])
                self.assertTrue(live._signal_ready.wait(5))
                self.drain(live)
                self.assertTrue(live._slots["a"]._profile_details["frame_worker"])
                self.assertEqual(sync.applied, live.applied)
                self.assertEqual(sync._slots["a"].factor_signal_cache.held_bars,
                                 live._slots["a"].factor_signal_cache.held_bars)
        self.assertEqual(len(threads), 3)
        self.assertNotIn(live.owner, threads)
        self.assertEqual(len(live.applied), 3)
        kl.iloc[-1, kl.columns.get_loc("datetime")] += int(300e9)
        self.tick(live)
        self.assertTrue(live._signal_ready.wait(5))
        kl.iloc[1, kl.columns.get_loc("volume")] += 1
        self.tick(live)
        self.assertEqual(len(live.applied), 3)
        self.assertFalse(live._jobs)

    def test_factor_reset_reasons(self):
        from ttrade.factor_incremental import RawFactorCache, cache_stats
        raw = RawFactorCache()
        groups = {"groups": {"5m": {"raw": raw}}}
        df = bars()
        raw.compute(df, ["mom_20"])
        self.assertEqual(cache_stats(groups)["reset_cold"], 1)
        df.iloc[-1, 3] += 1
        raw.compute(df, ["mom_20"])
        self.assertFalse(any(k.startswith("reset_") for k in cache_stats(groups)))
        df.iloc[-10, 3] += 1
        raw.compute(df, ["mom_20"])
        self.assertEqual(cache_stats(groups)["reset_revision:close"], 1)

    def test_discard(self):
        for kind in ("bar", "revision", "feed", "config", "contract", "account", "db", "stop"):
            r = Replay()
            st = r.add_test("a")
            self.tick(r)
            r._jobs["a"].future.result(timeout=10)
            kl = next(iter(r._klines.values()))
            if kind == "bar":
                kl.iloc[-1, 0] += 1
            elif kind == "revision":
                kl.iloc[-2, 1] += 1
            elif kind == "feed":
                r.feed.generation += 1
            elif kind == "config":
                st.cfg.factor_keys.pop()
            elif kind == "contract":
                st.underlying = "other"
            elif kind == "account":
                r.api = object()
            elif kind == "db":
                r._qfq_stamp += 1
            else:
                st.running = False
            self.tick(r)
            self.assertFalse(r._jobs, kind)
            self.assertFalse(r.applied, kind)
            self.assertIsNone(st.factor_signal_cache)

    def test_bounded_parallel(self):
        gate = threading.Event()
        pool = lc.SIGNALS
        try:
            jobs = [pool.submit(gate.wait, 5, seed=True) for _ in range(2)]
            self.assertIsNone(pool.submit(gate.wait, 5, seed=True))
            jobs.extend(pool.submit(gate.wait, 5) for _ in range(2))
            self.assertTrue(all(jobs))
            self.assertIsNone(pool.submit(gate.wait, 5))
        finally:
            gate.set()

    def test_real_runner_overlaps_and_chases_on_owner(self):
        r = Replay()
        for n in range(6):
            r.add_test(str(n))
        gate = threading.Event()
        started = threading.Barrier(5)
        original = lc.Inputs.compute
        def compute(inputs):
            self.assertNotEqual(r.owner, threading.get_ident())
            started.wait(timeout=4)
            gate.wait(timeout=4)
            return original(inputs)
        try:
            with patch.object(lc.Inputs, "compute", compute):
                self.tick(r)
                started.wait(timeout=4)
                self.assertEqual(len(r._jobs), 4)
                self.assertFalse(r.applied)
                chased = []
                r._slots["0"].pending.append(object())
                r._chase = lambda st: chased.append((st.cfg.sid, threading.get_ident()))
                self.tick(r)
                self.assertEqual(chased, [("0", r.owner)])
                self.assertFalse(r.applied)
        finally:
            gate.set()
        self.drain(r)
        self.assertEqual({row[0] for row in r.applied}, set(r._slots))

    def test_delayed_result_skips_obsolete_bars(self):
        r = Replay()
        st = r.add_test("a")
        self.tick(r)
        next(iter(r._klines.values())).iloc[-1, 0] = 5
        self.tick(r)
        self.assertFalse(r.applied)
        self.tick(r)
        self.drain(r)
        self.assertEqual(st.last_bar, 5)
        self.assertEqual(len(r.applied), 1)

    def test_worker_error_does_not_trade_or_stop_neighbour(self):
        r = Replay()
        a, b = r.add_test("a"), r.add_test("b")
        original = lc.Inputs.compute
        def compute(inputs):
            if inputs.cfg.sid == "a":
                raise RuntimeError("offline test")
            return original(inputs)
        with patch.object(lc.Inputs, "compute", compute):
            r.tick()
            for job in r._jobs.values():
                job.future.exception(timeout=5)
            r.tick()
        self.assertFalse(a.running)
        self.assertIn("offline test", a.error)
        self.assertTrue(b.running)
        self.assertEqual([x[0] for x in r.applied], ["b"])

    def test_live_first(self):
        r = Replay()
        cold = r.add_test("cold", based=False)
        new = r.add_test("new")
        old = r.add_test("old")
        cold.due_since, new.due_since, old.due_since = 1, 30, 10
        self.assertEqual([st.cfg.sid for st in r._due_order()], ["old", "new", "cold"])
        gate = threading.Event()
        del r._qfq_base[r._skey(cold.cfg)]
        try:
            with patch.object(lc, "read_history", lambda *a: gate.wait(5)):
                self.tick(r)
                self.assertEqual(set(r._jobs), {"new", "old"})
                self.drain(r)
                self.assertTrue(r.applied)
                self.assertFalse(cold.based)
        finally:
            gate.set()
