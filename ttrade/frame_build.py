"""统一的行情构造口径：本地前复权历史 + 原始实时段 → 合并/复权 → 挂衍生列。

用户 2026-12-17：「策略研究页和查看回测，能不能复制实盘引擎的拼接数据，复权，
和回测产生信号的流程 …… 使得策略研究页和查看回测的构造数据的方法使用的函数
和顺序与实盘引擎相同，这样才有两边对比的意义。」

边界（用户确认）：**实盘引擎 `ttrade/strategy_runner.py` 保持不动**，只把研究页
和查看回测改成与引擎同一套函数、同一顺序。这个模块把引擎 `_signal_frame()` +
`_with_aux()` 里「纯数据」的步骤原样复刻出来：

    roll_merge()         ← 等价于 `PortfolioRunner._roll_merge`
    merge_for_signal()   ← 等价于 `_signal_frame` 里 rolled → roll_merge / merge_live
                           + `attrs["roll_space"]`
    attach_aux()         ← 等价于 `_with_aux`（`attach_for_period`，curve_source="tq"）
    build_frame()        ← 合并/复权 → [按配置切片] → 补 trading_day → 挂衍生列

输入约定：`base` 是**纯本地 qfq 帧**（不带实时尾巴、不带 aux 列），`live` 是
**原始实时段**（`bars_from_serial` / `MarketFeed.bars` / `bars_of` 那种只有
OHLCV、原始价、无因子列的帧）。顺序固定为 **先合并/复权，再挂衍生列** ——
挂反了会把实时段补成全 NaN 的因子列，合并入口误判成已复权帧（#410）。
"""

from __future__ import annotations

import math
import time

import numpy as np
import pandas as pd

#: 切换表短缓存（同引擎 `_roll_table` 的 5 秒）
_ROLL_TBL: dict = {}
_ROLL_TBL_TTL = 5.0


# ------------------------------------------------------------------ 纯工具


def td_vec(index) -> pd.DatetimeIndex:
    """K 线时间戳 → 交易日（夜盘 20:00 后归下一个工作日，周末顺延）。

    与 `strategy_runner._td_vec` 同一套规则。
    """
    s = pd.DatetimeIndex(pd.to_datetime(index))
    d = s.normalize()
    night = np.asarray(s.hour >= 20, dtype=bool)
    if night.any():
        d = d + pd.to_timedelta(night.astype(int), unit="D")
    wd = np.asarray(pd.DatetimeIndex(d).weekday)
    add = np.where(wd == 5, 2, np.where(wd == 6, 1, 0))
    if add.any():
        d = d + pd.to_timedelta(add, unit="D")
    return pd.DatetimeIndex(d)


def adj_series_of(rec):
    """由主力切换表算出 `tqfetch.adj_factor_series` 复权因子序列。"""
    if rec is None or getattr(rec, "empty", True):
        return None
    try:
        from ttrade import tqfetch

        r = (rec.sort_values("switch_date")
             if "switch_date" in getattr(rec, "columns", ()) else rec)
        ser = tqfetch.adj_factor_series(r)
        return ser if ser is not None and len(ser) else None
    except Exception:                              # noqa: BLE001
        return None


def contract_on_day(rec, day) -> str:
    """`day` 当天生效的主力合约（含当天换月后的新合约）。"""
    d = str(day or "")[:10]
    if not d or rec is None or getattr(rec, "empty", True):
        return ""
    try:
        ds = pd.to_datetime(rec["switch_date"]).dt.strftime("%Y-%m-%d").tolist()
    except Exception:                              # noqa: BLE001
        return ""
    hit = -1
    for i, x in enumerate(ds):
        if x <= d and (hit < 0 or x >= ds[hit]):
            hit = i
    if hit >= 0:
        return str(rec["new_tq"].iloc[hit] or "")
    return str(rec["old_tq"].iloc[0] or "") if len(ds) else ""


