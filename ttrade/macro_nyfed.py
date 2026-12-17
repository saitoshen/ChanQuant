"""美联储基准利率：从纽约联储（Federal Reserve Bank of New York）官方 API 取。

## 为什么用纽约联储而不是 FRED / Tushare

2026-12-10 用户：「美联储基准利率，这个数据也做个因子，加息降息的数据也挺关键」。

试过的源：

| 源 | 结果 |
|---|---|
| FRED（`fred.stlouisfed.org/graph/fredgraph.csv?id=DFF`） | ✗ **连不上**（连接被重置） |
| FRED（`research.stlouisfed.org/fred2/data/DFF.csv`） | ✗ 同上 |
| Tushare `pro.fed_fund` | ✗ 没有这个接口（「请指定正确的接口名」） |
| akshare | ✗ 美国宏观只有 CPI / 原油产量 / 待售房屋，没有政策利率 |
| **纽约联储 `markets.newyorkfed.org`** | ✓ **可用**，而且给得比 FRED 更全 |

纽约联储是 EFFR 的**发布方**（美联储体系内负责统计的储备银行），FRED 的 DFF
就是转发它。直接用原始出处还多两个字段：

    percentRate        EFFR（有效联邦基金利率）
    targetRateFrom/To  目标区间上下限（政策利率的"官方"口径）

## 两个口径，别混

| 字段 | 含义 | 用途 |
|---|---|---|
| `EFFR` | 实际成交的加权平均隔夜利率 | 市场真实资金成本 |
| `targetRateFrom~To` | FOMC 决议的目标区间 | **加息/降息看这个** |

用户要的「加息降息」是中值 `(from+to)/2` —— 决议一改它就跳一格，
而 EFFR 平时在区间里小幅波动、看不到"动作"。所以两个都存，各做各的因子。

## API 形态

    GET https://markets.newyorkfed.org/api/rates/unsecured/effr/search.json
        ?startDate=2020-01-01&endDate=2026-12-10

返回 `{"refRates": [{...}, ...]}`，**日期是倒序**（最新在前），要自己翻。
实测一次能拿 1741 条（2020-01 起），再往前分页拿。
"""

from __future__ import annotations

import json
from datetime import date, timedelta

import numpy as np
import pandas as pd

BASE = "https://markets.newyorkfed.org/api/rates/unsecured/effr/search.json"

#: 纽约联储这个接口最早只有 2020-01；更早的历史得走别的源（FRED 连不上，
#: 就先从 2020 开始，不做假的填充）
EARLIEST = date(2020, 1, 1)


def _fetch_range(start: date, end: date) -> list[dict]:
    """取一个区间的原始记录（`refRates` 列表，倒序）。"""
    from .macro_treasury import _get

    url = f"{BASE}?startDate={start:%Y-%m-%d}&endDate={end:%Y-%m-%d}"
    txt = _get(url)
    if not txt:
        return []
    try:
        d = json.loads(txt)
    except Exception:            # noqa: BLE001 - 返回不是 JSON 就当没数据
        return []
    return list(d.get("refRates") or [])


def _fred_series(series_id: str) -> pd.Series:
    """拉 FRED 的 `fredgraph.csv`（免 key，返回 `observation_date,值` 两列）。"""
    import io

    from .macro_treasury import _get

    # ⚠️ 2026-12-15 实测：带 Chrome UA 走 FRED 会 ReadTimeout（90 秒都回不来），
    # 换简单的 curl UA 9 秒就拿到 —— 别用 `macro_treasury.UA` 那个浏览器 UA。
    # 2026-12-15：FRED 慢（实测单条 10~21 秒），日常增量已改成优先纽约联储；
    # 这里只留作兜底 / 手动补历史，超时 30 秒、2 次，别把日常一轮拖过 90 秒。
    txt = _get("https://fred.stlouisfed.org/graph/fredgraph.csv?id=" + series_id,
               timeout=30, retries=2,
               headers={"User-Agent": "curl/8.5.0", "Accept": "*/*"})
    if not txt:
        return pd.Series(dtype=float)
    df = pd.read_csv(io.StringIO(txt))
    if len(df.columns) < 2:
        return pd.Series(dtype=float)
    df = df.iloc[:, :2]
    df.columns = ["dt", "v"]
    dt = pd.to_datetime(df["dt"], errors="coerce")
    v = pd.to_numeric(df["v"], errors="coerce")
    keep = dt.notna() & v.notna()
    s = pd.Series(v[keep].to_numpy(dtype=float),
                  index=pd.DatetimeIndex(dt[keep])).sort_index()
    return s[~s.index.duplicated(keep="last")]


