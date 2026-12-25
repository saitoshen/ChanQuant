"""天勤 5m / 1h 行情的读取层：多周期加载、复权、resample。

数据由 `download_tq.py` 落在 `data_tq/`，目录结构与读取约定：

    data_tq/main/5m/RB_SHFE.csv     主连 5m，列含原始 OHLC + adj_factor
    data_tq/main/1h/RB_SHFE.csv     主连 1h
    data_tq/switch/RB_SHFE.csv      主力切换表（天勤口径）
    data_tq/contracts/5m/RB_SHFE.csv 真实合约 5m（不复权，单合约本身无换月）

**周期是「源周期 + 合并根数」而不是独立下载**。天勤只下 5m 和 1h 两种，其余周期
在本地按「同一个交易日内的连续 N 根」合并：

    15m = 5m × 3     30m = 5m × 6     2h = 1h × 2     4h = 1h × 4

不用 `df.resample("2h")` 这种按钟点对齐的写法：国内期货一天分四段
（21:00-23:00 夜盘、09:00-11:30、13:30-15:00），按钟点切会把夜盘和日盘拼进同一个
bar，或者切出 20:00-22:00 这种根本不存在的区间。按「日内第几根」分组，
跨节假日的夜盘归属也能自动对齐到交易日（见 `trading_days`）。
"""

from __future__ import annotations

import json
import os

import numpy as np
import pandas as pd

from . import specs, tqstore
from .paths import data_dir, user_dir

# 周期名 → (源周期, 合并根数)。源周期就是实际落盘的那个。
#
# `1d_tq` 是**天勤日线**，落库时 period 写的是 `1d`；`1d` 这个键留给 Tushare 的
# 日线 CSV（见 `gui/app.py` 的 PERIOD_1D）。两个键分开是因为它们的历史长度和
# 主力换月口径都不一样（Tushare 20 年、天勤 10 年出头），已存的策略配置里
# `period="1d"` 一直是 Tushare，不能因为加了天勤日线就悄悄换源。
PERIODS: dict[str, tuple[str, int]] = {
    "1d_tq": ("1d", 1),
    "5m": ("5m", 1),
    "15m": ("5m", 3),
    "30m": ("5m", 6),
    "1h": ("1h", 1),
    "2h": ("1h", 2),
    "4h": ("1h", 4),
}

# 比日线更粗的两档，由**日线合成**，不下载。
#
# 为什么不塞进上面的 `PERIODS`：那张表是「源周期 + 日内合并根数」，键全都能
# 实时订阅（`strategy_runner.RT_SEC` 按**源周期**判门禁）。把 `2d` 塞进去，
# 源周期会被判成 `1d`、门禁放行，然后实盘按一天一根跑 —— 回测是两天一根、
# 实盘是一天一根，两边的分数永远对不上，而且不报错。所以单独一张表，实时
# 门禁认不出来就自动挡住。
#
# 值 = 几根日线合成一根；0 表示「按自然周分组」而不是固定根数。
#
# 两套并存的合成周期（2026-11-25 用户口径）：`2d`/`1w` 由 **Tushare 日线**合成，
# `2d_tq`/`1w_tq` 由 **天勤日线**(1d_tq) 合成。分开的理由是展期数据源：前者配
# Tushare 展期、后者配天勤展期，混在一起会让同一条展期序列来自两家（#220）。
MULTIDAY: dict[str, int] = {"2d": 2, "1w": 0, "2d_tq": 2, "1w_tq": 0}

# 合成周期 → 底料日线周期。Tushare 合成的那两条底料是 `1d`，天勤合成的底料是
# `1d_tq`。_load_multiday / DataStore.has_period 都按这张表追溯底料，不用散落 if。
MULTIDAY_BASE: dict[str, str] = {"2d": "1d", "1w": "1d",
                                 "2d_tq": "1d_tq", "1w_tq": "1d_tq"}

# 展示顺序（GUI 的周期下拉框按这个排）。2 日 / 周线紧挨着日线，因为它们是
# 从日线合成出来的 —— 排在一起，用户一眼看得出这一组是「由日线粗化」。
PERIOD_ORDER = ["2d", "2d_tq", "1w", "1w_tq", "1d_tq", "5m", "15m", "30m", "1h", "2h", "4h"]

