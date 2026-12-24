"""Incremental per-instrument factors and cross-sectional normalization."""
from collections import OrderedDict

import pandas as pd

from ttrade.factor_incremental import RawFactorCache, FeatureCache


class CrossScoreCache:
    def __init__(self, capacity=2048):
        self.capacity = capacity
        self.raw = OrderedDict()
        self.panels = OrderedDict()
        self.features = OrderedDict()
        self.timing = OrderedDict()
        self.volumes = OrderedDict()
        self.models = OrderedDict()
        self.weights = None
        self.stats = {"factor_updates": 0, "factor_rebuilds": 0,
                      "normalized_rows": 0, "reused_rows": 0}

    def _get(self, table, key, factory):
        if key not in table:
            if len(table) >= self.capacity:
                table.popitem(last=False)
            table[key] = factory()
        table.move_to_end(key)
        return table[key]

    def factor(self, symbol, spec, period, frame, base):
        cache = self._get(self.raw, (symbol, period, (base,)), RawFactorCache)
        result = cache.compute(frame, [base])[base]
        self._count(cache)
        return result

    def factor_group(self, symbol, period, frame, keys):
        keys = tuple(dict.fromkeys(keys))
        cache = self._get(self.raw, (symbol, period, keys), RawFactorCache)
        result = cache.compute(frame, keys)
        self._count(cache)
        return result

    def _count(self, cache):
        stats = cache.last_stats
        self.stats["factor_updates"] += stats.get("local", 0) + stats.get("recursive", 0)
        self.stats["factor_rebuilds"] += stats.get("rebuild", 0) + stats.get("batch", 0)

    def normalize(self, key, panel, func):
        previous = self.panels.get(key)
        start = 0
        if previous is not None:
            old, z = previous
            if (0 < len(old) <= len(panel) and old.columns.equals(panel.columns)
                    and old.iloc[:-1].equals(panel.iloc[:len(old)-1])):
                start = len(old)-1
        if start:
            result = pd.concat([z.iloc[:start], func(panel.iloc[start:])])
        else:
            result = func(panel)
        self.stats["normalized_rows"] += len(panel) - start
        self.stats["reused_rows"] += start
        self.panels[key] = (panel.copy(), result.copy())
        self.panels.move_to_end(key)
        while len(self.panels) > self.capacity:
            self.panels.popitem(last=False)
        return result

    def feature(self, symbol, frame, keys, window, method):
        # Model identity and feature order are part of the cache key.
        key = (symbol, tuple(keys), window, method)
        cache = self._get(self.features, key, FeatureCache)
        return cache.compute(frame, keys, window, method)

    def timing_signal(self, symbol, frame, cfg, extra, compute):
        key = (symbol, repr(cfg))
        state = self._get(self.timing, key, dict)
        return compute(frame, cfg, extra, state)

    def fitted_model(self, model_key, x, y, factory):
        import hashlib
        digest = hashlib.blake2b(digest_size=16)
        digest.update(x.tobytes())
        digest.update(y.tobytes())
        key = (model_key, x.shape, y.shape, digest.digest())
        def fit():
            model = factory()
            model.fit(x, y)
            return model
        model = self._get(self.models, key, fit)
        while len(self.models) > 16:
            self.models.popitem(last=False)
        return model

    def hedge_weights(self, score, vol, cfg, step, compute):
        previous = self.weights
        start = 0
        if previous is not None:
            old, old_vol, signature, values = previous
            if (signature == (repr(cfg), step) and 0 < len(old) <= len(score)
                    and old.columns.equals(score.columns)
                    and old.iloc[:-1].equals(score.iloc[:len(old)-1])
                    and ((old_vol is None and vol is None) or
                         (old_vol is not None and vol is not None and
                          old_vol.iloc[:-1].equals(vol.iloc[:len(old)-1])))):
                start = ((len(old)-1) // step) * step
        tail = compute(score.iloc[start:], cfg,
                       None if vol is None else vol.iloc[start:], step=step)
        if start:
            from ttrade.cross import MIN_CROSS
            valid_rows = score.iloc[start::step].notna().sum(axis=1).to_numpy() >= MIN_CROSS
            import numpy as np
            valid = np.flatnonzero(valid_rows)
            first = int(valid[0]) * step if len(valid) else len(tail)
            if first:
                tail.iloc[:first] = values.iloc[start-1].to_numpy()
        result = pd.concat([values.iloc[:start], tail]) if start else tail
        self.weights = (score.copy(), None if vol is None else vol.copy(),
                        (repr(cfg), step), result.copy())
        return result

    def volatility(self, close, window, min_obs):
        key = tuple(close.columns)
        prev = self.volumes.get(key)
        start = 0
        if prev is not None:
            old, values = prev
            if (0 < len(old) <= len(close) and old.iloc[:-1].equals(close.iloc[:len(old)-1])):
                start = len(old)-1
        context = max(0, start-window)
        tail = close.iloc[context:].pct_change().rolling(window, min_periods=min_obs).std()
        result = (pd.concat([values.iloc[:start], tail.iloc[start-context:]])
                  if start else tail).ffill()
        self.volumes[key] = (close.copy(), result.copy())
        self.volumes.move_to_end(key)
        while len(self.volumes) > 8:
            self.volumes.popitem(last=False)
        return result
