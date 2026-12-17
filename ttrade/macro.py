"""宏观数据：抓取、存储、读取。

## 为什么单开一组表，塞进 `edb.duckdb`

EDB 那个库本来就是「基本面/宏观指标」的容器，只是原来的 243 个指标全是**品种
级**的（螺纹的仓单、豆粕的压榨利润）。宏观指标是**市场级**的（SHIBOR、CPI、
美元指数），没有品种维度 —— 所以另开两张表，不跟 `edb_meta` / `edb_series`
混在一起，免得 `edb.varieties()` 之类的接口被空品种污染。

    macro_meta    code 主键 + 中文名 / 频率 / 单位 / 数据源
    macro_series  (code, dt) 主键 + value

## 数据源有两家，因为单靠一家凑不齐 25 个

- **Tushare**：SHIBOR、美债收益率曲线、实际收益率、离岸人民币、标普/纳指/
  恒生/日经、CPI/PPI/M0M1M2/GDP、社融。优点是稳定、字段干净。
- **东方财富**：制造业 PMI（Tushare 那个接口在当前账号上字段对不上）、
  美元指数（Tushare 的 `fx_daily` 没有 UDI）；外加 `usdcnh_em` / `dxy_em`
  两条**独立口径**（不是替代品，见 `_em_fx` 的说明）。两家都是公开的
  行情/宏观接口。

**LPR 两家都没有**。它只在中国货币网的接口里，那个路径已经 404。所以
`lpr_1y` / `lpr_5y` 两个 code 保留了定义但抓不到数据 —— 因子照样注册，
读出来是 NaN，`filter_available()` 会把它们从可用列表里剔掉。**不做假数据**：
拿 SHIBOR 1Y 顶替 LPR 会让「利率因子」看起来齐全，实际是错的。

## PIT：日期存的是**发布日**，不是统计期

CPI 一月的值要到二月十号左右才公布。如果按「统计期」存成 2024-01-31，
回测里一月底就能看到一月的 CPI —— 那是未来函数，而且是最容易忽略的一种。

所以月频/季频指标一律换算成**发布日**再入库：

- PMI：当月最后一天（统计局月末当天发布）
- CPI / PPI / M0M1M2 / 社融：次月 10 日（惯例是 9-15 日之间）
- GDP：季后 20 天
- LPR：当月 20 日

这个换算是**近似**的，误差在几天量级。因子层再统一滞后 1 个交易日，把
「当天发布、当天就能用」这种乐观假设也挡掉。
"""

from __future__ import annotations

import os
import time
from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd

from . import edb as E

SCHEMA_VERSION = "1"

# 单次请求的起始日期。SHIBOR 从 2006 年开始，美债从 1990 年，都够用。
DEFAULT_START = date(2006, 1, 1)

# 增量回看天数：宏观数据会被修订（尤其 GDP、社融），往前多抓一点覆盖住
OVERLAP_DAYS = 400

DDL = [
    """
    CREATE TABLE IF NOT EXISTS macro_meta (
        code   VARCHAR PRIMARY KEY,
        name   VARCHAR,
        freq   VARCHAR,
        unit   VARCHAR,
        source VARCHAR
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS macro_series (
        code  VARCHAR NOT NULL,
        dt    DATE    NOT NULL,
        value DOUBLE,
        PRIMARY KEY (code, dt)
    )
    """,
]

# ------------------------------------------------------------------ 定义
# code -> (中文名, 频率, 单位, 数据源说明)
# 频率：D 日 / M 月 / Q 季
SERIES: dict[str, tuple[str, str, str, str]] = {
    "shibor_on":  ("SHIBOR 隔夜", "D", "%", "tushare.shibor"),
    "shibor_3m":  ("SHIBOR 3M", "D", "%", "tushare.shibor"),
    "lpr_1y":     ("LPR 1 年", "M", "%", "（暂无数据源）"),
    "lpr_5y":     ("LPR 5 年", "M", "%", "（暂无数据源）"),
    "us_y2":      ("美债 2 年", "D", "%", "tushare.us_tycr"),
    "us_y10":     ("美债 10 年", "D", "%", "tushare.us_tycr"),
    "us_10y2y":   ("美债 10Y−2Y", "D", "%", "派生：us_y10 − us_y2"),
    "us_real10":  ("美债实际 10 年", "D", "%", "treasury.real_yield"),
    "us_real5":   ("美债实际 5 年", "D", "%", "treasury.real_yield"),
    # 🔴 叫「10Y−5Y」不叫「10Y−2Y」：实际利率曲线**没有 2Y**
    # （财政部 `daily_treasury_real_yield_curve` 与 Tushare `us_trycr` 都只有
    #  5/7/10/20/30，2 年期 TIPS 是 2024 年才恢复发行的新品种，这张常期限表不覆盖；
    #  FRED 也没有对应序列，`DFII2` 不存在）。名字必须诚实，否则以后看到
    # 「实际 10Y−2Y」会去查 2Y 实际利率，查不到还以为是数据没补。
    # 要真的 10Y−2Y 实际利差，得自己从 TIPS 逐券报价算，那是另一个工程。
    "us_real10_5": ("美债实际 10Y−5Y", "D", "%",
                    "派生：us_real10 − us_real5"),
    "us_real30":  ("美债实际 30 年", "D", "%", "treasury.real_yield"),
    # 实际利率曲线斜率的两端：10Y−5Y 是「中段陡平」，30Y−10Y 是「长端陡平」。
    # 两条一起看才分得清「整条曲线在平移」还是「某一段单独变形」
    # （2026-12-10 用户要求同时做这两条）。
    "us_real30_10": ("美债实际 30Y−10Y", "D", "%",
                     "派生：us_real30 − us_real10"),
    # 美联储政策利率：纽约联储官方 API（FRED 连不上、Tushare 无此接口）
    "us_fed_target": ("美联储目标利率中值", "D", "%",
                      "nyfed.effr(targetRateFrom/To 中值)"),
    "us_effr":       ("联邦基金有效利率 EFFR", "D", "%", "nyfed.effr"),
    "dxy":        ("美元指数", "D", "点", "eastmoney.UDI"),
    "usdcnh":     ("美元兑离岸人民币", "D", "元", "tushare.fx_daily"),
    "usdcnh_em":  ("美元兑离岸人民币·东财", "D", "元", "eastmoney.133.USDCNH"),
    "dxy_em":     ("美元指数·东财", "D", "点", "eastmoney.100.UDI"),
    "spx":        ("标普 500", "D", "点", "tushare.index_global"),
    "ixic":       ("纳斯达克", "D", "点", "tushare.index_global"),
    "hsi":        ("恒生指数", "D", "点", "tushare.index_global"),
    "n225":       ("日经 225", "D", "点", "tushare.index_global"),
    "spx_vol20":  ("标普 20 日波动", "D", "%", "派生：spx 收益的 20 日年化标准差"),
    "cn_pmi_mfg": ("制造业 PMI", "M", "点", "eastmoney.RPT_ECONOMY_PMI"),
    "cn_cpi_yoy": ("CPI 同比", "M", "%", "tushare.cn_cpi"),
    "cn_ppi_yoy": ("PPI 同比", "M", "%", "tushare.cn_ppi"),
    "cn_m1_yoy":  ("M1 同比", "M", "%", "tushare.cn_m"),
    "cn_m2_yoy":  ("M2 同比", "M", "%", "tushare.cn_m"),
    "cn_sf_inc":  ("社融增量", "M", "亿元", "tushare.sf_month"),
    "cn_sf_cum":  ("社融存量", "M", "亿元", "tushare.sf_month"),
    "cn_gdp_yoy": ("GDP 同比", "Q", "%", "tushare.cn_gdp"),
}

