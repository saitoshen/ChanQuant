"""衍生数据（期限结构 / 期权波动率）的读取与挂载。

## 为什么单独一层

`data_futures/` 里是主力连续合约，只有一条价格曲线。展期因子需要**不同到期日
的多个合约**，期权因子需要**隐含波动率**——这两类信息不在主力连续里，必须另外
从真实合约和期权明细聚合出来。

聚合结果放在 `data_futures_aux/`：

- `{SYM}_{EX}.csv`：期限结构，每日一行，近/次近/第三近合约的收盘价、到期天数、持仓量
- `opt_{SYM}_{EX}.csv`：期权波动率，每日一行，近/次月平值 IV、偏度、看跌看涨持仓比

## 为什么挂在 df 上，而不是给因子函数加参数

因子函数的签名是 `f(df) -> Series`，`factors.raw()` / `factor_frame()` /
`standardize()` 全部按这个约定工作。如果给展期因子单独加一个 `aux=` 参数，
就要在策略、机器学习、因子分析页三条链路上各加一次分支——分支越多越容易漏。

改成「加载时把衍生列并进 df」，因子函数退化成读列，其它代码一行都不用改。
美股没有这些列，读出来是 NaN，`filter_available()` 会自动把它们从美股因子
列表里剔掉，不需要额外的市场判断。

本模块只依赖 pandas 和标准库，**不导入 tushare**——GUI 启动时就会用到它。
"""

from __future__ import annotations

import os

import pandas as pd

# 期限结构列，三套口径并列：
#   c*  = 纯按到期日（原口径）
#   o3_* / o6_* = 先按持仓量筛出前 3 / 前 6 个活跃合约，再按到期日取最近三腿
# 三套共用同一批列名后缀（`{pre}1_close`），因子层用同一个函数就能算三遍。
CURVE_COLS = [
    "c1_close", "c1_dte", "c1_oi",
    "c2_close", "c2_dte", "c2_oi",
    "c3_close", "c3_dte", "c3_oi",
]
for _n in (3, 6):
    for _i in (1, 2, 3):
        CURVE_COLS += [f"o{_n}_{_i}_close", f"o{_n}_{_i}_dte", f"o{_n}_{_i}_oi"]
# 期权列
OPT_COLS = ["iv_near", "iv_next", "dte_near", "dte_next", "skew", "curv", "pcr", "n_opt"]

_cache: dict[str, tuple[float, pd.DataFrame]] = {}
# IV 档位解析结果（品种 + bar 档 → `1d`/`1h`/`5m`），键里带期权库 mtime
_ivp_cache: dict[str, tuple[float, str]] = {}

#: `attach_for_period()` 的结果 LRU（2026-12-08）。
#:
#: 键里带「这份行情是谁」：品种 / 交易所 / 周期 / 曲线源 / aux 目录，再加帧指纹
#: （行数 + 首末时间戳 + 列名）。同一份行情重复挂同一批衍生列时直接命中。
#:
#: 为什么值得缓存：走天勤源时一次要 1.5~2.4 秒（每档 IV 覆盖原来各开一次 DuckDB
#: 连接，见 `optstore.iv_spans`），而研究页每换一个参数、组合页每一条腿都会把
#: 同一份行情重新挂一遍 —— 纯属白烧。
#:
#: 只留 16 条、总量 40 万行：一屏看不过来那么多品种，多留只是占内存
#: （5m 全帧 22 万根 × 47 列 ≈ 80MB，按「条数」限制会让内存爆掉，
#: 所以再压一条**行数总量**的线，超了就从最旧的开始丢）。
_attach_cache: "dict[tuple, pd.DataFrame]" = {}
_attach_order: "list[tuple]" = []
_attach_rows = [0]
_ATTACH_MAX = 16
_ATTACH_ROWS_MAX = 400_000


def _attach_drop(key: tuple) -> None:
    df = _attach_cache.pop(key, None)
    if df is not None:
        _attach_rows[0] -= len(df)
    try:
        _attach_order.remove(key)
    except ValueError:
        pass


def _frame_stamp(df: pd.DataFrame) -> tuple:
    """帧指纹：行数 + 首末时间戳（纳秒）+ 列名。O(1)，不扫数据。"""
    idx = df.index
    try:
        first, last = int(idx[0].value), int(idx[-1].value)
    except Exception:                          # noqa: BLE001 - 非时间索引
        first = last = 0
    return (len(df), first, last, tuple(map(str, df.columns)))


def curve_path(aux_dir: str, symbol: str, exchange: str) -> str:
    return os.path.join(aux_dir, f"{symbol}_{exchange}.csv")


def opt_path(aux_dir: str, symbol: str, exchange: str) -> str:
    return os.path.join(aux_dir, f"opt_{symbol}_{exchange}.csv")


def _read(path: str, cols: list[str]) -> pd.DataFrame:
    """带 mtime 校验的读取缓存。更新数据后文件会变，缓存必须失效。"""
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return pd.DataFrame()
    hit = _cache.get(path)
    if hit is not None and hit[0] == mtime:
        return hit[1]
    try:
        df = pd.read_csv(path)
    except Exception:
        return pd.DataFrame()
    if "date" not in df.columns or df.empty:
        return pd.DataFrame()
    df["date"] = pd.to_datetime(df["date"])
    for c in cols:
        if c in df.columns:
            df[c] = pd.to_numeric(df[c], errors="coerce")
    df = df.drop_duplicates("date").set_index("date").sort_index()
    _cache[path] = (mtime, df)
    return df