PERIOD_LABEL = {
    "2d": "2 日",
    "1w": "周线",
    "1d_tq": "日线",
    "2d_tq": "2 日(天勤)",
    "1w_tq": "周线(天勤)",
    "5m": "5 分钟",
    "15m": "15 分钟",
    "30m": "30 分钟",
    "1h": "1 小时",
    "2h": "2 小时",
    "4h": "4 小时",
}


def is_multiday(period: str) -> bool:
    """这个周期是不是「比日线更粗、由日线合成」的那两档。"""
    return str(period or "") in MULTIDAY


def is_daily(period: str) -> bool:
    """这个周期的时间戳是不是只到**日精度**（一天一根，或由日线合成的更粗周期）。

    判断日线口径的地方（坐标轴格式、持仓天数、年化根数）原来都写 `== "1d"`，
    加了天勤日线之后必须两处都认，否则天勤日线的横轴会显示成 `00:00`。
    2 日 / 周线的时间戳同样是日期，横轴也不能带时分。
    """
    return period in ("1d", "1d_tq") or is_multiday(period)



def source_period(period: str) -> str:
    """目标周期 → 真正要下载的那个周期。

    天勤只给 5m 和 1h 两种原生 bar，其余周期都是本地合并出来的（见上面的
    `PERIODS`）。所以补历史必须**按源周期**下：直接下 15m 存成 15m，既违背
    「周期是合并出来的」这套约定，读的时候也只会去找 5m —— 白下一场，界面上
    还是「没有数据」。1d 没有合并关系，原样返回。

    2 日 / 周线的底料也是日线，所以返回 `1d` —— 但它们**不在 `PERIODS` 里**，
    实时门禁按 `PERIODS` 查不到就会挡住（见 `MULTIDAY` 那段说明）。
    """
    if is_multiday(period):
        return "1d"
    return PERIODS.get(period, (period, 1))[0]


def tq_root() -> str:
    return os.path.join(os.path.dirname(data_dir("cn").rstrip("/\\")), "data_tq")


def main_path(symbol: str, exchange: str, period: str) -> str:
    src = PERIODS.get(period, (period, 1))[0]
    return os.path.join(tq_root(), "main", src, f"{symbol}_{exchange}.csv")


def switch_path(symbol: str, exchange: str) -> str:
    return os.path.join(tq_root(), "switch", f"{symbol}_{exchange}.csv")


def daily_csv_path(symbol: str, exchange: str) -> str:
    """期货日线 CSV（Tushare）。2 日 / 周线就是由它合成的。"""
    return os.path.join(data_dir("cn"), f"{symbol}_{exchange}.csv")


def has_period(symbol: str, exchange: str, period: str) -> bool:
    """仓库里有没有这个品种的这个周期。查 DuckDB，不再看 CSV。"""
    if is_multiday(period):
        # 合成周期不单独落盘：按底料日线判（Tushare 合成看 CSV/1d，天勤合成看 1d_tq）
        base = MULTIDAY_BASE[period]
        if base == "1d_tq":
            if tqstore.exists() and tqstore.bar_count(symbol, exchange, "1d"):
                return True
            return os.path.exists(main_path(symbol, exchange, "1d_tq"))
        if tqstore.exists() and tqstore.bar_count(symbol, exchange, "1d"):
            return True
        return os.path.exists(daily_csv_path(symbol, exchange))
    if tqstore.exists() and tqstore.bar_count(symbol, exchange, PERIODS.get(period, (period, 1))[0]):
        return True
    return os.path.exists(main_path(symbol, exchange, period))


def available_periods(symbol: str, exchange: str) -> list[str]:
    """这个品种已经能读出来的周期（按 PERIOD_ORDER 排序）。

    先一次性查出源周期，再映射到合并周期 —— 有 5m 就同时有 15m/30m，
    不必每个周期都去查一次库。
    """
    src = tqstore.periods_of(symbol, exchange) if tqstore.exists() else set()
    out = []
    for p in PERIOD_ORDER:
        if is_multiday(p):
            continue          # 合成周期不落盘，单独判（见下面）
        need = PERIODS.get(p, (p, 1))[0]
        if need in src or os.path.exists(main_path(symbol, exchange, p)):
            out.append(p)
    # 合成周期按各自的底料分别判：Tushare 合成的（2d/1w）看 Tushare 日线，
    # 天勤合成的（2d_tq/1w_tq）看天勤日线。两套可能一个有一个没有。
    multi = [p for p in PERIOD_ORDER
             if is_multiday(p) and has_period(symbol, exchange, p)]
    if multi:
        out = multi + out
    return out


