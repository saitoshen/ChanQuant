"""Trading-day conversions shared by research, live signals and model fitting."""
from functools import lru_cache

import pandas as pd


# Replay historically uses one observation per date on daily and coarser data.
_DAILY = dict.fromkeys(("1d", "1d_tq", "2d", "2d_tq", "1w", "1w_tq"), 1.)


def with_period(df, period="", symbol="", exchange=""):
    """Do not attach a strategy's metadata to a shared market frame in place."""
    meta = {k: v for k, v in (("period", period), ("symbol", symbol), ("exchange", exchange))
            if v and df.attrs.get(k) != v}
    if meta:
        df = df.copy(deep=False)
        df.attrs.update(meta)
    return df


@lru_cache(maxsize=512)
def _slots(ranges, minutes, group, mode):
    # Group source bars in trading order (night before day), matching tqdata.merge_bars.
    slots = set()
    for start, end in ranges:
        if end <= start:
            end += 1440
        for m in range(start // minutes * minutes, end, minutes):
            slots.add((m + 240) % 1440 - 240)
    ordered = sorted(slots)
    if group == 1:
        return frozenset(ordered)
    ends = set()
    count = 0
    for i, m in enumerate(ordered):
        count += 1
        if (count == group or i + 1 == len(ordered)
                or (mode == "session" and ordered[i + 1] != m + minutes)):
            ends.add(m)
            count = 0
    return frozenset(ends)


def _grid(frame, period, key=""):
    from ttrade import symbols_info, tqdata

    attrs = getattr(frame, "attrs", {})
    symbol, _, exchange = str(key).rpartition("_")
    symbol = attrs.get("symbol") or symbol
    exchange = attrs.get("exchange") or exchange
    if not symbol or not exchange:
        return None
    source, group = tqdata.PERIODS.get(period, ("", 1))
    if source not in ("5m", "1h"):
        return None
    ranges = symbols_info.session_ranges(symbol, exchange)
    if not ranges:
        return None
    mode = tqdata.resample_mode() if group > 1 else ""
    return _slots(tuple(map(tuple, ranges)), 5 if source == "5m" else 60, group, mode)


def _observed(index):
    """Fallback for imported data without session metadata. Ignore partial endpoints."""
    if not isinstance(index, pd.DatetimeIndex) or len(index) < 2:
        return 1.
    counts = index.normalize().value_counts(sort=False)
    if len(counts) < 2:
        return 1.
    if len(counts) > 2:
        counts = counts.iloc[1:-1]
    return float(counts.mode().iloc[-1])


def bars_per_day(data, period=""):
    period = period or getattr(data, "attrs", {}).get("period", "")
    if period in _DAILY:
        return _DAILY[period]
    if isinstance(data, (pd.DataFrame, pd.Series)):
        slots = _grid(data, period)
        if slots:
            return float(len(slots))
        data = data.index
    return _observed(data)


def panel_density(frames, period="", index=None):
    """One panel row per distinct time, including staggered and overnight sessions."""
    if period in _DAILY:
        return _DAILY[period]
    union = set()
    missing = False
    for key, df in frames.items():
        if df is None or not len(df):
            continue
        p = period or df.attrs.get("period", "")
        if p in _DAILY:
            return _DAILY[p]
        slots = _grid(df, p, key)
        if slots:
            union.update(slots)
        else:
            missing = True
    if union and not missing:
        return float(len(union))
    if index is None:
        for df in frames.values():
            if df is not None and len(df):
                index = df.index if index is None else index.union(df.index)
    return _observed(index)