CODES = list(SERIES)


# ------------------------------------------------------------------ 存储
def _connect(read_only: bool = False):
    """复用 `edb.connect`：同一个文件，同一套锁重试逻辑。"""
    from contextlib import contextmanager

    @contextmanager
    def _cm():
        with E.connect(read_only=read_only) as con:
            if not read_only:
                for ddl in DDL:
                    con.execute(ddl)
            yield con

    return _cm()


#: 单条序列抓取的超时秒数。超时就把这条判「失败」继续下一条。
#:
#: 🔴 为什么需要（2026-12-11 用户报「8 点 30 开始，到 8 点 38 还没有动」）：
#: `fetch()` 里是 Tushare / 东财 / 财政部的网络请求，**一个都没有设超时**。
#: Tushare 的连接偶尔会挂住（服务端半开、DNS 卡住、代理拦着），`requests`
#: 默认 `timeout=None` = **永远等**。表现就是进度条停在「读取本地库…」
#: 一动不动，日志也不再出新行 —— 只有当轮的第一条 `progress` 还没发出来，
#: 用户完全看不出是在跑还是死了。
#:
#: 90 秒是拍的：单条序列正常 0.2~3 秒（PMI / 社融那条东财分页最慢约 2 秒），
#: 90 秒还没回来基本可以认定这条废了。26 条序列全挂也就 40 分钟，比「无限等」
#: 好得多；而且下面 `update()` 会**逐条发进度**，前几条失败时用户立刻能看见。
FETCH_TIMEOUT = 90.0


def fetch_watchdog(code: str, api=None, timeout: float | None = None,
                   since: date | None = None) -> pd.Series:
    """`fetch()` 的**带超时**版本：超时返回空 Series（当作「无数据」）。

    `since` 传给 `fetch()` 作为增量起点（库里最后一天往前 `OVERLAP_DAYS` 天），
    没有本地记录时传 None 走全史 `DEFAULT_START`。

    ⚠️ 副作用要说清楚：超时后那个线程**还在后台跑**（Python 没有强制杀线程的
    办法）。它跑完会自己退出，不会累积 —— 前提是 `fetch()` 里没有死循环。
    如果哪天真的无限挂，进程退出时那些线程会被一起带走，不影响启动。

    用 daemon 线程：主流程退出时不阻塞解释器关闭。
    """
    import threading

    box: list = []
    err: list = []

    def _run():
        try:
            box.append(fetch(code, api=api, since=since))
        except Exception as exc:            # noqa: BLE001 - fetch 本来就不该抛
            err.append(exc)

    th = threading.Thread(target=_run, name=f"macro-fetch-{code}", daemon=True)
    th.start()
    lim = FETCH_TIMEOUT if timeout is None else float(timeout)
    th.join(lim)
    if th.is_alive():
        # 超时：判这条失败，继续下一条。**记下来**，不然用户以为「这条真没数据」
        raise TimeoutError(f"{code} 抓取超时（{lim:.0f}s）")
    if err:
        raise err[0]
    return box[0] if box else pd.Series(dtype=float)


def _insert(con, table: str, df: pd.DataFrame) -> None:
    if df is None or len(df) == 0:
        return
    con.register("_macro_batch", df)
    try:
        con.execute(
            f"INSERT OR REPLACE INTO {table} SELECT "
            + ", ".join(df.columns)
            + " FROM _macro_batch"
        )
    finally:
        con.unregister("_macro_batch")


def upsert_meta(con) -> int:
    df = pd.DataFrame(
        [(c, n, f, u, s) for c, (n, f, u, s) in SERIES.items()],
        columns=["code", "name", "freq", "unit", "source"],
    )
    _insert(con, "macro_meta", df)
    return len(df)


# ------------------------------------------------------------------ 抓取
def _retry(fn, *a, **kw):
    """网络请求重试。宏观接口偶尔 502，不值得为一次抖动丢掉整轮。"""
    last = None
    for i in range(3):
        try:
            return fn(*a, **kw)
        except Exception as exc:  # noqa: BLE001
            last = exc
            if i < 2:
                time.sleep(1.5 * (i + 1))
    raise last  # type: ignore[misc]


def _span(start: date, end: date, years: int = 3):
    """把区间切成年份块。**Tushare 单次返回上限 2000 行**，日频十年就是
    2500 行 —— 不分块的话拿到的是「最近 2000 行」，前面五年静默消失。
    这个问题不会报错，只会让因子的历史莫名变短。"""
    cur = start
    while cur < end:
        nxt = min(date(cur.year + years, 1, 1) - timedelta(days=1), end)
        yield cur, nxt
        cur = nxt + timedelta(days=1)