def trading_days(ts: pd.Series | pd.DatetimeIndex) -> pd.Series:
    """K 线时间戳 → 交易日。夜盘（20:00 之后）算到下一个有日盘的日期。

    与 `download_tq.trading_days` 是同一套规则，两处必须一致：下载时用它对齐复权
    因子，读取时用它给 resample 分组。写错会让夜盘 bar 归到前一个交易日，
    15m/2h 这类合并周期在每天开盘那一段就会拼错。
    """
    s = pd.Series(pd.to_datetime(ts))
    day_session = pd.DatetimeIndex(sorted(set(s[s.dt.hour < 20].dt.normalize())))
    dates = s.dt.normalize().to_numpy()
    out = pd.Series(dates)
    night = (s.dt.hour >= 20).to_numpy()
    if night.any():
        night_dates = pd.to_datetime(dates[night])
        nxt = np.empty(len(night_dates), dtype="datetime64[ns]")
        if len(day_session):
            pos = day_session.values.searchsorted(night_dates, side="right")
            has = pos < len(day_session)
            if has.any():
                nxt[has] = day_session.values[pos[has]]
        else:
            has = np.zeros(len(night_dates), dtype=bool)
        if (~has).any():
            # 🔴 尾段：这一批里没有更晚的日盘（盘后 / 凌晨只写了夜盘那几根，
            # 或者 5m 只补了最近几根）⇒ 按星期顺延到下一个工作日。原来这里回
            # 退成 `dates[night]`（自然日），夜盘 bar 就被记成前一个交易日：
            # JM 2026-12-15 21:00/22:00 两根 1h 落成 12-15，复权因子按 12-15 取
            # 成 0.907785（该是 12-16 的 1.0），画图时被再折一次成了悬空的低 K 线。
            d = night_dates[~has] + pd.Timedelta(days=1)
            wd = d.weekday
            add = np.where(wd == 5, 2, np.where(wd == 6, 1, 0))
            nxt[~has] = (d + pd.to_timedelta(add, unit="D")).to_numpy()
        out.iloc[np.flatnonzero(night)] = nxt
    return out


def _cut_partial(df: pd.DataFrame, symbol: str, exchange: str, period: str,
                 drop: bool = True) -> pd.DataFrame:
    """库尾那根「还没走完」的 bar 要不要留。

    写入端（`tqfetch.write_main_many`）现在把正在走的那根也落库，好让库尾到 T 时刻；
    `tqstore.mark_partial` 会记下它的 dt，这里就是那个标记的唯一消费点。

    - `drop=True`（默认）：切掉，信号 / 回测 / 因子都拿不到半根；
    - `drop=False`：留着，给画图看盘用（图上看得见当下这根才像「补到 T」）。
    - 标记对不上序列尾根（比如标记过期 / `end` 提前截断）就**什么都不切** ——
      只能精确相等才切。用 `>=` 的话，一个陈旧标记会把后面那根完整 bar 也删掉，
      那是真正的数据损失，比多一根半根严重得多。

    切完把原标记挂到 `attrs["partial_tail"]`，调用方想提示「库里那根是半根」
    时有据可依。
    """
    if df is None or len(df) == 0:
        return df
    try:
        at = tqstore.read_partial(symbol, exchange, period)
    except Exception:      # noqa: BLE001 - 标记读不出来不该让整条读取链失败
        return df
    if at is None:
        return df
    df.attrs["partial_tail"] = at
    if not drop:
        return df
    try:
        if pd.Timestamp(df.index[-1]) == pd.Timestamp(at):
            df = df.iloc[:-1]
            df.attrs["partial_tail"] = at
    except (TypeError, ValueError):
        pass
    return df