def load_curve(aux_dir: str, symbol: str, exchange: str,
               source: str | None = None) -> pd.DataFrame:
    """期限结构。两个源**严格分开**，绝不混列（2026-11-25 用户口径）。

    - `source="tushare"`：`data_futures_aux/`（Tushare 20 年日线口径，31 列）。
      只有研究回测用 Tushare 日线（`1d`/`2d`/`1w`）时才用。
    - `source="tq"`：`data_tq/curve/`（天勤真实合约，32 列，含 `roll_intra`）。
      实盘 + 天勤日线 `1d_tq` + 所有分钟周期用它。
    - `source=None`（默认）：按调用方场景推断 —— 见 `attach_for_period()`。

    🔴 原来这里把 Tushare 主表 join 上天勤的 `roll_intra` 一列，等于两个源混着用：
    价格类列是 Tushare 的、日内价差是天勤的，同一条展期序列来自两家。用户明确
    「不能把 Tushare 展期和天勤展期混在一起，应该分开来」，且「实盘不使用日线
    Tushare 数据源，所以也不用 Tushare 展期」⇒ 每个场景只读一份完整的源。
    """
    if source is None:
        source = "tushare"
    if source == "tq":
        return _read(_tq_curve_path(symbol, exchange), CURVE_COLS + ["roll_intra"])
    return _read(curve_path(aux_dir, symbol, exchange), CURVE_COLS)


def _tq_curve_path(symbol: str, exchange: str) -> str:
    """天勤期限结构的路径。从**数据根目录**推，不从 aux_dir 推 —— aux_dir 可能
    是测试用的临时目录，按它推会指到 Temp 下面去。"""
    from .paths import data_dir as _data_dir

    return os.path.join(
        os.path.dirname(_data_dir("cn").rstrip("/\\")),
        "data_tq", "curve", f"{symbol}_{exchange}.csv",
    )


def load_opt(aux_dir: str, symbol: str, exchange: str,
             period: str = "1d", source: str | None = None) -> pd.DataFrame:
    """期权 IV 摘要（`period` 档：`1d` / `1h` / `5m`）。

    两套数据口径不同（Tushare 用结算价、天勤用收盘价），**严格分开不混**
    （2026-11-25 用户口径），和展期同源同规则：

    - `source="tushare"`：只读 `data_futures_aux/opt_*.csv`（只有日频）；
    - `source="tq"`：只读天勤本地库 `optstore`（`1d`/`1h`/`5m` 多档都有，
      股指 IO/HO/MO 的 IV 就是它算的，见 `optfetch.update`）；
    - `source=None`（默认）：旧行为 —— Tushare 有就用、没有才回退天勤，
      兼容还没传源的老调用（自检 / 工具脚本）。

    🔴 Tushare 那份只有日频（`opt_*.csv` 是日线汇总），拿它冒充小时频会让
    `iv_atm` 一天一个台阶。所以 `source="tushare"` 且 `period != "1d"` 时返回空，
    不回退天勤 —— 要天勤的请显式传 `source="tq"`。
    """
    if source == "tq":
        return _opt_local(symbol, period)
    if source == "tushare":
        if period == "1d":
            return _read(opt_path(aux_dir, symbol, exchange), OPT_COLS)
        return pd.DataFrame()
    # source=None：兼容旧调用，Tushare 优先回退
    if period == "1d":
        df = _read(opt_path(aux_dir, symbol, exchange), OPT_COLS)
        if not df.empty:
            return df
    return _opt_local(symbol, period)


def _opt_local(symbol: str, period: str = "1d") -> pd.DataFrame:
    """本地期权库兜底，按期权库文件的 mtime 缓存（下载完要能立刻看到新值）。"""
    from . import optstore as OS

    db = OS.db_path()
    try:
        mtime = os.path.getmtime(db)
    except OSError:
        return pd.DataFrame()
    key = f"local::{symbol}::{period}"
    hit = _cache.get(key)
    if hit is not None and hit[0] == mtime:
        return hit[1]
    df = OS.load_iv_for(symbol, period=period)
    if df.empty:
        return df
    _cache[key] = (mtime, df)
    return df


# 期权 IV 摘要在库里就这几档（`option_iv.period`）。分钟 bar 优先用**同一档**，
# 没有就退一档更粗的（粗档用 asof 对齐同样合法，只是日内变化少一些），
# 全都没有才退回日频那套「D-1 快照铺满当天」。
#
# 🔴 2026-12-11 用户：「应该保留原来的实盘引擎和回测的方式，先同档、再往粗退，
# 估计是查看回测没有用到这个方式？」「不要粗暴的为空就用日线，不过这个是不是
# 也是先同档、再往粗退」—— 是的，**这条规则里日频就是最后一档**：
#     1h bar → 候选 [1h, 2h, 4h] → 全不合格 → `1d`
# 所以口径**不动**（实盘和查看回测都走 `attach_for_period → _iv_period_for`，
# 一处判）。曾试过把这行置空「一律日频」，已回退 —— 那会把兜底终点写成特例分支。
_IV_PERIODS = ("5m", "15m", "30m", "1h", "2h", "4h")

# 每档一根 bar 的长度。库里 `option_iv.dt` 存的是**起始时间**，收盘在
# `dt + 该周期`；退档对齐时这决定「这条快照什么时候才算可见」。
_PERIOD_GAP = {
    "5m": pd.Timedelta(minutes=5), "15m": pd.Timedelta(minutes=15),
    "30m": pd.Timedelta(minutes=30), "1h": pd.Timedelta(hours=1),
    "2h": pd.Timedelta(hours=2), "4h": pd.Timedelta(hours=4),
}