def _tushare_series(api, code: str, start: date | None = None) -> pd.Series:
    """从 Tushare 拉一条日频序列。返回 index=date 的 float Series。

    `start` 是增量起点：库里有记录时只从 `last - OVERLAP_DAYS` 拉，不再每轮
    从 2006 年整段重下（2026-12-15 用户反馈「下载很慢、还超时」：以前每次
    SHIBOR 7 个块、美元指数 6 币种 × 7 块 = 42 个请求，一轮上百个请求，
    碰上 Tushare 限频/抖动就一个个撞 90 秒超时）。
    """
    s, e = (start or DEFAULT_START), date.today()
    if s > e:                       # 库尾已到未来（换了机器时钟）不当空跑
        s = e

    if code in ("shibor_on", "shibor_3m"):
        field = "on" if code == "shibor_on" else "3m"
        parts = [_pick(_retry(api.shibor, start_date=a.strftime("%Y%m%d"),
                              end_date=b.strftime("%Y%m%d")), "date", field)
                 for a, b in _span(s, e)]
        return _concat(parts)

    if code in ("us_y2", "us_y10"):
        field = "y2" if code == "us_y2" else "y10"
        parts = [_pick(_retry(api.us_tycr, start_date=a.strftime("%Y%m%d"),
                              end_date=b.strftime("%Y%m%d")), "date", field)
                 for a, b in _span(s, e)]
        return _concat(parts)

    if code == "us_real10":
        parts = [_pick(_retry(api.us_trycr, start_date=a.strftime("%Y%m%d"),
                              end_date=b.strftime("%Y%m%d")), "date", "y10")
                 for a, b in _span(s, e)]
        return _concat(parts)

    if code in ("usdcnh", "dxy"):
        if code == "dxy":
            return _dxy(api, start=s)
        # 美元指数在 Tushare 的外汇表里叫 `USDOLLAR.FXCM`，但它 2023-06 就断更了，
        # 而且量纲是 12947 这种（不是 104 那种 DXY 点数）—— 所以不用它，
        # 改成用六个构成货币按 ICE 官方公式合成，见 `_dxy()`。
        parts = []
        for a, b in _span(s, e):
            df = _retry(api.fx_daily, ts_code="USDCNH.FXCM",
                        start_date=a.strftime("%Y%m%d"),
                        end_date=b.strftime("%Y%m%d"))
            if df is None or len(df) == 0:
                continue
            # 外汇给的是买卖价，取中间价：只取一边会带进半个点差的水平偏移
            mid = (pd.to_numeric(df["bid_close"], errors="coerce")
                   + pd.to_numeric(df["ask_close"], errors="coerce")) / 2.0
            parts.append(_finish(df["trade_date"], mid))
        return _concat(parts)

    if code in ("spx", "ixic", "hsi", "n225"):
        tag = {"spx": "SPX", "ixic": "IXIC", "hsi": "HSI", "n225": "N225"}[code]
        parts = [_pick(_retry(api.index_global, ts_code=tag,
                              start_date=a.strftime("%Y%m%d"),
                              end_date=b.strftime("%Y%m%d")),
                       "trade_date", "close")
                 for a, b in _span(s, e)]
        return _concat(parts)

    if code in ("cn_cpi_yoy", "cn_ppi_yoy", "cn_m1_yoy", "cn_m2_yoy",
                "cn_sf_inc", "cn_sf_cum", "cn_gdp_yoy", "cn_pmi_mfg"):
        return _cn_monthly(api, code)

    return pd.Series(dtype=float)


def _concat(parts: list[pd.Series]) -> pd.Series:
    parts = [p for p in parts if p is not None and len(p)]
    if not parts:
        return pd.Series(dtype=float)
    s = pd.concat(parts)
    s = s[~s.index.duplicated(keep="last")].sort_index()
    return s


# ICE 美元指数公式：六个构成货币的几何加权
#   DXY = 50.14348112 × EURUSD^-0.576 × USDJPY^0.136 × GBPUSD^-0.119
#         × USDCAD^0.091 × USDSEK^0.042 × USDCHF^0.036
# 权重之和正好是 0，常数 50.14 让指数在 1973 年 3 月基准日等于 100。
_DXY_BASKET = [
    ("EURUSD.FXCM", -0.576), ("USDJPY.FXCM", 0.136), ("GBPUSD.FXCM", -0.119),
    ("USDCAD.FXCM", 0.091), ("USDSEK.FXCM", 0.042), ("USDCHF.FXCM", 0.036),
]


def _fx_mid(api, ts_code: str, start: date, end: date) -> pd.Series:
    parts = []
    for a, b in _span(start, end):
        df = _retry(api.fx_daily, ts_code=ts_code,
                    start_date=a.strftime("%Y%m%d"),
                    end_date=b.strftime("%Y%m%d"))
        if df is None or len(df) == 0:
            continue
        mid = (pd.to_numeric(df["bid_close"], errors="coerce")
               + pd.to_numeric(df["ask_close"], errors="coerce")) / 2.0
        parts.append(_finish(df["trade_date"], mid))
    return _concat(parts)


def _dxy(api, start: date | None = None) -> pd.Series:
    """用六个构成货币合成美元指数。

    为什么不用现成的：Tushare 的 `USDOLLAR.FXCM` 2023-06 断更，量纲还是
    12947 这种；东方财富的 `100.UDI` 网络不稳（代理经常断）。自己合成
    反而最稳 —— 六个货币对全都有 2006 年以来的日线，公式是公开的。

    `start` 同 `_tushare_series`：增量时只拉最近一段，6 个币种各 1 个请求。
    """
    frames = {}
    for code, w in _DXY_BASKET:
        s = _fx_mid(api, code, start or DEFAULT_START, date.today())
        if len(s) == 0:
            return pd.Series(dtype=float)
        frames[w] = s
    df = pd.DataFrame({str(w): s for w, s in frames.items()}).dropna()
    if df.empty:
        return pd.Series(dtype=float)
    acc = pd.Series(np.log(50.14348112), index=df.index)
    for w, s in frames.items():
        acc = acc + float(w) * np.log(df[str(w)])
    return np.exp(acc)


def _pick(df, date_col: str, value_col: str) -> pd.Series:
    if df is None or len(df) == 0 or value_col not in df.columns:
        return pd.Series(dtype=float)
    return _finish(df[date_col], pd.to_numeric(df[value_col], errors="coerce"))


def _finish(raw_dates, values) -> pd.Series:
    d = pd.to_datetime(raw_dates, errors="coerce", format="mixed")
    s = pd.Series(values.to_numpy(dtype=float), index=pd.DatetimeIndex(d))
    s = s[~s.index.isna()].dropna().sort_index()
    return s[~s.index.duplicated(keep="last")]


def _month_end(month: str) -> pd.Timestamp:
    return pd.Timestamp(month + "01") + pd.offsets.MonthEnd(0)