def load_main(
    symbol: str,
    exchange: str,
    period: str = "1h",
    adjust: str = "qfq",
    start=None,
    end=None,
    drop_partial: bool = True,
) -> pd.DataFrame:
    """读主连行情，返回 index=datetime 的 DataFrame。

    `adjust` 与 `futures.load_local` 保持同一套语义：
      - `qfq`：前复权，最后一根等于真实盘面价（默认，界面显示用）；
      - `hfq`：后复权，落盘的就是这个口径，历史固定不变；
      - `none`：不复权，保留换月跳空。

    数据从 DuckDB 读（`tqstore`）。早期版本按品种存 CSV，这里保留 CSV 兜底，
    方便还没迁移的老数据继续能用；两条路径返回的列完全一致。

    列：open/high/low/close/volume/amount/open_oi/close_oi/adj_factor/trading_day。

    `amount` 是**未复权成交额（万元）**，`volume × 未复权 close × 合约乘数 / 1e4`。
    天勤原始 bar 没有这一列，但 `f_log_amount_20` 优先读 `amount`；不补的话它会
    回退到 `volume × close`（手×价），少掉逐品种不同的合约乘数，横截面排序会被
    一个品种一个常数打乱 —— 这就是同一条「成交金额对数」因子在两套日线上 IC
    差很多的主因。复权只改 OHLC，不改 amount（和 Tushare 一样）。

    `drop_partial`：库尾那根「还没走完」的 bar 默认**切掉**（信号 / 回测 / 因子
    都不能拿半根算），画图看盘传 `False` 保留。判据是写库时落的标记，不是「此刻
    还在不在走」—— 收盘之后后者判不出来。详见 `_cut_partial`。
    """
    if is_multiday(period):
        return _load_multiday(symbol, exchange, period, adjust, start, end)
    if period == "1d":
        # Tushare 日线**也走这个入口**：因子面板 / 截面第一步要拿它当跨周期底料，
        # 每条路各自去 `futures.load_local` 拼一遍的话，衍生列（期限结构 / 期权 IV）
        # 挂没挂、挂成什么口径就又漂了。合成周期（2d/1w）那边已经在用它，这里补上。
        #
        # 只补 OHLCV + 复权：`load_local` 返回的就是复权后的帧，`adj_factor`
        # 不是它的产物，下游也不按这一列再算一遍（`_load_multiday` 同样不补）。
        # 不传 start/end：CSV 一次全读，这里再切 —— 半根 bar 的判定要看全量尾部
        from .futures import load_local as _load_daily

        df = _load_daily(symbol, exchange, data_dir("cn"))
        if df is None or df.empty:
            raise FileNotFoundError(
                f"没有 {symbol}_{exchange} 的 Tushare 日线，先跑 download.py")
        if start is not None:
            df = df[df.index >= pd.Timestamp(start)]
        if end is not None:
            df = df[df.index <= pd.Timestamp(end)]
        df.attrs["symbol"] = symbol
        df.attrs["exchange"] = exchange
        df.attrs["period"] = period
        return df
    src, n = PERIODS.get(period, (period, 1))
    df = tqstore.load_bars(symbol, exchange, src, start, end) if tqstore.exists() else pd.DataFrame()

    if df.empty:
        path = main_path(symbol, exchange, period)
        if not os.path.exists(path):
            raise FileNotFoundError(
                f"没有 {symbol}_{exchange} 的 {period} 数据。"
                "先跑 `python download_tq.py --main 5m,1h --all`。"
            )
        df = pd.read_csv(path, parse_dates=["datetime"]).rename(columns={"datetime": "dt"})
        df = df.sort_values("dt").drop_duplicates("dt").set_index("dt")
        if "adj_factor" not in df.columns:
            df["adj_factor"] = 1.0
        if "trading_day" not in df.columns:
            df["trading_day"] = trading_days(df.index).to_numpy()

    # 🔴 补成交额（万元）：一定用**未复权** close，和 Tushare fut_daily 同口径。
    # 乘数走 specs（从 Tushare 日线的 amount/(volume*close) 反推，查不到退 1）。
    # 已有 amount（例如以后写库时落了这一列）就不覆盖。
    if "amount" not in df.columns:
        mult = specs.multiplier(symbol, exchange)
        if "volume" in df.columns and "close" in df.columns:
            df["amount"] = (pd.to_numeric(df["volume"], errors="coerce")
                            * pd.to_numeric(df["close"], errors="coerce")
                            * float(mult) / 1e4)

    # 库尾那根半根：写入端现在**照写**（补到 T 时刻，靠 `INSERT OR REPLACE`
    # 下一轮覆盖成完整值），标记由 `tqstore.mark_partial` 落在 meta。
    # 🔴 在这里默认切掉 —— 半根的 close/volume 是「到现在为止」的快照，谁把它
    # 当收盘价算信号、跑回测就错（2026-11-19 实测四根 cu 差 10~70 元、量只有
    # 一半，回测和实盘永远差这一根）。而**收盘之后用时间判不出来**：
    # `barclock.is_unfinished` 问的是「此刻还在走吗」，事后一律 False。
    # 画图/看盘要看到当下这根就传 `drop_partial=False`。
    df = _cut_partial(df, symbol, exchange, src, drop_partial)

    mode = (adjust or "none").lower()
    f = pd.to_numeric(df["adj_factor"], errors="coerce").fillna(1.0).to_numpy(float)
    if mode == "qfq":
        last = f[-1] if len(f) and f[-1] > 0 else 1.0
        f = f / last
    elif mode == "none":
        f = np.ones(len(f))
    out = df.copy()
    for col in ("open", "high", "low", "close"):
        if col in out.columns:
            out[col] = out[col].to_numpy(float) * f

    if n > 1:
        out = merge_bars(out, n, mode=resample_mode())
    # 复权用过的缩放系数留着：一跳是真实世界里的固定金额，回测算滑点时要按它
    # 换回复权价口径（见 `BacktestConfig.slip_amount`）。merge_bars 的聚合表是
    # 写死的，这一列只能合并之后再挂；因子层不看它，只是多一列元数据。
    out["price_scale"] = pd.Series(f, index=df.index).reindex(out.index).to_numpy(float)
    # 因子层要靠它认品种（品种季节性日历、按品种的口径判断）。attrs 不走
    # 计算，只当元数据；merge_bars 里 copy 过，所以放在最后挂。
    out.attrs["symbol"] = symbol
    out.attrs["exchange"] = exchange
    out.attrs["period"] = period
    if "partial_tail" in df.attrs:
        out.attrs["partial_tail"] = df.attrs["partial_tail"]
    return out