def period_gap(label: str) -> pd.Timedelta:
    """档位标签 → 一根 bar 的长度；认不出来当 0（等价于「dt 即收盘」）。"""
    return _PERIOD_GAP.get(str(label or ""), pd.Timedelta(0))


def bar_period(df: pd.DataFrame) -> str:
    """从 bar 间隔猜周期：`5m` / `15m` / … / `1h` / `2h` / `4h`；日线返回 `1d`。

    用**相邻 bar 的中位间隔**而不是「每天几根」：夜盘、半天交易日（春节前）、
    停牌都会把「根/天」拉偏，而间隔是分钟级的硬事实。
    """
    idx = pd.DatetimeIndex(df.index)
    if len(idx) < 3:
        return "1d"
    gaps = pd.Series(idx).diff().dt.total_seconds().dropna()
    # 跨夜 / 跨周末的间隔是几十个小时，会把中位数污染掉 —— 只留 4 小时以内
    gaps = gaps[(gaps > 0) & (gaps <= 4 * 3600)]
    if gaps.empty:
        return "1d"
    minutes = float(gaps.median()) / 60.0
    if minutes <= 0:
        return "1d"
    if minutes < 60:
        return f"{int(round(minutes))}m"
    return f"{int(round(minutes / 60))}h"


def _pick_iv_tier(cands: list[str], spans: dict, day_span
                  ) -> str:
    """从候选档里挑第一个「够新 + 够深」的；都不合格返回 `1d`。

    抽成纯函数是为了能单测：闸门条件写错不会报错，只会悄悄用一个烂档，
    表现是图上一条水平线或者精度前后跳 —— 靠看数据发现不了。
    """
    for p in cands:
        span = spans.get(p)
        if span is None:
            continue
        # 在更：最晚一条比日频早不超过 **10 天**（2026-12-11 用户定：由 30 天
        # 收紧到 10 天 —— 「滞后10天就算停更吧」）。为什么收紧：日内档跟着
        # `TQ_OPT_PERIODS=["1d"]` 全线停更，30 天的窗口意味着「已经停更三周还在用
        # 那个档」，值一路靠日频 ffill 兜底，精度前后不一致（JD 现场：1h 档停在
        # 11-30，日频到 12-10，那 10 天里同一列数在两种精度之间切换）。
        if day_span is not None and span[2] < day_span[2] - pd.Timedelta(days=10):
            continue
        # 深度：天数至少覆盖日频的一半
        if day_span is not None and span[3] < day_span[3] * 0.5:
            continue
        return p
    return "1d"


def iv_tier_of(df_or_period, symbol: str) -> str:
    """**对外唯一入口**：这段行情该用哪一档 IV（`1d` / `1h` / …）。

    2026-12-11 用户定：期权订阅只在一种情况下需要 ——
    「用 1h 级别以下的期权因子，**而且 1h 期权因子的值没有断更**」，
    也就是 `iv_tier_of(...) == "1h"` 且行情周期比 1h 细（5m/15m/30m）。
    其余情况（退档到 1d、或本来就是日线周期）都只**下载**，不订阅。

    实盘 / 研究页 / 查看回测三处都直接问它，别再各写一份判断。
    `df_or_period` 可以传 DataFrame（有完整行情，用 `bar_period()` 猜），
    也可以传周期字符串（只造 3 根同档 bar 让 `bar_period()` 认出来）。
    """
    if isinstance(df_or_period, pd.DataFrame):
        return _iv_period_for(df_or_period, symbol)
    p = str(df_or_period or "1d").split("@")[0]
    minutes = {"1m": 1, "3m": 3, "5m": 5, "10m": 10, "15m": 15, "30m": 30,
               "1h": 60, "2h": 120, "3h": 180, "4h": 240}.get(p)
    if minutes is None:
        return "1d"                 # 日线 / 合成周期 / 认不出来
    base = pd.Timestamp("2026-01-05 09:00")
    idx = pd.DatetimeIndex([base + pd.Timedelta(minutes=minutes * i) for i in range(6)])
    return _iv_period_for(pd.DataFrame({"close": [1.0] * 6}, index=idx), symbol)


def _iv_period_for(df: pd.DataFrame, symbol: str) -> str:
    """这份 bar 该用哪一档 IV：**先同档，再往粗档退**，都不合格才回日频。

    🔴 2026-12-11 用户：「不要粗暴的为空就用日线，不过这个是不是也是先同档、
    再往粗退」—— 是，这条规则本身就包含「日线是最后一档」：

        1h bar 的候选 = [1h, 2h, 4h] → 都不合格 → `1d`

    所以**不需要**把 `_IV_PERIODS` 置空（那次改动已回退）。日频是这条链路的
    **兜底终点**，不是特例分支。
    """
    from . import optstore as OS

    own = bar_period(df)
    if own == "1d":
        return "1d"
    # 解析结果按「品种 + bar 档 + 期权库 mtime」缓存：分钟回测一次要问几十次，
    # 每次都开一个 DuckDB 连接划不来
    try:
        stamp = os.path.getmtime(OS.db_path())
    except OSError:
        return "1d"
    key = f"ivp::{symbol}::{own}"
    hit = _ivp_cache.get(key)
    if hit is not None and hit[0] == stamp:
        return hit[1]
    try:
        slot = _IV_PERIODS.index(own)
    except ValueError:
        slot = 0
    # 同档 → 比它粗的。粗档覆盖更长，退档时不会突然只剩几个月有数
    cands = [own] + list(_IV_PERIODS[slot + 1:])
    # 一次连接把「日频 + 所有候选档」一起问掉：原来 7 个 `iv_span()` 各开一次
    # DuckDB 连接，光连接就 1.5 秒（2026-12-08 剖析），组合页几十个品种直接几十秒
    spans = OS.iv_spans(symbol, ["1d"] + cands)
    day_span = spans.get("1d")
    picked = _pick_iv_tier(cands, spans, day_span)
    _ivp_cache[key] = (stamp, picked)
    return picked