def _cn_monthly(api, code: str) -> pd.Series:
    """中国月频/季频指标：统一换算成**发布日**再返回。

    见模块开头的 PIT 说明。这里不追求精确到天，只要不早于真实发布日太多。
    """
    start, end = "200601", pd.Timestamp.today().strftime("%Y%m")

    if code == "cn_pmi_mfg":
        df = _retry(api.cn_pmi, start_m=start, end_m=end,
                    fields="month,PMI010000")
        if df is None or len(df) == 0 or "PMI010000" not in df.columns:
            return pd.Series(dtype=float)
        pub = df["month"].map(_month_end)
        return _finish(pub, pd.to_numeric(df["PMI010000"], errors="coerce"))

    if code == "cn_cpi_yoy":
        df = _retry(api.cn_cpi, start_m=start, end_m=end)
        return _monthly_pub(df, "month", "nt_yoy", lag_months=1)

    if code == "cn_ppi_yoy":
        df = _retry(api.cn_ppi, start_m=start, end_m=end)
        return _monthly_pub(df, "month", "ppi_yoy", lag_months=1)

    if code in ("cn_m1_yoy", "cn_m2_yoy"):
        field = "m1_yoy" if code == "cn_m1_yoy" else "m2_yoy"
        df = _retry(api.cn_m, start_m=start, end_m=end)
        return _monthly_pub(df, "month", field, lag_months=1)

    if code in ("cn_sf_inc", "cn_sf_cum"):
        field = "inc_month" if code == "cn_sf_inc" else "stk_endval"
        df = _retry(api.sf_month, start_m=start, end_m=end)
        return _monthly_pub(df, "month", field, lag_months=1)

    if code == "cn_gdp_yoy":
        y = int(start[:4])
        start_q = f"{y}Q1"
        end_q = f"{pd.Timestamp.today().year}Q4"
        df = _retry(api.cn_gdp, start_q=start_q, end_q=end_q)
        if df is None or len(df) == 0:
            return pd.Series(dtype=float)
        pub = df["quarter"].map(_quarter_pub)
        return _finish(pub, pd.to_numeric(df["gdp_yoy"], errors="coerce"))

    return pd.Series(dtype=float)


def _monthly_pub(df, month_col: str, value_col: str,
                 lag_months: int = 1) -> pd.Series:
    if df is None or len(df) == 0 or value_col not in df.columns:
        return pd.Series(dtype=float)
    m = df[month_col].astype(str)
    pub = pd.to_datetime(m + "01", errors="coerce") + pd.offsets.MonthBegin(lag_months)
    pub = pub + pd.Timedelta(days=9)      # 次月 10 号左右发布
    return _finish(pub, pd.to_numeric(df[value_col], errors="coerce"))


def _quarter_pub(q) -> pd.Timestamp:
    """'2024Q1' → 2024-04-20（季后 20 天，GDP 初值惯例在 4 月中下旬）。"""
    try:
        s = str(q)
        y, k = int(s[:4]), int(s[-1])
        end = pd.Timestamp(year=y, month=3 * k, day=1) + pd.offsets.MonthEnd(0)
        return end + pd.Timedelta(days=20)
    except Exception:  # noqa: BLE001
        return pd.NaT


_EM_HEAD = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"),
    "Referer": "https://data.eastmoney.com/",
}


def _em_kline(secid: str, start: date) -> pd.Series:
    """东方财富日线（收盘价）。美元指数、离岸人民币都走这条。

    用户 2026-11-20 要求用它做**独立于 Tushare 的对照因子**，所以下面几点是
    量过之后才写的：

    - **标签就是纽约交易日**。用 dukascopy 的 5m 汇率按北京 06:00 切出纽约日
      收盘，再和东财日线对齐：`k=0` 相关 **0.988**（`k=+1` 只有 0.03）。
      而 Tushare 的 FXCM 表在 2021 年以后是 `k=+1`（见 `factors_macro._LABEL_LAG`）。
    - **没有周末行**：4227 行 / 16.3 年 ≈ 259 行一年，是干净的交易日历（FXCM
      那张表反而是「没有周五、多了周六周日」）。
    """
    import requests

    url = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
    q = {
        "secid": secid, "fields1": "f1,f2,f3",
        "fields2": "f51,f53", "klt": "101", "fqt": "1",
        "beg": start.strftime("%Y%m%d"),
        "end": date.today().strftime("%Y%m%d"),
    }
    r = _retry(requests.get, url, params=q, headers=_EM_HEAD, timeout=20)
    j = r.json() or {}
    data = j.get("data") or {}
    rows = data.get("klines") or []
    if not rows:
        return pd.Series(dtype=float)
    dates, vals = [], []
    for line in rows:
        p = line.split(",")
        if len(p) < 2:
            continue
        dates.append(p[0])
        vals.append(pd.to_numeric(p[1], errors="coerce"))
    return _finish(dates, pd.Series(vals, dtype=float))


# 东财外汇 / 全球指数：code -> secid。这两条是**独立因子**，不替换 Tushare 那两条
# —— 两条并存才能互相印证（见 `factors_macro` 里 `macro_usdcnh_em` 的说明）。
_EM_FX = {"usdcnh_em": "133.USDCNH", "dxy_em": "100.UDI"}

# 四个外盘指数在东财的 secid。**只给自检当裁判用**，不进 `SERIES`：
# 2026-11-20 反推过，它们和 Tushare `index_global` 是同一份数据（日收益相关
# 1.000、价位一分不差、k=0），多注册四条一模一样的因子没有意义。
# 🔴 `100.IXIC` / `100.NKY` 取不到（返回空），纳指要用 `100.NDX`。
_EM_INDEX = {"spx": "100.SPX", "ixic": "100.NDX",
             "hsi": "100.HSI", "n225": "100.N225"}


def _em_closed(secid: str) -> pd.Series:
    """东财日线，只留**已经收完**的那一根。

    🔴 东财在盘中会给「今天」那根还没走完的 bar（实测 11-20 11:38 取到
    `11-20 6.6732`，那只是上午的价）。08:45 的定时任务要是照收，库里就把半个
    交易日的价当成日收盘存下来了 —— 下一根 bar 用它，看起来像数据没错，其实是
    错的价。

    纽约日 D 的收盘在**北京 D+1 06:00** 才成立，恒生/日经是本地收盘（15:00），
    都早于次日。所以判据统一成一句、也是唯一一句：**只收自然日严格早于今天的
    行**。今天那根等明天的任务再收（增量会回看 `OVERLAP_DAYS` 天，自动覆盖）。
    """
    s = _em_kline(secid, DEFAULT_START)
    if s is None or not len(s):
        return pd.Series(dtype=float)
    return s[s.index < pd.Timestamp.today().normalize()]


def _em_fx(code: str) -> pd.Series:
    """东财口径的汇率日线（`usdcnh_em` / `dxy_em`）。"""
    return _em_closed(_EM_FX[code])


def _em_report(report: str, cols: str, date_col: str) -> pd.DataFrame:
    """东方财富数据中心报表（宏观月度数据）。"""
    import requests

    url = "https://datacenter-web.eastmoney.com/api/data/v1/get"
    q = {
        "reportName": report, "columns": cols, "pageNumber": 1,
        "pageSize": 500, "sortColumns": date_col, "sortTypes": "-1",
    }
    r = _retry(requests.get, url, params=q, headers=_EM_HEAD, timeout=25)
    j = r.json() or {}
    data = (j.get("result") or {}).get("data") or []
    return pd.DataFrame(data)


