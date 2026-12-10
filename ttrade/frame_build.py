"""信号帧的**唯一装配入口** —— 实盘引擎 / 策略研究页 / 查看回测共用这一份。

## 为什么要有这个模块（2026-12-09 用户，第三次提同一个病）

「策略研究页和查看回测两个可以看策略图形信号和统计的地方，和策略实盘引擎的
机制不一样，主要是数据获取和加载方式等，导致经常信号不一致。」

那个判断是对的，而且能指出具体分叉点。在此之前三处各写一套：

| 动作 | 实盘引擎 `strategy_runner` | 研究页 `DataStore.get` | 查看回测 `replay.run` |
|---|---|---|---|
| 读历史 | `tqdata.load_main(adjust="qfq")` | `load_main` + 自己判周期挂衍生列 | 拿 DataStore 那份 |
| 柜台源补数 | `_base_segment` + `_attach_base`（天勤补库尾→T） | 无（`_with_live_tail` 另一套） | 无 |
| 挂衍生列 | `attach_for_period(curve_source="tq")` | 自己判 `curve_source_of(period)` | 有（DataStore 挂过） |
| 日内现算 | `_overlay_live_aux` 只覆末根 | 另一份实现 | 无 |
| 切窗口 | `replay.window_of(cfg, live=True)` | 自己切片 | `replay.window_of(cfg)` |
| 帧可信度 | 帧尾闸 / 缺 bar 闸 / 跨换月闸 ⇒ 降级 | **没有** | 不适用 |

每一格差异都能对上过历史事故：展期因子差一天（棕榈油）、复权口径不同（换月
假跳空）、窗口错开一根（手数对不上）、残帧播种理论仓（SBBox 双开 44 手）。
靠「改一处、记得同步另两处」是治不住的 —— 这次把它们收进一个函数。

## 三条入口的区别（只允许这几条）

    build_frame(req)                    # 只装配 + 校验，不算信号
        ↑
        ├─ 实盘引擎：`live=True, need_feed=True`   → 发单
        ├─ 研究页「启动实时」：`live=True`         → 只画图 + 算末根信号
        └─ 查看回测：`live=False`                 → 全段回测

`live` 只影响**两件事**：① `replay.window_of` 忽略 `bt_end`（实盘不认终点）；
② 是否要求「帧尾到此刻该到的 bar」（回测的末根是历史，没有这个要求）。
其余全部相同 —— 数据、补数、衍生列、窗口、可信度判据都是同一段代码。

## 卡顿（用户 2026-12-09 特别点出的）

`build_frame()` 是**纯 CPU + 本地 IO**，不打网络、不碰 Qt，所以可以整体丢进
线程池。研究页/回测用 `FrameWorker`（`QThreadPool`）跑它，主线程只收结果；
实时推送来时如果上一帧还在算，直接丢掉这一帧（实时图只关心最新那帧）。
详见 `gui/frame_job.py`。
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field

import pandas as pd

from ttrade import barclock, tqdata, tqstore
from ttrade.tqlive import merge_live

#: 总开关。默认走新的公共装配；置 `CHANQUANT_FRAME_BUILD=0` 可以整条退回
#: 旧实现（实盘回落 `_signal_frame_legacy`、研究页回落老路径）。
#: 留这个开关是为了两面：① 自检二分时能排除新路径；② 上线后万一有品种装配
#: 异常，用户一个环境变量就能回到旧行为，不必回滚代码。
USE_FRAME_BUILD = os.environ.get("CHANQUANT_FRAME_BUILD", "1") != "0"

#: 帧状态。**只有 OK 的帧能拿去算信号 / 下单**，其余都是降级帧（保留原仓）。
OK = "ok"
#: 本地历史太旧、和实时段接不上（中间断了一截）
GAP = "gap"
#: 缺交易日 / 同日内缺 bar
HOLE = "hole"
#: 帧尾落后于「此刻该到的 bar」（残帧，冷启动最容易撞）
LATE = "late"
#: 库尾之后跨了换月，复权因子要重刷
SWITCH = "switch"
#: 完全没有本地历史
NO_HISTORY = "no_history"


@dataclass
class FrameReq:
    """装配一帧要的全部参数。纯数据，可以跨线程传。"""

    symbol: str
    exchange: str
    period: str
    #: 实时段（天勤序列 / 柜台补数段）。`None` = 纯历史帧（回测、离线统计）。
    live: pd.DataFrame | None = None
    #: 这条路径是不是「实盘」：只影响 ① `window_of(live=)` ② 要不要判帧尾落后
    live_mode: bool = False
    #: 要不要用基础行情（天勤）补「库尾 → T」那一段。柜台源才需要
    need_feed: bool = True
    #: 行情源对象（`MarketFeed`）。`None` = 没有基础行情可借
    feed: object | None = None
    #: 这条帧属于哪个策略 / 哪个页面 —— 只用于日志措辞和缓存键
    tag: str = ""
    #: 展期 / 期权数据的来源（`tq` / `tushare`）。`None` = 按周期推断
    curve_source: str | None = None
    #: 期权的实时现算快照（只覆盖末根）。空 = 不用现算
    aux_snapshot: dict | None = None


@dataclass
class Frame:
    """装配结果。**信号只能从 `df` 算，`status` 不是 OK 时不许算。**"""

    df: pd.DataFrame
    status: str = OK
    #: 给用户看的一句话（写进日志 / 状态栏）
    note: str = ""
    #: 诊断：本地历史多少根、实时段多少根
    n_base: int = 0
    n_live: int = 0
    #: 这次装配是不是「读了新库」（缓存失效），供上层决定要不要重算全段
    reloaded: bool = False
    #: 装配耗时（秒）。研究页/回测据此判断要不要限流
    cost: float = 0.0
    extra: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status == OK and self.df is not None and not self.df.empty


# ---------------------------------------------------------------- 缓存
#
# 历史那一份（前复权 + 衍生列）三处都用、一天只变一次（补库才变）。
# 键里带**库文件 mtime**，补完库自动失效 —— 这就是「补完了信号还是老样子，
# 得重启程序」那个老毛病的解法。进程内共享，三处读同一份。

_HIST: dict[tuple, tuple] = {}
#: 缓存**条数**上限。以前只有这一道，够不够全看品种周期组合。
_HIST_MAX = 8
#: 缓存**总行数**上限（2026-12-09）。5m 十年是 16~17 万行，8 个品种就是
#: 一百多万行 DataFrame 常驻 —— 自检里连续装十几个品种会把内存顶到 1.3GB，
#: 之后 Qt 的布局 / 字体量测在这种压力下慢到像卡死（第 190 项现场）。
#: 超了就从最早的开始丢：命中率不重要，重新读一次是秒级，而 OOM 是致命的。
_HIST_ROWS_MAX = 600_000


def _db_stamp() -> float:
    """天勤库文件的 mtime。没有库 = 0（每次都当「需要读」）。"""
    try:
        import os

        path = tqstore.db_path()
        return os.path.getmtime(path) if path and os.path.exists(path) else 0.0
    except Exception:                   # noqa: BLE001
        return 0.0


def clear_cache() -> None:
    """清掉历史缓存（补库 / 换品种后想强制重读时用）。"""
    _HIST.clear()


def _load_history(req: FrameReq) -> tuple[pd.DataFrame, bool]:
    """前复权历史（含衍生列）。返回 `(df, 是否新读)`。"""
    from ttrade.auxdata import attach_for_period, curve_source_of

    src = req.curve_source or curve_source_of(req.period)
    key = (req.symbol, req.exchange, req.period, src)
    stamp = _db_stamp()
    hit = _HIST.get(key)
    if hit is not None and hit[0] == stamp:
        return hit[1], False
    df = tqdata.load_main(req.symbol, req.exchange, req.period, adjust="qfq")
    if df is None or df.empty:
        return pd.DataFrame(), True
    # 🔴 衍生列**只能**走 `attach_for_period`：日线同日、分钟隔一个交易日。
    # 三处各写一遍的结果是「回测吃当天期限结构、实盘吃昨天的」，展期因子差一天，
    # 分数直接分叉（2026-11-20 棕榈油：回测空仓、实盘还持 2 手空单）。
    try:
        df = attach_for_period(df, req.symbol, req.exchange, req.period,
                               curve_source=src)
    except Exception:                   # noqa: BLE001 - 挂不上也要能算信号
        pass
    _HIST[key] = (stamp, df)
    # 先按条数收，再按总行数收（FIFO：`dict` 保序，最老的在前）
    while len(_HIST) > _HIST_MAX:
        _HIST.pop(next(iter(_HIST)))
    while sum(len(v[1]) for v in _HIST.values()) > _HIST_ROWS_MAX and len(_HIST) > 1:
        _HIST.pop(next(iter(_HIST)))
    return df, True


# ---------------------------------------------------------------- 补数段


def _base_segment(req: FrameReq, base: pd.DataFrame) -> tuple[pd.DataFrame, str]:
    """柜台源：基础行情（天勤）里「库尾及之后」那一段，给 `merge_live` 当基底。

    **不写库、不重读、不碰 DuckDB 锁** —— 从内存里切一段接上（2026-12-01 用户）。

    三条守卫（任一不过就返回空表，退回「只用本地库」并给出原因）：
    ① 基础行情没连上 / 没订上这个合约；
    ② 库尾之后发生过换月（内存补一段会在接缝造假跳空，只能写库重算因子）；
    ③ 补数段和库尾重叠处价格对不上（`SHADOW_PX_TOL`）。
    """
    if base is None or base.empty or not req.need_feed:
        return pd.DataFrame(), ""
    feed = req.feed
    if feed is None:
        return pd.DataFrame(), ""
    try:
        if not feed.base_ready():
            return pd.DataFrame(), "基础行情（天勤）未就绪 —— 历史只到本地库为止"
    except Exception:                   # noqa: BLE001
        return pd.DataFrame(), ""
    from ttrade.tqsdk_symbols import trade_symbol

    tq = trade_symbol(req.symbol, req.exchange)
    src, _n = tqdata.PERIODS.get(req.period, (req.period, 1))
    dur = barclock.rt_sec(src)
    try:
        ser = feed.peek_base_kline(tq, dur)
    except Exception:                   # noqa: BLE001
        ser = None
    if ser is None or not len(ser):
        return pd.DataFrame(), "基础行情（天勤）还没回填这个合约的 K 线"
    from ttrade.tqlive import bars_from_serial

    seg = bars_from_serial(ser, src)
    if seg is None or seg.empty:
        return pd.DataFrame(), ""
    seg = seg[seg.index >= base.index[-1]]
    if seg.empty:
        return pd.DataFrame(), ""
    # ③ 重叠处价格对不上（切换表还没刷到新换月）
    try:
        from ttrade.tqdata import SHADOW_PX_TOL

        overlap = seg.index.intersection(base.index)
        if len(overlap):
            a = float(seg.loc[overlap[0], "close"])
            b = float(base.loc[overlap[0], "close"])
            if b and abs(a - b) / b > SHADOW_PX_TOL:
                return pd.DataFrame(), (
                    f"基础行情与库尾价差 {abs(a - b) / b:.2%}"
                    f"（{a:g} vs {b:g}）—— 疑似换月未刷新，本根只用本地库")
    except Exception:                   # noqa: BLE001
        pass
    return seg, ""


# ---------------------------------------------------------------- 校验


def _holes(merged: pd.DataFrame, base: pd.DataFrame) -> list:
    """合并帧里缺的**交易日**（跨日断口）。"""
    try:
        from ttrade.tqdata import hole_days

        return list(hole_days(merged) or [])
    except Exception:                   # noqa: BLE001
        return []


def _missing_inside(merged: pd.DataFrame, period: str, exp,
                    symbol: str, exchange: str) -> list:
    """最近几根里，**交易时段内**该有却没有的 bar 起点（同日内部的缝）。

    `hole_days()` 按交易日判，抓不到「库里一段 + 补数段一段、中间空几根」。
    这种残帧上算出来的 signal 和回测（库补齐后）不是一回事，拿它播种理论仓就是
    「重启一次盘面全错」（2026-12-09 SBBox）。

    🔴 判据必须**按交易时段**，不能拿「最近几个自然日的时刻并集」当模板：某个
    自然日有没有 00:00 取决于前一晚开不开夜盘（周日夜盘不开 ⇒ 周一凌晨没有）。
    三条过滤把「本来就没有」挡在外面：
      - 周末自然日不算；
      - 凌晨那几根看前一晚（`barclock.night_dead`）；
      - 空档超过 48 个周期不判（长假 / 停牌，不是补数漏了一段）。
    """
    sec = barclock.rt_sec(period)
    if sec <= 0 or merged is None or len(merged) < 3:
        return []
    try:
        from ttrade import symbols_info

        if not symbols_info.session_ranges(symbol, exchange):
            return []
    except Exception:                   # noqa: BLE001
        return []
    idx = merged.index if exp is None else merged.index[merged.index <= exp]
    if len(idx) < 3:
        return []
    step = pd.Timedelta(seconds=sec)
    out: list = []
    for t1, t2 in zip(idx[-25:-1], idx[-24:]):
        gap = t2 - t1
        if gap <= step * 1.5 or gap > step * 48:
            continue
        t = t1 + step
        while t < t2:
            if t.weekday() < 5 and _in_session(t, symbol, exchange, sec) \
                    and not barclock.night_dead(t):
                out.append(t)
            t += step
    return out


def _in_session(t, symbol: str, exchange: str, sec: int) -> bool:
    """`t` 这一根该不该存在 —— **按周期分开判**。

    🔴 `barclock.has_session()` 是给 **1h** 写的：1h 按钟表整点切，起点可以落在
    休市里（上期所 13:00 那根只含 13:30-14:00），所以它判「这一小时与时段有交集」。
    拿它判 5m 就会把午休 11:30~13:30 里的每一根都当成「该有却没有」——
    I 5m 实测被判缺 11 根（12:35…13:25），而那段本来就不交易。

    ≤1h 的周期：起点必须**落在某个时段内**（夜盘跨零点的 `(a, b)` 把 `b` 折到
    +1440 再比）。1h 及以上仍走 `has_session`。
    """
    try:
        ts = pd.Timestamp(t)
        if sec >= 3600:
            return barclock.has_session(ts, symbol, exchange)
        from ttrade import symbols_info

        m = ts.hour * 60 + ts.minute
        for a, b in symbols_info.session_ranges(symbol, exchange) or []:
            end = b if b > a else b + 1440
            if any(a <= mm < end for mm in (m, m + 1440)):
                return True
        return False
    except Exception:                   # noqa: BLE001
        return True


# ---------------------------------------------------------------- 装配


def build_frame(req: FrameReq) -> Frame:
    """**唯一**的装配入口。纯函数式：不打网络、不碰 Qt，可丢线程池。

    流程固定为这七步，三处调用方都别自己再拼：

    1. 读前复权历史（带衍生列，进程内按库 mtime 缓存）；
    2. 柜台源 ⇒ 用基础行情（天勤）补「库尾 → T」（只在内存里，不写库）；
    3. 合成目标周期（15m/30m/2h/4h 在**补数之后**合成，切点才落在交易日第一根）；
    4. 跨换月守卫（库尾之后有换月 ⇒ 复权因子待重刷，本根不算）；
    5. `merge_live(历史, 实时段)`；
    6. 三道可信度闸：缺交易日 / 帧尾落后 / 同日内缺 bar；
    7. `replay.window_of(..., live=req.live_mode)` 切窗口 + 补 `trading_day`。

    任何一步不过 ⇒ 返回 `status != OK` 的 Frame（`df` 可能是空表），
    调用方**不许**拿它算信号。这样「研究页显示 +1、实盘显示 0」就不可能再出现。
    """
    t0 = time.monotonic()
    base, reloaded = _load_history(req)
    if base is None or base.empty:
        return Frame(pd.DataFrame(), NO_HISTORY,
                     f"没有本地历史（{req.symbol}_{req.exchange} {req.period}）",
                     cost=time.monotonic() - t0)
    n_base = len(base)
    live = req.live
    if live is None:
        live = pd.DataFrame()

    # ② 柜台源补数（天勤：库尾 → T）
    note_parts = []
    seg, why = _base_segment(req, base)
    if why:
        note_parts.append(why)
    if seg is not None and not seg.empty:
        if live.empty:
            live = seg
        else:
            # 🔴 柜台序列历史段带 `live_is_adjusted`，基础行情是原始价 —— 合并后
            # 必须**不带**这个标记，否则下次 `merge_live` 不会乘 base 的因子，
            # 换月跳空会被当真实跌幅算进因子
            live = merge_live(seg, live)
            live.attrs.pop("live_is_adjusted", None)
    if not live.empty:
        # ③ 先补数再合成目标周期（切点必须落在交易日第一根）
        n = tqdata.PERIODS.get(req.period, (req.period, 1))[1]
        if n > 1:
            keep_adj = bool(live.attrs.get("live_is_adjusted", False))
            live = tqdata.resample(live, n)
            if keep_adj:
                live.attrs["live_is_adjusted"] = True

    if live is None or live.empty:
        # 🔴 **没有实时 bar 不等于帧坏了**（2026-12-10 用户现场：截面对冲策略
        # 大面积仓位不一致）。日线一天只有一根，订阅回填也常常晚几分钟 ——
        # 旧实现 `_signal_frame` 在这里是 `if live.empty: return live`（返回空表，
        # 由调用方跳过），**不判降级**；我改成 GAP 之后，日线策略在「实时段还没
        # 回填」那一刻被整条判成不可用，截面腿只好退到 `_cross_history_only`
        # （库尾为止），另一条腿可能带着实时 bar —— 各腿末根时间不齐，截面排序
        # 整篮错位，账户和理论就对不上了。
        #
        # 正确语义：没有实时段时，**纯历史帧本身就是可用的**（它就是"到库尾"的
        # 那份行情）。只要历史非空、内部没断口，就按 OK 交出去。
        live = pd.DataFrame()

    # ④ 跨换月守卫
    if not live.empty and _crossed_switch(base, live, req.symbol, req.exchange):
        return Frame(pd.DataFrame(), SWITCH,
                     "库尾之后有换月，复权因子待重刷，本根不算信号 "
                     f"（本地止于 {base.index[-1]:%m-%d %H:%M}）",
                     n_base=n_base, n_live=len(live), reloaded=reloaded,
                     cost=time.monotonic() - t0)

    # ⑤ 拼帧
    if live.empty:
        merged = base
    elif live.index[0] > base.index[-1]:
        return Frame(pd.DataFrame(), GAP,
                     f"本地历史与实时段接不上（本地止于 "
                     f"{base.index[-1]:%m-%d %H:%M}）",
                     n_base=n_base, n_live=len(live), reloaded=reloaded,
                     cost=time.monotonic() - t0)
    else:
        if live.index[0] < base.index[0]:
            live = live[live.index >= base.index[0]]
        merged = merge_live(base, live)

    # ⑥ 可信度闸
    miss = _holes(merged, base)
    if miss:
        return Frame(pd.DataFrame(), HOLE,
                     f"K 线缺 {len(miss)} 个交易日"
                     f"（{miss[0]:%m-%d}~{miss[-1]:%m-%d}），先补历史再算信号",
                     n_base=n_base, n_live=len(live), reloaded=reloaded,
                     cost=time.monotonic() - t0)
    exp = None
    # 🔴 `exp` 必须在外面先定成 None：`_missing_inside` 下面无条件读它，
    # 「没有实时段」那条路根本不会进这个 if —— 不预置就是 NameError
    # （2026-12-10 改 live 语义时踩的）
    exp = None
    if req.live_mode and not live.empty:
        try:
            exp = barclock.expected_last_bar(req.symbol, req.exchange, req.period)
        except Exception:               # noqa: BLE001
            exp = None
        if exp is not None and merged.index[-1] < exp:
            return Frame(pd.DataFrame(), LATE,
                         f"行情帧停在 {merged.index[-1]:%m-%d %H:%M}，"
                         f"按交易时段此刻该到 {exp:%m-%d %H:%M}，本根不算信号",
                         n_base=n_base, n_live=len(live), reloaded=reloaded,
                         cost=time.monotonic() - t0)
    inside = _missing_inside(merged, req.period, exp,
                            req.symbol, req.exchange)
    if inside:
        return Frame(pd.DataFrame(), HOLE,
                     "最近一个交易日缺 " + str(len(inside)) + " 根（"
                     + "、".join(f"{t:%m-%d %H:%M}" for t in inside[:4])
                     + "），本地库与补数段中间空了一段",
                     n_base=n_base, n_live=len(live), reloaded=reloaded,
                     cost=time.monotonic() - t0)

    # ⑦ 窗口 + trading_day
    from ttrade import replay

    cfg = _cfg_like(req)
    merged = replay.window_of(merged, cfg, live=req.live_mode)
    if merged is None or len(merged) < 2:
        return Frame(pd.DataFrame(), GAP, "切片后不足 2 根",
                     n_base=n_base, n_live=len(live), reloaded=reloaded,
                     cost=time.monotonic() - t0)
    merged = _fill_trading_day(merged)
    note = (f"前复权本地 {n_base} 根 + 实时/补数 {len(live)} 根"
            f"（合并后 {len(merged)} 根，起点 {merged.index[0]:%Y-%m-%d %H:%M}）")
    if note_parts:
        note += "；" + "；".join(note_parts)
    return Frame(merged, OK, note, n_base=n_base, n_live=len(live),
                 reloaded=reloaded, cost=time.monotonic() - t0)


# ---------------------------------------------------------------- 内部小件


def _cfg_like(req: FrameReq):
    """`replay.window_of` 只读几个字段，给它一个最小的鸭子对象。"""
    from types import SimpleNamespace

    return SimpleNamespace(symbol=req.symbol, exchange=req.exchange,
                           period=req.period, bt_years=0.0,
                           bt_start="", bt_end="")


#: `(品种_交易所, 库尾时刻)` → `(查表时刻, 有没有跨换月)`。5 分钟内不重复查表。
_SWITCH_CACHE: dict[tuple, tuple] = {}


def crossed_switch(symbol: str, exchange: str,
                   base: pd.DataFrame, live: pd.DataFrame) -> bool:
    """库尾之后有新增段时，这一段有没有**跨换月**。

    🔴 `merge_live()` 给新增段一律赋 `adj_factor = 1.0`（拿库尾那根当基准）。
    库尾之后要是换了月，新合约的价和旧基准不在一个尺度上，1.0 就等于不折算 ⇒
    接缝处一根假跳空，60 根动量被推到 `entry_z` 另一侧，信号直接翻向。
    这种只能「写库让因子整段重刷」，所以这一根不算信号。

    缓存键带**库尾时刻**：补完库库尾一变就重查（立刻放行）。
    """
    if base is None or base.empty or live is None or live.empty:
        return False
    try:
        if live.index[-1] <= base.index[-1]:
            return False                # 没有新增段，因子不需要外推
        tail = base.index[-1]
    except Exception:                   # noqa: BLE001
        return False
    ck = (f"{symbol}_{exchange}", tail)
    now = time.time()
    hit = _SWITCH_CACHE.get(ck)
    if hit is not None and now - hit[0] < 300.0:
        return bool(hit[1])
    crossed = False
    try:
        from ttrade import tqstore

        sw = tqstore.load_switch(symbol, exchange)
        if sw is not None and len(sw) and "switch_date" in sw.columns:
            ds = pd.to_datetime(sw["switch_date"], errors="coerce").dropna()
            crossed = bool((ds > pd.Timestamp(tail)).any()) if len(ds) else False
    except Exception:                   # noqa: BLE001 - 读不到表就不拦
        crossed = False
    if len(_SWITCH_CACHE) > 400:
        _SWITCH_CACHE.clear()
    _SWITCH_CACHE[ck] = (now, crossed)
    return crossed


def _crossed_switch(base: pd.DataFrame, live: pd.DataFrame,
                    symbol: str = "", exchange: str = "") -> bool:
    return crossed_switch(symbol, exchange, base, live)


def _fill_trading_day(df: pd.DataFrame) -> pd.DataFrame:
    """把帧里 `trading_day` 的空值补上（按 bar 时间的交易日）。

    🔴 兜底规则必须和实盘引擎的 `strategy_runner._fill_trading_day` **逐字一致**
    （整体 +6h 取日期）：两处分头兜底、口径不同的话，同一根 bar 会被分到不同
    交易日，「按交易日取当日开盘」的策略当天整段不触发（2026-12-02 碳酸锂）。

    这里直接复用引擎那个实现 —— 它是既有行为，不在这里重写一遍。
    """
    if df is None or not len(df):
        return df
    try:
        from ttrade.strategy_runner import _fill_trading_day as _impl

        return _impl(df)
    except Exception:                   # noqa: BLE001 - 补不上就交给下游兜底
        return df


def fill_trading_day(df: pd.DataFrame) -> pd.DataFrame:
    """公开版（实盘引擎自己也有 `_fill_trading_day`，两边口径必须一致）。"""
    return _fill_trading_day(df)