def attach(
    df: pd.DataFrame,
    symbol: str,
    exchange: str,
    aux_dir: str | None = None,
    curve_source: str | None = None,
) -> pd.DataFrame:
    """把衍生列按日期并到行情表上。缺文件时原样返回（不报错）。

    用 `join` 而不是 `merge`：df 已经按 date 建了索引，join 能保证不改变行数
    和顺序——K 线渲染、信号对齐都依赖「第 i 行就是第 i 根 K 线」。
    万一衍生文件里有行情表没有的日期，`how="left"` 会直接丢掉，不会多出行。
    """
    if aux_dir is None:
        aux_dir = _default_dir()
    # 目录不存在也往下走：期限结构还有一份天勤合约算出来的备份
    # （`data_tq/curve/`），没有 Tushare 数据的人全靠它
    if df.empty or not isinstance(df.index, pd.DatetimeIndex):
        return df

    parts = [load_curve(aux_dir, symbol, exchange, curve_source),
             load_opt(aux_dir, symbol, exchange, source=curve_source)]
    out = df
    for part in parts:
        if part.empty:
            continue
        cols = [c for c in part.columns if c not in out.columns]
        if not cols:
            continue
        out = out.join(part[cols], how="left")
    # `join` 会丢掉 attrs（pandas 的 merge 系列不传播 attrs），而 `symbol` 就
    # 挂在 attrs 上 —— 丢了之后 `factors_ext._symbol()` 返回空串，基本面（EDB
    # 仓单 / 库存 / 现货 / 交割 / 利润）、板块这一整片因子全部退化成全 NaN，
    # 因子分析页上写着「无数据」，看起来像数据没下。手动挂回去。
    out.attrs = dict(df.attrs)
    return out


def _trade_day(df: pd.DataFrame) -> pd.Series:
    """每根 bar 属于哪个交易日。

    **不能拿 `index.normalize()` 当交易日**：天勤的夜盘 bar 时间戳是 21:00
    （自然日 D-1），但按交易所口径它属于下一个交易日 D。`tqdata.trading_days()`
    在写入库时就算好了 `trading_day` 列，这里直接用，和 `factors_intraday._day`、
    `factors_seasonal._day` 保持同一个口径。

    按自然日对齐的后果不是前视，是**多用了一天的旧值**：夜盘那段取到的是 D-2
    的快照（因为按 D-1 去 shift(1)），于是同一个交易日里夜盘和日盘读到两个不同
    的展期 / IV 值 —— 在日内因子和 ML 特征里就是一条凭空出现的跳变。
    """
    idx = pd.DatetimeIndex(df.index)
    if "trading_day" in df.columns:
        d = pd.to_datetime(df["trading_day"], errors="coerce")
        if d.notna().any():
            # 实盘那条链路是「本地历史 + 实时 bar」拼出来的，而实时段的
            # `bars_from_serial` 只有 OHLC / 持仓量，`trading_day` 是 NaT。
            # 不补的话这些 bar 会落进 NaT 那一组，拿到一条来路不明的快照。
            # 补法用同一套规则：20:00 之后算次日（落在周末也没关系，下面的
            # ffill 会兜到上一个有快照的交易日）。
            nat = d.isna()
            if nat.any():
                guess = pd.Series(idx.normalize(), index=df.index)
                guess = guess.where(idx.hour < 20, guess + pd.Timedelta(days=1))
                d = d.fillna(guess)
            return d
    return pd.Series(idx.normalize(), index=df.index)


