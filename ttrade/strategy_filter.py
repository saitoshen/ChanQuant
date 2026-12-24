"""规则策略 + 按策略过滤（只否决开仓，不干预出场）。

和 `factor_strategy.apply_factor_filter` 并列的另一条过滤通道：

* 因子过滤看的是「另一个指标在开仓那一刻的分数」；
* 策略过滤看的是「策略库里另一条策略的持仓方向」——规则策略要开多时，
  当前时刻必须落在参考策略的**多头持仓时段**（`signal == +1`）；要开空时
  必须落在它的**空头持仓时段**（`signal == -1`）。别的时段一律不开仓。
* 只在开仓那一刻做判断：已经开出来的仓位什么时候平，完全由规则策略自己
  决定，参考策略平仓不会把规则策略的持仓提前打掉。

两条约束由界面下拉框保证、核心层也提供校验函数：

1. 参考策略必须是策略库里**合约品种匹配**的策略；
2. 参考策略的**周期 >= 当前规则策略的周期**（大周期定方向、小周期找入场）。

跨周期对齐直接复用 `factor_strategy.align_to_base` 的截断判据：大周期那一根
只在**收完之后**才允许被小周期看到，绝不会拿还没走完的 bar 瞄未来。
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from . import factor_strategy as fstrat

# 周期从细到粗的档位。日线与天勤日线、2 日与天勤 2 日、周线与天勤周线
# 属于同一档（只是数据源不同），互为「等于」，都满足 >= 的约束。
_PERIOD_RANK: dict[str, int] = {
    "5m": 1,
    "15m": 2,
    "30m": 3,
    "1h": 4,
    "2h": 5,
    "4h": 6,
    "1d": 7,
    "1d_tq": 7,
    "2d": 8,
    "2d_tq": 8,
    "1w": 9,
    "1w_tq": 9,
}


def period_rank(period: str) -> int:
    """周期档位，0 = 不认识。"""
    return int(_PERIOD_RANK.get(str(period or ""), 0))


def period_ge(ref_period: str, rule_period: str) -> bool:
    """参考策略周期 >= 规则策略周期？两个周期都得认得。"""
    a, b = period_rank(ref_period), period_rank(rule_period)
    return a > 0 and b > 0 and a >= b


def candidates(lib: list, key: str, rule_period: str,
               exclude_sid: str = "") -> list:
    """挑出可作为参考策略的库内条目：同品种 + 周期 >= 当前 + 有单品种信号。

    `key` 是品种键（`RB_SHFE` / `AAPL` / `SSE.600000`）。截面策略没有
    「某一个合约的多空持仓」这一说， Machine Learning 又至少要 2 个因子，
    没有可用因子的配置直接不列，免得选中后一算就报错。
    """
    want = str(key or "").strip().upper()
    out = []
    for c in (lib or []):
        sid = str(getattr(c, "sid", "") or "")
        if sid and sid == str(exclude_sid or ""):
            continue
        if getattr(c, "family", "rule") not in ("rule", "factor"):
            continue
        if not period_ge(getattr(c, "period", ""), rule_period):
            continue
        syms = [str(k or "").strip().upper() for k in (c.symbols or [])]
        if want not in syms:
            continue
        if (getattr(c, "family", "") == "factor"
                and str(getattr(c, "factor_mode", "") or "") == "ml"
                and len(getattr(c, "factor_keys", None) or []) < 2):
            continue
        out.append(c)
    return out


def resolve_ref(cfg, key: str = "", rule_period: str = "", lib=None):
    """按 `cfg.strategy_filter_sid` 从**策略库**解析参考策略并做两条硬校验。

    * 没填 sid ⇒ 返回 `None`（这条配置没开按策略过滤）；
    * sid 在库里找不到 / 不含当前品种 / 周期小于当前策略 ⇒ 抛 `ValueError`，
      调用方把人话写进错误提示，**绝不静默按「不过滤」跑**。

    存 sid 而不是整份参考配置：参考策略在库里改了参数，所有引用它的规则策略
    自动跟着变，不需要逐条重存。
    """
    sid = str(getattr(cfg, "strategy_filter_sid", "") or "").strip()
    if not sid:
        return None
    if lib is None:
        from . import strategy_store as SStore
        lib = SStore.library_view()
    ref = next((c for c in (lib or [])
                if str(getattr(c, "sid", "")) == sid), None)
    if ref is None:
        raise ValueError(f"按策略过滤：策略库里找不到参考策略（{sid[:8]}）")
    want = str(key or getattr(cfg, "key", lambda: "")()).strip().upper()
    syms = [str(k or "").strip().upper() for k in (getattr(ref, "symbols", None) or [])]
    if want and want not in syms:
        raise ValueError(f"按策略过滤：参考策略「{ref.title()}」不含品种 {want}")
    rp = str(getattr(ref, "period", "") or "")
    bp = str(rule_period or getattr(cfg, "period", "") or "")
    if bp and not period_ge(rp, bp):
        raise ValueError(f"按策略过滤：参考策略「{ref.title()}」的周期 {rp} "
                         f"小于当前规则策略周期 {bp}")
    return ref


def prepare(cfg, key: str, base_period: str = "",
            base_df: pd.DataFrame | None = None,
            lib=None, frame_loader=None,
            store=None) -> dict | None:
    """回测 / 回放 / 实盘共用的「按策略过滤」备料入口。

    返回的是 `run_rule_with_strategy_filter(**payload)` 可以直接展开的字典；
    没开过滤返回 `None`，条件不满足抛 `ValueError`。
    """
    ref = resolve_ref(cfg, key, base_period, lib=lib)
    if ref is None:
        return None
    bp = str(base_period or getattr(cfg, "period", "") or "1d")
    rp = str(getattr(ref, "period", "") or bp)
    ref_df = load_ref_frame(ref, key, base_period=bp, base_df=base_df,
                            store=store, frame_loader=frame_loader)
    if ref_df is None or ref_df.empty:
        raise ValueError(f"按策略过滤：参考策略「{ref.title()}」在 {key} "
                         f"的 {rp} 周期没有行情数据")

    def _load(p: str):
        if frame_loader is not None:
            return frame_loader(p)
        return load_ref_frame(ref, key, base_period=bp, base_df=base_df,
                              store=store, period=p)

    from . import replay as _rp
    fcfg = _rp.factor_config(getattr(ref, "factor_cfg", {}) or {})
    extra = fstrat.period_frames(
        fcfg, list(getattr(ref, "factor_keys", None) or []), rp, _load,
        extra_keys=list(getattr(fcfg, "trigger_keys", None) or []))
    return {"ref_cfg": ref, "ref_df": ref_df,
            "base_period": bp, "ref_period": rp, "extra": extra}


def load_ref_frame(ref_cfg, key: str, base_period: str = "",
                   base_df: pd.DataFrame | None = None,
                   store=None, frame_loader=None,
                   period: str = "") -> pd.DataFrame | None:
    """读参考策略在**自己周期**上、当前这一个品种的行情。

    同周期直接复用主帧（不重复读盘、口径逐位一致）；跨周期优先走调用方
    给的 `frame_loader`（界面用 `store.local`，实盘用 `tqdata.load_main`），
    都没有时退回默认本地行情仓库。`period` 用来显式指定要读的周期（跨周期
    因子副周期），缺省取参考策略自己的 `period`。
    """
    ref_period = str(period or getattr(ref_cfg, "period", "") or "")
    if ref_period == str(base_period or "") and base_df is not None:
        return base_df
    if frame_loader is not None:
        df = frame_loader(ref_period)
    elif store is not None:
        df = store.local(key, ref_period)
        if df is not None and len(df) and "_" in str(key):
            try:
                from . import frame_build
                sym, _, ex = str(key).rpartition("_")
                df = frame_build.attach_aux(df, sym, ex, ref_period)
            except Exception:                       # noqa: BLE001 - 挂不上按纯行情算
                pass
    else:
        from . import frame_build, replay, tqdata
        sym, ex = replay.split_key(key)
        df = tqdata.load_main(sym, ex, ref_period, adjust="qfq")
        if df is not None and len(df) and sym and ex:
            try:
                df = frame_build.attach_aux(df, sym, ex, ref_period)
            except Exception:                       # noqa: BLE001
                pass
    return df


def reference_cache(signal_cache):
    if signal_cache is None:
        return None
    if signal_cache.reference_cache is None:
        signal_cache.reference_cache = fstrat.FactorSignalCache()
    return signal_cache.reference_cache


def compute_signal_series(ref_cfg, df: pd.DataFrame,
                          base_period: str = "",
                          frame_loader=None,
                          extra: dict[str, pd.DataFrame] | None = None,
                          signal_cache=None) -> pd.Series:
    """算参考策略在 `df`（它自己周期）上的持仓方向序列（+1 / 0 / -1）。

    和策略库里那条策略的回测口径一致：规则策略就跑 `run_strategy`，带因子
    过滤就再叠 `run_rule_with_filter`，因子策略就跑 `run_factor_strategy`。
    **不嵌套按策略过滤**（避免库里互相引用转圈，也避免把一条过滤链悄悄藏在
    另一条过滤链里）。
    """
    if df is None or df.empty:
        return pd.Series(dtype=float, index=getattr(df, "index", None))
    from . import replay as _rp
    from .strategies import run_strategy

    p = str(base_period or getattr(ref_cfg, "period", "") or "1d")
    family = str(getattr(ref_cfg, "family", "rule") or "rule")
    if family == "rule":
        key = getattr(ref_cfg, "rule_key", "")
        params = dict(getattr(ref_cfg, "rule_params", {}) or {})
        reverse = bool(getattr(ref_cfg, "rule_reverse", False))
        if signal_cache is not None:
            from ttrade.rule_incremental import RuleCache
            if signal_cache.rule_cache is None:
                signal_cache.rule_cache = RuleCache()
            base = signal_cache.rule_cache.compute(df, key, params, reverse)
        else:
            base = run_strategy(df, key, params, reverse=reverse)
        sig = base["signal"]
        mode = str(getattr(ref_cfg, "factor_mode", "") or "")
        keys = list(getattr(ref_cfg, "factor_keys", None) or [])
        if mode and keys:
            fc = _rp.factor_config(getattr(ref_cfg, "factor_cfg", {}) or {})
            extra = dict(extra or {})
            if frame_loader:
                for _p, _f in fstrat.period_frames(fc, keys, p, frame_loader).items():
                    extra.setdefault(_p, _f)
            out = fstrat.run_rule_with_filter(
                df, np.asarray(sig, dtype=int), mode, keys, fc,
                extra=extra, base_period=p, signal_cache=signal_cache)
            sig = out.df["signal"]
    elif family == "factor":
        mode = str(getattr(ref_cfg, "factor_mode", "") or "single")
        keys = list(getattr(ref_cfg, "factor_keys", None) or [])
        if not keys:
            return pd.Series(0.0, index=df.index, dtype=float)
        fc = _rp.factor_config(getattr(ref_cfg, "factor_cfg", {}) or {})
        extra = dict(extra or {})
        if frame_loader:
            for _p, _f in fstrat.period_frames(fc, keys, p, frame_loader).items():
                extra.setdefault(_p, _f)
        out = fstrat.run_factor_strategy(
            df, mode, keys, fc, extra=extra, base_period=p, signal_cache=signal_cache)
        sig = out.df["signal"]
    else:
        return pd.Series(0.0, index=df.index, dtype=float)
    v = pd.to_numeric(sig, errors="coerce").fillna(0.0).to_numpy(dtype=float)
    return pd.Series(np.where(v > 0, 1.0, np.where(v < 0, -1.0, 0.0)),
                     index=df.index, dtype=float)


def align_ref_signal(ref_signal: pd.Series, base_index,
                     base_period: str, ref_period: str) -> pd.Series:
    """把参考策略的持仓方向对齐到规则策略的每根 bar 上，绝不前视。

    * 同档周期（含 `1d` 与 `1d_tq`）：时间戳直接对齐，最后已知方向向后填；
    * 参考周期更粗：走 `align_to_base`，大周期 bar 只在收完之后可见
      （`2d` / `1w` 那根还没走完的会被整根丢掉，见那个函数的说明）。

    缺数一律按 0（空仓）处理 —— 参考策略没有持仓，就不该放规则策略开仓。
    """
    idx = pd.DatetimeIndex(base_index)
    if ref_signal is None or not len(ref_signal):
        return pd.Series(0.0, index=idx, dtype=float)
    s = pd.Series(np.asarray(ref_signal, dtype=float),
                  index=pd.DatetimeIndex(ref_signal.index))
    s = s[~s.index.duplicated(keep="last")].sort_index()
    if period_rank(ref_period) == period_rank(base_period):
        got = s.reindex(idx, method="ffill")
        vals = got.to_numpy(dtype=float)
    else:
        vals = fstrat.align_to_base(
            s, idx, base_period=base_period, src_period=ref_period
        ).to_numpy(dtype=float)
    vals = np.where(np.isfinite(vals), vals, 0.0)
    return pd.Series(np.where(vals > 0, 1.0, np.where(vals < 0, -1.0, 0.0)),
                     index=idx, dtype=float)


def apply_strategy_filter(rule_signal, ref_pos, cache=None) -> np.ndarray:
    """只在开仓那一刻按参考策略的持仓方向过滤（-1 / 0 / 1）。

    规则要开多 ⇒ `ref_pos == +1` 才放行；要开空 ⇒ `ref_pos == -1` 才放行。
    已经持仓时只看规则自己的信号（`want != cur` 就平），参考策略何时平仓
    **不**触发出场。规则直接反手（+1 → -1）时，同一根先平后开，新的开仓
    同样要过参考策略这一关。
    """
    r = np.asarray(rule_signal, dtype=float)
    p = np.asarray(ref_pos, dtype=float)
    n = min(len(r), len(p))
    arrays = (r[:n], p[:n])
    if cache is not None:
        start, out, cur = cache.begin(arrays, "strategy", 0)
    else:
        start, out, cur = 0, np.zeros(n, dtype=int), 0
    checkpoint = cur
    for i in range(start, n):
        if i == n-1:
            checkpoint = cur
        v = r[i]
        want = 1 if v > 0 else (-1 if v < 0 else 0)
        ref = p[i]
        ref_dir = 1 if np.isfinite(ref) and ref > 0 else (
            -1 if np.isfinite(ref) and ref < 0 else 0)
        if cur != 0 and want != cur:
            cur = 0
        if cur == 0 and want in (1, -1) and ref_dir == want:
            cur = want
        out[i] = cur
    if cache is not None:
        cache.finish(arrays, "strategy", out, checkpoint)
    return out


def run_rule_with_strategy_filter(
    df: pd.DataFrame,
    rule_signal,
    ref_cfg,
    ref_df: pd.DataFrame | None = None,
    base_period: str = "",
    ref_period: str = "",
    frame_loader=None,
    extra: dict[str, pd.DataFrame] | None = None,
    ref_signal: pd.Series | None = None,
    signal_cache=None,
) -> fstrat.FactorOutcome:
    """规则策略 + 按策略过滤（与 `run_rule_with_filter` 同一返回类型）。

    返回 `FactorOutcome(pack=None)`：`df` 里带着过滤后的 `signal`、原始
    `rule_signal` 和对齐后的 `ref_pos`，并扔掉 K 线内那一族列，让回测与实盘
    都走「收盘定信号」这条唯一的通道。
    """
    rp = str(ref_period or getattr(ref_cfg, "period", "") or base_period)
    bp = str(base_period or "1d")
    if ref_df is None:
        ref_df = load_ref_frame(ref_cfg, "", bp, base_df=df,
                                frame_loader=frame_loader)
    ref_cache = reference_cache(signal_cache)
    ref_sig = (ref_signal if ref_signal is not None else
               compute_signal_series(ref_cfg, ref_df, base_period=rp,
                                     frame_loader=frame_loader, extra=extra,
                                     signal_cache=ref_cache))
    ref_aligned = align_ref_signal(ref_sig, df.index, bp, rp)
    if signal_cache is not None and signal_cache.strategy_filter_cache is None:
        from ttrade.rule_incremental import ArrayCheckpoint
        signal_cache.strategy_filter_cache = ArrayCheckpoint()
    filtered = apply_strategy_filter(rule_signal, ref_aligned.to_numpy(),
                                     signal_cache.strategy_filter_cache if signal_cache else None)
    if signal_cache is not None:
        from ttrade.rule_incremental import terminal_holding
        signal_cache.held_bars = terminal_holding(filtered)

    out = df.copy()
    _drop = [c for c in ("entry_long", "entry_short", "exit_long", "exit_short",
                         "stop_dist") if c in out.columns]
    if _drop:
        out = out.drop(columns=_drop)
    out["rule_signal"] = np.asarray(rule_signal, dtype=int)
    out["ref_pos"] = ref_aligned
    out["signal"] = filtered
    _prev = np.r_[0, filtered[:-1]]
    _why = np.empty(len(filtered), dtype=object)
    _why[:] = ""
    for i in range(len(filtered)):
        cur = int(filtered[i])
        if cur == 0 or cur == int(_prev[i]):
            continue
        _why[i] = f"规则 + 策略过滤（{'做多' if cur > 0 else '做空'}）"
    out["entry_note"] = _why
    out["exit_note"] = ""

    from . import tqdata
    label = f"{getattr(ref_cfg, 'title', lambda: str(ref_cfg))()}（{tqdata.PERIOD_LABEL.get(rp, rp)}）"
    base = int(np.abs(np.diff(np.asarray(rule_signal, dtype=int))).sum())
    kept = int(np.abs(np.diff(filtered)).sum())
    notes = [f"参考策略 {label} 的持仓方向只在开仓时过滤",
             f"规则信号变动 {base} 次 → 策略过滤后 {kept} 次"]
    return fstrat.FactorOutcome(df=out, pack=None, label=label, notes=notes)
