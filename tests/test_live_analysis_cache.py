import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

from ttrade import frame_build, replay
from ttrade.live_analysis_cache import LiveAnalysisCache
from ttrade.strategy_store import StrategyConfig

def market_frame():
    rng = np.random.default_rng(23)
    c = 100 + rng.normal(size=400).cumsum()
    return pd.DataFrame({"open": c - .2, "high": c + 1, "low": c - 1,
                         "close": c, "volume": rng.uniform(1, 100, len(c))},
                        index=pd.date_range("2023-01-01", periods=len(c)))


class LiveAnalysisCacheTests(unittest.TestCase):
    def test_frame_build_and_roll_reset(self):
        df = market_frame().iloc[:400].copy()
        base = df.iloc[:300].copy()
        cache = LiveAnalysisCache()
        prefix = cache.frame("RB_SHFE", "1d")
        with (patch.object(frame_build, "switch_between", return_value=False),
              patch.object(frame_build, "switch_table", return_value=None)):
            for n in (300, 301, 350, 400):
                live = df.iloc[295:n].copy()
                actual = frame_build.build_frame(base, live, "RB", "SHFE", "1d",
                                                 aux=False, prefix_cache=prefix)
                expected = frame_build.build_frame(base, live, "RB", "SHFE", "1d",
                                                   aux=False)
                pd.testing.assert_frame_equal(actual, expected)
        with patch.object(frame_build, "roll_merge", return_value=df):
            frame_build.merge_for_signal(base, df.iloc[295:], "RB", "SHFE", "1d",
                                         rolled=True, prefix_cache=prefix)
        self.assertIsNone(prefix.base)

    def test_replay_matches_batch_and_config_isolation(self):
        df = market_frame().iloc[:400].copy()
        cfg = StrategyConfig(symbol="RB", exchange="SHFE", period="1d", family="factor",
                             factor_mode="multi", factor_keys=["mom_20", "rsi_14"],
                             factor_cfg={"window": 60, "window_unit": "bar",
                                         "orient": "long_high"})
        cache = LiveAnalysisCache()
        sig = cache.signal("RB_SHFE", "1d", cfg)
        self.assertIs(sig, cache.signal("RB_SHFE", "1d", cfg))
        for n in (300, 301, 350, 400):
            part = df.iloc[:n].copy()
            actual = replay.run(cfg, part, signal_cache=sig, with_bh=False)
            expected = replay.run(cfg, part, with_bh=False)
            self.assertTrue(actual.ok, actual.error)
            self.assertTrue(expected.ok, expected.error)
            pd.testing.assert_frame_equal(actual.df, expected.df, check_exact=False,
                                          rtol=1e-7, atol=1e-8)
        cfg.factor_keys = ["mom_60"]
        self.assertIsNot(sig, cache.signal("RB_SHFE", "1d", cfg))
        self.assertGreater(sig.reused, 0)

    def test_rule_filter_replay_matches_batch(self):
        df = market_frame()
        cfg = StrategyConfig(symbol="RB", exchange="SHFE", period="1d", family="rule",
                             rule_key="ma_cross", factor_mode="multi",
                             factor_keys=["mom_20", "rsi_14"],
                             factor_cfg={"window": 60, "window_unit": "bar",
                                         "orient": "long_high"})
        sig = LiveAnalysisCache().signal("RB_SHFE", "1d", cfg)
        for n in (300, 301, 400):
            actual = replay.run(cfg, df.iloc[:n], signal_cache=sig, with_bh=False)
            expected = replay.run(cfg, df.iloc[:n], with_bh=False)
            self.assertTrue(actual.ok, actual.error)
            self.assertTrue(expected.ok, expected.error)
            pd.testing.assert_frame_equal(actual.df, expected.df, check_exact=False,
                                          rtol=1e-7, atol=1e-8)
        self.assertGreater(len(sig.raw_cache.get("groups", {})), 0)


if __name__ == "__main__":
    unittest.main()