def attach_intraday(
    df: pd.DataFrame,
    symbol: str,
    exchange: str,
    aux_dir: str | None = None,
    curve_source: str | None = None,
) -> pd.DataFrame:
    """把衍生列挂到**分钟级**行情上：每根 bar 用「上一个交易日」的快照。

    日线可以直接 `attach()`：那根 K 线的收盘价和期限结构是同一天同一时刻算出来
    的，谁都不领先谁。分钟线不行 —— 同一天 09:05 那根 bar 不可能知道当天 15:00
    收盘之后才有的近远月价差，按日期硬 join 等于把当天收盘的结果提前灌进上午的
    bar，展期因子的 IC 会被这条未来信息吹起来，实盘一上就露馅。

    所以先 `ffill` 把衍生表铺成「每个交易日一行」，再整体 `shift(1)`：第 D 个
    交易日的所有 bar 都用 D-1 收盘时的快照，正好是实盘那一刻能拿到的信息。
    代价是窗口最前面一天没有值，`_col()` 会返回 NaN，因子自然空着。

    为什么不像日线那样 join：分钟表的索引是「时间戳」不是「日期」，直接 join
    只会命中 00:00 那一行（分钟 bar 根本没有这个点），整列还是 NaN —— 这正是
    1h / 5m 的展期因子长期没数值的原因。
    """
    if aux_dir is None:
        aux_dir = _default_dir()
    # 目录不存在也往下走：期限结构还有一份天勤合约算出来的备份
    # （`data_tq/curve/`），没有 Tushare 数据的人全靠它
    if df.empty or not isinstance(df.index, pd.DatetimeIndex):
        return df

    day = _trade_day(df)
    # 补齐的交易日要写回列里。下游 `factors_intraday._day` / `_seasonal._day`
    # 读的是这一列 —— 只在本地算 `day` 不回写的话，实盘拼出来的表（实时段
    # trading_day 是 NaT）到因子那一层又退回自然日，夜盘归错天。
    if "trading_day" in df.columns:
        raw = pd.to_datetime(df["trading_day"], errors="coerce")
        if raw.isna().any():
            df = df.copy()
            df["trading_day"] = day
    parts = [load_curve(aux_dir, symbol, exchange, curve_source)]
    out = df
    # 期限结构只有日频（Tushare 合约表 / 天勤 curve 都是按天算的）
    for part in parts:
        out = _join_day_snapshot(out, part, day, fill_gaps=True)

    ivp = _use_iv_period(aux_dir, symbol, exchange, df, curve_source)
    opt = load_opt(aux_dir, symbol, exchange, period=ivp, source=curve_source)
    if ivp == "1d" or opt.empty:
        out = _join_day_snapshot(out, opt, day, fill_gaps=True)
    else:
        # `period_gap(ivp)`：退档时快照要等它所属的粗档 bar 收盘才可见，
        # 否则 09:30 的 5m bar 会吃进 09:00 那条 1h 快照（含 10:00 的价）
        out = _join_bar_asof(out, opt, coarse=period_gap(ivp))
        # 日内档的**覆盖窗口**各家不一样（IO 的 5m 只到 2020-11、MO 根本没有
        # 5m），窗口外不能沿用最后一条快照 —— 那会把几年前的 IV 一路搬到今天，
        # 图上是一条水平线，因子里还当成有效值。缺口用日频补回来。
        miss = [c for c in opt.columns if c in out.columns
                and pd.api.types.is_numeric_dtype(opt[c]) and out[c].isna().any()]
        if miss:
            daily = load_opt(aux_dir, symbol, exchange, period="1d",
                             source=curve_source)
            fill = _daily_snapshot(daily, day, miss, out.index)
            for c in fill.columns:
                out[c] = out[c].where(out[c].notna(), fill[c])
    # 同上：join 丢 attrs，`symbol` 一丢基本面 / 板块因子整列 NaN
    out.attrs = dict(df.attrs)
    return out


def curve_source_of(period: str) -> str:
    """展期数据源按「合成周期的底料」分流（2026-11-25 用户口径）。

    - Tushare 日线合成的：`1d` / `2d` / `1w` → Tushare 展期；
    - 天勤日线合成的：`1d_tq` / `2d_tq` / `1w_tq`，以及所有分钟周期 → 天勤展期。

    实盘即便配置 `1d`/`2d`/`1w`，历史行情也从天勤库读（`tqdata.load_main`），
    由引擎显式传 `curve_source="tq"` 覆盖，不走这里的推断。
    """
    from .tqdata import MULTIDAY_BASE

    p = str(period or "")
    base = MULTIDAY_BASE.get(p, p)
    return "tushare" if base == "1d" else "tq"


def _aux_files_stamp(symbol: str, exchange: str, curve_source: str) -> tuple:
    """衍生**数据文件**的指纹：curve CSV / opt CSV / 期权库的 mtime + 大小。

    🔴 为什么必须进缓存键（2026-12-11 用户：「做了缓存你也要有刷新的机制啊」）：
    `attach_for_period()` 的结果 LRU 只按**帧指纹**（行数 + 首末时间 + 列名）
    建键。可衍生数据更新时**行情帧一点没变** —— 补数段重算了 `data_tq/curve/*.csv`、
    期权库补了新的 IV，帧还是那么多行、那么些列 ⇒ 键相同 ⇒ 一直命中旧结果，
    用户看到的就是「补完数据、值还是旧的」。

    这和 #333（回测记录指纹要带库文件 mtime）是同一条道理。取 mtime + 大小：
    mtime 精度足够，大小兜住「同一秒内重写」这种边界。

    任何一项取不到就给 `0`（不影响正确性，只是退化回「帧指纹」那一套）。
    """
    out = []
    try:
        from . import optstore as OS

        for p in (opt_path(_default_dir(), symbol, exchange),
                  _tq_curve_path(symbol, exchange)):
            out.append(_stamp_of(p))
        if str(curve_source or "") == "tq":
            out.append(_stamp_of(OS.db_path()))
    except Exception:                       # noqa: BLE001
        return tuple(out) or (0,)
    return tuple(out)


def _stamp_of(path: str) -> float:
    try:
        st = os.stat(path)
    except OSError:
        return 0.0
    return round(float(st.st_mtime), 3) + float(st.st_size) * 1e-9