def switch_table(symbol: str, exchange: str, period: str = "",
                 ttl: float = _ROLL_TBL_TTL) -> pd.DataFrame:
    """按周期对齐的主力切换表（带短缓存）。等价引擎 `_roll_table`。"""
    sym, ex = str(symbol or ""), str(exchange or "")
    if not sym or not ex:
        return pd.DataFrame()
    key = (sym, ex, str(period or ""))
    now = time.time()
    hit = _ROLL_TBL.get(key)
    if hit is not None and now - hit[0] < ttl:
        return hit[1]
    rec = pd.DataFrame()
    try:
        from ttrade import tqfetch

        rec = tqfetch.aligned_switch_table(sym, ex, str(period or ""))
    except Exception:                              # noqa: BLE001
        pass
    if rec is None or getattr(rec, "empty", True):
        try:
            from ttrade import tqstore

            rec = tqstore.load_switch(sym, ex)
        except Exception:                          # noqa: BLE001
            rec = pd.DataFrame()
    if rec is None:
        rec = pd.DataFrame()
    if len(_ROLL_TBL) > 400:
        _ROLL_TBL.clear()
    _ROLL_TBL[key] = (now, rec)
    return rec


def switch_between(symbol: str, exchange: str, after) -> bool:
    """`after` 之后（不含）有没有发生过主力换月。等价引擎 `_switch_between`。"""
    try:
        from ttrade import tqstore

        sw = tqstore.load_switch(str(symbol or ""), str(exchange or ""))
    except Exception:                              # noqa: BLE001
        return False
    if sw is None or not len(sw) or "switch_date" not in sw.columns:
        return False
    try:
        ds = pd.to_datetime(sw["switch_date"], errors="coerce").dropna()
        if ds.empty:
            return False
        return bool((ds > pd.Timestamp(after)).any())
    except Exception:                              # noqa: BLE001
        return False


def fill_trading_day(df: pd.DataFrame) -> pd.DataFrame:
    """补 `trading_day` 空值（与引擎 `_fill_trading_day` 逐字一致）。"""
    if df is None or not len(df) or "trading_day" not in df.columns:
        return df
    try:
        miss = pd.isna(df["trading_day"]).to_numpy()
    except (TypeError, ValueError):
        return df
    if not miss.any():
        return df
    out = df.copy()
    try:
        td = pd.to_datetime(out["trading_day"], errors="coerce").to_numpy().copy()
        guess = (pd.DatetimeIndex(out.index)
                 + pd.Timedelta(hours=6)).normalize().to_numpy()
        td[miss] = guess[miss]
        out["trading_day"] = td
    except Exception:                              # noqa: BLE001
        return df
    return out


def fill_amount(df: pd.DataFrame, symbol: str, exchange: str) -> pd.DataFrame:
    """补合并帧里 `amount` 的空值（2026-12-22 用户：补数段成交额因子 NaN）。

    本地历史（Tushare 日线 / `tqdata.load_bars`）带 `amount`；但实时补数段
    `bars_from_serial` / `MarketFeed.bars` 只有 OHLCV + 量仓，**没有这一列**。
    合并后补数段那几行的 `amount` 是 NaN，而 `f_log_amount_20` 用
    `rolling(20, min_periods=20).sum()` —— 窗口里一个 NaN 就把整窗带成 NaN，
    光标停在刚补的那段就显示「成交额20(对数) NaN」，别的因子却正常。

    口径和 `tqdata.load_bars` 完全一致：未复权 close × volume × 合约乘数 / 1e4
    （万元）。补数段是原始价，正好直接能用；本地历史那份是真实成交额，
    **只填空、不覆盖**。乘数反推不到时退 1.0，和 tqdata 的兜底一致。
    """
    if df is None or not len(df):
        return df
    if "volume" not in df.columns or "close" not in df.columns:
        return df
    amt = (pd.to_numeric(df["amount"], errors="coerce")
           if "amount" in df.columns
           else pd.Series(np.nan, index=df.index, dtype=float))
    miss = amt.isna().to_numpy()
    if not miss.any():
        return df
    try:
        from ttrade import specs

        mult = float(specs.multiplier(str(symbol or ""), str(exchange or ""))
                     or 1.0)
    except Exception:                              # noqa: BLE001 - 反推不到退 1
        mult = 1.0
    out = df.copy()
    vol = (pd.to_numeric(out.loc[miss, "volume"], errors="coerce")
           .fillna(0.0).to_numpy(dtype=float))
    px = (pd.to_numeric(out.loc[miss, "close"], errors="coerce")
          .fillna(0.0).to_numpy(dtype=float))
    filled = vol * px * mult / 1e4
    filled[(vol <= 0) | (px <= 0)] = np.nan      # 没成交 / 占位行不硬造数
    if "amount" not in out.columns:
        out["amount"] = np.nan
    out.loc[miss, "amount"] = filled
    return out


