"""Checkpoints for built-in rule strategies. The last bar is always replayed."""
from contextvars import ContextVar
from dataclasses import dataclass, field
from copy import deepcopy

import numpy as np
import pandas as pd

_active = ContextVar("chanquant_rule_checkpoint", default=None)


def terminal_holding(signal):
    a = np.asarray(signal, dtype=int)
    if not len(a) or a[-1] == 0:
        return 0
    different = np.flatnonzero(a != a[-1])
    return len(a) - int(different[-1]) - 1 if len(different) else len(a)


def loop(n, initial, mode=None):
    ctx = _active.get()
    if ctx is not None:
        ctx.mode = mode
        if (ctx.start > 0 and ctx.previous_mode == mode
                and ctx.previous_state is not None
                and len(ctx.previous_state) == len(initial)):
            sig = np.zeros(n, dtype=int)
            sig[:ctx.start] = ctx.previous_signal[:ctx.start]
            return ctx.start, sig, deepcopy(ctx.previous_state)
    return 0, np.zeros(n, dtype=int), initial


def mark(i, n, state):
    ctx = _active.get()
    if ctx is not None and i == n - 1:
        ctx.next_state = deepcopy(state)


@dataclass
class RuleCache:
    frame: object = None
    signature: object = None
    state: object = None
    mode: object = None
    signal: object = None
    streams: dict = field(default_factory=dict)
    reused: int = 0
    rebuilds: int = 0
    output: object = None

    def _finite_tail(self, df, key, params, start):
        """Bounded windows for stateless built-ins. None requests a full rebuild."""
        from ttrade import strategies as st
        if key not in ("ma_cross", "grid_trade") or self.output is None:
            return None
        p = dict(st.STRATEGIES[key].params)
        p.update(params or {})
        if key == "ma_cross":
            lookback = max(int(p["fast"]), int(p["slow"])) + 2
        else:
            symbol = str(df.attrs.get("symbol") or "").upper()
            preset = st.GRID_PRESET_BY_SYMBOL.get(symbol, st.GRID_PRESET_FALLBACK)
            n = int(p["ma_n"])
            n = int(preset["ma_n"]) if n < 0 else n
            lookback = max(2 * n + 5, int(p["atr_n"]) + 5)
            mode = int(p["grid_mode"])
            mode = int(preset["grid_mode"]) if mode < 0 else mode
            if mode == 2 and isinstance(df.index, pd.DatetimeIndex):
                days = df.index.normalize()
                unique = days[:start+1].unique()
                back = int(p["atr_nd"]) + 3
                if len(unique) > back:
                    day_start = int(days.searchsorted(unique[-back]))
                    lookback = max(lookback, start - day_start + 2)
                else:
                    return None
            def intraday(index):
                gap = pd.Series(pd.DatetimeIndex(index)).diff().dt.total_seconds().to_numpy()
                gap = gap[np.isfinite(gap) & (gap > 0)]
                return bool(len(gap) and np.median(gap) < 86400)
            context = max(0, start - lookback)
            if (intraday(self.frame.index) != intraday(df.index)
                    or intraday(df.index[context:]) != intraday(df.index)):
                return None
        context = max(0, start - lookback)
        return context if context > 0 else None

    def compute(self, df, key, params=None, reverse=False):
        from ttrade.strategies import STRATEGIES, run_strategy
        spec = STRATEGIES[key]
        signature = (key, spec.func, repr(sorted((params or {}).items())),
                     bool(reverse), repr(df.attrs.get("symbol")),
                     repr(df.attrs.get("exchange")))
        old = self.frame
        valid = (signature == self.signature and old is not None and 0 < len(old) <= len(df)
                 and old.index.is_unique and df.index.is_unique
                 and df.index.is_monotonic_increasing
                 and old.columns.equals(df.columns)
                 and old.iloc[:-1].equals(df.iloc[:len(old)-1]))
        start = len(old)-1 if valid else 0
        context = self._finite_tail(df, key, params, start) if start else None
        if context is not None:
            tail = run_strategy(df.iloc[context:], key, params, reverse=reverse)
            out = pd.concat([self.output.iloc[:start], tail.iloc[start-context:]])
            self.frame = df.copy(deep=True)
            self.output = out.copy(deep=True)
            self.signature = signature
            self.signal = out["signal"].to_numpy(dtype=int, copy=True) * (-1 if reverse else 1)
            self.reused = start
            return out
        if not valid:
            self.streams.clear()
            self.rebuilds += 1
        ctx = _Run(start, self.state if valid else None, self.mode,
                   self.signal if valid else None, self.streams)
        # User-defined rules may have arbitrary dependencies. Only instrumented
        # built-ins may resume their state machines.
        if spec.func.__module__ != "ttrade.strategies":
            ctx.start = 0
        token = _active.set(ctx)
        try:
            out = run_strategy(df, key, params, reverse=reverse)
        except Exception:
            self.frame = None
            self.streams.clear()
            raise
        finally:
            _active.reset(token)
        self.frame = df.copy(deep=True)
        self.output = out.copy(deep=True) if key in ("ma_cross", "grid_trade") else None
        self.signature = signature
        self.state, self.mode = ctx.next_state, ctx.mode
        self.signal = out["signal"].to_numpy(dtype=int, copy=True) * (-1 if reverse else 1)
        self.reused = ctx.start if ctx.next_state is not None else 0
        return out


@dataclass
class _Run:
    start: int
    previous_state: object
    previous_mode: object
    previous_signal: object
    streams: dict
    next_state: object = None
    mode: object = None


@dataclass
class ArrayCheckpoint:
    signature: object = None
    arrays: object = None
    output: object = None
    state: object = None

    def begin(self, arrays, signature, initial):
        n = len(arrays[0])
        start = 0
        if (self.signature == signature and self.arrays is not None
                and 0 < len(self.arrays[0]) <= n
                and all(np.array_equal(a[:-1], b[:len(a)-1], equal_nan=True)
                        for a, b in zip(self.arrays, arrays))):
            start = len(self.arrays[0])-1
        out = np.zeros(n, dtype=int)
        if start:
            out[:start] = self.output[:start]
        return start, out, deepcopy(self.state) if start else initial

    def finish(self, arrays, signature, output, state):
        self.arrays = [np.asarray(a).copy() for a in arrays]
        self.signature, self.output, self.state = signature, output.copy(), deepcopy(state)


def ewm(series, alpha, min_periods, key):
    """Match pandas adjust=False, replaying from before the previous last row."""
    ctx = _active.get()
    if ctx is None:
        return series.ewm(alpha=alpha, adjust=False, min_periods=min_periods).mean()
    from ttrade.factor_incremental import Ewm
    previous = ctx.streams.get(key)
    start = ctx.start
    if (start and previous is not None and len(previous[0]) > start
            and previous[0].iloc[:start].equals(series.iloc[:start])):
        _, values, checkpoint = previous
        state = deepcopy(checkpoint)
        tail = []
        before_last = None
        for i in range(start, len(series)):
            if i == len(series)-1:
                before_last = deepcopy(state)
            tail.append(state.step(float(series.iloc[i])))
        result = pd.concat([values.iloc[:start],
                            pd.Series(tail, index=series.index[start:], dtype=float)])
    else:
        result = series.ewm(alpha=alpha, adjust=False, min_periods=min_periods).mean()
        before_last = Ewm.seed(series.iloc[:-1], alpha, min_periods)
    ctx.streams[key] = (series.copy(), result.copy(), before_last)
    return result