def attach_for_period(
    df: pd.DataFrame,
    symbol: str,
    exchange: str,
    period: str,
    aux_dir: str | None = None,
    curve_source: str | None = None,
) -> pd.DataFrame:
    """按**周期**选对齐口径：日线同日、分钟隔一个交易日。全平台唯一入口。

    🔴 这里原来没有这个函数，两处各写一遍，然后就漂了：

    - 研究页 `gui.app.DataStore.get()`：`is_daily(period)` → `attach()`（同日）
    - 实盘 `strategy_runner._with_aux()`：**不分周期**，一律 `attach_intraday()`

    `attach_intraday` 会把衍生快照整体 `shift(1)`（分钟线 09:05 不可能知道当天
    15:00 收盘才有的近远月价差）。于是同一个 `1d_tq` 策略，回测吃「当天」的
    期限结构、实盘吃「昨天」的 —— 展期那两个因子差一天，分数就分叉：

    2026-11-20 棕榈油实测，同一段行情、同一份配置，只换 aux 口径：
        不挂 aux            score=-0.8160  signal= 0
        attach()    同日    score=-1.2259  signal= 0   ← 研究页，「当前状态：空仓」
        attach_intraday 隔日 score=-1.3808  signal=-1   ← 实盘，理论 -2 手
    差 0.15 分就跨过了 `exit_z`，一个空仓、一个还持着空单。用户看到的
    「回测已经出场、这边理论还是 2 手空单」就是这么来的。

    日线用同一天不算偷未来：日线策略本来就「收盘定信号、下一根开盘成交」，
    那一刻的期限结构已经算完了（见 `attach()` 的注释）。

    `2d` / `1w` 由日线合成，跟着日线走。
    """
    from .tqdata import is_daily          # 局部导入，auxdata 不背 tqdata 的依赖

    if curve_source is None:
        curve_source = curve_source_of(period)
    # 结果 LRU（2026-12-08）：同一份行情反复挂同一批衍生列时直接命中。
    # 键 = 帧指纹（行数 / 首末时间 / 列名）+ **衍生数据文件指纹**（mtime + 大小）。
    # 🔴 后者是刷新机制（2026-12-11）：补数段重算了 curve CSV、期权库补了新 IV，
    # 行情帧一点没变，只有帧指纹的话会一直命中旧结果 —— 「补了数据值还是旧的」。
    # 返回**浅拷贝**：调用方拿到的是自己的表，往上面加列 / 改 attrs 都不会污染
    # 缓存（pandas 3 的 CoW 保证写入即分裂）。
    key = (str(symbol), str(exchange), str(period), str(curve_source),
           str(aux_dir), _frame_stamp(df),
           _aux_files_stamp(str(symbol), str(exchange), str(curve_source)))
    hit = _attach_cache.get(key)
    if hit is not None:
        # 命中也算一次使用：挪到队尾，别让热的那份被冷品种挤掉
        try:
            _attach_order.remove(key)
        except ValueError:
            pass
        _attach_order.append(key)
        return hit.copy(deep=False)
    fn = attach if is_daily(period) else attach_intraday
    out = fn(df, symbol, exchange, aux_dir, curve_source)
    # 单张表就超过总量上限的（全历史 5m）不缓存：存它会把别的全挤掉，
    # 而且这种帧一换周期就整份重算，命中率本来就低
    if len(out) <= _ATTACH_ROWS_MAX:
        _attach_cache[key] = out
        _attach_order.append(key)
        _attach_rows[0] += len(out)
        while (_attach_order and
               (len(_attach_order) > _ATTACH_MAX
                or _attach_rows[0] > _ATTACH_ROWS_MAX)):
            _attach_drop(_attach_order[0])
    return out


def _use_iv_period(aux_dir: str, symbol: str, exchange: str,
                   df: pd.DataFrame, source: str | None = None) -> str:
    """这段 BAR 的期权 IV 该取哪一档。

    **只有走本地库的品种**（股指那三家，没有 Tushare 文件）才用日内档；有 aux
    文件的商品仍然吃 Tushare 日频 —— 同一个品种不能换个周期就换数据源，否则
    1d 和 5m 两张图上的 `iv_atm` 水平不一样，看起来像「换周期策略变强了」。

    另一层闸门是**档位自身要够新**：库里 IO 的 5m 只到 2020-11（日频到 2026），
    拿它当主档的话 2020 那八个月是 5m 精度、剩下六年全靠日频兜底，精度来回
    跳。这种情况退到更粗的 `1h`，全天候一个精度。
    """
    # Tushare 源只有日频，档位只能是 1d；天勤源才有多档可选。
    # source=None 的旧调用保留「有 Tushare 文件就锁 1d」的行为。
    if source != "tq":
        try:
            if os.path.exists(opt_path(aux_dir, symbol, exchange)):
                return "1d"
        except OSError:
            return "1d"
    if source == "tushare":
        return "1d"
    return _iv_period_for(df, symbol)


def _daily_snapshot(part: pd.DataFrame, day: pd.Series, cols: list[str],
                    index: pd.Index) -> pd.DataFrame:
    """日频衍生列 → `index` 上「上一个交易日」的快照。

    union 会把「行情有、衍生没有」的交易日补进来（比如衍生只更到上周），
    ffill 之后再 shift，取到的就是「这根 bar 之前最近一个有快照的交易日」。
    """
    cols = [c for c in cols if c in part.columns]
    if part.empty or not cols:
        return pd.DataFrame(index=index)
    grid = part.index.union(day.unique()).sort_values()
    snap = part[cols].reindex(grid).ffill().shift(1).reindex(day.unique())
    return pd.DataFrame(
        snap.to_numpy()[pd.Index(day.unique()).get_indexer(day)],
        index=index, columns=cols,
    )