# ------------------------------------------------------------------ 合并 / 复权


def _live_roll_table(rec, live, symbol: str, exchange: str, period: str = ""):
    """实时段自己的切换表副本：天勤实时主连可能比切换表**早一根**就换了月。

    2026-12-17 现场（CS 日线 12-14 一根从 2404 掉到 2370）：本地日线（天勤
    DataDownloader）12-14 仍是旧合约 CS2701 收 2438，切换表记 12-15 换月，
    qfq 后 12-14 = 2438 × 0.986054 = 2404；而天勤**实时** `KQ.m@` 日线 12-14
    已经用新合约 CS2703（收 2404）—— 实时段比表早一根。`roll_merge` 把库尾
    那根交给 `merge_live` 用「实时价 × 本地旧因子」覆盖，于是 2404 × 0.986054
    = 2370.5，图上 12-14 一根向下跳。

    做法：拿 `contract_bars` 的日线收盘看实时段在最后一条切换记录之前的日子
    到底属于旧合约还是新合约（实时收盘更贴近新合约、且离旧合约明显更远即为
    新合约），若在 `D` 之前就已按新合约价走，就把最后一条切换记录的日期挪到
    实时段最早的「新合约日」、ratio 按该日前一天两个合约的收盘重算。只用于
    实时段；本地历史的因子仍按 `rec`。识别不出来返回 None（沿用 `rec`）。
    """
    if rec is None or getattr(rec, "empty", True) or live is None or live.empty:
        return None
    if "old_ts" not in getattr(rec, "columns", ()) or "new_ts" not in rec.columns:
        return None
    try:
        from ttrade import tqfetch
        from ttrade import tqstore as S

        rec_s = rec.sort_values("switch_date").reset_index(drop=True)
        last = rec_s.iloc[-1]
        D = pd.Timestamp(last["switch_date"])
        old_ts, new_ts = str(last["old_ts"] or ""), str(last["new_ts"] or "")
        if not old_ts or not new_ts:
            return None
        td = pd.DatetimeIndex(td_vec(live.index))
        cl = pd.to_numeric(live["close"], errors="coerce").to_numpy(dtype=float)
        s = pd.Series(cl, index=td).dropna()
        s = s[s.index < D]
        if s.empty:
            return None
        day_close = s.groupby(level=0).last()
        lo = min(D, day_close.index.max()) - pd.Timedelta(days=25)
        with S.connect(read_only=True) as con:
            cb = con.execute(
                "SELECT contract, trading_day, close FROM contract_bars"
                " WHERE symbol=? AND exchange=? AND period='1d'"
                "   AND contract IN (?,?) AND trading_day BETWEEN ? AND ?"
                "   AND volume > 0",
                [str(symbol), str(exchange), old_ts, new_ts,
                 lo.date(), D.date()],
            ).df()
            if cb.empty:
                return None
            cb["trading_day"] = pd.to_datetime(cb["trading_day"])
            piv = cb.pivot_table(index="trading_day", columns="contract",
                                 values="close", aggfunc="last")
            if old_ts not in piv.columns or new_ts not in piv.columns:
                return None
            d_live = None
            for d, px in day_close.items():
                if d not in piv.index:
                    continue
                oc = float(piv.at[d, old_ts])
                nc = float(piv.at[d, new_ts])
                if not (px > 0 and oc > 0 and nc > 0):
                    continue
                eo = abs(math.log(px / oc))
                en = abs(math.log(px / nc))
                if en <= 0.006 and en < eo:
                    d_live = pd.Timestamp(d)     # 最早的「已是新合约」日
                    break
            if d_live is None:
                return None
            ratio = tqfetch.switch_ratio_near(
                con, str(symbol), str(exchange), old_ts, new_ts, d_live)
        rec2 = rec_s.copy()
        rec2.at[rec2.index[-1], "switch_date"] = d_live
        if ratio:
            rec2.at[rec2.index[-1], "ratio"] = ratio
        return rec2
    except Exception:                              # noqa: BLE001 - 识别不了沿用 rec
        return None