# ---------------------------------------------------------------------------
# 合成方式（2h / 4h / 30m / 15m 怎么切）
# ---------------------------------------------------------------------------
#
# 用户 2026-12-02：「2h 和 4h 是按自然时间 resample 的，21 点开盘或 9 点开盘后
# 1 个小时就一根 K 线不合理，改成可以选『自然时间』或『有效交易时段』」。
#
# 两档的差别只在**分组键**，OHLC 聚合口径完全一样：
#
#   clock   自然时间   = 同一交易日内每 n 根源周期 bar 切一根（老行为）。
#                       休市那段时间不占 bar，所以「11:00（只有半小时）+
#                       13:00（一小时）」会被拼成一根 —— 跨了午休。
#   session 有效交易时段 = 在上面基础上**休市就重新起头**：相邻两根的空档超过
#                       一个源周期 ⇒ 新的一段，段内再每 n 根切一根。夜盘 21:00
#                       一定是新的一段，所以不会再出现「14:00 和 21:00 拼进
#                       同一根 2h」。
#
# 还有一条**不管选哪档都成立**的修正：交易日一律按**时间戳**重算
# （`trading_days()`），不再信库里存的 `trading_day` 列。那一列里夜盘
# （21:00 / 22:00）写的还是**前一个日历日**，于是「14:00 的日盘尾巴」和
# 「21:00 的夜盘开头」被当成同一个交易日的连续两根 ⇒ 2h 的那一根 open 是
# 14:00 的开盘价、close 是 21:00 的收盘价（2026-12-02 实测 NR：`21:00` 那根
# O=16300 C=16415，16300 正是 14:00 那根 1h 的开盘）。实时那条路走
# `resample()` 本来就会重算，历史这条路不重算 —— 两条路口径不一样，拼起来
# 就是碎的。

RESAMPLE_MODES: dict[str, str] = {
    "clock": "自然时间（交易日内每 N 根一根）",
    "session": "有效交易时段（休市不累计，每个时段重新起头）",
}
RESAMPLE_MODE_DEFAULT = "clock"
_MODE_FILE = "resample.json"
_mode_cache: str | None = None


def _mode_path() -> str:
    return os.path.join(user_dir(), _MODE_FILE)