def _em_pmi(start: date) -> pd.Series:
    df = _em_report("RPT_ECONOMY_PMI", "REPORT_DATE,TIME,MAKE_INDEX", "REPORT_DATE")
    if df is None or df.empty or "MAKE_INDEX" not in df.columns:
        return pd.Series(dtype=float)
    # 东财给的 REPORT_DATE 是「统计月」的 1 号；PMI 是当月最后一天发布
    pub = pd.to_datetime(df["REPORT_DATE"], errors="coerce") + pd.offsets.MonthEnd(0)
    return _finish(pub, pd.to_numeric(df["MAKE_INDEX"], errors="coerce"))


_PRO_MACRO = None


def _macro_api():
    """宏观专用的 Tushare 客户端：把单次请求超时降到 20 秒。

    `futures.get_pro()` 默认 timeout=30（tushare 1.4.29 的 `pro_api(timeout=30)`），
    叠加 `_retry` 3 次 + 退避 = 90 秒以上，正好撞上 `FETCH_TIMEOUT=90` 的看门狗，
    一次抖动就被判「超时跳过」。20 秒 × 3 次 + 退避 ≈ 65 秒，留出余量；增量后
    每条序列通常 1~2 个请求、正常 0.2 秒级，20 秒足够。
    """
    global _PRO_MACRO
    if _PRO_MACRO is None:
        import tushare as ts

        from .futures import read_token

        _PRO_MACRO = ts.pro_api(read_token(), timeout=20)
    return _PRO_MACRO


def fetch(code: str, api=None, since: date | None = None) -> pd.Series:
    """拉一条宏观序列。取不到就返回空 Series（不抛）。

    `since`：增量起点（库尾 - OVERLAP_DAYS）。Tushare 日频按它切块，不再每轮
    从 2006 年重下全史；东财/财政部/纽约联储本来就是单次或近两年口径。

    🔴 **这里没有超时** —— 真正带超时的是 `fetch_watchdog()`。`update()` 走它。
    改这个函数时别在里头加 `requests.get(...)` 之外的阻塞等（重试循环之类），
    否则超时也救不回来（线程卡死只能整个进程退出）。
    """
    if code in ("lpr_1y", "lpr_5y"):
        return pd.Series(dtype=float)
    try:
        if code == "cn_pmi_mfg":
            return _em_pmi(DEFAULT_START)
        if code in _EM_FX:
            return _em_fx(code)
        if code in ("us_10y2y", "us_real10_5", "us_real30_10"):
            # 派生序列不单独抓，由 update() 在最后合成
            return pd.Series(dtype=float)
        if code == "spx_vol20":
            return pd.Series(dtype=float)
        if code in ("us_fed_target", "us_effr"):
            # 🔴 走纽约联储（EFFR 的发布方）。FRED 连不上、Tushare 无接口、
            # akshare 也没有政策利率 —— 见 `macro_nyfed` 模块说明。
            # `us_fed_target` 是目标区间中值（加息降息看它一跳一跳），
            # `us_effr` 是实际成交利率（区间内小幅波动）。
            try:
                from . import macro_nyfed as _NF

                if code == "us_fed_target":
                    # 日常增量先用纽约联储最近 2 年（2~3 个请求、实测几秒）；
                    # FRED 长历史（3 条 CSV 串行，实测 10~21 秒一条）只在
                    # 纽约联储取不到时兜底，手动「补历史」仍走 fetch_target_history。
                    # 以前每轮都先拉 FRED，光是它就 40 秒以上，一重试就撞 90 秒。
                    s = _NF.fetch_recent(2)
                    if s is None or not len(s):
                        try:
                            s = _NF.fetch_target_history()
                        except Exception:    # noqa: BLE001
                            s = pd.Series(dtype=float)
                else:
                    # EFFR 也只拉近两年、单次请求（原来 start=None 从 2020 起逐
                    # 7 年请求，某一年慢就整条超时）；历史早在库里，增量覆盖
                    # 400 天重叠
                    s = _NF.fetch_effr_recent(2)
                if s is not None and len(s):
                    return s
            except Exception:  # noqa: BLE001
                pass
            return pd.Series(dtype=float)
        if code in ("us_y2", "us_y10"):
            # 🔴 名义 2Y / 10Y 也走财政部原始出处（2026-12-10 用户）：
            # 「美债2年 Tushare 更新时间慢，不能在早上9点前更新好，到官方
            # 美国网站去取最及时」。财政部约 15:50 UTC（北京 23:50）就有当天，
            # Tushare 要隔一天 —— 对「早上 9 点前跑盘前」是实质差别。
            # 精确到「几点可取」仍由 `factors_macro.AVAIL_08` 兜住（08:00 才可见），
            # 所以这里取到再新也不会前视。
            # 取不到就往下走 Tushare，不因为换了源把序列弄空。
            try:
                from . import macro_treasury as _MT

                s = _MT.fetch_nominal_recent(
                    "2Y" if code == "us_y2" else "10Y", n_years=2)
                if s is not None and len(s):
                    return s
            except Exception:  # noqa: BLE001
                pass
        if code == "us_real10":
            # 🔴 走财政部原始出处，不走 Tushare（见 `macro_treasury` 模块说明）：
            #   ① 早一天 —— 财政部每天 ~15:50 UTC 更新当天，Tushare 要隔一天；
            #   ② 补得上 Tushare 漏的 3 个交易日（2020-08-05 / 08-20 / 2021-06-28）；
            #   ③ 逐值完全一致（2026-11 实测重叠 470 天最大差异 0.0000）。
            # 取不到就往下走 Tushare，不因为换了源把这条序列弄空。
            try:
                from . import macro_treasury as _MT

                s = _MT.fetch_recent(2)
                if s is not None and len(s):
                    return s
            except Exception:  # noqa: BLE001
                pass
        if code in ("us_real5", "us_real30"):
            # 5Y / 30Y 实际利率：同一条财政部曲线、同一份 CSV，只是取不同列
            try:
                from . import macro_treasury as _MT

                s = _MT.fetch_real_recent(
                    "5Y" if code == "us_real5" else "30Y", n_years=2)
                if s is not None and len(s):
                    return s
            except Exception:  # noqa: BLE001
                pass
            return pd.Series(dtype=float)
        if api is None:
            api = _macro_api()
        return _tushare_series(api, code, start=since)
    except Exception:  # noqa: BLE001
        return pd.Series(dtype=float)


