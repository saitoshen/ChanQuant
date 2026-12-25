"""Incremental raw factors for live use. Batch F.raw remains the reference.

Only audited built-ins use bounded history. Unknown/custom/external functions
always use the batch path because their dependencies can live outside the frame.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import hashlib
import importlib
import math

import numpy as np
import pandas as pd

from ttrade import factors as F


# Number of preceding rows required by each audited expression. These are
# deliberately conservative and include the first difference/shift.
_LOCAL = {
    "mom_20": 20, "mom_60": 60, "mom_120": 120, "mom_250": 250,
    "rev_5": 5, "rev_20": 20, "ma_gap_20": 20, "ma_gap_60": 60,
    "ma_slope_20": 30, "breakout_pos": 55, "efficiency": 20,
    "bb_pos_20": 20, "stoch_14": 14, "vol_ratio": 61, "downside_ratio": 21,
    "maxdd_60": 60, "vol_surge": 20, "pv_corr": 21, "illiq": 21,
    "oi_change": 21, "hl_range": 20, "close_pos": 10, "gap": 11,
    "mom_1": 1, "mom_3": 3, "mom_10": 10, "ma_cross_5_20": 20,
    "vol_10": 11, "abs_ret_20": 21, "pos_20": 20, "range_1": 0,
    "vol_ratio_5_20": 20, "oi_change_1": 2, "oi_change_5": 6,
    "turnover_20": 20, "log_amount_20": 20, "vol_change_20": 20,
    "mom_5": 5, "mom_accel": 20, "slope_20": 20, "slope_60": 60,
    "ma_align": 60, "pos_60": 60, "new_high_10": 10,
    "bb_width_20": 20, "bb_width_60": 60, "dev_60": 60,
    "high_ma_gap_20": 20, "vol_5": 6, "vol_surge_5": 5,
    "vol_shrink": 20, "atr_ratio": 21, "range_ratio": 20,
    "vol_price_diverge": 20, "contraction_score": 21, "oi_change_10": 11,
    "oi_vol_ratio": 0, "oi_price_corr_5": 5, "intraday_strength": 0,
    "gap_fill_ratio": 1,
    "oi_chg_5": 6, "oi_chg_20": 21, "oi_z_60": 61,
    "oi_ratio_60": 60, "oi_px_sync_5": 6,
    "ep_ttm": 0, "bp": 0, "sp_ttm": 0, "size_log": 0,
    "stock_turnover_20": 20, "turnover_chg_20": 25, "dv_ttm": 0,
    "circ_ratio": 0, "mf_net_5": 5, "mf_lg_20": 20, "mf_rev_5": 5,
    "concept_count": 0, "board_code": 0, "stock_mom_20": 20,
    "stock_rev_5": 5, "stock_vol_20": 21, "stock_illiq_20": 21,
    "stock_amt_20": 20, "stock_ma_gap_20": 20, "stock_high_52w": 250,
    "stock_ep_pct": 250, "stock_dv_pct": 250, "stock_mv_chg_20": 20,
    "mf_sm_5": 5, "season_cal": 0, "season_cal_mom": 20,
    "roll_yield": 0, "roll_annual": 0, "roll_curv": 0,
    "roll_intraday": 0, "near_oi_share": 0,
    "roll_yield_o3": 0, "roll_annual_o3": 0, "roll_curv_o3": 0,
    "roll_yield_o6": 0, "roll_annual_o6": 0, "roll_curv_o6": 0,
    "iv_atm": 0, "iv_term": 0, "iv_skew": 0, "pcr": 0,
}

_BUILTIN_MODULES = {
    "ttrade.factors", "ttrade.factors_ext", "ttrade.factors_hl",
    "ttrade.factors_hlpoint", "ttrade.factors_intraday",
    "ttrade.factors_stock", "ttrade.factors_seasonal",
}
_DAY = {"vwap_gap", "pv_pos", "range_break", "open_range_break",
        "open_range_break_clip", "intraday_mom", "overnight_gap", "close_drive",
        "trend_window", "quiet_window", "first_hour", "trend_window_dir",
        "quiet_window_dir", "first_hour_dir", "night_ret", "session_spread"}
_DAY_DURATION = {"close_drive", "trend_window", "quiet_window", "first_hour",
                 "trend_window_dir", "quiet_window_dir", "first_hour_dir",
                 "night_ret", "session_spread"}
_SEASON = {"season_avg", "season_ir", "season_rank", "season_gap"}
_FUND = {
    "war_chg_1": ("warehouse", 2), "war_chg_5": ("warehouse", 6),
    "war_oi": ("warehouse", 2), "war_val": ("warehouse", 2),
    "war_pct": ("warehouse", 752), "spot_basis": ("spot_price", 2),
    "spot_basis_chg_5": ("spot_price", 6), "profit_val": ("profit", 2),
    "profit_chg_5": ("profit", 6), "inv_chg_5": ("inventory", 6),
    "inv_val": ("inventory", 2), "inv_pct": ("inventory", 752),
    "mlinv_val": ("inv_ml", 2), "mlinv_chg_5": ("inv_ml", 6),
    "mlinv_pct": ("inv_ml", 752), "mlinv_oi": ("inv_ml", 2),
    "deliv_chg_30": ("delivery", 32), "spot_mom_5": ("spot_price", 6),
    "spot_mom_20": ("spot_price", 21), "warehouse_chg_20": ("warehouse", 21),
    "inventory_yoy": ("inventory", 366), "profit_pct": ("profit", 752),
    "deliv_pct": ("delivery", 62),
}
_SECTOR = {"sector_mom_10", "sector_ret_20", "sector_vol_20",
           "sector_corr_20", "commodity_mom_10", "commodity_vol_20"}
_TRADE = {"roll_change", "roll_change_o3", "roll_change_o6", "roll_main_oi",
          "roll_main_annual", "roll_main_curv", "roll_main_change",
          "roll_main_share", "iv_change", "oi_change_robust", "roll_chg_20"}
_LEG = {"term_slope", "main_oi_share", "term_near_far"}
_GLOBAL_VOL = {"vol_20", "iv_rv"}
_TRADE = {"roll_change", "roll_change_o3", "roll_change_o6", "roll_main_oi",
          "roll_main_annual", "roll_main_curv", "roll_main_change",
          "roll_main_share", "iv_change", "oi_change_robust", "roll_chg_20"}
_LEG = {"term_slope", "main_oi_share", "term_near_far"}
_GLOBAL_VOL = {"vol_20", "iv_rv"}


def _leg_choice(frame, key):
    if key in _LEG:
        fields = ("oi",) if key == "main_oi_share" else ("close",)
        return tuple(next((f"{p}{i}_{field}" for p in ("o6_", "o3_", "c")
                           if f"{p}{i}_{field}" in frame and
                           pd.to_numeric(frame[f"{p}{i}_{field}"], errors="coerce").notna().any()), "")
                     for field in fields for i in (1, 2, 3))
    if key == "roll_chg_20":
        return next((p for p in ("o6_", "o3_")
                     if F._col(frame, p + "1_close").notna().any()), "")
    if key.startswith("roll_main_"):
        for i in (1, 2, 3):
            c, oi = F._col(frame, f"o6_{i}_close"), F._col(frame, f"o6_{i}_oi")
            if (np.isfinite(c) & np.isfinite(oi)).any():
                return "o6_"
        return "o3_"
    return None


def _vol_tail(frame, key, prev, old_frame, start, old_scale, scale):
    # Session clocks are stable. Reuse the prefix verbatim, including IV-RV,
    # unless session settings or the fallback density actually changed.
    prior = prev.iloc[:start]
    if old_scale != scale:
        iv = F._col(old_frame, "iv_near").iloc[:start] if key == "iv_rv" else None
        vol = prior if iv is None else iv - prior
        vol = vol * (scale / old_scale)
        prior = vol if iv is None else iv - vol
    context = max(0, start - 21)
    r = frame["close"].iloc[context:].pct_change().rolling(20, min_periods=20).std(ddof=1)
    tail = r.iloc[start - context:] * scale
    if key == "iv_rv":
        tail = F._col(frame, "iv_near").iloc[start:] - tail
    return pd.concat([prior, tail.replace([np.inf, -np.inf], np.nan)])


def _obv_update(frame, start, old):
    if not start or old is None:
        sign = np.sign(frame["close"].diff()).fillna(0.0)
        return (sign * frame["volume"]).cumsum()
    offset = max(0, start - 1)
    sub = frame.iloc[offset:]
    inc = (np.sign(sub["close"].diff()).fillna(0.0) * sub["volume"]).iloc[start - offset:]
    prior = old.iloc[:start].dropna()
    seed = float(prior.iloc[-1]) if len(prior) else 0.0
    tail = pd.concat([pd.Series([seed]), inc.reset_index(drop=True)], ignore_index=True).cumsum().iloc[1:]
    tail.index = inc.index
    return pd.concat([old.iloc[:start], tail])


def _obv_tail(frame, obv, prev, start):
    context = max(0, start - 20)
    num = obv.iloc[context:].diff(20)
    den = frame["volume"].iloc[context:].rolling(20, min_periods=20).sum()
    tail = F._safe_div(num, den).iloc[start - context:]
    return pd.concat([prev.iloc[:start], tail]).replace([np.inf, -np.inf], np.nan)


def _exdiv_tail(frame, prev, start):
    adj = pd.to_numeric(frame.get("adj_factor", pd.Series(np.nan, index=frame.index)), errors="coerce")
    context = max(0, start - 1)
    jumps = (adj.iloc[context:].pct_change().abs() > 1e-9).iloc[start - context:]
    age = float(prev.iloc[start - 1]) if start else float("nan")
    tail = []
    for jump in jumps:
        age = 0.0 if jump else age + 1
        tail.append(age)
    return pd.concat([prev.iloc[:start], pd.Series(tail, index=frame.index[start:], dtype=float)])


def _fingerprint(series):
    if series is None:
        return b"missing"
    h = pd.util.hash_pandas_object(series, index=True).to_numpy()
    return hashlib.blake2b(h.tobytes(), digest_size=16).digest()


def _external_tokens(frame, keys):
    """Hash the actual cached source values, including historical corrections."""
    from ttrade import factors_ext as X, factors_macro as M

    tokens = {}
    fund = X._edb_pick(X._symbol(frame)) if set(keys) & _FUND.keys() and X._symbol(frame) else {}
    hashes = {}

    def digest(s):
        ident = id(s)
        if ident not in hashes:
            hashes[ident] = _fingerprint(s)
        return hashes[ident]

    for k in keys:
        if k in _FUND:
            tokens[k] = digest(fund.get(_FUND[k][0]))
        elif k in _SECTOR:
            name = ("commodity" if k.startswith("commodity") else
                    "sector_" + str(X._SECTOR_OF.get(X._symbol(frame), "")))
            day = X._day(frame)
            tokens[k] = (digest(X._sector_panel()["idx"].get(name)),
                         len(day) != day.nunique())
        elif k.startswith("macro_") and _kind(k) == "macro":
            code = k[6:]
            s = M._pct_series(code)
            # Empty reads can be transient. Rebuild until data is available.
            tokens[k] = digest(s) if len(s) else object()
            if len(frame) > 1:
                tokens[k] = (tokens[k], frame.index[-1] - frame.index[-2] < pd.Timedelta(hours=20))
    return tokens


def _day_context(frame, start, count):
    days = pd.DatetimeIndex(frame.index).normalize()
    if days.hasnans or not days.is_monotonic_increasing:
        return None
    unique = days[:start + 1].unique()
    return int(days.searchsorted(unique[max(0, len(unique) - count)], side="left"))


def _macro_context(frame, start, key):
    from ttrade import factors_macro as M

    if key[6:] not in M._BUFFER_2_BARS:
        return _day_context(frame, start, 4)
    days = pd.DatetimeIndex(frame.index).normalize()
    if days.hasnans or not days.is_monotonic_increasing:
        return None
    try:
        from ttrade import daylimit
        seen = set()
        for day in reversed(days[:start + 1].unique()):
            seen.add(str(daylimit.trading_day(day.to_pydatetime())))
            if len(seen) >= int(M._BUFFER_2_BARS[key[6:]]) + 1:
                return int(days.searchsorted(day, side="left"))
    except Exception:
        return None
    return 0


def _season_values(frame, keys, dc):
    from ttrade import factors_seasonal as S

    if len(dc) < 250:
        return {k: S._nan(frame) for k in keys}
    tab = S._month_table(dc)
    avg = S._prior(tab, "mean")
    out = {}
    if "season_avg" in keys:
        out["season_avg"] = S._map_back(frame, avg)
    if "season_ir" in keys:
        out["season_ir"] = S._map_back(frame, avg / S._prior(tab, "std").replace(0.0, np.nan))
    if "season_rank" in keys:
        out["season_rank"] = S._map_back(frame, avg.rank(axis=1, pct=True) - 0.5)
    if "season_gap" in keys:
        month = pd.DatetimeIndex(dc.index).to_period("M")
        mtd = dc / dc.groupby(month).transform("first") - 1.0
        elapsed = pd.Series(month, index=dc.index).groupby(month).cumcount() + 1
        frac = (elapsed / float(S.DAYS_PER_MONTH)).clip(0.0, 1.0)
        out["season_gap"] = S._map_daily(frame, mtd) - S._map_back(frame, avg) * S._map_daily(frame, frac)
    return out


def _builtin(key):
    spec = F.FACTORS.get(key)
    if spec is None:
        return False
    fn = spec.func
    module = getattr(fn, "__module__", "")
    return (module in _BUILTIN_MODULES and
            getattr(importlib.import_module(module), getattr(fn, "__name__", ""), None) is fn)


@dataclass
class Ewm:
    """Pandas adjust=False, ignore_na=False, including gaps and min_periods."""
    alpha: float
    min_periods: int = 0
    value: float = float("nan")
    count: int = 0
    old_weight: float = 1.0

    @classmethod
    def seed(cls, s, alpha, min_periods=0):
        a = np.asarray(s, dtype=float)
        valid = np.flatnonzero(np.isfinite(a))
        obj = cls(alpha, min_periods)
        obj.count = len(valid)
        if len(valid):
            obj.value = float(pd.Series(a).ewm(alpha=alpha, adjust=False,
                                               min_periods=0).mean().iloc[-1])
            obj.old_weight = (1.0 - alpha) ** (len(a) - 1 - int(valid[-1]))
        return obj

    def step(self, x):
        valid = math.isfinite(x)
        if valid:
            self.count += 1
        if math.isfinite(self.value):
            self.old_weight *= 1.0 - self.alpha
            if valid:
                if self.value != x:
                    self.value = ((self.old_weight * self.value + self.alpha * x)
                                  / (self.old_weight + self.alpha))
                self.old_weight = 1.0
        elif valid:
            self.value = x
            self.old_weight = 1.0
        return self.value if self.count >= self.min_periods else float("nan")


def _tr(frame, absolute=False):
    prev = frame["close"].shift(1)
    spread = frame["high"] - frame["low"]
    return pd.concat([spread.abs() if absolute else spread,
                      (frame["high"] - prev).abs(),
                      (frame["low"] - prev).abs()], axis=1).max(axis=1)


def _seed(frame, kind):
    if kind in ("atr", "atr_hl"):
        return Ewm.seed(_tr(frame, absolute=kind == "atr_hl"), 1 / 14, 14)
    c = frame["close"]
    if kind == "rsi_14":
        d = c.diff()
        return [Ewm.seed(d.clip(lower=0), 1 / 14, 14),
                Ewm.seed(-d.clip(upper=0), 1 / 14, 14)]
    if kind == "macd_hist":
        a = c.ewm(span=12, adjust=False).mean()
        b = c.ewm(span=26, adjust=False).mean()
        return [Ewm.seed(c, 2 / 13), Ewm.seed(c, 2 / 27),
                Ewm.seed(a - b, 2 / 10)]
    raise KeyError(kind)


def _recursive_tail(frame, kind, state, start):
    values = []
    before_last = None
    c = frame["close"].to_numpy(dtype=float)
    if kind in ("atr", "atr_hl"):
        tr = _tr(frame.iloc[max(0, start - 1):], absolute=kind == "atr_hl").to_numpy(dtype=float)
        tr = tr[start - max(0, start - 1):]
    for j in range(start, len(frame)):
        if j == len(frame) - 1:
            before_last = deepcopy(state)
        x = c[j]
        if kind in ("atr", "atr_hl"):
            v = state.step(float(tr[j - start]))
        elif kind == "rsi_14":
            d = x - c[j - 1] if j else float("nan")
            up = state[0].step(max(d, 0.0) if math.isfinite(d) else float("nan"))
            dn = state[1].step(max(-d, 0.0) if math.isfinite(d) else float("nan"))
            v = 100 - 100 / (1 + up / dn) if dn != 0 else float("nan")
        else:
            dif = state[0].step(x) - state[1].step(x)
            hist = dif - state[2].step(dif)
            v = hist / x if x != 0 else float("nan")
        values.append(v if math.isfinite(v) else float("nan"))
    return pd.Series(values, index=frame.index[start:], dtype=float), before_last


_RECURSIVE = {"rsi_14", "macd_hist"}
_HL_MACD = {"macd_dif", "macd_dea", "macd_hist_chg", "macd_hist_acc",
            "macd_hist_lag1", "macd_funnel_d", "macd_funnel_w", "macd_funnel_m",
            "macd_resonance", "macd_cross_up", "macd_cross_dn",
            "macd_at_trough", "macd_at_peak"}


def _macd_seed(frame, key):
    c = frame["close"]
    states = []
    for fast, slow, _win in _macd_params(key):
        a = c.ewm(span=fast, adjust=False).mean()
        b = c.ewm(span=slow, adjust=False).mean()
        hist = (a - b) - (a - b).ewm(span=9, adjust=False).mean()
        states.append([Ewm.seed(c, 2 / (fast + 1)), Ewm.seed(c, 2 / (slow + 1)),
                       Ewm.seed(a - b, 2 / 10), list(hist.iloc[-13:])])
    return states, float(c.iloc[-1]) if len(c) else float("nan")


def _macd_params(key):
    if key == "macd_funnel_w":
        return [(21, 55, 8)]
    if key == "macd_funnel_m":
        return [(55, 144, 13)]
    if key == "macd_resonance":
        return [(12, 26, 5), (21, 55, 8), (55, 144, 13)]
    return [(12, 26, 5)]


def _macd_tail(frame, key, state, start):
    states, prev_close = state
    values, checkpoint = [], None
    for i in range(start, len(frame)):
        if i == len(frame) - 1:
            checkpoint = deepcopy((states, prev_close))
        close = float(frame["close"].iloc[i])
        parts = []
        for (fast, slow, dea, hist), (_, _, win) in zip(states, _macd_params(key)):
            dif = fast.step(close) - slow.step(close)
            signal = dea.step(dif)
            h = dif - signal
            last = hist[-1] if hist else float("nan")
            last2 = hist[-2] if len(hist) > 1 else float("nan")
            hist.append(h)
            del hist[:-13]
            w = np.asarray(hist[-win:], dtype=float)
            if len(w) < win or not np.isfinite(w).all():
                funnel = 0.0
            else:
                lo, hi = float(w.min()), float(w.max())
                funnel = ((h - lo) / (hi - lo) - (hi - h) / (hi - lo)
                          if hi - lo > 1e-12 else 0.0)
            if key == "macd_dif":
                v = dif / close if close != 0 else float("nan")
            elif key == "macd_dea":
                v = signal / close if close != 0 else float("nan")
            elif key == "macd_hist_chg":
                v = (h - last) / close if close != 0 else float("nan")
            elif key == "macd_hist_acc":
                v = ((h - last) - (last - last2)) / close if close != 0 else float("nan")
            elif key == "macd_hist_lag1":
                v = last / prev_close if prev_close != 0 else float("nan")
            elif key == "macd_cross_up":
                v = float(h > 0 and last <= 0)
            elif key == "macd_cross_dn":
                v = float(h < 0 and last >= 0)
            elif key in ("macd_at_trough", "macd_at_peak"):
                w = np.asarray(hist[-10:], dtype=float)
                valid = len(w) == 10 and np.isfinite(w).all()
                v = float(valid and (h <= w.min() if key == "macd_at_trough" else h >= w.max()))
            else:
                v = funnel
            parts.append(v)
        value = (sum(v * w for v, w in zip(parts, (0.4, 0.4, 0.2)))
                 if key == "macd_resonance" else parts[0])
        values.append(value if math.isfinite(value) else float("nan"))
        prev_close = close
    return pd.Series(values, index=frame.index[start:], dtype=float), checkpoint

# These functions use the same Wilder ATR, supplied to their existing blocks.
_HL_DEV = {"dev_z_20", "dev_z_60", "dev_z_120", "dev_z_agg", "dev_spread"}
_HL_SHADOW = {"up_sh", "dn_sh", "up_sh_atr", "dn_sh_atr", "up_sh_int",
              "dn_sh_int", "shadow_high_z", "shadow_low_z"}
_HL_TREND = {"slope_atr", "r2", "slope_chg_atr", "dist_hi", "dist_lo",
             "ext_hi", "ext_lo", "ch_slope_atr"}
_HL_LEVEL = {"hit_high", "hit_low", "clus_high", "clus_low", "level_high", "level_low"}


def _kind(key):
    spec = F.FACTORS.get(key)
    if (spec is not None and key.startswith("macro_")
            and getattr(spec.func, "__module__", "") == "ttrade.factors_macro"
            and getattr(spec.func, "__name__", "") == "f_" + key):
        return "macro"
    if not _builtin(key):
        return "batch"
    if key in _FUND or key in _SECTOR:
        return "external"
    if key in _RECURSIVE:
        return "recursive"
    if key in _HL_MACD:
        return "macd"
    if key == "atr_pct":
        return "atr_pct"
    if key in _HL_DEV | _HL_SHADOW | _HL_TREND:
        return "hlpoint"
    if key in _HL_LEVEL:
        return "pivot"
    if key in _DAY:
        return "day"
    if key in _SEASON:
        return "season"
    if key in _TRADE or key in _LEG:
        return "trade"
    if key in _GLOBAL_VOL:
        return "global_vol"
    if key in ("obv_slope", "exdiv_days"):
        return "cumulative"
    if key in _LOCAL:
        return "local"
    return "batch"


def _hl_block(frame, atr, key):
    from ttrade import factors_hlpoint as H

    if key in _HL_DEV:
        d, agg, spread = H._dev_block(frame, atr)
        return agg if key == "dev_z_agg" else spread if key == "dev_spread" else d[key]
    if key in _HL_SHADOW:
        return H._shadow_block(frame, atr)[key]
    if key == "ch_slope_atr":
        slope, _, _, _ = H._ols(frame["close"].astype(float), H.CHANNEL_LOOKBACK)
        return H._safe_div(pd.Series(slope, index=frame.index), atr)
    return H._trend_block(frame, atr)[key]


def _hl_lookback(key):
    from ttrade import factors_hlpoint as H

    if key in _HL_DEV:
        return max(H.MA_PERIODS) + H.DEV_ZWIN
    if key in _HL_SHADOW:
        return H.SHADOW_LOOKBACK + H.SHADOW_ZWIN
    if key == "ch_slope_atr":
        return H.CHANNEL_LOOKBACK
    return max(H.EXT_LOOKBACK, H.TREND_LOOKBACK + max(3, H.TREND_LOOKBACK // 2))


def _shadow_degenerate(frame, key):
    """Pandas rolling variance can depend on its accumulated rounding history."""
    from ttrade import factors_hlpoint as H

    h, l, o, c = (frame[k].astype(float) for k in ("high", "low", "open", "close"))
    width = (h - l).where(h > l)
    shadow = ((h - pd.concat([o, c], axis=1).max(axis=1)) / width
              if key == "shadow_high_z" else
              (pd.concat([o, c], axis=1).min(axis=1) - l) / width)
    inner = shadow.rolling(H.SHADOW_LOOKBACK, min_periods=max(3, H.SHADOW_LOOKBACK // 2)).mean()
    roll = inner.rolling(H.SHADOW_ZWIN, min_periods=H.SHADOW_ZWIN)
    span = roll.max() - roll.min()
    return bool((span <= 1e-10).any())


def _pivot_update(frame, start, previous):
    from ttrade import factors_hlpoint as H

    if not start or previous is None:
        return H._pivot_events(frame)
    offset = max(0, start - H.PIVOT_LEFT - H.PIVOT_RIGHT)
    pos, val, kind = H._pivot_events(frame.iloc[offset:])
    pos = pos + offset
    use = pos >= start
    old_pos, old_val, old_kind = previous
    keep = old_pos < start
    return (np.concatenate([old_pos[keep], pos[use]]),
            np.concatenate([old_val[keep], val[use]]),
            np.concatenate([old_kind[keep], kind[use]]))


def _pivot_tail(frame, atr, events, start, keys):
    from ttrade import factors_hlpoint as H

    pos, val, kind = events
    t = np.arange(start, len(frame))

    def steps(k, back):
        p, v = pos[kind == k], val[kind == k]
        ix = np.searchsorted(p, t, side="right") - back
        out = np.full(len(t), np.nan)
        good = ix >= 0
        out[good] = v[ix[good]]
        return out

    ph = np.column_stack([steps("H", j) for j in range(1, H.RECENT_M + 1)])
    pl = np.column_stack([steps("L", j) for j in range(1, H.RECENT_M + 1)])
    pivots = ph[:, 0], pl[:, 0], ph, pl
    block = H._level_from_pivots(frame.iloc[start:], atr.iloc[start:], pivots)
    return {k: block[k].replace([np.inf, -np.inf], np.nan) for k in keys}


class RawFactorCache:
    """One ordered frame stream. Last row may be revised on every call.

    Frame prefix comparison detects historical corrections. Batch factors are
    evaluated on the full frame on every call, including when the frame is
    unchanged, because external inputs may have changed.
    """

    def __init__(self):
        self.frame = None
        self.vol_scale = None
        self.values = {}
        self.checkpoints = {}
        self.atr_streams = {}
        self.functions = {}
        self.days = None
        self.day_mode = None
        self.external = {}
        self.pivots = None
        self.trade_days = None
        self.choices = {}
        self.obv = None
        self.season_days = None
        self.season_close = None
        self.stats = {"local": 0, "recursive": 0, "batch": 0, "rebuild": 0}
        self.last_stats = self.stats.copy()

    def _start(self, frame):
        old = self.frame
        self.rebuild_reason = None
        if old is None or len(old) == 0:
            self.rebuild_reason = "cold"
        elif (not old.index.is_unique or not frame.index.is_unique
              or not frame.index.is_monotonic_increasing):
            self.rebuild_reason = "invalid_index"
        elif len(old) > len(frame):
            self.rebuild_reason = "shorter"
        elif not old.columns.equals(frame.columns):
            self.rebuild_reason = "schema"
        elif any(old.attrs.get(k) != frame.attrs.get(k) for k in ("symbol", "exchange", "period")):
            self.rebuild_reason = "instrument"
        else:
            left, right = old.iloc[:-1], frame.iloc[:len(old) - 1]
            if left.equals(right):
                return len(old) - 1
            if not left.index.equals(right.index):
                self.rebuild_reason = "index_changed"
            else:
                # Only inspect individual columns after the normal exact check fails.
                changed = [str(c) for c in left if not left[c].equals(right[c])]
                self.rebuild_reason = "revision:" + ",".join(changed[:5])
        return 0

    def _atr_update(self, frame, start, kind):
        previous = self.atr_streams.get(kind)
        if start and previous is not None and len(previous[0]) == len(self.frame):
            tail, checkpoint = _recursive_tail(frame, kind, deepcopy(previous[1]), start)
            return pd.concat([previous[0].iloc[:start], tail]), checkpoint
        return (_tr(frame, absolute=kind == "atr_hl").ewm(
            alpha=1 / 14, adjust=False, min_periods=14).mean(),
            _seed(frame.iloc[:-1], kind))

    def compute(self, frame, keys):
        if frame.empty:
            return {k: F.raw(frame, k) for k in keys}
        before = self.stats.copy()
        start = self._start(frame)
        if not start:
            self.stats["rebuild"] += 1
        kinds = {k: _kind(k) for k in keys}
        scale = F._ann_scale(frame) if _GLOBAL_VOL.intersection(keys) else None
        trade_keys = [k for k in keys if kinds[k] == "trade"]
        trade_days = F._trade_day(frame) if trade_keys else None
        choices = {k: _leg_choice(frame, k) for k in trade_keys}
        trade_ok = (bool(start) and self.trade_days is not None
                    and trade_days is not None and trade_days.notna().all()
                    and trade_days.is_monotonic_increasing
                    and self.trade_days.iloc[:-1].equals(trade_days.iloc[:len(self.trade_days) - 1])
                    and self.trade_days.iloc[-1] == trade_days.iloc[start])
        if "obv_slope" in keys:
            self.obv = _obv_update(frame, start, self.obv)
        else:
            self.obv = None
        external_keys = [k for k in keys if kinds[k] in ("external", "macro")]
        external = _external_tokens(frame, external_keys) if external_keys else {}
        season = {}
        if "season" in kinds.values():
            from ttrade import factors_seasonal as S

            days = S._day(frame)
            reusable = (bool(start) and self.season_days is not None
                        and self.season_close is not None and days.notna().all()
                        and days.is_monotonic_increasing
                        and self.season_days.iloc[:-1].equals(days.iloc[:len(self.season_days) - 1])
                        and self.season_days.iloc[-1] == days.iloc[start])
            if reusable:
                first = int(days.searchsorted(days.iloc[start], side="left"))
                tail = S._daily_close(frame.iloc[first:])
                self.season_close = pd.concat([self.season_close.loc[
                    self.season_close.index < days.iloc[first]], tail])
            else:
                self.season_close = S._daily_close(frame)
            self.season_days = days
            season = _season_values(frame, set(keys) & _SEASON, self.season_close)
        else:
            self.season_days = self.season_close = None
        days = mode = None
        day_ok = False
        if "day" in kinds.values():
            from ttrade import factors_intraday as I
            days = I._day(frame)
            mode = (I._intraday(frame),
                    I._bar_dur(frame) if any(k in _DAY_DURATION for k in keys) else None)
            day_ok = (bool(start) and self.days is not None
                      and self.day_mode == mode and days.notna().all()
                      and days.is_monotonic_increasing
                      and self.days.iloc[:-1].equals(days.iloc[:len(self.days) - 1]))
        pivot_keys = [k for k in keys if kinds[k] == "pivot"]
        streams = {}
        if "atr_pct" in kinds.values():
            streams["atr"] = self._atr_update(frame, start, "atr")
        if any(k in ("hlpoint", "pivot") for k in kinds.values()):
            streams["atr_hl"] = self._atr_update(frame, start, "atr_hl")
        self.atr_streams = streams
        atr = streams.get("atr_hl", streams.get("atr", (None, None)))[0]
        pivot_values = {}
        if pivot_keys:
            self.pivots = _pivot_update(frame, start, self.pivots)
            if start:
                pivot_values = _pivot_tail(frame, atr, self.pivots, start, pivot_keys)
        else:
            self.pivots = None
        out = {}
        checkpoints = {}
        for key in keys:
            kind = kinds[key]
            prev = self.values.get(key)
            if (not start or prev is None or len(prev) != len(self.frame)
                    or self.functions.get(key) is not F.FACTORS[key].func):
                start_key = 0
            else:
                start_key = start
            if kind == "season":
                out[key] = season[key]
                self.stats["local"] += 1
            elif kind == "batch":
                out[key] = F.raw(frame, key)
                self.stats["batch"] += 1
            elif not start_key:
                out[key] = F.raw(frame, key)
                if kind == "recursive":
                    checkpoints[key] = _seed(frame.iloc[:-1], key)
                elif kind == "macd":
                    checkpoints[key] = _macd_seed(frame.iloc[:-1], key)
                self.stats["rebuild"] += 1
            elif kind == "local":
                context = max(0, start_key - _LOCAL[key])
                tail = F.raw(frame.iloc[context:], key).iloc[start_key - context:]
                out[key] = pd.concat([prev.iloc[:start_key], tail])
                self.stats["local"] += 1
            elif kind == "recursive":
                tail, cp = _recursive_tail(frame, key, deepcopy(self.checkpoints[key]), start_key)
                out[key] = pd.concat([prev.iloc[:start_key], tail])
                checkpoints[key] = cp
                self.stats["recursive"] += 1
            elif kind == "macd":
                tail, cp = _macd_tail(frame, key, deepcopy(self.checkpoints[key]), start_key)
                out[key] = pd.concat([prev.iloc[:start_key], tail])
                checkpoints[key] = cp
                self.stats["recursive"] += 1
            elif kind == "pivot":
                out[key] = pd.concat([prev.iloc[:start_key], pivot_values[key]])
                self.stats["recursive"] += 1
            elif kind == "trade":
                if trade_ok and choices[key] == self.choices.get(key):
                    first = int(trade_days.searchsorted(trade_days.iloc[start_key], side="left"))
                    # Retain 22 distinct trading days before the changed group.
                    unique = pd.DatetimeIndex(trade_days.iloc[:first + 1]).unique()
                    context = int(trade_days.searchsorted(unique[max(0, len(unique) - 23)], side="left"))
                    sub = frame.iloc[context:]
                    if (F._trade_day(sub).equals(trade_days.iloc[context:])
                            and _leg_choice(sub, key) == choices[key]):
                        tail = F.raw(sub, key).iloc[first - context:]
                        out[key] = pd.concat([prev.iloc[:first], tail])
                        self.stats["local"] += 1
                        continue
                out[key] = F.raw(frame, key)
                self.stats["rebuild"] += 1
            elif kind == "global_vol":
                out[key] = _vol_tail(frame, key, prev, self.frame, start_key,
                                     self.vol_scale or scale, scale)
                self.stats["local"] += 1
            elif kind == "cumulative":
                out[key] = (_obv_tail(frame, self.obv, prev, start_key) if key == "obv_slope"
                            else _exdiv_tail(frame, prev, start_key))
                self.stats["recursive"] += 1
            elif kind == "atr_pct":
                tail = (streams["atr"][0].iloc[start_key:] /
                        frame["close"].iloc[start_key:].replace(0.0, np.nan))
                out[key] = pd.concat([prev.iloc[:start_key], tail]).replace([np.inf, -np.inf], np.nan)
                self.stats["recursive"] += 1
            elif kind == "day":
                # Group transforms can revise earlier bars of the current day.
                # Include the previous day for overnight/range dependencies.
                if day_ok and days.iloc[start_key] == self.days.iloc[-1]:
                    first = int(days.searchsorted(days.iloc[start_key], side="left"))
                    prior = (int(days.searchsorted(days.iloc[first - 1], side="left"))
                             if first else 0)
                    sub = frame.iloc[prior:]
                    sub_days = I._day(sub)
                    compatible = (sub_days.equals(days.iloc[prior:])
                                  and I._intraday(sub) == mode[0]
                                  and (key not in _DAY_DURATION or I._bar_dur(sub) == mode[1]))
                    if compatible:
                        tail = F.raw(sub, key).iloc[first - prior:]
                        out[key] = pd.concat([prev.iloc[:first], tail])
                        self.stats["local"] += 1
                        continue
                out[key] = F.raw(frame, key)
                self.stats["rebuild"] += 1
            elif kind in ("external", "macro"):
                if key in ("sector_vol_20", "sector_corr_20", "commodity_vol_20"):
                    # Rolling variance/correlation can retain rounding history
                    # across constant windows. Keep the reference calculation.
                    out[key] = F.raw(frame, key)
                    self.stats["rebuild"] += 1
                    continue
                count = (4 if kind == "macro" else
                         _FUND[key][1] if key in _FUND else 25)
                context = (_macro_context(frame, start_key, key) if kind == "macro"
                           else _day_context(frame, start_key, count))
                # A changed source invalidates the entire historical result.
                if (context is None or external[key] != self.external.get(key)
                        or self.frame.index[start_key] != frame.index[start_key]):
                    out[key] = F.raw(frame, key)
                    self.stats["rebuild"] += 1
                else:
                    # Rewind the current natural day for day-group transforms.
                    day = pd.DatetimeIndex(frame.index).normalize()
                    first = int(day.searchsorted(day[start_key], side="left"))
                    tail = F.raw(frame.iloc[context:], key).iloc[first - context:]
                    out[key] = pd.concat([prev.iloc[:first], tail])
                    self.stats["local"] += 1
            else:
                context = max(0, start_key - _hl_lookback(key))
                if key in ("shadow_high_z", "shadow_low_z") and _shadow_degenerate(frame.iloc[context:], key):
                    out[key] = _hl_block(frame, atr, key).replace([np.inf, -np.inf], np.nan)
                    self.stats["rebuild"] += 1
                    continue
                tail = _hl_block(frame.iloc[context:], atr.iloc[context:], key)
                tail = tail.iloc[start_key - context:].replace([np.inf, -np.inf], np.nan)
                out[key] = pd.concat([prev.iloc[:start_key], tail])
                self.stats["local"] += 1
        self.frame = frame.copy(deep=True)
        self.vol_scale = scale
        self.values = {k: v.copy() for k, v in out.items() if kinds[k] != "batch"}
        self.checkpoints = checkpoints
        self.functions = {k: F.FACTORS[k].func for k in keys}
        self.days, self.day_mode = days, mode
        self.external = external
        self.trade_days, self.choices = trade_days, choices
        self.last_stats = {k: v - before[k] for k, v in self.stats.items()}
        return out


def coverage():
    """Runtime inventory, including dynamically registered custom factors."""
    return {key: _kind(key) for key in F.FACTORS}


def standardize_cached(raw, window, method, previous=None):
    """Recompute only the affected rolling window; preserve batch semantics."""
    if previous is None:
        return F.standardize(raw, window=window, method=method)
    old, z = previous
    if not 0 < len(old) <= len(raw) or not old.index[:-1].equals(raw.index[:len(old) - 1]):
        return F.standardize(raw, window=window, method=method)
    start = len(old) - 1
    if not old.iloc[:start].equals(raw.iloc[:start]):
        a = old.iloc[:start].to_numpy(dtype=float)
        b = raw.iloc[:start].to_numpy(dtype=float)
        same = (a == b) | (np.isnan(a) & np.isnan(b))
        start = int(np.flatnonzero(~same)[0]) if not same.all() else 0
    context = max(0, start - int(window) + 1)
    tail = F.standardize(raw.iloc[context:], window=window, method=method)
    return pd.concat([z.iloc[:start], tail.iloc[start - context:]])


class FeatureCache:
    """Feature matrix cache for live models, with the batch feature ordering."""

    def __init__(self):
        self.raw = RawFactorCache()
        self.z = {}

    def compute(self, frame, keys, window, method):
        values = self.raw.compute(frame, list(dict.fromkeys(keys)))
        result, next_z = {}, {}
        for key in keys:
            token = (key, int(window), method)
            r = values[key]
            z = standardize_cached(r, window, method, self.z.get(token))
            result[key] = z
            next_z[token] = (r.copy(), z.copy())
        self.z = next_z
        return pd.DataFrame(result, index=frame.index)


def cache_stats(raw_cache):
    """Per-update counters for the existing live profile."""
    result = {}
    if raw_cache and raw_cache.get("fallback_count"):
        result["fallback_count"] = raw_cache["fallback_count"]
        result["last_fallback"] = raw_cache.get("last_fallback")
    for group in (raw_cache or {}).get("groups", {}).values():
        reason = getattr(group["raw"], "rebuild_reason", None)
        if reason:
            key = "reset_" + reason
            result[key] = result.get(key, 0) + 1
        for key, value in group["raw"].last_stats.items():
            result[key] = result.get(key, 0) + value
    return result