#: 目标利率长历史的起点（用户 2026-12-15：「比如从2010年或者2000年到现在」）。
TARGET_HISTORY_START = date(2000, 1, 1)


def fetch_target_history(start: date | None = None,
                         end: date | None = None) -> pd.Series:
    """美联储目标利率（区间中值）长历史：2000 起，来自 FRED 官方序列。

    为什么拼两段（两者在 2008-12-16 无缝衔接）：
      · 2008-12-15 及以前：`DFEDTAR`（单一目标利率，FRED 从 1982-09 就有）；
      · 2008-12-16 起：目标改为区间，取 `DFEDTARU`（上限）与 `DFEDTARL`（下限）
        的中值 —— 口径与纽约联储 `targetRateFrom/To` 的中值完全一致
        （2024-12-06 ~ 2026-12-11 与库里纽约联储那 505 天逐日比对，最大差 0.0000）。

    纽约联储这个接口本身最早只到 2020-01；更早的历史只能从 FRED 取。
    2026-12-15 实测 `fredgraph.csv` 直连可用（之前文档里记的「连不上」已不成立）；
    失败时抛 `RuntimeError`，由调用方回退到纽约联储近期数据。
    """
    old = _fred_series("DFEDTAR")
    up = _fred_series("DFEDTARU")
    lo = _fred_series("DFEDTARL")
    parts = []
    if len(old):
        parts.append(old)
    if len(up) and len(lo):
        j = pd.concat([up.rename("u"), lo.rename("l")], axis=1).dropna()
        if len(j):
            parts.append(((j["u"] + j["l"]) / 2.0).rename("mid"))
    if not parts:
        raise RuntimeError("FRED 目标利率序列为空（DFEDTAR/DFEDTARU/DFEDTARL）")
    s = pd.concat(parts).sort_index()
    s = s[~s.index.duplicated(keep="last")]
    s = s[s.index >= pd.Timestamp(start or TARGET_HISTORY_START)]
    if end is not None:
        s = s[s.index <= pd.Timestamp(end)]
    return s.astype(float)


def fetch(start: date | None = None, end: date | None = None) -> pd.DataFrame:
    """取 EFFR 与目标区间，返回按日期升序的 DataFrame。

    列：`effr`（%）、`target_lo`、`target_hi`（%）、`target_mid`（= 均值）。

    按年分段请求：一次全量 6 年也只要几个请求，但分段能在某一段失败时保住
    其余年份 —— 和 `macro_treasury.fetch` 同一个思路。
    """
    start = max(start or EARLIEST, EARLIEST)
    end = end or date.today()
    rows: list[dict] = []
    y = start.year
    while y <= end.year:
        lo = max(date(y, 1, 1), start)
        hi = min(date(y, 12, 31), end)
        try:
            rows.extend(_fetch_range(lo, hi))
        except Exception:        # noqa: BLE001 - 单年失败不拖垮整轮
            pass
        y += 1
    return _rows_to_df(rows)


def _rows_to_df(rows: list[dict]) -> pd.DataFrame:
    """把纽约联储 `refRates` 原始记录整理成按日期升序的 DataFrame。"""
    cols = ["effr", "target_lo", "target_hi", "target_mid"]
    if not rows:
        return pd.DataFrame(columns=cols)
    df = pd.DataFrame(rows)
    if "effectiveDate" not in df.columns:
        return pd.DataFrame(columns=cols)
    out = pd.DataFrame({
        "dt": pd.to_datetime(df["effectiveDate"], errors="coerce"),
        "effr": pd.to_numeric(df.get("percentRate"), errors="coerce"),
        "target_lo": pd.to_numeric(df.get("targetRateFrom"), errors="coerce"),
        "target_hi": pd.to_numeric(df.get("targetRateTo"), errors="coerce"),
    })
    out = out.dropna(subset=["dt"]).sort_values("dt")
    # 目标区间的中值：加息/降息看的是它（一次决议跳 25bp，EFFR 只是区间内波动）
    out["target_mid"] = (out["target_lo"] + out["target_hi"]) / 2.0
    out = out.drop_duplicates(subset=["dt"], keep="last").set_index("dt")
    return out[cols]


