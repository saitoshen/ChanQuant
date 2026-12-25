"""Offline contracts for the session clock used by research, live and model paths."""
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

from ttrade import bar_density as clock, factors, factor_strategy as fs, ml_artifact
from ttrade.cross import CrossConfig
from ttrade.cross_live import CrossLive
from ttrade.factor_incremental import RawFactorCache


def sample(n=900):
    prices = 100 + np.random.default_rng(72).normal(0, .2, n).cumsum()
    idx = pd.date_range("2025-01-02", periods=n, freq="5min")
    return pd.DataFrame({"close": prices, "open": prices, "high": prices + .2,
                         "low": prices - .2, "iv_near": .22}, index=idx)


def sessions(symbol, exchange):
    if symbol == "AU":
        return ((1260, 150), (540, 615), (630, 690), (810, 900))
    return ((570, 690), (780, 915 if symbol == "T" else 900))


@patch("ttrade.symbols_info.session_ranges", sessions)
class DensityTests(unittest.TestCase):
    def test_sessions_and_units(self):
        df = clock.with_period(sample(), "5m", "IC", "CFFEX")
        for part in (df, df.iloc[71:-49], df.iloc[-1:]):
            self.assertEqual(fs.bind_window(fs.FactorConfig(window=252), part).window, 12096)
            self.assertEqual(fs.bind_window(fs.FactorConfig(window=252, window_unit="bar"), part).window, 252)
        self.assertEqual(clock.bars_per_day(df, "1w_tq"), 1.)
        self.assertEqual(clock.bars_per_day(df, "2d"), 1.)
        au = clock.with_period(df, "5m", "AU", "SHFE")
        self.assertEqual(clock.bars_per_day(au), 111)
        self.assertEqual(clock.bars_per_day(au, "1h"), 11)
        with patch("ttrade.tqdata.resample_mode", return_value="session"):
            self.assertEqual(clock.bars_per_day(au, "4h"), 4)
        self.assertEqual(clock.bars_per_day(df), 48)

    def test_volatility_and_revisions(self):
        df = clock.with_period(sample(), "5m", "IC", "CFFEX")
        raw = RawFactorCache()
        for n in (870, 871, 900):
            part = df.iloc[:n].copy()
            part.iloc[-1, 0] += .01
            expected = part.close.pct_change().rolling(20).std() * np.sqrt(252 * 48)
            got = raw.compute(part, ["vol_20", "iv_rv"])
            np.testing.assert_allclose(got["vol_20"], expected, atol=1e-12)
            np.testing.assert_allclose(got["iv_rv"], .22 - expected, atol=1e-12)
            np.testing.assert_allclose(factors.f_vol_20(part.iloc[-55:]).iloc[-1],
                                       expected.iloc[-1], atol=1e-12)
        with patch("ttrade.symbols_info.session_ranges", return_value=((570, 690),)):
            got = raw.compute(part, ["vol_20", "iv_rv"])
            for k in got:
                np.testing.assert_allclose(got[k], factors.raw(part, k), atol=1e-12)

    def test_source_period_and_cached_factor(self):
        hourly = clock.with_period(sample(500), "1h", "IC", "CFFEX")
        hourly.index = pd.date_range("2025-01-01", periods=500, freq="h")
        base = clock.with_period(sample(4000), "5m", "IC", "CFFEX")
        cfg = fs.FactorConfig(window=20)
        for cache in (None, {}):
            got = fs.factor_matrix(base, ["mom_20@1h"], cfg, extra={"1h": hourly},
                                   base_period="5m", raw_cache=cache)[0]
            z = factors.standardize(factors.raw(hourly, "mom_20"), window=960, method="z")
            want = fs.align_to_base(z, base.index, "5m", "1h")
            self.assertTrue(want.notna().any())
            np.testing.assert_allclose(got.iloc[:, 0], want, equal_nan=True)

    def test_panel_clock_and_live_rebalance(self):
        d = sample()
        frames = {"IC_CFFEX": d, "T_CFFEX": d.iloc[100:]}
        cfg = CrossConfig(period="5m", rebalance=2, rebalance_unit="day")
        live = CrossLive(cfg, None)
        for basket in (frames, dict(reversed(list(frames.items())))):
            self.assertEqual(clock.panel_density(basket, "5m"), 51)
            with patch("ttrade.replay.cross_config", return_value=cfg):
                live.due(basket)
            self.assertEqual(live.step, 102)
            self.assertEqual(live.step, cfg.step(clock.panel_density(basket, "5m")))
            self.assertEqual(fs.bind_panel_window(fs.FactorConfig(window=20), basket, "5m").window, 1020)

    def test_training_clock(self):
        df = clock.with_period(sample(3200), "5m", "IC", "CFFEX")
        cfg = fs.bind_window(fs.FactorConfig(window=20, model="linear", step=20,
                                             min_train=200, train_window=200), df)
        features = df[["open", "high"]].copy()
        features.attrs.clear()
        y = df.close.pct_change()
        models = []
        fs.walk_forward(features, y, cfg, collect_models=models)
        self.assertGreater(len(models), 2)
        self.assertEqual(models[1][1] - models[0][1], 20 * 48)
        model = ml_artifact._fit_last_fold(features, y, cfg, None)
        np.testing.assert_allclose(model.predict(features.to_numpy()[-5:]),
                                   models[-1][0].predict(features.to_numpy()[-5:]))

    def test_live_predictor_uses_training_density(self):
        keys = ["mom_20", "vol_20"]
        cfg = fs.FactorConfig(window=20, model="linear")
        model = fs.ML.build(cfg.model)
        x = np.random.default_rng(8).normal(size=(200, 2))
        model.fit(x, x[:, 0] - x[:, 1])
        art = ml_artifact.MlArtifact(model=model, model_key=cfg.model, period="5m",
                                     train_keys=keys, density=51.)
        predictor = ml_artifact.LivePredictor(art, cfg, keys)
        df = clock.with_period(sample(1800), "5m", "IC", "CFFEX")
        predictor._score_of(df)
        self.assertEqual(predictor._bcfg.window, 1020)
        legacy = ml_artifact._cfg_digest(cfg.normalized())
        del legacy["density_version"]
        art.cfg, art.cfg_hash = legacy, ml_artifact._hash_obj(legacy)
        self.assertTrue(art.mismatch_reason(cfg, keys))
        art.period = "1d_tq"
        self.assertFalse(art.mismatch_reason(cfg, keys))

    def test_legacy_cross_daily_only(self):
        from ttrade import cross_ml
        cfg = fs.FactorConfig(window=252, window_unit="bar")
        keys, symbols = ["mom_20", "vol_20"], ["A", "B"]
        digest = cross_ml._digest(cfg, keys, "volret", symbols)
        del digest["density_version"]
        art = cross_ml.CrossMlArtifact(fcfg=cfg, cfg_digest=digest, requested_keys=keys)
        self.assertFalse(art.mismatch_reason(cfg, keys, "volret", symbols, "1d_tq"))
        self.assertTrue(art.mismatch_reason(cfg, keys, "volret", symbols, "5m"))
        self.assertTrue(art.mismatch_reason(cfg, keys, "rank", symbols, "1d_tq"))

    def test_undocumented_session_fallback(self):
        idx = pd.DatetimeIndex([d + pd.Timedelta(hours=h) for d in pd.bdate_range(
            "2026-01-01", periods=10) for h in (9, 10, 11, 13, 14)])
        self.assertEqual(fs.bars_per_day(idx[3:-4]), 5.)
        self.assertEqual(fs.bars_per_day(idx[6:-1]), 5.)