def resample_mode() -> str:
    """当前合成方式（`clock` / `session`）。读一次缓存在进程里。

    读不出来一律回 `clock`：老行为是「已知的样子」，不能因为一个坏文件
    就把所有 K 线换成另一套边界 —— 那会让历史回测和实盘信号同时漂。
    """
    global _mode_cache
    if _mode_cache in RESAMPLE_MODES:
        return _mode_cache
    _mode_cache = RESAMPLE_MODE_DEFAULT
    try:
        with open(_mode_path(), encoding="utf-8") as fh:
            got = str((json.load(fh) or {}).get("mode") or "")
        if got in RESAMPLE_MODES:
            _mode_cache = got
    except Exception:                    # noqa: BLE001 - 没配过就是默认
        pass
    return _mode_cache


def set_resample_mode(mode: str) -> bool:
    """写入合成方式。**下次启动生效** —— 已加载的帧不回头重算。"""
    global _mode_cache
    if mode not in RESAMPLE_MODES:
        return False
    try:
        os.makedirs(os.path.dirname(_mode_path()), exist_ok=True)
        tmp = _mode_path() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"mode": mode}, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, _mode_path())
    except Exception:                    # noqa: BLE001
        return False
    _mode_cache = mode
    return True


def _src_minutes(idx) -> float:
    """源周期多少分钟 —— 从**相邻时间戳的中位差**反推。

    不传周期进来是有意的：`merge_bars` 的调用点太多（历史 / 实时 / 自检），
    多一个参数就多一个「有人忘了传」的口径分叉。中位差对断口免疫（午休、
    隔夜只占少数），只在整段只有一根时才失效 —— 那时也不需要判段。
    """
    try:
        d = pd.DatetimeIndex(idx).to_series().diff().dt.total_seconds()
        v = float(d.dropna().median()) / 60.0
        return v if v == v and v > 0 else 0.0
    except Exception:                    # noqa: BLE001
        return 0.0


def session_runs(idx, src_min: float | None = None) -> np.ndarray:
    """把序列切成「连续交易段」，返回每根所属的段号（从 0 起）。

    判据：相邻两根的时间差**正好等于**一个源周期 ⇒ 还是同一段；否则
    （午休、15:00→21:00、隔夜、周末、节假日）⇒ 新的一段。这样不需要交易
    时段表，也不会被「某些品种 10:15-10:30 休息、某些不休息」绕进去。

    段号是**全局递增**的，配合交易日一起当分组键；只在 `session` 档用。
    """
    t = pd.DatetimeIndex(idx)
    n = len(t)
    if n == 0:
        return np.zeros(0, dtype=int)
    step = (src_min if src_min is not None else _src_minutes(t)) * 60.0
    if step <= 0:
        return np.zeros(n, dtype=int)
    secs = t.to_series().diff().dt.total_seconds().to_numpy()
    new = np.ones(n, dtype=bool)
    if n > 1:
        # 差值为 NaN（第一根）或「一跳」才算连续；重复时间戳也当新段
        new[1:] = ~(np.abs(secs[1:] - step) < 1.0)
    return np.cumsum(new) - 1