def _fetch_recent_df(n_years: int = 2) -> pd.DataFrame:
    """最近 n 年，**一次**请求拿整段（不再按年循环）。

    🔴 2026-12-15：按年循环要 3 次请求，实测经常总耗时 20~50 秒（某一年或代理
    一抖就要重试 25 秒），日常更新里两条利率直接变成最慢的条目。接口本身支持
    任意区间，2024-11 ~ 2026-12 一个请求 1.9 秒就拿全 —— 改成单次。
    """
    start = max(date.today() - timedelta(days=365 * int(n_years) + 5), EARLIEST)
    try:
        rows = _fetch_range(start, date.today())
    except Exception:            # noqa: BLE001
        return pd.DataFrame(columns=["effr", "target_lo", "target_hi", "target_mid"])
    return _rows_to_df(rows)


def fetch_recent(n_years: int = 2) -> pd.Series:
    """增量口径：最近 n 年的目标区间中值（做因子就用这条）。

    返回的是**水平值**（%），因子层会再转扩张分位。
    """
    df = _fetch_recent_df(n_years)
    if df.empty:
        return pd.Series(dtype=float)
    return df["target_mid"].astype(float).sort_index()


def fetch_effr_recent(n_years: int = 2) -> pd.Series:
    """增量口径：最近 n 年的 EFFR 实际成交利率（单次请求）。"""
    df = _fetch_recent_df(n_years)
    if df.empty:
        return pd.Series(dtype=float)
    return df["effr"].astype(float).sort_index()


#: EFFR 长历史的起点（用户 2026-12-17：「美联邦基金有效利率目前数据只是从 2020 年
#: 开始，补充数据从 2000 年开始」）。FRED 的官方序列 `EFFR` 从 **2000-07-03** 起
#: （这是该序列最早的日期；纽约联储接口本身只到 2020-01）。2000 年以前只有 `DFF`，
#: 它含非交易日、口径与 EFFR 业务日序列不同，不混用。
EFFR_HISTORY_START = date(2000, 1, 1)


def fetch_effr_history(start: date | None = None,
                       end: date | None = None) -> pd.Series:
    """EFFR（联邦基金有效利率）长历史：2000 起，来自 FRED 官方序列 `EFFR`。

    FRED 的 `EFFR` 就是纽约联储统计的同一序列（`percentRate`），只是历史更长 ——
    纽约联储接口最早 2020-01，`EFFR` 从 2000-07-03 起。实测与库里现有纽约联储
    数据重叠段逐日一致（2020-01-02 ~ 2026-12-15 共 1746 个交易日，最大差 0.0）。
    失败时抛 `RuntimeError`，由调用方回退到纽约联储近期数据。
    """
    s = _fred_series("EFFR")
    if not len(s):
        raise RuntimeError("FRED EFFR 序列为空")
    s = s[s.index >= pd.Timestamp(start or EFFR_HISTORY_START)]
    if end is not None:
        s = s[s.index <= pd.Timestamp(end)]
    return s.astype(float)


if __name__ == "__main__":       # 手动核对：python -m ttrade.macro_nyfed
    d = fetch(start=date.today() - timedelta(days=400))
    if d.empty:
        print("没取到数据")
    else:
        print(d.tail(10).to_string())
        print(f"\n共 {len(d)} 条  {d.index[0].date()} → {d.index[-1].date()}")
        print(f"最新 EFFR={d['effr'].iloc[-1]}  目标区间 "
              f"{d['target_lo'].iloc[-1]}~{d['target_hi'].iloc[-1]}")
