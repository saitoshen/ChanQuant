import unittest

import numpy as np
import pandas as pd

from types import SimpleNamespace

from ttrade import factor_strategy as fs, replay
from ttrade.frame_build import fill_amount
from ttrade.tqlive import LiveFramePrefix, merge_live


def frame(n=400):
    rng = np.random.default_rng(18)
    close = 100 + rng.normal(size=n).cumsum()
    return pd.DataFrame(
        {"open": close - .2, "high": close + 1, "low": close - 1,
         "close": close, "volume": np.arange(n, dtype=float),
         "adj_factor": np.ones(n) * 1.2, "aux": close * .01},
        index=pd.date_range("2024-01-01", periods=n, freq="h"),
    )


class IncrementalTests(unittest.TestCase):
    def test_lookback_units_and_filter(self):
        days = pd.bdate_range("2023-01-02", periods=450)
        index = pd.DatetimeIndex([ts for d in days for ts in (
            d - pd.offsets.BDay(1) + pd.Timedelta(hours=21), d + pd.Timedelta(hours=10))])
        df = pd.DataFrame({"trading_day": days.repeat(2), "close": 1.}, index=index)
        cfg = SimpleNamespace(bt_start=str(days[400].date()), family="rule",
                              factor_mode="", factor_cfg={"window": 100, "window_unit": "day"})
        self.assertEqual(replay.window_of(df, cfg).index[0], index[801 - 250])
        cfg.factor_mode = "multi"
        for data in (df, df.drop(columns="trading_day")):
            cut = replay.window_of(data, cfg)
            self.assertEqual(cut.index[0], index[800 - 200 - 250])
            pd.testing.assert_frame_equal(cut, replay.window_of(cut, cfg))
        del cfg.factor_cfg["window_unit"]
        self.assertEqual(replay.window_of(df, cfg).index[0], index[801 - 100 - 250])
        cfg.factor_cfg.update(window_unit="day", window=600)
        pd.testing.assert_frame_equal(replay.window_of(df, cfg), df)

    def test_early_window_parity(self):
        source = frame(5000)
        source["trading_day"] = source.index.normalize()
        source.attrs["symbol"] = "TEST"
        base = source.iloc[:4800].copy()
        cache = LiveFramePrefix()
        cfg = SimpleNamespace(family="factor", range_years=.15, bt_end="2024-02-01",
                              factor_cfg={"window": 20, "window_unit": "day"})
        for unit in ("day", "bar"):
            cfg.factor_cfg["window_unit"] = unit
            local = cache.for_window(base, cfg)
            self.assertLess(len(local), len(base))
            self.assertIs(local, cache.for_window(base, cfg))
            for end in (4800, 4801, 4880, 5000):
                tail = source.iloc[4770:end].copy()
                expected = replay.window_of(merge_live(base, tail), cfg, live=True)
                actual = replay.window_of(cache.merge(local, tail), cfg, live=True)
                pd.testing.assert_frame_equal(actual, expected)
        self.assertIs(cache.for_window(base, cfg, lambda _: ["gap"]), base)
        cfg.range_years = 0
        self.assertIs(cache.for_window(base, cfg), base)

    def test_frame_merge(self):
        source = frame()
        base = source.iloc[:250].copy()
        base.attrs["symbol"] = "TEST"
        cache = LiveFramePrefix()
        for end in (249, 250, 251, 280, 400):
            live = source.iloc[230:end].copy()
            live.loc[live.index[-1], "close"] += 2
            pd.testing.assert_frame_equal(cache.merge(base, live), merge_live(base, live))
        live.attrs["live_is_adjusted"] = True
        pd.testing.assert_frame_equal(cache.merge(base, live), merge_live(base, live))
        revised = base.copy()
        revised.iloc[5, revised.columns.get_loc("close")] += 10
        live.attrs.clear()
        pd.testing.assert_frame_equal(cache.merge(revised, live), merge_live(revised, live))

    def test_amount_prefix(self):
        source = frame()
        for has_amount in (False, True):
            base = source.iloc[:250].copy()
            if has_amount:
                base["amount"] = np.where(np.arange(len(base)) % 3, 12., np.nan)
            cache = LiveFramePrefix()
            for end in (250, 251, 300, 400):
                live = source.iloc[230:end].copy()
                merged = cache.merge(base, live)
                actual = cache.fill_amount(merged, "RU", "SHFE")
                expected = fill_amount(merge_live(base, live), "RU", "SHFE")
                pd.testing.assert_frame_equal(actual, expected)

    def test_signal_replay_and_revision(self):
        df = frame()
        rng = np.random.default_rng(4)
        score = rng.normal(size=len(df))
        score[::31] = np.nan
        configs = [fs.FactorConfig().normalized()]
        for mode in ("score", "tier", "abs", "box"):
            for no_score in (False, True):
                configs.append(fs.FactorConfig(
                    exit_mode=mode, exit_sl=True, exit_no_score=no_score,
                    exit_no_flip=no_score).normalized())
        for cfg in configs:
            cache = fs.FactorSignalCache()
            for n in (100, 101, 105, 150, 150, 250, 400):
                part = df.iloc[:n].copy()
                sc = score[:n].copy()
                if n == 150:
                    sc[-1] = 4
                got, note, reasons = fs.incremental_signals(part, sc, cfg, cache)
                raw = fs.hysteresis(sc, cfg.entry_z, cfg.exit_z)
                why = []
                expected, desc = fs.apply_exit_rules(raw, part, cfg, sc, cfg.entry_z, why)
                np.testing.assert_array_equal(got, expected)
                self.assertEqual(note, desc)
                self.assertEqual(reasons, why)
                self.assertEqual(cache.held_bars, int(fs.holding_bars(expected)[-1]))
            self.assertGreater(cache.reused, 0)
            score[2] += 5
            fs.incremental_signals(df, score, cfg, cache)
            self.assertEqual(cache.reused, 0)
        np.testing.assert_array_equal(fs.holding_bars([0, 1, 1, -1, -1, 0, 1]),
                                      [0, 1, 2, 1, 2, 0, 1])

    def test_factor_replay(self):
        df = frame()
        keys = ["mom_20", "mom_60", "rev_5"]
        for method in ("z", "rank"):
            cfg = fs.FactorConfig(orient="long_high", window_unit="bar", window=60,
                                  method=method).normalized()
            cache = fs.FactorSignalCache()
            for n in (150, 151, 180, 250, 400):
                part = df.iloc[:n].copy()
                if n == 180:
                    part.iloc[30, part.columns.get_loc("close")] += 3
                full = fs.run_factor_strategy(part, "multi", keys, cfg)
                inc = fs.run_factor_strategy(part, "multi", keys, cfg, signal_cache=cache)
                pd.testing.assert_frame_equal(inc.df, full.df)
            self.assertGreater(cache.reused, 0)


if __name__ == "__main__":
    unittest.main()