def _derive(store: dict[str, pd.Series]) -> None:
    """合成派生序列：10Y−2Y 利差、标普 20 日波动。

    依赖项本轮抓取失败/超时时回退到库里已有的序列（`series()`）：以前只用
    `store`，上游一条超时（比如 us_y10）就把派生 10Y−2Y 一起漏掉。
    """
    def _dep(code: str) -> pd.Series:
        s = store.get(code)
        if s is not None and len(s):
            return s
        try:
            return series(code)
        except Exception:  # noqa: BLE001
            return pd.Series(dtype=float)

    y2, y10 = _dep("us_y2"), _dep("us_y10")
    if len(y2) and len(y10):
        j = pd.concat([y2.rename("a"), y10.rename("b")], axis=1).dropna()
        if len(j):
            store["us_10y2y"] = (j["b"] - j["a"]).sort_index()

    r5, r10 = _dep("us_real5"), _dep("us_real10")
    if len(r5) and len(r10):
        j = pd.concat([r5.rename("a"), r10.rename("b")], axis=1).dropna()
        if len(j):
            store["us_real10_5"] = (j["b"] - j["a"]).sort_index()

    r10b, r30 = _dep("us_real10"), _dep("us_real30")
    if len(r10b) and len(r30):
        j = pd.concat([r10b.rename("a"), r30.rename("b")], axis=1).dropna()
        if len(j):
            store["us_real30_10"] = (j["b"] - j["a"]).sort_index()

    spx = _dep("spx")
    if len(spx) > 25:
        r = spx.pct_change()
        store["spx_vol20"] = (r.rolling(20, min_periods=15).std(ddof=1)
                              * (244.0 ** 0.5) * 100.0).dropna()


def update(api=None, codes: list[str] | None = None,
           incremental: bool = True, replace: bool = False,
           progress=None, cancel=None) -> dict:
    """抓一轮并写库。返回统计字典。

    增量口径：库里最后一天往前推 `OVERLAP_DAYS` 天再抓一次。宏观数据会被修订
    （GDP 初值/终值、社融），只看「有没有新日期」会把修订漏掉。

    `replace=True` 先把这些 code 的旧值删干净再写。**换数据源时必须用它**：
    美元指数原来走 FXCM（量纲 12947），后来改成六货币合成（量纲 102），
    不清空的话两段数据混在一条序列里，分位会跳成噪声。
    """
    codes = [c for c in (codes or CODES) if c in SERIES]
    stats = {"codes": len(codes), "rows": 0, "ok": 0, "empty": 0, "failed": 0,
             "detail": {}}

    last: dict[str, date] = {}
    if incremental and not replace:
        # 🔴 先报一声「读库」（2026-12-11）。实测读 16MB 库只要 0.03 秒；
        # 用户看到的「读取本地库很久」其实是第一条序列抓取时的 90 秒超时
        # （旧版按 2006 起全史重下 + 一次抖动就撞看门狗），说明见下方增量起点。
        if progress is not None:
            progress(0, len(codes), "宏观：读取本地库（增量起点）…")
        try:
            with _connect(read_only=True) as con:
                for c, dt in con.execute(
                        "SELECT code, max(dt) FROM macro_series GROUP BY 1").fetchall():
                    d = E._to_date(dt)
                    if d:
                        last[str(c)] = d
        except Exception:  # noqa: BLE001
            last = {}
            if progress is not None:
                progress(0, len(codes),
                         "宏观：本地库暂时读不到（被占用？），只能按全史抓取…")
        else:
            if progress is not None:
                progress(0, len(codes),
                         f"宏观：库里有 {len(last)} 条记录，按各自库尾增量抓取")

    # 每条序列的增量起点：库尾 - OVERLAP_DAYS（宏观会被修订，往前多抓一段
    # 覆盖住）。📌 关键改动（2026-12-15）：旧版虽然算出了 cut，但只在下载完
    # **全史**之后才裁剪；Tushare 序列每条要 7 个块、美元指数 42 个块，一轮
    # 上百个请求，碰上 Tushare 限频/抖动就连续撞 90 秒超时。现在直接把这个
    # 起点传给 `fetch()`，正常一轮只剩 1~2 个块/条。
    since_map: dict[str, date | None] = {}
    for code in codes:
        cut = last.get(code)
        if cut is None:
            since_map[code] = None
        else:
            since_map[code] = max(DEFAULT_START,
                                  cut - timedelta(days=OVERLAP_DAYS))

    def _extra_rows(code: str, s: pd.Series) -> pd.Series:
        cut = last.get(code)
        if cut is None:
            return s
        return s[s.index >= pd.Timestamp(cut) - pd.Timedelta(days=OVERLAP_DAYS)]

    store: dict[str, pd.Series] = {}
    retry_codes: list[str] = []
    for i, code in enumerate(codes):
        if cancel is not None and cancel():
            break
        if progress is not None:
            progress(i, len(codes), f"宏观 {i + 1}/{len(codes)}　{SERIES[code][0]}")
        # 🔴 带超时抓取（2026-12-11）：`fetch()` 里的网络请求一个都没设 timeout，
        # 一条挂住就整轮停死（用户报「8:30 开始到 8:38 没动」）。超时按「失败」
        # 处理，继续下一条 —— 宁可这一条今天空着，不能把后面 25 条全拖死。
        try:
            s = fetch_watchdog(code, api=api, since=since_map.get(code))
        except TimeoutError as exc:
            stats["failed"] += 1
            # detail 以「失败」开头，界面 `_on_macro_done` 才会把它列进
            # 「抓取失败：…」；旧版存的是「xxx 抓取超时」导致超时那几条在
            # 汇总里静默消失，看起来像「数据漏了」。
            stats["detail"][code] = f"失败：{exc}"
            retry_codes.append(code)
            if progress is not None:
                progress(i + 1, len(codes),
                         f"宏观 {i + 1}/{len(codes)}　{code} 超时，稍后重试")
            continue
        except Exception as exc:  # noqa: BLE001
            stats["failed"] += 1
            stats["detail"][code] = f"失败：{type(exc).__name__}: {exc}"
            retry_codes.append(code)
            if progress is not None:
                progress(i + 1, len(codes),
                         f"宏观 {i + 1}/{len(codes)}　{code} 出错，稍后重试")
            continue
        if s is None or len(s) == 0:
            stats["empty"] += 1
            stats["detail"][code] = "无数据"
            continue
        s = _extra_rows(code, s)
        if len(s) == 0:
            stats["empty"] += 1
            stats["detail"][code] = "无数据"
            continue
        store[code] = s
        stats["ok"] += 1
        stats["detail"][code] = f"{len(s)} 行"

    # 第 2 轮：只重试刚才超时/出错的（增量后每条都很轻）。抖动挂掉的序列
    # 不重试就直接跳过，等于这一轮的数据漏了 —— 用户 2026-12-15 反馈的
    # 「有些数据还漏了」就是这些超时条目。
    if retry_codes and not (cancel is not None and cancel()):
        if progress is not None:
            progress(0, len(codes),
                     f"宏观：{len(retry_codes)} 条超时/出错，开始第 2 轮重试…")
        for code in list(retry_codes):
            if cancel is not None and cancel():
                break
            idx = codes.index(code)
            if progress is not None:
                progress(idx, len(codes),
                         f"宏观 重试 {idx + 1}/{len(codes)}　{SERIES[code][0]}")
            try:
                s = fetch_watchdog(code, api=api, since=since_map.get(code))
            except TimeoutError as exc:
                if progress is not None:
                    progress(idx + 1, len(codes),
                             f"宏观 重试 {idx + 1}/{len(codes)}　{code} 仍然超时")
                stats["detail"][code] = f"失败：{exc}（重试仍超时）"
                continue
            except Exception as exc:  # noqa: BLE001
                stats["detail"][code] = (
                    f"失败：{type(exc).__name__}: {exc}（重试仍失败）")
                continue
            if s is None or len(s) == 0:
                continue
            s = _extra_rows(code, s)
            if len(s) == 0:
                continue
            stats["failed"] = max(0, stats["failed"] - 1)
            store[code] = s
            stats["ok"] += 1
            stats["detail"][code] = f"{len(s)} 行（第 2 轮重试成功）"

    _derive(store)
    # 派生序列在循环里没有对应 code（fetch 返回空），补记一笔，否则统计里
    # 永远是「缺两个」；上游超时的情况 `_derive` 会回退库里数据，不再漏掉。
    for code in ("us_10y2y", "us_real10_5", "us_real30_10", "spx_vol20"):
        if code not in store:
            continue
        _d = str(stats["detail"].get(code, "") or "无数据")
        if _d == "无数据" or _d.startswith("失败"):
            stats["detail"][code] = f"{len(store[code])} 行（派生）"
            stats["ok"] += 1
            stats["empty"] = max(0, stats["empty"] - 1)

    if store:
        with _connect() as con:
            upsert_meta(con)
            if replace:
                con.execute(
                    "DELETE FROM macro_series WHERE code IN ("
                    + ",".join("?" * len(store)) + ")", list(store))
            for code, s in store.items():
                df = pd.DataFrame({
                    "code": code,
                    "dt": [d.date() for d in pd.DatetimeIndex(s.index)],
                    "value": s.to_numpy(dtype=float),
                }).dropna(subset=["value"])
                if df.empty:
                    continue
                _insert(con, "macro_series", df)
                stats["rows"] += len(df)
            con.execute(
                "INSERT OR REPLACE INTO edb_meta_kv VALUES ('macro_last_update', ?)",
                [pd.Timestamp.now().strftime("%Y-%m-%d %H:%M:%S")],
            )

    if progress is not None:
        progress(len(codes), len(codes), "宏观完成")
    return stats


