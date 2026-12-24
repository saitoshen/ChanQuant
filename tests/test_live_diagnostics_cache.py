import concurrent.futures
import os
import subprocess
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pandas as pd

from ttrade import roll_cache, strategy_filter as sf, strategy_runner as sr


class LiveDiagnosticsCacheTests(unittest.TestCase):
    def test_tick_without_profile_attributes(self):
        slot = SimpleNamespace(running=True, based=True, last_bar=0, pending=[],
                               last_action="", error="")
        runner = SimpleNamespace(
            feed=object(), _cross=False, api=None, _slots={"s": slot},
            _align_slot=SimpleNamespace(pending=[]),
            _refresh_signal=lambda st: setattr(st, "last_bar", 1),
            _note_target_trade=lambda *args: None)
        sr.PortfolioRunner.tick(runner)
        self.assertEqual(slot.last_bar, 1)
        self.assertTrue(slot.running)

    def test_tick_profile_event(self):
        cfg = SimpleNamespace(sid="s", period="1h", key=lambda: "X_Y")
        slot = SimpleNamespace(cfg=cfg, running=True, based=True, last_bar=0,
                               due_since=0., pending=[], last_action="", error="",
                               signal=1, target=2, frame_ok=True, title=lambda: "test")
        runner = SimpleNamespace(
            feed=object(), _cross=False, api=None, _slots={"s": slot},
            _profile_enabled=True, _klines={"X_Y": pd.DataFrame({"datetime": [1]})},
            _skey=lambda cfg: "X_Y", _align_slot=SimpleNamespace(pending=[]),
            _refresh_signal=lambda st: setattr(st, "last_bar", 1),
            _note_target_trade=lambda *args: None)
        with patch.object(sr.live_profile, "emit") as emit:
            sr.PortfolioRunner.tick(runner)
        runs = [c.kwargs for c in emit.call_args_list if c.args[0] == "run"]
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["phase"], "update")
        self.assertEqual(runs[0]["target"], 2)

    def test_roll_singleflight_and_version(self):
        key = ("test", "test", "test")
        calls = []

        def load():
            calls.append(1)
            time.sleep(.03)
            return pd.DataFrame({"ratio": [1.]})

        with patch.object(roll_cache, "_file_stamp", return_value=("v1",)):
            with concurrent.futures.ThreadPoolExecutor(6) as pool:
                rows = list(pool.map(lambda _: roll_cache.table(key, load), range(12)))
            self.assertEqual(len(calls), 1)
            self.assertTrue(all(r is rows[0] for r in rows))
        with patch.object(roll_cache, "_file_stamp", return_value=("v2",)):
            self.assertIsNot(roll_cache.table(key, load), rows[0])
        self.assertEqual(len(calls), 2)
        factors = []
        def factor_loader(rec):
            factors.append(1)
            return {"a": 1.}
        self.assertEqual(roll_cache.factors(rows[0], factor_loader),
                         roll_cache.factors(rows[0], factor_loader))
        self.assertEqual(len(factors), 1)

    def test_filtered_reference_reused_within_tick(self):
        df = pd.DataFrame({"close": [10., 11., 12.]},
                          index=pd.date_range("2024-01-01", periods=3))
        rule = df.assign(signal=[0, 1, 1])
        ref = pd.Series([0., 1., 0.], index=df.index)
        cfg = SimpleNamespace(factor_mode="", family="rule", rule_key="x",
                              rule_params={}, rule_reverse=False, period="1d",
                              strategy_filter_sid="ref", factor_keys=[],
                              symbol="X", exchange="Y", key=lambda: "X_Y")
        st = SimpleNamespace(cfg=cfg, _filter_frame_token=(123, 3),
                             _profile_details={})
        runner = sr.PortfolioRunner.__new__(sr.PortfolioRunner)
        runner._tick_filter_cache = {}
        runner._with_aux = lambda st, frame: frame
        runner._note_theo_entry = lambda *args: None
        runner._note_frame_trade = lambda *args: None
        payload = dict(ref_cfg=SimpleNamespace(title=lambda: "ref"),
                       ref_df=df, base_period="1d", ref_period="1d", extra={})
        with patch("ttrade.rule_incremental.RuleCache.compute", return_value=rule), \
             patch.object(sf, "prepare", return_value=payload) as prepare, \
             patch.object(sf, "compute_signal_series", return_value=ref) as compute:
            self.assertEqual(runner._signal(st, df), 1)
            self.assertEqual(runner._signal(st, df), 1)
            self.assertTrue(st._profile_details["filter_cache_hit"])
            self.assertEqual(prepare.call_count, 1)
            self.assertEqual(compute.call_count, 1)
            st._filter_frame_token = (124, 3)
            self.assertEqual(runner._signal(st, df), 1)
            self.assertEqual(compute.call_count, 2)
        a = sf.run_rule_with_strategy_filter(df, rule.signal, **payload, ref_signal=ref)
        with patch.object(sf, "compute_signal_series", return_value=ref):
            b = sf.run_rule_with_strategy_filter(df, rule.signal, **payload)
        pd.testing.assert_frame_equal(a.df, b.df)

    def test_profile_writes_without_bat(self):
        with tempfile.TemporaryDirectory() as root:
            env = dict(os.environ, LOCALAPPDATA=root)
            env.pop("CHANQUANT_LIVE_PROFILE", None)
            code = ("from ttrade import live_profile as p; "
                    "p.emit('run', sid='test', total_ms=12); p._queue.join()")
            subprocess.run([sys.executable, "-c", code], env=env, check=True, timeout=15)
            from pathlib import Path
            log = Path(root) / "ChanQuant" / "logs" / "live_profile.jsonl"
            self.assertIn('"total_ms": 12', log.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