def merge_bars(df: pd.DataFrame, n: int, mode: str | None = None) -> pd.DataFrame:
    """把同一交易日内的连续 n 根合成一根。

    - open 取第一根，close 取最后一根，high/low 取极值，量额持仓累加；
    - datetime 用**最后一根**的时间（bar 结束时刻），与天勤原生 bar 的口径一致；
    - 一天内不足 n 根的尾巴保留成一根（不丢数据）—— 期货日盘常有 3 根 1h
      而夜盘只有 2 根，按整日切会把尾巴切掉。
    - `mode` 见上面的 `RESAMPLE_MODES`：`session` 档休市就重新起头。
    """
    if n <= 1 or df.empty:
        return df
    d = df.copy()
    mode = mode or resample_mode()
    # 🔴 交易日按**时间戳**重算，不信库里那一列（夜盘写的是前一个日历日，
    # 会把 14:00 和 21:00 拼进同一根，见上面的说明）。
    # 索引不是时间（自检里偶尔这么造）就退回原来那一列，别把调用方搞挂。
    if isinstance(d.index, pd.DatetimeIndex):
        d["trading_day"] = trading_days(d.index).to_numpy()
    elif "trading_day" not in d.columns:
        d["trading_day"] = ""
    keys = [d["trading_day"]]
    if mode == "session":
        d["_run"] = session_runs(d.index)
        keys.append(d["_run"])
    d["_g"] = d.groupby(keys, sort=False).cumcount() // n
    gk = keys + [d["_g"]]
    agg = {
        "open": "first",
        "high": "max",
        "low": "min",
        "close": "last",
        "volume": "sum",
        "amount": "sum",
        "open_oi": "last",
        "close_oi": "last",
        "adj_factor": "last",
        "trading_day": "first",
    }
    agg = {k: v for k, v in agg.items() if k in d.columns}
    g = d.groupby(gk, sort=True)
    out = g.agg(agg)
    # bar 的时间取**每组最后一根**（收盘时刻口径）。
    #
    # 🔴 这里原来是 `g.apply(lambda x: x.index[-1], include_groups=False)`。
    # pandas 3.0 下「groupby + Python lambda」是整条实时链路最大的热点：
    # 8000 根 118ms、24000 根 353ms，而这个函数在实盘 worker 里**每轮 tick
    # 每个订阅（品种×周期）**都要跑一遍 ⇒ 空闲就吃掉一个核、反复抢 GIL，
    # 主线程（研究页回测 / 查看回测 / 画图）被饿到几十秒不响应
    # （2026-12-08 py-spy 20 秒采样：60% 自耗时都在这行）。
    #
    # `g.tail(1)` 是同一语义的向量化写法（每组留最后一行），实测 0.9ms / 2.4ms
    #（131×/147×），索引逐位一致（含重复时间戳、session 档）。
    # 排序要跟着 `g.agg(sort=True)` 走：分组键排一遍，否则输入不是按时间排的时候
    # 两边的行序会错开（agg 是按键排的，tail 是按原始行序给的）。
    last_rows = g.tail(1)
    order = [c for c in ("trading_day", "_run", "_g") if c in last_rows.columns]
    if order:
        last_rows = last_rows.sort_values(order, kind="stable")
    if len(last_rows) == len(out):
        out.index = pd.DatetimeIndex(last_rows.index)
    else:                                  # 兜底：真对不上就退回慢的那条，别出错数
        idx = g.apply(lambda x: x.index[-1], include_groups=False)
        out.index = pd.DatetimeIndex(idx.to_numpy())
    out.index.name = "datetime"
    return out


