import unittest
import numpy as np
import pandas as pd
from ttrade import strategies as st, cross as cx
from ttrade.rule_incremental import RuleCache
from ttrade.cross_incremental import CrossScoreCache


def frame(n=1500, seed=1, daily=False):
    rng = np.random.default_rng(seed)
    c = 100 + rng.normal(0, .6, n).cumsum()
    o = c + rng.normal(0, .2, n)
    idx = pd.date_range("2024-01-02 09:00", periods=n, freq="D" if daily else "5min")
    df = pd.DataFrame(dict(open=o, high=np.maximum(o,c)+rng.random(n),
                           low=np.minimum(o,c)-rng.random(n), close=c,
                           volume=rng.integers(1, 1000, n).astype(float),
                           amount=np.full(n, 100000.), pct_chg=rng.normal(1, 2, n),
                           pe_ttm=np.full(n, 12.), is_st=False, board_code=0), index=idx)
    df.attrs["symbol"] = "RB"
    return df


class RuleIncrementalTests(unittest.TestCase):
    def test_intrabar_levels(self):
        source = frame(1500)
        for key, spec in st.STRATEGIES.items():
            if not spec.intrabar:
                continue
            for reverse in (False, True):
                cache = RuleCache()
                for n in (800, 801, 805, 805, 1000):
                    with self.subTest(key=key, reverse=reverse, n=n):
                        part = source.iloc[:n].copy()
                        if n == 805:
                            part.iloc[-1, part.columns.get_loc("close")] += 2
                        expected = st.next_levels(part, key, reverse=reverse)
                        actual = st.next_levels(part, key, reverse=reverse, cache=cache)
                        for name in expected:
                            if isinstance(expected[name], bool):
                                self.assertEqual(actual[name], expected[name])
                            else:
                                np.testing.assert_allclose(actual[name], expected[name],
                                                           equal_nan=True, rtol=1e-10)

    def test_all_builtin_rules(self):
        for daily in (False, True):
            source = frame(daily=daily)
            for key in st.STRATEGIES:
                if st.STRATEGIES[key].func.__module__ != "ttrade.strategies":
                    continue
                with self.subTest(key=key, daily=daily):
                    cache = RuleCache()
                    for n in (800, 801, 805, 805, 1000, 1500):
                        part = source.iloc[:n].copy()
                        if n == 805:
                            part.iloc[-1, part.columns.get_loc("close")] += 2
                        got = cache.compute(part, key, reverse=True)
                        expected = st.run_strategy(part, key, reverse=True)
                        pd.testing.assert_frame_equal(got, expected, check_exact=False,
                                                      rtol=1e-10, atol=1e-10)
                    revised = source.copy()
                    revised.iloc[10, revised.columns.get_loc("close")] += 3
                    pd.testing.assert_frame_equal(cache.compute(revised, key, reverse=True),
                        st.run_strategy(revised, key, reverse=True), check_exact=False,
                        rtol=1e-10, atol=1e-10)

    def test_finite_windows(self):
        source = frame(5000)
        for key, params in (("ma_cross", {"fast": 10, "slow": 50}),
                            ("grid_trade", {"ma_n": 20, "grid_mode": 1, "atr_n": 30}),
                            ("grid_trade", {"ma_n": 20, "grid_mode": 2, "atr_nd": 3,
                                            "flat_pct": 2.0})):
            cache = RuleCache()
            for n in (4000, 4001, 4020, 5000):
                part = source.iloc[:n].copy()
                got = cache.compute(part, key, params)
                expected = st.run_strategy(part, key, params)
                pd.testing.assert_frame_equal(got, expected, check_exact=False,
                                              rtol=1e-9, atol=1e-9)
            self.assertGreater(cache.reused, 0)

    def test_state_resumes(self):
        cache = RuleCache()
        df = frame()
        cache.compute(df.iloc[:900], "sbbox_mini")
        cache.compute(df.iloc[:901], "sbbox_mini")
        self.assertEqual(cache.reused, 899)