def _join_day_snapshot(out: pd.DataFrame, part: pd.DataFrame,
                       day: pd.Series, fill_gaps: bool = False) -> pd.DataFrame:
    """日频衍生列 → 每根 bar 用「上一个交易日」的快照。

    🔴 列判据必须是「**不在** 或 **有洞**」（2026-12-11，查看回测补数段
    展期 / 期权因子全 NaN 的根因）：

        cols = [... if c not in out.columns or out[c].isna().any()]

    原来只判 `c not in out.columns`，而查看回测是把「库尾 300 根 + 补数段」
    用 `pd.concat` 拼起来再挂 aux 的 —— concat 会**对齐列**，`out` 里已经有
    全部 32 个 curve 列（库尾那份带过来的），于是每一列都被判成「已存在」⇒
    一列都不铺 ⇒ 补数段那几根永远是 NaN（NI 的「展期变化 OI6」、JD 的
    「看跌看涨持仓比」）。

    ⚠️ 必须是 `isna().any()` 不是 `isna().all()`：拼完之后**只有尾部几行是
    NaN**（库尾 300 行有值），`all()` 会是 False、照样跳过。

    🔴 **`fill_gaps` 只给分钟路径开**（2026-12-11 血的教训）：
    日线走 `attach()`，它的口径是「**同日** join」—— 当天衍生文件没有这一行，
    那根 bar 就该是 NaN（快照当天收盘后才出）。而 `_daily_snapshot` 是
    「**隔日**」口径（整体 `shift(1)`）。把补洞逻辑套给日线，等于把前一天的
    值填进「本来该空着」的那一天 —— 实测 `P` 日线 `c1_close` 差 2348，
    自检「衍生列的周期口径」直接红。所以：
      · 日线（`fill_gaps=False`）：列不存在就 join，有洞**不补**；
      · 分钟（`fill_gaps=True`）：补数段那几行要靠它，只补空格、不覆盖已有值。
    """
    if part.empty:
        return out
    # 分钟表动辄十几万行，合约代码（c1_code 之类）是字符串列，因子用不到，
    # 铺到每根 bar 上只是白占几十 MB
    cols = [c for c in part.columns
            if pd.api.types.is_numeric_dtype(part[c])
            and (c not in out.columns
                 or (fill_gaps and bool(out[c].isna().any())))]
    if not cols:
        return out
    if not fill_gaps:
        # 日线：保持原来的「同日左连接」，最后一根没有快照就是 NaN
        return out.join(_daily_snapshot(part, day, cols, out.index))
    snap = _daily_snapshot(part, day, cols, out.index)
    # 🔴 **不能就地改 `out`**（2026-12-11 血案）：`attach_intraday()` 里
    # `out = df` 是同一个对象，直接 `out[c] = ...` 等于把衍生列**写进调用方的
    # 行情表**。之后同一份 `df` 再走别的口径（比如自检里先 `attach_intraday`
    # 再 `attach_for_period`），`c not in out.columns` 全变 False ⇒ 沿用上一次
    # 补过洞的值 ⇒ 「日线口径」那条断言红，而且**谁的先跑谁说话**。
    # 这里统一走 `join` 产出新表（join 天然不共享内存）。
    add = pd.DataFrame(index=out.index)
    for c in cols:
        if c not in snap.columns:
            continue
        if c in out.columns:
            base = out[c]
            add[c] = base.where(base.notna(), snap[c])
        else:
            add[c] = snap[c]
    if not len(add.columns):
        return out
    # 🔴 已经有同名列（例如调用方把「库尾 300 根（带 aux）+ 补数段（纯 OHLCV）」
    # 拼起来再挂）：直接 `concat` 会造出**重名列**，随后 `merge_live()` 里的
    # `add.reindex(columns=local.columns)` 抛
    # `ValueError: cannot reindex on an axis with duplicate labels`，
    # 组合页「实时 K 线刷新失败」红字就是它（2026-12-16 TL 现场）。
    # 已有列不能 concat 进去：原有值优先，空格用新算的补（CoW：浅拷贝后赋列
    # 不会写回调用方的表）。
    overlap = [c for c in add.columns if c in out.columns]
    fresh = [c for c in add.columns if c not in out.columns]
    if overlap:
        out = out.copy(deep=False)
        for c in overlap:
            base = out[c]
            out[c] = base.where(base.notna(), add[c])
        if fresh:
            out = pd.concat([out, add[fresh]], axis=1)
        return out
    return pd.concat([out, add], axis=1)