#: 日常增量只拉近两年、历史需要单独补齐的四条（2026-12-15 用户截图反馈；
#: 2026-12-17 追加 us_effr —— 用户：「联邦基金有效利率目前数据只是从 2020 年开始，
#: 补充数据从 2000 年开始」）
BACKFILL_CODES = ("us_fed_target", "us_real5", "us_real30", "us_effr")


def backfill_history(codes: tuple[str, ...] | None = None, progress=None) -> dict:
    """一次性把几条宏观序列的历史补全（整条替换入库）。

    🔴 为什么需要单独补（2026-12-15 用户：「美联储目标利率，美债实际5年利率和
    30年利率……数据太短，需要从网站上面获取更长时间数据，比如从 2010 年或者
    2000 年到现在」）：

      · `us_fed_target`：日常 `fetch()` 原先只拉纽约联储 `fetch_recent(2)`
        ⇒ 库里只有 2024-12 起。现在走 FRED 官方序列（`DFEDTAR` + 2008-12-16 后
        `DFEDTARU/DFEDTARL` 中值），从 2000-01-01 起，和纽约联储重叠段逐日一致；
      · `us_real5` / `us_real30`：日常只拉财政部最近 2 年（库里只有 2025 起）。
        按年拉全史：5Y 自 2003-01-02（财政部实际收益率曲线数据集起点），
        30Y 自 2010-02-22（30Y TIPS 复发行）；
      · `us_effr`（2026-12-17 用户：「美联邦基金有效利率目前数据只是从 2020 年
        开始，补充数据从 2000 年开始」）：日常只拉纽约联储最近 2 年（该接口最早
        2020-01）。改走 FRED 官方 `EFFR` 序列，从 2000-07-03 起（`EFFR` 序列最早
        的日期；2000 年以前只有含非交易日的 `DFF`，不混用），与库里 2020 起的
        纽约联储数据重叠 1746 天逐日一致（最大差 0.0）；
      · 顺带重算派生 `us_real10_5` / `us_real30_10`（原来只有 2025-11 起），
        与库里早已全史的 `us_real10` 对齐。

    只替换这几条 code，其它宏观序列不动。
    """
    want = tuple(codes or BACKFILL_CODES)
    out: dict[str, pd.Series] = {}

    if "us_fed_target" in want:
        if progress is not None:
            progress(0, 1, "宏观补历史：美联储目标利率（FRED 2000 起）…")
        from . import macro_nyfed as _NF

        out["us_fed_target"] = _NF.fetch_target_history()

    if "us_effr" in want:
        if progress is not None:
            progress(0, 1, "宏观补历史：联邦基金有效利率（FRED 2000 起）…")
        from . import macro_nyfed as _NF

        out["us_effr"] = _NF.fetch_effr_history()

    if "us_real5" in want or "us_real30" in want:
        from . import macro_treasury as _MT

        if "us_real5" in want:
            if progress is not None:
                progress(0, 1, "宏观补历史：美债实际 5 年（财政部 2003 起）…")
            out["us_real5"] = _MT.fetch_real("5Y", start_year=_MT.START_YEAR)
        if "us_real30" in want:
            if progress is not None:
                progress(0, 1, "宏观补历史：美债实际 30 年（财政部 2010 起）…")
            out["us_real30"] = _MT.fetch_real("30Y", start_year=2010)

    # 派生序列：和库里 us_real10（自 2003 起全史）按自然日对齐后相减
    r10 = series("us_real10")
    for code in ("us_real5", "us_real30"):
        if code not in want:
            continue
        s = out.get(code)
        if s is None or not len(s):
            s = series(code)
        out[code] = s
    if len(r10):
        r5, r30 = out.get("us_real5"), out.get("us_real30")
        if r5 is not None and len(r5):
            j = pd.concat([r5.rename("a"), r10.rename("b")], axis=1).dropna()
            if len(j):
                out["us_real10_5"] = (j["b"] - j["a"]).sort_index()
        if r30 is not None and len(r30):
            j = pd.concat([r10.rename("a"), r30.rename("b")], axis=1).dropna()
            if len(j):
                out["us_real30_10"] = (j["b"] - j["a"]).sort_index()

    info: dict[str, dict] = {}
    with _connect() as con:
        upsert_meta(con)
        for code, s in out.items():
            if s is None:
                s = pd.Series(dtype=float)
            s = s.dropna().sort_index()
            s = s[~s.index.duplicated(keep="last")]
            if not len(s):
                info[code] = {"rows": 0, "first": None, "last": None}
                continue
            con.execute("DELETE FROM macro_series WHERE code = ?", [code])
            df = pd.DataFrame({
                "code": code,
                "dt": [d.date() if hasattr(d, "date") else d
                       for d in pd.DatetimeIndex(s.index)],
                "value": s.to_numpy(dtype=float),
            })
            _insert(con, "macro_series", df)
            info[code] = {"rows": int(len(df)),
                          "first": str(df["dt"].iloc[0]),
                          "last": str(df["dt"].iloc[-1])}
        con.execute(
            "INSERT OR REPLACE INTO edb_meta_kv VALUES ('macro_last_update', ?)",
            [pd.Timestamp.now().strftime("%Y-%m-%d %H:%M:%S")],
        )
    if progress is not None:
        progress(1, 1, "宏观补历史完成")
    return info