def _live_roll_series(rec, live, symbol: str, exchange: str, period: str = ""):
    """`_live_roll_table` 对应的因子序列（None = 沿用 `rec`）。"""
    rec2 = _live_roll_table(rec, live, symbol, exchange, period)
    if rec2 is None:
        return None
    return adj_series_of(rec2)


def roll_merge(base: pd.DataFrame, live: pd.DataFrame,
               symbol: str, exchange: str, period: str = "",
               rec: pd.DataFrame | None = None):
    """库尾之后跨换月：按切换表的复权因子重新拼接历史 + 实时。

    与引擎 `PortfolioRunner._roll_merge` 同一套实现：
    - 实时段每根按自己的交易日取累计因子（新主力那根 = 1）；
    - 历史段逐根校正到同一锚：`raw × factor / factor(锚)`；
    - 新增段价格乘各自因子，`adj_factor` / `price_scale` 一并写对；
    - 返回 None 表示没有切换表 / 无需折算，调用方退回 `merge_live`。
    """
    try:
        from ttrade.tqlive import merge_live

        if base is None or base.empty or live is None or live.empty:
            return None
        if getattr(live, "attrs", {}).get("live_is_adjusted"):
            return None
        if rec is None:
            rec = switch_table(symbol, exchange, period)
        if rec is None or getattr(rec, "empty", True):
            return None
        try:
            from ttrade import tqfetch as _tq

            rec_align = _tq.aligned_switch_table(
                str(symbol or ""), str(exchange or ""), str(period or ""))
            if rec_align is not None and not rec_align.empty:
                rec = rec_align
        except Exception:                          # noqa: BLE001 - 读不到退回原表
            pass
        ser = adj_series_of(rec)
        if ser is None:
            return None
        from ttrade import tqfetch

        # 实时段自己的因子序列：天勤实时主连可能比切换表早一根（CS 日线 12-14）。
        rec_live = _live_roll_table(rec, live, symbol, exchange, period)
        ser_live = adj_series_of(rec_live) if rec_live is not None else ser
        if ser_live is None:
            ser_live = ser
        fa_live = np.asarray(
            tqfetch.factor_at(ser_live, td_vec(live.index)), dtype=float)
        if not len(fa_live):
            return None
        f_anchor = float(fa_live[-1])
        if not (f_anchor > 0 and math.isfinite(f_anchor)):
            return None
        f_live = fa_live / f_anchor
        # 历史段也用同一份 ser_live：它和 ser 只差最后一条换月记录（提前换月
        # 时 ratio 按真实换月日前一天重算），若历史用 ser、实时用 ser_live，
        # 接缝处会差一个 ratio 的比值（CS 约 0.18%）。
        f_base = np.asarray(
            tqfetch.factor_at(ser_live, td_vec(base.index)), dtype=float) / f_anchor

        base_use = base.copy()
        if "adj_factor" in base_use.columns:
            db_f = pd.to_numeric(base_use["adj_factor"],
                                 errors="coerce").to_numpy(dtype=float)
        else:
            db_f = np.full(len(base_use), np.nan)
        ok = np.isfinite(db_f) & (db_f > 0)
        db_safe = np.where(ok, db_f, 1.0)
        f_db_last = float(db_safe[-1]) if len(db_safe) else 1.0
        if not (f_db_last > 0 and math.isfinite(f_db_last)):
            f_db_last = 1.0
        corr = (f_base * (f_db_last / db_safe) if ok.any()
                else f_base / max(float(f_base[-1]), 1e-12))
        for col in ("open", "high", "low", "close"):
            if col in base_use.columns:
                base_use[col] = (
                    pd.to_numeric(base_use[col], errors="coerce")
                    .to_numpy(dtype=float) * corr)
        base_use["adj_factor"] = f_base
        base_use["price_scale"] = f_base

        merged = merge_live(base_use, live)
        # 库尾那根与实时段重叠时 `merge_live` 用 `base_use` 的旧因子乘实时价；
        # 实时段若已提前换月（`_live_roll_series`），实时价本来就是新合约价，
        # 必须按**实时段自己的因子**落锚，不能再乘旧因子（CS 日线 12-14：
        # 2404 × 0.986054 = 2370.5 的二次缩放）。与未提前换月时 f_live == f_base，
        # 行为不变。
        try:
            ov = merged.index[(merged.index <= base.index[-1])
                              & merged.index.isin(live.index)]
            if len(ov):
                fl = (pd.Series(f_live, index=live.index)
                      .reindex(ov).to_numpy(dtype=float))
                fl = np.where(np.isfinite(fl) & (fl > 0), fl, 1.0)
                for col in ("open", "high", "low", "close"):
                    if col in merged.columns and col in live.columns:
                        merged.loc[ov, col] = (
                            pd.to_numeric(live.loc[ov, col], errors="coerce")
                            .to_numpy(dtype=float) * fl)
                for col in ("adj_factor", "price_scale"):
                    if col in merged.columns:
                        merged.loc[ov, col] = fl
        except Exception:                          # noqa: BLE001
            pass
        tail = np.asarray(merged.index > base.index[-1], dtype=bool)
        if tail.any():
            ft = (pd.Series(f_live, index=live.index)
                  .reindex(merged.index[tail]).to_numpy(dtype=float))
            ft = np.where(np.isfinite(ft) & (ft > 0), ft, 1.0)
            for col in ("open", "high", "low", "close"):
                if col in merged.columns:
                    arr = pd.to_numeric(merged.loc[tail, col],
                                        errors="coerce").to_numpy(dtype=float)
                    merged.loc[tail, col] = arr * ft
            merged.loc[tail, "adj_factor"] = ft
            merged.loc[tail, "price_scale"] = ft
        try:
            d_anchor = td_vec([live.index[-1]])[0]
            anchor = contract_on_day(rec_live if rec_live is not None else rec,
                                     f"{d_anchor:%Y-%m-%d}")
            if anchor:
                merged.attrs["roll_space"] = anchor
        except Exception:                          # noqa: BLE001
            pass
        return merged
    except Exception:                              # noqa: BLE001 - 折算失败退回老路
        return None