def _join_bar_asof(out: pd.DataFrame, part: pd.DataFrame,
                   coarse: pd.Timedelta | None = None) -> pd.DataFrame:
    """分钟级衍生列 → 每根 bar 取**已收盘**的最后一条快照。

    判据不是「快照的 `dt` 早于 bar」，而是「**快照所属的那根 bar 已经走完**」，
    即 `dt + 档位周期 ≤ t`。两者在**同档**时等价（5m 快照挂 5m bar）：
    `dt + 5m ≤ t` ⇔ `dt < t`，因为 bar 时间戳本身是 5 分钟的整数倍。

    🔴 **退档时差别就大了**：1h 档的 `dt` 是起始时间，收盘在 `dt + 1h`
    （用同一合约的收盘价反推验证过：`dt=09:00` 的 close 等于 5m 里 09:55
    那根的 close，也就是 10:00 的价）。只要求 `dt < t` 的话，09:30 这根 5m
    bar 会拿到 09:00 那条快照 —— 而那条快照里含 09:30~10:00 的成交，**前视
    最多 55 分钟**，一天 48 根里有 44 根中招。做法是把右表 `_ts` 整体后移
    `coarse`，再允许精确匹配：后移后「等于」正好对应「刚收盘」，不早不晚。

    `allow_exact_matches` 在同档时仍必须是 True（后移 5m 之后 `dt+5m == t`
    就是「上一根刚收盘」，本来就该用），所以这里恒为 True，靠**后移**而不是
    靠关闭精确匹配来挡未来。

    `coarse=None`（不认识档位）时退回最保守的「快照 `dt` 必须早于 bar」：
    同档下少用掉「刚收盘那条」，但绝不会前视。
    """
    if part.empty:
        return out
    # 与 `_join_day_snapshot` 同一条判据：不在、**或有洞**（补数段拼进来的列
    # 库尾有值、尾部几行是 NaN，只看 `not in` 会跳过 ⇒ 补数段的期权 IV 全空）
    cols = [c for c in part.columns
            if pd.api.types.is_numeric_dtype(part[c])
            and (c not in out.columns or bool(out[c].isna().any()))]
    if not cols:
        return out
    exact = coarse is not None
    gap = coarse if exact else pd.Timedelta(0)
    snap = part[cols].sort_index()
    snap = snap[~snap.index.duplicated(keep="last")]
    # 🔴 两边的 `_ts` 必须是同一个 datetime 单位：行情库读出来是 `datetime64[ns]`，
    # 期权库里 `dt` 是 `TIMESTAMP` 走 us，`merge_asof` 会直接抛
    # `MergeError: incompatible merge keys [0] dtype('<M8[us]') and dtype('<M8[ns]')`
    right = pd.DataFrame(
        {"_ts": pd.DatetimeIndex(snap.index).as_unit("ns") + gap})
    for c in cols:
        right[c] = snap[c].to_numpy()
    right = right.sort_values("_ts", kind="mergesort")
    left = pd.DataFrame(
        {"_ts": pd.DatetimeIndex(out.index).as_unit("ns")})
    left = left.sort_values("_ts", kind="mergesort")
    merged = pd.merge_asof(left, right, on="_ts", direction="backward",
                           allow_exact_matches=exact)
    vals = merged.set_index("_ts")[cols].reindex(pd.DatetimeIndex(out.index))
    # 覆盖窗口之外一律不填：`merge_asof` 的 backward 会**无限**沿用最后一条
    # 快照，而库里的日内档覆盖差别很大（IO 的 5m 只到 2020-11、MO 没有 5m）。
    # 不设这道闸，2020 年那条 IV 会被一直搬到 2026 年。上界也要按后移后的
    # `_ts` 算：`dt+gap` 之后的 bar 才算「这条快照可见」。
    lo = right["_ts"].min()
    hi = right["_ts"].max() + pd.Timedelta(days=1)
    idx = pd.DatetimeIndex(out.index)
    keep = (idx >= lo) & (idx <= hi)
    # 🔴 别写成 `vals.loc[~keep, :] = nan`：pandas 3.0.6 + numpy 2.5.4 下这种
    # 「布尔行掩码 + 整行切片 + 标量」会走 `_setitem_single_block`，numpy 拿到的
    # 是 3 元索引、直接抛 `IndexError: array is 2-dimensional, but 3 were indexed`
    # （3.0.3 上偏偏不炸，于是本地全绿、CI 三平台全红）。逐列 `where` 不碰这条路径。
    for c in vals.columns:
        vals[c] = vals[c].where(keep)
    # 同上：已有列不能 `join` 出重名列（原因见 `_join_day_snapshot`）。
    # 已有值优先、空格用新算的补；新列直接接上。
    overlap = [c for c in vals.columns if c in out.columns]
    if overlap:
        out = out.copy(deep=False)
        for c in overlap:
            base = out[c]
            out[c] = base.where(base.notna(), vals[c])
        vals = vals[[c for c in vals.columns if c not in overlap]]
    if not len(vals.columns):
        return out
    return out.join(vals)


def _default_dir() -> str:
    """衍生数据目录。走 `paths.data_dir("aux")` 而不是相对 `__file__` —— 打包后
    代码在 PYZ 里，`../data_futures_aux` 指到的是解包临时目录以外的地方。"""
    from .paths import data_dir

    return data_dir("aux")


def clear_cache() -> None:
    _cache.clear()


def summary(aux_dir: str) -> dict:
    """统计衍生数据覆盖情况，给界面和自检用。

    `stale` 是「列结构落后于当前代码」的曲线文件数。v1.4.0 给期限结构加了两套
    持仓量口径（o3_ / o6_），旧 aux 文件里没有这些列，对应的 8 个因子会静默变成
    全 NaN —— 与其让人对着一堆「算不出来」猜，不如在这里数出来，自检和界面
    可以提示重建（`rebuild_aux.py`）。
    """
    import json

    out = {"curve": 0, "opt": 0, "dates": 0, "first": "", "last": "", "stale": 0}
    if not os.path.isdir(aux_dir):
        return out
    need = [c for c in CURVE_COLS if c != "date"]
    for fn in os.listdir(aux_dir):
        if fn.startswith("opt_") and fn.endswith(".csv"):
            out["opt"] += 1
        elif fn.endswith(".csv") and not fn.startswith("_"):
            out["curve"] += 1
            try:
                # 只读表头一行，不用把整份 CSV 载进来
                with open(os.path.join(aux_dir, fn), encoding="utf-8-sig") as fh:
                    head = fh.readline()
            except Exception:
                out["stale"] += 1
                continue
            if any(c not in head for c in need):
                out["stale"] += 1
    man = os.path.join(aux_dir, "_manifest.json")
    if os.path.exists(man):
        try:
            with open(man, encoding="utf-8") as fh:
                dates = json.load(fh).get("dates") or []
            if dates:
                out["dates"] = len(dates)
                out["first"], out["last"] = dates[0], dates[-1]
        except Exception:
            pass
    return out
