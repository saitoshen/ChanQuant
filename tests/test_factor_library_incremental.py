import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

from ttrade import factors as F, factors_ext as X, factors_macro as M
from ttrade import factor_strategy as S
from ttrade.factor_incremental import FeatureCache, RawFactorCache, coverage


def market_frame(intraday=False):
    rng = np.random.default_rng(342)
    n = 1050
    if intraday:
        days = pd.bdate_range("2019-01-01", periods=30)
        idx = pd.DatetimeIndex([d + pd.Timedelta(minutes=5 * j)
                                for d in days for j in range(35)])
    else:
        idx = pd.date_range("2018-01-01", periods=n, freq="D")
    c = 100 + rng.normal(size=n).cumsum()
    df = pd.DataFrame({"open": c - .2, "high": c + 2, "low": c - 2,
                       "close": c, "volume": rng.uniform(10, 100, n),
                       "open_interest": rng.uniform(100, 500, n),
                       "amount": rng.uniform(50, 500, n),
                       "adj_factor": np.where(np.arange(n) < 500, 1., 1.2),
                       "iv_near": c / 500, "iv_next": c / 450}, index=idx)
    if intraday:
        df["trading_day"] = df.index.normalize()
    for prefix in ("c", "o3_", "o6_"):
        for i in (1, 2, 3):
            for col in ("close", "oi", "dte"):
                df[f"{prefix}{i}_{col}"] = rng.uniform(10, 100, n)
    df.iloc[::41, df.columns.get_loc("close")] = np.nan
    df.iloc[::47, df.columns.get_loc("volume")] = np.nan
    df.attrs["symbol"] = "RB"
    return df


class LibraryIncrementalTests(unittest.TestCase):
    def test_registered_library_against_batch(self):
        source = pd.Series(np.arange(1600, dtype=float) + 1,
                           index=pd.date_range("2017-01-01", periods=1600))
        fund = {k: source for k in ("warehouse", "spot_price", "profit",
                                   "inventory", "inv_ml", "delivery")}
        panel = {"idx": {"sector_黑色": source, "commodity": source}}
        with (patch.object(X, "_edb_pick", return_value=fund),
              patch.object(X, "_sector_panel", return_value=panel),
              patch.object(M, "_pct_series", return_value=source)):
            for intraday in (False, True):
                df = market_frame(intraday)
                cache = RawFactorCache()
                keys = list(F.FACTORS)
                for n in (800, 801, 900, 1050):
                    part = df.iloc[:n].copy()
                    if n == 801:
                        part.iloc[-1, part.columns.get_loc("high")] += 1
                    got = cache.compute(part, keys)
                    for key in keys:
                        with self.subTest(intraday=intraday, n=n, key=key):
                            expected = F.raw(part, key)
                            self.assertTrue(got[key].index.equals(expected.index))
                            np.testing.assert_allclose(got[key], expected, rtol=1e-7,
                                                       atol=1e-8, equal_nan=True)
                # Corrections anywhere in the prefix must invalidate state.
                revised = df.copy()
                revised.iloc[40, revised.columns.get_loc("close")] += 5
                got = cache.compute(revised, keys)
                for key in keys:
                    with self.subTest(revision=True, key=key):
                        np.testing.assert_allclose(got[key], F.raw(revised, key),
                                                   rtol=1e-7, atol=1e-8, equal_nan=True)
            # An in-place external correction also invalidates cached values.
            source.iloc[700] += 1000
            got = cache.compute(df, ["war_val", "macro_shibor_on"])
            for key in got:
                np.testing.assert_allclose(got[key], F.raw(df, key), equal_nan=True)

    def test_feature_matrix_and_window_changes(self):
        df = market_frame()
        cache = FeatureCache()
        keys = ["mom_20", "rsi_14", "macd_hist", "dev_z_20", "level_high"]
        for n, window, method in ((400, 60, "z"), (401, 60, "z"),
                                  (450, 90, "rank"), (450, 90, "rank")):
            part = df.iloc[:n].copy()
            if n == 450:
                part.iloc[-1, part.columns.get_loc("close")] += 1
            got = cache.compute(part, keys, window, method)
            expected = F.factor_frame(part, keys, window, method)
            pd.testing.assert_frame_equal(got, expected, check_exact=False,
                                          rtol=1e-7, atol=1e-8)

    def test_inventory_and_unknown_factor(self):
        self.assertEqual(set(coverage()), set(F.FACTORS))
        self.assertNotIn("batch", {v for k, v in coverage().items()
                                    if not F.FACTORS[k].code})
        df = market_frame().iloc[:100]
        external = [1.]

        def custom(frame):
            return pd.Series(external[0], index=frame.index)

        spec = F.FactorSpec("user_test_incremental", "test", custom, "test", "test")
        with patch.dict(F.FACTORS, {spec.key: spec}):
            self.assertEqual(coverage()[spec.key], "batch")
            cache = RawFactorCache()
            cache.compute(df, [spec.key])
            external[0] = 2.
            self.assertTrue((cache.compute(df, [spec.key])[spec.key] == 2.).all())

    def test_strategy_scores_and_positions(self):
        df = market_frame()
        keys = ["mom_20", "rsi_14", "macd_hist", "ma_gap_20"]
        for weight in ("equal", "custom", "and", "or", "ic"):
            cfg = S.FactorConfig(window=60, window_unit="bar", orient="auto",
                                 weight_mode=weight).normalized()
            cache = S.FactorSignalCache()
            for n in (400, 401, 430):
                part = df.iloc[:n].copy()
                if n == 401:
                    part.iloc[-1, part.columns.get_loc("close")] += 1
                full = S.run_factor_strategy(part, "multi", keys, cfg)
                inc = S.run_factor_strategy(part, "multi", keys, cfg, signal_cache=cache)
                with self.subTest(weight=weight, n=n):
                    pd.testing.assert_frame_equal(inc.df, full.df, check_exact=False,
                                                  rtol=1e-7, atol=1e-8)


if __name__ == "__main__":
    unittest.main()