class CrossIncrementalTests(unittest.TestCase):
    def test_score_revisions_and_universe(self):
        from ttrade import factor_strategy as fs
        frames = {str(i): frame(700, i) for i in range(4)}
        keys = ["mom_60", "rsi_14", "macd_hist"]
        cache = CrossScoreCache()
        for n in (400, 401, 410, 410, 700):
            part = {k: v.iloc[:n].copy() for k,v in frames.items()}
            if n == 410:
                part["0"].iloc[-1, 3] += 5
            got = cx.score_panel(part, keys, fcfg=fs.FactorConfig(), incremental=cache)
            expected = cx.score_panel(part, keys, fcfg=fs.FactorConfig())
            pd.testing.assert_frame_equal(got, expected, check_exact=False,
                                          rtol=1e-9, atol=1e-9)
        frames["0"].iloc[5, 3] += 7
        got = cx.score_panel(frames, keys, incremental=cache)
        expected = cx.score_panel(frames, keys)
        pd.testing.assert_frame_equal(got, expected, check_exact=False, rtol=1e-9, atol=1e-9)
        del frames["3"]
        pd.testing.assert_frame_equal(cx.score_panel(frames, keys, incremental=cache),
            cx.score_panel(frames, keys), check_exact=False, rtol=1e-9, atol=1e-9)


    def test_weights_vol_and_timing(self):
        frames = {str(i): frame(900, i) for i in range(5)}
        cache = CrossScoreCache()
        cfg = cx.CrossConfig(mode="hedge", weight="risk", rebalance=5)
        for n in (400, 401, 407, 500, 500, 900):
            part = {k: v.iloc[:n].copy() for k,v in frames.items()}
            if n == 500:
                part["1"].iloc[-1, 3] += 1
            score = cx.score_panel(part, ["mom_60"], incremental=cache)
            vol = cx.vol_panel(part, score.index, cache)
            pd.testing.assert_frame_equal(vol, cx.vol_panel(part, score.index),
                                          check_exact=False, rtol=1e-8, atol=1e-10)
            got = cache.hedge_weights(score, vol, cfg, 5, cx._hedge_weights)
            expected = cx._hedge_weights(score, cfg, vol, step=5)
            pd.testing.assert_frame_equal(got, expected, check_exact=False,
                                          rtol=1e-9, atol=1e-9)
        cfg = cx.CrossConfig(mode="select", timing_family="rule",
                             timing_rule_key="donchian", weight="equal")
        score = cx.score_panel(frames, ["mom_60"])
        a = cx._select_weights(frames, score, cfg, step=5, incremental=cache)
        b = cx._select_weights(frames, score, cfg, step=5)
        pd.testing.assert_frame_equal(a, b)

    def test_missing_rebalance_carries_weights(self):
        score = pd.DataFrame(np.random.default_rng(2).normal(size=(40, 5)))
        score.iloc[20:30] = np.nan
        cfg = cx.CrossConfig(mode="hedge", weight="equal")
        cache = CrossScoreCache()
        for n in (20, 25, 28, 30, 40):
            got = cache.hedge_weights(score.iloc[:n], None, cfg, 5, cx._hedge_weights)
            expected = cx._hedge_weights(score.iloc[:n], cfg, step=5)
            pd.testing.assert_frame_equal(got, expected)

    def test_full_cross_replay(self):
        from ttrade.backtest import BacktestConfig
        frames = {str(i): frame(450, i, daily=True) for i in range(5)}
        cfg = cx.CrossConfig(mode="hedge", weight="risk", factor_keys=["mom_60"],
                             period="1d_tq", rebalance=5)
        cache = CrossScoreCache()
        for n in (300, 301, 310, 450):
            part = {k:v.iloc[:n] for k,v in frames.items()}
            a = cx.run(part, cfg, BacktestConfig(), incremental=cache)
            b = cx.run(part, cfg, BacktestConfig())
            self.assertTrue(a.ok, a.error)
            self.assertTrue(b.ok, b.error)
            pd.testing.assert_frame_equal(a.weights, b.weights, check_exact=False,
                                          rtol=1e-8, atol=1e-10)
            pd.testing.assert_series_equal(a.equity, b.equity, check_exact=False,
                                           rtol=1e-8, atol=1e-10)

    def test_live_decision(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from ttrade.cross_live import CrossLive
        cfg = cx.CrossConfig(mode="hedge", weight="equal", factor_keys=["mom_60"],
                             period="1d_tq", rebalance=1)
        holder = CrossLive(SimpleNamespace(period="1d_tq"), SimpleNamespace())
        frames = {str(i): frame(400, i, daily=True) for i in range(5)}
        with patch("ttrade.cross_live.replay.cross_config", return_value=cfg), \
             patch("ttrade.cross.leverage_vector",
                   return_value=pd.Series(1., index=list(frames))):
            for n in (200, 201, 205, 400):
                part = {k:v.iloc[:n] for k,v in frames.items()}
                weights, note = holder.decide(part)
                self.assertIsNotNone(weights, note)
                self.assertIsNotNone(holder.score_cache)


class FilterIncrementalTests(unittest.TestCase):
    def test_filter_modes(self):
        from ttrade import factor_strategy as fs
        from ttrade.rule_incremental import ArrayCheckpoint
        rng = np.random.default_rng(1)
        rules = rng.integers(-1, 2, 600)
        scores = rng.normal(size=600)
        scores[::13] = np.nan
        for mode in ("entry", "delay", "hold"):
            cfg = fs.FactorConfig(filter_mode=mode)
            cache = ArrayCheckpoint()
            for n in (100, 101, 110, 110, 300, 600):
                r, s = rules[:n].copy(), scores[:n].copy()
                if n == 110:
                    s[-1] = 10
                np.testing.assert_array_equal(fs.apply_factor_filter(r, s, cfg, cache),
                                              fs.apply_factor_filter(r, s, cfg))


if __name__ == "__main__":
    unittest.main()