def merge_days(df: pd.DataFrame, period: str = "2d") -> pd.DataFrame:
    """把**日线**合成更粗的周期：2 日 / 周线。

    - `2d`：按**行序两两成对**。不能按自然日分（周末和节假日会让「2 日」变成
      跨四个自然日的一根），也不能从尾部往前配（每天新来一根，配对就整体错位
      一格，同一段历史昨天算出来和今天算出来不是同一根 K 线）。
    - `1w`：按 ISO 周（周一到周日）分组。这是**绝对**的分组键 —— 新来一根不会
      让历史重新分组，所以周线在增量场景下是稳的；2 日线做不到这一点，实时段
      因此不放行（见 `MULTIDAY` 和 `strategy_runner` 的门禁）。

    OHLC 聚合口径与 `merge_bars` 一致：开取第一根、收取最后一根、高低取极值、
    量额累加；index 用**组内最后一根**的时间（这根 bar 的收盘时刻），
    `trading_day` 也取最后一根 —— 下游按它对期限结构 / 期权 IV，取第一天会
    提前用上当时还没公布的数。

    其余列（`adj_factor` / `price_scale` / 展期、期权这些衍生列 / `open_interest`）
    一律取组内最后一根：它们都是「那一天的值」，不是流量，累加没有意义。
    """
    if df is None or df.empty or not is_multiday(period):
        return df
    d = df.copy()
    if "trading_day" in d.columns:
        day = pd.to_datetime(d["trading_day"])
    else:
        day = pd.Series(pd.DatetimeIndex(d.index), index=d.index)
    if period == "1w":
        key = day.dt.to_period("W")
    else:
        key = pd.Series(np.arange(len(d)) // max(1, int(MULTIDAY[period])), index=d.index)
    d["_g"] = key.to_numpy()

    agg: dict[str, str] = {}
    for col in d.columns:
        if col == "_g":
            continue
        if col == "open":
            agg[col] = "first"
        elif col == "high":
            agg[col] = "max"
        elif col == "low":
            agg[col] = "min"
        elif col in ("volume", "amount"):
            agg[col] = "sum"
        else:
            agg[col] = "last"

    g = d.groupby("_g", sort=True)
    out = g.agg(agg)
    idx = g.apply(lambda x: x.index[-1], include_groups=False)
    out.index = pd.DatetimeIndex(idx.to_numpy())
    out.index.name = df.index.name
    # attrs 里挂着品种 / 交易所（`factors_ext` 靠它认品种，季节性、仓单、基差
    # 那几片因子都从这儿取）。groupby 出来是个新 DataFrame，不显式搬一次的话
    # 合成周期上这些因子会整列 NaN —— 而且不报错，只是「没数据」
    try:
        out.attrs.update(getattr(df, "attrs", None) or {})
    except Exception:      # noqa: BLE001
        pass
    return out


def _load_multiday(
    symbol: str,
    exchange: str,
    period: str,
    adjust: str = "qfq",
    start=None,
    end=None,
    drop_partial: bool = True,
) -> pd.DataFrame:
    """2 日 / 周线：读底料日线，再合成。

    底料按周期分（2026-11-25 用户口径）：
    - `2d`/`1w` → Tushare 日线 CSV（`futures.load_local`），17 年、覆盖全品种；
    - `2d_tq`/`1w_tq` → 天勤日线（`load_main(..., "1d_tq")`），十年出头。

    两套分开是为了展期数据源能对上底料：Tushare 底料配 Tushare 展期、天勤底料
    配天勤展期，混用会让同一条展期序列一半来自 Tushare 一半来自天勤（#220）。

    注意**先合成再按 start/end 切**：2 日线是「行序两两成对」，先切再合会让
    不同的起始日期切出不同的配对，同一根历史 K 线在两张图上长得不一样。
    """
    base = MULTIDAY_BASE[period]
    if base == "1d_tq":
        # 不传 start/end：必须先把全部日线合成完，再在下面统一切 —— 先切再合
        # 会让 2 日线的两两配对随起始日期变化，同一历史 bar 在两张图上不一样。
        daily = load_main(symbol, exchange, "1d_tq", adjust=adjust,
                          drop_partial=drop_partial)
    else:
        from .futures import load_local as _load_daily

        daily = _load_daily(symbol, exchange, data_dir("cn"), adjust=adjust)
    out = merge_days(daily, period)
    if start is not None:
        out = out[out.index >= pd.Timestamp(start)]
    if end is not None:
        out = out[out.index <= pd.Timestamp(end)]
    out.attrs["symbol"] = symbol
    out.attrs["exchange"] = exchange
    out.attrs["period"] = period
    return out


def resample(df: pd.DataFrame, n: int) -> pd.DataFrame:
    """把**源周期**序列按 n 根合成目标周期，口径与 `load_main` 完全一致。

    实时订阅为了和本地历史对得上，必须走同一条合并规则：15m/30m 的历史是 5m×3/×6
    按交易日内 cumcount 切出来的；直接订天勤原生 15m，时间边界差一截（原生落在
    :00/:15/:30/:45，合并落在 :10/:25/:40/:55），拼起来就是碎的。所以订阅源周期，
    再用这个函数合到目标周期。2h/4h 同理走 1h。
    """
    if df is None or df.empty or n <= 1:
        return df
    d = df.copy()
    return merge_bars(d, n, mode=resample_mode())


def summary() -> dict:
    """统计天勤数据的覆盖情况，给界面和自检用。"""
    st = tqstore.stats()
    out = {"root": tq_root(), "exists": bool(st.get("exists")), "db": st.get("path"),
           "kind": st.get("kind", "none"),
           "size_mb": st.get("size_mb", 0), "periods": {}, "switch_files": 0,
           "contracts": st.get("contracts") or {}}
    if not out["exists"]:
        return out
    for p, info in (st.get("periods") or {}).items():
        out["periods"][p] = {
            "files": info.get("symbols", 0),
            "rows": info.get("rows", 0),
            "first": info.get("first", ""),
            "last": info.get("last", ""),
        }
    out["switch_files"] = (st.get("switch") or {}).get("symbols", 0)
    return out