def live_since_last(base: pd.DataFrame, live: pd.DataFrame) -> pd.DataFrame:
    """实时段只保留「库尾及之后」：本地已有的历史一律以本地前复权库为准。

    🔴 日线的「实时段」不是几根新 bar（2026-12-17 用户现场：研究页 / 查看回测
    12-04 单根 K 线飞上去，其余全对）：`MarketFeed.bars("1d_tq")` 返回的是天勤
    主连 `KQ.m@` 的**整段历史（两千多根）**。天勤主连在 12-04 就已经用新合约的
    价（≈ 8895），而本地切换表记的换月日是 12-07（12-04 仍是旧合约原始价
    8450、`adj_factor` 1.052712）。`merge_live()` 会把重叠段**整段**用
    「实时价 × 本地因子」覆盖 —— 12-04 那根于是被乘了第二次：8895 × 1.0527
    ≈ 9337（飞上去的单根），误判成「实时价是旧合约原始价」。

    改法：历史比库尾旧的行一律丢掉，只留 `index >= base.index[-1]`（库尾那根
    保留，库里可能是半根快照，要用实时覆盖刷新；严格更晚的照常追加）。
    原始实时段 / 补数段（几根到几十根，起点本来就贴着库尾）不受影响。
    """
    if base is None or getattr(base, "empty", True):
        return live
    if live is None or getattr(live, "empty", True):
        return live
    try:
        if live.index[0] >= base.index[-1]:
            return live
        keep = live[live.index >= base.index[-1]]
        out = keep.copy()
        out.attrs = dict(getattr(live, "attrs", {}) or {})
        return out
    except Exception:                              # noqa: BLE001 - 认不出来按原样
        return live