# ------------------------------------------------------------------ 读取
def load(codes: list[str] | None = None, wide: bool = True,
         start=None, end=None) -> pd.DataFrame:
    """读宏观序列。`wide=True` 返回 index=dt、columns=code 的宽表。"""
    if not E.exists():
        return pd.DataFrame()
    where, args = [], []
    if codes:
        where.append("code IN (" + ",".join("?" * len(codes)) + ")")
        args += list(codes)
    if start is not None:
        where.append("dt >= ?")
        args.append(pd.Timestamp(start).date())
    if end is not None:
        where.append("dt <= ?")
        args.append(pd.Timestamp(end).date())
    sql = "SELECT code, dt, value FROM macro_series"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY dt, code"
    try:
        with _connect(read_only=True) as con:
            df = con.execute(sql, args).df()
    except Exception:  # noqa: BLE001
        return pd.DataFrame()
    if df.empty:
        return df
    df["dt"] = pd.to_datetime(df["dt"])
    if not wide:
        return df
    out = df.pivot_table(index="dt", columns="code", values="value", aggfunc="last")
    out.columns.name = None
    return out.sort_index()


def series(code: str) -> pd.Series:
    df = load(codes=[code], wide=False)
    if df is None or df.empty:
        return pd.Series(dtype=float)
    s = df.set_index("dt")["value"].astype(float)
    return s[~s.index.duplicated(keep="last")].sort_index()


def stats() -> dict:
    if not E.exists():
        return {"exists": False, "codes": 0, "rows": 0, "first": None, "last": None}
    try:
        with _connect(read_only=True) as con:
            n = con.execute(
                "SELECT count(DISTINCT code) FROM macro_series").fetchone()[0]
            rows, first, last = con.execute(
                "SELECT count(*), min(dt), max(dt) FROM macro_series").fetchone()
    except Exception:  # noqa: BLE001
        return {"exists": True, "codes": 0, "rows": 0, "first": None, "last": None}
    return {"exists": True, "codes": int(n or 0), "rows": int(rows or 0),
            "first": first, "last": last}


def updated_today() -> bool:
    """宏观序列**今天**更新过没有（2026-12-11 用户要求）。

    用途：「启动全部 / 启动工作区」时，当天还没更新过就先补一次宏观 + 基本面；
    今天已经更新过就**不再重复跑**，避免每点一次启动就等十几秒。

    「今天」按**自然日**判（`%Y-%m-%d` 前缀比），不是交易日：用户在周末点启动
    也不想每次都白跑一遍网络请求，而宏观数据周末本来就不会变。

    读不到库（首次运行 / 库还没建）返回 `False` ⇒ 当作「没更新过」，正好该补。
    """
    try:
        with _connect(read_only=True) as con:
            row = con.execute(
                "SELECT v FROM edb_meta_kv WHERE k='macro_last_update'").fetchone()
    except Exception:                       # noqa: BLE001
        return False
    if not row or not row[0]:
        return False
    return str(row[0])[:10] == pd.Timestamp.now().strftime("%Y-%m-%d")


def last_update_text() -> str:
    """`macro_last_update` 的「距现在多久」，界面用。

    只报时间戳没用 —— 用户真正要判断的是「这份宏观数据是不是过期了」。
    日频序列（SHIBOR / 美元指数 / 美债）隔一个交易日没更新就说明链路断了；
    月频/季频隔半个月没更新是正常的。所以这里只说「多久之前」，不做对错判断。
    """
    try:
        with _connect(read_only=True) as con:
            row = con.execute(
                "SELECT v FROM edb_meta_kv WHERE k='macro_last_update'").fetchone()
    except Exception:  # noqa: BLE001
        return ""
    if not row or not row[0]:
        return ""
    raw = str(row[0])
    try:
        ts = pd.Timestamp(raw)
    except Exception:  # noqa: BLE001
        return raw
    delta = pd.Timestamp.now() - ts
    days = int(delta.total_seconds() // 86400)
    if days <= 0:
        hours = max(1, int(delta.total_seconds() // 3600))
        return f"{raw}（{hours} 小时前）"
    return f"{raw}（{days} 天前）"


def coverage() -> pd.DataFrame:
    """每个 code 有多少行、覆盖到哪天。界面和体检都用它。"""
    rows = []
    if not E.exists():
        return pd.DataFrame(columns=["code", "name", "freq", "n", "first", "last"])
    try:
        with _connect(read_only=True) as con:
            got = {str(c): (int(n), a, b) for c, n, a, b in con.execute(
                "SELECT code, count(*), min(dt), max(dt) "
                "FROM macro_series GROUP BY 1").fetchall()}
    except Exception:  # noqa: BLE001
        got = {}
    for code, (name, freq, _u, _s) in SERIES.items():
        n, a, b = got.get(code, (0, None, None))
        rows.append({"code": code, "name": name, "freq": freq,
                     "n": n, "first": a, "last": b})
    return pd.DataFrame(rows)


if __name__ == "__main__":
    import json
    import sys

    if "--backfill" in sys.argv:
        print(json.dumps(backfill_history(), ensure_ascii=False, indent=2))
    else:
        print("用法：python -m ttrade.macro --backfill"
              "   （补齐美联储目标利率 / 美债实际 5Y、30Y 历史）")