def merge_for_signal(base: pd.DataFrame, live: pd.DataFrame,
                     symbol: str, exchange: str, period: str = "",
                     *, rolled: bool | None = None,
                     rec: pd.DataFrame | None = None,
                     prefix_cache=None, cfg=None, check_gaps=None) -> pd.DataFrame:
    """按引擎 `_signal_frame` 的顺序把实时段接到本地前复权历史上。

    `rolled=True`（库尾之后跨换月）→ `roll_merge`，折不出来退回 `merge_live`；
    否则 `merge_live`。返回帧带 `attrs["roll_space"]`（价格空间所属合约）。

    进来先用 `live_since_last()` 把实时段裁到「库尾及之后」：日线实时段带的是
    主连整段历史，不许覆盖本地历史（见该函数说明，12-04 单根飞上去）。
    """
    try:
        from ttrade.tqlive import merge_live
    except Exception:                              # noqa: BLE001
        return live if (base is None or getattr(base, "empty", True)) else base
    if base is None or getattr(base, "empty", True):
        return live
    if live is None or getattr(live, "empty", True):
        return base
    live = live_since_last(base, live)
    if live is None or getattr(live, "empty", True):
        return base
    if rolled is None:
        try:
            # 尾巴相等也要判：库尾那根可能还是旧合约（下载的日线），实时那根
            # 已经按新合约走（天勤实时主连提前换月），此时不是「没有新段」。
            rolled = bool(
                live.index[-1] >= base.index[-1]
                and switch_between(symbol, exchange, base.index[-1]))
        except Exception:                          # noqa: BLE001
            rolled = False
    if rolled:
        if prefix_cache is not None:
            prefix_cache.reset()
        merged = roll_merge(base, live, symbol, exchange, period, rec=rec)
        if merged is None or merged.empty:
            merged = merge_live(base, live)
    else:
        if cfg is not None and prefix_cache is not None:
            base = prefix_cache.for_window(base, cfg, check_gaps)
        merged = (prefix_cache.merge(base, live) if prefix_cache is not None
                  else merge_live(base, live))
    try:
        if not getattr(merged, "attrs", {}).get("roll_space"):
            rec_sp = (rec if rec is not None
                      else switch_table(symbol, exchange, period))
            d_sp = td_vec([merged.index[-1]])[0]
            sp = contract_on_day(rec_sp, f"{d_sp:%Y-%m-%d}")
            if sp:
                merged.attrs["roll_space"] = sp
    except Exception:                              # noqa: BLE001
        pass
    return merged


def attach_aux(df: pd.DataFrame, symbol: str, exchange: str, period: str,
               aux_dir: str | None = None) -> pd.DataFrame:
    """挂衍生列（展期 / 期权）：与引擎 `_with_aux` 同一入口、同一天勤源。

    日线同日、分钟隔一交易日 —— 口径只在 `attach_for_period` 里有一份。
    """
    if df is None or not len(df):
        return df
    sym, ex = str(symbol or ""), str(exchange or "")
    if not sym or not ex:
        return df
    try:
        from ttrade.auxdata import attach_for_period
    except Exception:                              # noqa: BLE001
        return df
    attrs = dict(getattr(df, "attrs", {}) or {})
    if not attrs.get("symbol"):
        attrs["symbol"] = sym
    if not attrs.get("exchange"):
        attrs["exchange"] = ex
    try:
        out = attach_for_period(df, sym, ex, str(period or ""), aux_dir,
                                curve_source="tq")
    except Exception:                              # noqa: BLE001
        out = df
    try:
        if attrs:
            out.attrs.update(attrs)
    except Exception:                              # noqa: BLE001
        pass
    return out


def build_frame(base: pd.DataFrame, live: pd.DataFrame | None,
                symbol: str, exchange: str, period: str = "", *,
                cfg=None, live_window: bool = False,
                aux_dir: str | None = None, aux: bool = True,
                prefix_cache=None) -> pd.DataFrame:
    """完整构造一帧：合并/复权 → [按配置切片] → 补 trading_day → 挂衍生列。

    和实盘引擎 `_signal_frame` + `_signal` 里的 `_with_aux` 同顺序。`live` 可以是
    None / 空（只用本地历史）。`cfg` 传 `StrategyConfig` / `BacktestConfig` 时
    用 `replay.window_of(..., live=live_window)` 切段（引擎 live=True 口径）。
    """
    if base is None or getattr(base, "empty", True):
        if live is None or getattr(live, "empty", True):
            return pd.DataFrame() if base is None else base
        base = live.iloc[0:0]
    out = merge_for_signal(base, live, symbol, exchange, period,
                           prefix_cache=prefix_cache, cfg=cfg) \
        if live is not None and len(live) else base
    if cfg is not None:
        try:
            from ttrade import replay

            out = replay.window_of(out, cfg, live=live_window)
        except Exception:                          # noqa: BLE001
            pass
    out = fill_trading_day(out)
    # 补数段只有 OHLCV，合并后 amount 是 NaN ⇒ 成交额类因子整窗 NaN
    out = fill_amount(out, symbol, exchange)
    if aux:
        out = attach_aux(out, symbol, exchange, period, aux_dir=aux_dir)
    return out
