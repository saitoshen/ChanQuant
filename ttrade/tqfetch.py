"""天勤行情获取层：连接、切换表、复权、批量下载、真实合约。

从 `download_tq.py` 拆出来的。拆的理由不是「文件太长」，而是**界面要用**：
实时行情接上本地历史时，必须先补齐本地缺口，而补缺口要的就是这里的
「下载 + 按天勤切换表算复权因子」这一整套。界面不能反过来去 import 仓库根
目录下的一个脚本 —— 打包时它根本不在包里（PyInstaller 从 launcher.py 顺着
import 走，根目录脚本不在依赖链上）。

`download_tq.py` 现在只剩命令行入口，逻辑都在这儿。
"""

from __future__ import annotations

import os
import re
import threading
import time
from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd

from . import tqstore as S
from .paths import data_dir
from .tqdata import source_period, trading_days
from .tqsdk_symbols import main_symbol, read_account, to_ts, to_ts_candidates


PERIOD_SEC = {"5m": 300, "1h": 3600, "1d": 86400}

MAIN_YEARS = 10        # 主连默认回溯年数（天勤 5m 最早约 2016 年）
CONTRACT_YEARS = 10    # 真实合约默认回溯年数（与主连一致）


def window_start(years: int = 0, days: int = 0) -> date:
    """回溯区间的起点。

    `days` 优先于 `years`：界面上的「近 1 天 / 近 1 周 / 近半年」是**天**，用
    `years` 表达不了（1 年 = 365 天，但「近 1 天」算出来是 0 年）。命令行和
    老的调用点仍然传 `years`，所以两个都留着。
    """
    today = date.today()
    if days and int(days) > 0:
        return today - timedelta(days=int(days))
    return today - timedelta(days=365 * max(1, int(years or MAIN_YEARS)))

BATCH = 30             # query_his_cont_quotes 单次最多查多少个品种


# ----------------------------------------------------------------- 路径


def tq_root() -> str:
    """天勤数据根目录：`data_tq/`，与 `data_futures/` 平级。"""
    return os.path.join(os.path.dirname(data_dir("cn").rstrip("/\\")), "data_tq")


# ----------------------------------------------------------------- 天勤连接


def make_api():
    from tqsdk import TqApi, TqAuth

    user, pwd = read_account()
    return TqApi(auth=TqAuth(user, pwd))


def in_maintenance(now: datetime | None = None) -> bool:
    """天勤每天 19:00-19:30（北京时间）是运维窗口，这段时间连不上。"""
    now = now or datetime.now()
    return now.hour == 19 and now.minute < 31


def wait_maintenance() -> None:
    """撞上运维窗口就等到 19:31，别用重试硬刷 —— 刷再快也连不上。"""
    if not in_maintenance():
        return
    now = datetime.now()
    target = now.replace(hour=19, minute=31, second=30, microsecond=0)
    secs = max(5, (target - now).total_seconds())
    print(f"  [天勤运维窗口 19:00-19:30] 等待 {secs / 60:.0f} 分钟后继续", flush=True)
    time.sleep(secs)


#: 多个下载 worker 可能同时收尾；`sys.unraisablehook` 是全局的，串行化关闭
#: 免得两条线程互相把对方的临时钩子恢复掉。
_CLOSE_LOCK = threading.RLock()


class Session:
    """持有 TqApi，断线能重建。

    长任务（真实合约十年要跑几个小时）必然撞上运维窗口或偶发断连。天勤的 api
    一旦抛异常就不可再用，必须关掉重建；而重跑的成本靠库里的增量控制 ——
    所以这里的策略是「断开就重建，然后从这一条继续」，不是重试同一条请求。
    """

    def __init__(self) -> None:
        self.api = None

    def get(self):
        if self.api is None:
            wait_maintenance()
            self.api = make_api()
        return self.api

    def reset(self) -> None:
        """关掉 `TqApi`，并把事件循环上的残留任务排空后再走。

        🔴 用户报「数据下载久了会弹 RuntimeError: Event loop is closed」（2026-12-16
        再次复现）。原因是天勤 SDK 的关闭竞态：

        * `TqApi.close()` 只 cancel `api._tasks`；实测 loop 上还有 websocket 读、
          心跳、重连、HTTP keepalive 等**约 10 个任务不在那张表里**；
        * `close()` 一关 loop，这些对象在 QThread 结束时被 GC，析构时再去摸
          已关闭的 loop ⇒ `RuntimeError: Event loop is closed`；
        * 异常发生在 GC / `sys.unraisablehook` 里，不在调用栈上，普通
          `try/except` 接不到，于是界面弹一个「未知错误」；任务本身其实已经跑完。

        所以这里按四步收尾：① loop 还活着时先 cancel + drain 全部 pending
        task；② 再 `api.close()`；③ 临时挂一个 unraisable hook，只吞这一类
        收尾异常，其余照旧交给原钩子；④ 在钩子里 `gc.collect()`，把析构提前
        到受控窗口。多个 worker 同时收尾时用 `_CLOSE_LOCK` 串行化，避免互相
        恢复掉全局钩子。
        """
        api, self.api = self.api, None
        if api is None:
            return
        import asyncio
        import gc
        import sys

        with _CLOSE_LOCK:
            old_hook = sys.unraisablehook

            def _quiet_unraisable(info):
                exc = getattr(info, "exc_value", None)
                if isinstance(exc, RuntimeError) and \
                        "event loop is closed" in str(exc).lower():
                    return
                old_hook(info)

            sys.unraisablehook = _quiet_unraisable
            try:
                loop = getattr(api, "_loop", None)
                # 只有 loop 没在跑才能从当前线程排空它；SDK 在 wait_update
                # 返回后就是这种状态。运行中硬抢会抛 "loop already running"。
                if loop is not None and not loop.is_closed() and not loop.is_running():
                    try:
                        pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
                        for t in pending:
                            t.cancel()
                        if pending:
                            gather = asyncio.gather(*pending, return_exceptions=True)
                            loop.run_until_complete(
                                asyncio.wait_for(gather, timeout=3))
                    except Exception:          # noqa: BLE001 - 排空失败继续关
                        pass
                try:
                    api.close()
                except Exception:              # noqa: BLE001 - 关不掉就算了
                    pass
                # asyncgen / aiohttp session 的收尾协程在 close 之后才落队，
                # 趁 loop 还开着再跑一轮；超时/报错都不该挡住 worker 退出。
                try:
                    if loop is not None and not loop.is_closed() and not loop.is_running():
                        loop.run_until_complete(loop.shutdown_asyncgens())
                except Exception:              # noqa: BLE001
                    pass
                try:
                    if loop is not None and loop.is_closed():
                        try:
                            if asyncio.get_event_loop() is loop:
                                asyncio.set_event_loop(None)
                        except Exception:      # noqa: BLE001
                            pass
                except Exception:              # noqa: BLE001
                    pass
                try:
                    del api
                    gc.collect()
                except Exception:              # noqa: BLE001
                    pass
            finally:
                sys.unraisablehook = old_hook

    def close(self) -> None:
        self.reset()


# ----------------------------------------------------------------- 主力切换表


def fetch_switch(api, pairs: list[tuple[str, str]], n: int = 2500) -> dict[str, pd.DataFrame]:
    """下载每个品种的「每日主力合约」，返回 {品种_交易所: DataFrame[date, underlying]}。

    `api.query_his_cont_quotes` 是天勤官方的历史主力映射，一列一个主连，
    值是该日主连对应的真实合约。这是唯一可靠的「天勤口径」切换信息。
    """
    out: dict[str, pd.DataFrame] = {}
    conts = {f"{sym}_{ex}": main_symbol(sym, ex) for sym, ex in pairs}
    keys = list(conts)

    def take(k: str, s: str, df: pd.DataFrame) -> None:
        if s in df.columns:
            sub = df[["date", s]].rename(columns={s: "underlying"}).dropna()
            if len(sub):
                out[k] = sub.sort_values("date").reset_index(drop=True)

    for i in range(0, len(keys), BATCH):
        chunk = keys[i : i + BATCH]
        syms = [conts[k] for k in chunk]
        print(f"  [切换表 {i + 1}-{i + len(chunk)}/{len(keys)}] {syms[0]} …", flush=True)
        try:
            df = api.query_his_cont_quotes(symbol=syms, n=n)
            for k, s in zip(chunk, syms):
                take(k, s, df)
            continue
        except Exception as exc:
            # 天勤会校验「这一批必须全是主连代码」，混进一个非法代码整批失败。
            # 本地品种池里确实有个别对不上的（比如 TL0），所以退化成逐个请求，
            # 让坏的那个单独失败，不要连累同一批的其他 29 个。
            print(f"    整批失败（{type(exc).__name__}），改为逐个重试")
        for k, s in zip(chunk, syms):
            try:
                df = api.query_his_cont_quotes(symbol=s, n=n)
                take(k, s, df)
            except Exception as exc:
                print(f"    {k} 失败：{type(exc).__name__}: {str(exc)[:80]}")
    return out


def switch_records(df: pd.DataFrame, sym: str, ex: str) -> pd.DataFrame:
    """把「每日主力」压成「切换记录」，并把天勤合约名转成 Tushare 命名。

    切换日 = 新主力生效的那一天。`ratio` 这里先留空，由 `fill_ratio()` 补，
    因为算 ratio 需要新旧合约当天的收盘价，得另外去取。
    """
    rows = []
    prev = None
    for _, r in df.iterrows():
        cur = r["underlying"]
        if prev and cur and cur != prev:
            d = pd.Timestamp(r["date"])
            try:
                rows.append(
                    {
                        "switch_date": d,
                        "old_tq": prev,
                        "new_tq": cur,
                        "old_ts": to_ts(prev, d),
                        "new_ts": to_ts(cur, d),
                    }
                )
            except Exception:
                # 解析不出来（比如主力是 888/000 这类伪合约）就跳过，不污染切换表
                pass
        if cur:
            prev = cur
    out = pd.DataFrame(rows, columns=["switch_date", "old_tq", "new_tq", "old_ts", "new_ts"])
    if len(out):
        out.insert(0, "symbol", sym)
        out.insert(1, "exchange", ex)
    return out


def fill_ratio(api, rec: pd.DataFrame, cache: dict[str, pd.DataFrame],
               period: str = "5m") -> pd.DataFrame:
    """给每条切换记录补 ratio = 切换时刻新主力价 / 旧主力价。

    取价方式按精度分两级，优先用第一级：

    1. **切换 bar 同刻价**：在 5m 数据里找到切换交易日的第 1 根 bar，取新旧合约
       在该时刻各自的收盘价。两个价格是同一瞬间的，算出来就是纯价差。
    2. **日线收盘价**（兜底）：切换日 15:00 的日线收盘之比。也是同刻的，但主连
       实际在当晚 21:00 就换了，15:00→21:00 的价差漂移会留下残差（螺纹实测
       最大 1.02%，用第一级能压到 0.60%）。

    这里固定用 5m 做取价基准（不是当前下载的周期）：切换发生在某一瞬间，
    5m 是本地最细的粒度，两个周期共用同一套 ratio 才不会互相打架。

    同一个合约会出现在多条记录里（连续几次换月的两侧），按合约缓存，
    一个品种大约 40 次请求。
    """
    if rec.empty:
        return rec

    def bars(tq_sym: str) -> tuple[pd.Series, pd.Series] | None:
        """返回 (收盘价序列, 所属交易日序列)，index 为北京时间。"""
        if tq_sym in cache:
            return cache[tq_sym]
        try:
            kl = api.get_kline_serial(tq_sym, PERIOD_SEC[period], data_length=10000)
            idx = local_time(kl["datetime"])
            s = pd.Series(kl["close"].astype(float).to_numpy(), index=idx)
            keep = idx > pd.Timestamp("1990-01-01")
            s = s[keep]
            td = pd.Series(trading_days(pd.Series(idx[keep])).to_numpy(), index=idx[keep])
            got = (s.dropna(), td)
        except Exception:
            got = None
        cache[tq_sym] = got
        return got

    def daily(tq_sym: str) -> pd.Series | None:
        key = ("D", tq_sym)
        if key in cache:
            return cache[key]
        try:
            kl = api.get_kline_serial(tq_sym, 86400, data_length=10000)
            # 日线的 datetime 是「交易日 00:00 **北京时间**」，也就是 UTC 的
            # 前一天 16:00。必须先换算时区再 normalize —— 直接对 UTC 值 normalize
            # 会让整条索引早一天，`d[d.index <= day]` 就取到了**下一个交易日**的
            # 收盘，比率整体错后一天（注释曾经写的是「交易日 00:00 UTC」，是错的）。
            idx = local_time(kl["datetime"]).normalize()
            d = pd.Series(kl["close"].astype(float).to_numpy(), index=idx)
            d = d[d.index > pd.Timestamp("1990-01-01")].dropna()
        except Exception:
            d = None
        cache[key] = d
        return d

    def price_at(tq_sym: str, day: pd.Timestamp) -> tuple[float | None, str]:
        got = bars(tq_sym)
        if got is not None:
            s, td = got
            hit = s.index[(td.to_numpy() == day.to_datetime64())]
            if len(hit):
                return float(s.loc[hit[0]]), "bar"
        d = daily(tq_sym)
        if d is not None and len(d):
            hit = d[d.index <= day]
            if len(hit):
                return float(hit.iloc[-1]), "daily"
        return None, ""

    ratios, old_c, new_c, how = [], [], [], []
    for _, r in rec.iterrows():
        day = pd.Timestamp(r["switch_date"]).normalize()
        po, mo = price_at(r["old_tq"], day)
        pn, mn = price_at(r["new_tq"], day)
        ok = po and pn and po > 0
        ratios.append(round(pn / po, 6) if ok else None)
        old_c.append(po)
        new_c.append(pn)
        how.append("bar" if mo == mn == "bar" else "daily")
    out = rec.copy()
    out["ratio"] = ratios
    out["old_close"] = old_c
    out["new_close"] = new_c
    out["price_src"] = how
    # 算不出 ratio 的记录直接丢掉：留着会让复权因子断成两截，
    # 表现为价格序列在某个换月点凭空缩放。
    return out.dropna(subset=["ratio"]).reset_index(drop=True)


def adj_factor_series(rec: pd.DataFrame) -> pd.Series:
    """由切换记录生成后复权因子，index=切换日，值=该日之后的价格段该乘的因子。

    从最新往回累计：`f[k-1] = f[k] * ratio[k]`，最新一段 f=1。

    **序列最前面会多一个哨兵点**（1990-01-01，值 = 全部比率的连乘），它代表
    「第一次换月之前」那一段。少了它，`factor_at` 对早于首条切换记录的 bar 会
    落到默认值 1.0 上，于是整段历史不参与复权 —— 实测 CJ 就是这样：数据从
    2019-01 开始，切换表首条是 2019-11-07，前半段因子停在 1.0、之后跳到 3.78，
    复权价格在 11-07 一根 bar 里凭空涨了 280%。

    哨兵用 1990-01-01 而不是 `Timestamp.min`：天勤最早的行情是 2016 年，1990
    足够早，同时留在 pandas 的可比较范围内，不引入 NaT。
    """
    if rec is None or rec.empty:
        return pd.Series(dtype=float)
    ratios = rec["ratio"].to_numpy(float)
    n = len(ratios)
    f = [1.0] * n
    for k in range(n - 2, -1, -1):
        f[k] = f[k + 1] * ratios[k + 1]
    idx = list(pd.to_datetime(rec["switch_date"]).to_numpy())
    idx.insert(0, np.datetime64("1990-01-01"))
    f.insert(0, f[0] * ratios[0])
    return pd.Series(f, index=pd.DatetimeIndex(idx))


def local_time(ns) -> pd.DatetimeIndex:
    """天勤 K 线的纳秒时间戳 → 北京时间（naive）。

    `get_kline_serial` 返回的是 **UTC** 纳秒，而 `DataDownloader` 写出的 CSV 里
    `datetime` 列是**北京时间**。两者混用会差 8 小时：夜盘 21:00 的 bar 在 UTC 里
    是 13:00，拿北京时间去索引一条都匹配不上，而且不会报错，只是静默返回空。

    天勤的 bar 时间戳是「bar 的结束时刻」，与 DataDownloader 的口径一致，
    所以这里只做时区换算，不加偏移。
    """
    idx = pd.to_datetime(pd.Series(ns).astype("int64"), unit="ns", utc=True)
    return pd.DatetimeIndex(idx.dt.tz_convert("Asia/Shanghai").dt.tz_localize(None))


def factor_at(series: pd.Series, ts) -> "np.ndarray":
    """取每个时间点应乘的因子（<= 该时间的最近一个切换点的因子）。

    返回 ndarray 而不是 Series：调用方都是直接往 DataFrame 列里赋值，
    Series 会按 index 对齐，一旦 ts 的 index 不是 0..n-1 就会静默错位。
    """
    idx = pd.DatetimeIndex(pd.to_datetime(ts)).values.astype("datetime64[ns]")
    out = np.ones(len(idx))
    if series is None or not len(series):
        return out
    sd = pd.DatetimeIndex(series.index).values.astype("datetime64[ns]")
    pos = sd.searchsorted(idx, side="right") - 1
    ok = pos >= 0
    if ok.any():
        out[ok] = series.to_numpy()[pos[ok]]
    return out


def aligned_switch_records(rec: pd.DataFrame, closes: pd.Series) -> pd.DataFrame:
    """按**本周期主连真正跳过去的那天**对齐切换日（非破坏性）。

    切换表记的是「合约映射变更日」，但天勤各周期的主连切换并非同一天。实测
    JM 2026-12 这次：日线 `1d` 在 12-15 就从 jm2701 跳到 jm2705，而 `1h`/`5m`
    主连到 12-16 才跳；切换表按小时序列记成 12-16。日线 qfq 再用这个日期，
    就会把 12-15 已经属于新合约的价格又乘一次 ratio（`1357.5 → 1232.3`），
    研究页和查看回测的尾段都出现一根悬空 K。

    判据与 `realign_switch()` 一样拿 ratio 当指纹：`err(t) =
    |log(close[t] / close[t-1] / ratio)|`。真换月那天 err 接近 0，普通波动则
    远大于 0。这里同时看前一日 / 当日 / 后一日（老 `realign_switch()` 只往后
    挪，换月在最后一根时没法往前校正），只有「当前 err > 2%、最佳 err < 2%
    且不到当前 err 的三分之一」才挪 —— 表日期本来贴住 ratio 时（A_DCE 0.6%）
    绝不能挪，否则正常波动会被当成换月。挪完 err 已经很小，再跑不会漂移。

    不改库里的 `switch` 表 —— 它仍然是合约映射的权威记录；这里只给**因子
    重算**用一份按周期对齐的副本。
    """
    if rec is None or getattr(rec, "empty", True) or closes is None or len(closes) < 3:
        return rec
    out = rec.copy()
    if "switch_date" not in out.columns or "ratio" not in out.columns:
        return out
    out["switch_date"] = pd.to_datetime(out["switch_date"])
    days = pd.DatetimeIndex(pd.to_datetime(closes.index))
    vals = np.asarray(pd.to_numeric(closes, errors="coerce"), dtype=float)
    used = set(out["switch_date"])
    for i, r in out.iterrows():
        ratio = r["ratio"]
        if not isinstance(ratio, (int, float, np.floating)) or not np.isfinite(ratio) or ratio <= 0:
            continue
        d = pd.Timestamp(r["switch_date"])
        if d not in days:
            continue                      # 未来 / 没数据的切换点不动
        k = int(days.get_loc(d))
        if k <= 0:
            continue
        cur = abs(float(np.log(vals[k] / vals[k - 1] / ratio)))
        best_k, best_err = k, cur
        for j in (k - 1, k + 1):
            if j <= 0 or j >= len(days) or days[j] in used:
                continue
            err = abs(float(np.log(vals[j] / vals[j - 1] / ratio)))
            if err < best_err:
                best_k, best_err = j, err
        # 当前日期本来就把 ratio 对上了（err ≤ 2%）就别动。A_DCE 2026-08-10
        # 实测表日期 err 只有 0.6%，邻日 0.16% 更像，若只比「谁更小」会误挪。
        # 只有表日期明显不对（JM 日线 11.8%）才允许校正。
        if cur > 0.02 and best_k != k and best_err < 0.02 and best_err < cur / 3:
            out.at[i, "switch_date"] = days[best_k]
            used.discard(d)
            used.add(days[best_k])
    # 两个换月若对齐到同一天，只保留后一个（时间上更近的合约映射）
    out = out.drop_duplicates("switch_date", keep="last").sort_values("switch_date")
    return out


_PSW_CACHE: dict = {}
_PSW_TTL = 60.0


def _main_contract_by_day(con, symbol: str, exchange: str, period: str) -> pd.DataFrame:
    """把本周期主连 bar 归属到真实合约 → `[trading_day, contract]`（每个交易日一行）。

    主连 bar 的 `(dt, close)` 与 `contract_bars` 精确匹配（同一来源导出的价格），
    同一时刻多个合约收盘撞车时取成交量最接近的；量差明显超出（>2% 或 >2 手）的
    不算归属 —— 宁缺勿错。过滤 `888` 伪合约（天勤主力连续，close 必然与主连相同）
    与 TQ 导出里的非标准代码（`DCE.pp2602F` 这类），并跳过成交量为 0 的占位 bar
    （旧年份不活跃合约天勤回填的常数 close，拿它归属会把换月日/ratio 判歪）。
    """
    q = """
        SELECT b.dt, b.trading_day, b.volume AS bvol,
               c.contract, abs(b.volume - c.volume) AS vdiff
        FROM bars b JOIN contract_bars c
          ON c.symbol=b.symbol AND c.exchange=b.exchange AND c.period=b.period
         AND c.dt=b.dt AND c.close=b.close
        WHERE b.symbol=? AND b.exchange=? AND b.period=?
          AND b.volume > 0
          AND c.contract LIKE '%.%'
          AND regexp_matches(substr(c.contract, 1, instr(c.contract, '.') - 1),
                             '^[A-Za-z]+[0-9]{3,4}$')
          AND substr(split_part(c.contract, '.', 1), -3) <> '888'
        ORDER BY b.dt, abs(b.volume - c.volume)
    """
    try:
        df = con.execute(q, [symbol, exchange, period]).df()
    except Exception:                              # noqa: BLE001 - 轻量库没分钟合约表
        return pd.DataFrame(columns=["trading_day", "contract"])
    if df.empty:
        return pd.DataFrame(columns=["trading_day", "contract"])
    df = df.drop_duplicates("dt", keep="first")
    ok = (df["vdiff"] <= 2) | (df["vdiff"] <= 0.02 * df["bvol"].clip(lower=1))
    df = df[ok]
    if df.empty:
        return pd.DataFrame(columns=["trading_day", "contract"])
    top = (df.groupby(["trading_day", "contract"]).size().reset_index(name="n")
             .sort_values(["trading_day", "n", "contract"],
                          ascending=[True, False, True])
             .drop_duplicates("trading_day"))
    top["trading_day"] = pd.to_datetime(top["trading_day"])
    return (top[["trading_day", "contract"]]
            .sort_values("trading_day").reset_index(drop=True))


def switch_ratio_near(con, symbol: str, exchange: str,
                      old_ts: str, new_ts: str, day) -> float | None:
    """`day`（交易日）之前最近一个两边都有日线的交易日：新合约/旧合约收盘之比。

    换月复权要求 ratio 是**同一瞬间**两个合约的价比：旧段价格乘上它以后，换月
    前一日的老合约价正好等于当日新合约价，再叠加新合约自己的真实波动。用换月日
    当天或更晚的收盘算会把换月后的行情算进价差里。取不到返回 None。
    """
    if not old_ts or not new_ts:
        return None
    try:
        d = pd.Timestamp(day).date()
        df = con.execute(
            "SELECT contract, trading_day, close FROM contract_bars"
            " WHERE symbol=? AND exchange=? AND period='1d'"
            "   AND contract IN (?,?) AND trading_day < ? AND close IS NOT NULL"
            "   AND volume > 0"
            " ORDER BY trading_day DESC LIMIT 60",
            [symbol, exchange, old_ts, new_ts, d],
        ).df()
    except Exception:                              # noqa: BLE001
        return None
    if df.empty:
        return None
    df["trading_day"] = pd.to_datetime(df["trading_day"])
    piv = df.pivot_table(index="trading_day", columns="contract",
                         values="close", aggfunc="last")
    if old_ts not in piv.columns or new_ts not in piv.columns:
        return None
    both = piv[[old_ts, new_ts]].dropna()
    if both.empty:
        return None
    old_c = float(both[old_ts].iloc[-1])
    new_c = float(both[new_ts].iloc[-1])
    if not (old_c > 0 and new_c > 0):
        return None
    r = new_c / old_c
    if not (0.5 < r < 2.0):
        return None
    return round(r, 6)


def period_switch_records(con, symbol: str, exchange: str,
                          period: str = "") -> pd.DataFrame:
    """按**本周期主连的真实合约归属**对齐换月日并重算 ratio（不改库）。

    切换表 `switch` 记的是天勤「主力映射」日，但天勤各周期主连 `KQ.m@` 真正跳
    过去的日子并不总相同：实测同一品种 1h / 5m / 1d 可以互相差 1~5 个交易日
    （CS 2026-12：1h 主连 12-14 就已是 CS2703，5m 和日线 12-15 才换；切换表记
    12-15），且 ratio 是该日的同刻价差，换月日挪了它也得跟着按真实换月日前一天
    重算。拿 ratio 当日涨跌指纹在 ±1 天里挪的 `aligned_switch_records` 顶不住：
    CS 1h 那天误差只有 1.2%（阈值 2% 不挪），跨 5 天的（EC 9-24 vs 9-29）更是
    一步也挪不了 —— 结果是换月点「真合约已经换了、因子还按旧合约乘」：CS 1h
    12-14 日盘 2404 被乘 0.986054 变 2370.5，下一根夜盘 2410 用 1.0，凭空一个
    −1.15% / +1.67% 的假跳空（用户 2026-12-17 研究页 1h 截图）。

    做法：
      1. 主连 bar 与 `contract_bars` 按 (dt, close) 匹配 → 每个交易日归属一个
         真实合约；
      2. 对每条切换记录，找「前一交易日还是 old_ts、当日变成 new_ts」的交易日，
         作为真实换月日；
      3. 换月日变了就用 `switch_ratio_near()` 按换月日前一天两个合约的日线收盘
         重算 ratio（未挪的保留原 ratio，避免无谓改动历史）；
      4. 找不到（该周期那段没有数据 / 轻量库没有分钟级真实合约）就原样保留。

    返回带 `switch_date / old_tq / new_tq / old_ts / new_ts / ratio` 的副本，
    顺序与切换表一致。
    """
    p = source_period(period) if period else ""
    try:
        rec = con.execute(
            "SELECT switch_date, old_tq, new_tq, old_ts, new_ts, ratio FROM switch"
            " WHERE symbol=? AND exchange=? ORDER BY switch_date",
            [symbol, exchange],
        ).df()
    except Exception:                              # noqa: BLE001
        return pd.DataFrame()
    if rec.empty or not p:
        return rec
    rec["switch_date"] = pd.to_datetime(rec["switch_date"])

    # 进程内缓存：键里带 bars 的 (行数, 尾时间) 和切换表条数 —— 补了新 bar / 新
    # 换月记录就重算，否则直接用上一份（aligned_switch_table 每几秒被 GUI 调一次）。
    try:
        st = con.execute(
            "SELECT (SELECT count(*) FROM bars WHERE symbol=? AND exchange=? AND period=?),"
            "       (SELECT max(dt) FROM bars WHERE symbol=? AND exchange=? AND period=?),"
            "       (SELECT count(*) FROM switch WHERE symbol=? AND exchange=?)",
            [symbol, exchange, p, symbol, exchange, p, symbol, exchange],
        ).fetchone()
    except Exception:                              # noqa: BLE001
        st = None
    stamp = (symbol, exchange, p, tuple(int(x) if isinstance(x, (int, np.integer))
                                        else str(x) for x in st)) if st else None
    now = time.time()
    if stamp is not None:
        hit = _PSW_CACHE.get(stamp)
        if hit is not None and now - hit[0] < _PSW_TTL:
            return hit[1].copy()

    top = _main_contract_by_day(con, symbol, exchange, p)
    if top.empty:
        # 没有分钟级真实合约（轻量库）→ 退回老的「日线涨跌指纹」对齐
        try:
            out = aligned_switch_records(rec, daily_close_via(con, symbol, exchange, p))
        except Exception:                          # noqa: BLE001
            out = rec
        out = out.drop_duplicates("switch_date", keep="last").sort_values("switch_date")
        if stamp is not None:
            _remember_psw(stamp, now, out)
        return out.copy()

    days = list(top["trading_day"])
    cons = list(top["contract"])
    out = rec.copy()
    for i, r in rec.iterrows():
        old, new, d = r["old_ts"], r["new_ts"], r["switch_date"]
        cand = None
        for k in range(len(days)):
            if cons[k] != new or abs((days[k] - d).days) > 60:
                continue
            prev = cons[k - 1] if k > 0 else None
            if prev == old:
                if cand is None or abs((days[k] - d).days) < abs((cand - d).days):
                    cand = days[k]
        if cand is None or cand == d:
            continue                               # 没识别出来 / 本来就在这天
        ratio = switch_ratio_near(con, symbol, exchange, old, new, cand)
        out.at[i, "switch_date"] = cand
        if ratio:
            out.at[i, "ratio"] = ratio
    out = (out.drop_duplicates("switch_date", keep="last")
              .sort_values("switch_date").reset_index(drop=True))
    if stamp is not None:
        _remember_psw(stamp, now, out)
    return out.copy()


def _remember_psw(stamp, now: float, rec: pd.DataFrame) -> None:
    if len(_PSW_CACHE) > 400:
        _PSW_CACHE.clear()
    _PSW_CACHE[stamp] = (now, rec.copy())


def switch_series_via(con, symbol: str, exchange: str, period: str = "") -> pd.Series:
    """在**已有的连接**上读切换表并算出因子序列。

    不调 `S.load_switch()`：它会另开一个只读连接，而调用方这时通常正持着写连接，
    DuckDB 的排他锁会让它直接报 `Cannot open file`。

    `period` 非空时按该周期自己的主连序列校正换月日（`period_switch_records`，
    真实合约归属 + ratio 重算；没有分钟级真实合约时退回 `aligned_switch_records`
    的涨跌指纹）；不传则沿用切换表原日期，兼容旧调用方。
    """
    df = period_switch_records(con, symbol, exchange, period) if period else \
        con.execute(
            "SELECT switch_date, ratio FROM switch WHERE symbol=? AND exchange=?"
            " ORDER BY switch_date",
            [symbol, exchange],
        ).df()
    if df.empty:
        return pd.Series(dtype=float)
    df = df[["switch_date", "ratio"]].copy()
    df["switch_date"] = pd.to_datetime(df["switch_date"])
    return adj_factor_series(df)


def aligned_switch_table(symbol: str, exchange: str,
                         period: str = "") -> pd.DataFrame:
    """读切换表并按**本周期**主连真实换月日对齐（只读，不改库）。

    GUI 的实时拼接、实盘引擎的 `_roll_merge()` 都走这里，保证「库内 qfq 因子」
    和「内存里折实时段的因子」是同一份。读不到该周期序列时退回原表。
    """
    if not period:
        try:
            return S.load_switch(symbol, exchange)
        except Exception:                          # noqa: BLE001
            return pd.DataFrame()
    try:
        with S.connect(read_only=True) as con:
            rec = period_switch_records(con, symbol, exchange, period)
        if rec is not None and len(rec):
            return rec
    except Exception:                              # noqa: BLE001 - 读不到用原表
        pass
    try:
        rec = S.load_switch(symbol, exchange)
    except Exception:                              # noqa: BLE001
        return pd.DataFrame()
    if rec is None or getattr(rec, "empty", True):
        return rec
    try:
        with S.connect(read_only=True) as con:
            closes = daily_close_via(con, symbol, exchange,
                                     source_period(period))
        return aligned_switch_records(rec, closes)
    except Exception:                              # noqa: BLE001 - 读不到用原表
        return rec


def aligned_switch_series(symbol: str, exchange: str,
                          period: str = "") -> pd.Series:
    """独立读切换表并按周期对齐；供 GUI 的只读路径用（带短缓存在 tqlive）。"""
    rec = aligned_switch_table(symbol, exchange, period)
    if rec is None or getattr(rec, "empty", True):
        return pd.Series(dtype=float)
    return adj_factor_series(rec)


def refresh_factors(con, symbol: str, exchange: str, period: str,
                    series: pd.Series | None = None) -> int:
    """按**当前**切换表重算该品种该周期全部 bar 的 `adj_factor`。

    `adj_factor` 是派生数据，切换表一变它就过期。写 K 线时算一遍是不够的：

    - 切换表后补 —— 写库那一刻表还是空的，整段因子停在 1.0（CJ、LH 实测如此，
      复权后换月处留 3% 假跳空）；
    - 来了新换月 —— 新 ratio 要乘到**全部历史**上，而增量下载只重写最近 3 天。

    所以这是个自愈动作：写完就刷，纯本地 UPDATE，不联网，5m 十年也就两千多个
    交易日要 join。
    """
    if series is None:
        # 🔴 必须按**本周期**对齐换月日：JM 2026-12 日线 12-15 就切了，而
        # 1h/5m 到 12-16 才切。用全局切换表刷日线因子会把 12-15 再折一次。
        series = switch_series_via(con, symbol, exchange, period)
    rows = con.execute(
        "SELECT DISTINCT trading_day FROM bars"
        " WHERE symbol=? AND exchange=? AND period=? AND trading_day IS NOT NULL",
        [symbol, exchange, period],
    ).fetchall()
    if not rows:
        return 0
    td = pd.DatetimeIndex([r[0] for r in rows])
    return S.set_adj_factor(con, symbol, exchange, period, td, factor_at(series, td))


def daily_close_via(con, symbol: str, exchange: str, period: str = "") -> pd.Series:
    """从库里聚合出「交易日 → 当日收盘」，用于判断换月点落在哪天。

    优先用 1h：它比 5m 早下完，而且对齐换月只需要日级精度。没下过 1h 就退到
    5m，再没有就用日线 —— 只补了日线的品种同样要对齐换月，不能因为 `period`
    写死 1h 就整段返回空（那会让 `adj_factor` 停在 1.0，复权全错）。
    """
    order = [period] if period else []
    order += [p for p in ("1h", "5m", "1d") if p not in order]
    df = pd.DataFrame()
    for p in order:
        df = con.execute(
            "SELECT trading_day, dt, close FROM bars"
            " WHERE symbol=? AND exchange=? AND period=? AND trading_day IS NOT NULL"
            " ORDER BY dt",
            [symbol, exchange, p],
        ).df()
        if not df.empty:
            break
    if df.empty:
        return pd.Series(dtype=float)
    df["trading_day"] = pd.to_datetime(df["trading_day"])
    g = df.groupby("trading_day")["close"].last()
    return g.sort_index()


def clean_duplicate_switches(con) -> dict[tuple[str, str], int]:
    """删掉切换表里的**重复换月记录**，返回 `{(sym, ex): 删除条数}`。

    天勤每日主力映射偶尔把同一次换月写成相邻两天（同 `old_tq / new_tq / ratio`），
    老版本 `realign_switch()` 挪日期时也可能留下两条。留着会让 `adj_factor_series`
    把同一个 ratio **连乘两遍** —— A_DCE 实测 8 组重复，价格凭空多跳 0.2%~0.86%。

    判据和 `aligned_switch_records()` 同源：`err(t)=|log(close[t]/close[t-1]/ratio)|`，
    相邻两条同合约对比率一致时，保留 err 更小（真正跳空）那天，删另一条。
    只删不改日期，收敛且幂等 —— 再跑一遍不会再动。

    🔴 调用方删完要对该品种**重刷因子**（`refresh_factors()`），否则因子还是连乘的旧值。
    """
    pairs = con.execute(
        "SELECT DISTINCT symbol, exchange FROM switch ORDER BY 1, 2"
    ).fetchall()
    removed: dict[tuple[str, str], int] = {}
    for sym, ex in pairs:
        rec = con.execute(
            "SELECT switch_date, old_tq, new_tq, ratio FROM switch"
            " WHERE symbol=? AND exchange=? ORDER BY switch_date",
            [sym, ex],
        ).df()
        if rec is None or len(rec) < 2:
            continue
        closes = daily_close_via(con, str(sym), str(ex), "1h")
        if len(closes) < 3:
            continue
        days = pd.DatetimeIndex(pd.to_datetime(closes.index))
        vals = np.asarray(pd.to_numeric(closes, errors="coerce"), dtype=float)

        def _err(day, ratio) -> float:
            ts = pd.Timestamp(day)
            if ts not in days or not np.isfinite(ratio) or ratio <= 0:
                return float("inf")
            k = int(days.get_loc(ts))
            if k == 0:
                return float("inf")
            return abs(float(np.log(vals[k] / vals[k - 1] / ratio)))

        drop = []
        for i in range(1, len(rec)):
            a, b = rec.iloc[i - 1], rec.iloc[i]
            same = (a["old_tq"] == b["old_tq"] and a["new_tq"] == b["new_tq"]
                    and abs(float(a["ratio"]) - float(b["ratio"])) < 1e-9)
            if not same:
                continue
            ea, eb = _err(a["switch_date"], a["ratio"]), _err(b["switch_date"], b["ratio"])
            loser = a if ea > eb else b
            drop.append(pd.Timestamp(loser["switch_date"]).date())
        for d in drop:
            con.execute(
                "DELETE FROM switch WHERE symbol=? AND exchange=? AND switch_date=?",
                [sym, ex, d],
            ).fetchall()
        if drop:
            removed[(str(sym), str(ex))] = len(drop)
    return removed


def realign_switch(con, symbol: str, exchange: str) -> int:
    """把切换日校正到「主连序列真正跳过去的那一天」，返回改动的记录数。

    **天勤的每日主力映射和主连 K 线偶尔差一个交易日**：`query_his_cont_quotes`
    说 LH 在 2022-04-18 就换成 lh2209 了，但 `KQ.m@LH` 的日线 04-18 还收 13400，
    04-19 才跳到 18030。27 次换月里有 20 次是这样，其余品种没这个问题。

    要复权的是**序列**，所以以序列为准。判据拿 ratio 当指纹：换月那天的原始涨跌
    必然等于新旧合约的同刻价比，错位的那天只是普通波动。

    阈值是「明显错位才挪」：当天误差 > 2% 且次日 < 1% 且次日误差不到当天的三分之一。
    这样**挪完必然收敛** —— 挪过去之后当天误差就等于原来的次日误差（<1%），
    不满足「> 2%」这一条，再跑也不会动。早先用过「次日比当天更贴就挪」，结果
    每跑一遍都往前挪一天，纯随机漂移。
    """
    rec = con.execute(
        "SELECT switch_date, ratio FROM switch WHERE symbol=? AND exchange=?"
        " ORDER BY switch_date",
        [symbol, exchange],
    ).df()
    if rec.empty:
        return 0
    closes = daily_close_via(con, symbol, exchange)
    if len(closes) < 3:
        return 0
    days = pd.DatetimeIndex(closes.index)
    vals = closes.to_numpy(float)
    used = set(pd.to_datetime(rec["switch_date"]))
    moved = 0

    for _i, r in rec.iterrows():
        ratio = r["ratio"]
        if not isinstance(ratio, (int, float)) or not np.isfinite(ratio) or ratio <= 0:
            continue
        d = pd.Timestamp(r["switch_date"])
        if d not in days:
            continue                      # 切换日不在序列里（含「待换月」的未来日）
        k = int(days.get_loc(d))
        if k == 0 or k + 1 >= len(days):
            continue
        here = abs(float(np.log(vals[k] / vals[k - 1] / ratio)))
        nxt = abs(float(np.log(vals[k + 1] / vals[k] / ratio)))
        target = days[k + 1]
        if here > 0.02 and nxt < 0.01 and nxt < here / 3 and target not in used:
            # `.fetchall()` 不能省：DuckDB 的 execute 是惰性的，UPDATE 的结果不消费
            # 就会一直挂在连接上，下一条 execute 直接报
            # `ResourceInUseException: connection has an unfinished result`。
            con.execute(
                "UPDATE switch SET switch_date=? WHERE symbol=? AND exchange=? AND switch_date=?",
                [target.date(), symbol, exchange, d.date()],
            ).fetchall()
            used.discard(d)
            used.add(target)
            moved += 1
    return moved


# ----------------------------------------------------------------- 行情下载


def _dl_path(out_dir: str, period: str, seq: int) -> str:
    """下载用的临时文件路径。**一批任务内每个任务独占一个，不删除。**

    `DataDownloader` 内部是 `open(csv_file_name, write_mode)`，`write_mode` 默认
    `"w"` —— 复用同一路径会自动截断，所以没必要每下完一个就删一次文件。
    这不只是省事：运行环境对「单次批量删除」有阈值保护，删到第 50 个就被拦下来
    把整轮下载打断（踩过两次）。清空是写操作，不受限制。

    **不能再按「8 个槽位循环复用」**：`is_finished()` 只反映协程退出，文件句柄
    的关闭发生在 `_run()` 的 `finally` 里，两者之间有一个窗口。槽位一还回去就
    立刻被下一个任务 `open(..., "w")`，撞上还没关的句柄时 open 直接失败，而
    tqsdk 的 `finally` 又用未定义的 `writer` 去 close，把真正的异常盖成
    `UnboundLocalError: cannot access local variable 'writer'`。实测就是这样
    静默丢掉 54 个品种的合约数据。

    现在按任务序号命名，一个任务一个文件，批内零复用。批数 × 每批合约数最多
    几百个小文件，跑完都是 0 字节，代价可以忽略。
    """
    return os.path.join(out_dir, f"_dl_{period}_{seq}.csv")


def _task_error(task) -> str:
    """取 `DataDownloader` 内部协程的异常。

    `is_finished()` 只是 `task.done()`，协程抛的异常被存在 Task 对象里、没人
    await 就永远不会浮出来。不主动去取，失败和「这个合约本来就没数据」在调用方
    看来完全一样。
    """
    inner = getattr(task, "_task", None)
    if inner is None or not inner.done():
        return ""
    if inner.cancelled():
        return "cancelled"
    exc = inner.exception()
    return "" if exc is None else f"{type(exc).__name__}: {exc}"


# `wait_update()` 不填 deadline 就是无限等。服务端把连接掐掉之后 SDK 既不抛异常
# 也不返回，整个进程就那么僵住（2026-10-29 补 1h 合约时卡在 PP 上 20 分钟，
# 内存 659MB、CPU 一动不动、日志一行不出）。给它一个截止时间，自己转起来。
_IDLE_SEC = 60        # 单次 wait_update 最多等多久
_STALL_SEC = 180      # 这么长时间一个合约都没落地，判定这批已死

# 免费版 `get_kline_serial` 能拿到的最新 K 线根数。天勤的服务端按账户等级给
# 历史深度，再往上要 `tq_dl`（专业版）。
#
# 2026-11-10 用免费账号逐档实测：请求 8000 → 8000 根、10000 → 10000 根、
# 12000 / 20000 → 截到 10000 根。所以上限是 **10000**，文档里那句「最多 8000 根」
# 已经过时，本地 SDK 的 clip 写的也是 10000。服务端仍可能按账号下调，所以
# 「请求 10000」只代表上限，不代表一定拿满。
RECENT_BARS = 10000


def can_download(api) -> bool:
    """这个账户能不能用 `DataDownloader`（历史数据下载）。

    `tq_dl` 是**专业版**功能位。免费账户建 `DataDownloader` 会直接抛
    「您的账户不支持下载历史数据功能，需要购买后才能使用」。

    关键：**和日期区间无关**。哪怕只补一天，只要走的是下载接口就会被拦下来 ——
    这条很容易被误判成「请求的时间太长」。

    读不到功能位时按「能下」处理：SDK 以后改内部结构是它的事，不该让我们
    悄悄降级成只能补最近一段。
    """
    checker = getattr(getattr(api, "_auth", None), "_has_feature", None)
    if checker is None:
        return True
    try:
        return bool(checker("tq_dl"))
    except Exception:      # noqa: BLE001
        return True


def fetch_recent(api, tq_symbol: str, period: str,
                 data_length: int = RECENT_BARS) -> pd.DataFrame:
    """用 `get_kline_serial` 取最近 N 根 K 线，返回和下载路径同形的表。

    免费账户没有下载权限，但 `get_kline_serial` 不受限 —— 能拿到最新的一段
    （日线够几十年，1h 大约五年，5m 大约半年）。这是「补不上十年、但今天这根
    一定补得上」的那条路。

    列名对齐 `_read_downloaded`：`dt` + OHLCV + 持仓量，`dt` 是北京时间 naive。
    """
    sec = PERIOD_SEC.get(period)
    if sec is None:
        return pd.DataFrame()
    kl = api.get_kline_serial(tq_symbol, sec, data_length=int(data_length))
    if kl is None or len(kl) == 0:
        return pd.DataFrame()
    out = pd.DataFrame({"dt": local_time(kl["datetime"])})
    for col in ("open", "high", "low", "close", "volume", "open_oi", "close_oi"):
        if col in kl.columns:
            out[col] = pd.to_numeric(kl[col], errors="coerce").to_numpy()
    if "close" not in out.columns:
        return pd.DataFrame()
    # 数据不够时天勤会在前面用 NaN 补齐，整行丢掉 —— 和下载路径口径一致
    out = out.dropna(subset=["close"])
    return out.sort_values("dt").drop_duplicates("dt", keep="last").reset_index(drop=True)


def fetch_recent_many(api, jobs, period: str,
                      errors: dict[str, str] | None = None) -> dict[str, pd.DataFrame]:
    """`download_many` 的免费版替身：逐个 `get_kline_serial`。

    不并发：这个接口内部自己等数据就绪，挂 8 个上去只会互相拖慢，它也没有
    `DataDownloader` 那种「建任务 + wait_update 推进」的模型。日线 78 个品种
    几十秒，比下载慢一点但能跑完。

    `jobs` 里的起止日期只用来**裁剪**结果：免费接口只有「最近 N 根」这一种取法，
    拿回来再按区间过滤，免得「补近 1 天」写成 2628 行让用户以为重下了十年。
    空结果不算失败（已摘牌的合约本来就取不到），真异常才记进 `errors`。
    """
    out: dict[str, pd.DataFrame] = {}
    for tq_sym, start, _end in jobs:
        try:
            df = fetch_recent(api, tq_sym, period)
            if not df.empty and start is not None:
                df = df[df["dt"] >= pd.Timestamp(start)]
            out[tq_sym] = df
        except Exception as exc:      # noqa: BLE001
            if errors is not None:
                errors.setdefault(tq_sym, f"{type(exc).__name__}: {exc}")
            out[tq_sym] = pd.DataFrame()
    return out


def download_many(api, jobs: list[tuple[str, date, date]], period: str,
                  out_dir: str, tag: str = "", max_parallel: int = 8,
                  errors: dict[str, str] | None = None) -> dict[str, pd.DataFrame]:
    """并发下载多个合约，返回 {天勤合约: DataFrame}。

    `DataDownloader` 是「建任务 + 靠 api.wait_update() 推进」的模式，多个任务可以
    同时挂在一个 api 上 —— 这才是真实合约下载的正确姿势。逐个 `while not
    task.is_finished()` 等于把网络往返完全串行化，实测一个品种十年要 11 分钟，
    78 个品种就是十几个小时。

    并发度取 8：再高对服务端不友好，收益也趋平（瓶颈从网络变成解析 CSV）。

    完成的任务**不立刻读**，先放进 `ready` 等下一轮 `wait_update()` 之后再读：
    `is_finished()` 只代表协程退出，文件句柄要到 `_run()` 的 `finally` 才关闭。
    中间那一拍足够 asyncio 把清理跑完，读到的才是完整文件。

    失败的合约写进 `errors`（合约 → 异常文本），不再静默当成「没数据」。

    **卡死保护**：连接被服务端悄悄掐掉时 SDK 既不抛异常也不返回，`wait_update()`
    会一直阻塞（2026-10-29 补 1h 合约时卡在 PP 上 20 分钟，CPU 一动不动、日志
    一行不出）。所以每拍都带 deadline，且 `_STALL_SEC` 内一个合约都没落地就把
    剩下的全部记成「等待超时」退出，交给调用方重试。
    """
    if not can_download(api):
        # 免费账户：没有 `tq_dl` 功能位，建 DataDownloader 会直接抛异常。
        # 退到 `get_kline_serial` —— 只能拿最近一段，但今天这根一定拿得到。
        # 这个分支放在 import 之前：免费路径根本不需要 DataDownloader。
        return fetch_recent_many(api, jobs, period, errors)

    from tqsdk.tools import DataDownloader

    out: dict[str, pd.DataFrame] = {}
    queue = list(enumerate(jobs))            # (任务序号, (合约, 起, 止))
    running: list[tuple[int, str, object, str]] = []
    ready: list[tuple[int, str, str]] = []   # 已结束、等下一拍再读
    inflight = 0
    limit = max(1, int(max_parallel))
    used: list[str] = []
    last_progress = time.time()
    try:
        while queue or running or ready:
            # 1) 消化上一拍结束的任务：此刻协程的 finally 已经跑完，文件已关闭
            for seq, sym, path in ready:
                df = _read_downloaded(path, sym)
                if not df.empty:
                    out[sym] = df
                inflight -= 1
            ready = []

            # 2) 补满并发
            launched = 0
            while queue and inflight < limit:
                seq, (sym, start, end) = queue.pop(0)
                path = _dl_path(out_dir, period, seq)
                if path not in used:
                    used.append(path)
                task = DataDownloader(
                    api,
                    symbol_list=sym,
                    dur_sec=PERIOD_SEC[period],
                    start_dt=start,
                    end_dt=end,
                    csv_file_name=path,
                )
                running.append((seq, sym, task, path))
                inflight += 1
                launched += 1

            if not (running or queue):
                break
            api.wait_update(deadline=time.time() + _IDLE_SEC)

            # 3) 挑出这一拍结束的，下一轮再读
            still = []
            for seq, sym, task, path in running:
                if task.is_finished():
                    err = _task_error(task)
                    if err and errors is not None:
                        errors[sym] = err
                    ready.append((seq, sym, path))
                else:
                    still.append((seq, sym, task, path))
            running = still
            if launched or ready:
                last_progress = time.time()
            # 按墙钟计时，不按循环次数：夜盘时 `wait_update` 一有行情就立刻返回，
            # 数「拍」的话几毫秒就凑满三拍，把所有品种全判成超时（第一版就是这么
            # 错的，一晚上 33 个品种全报「等待超时」）。
            if running and time.time() - last_progress > _STALL_SEC:
                # 几分钟一个合约都没落地，这批已经死了。把**还没下完的全部**记成
                # 失败 —— 包括还在排队没发出去的。只记 running 的话，排队里的会被
                # 当成「查过、没数据」，摘牌合约还会写进 empty:: 元数据永久跳过，
                # 比卡住更难查。
                for _seq, sym, task, _path in running:
                    try:
                        task._task.cancel()   # 不留悬空协程，否则会和重试抢临时文件
                    except Exception:         # noqa: BLE001
                        pass
                    if errors is not None:
                        errors.setdefault(sym, "等待超时")
                for _seq, (sym, _s, _e) in queue:
                    if errors is not None:
                        errors.setdefault(sym, "等待超时")
                running, queue = [], []
                # 留一拍让协程的 finally 关掉文件句柄，下面 finally 才好清空
                api.wait_update(deadline=time.time() + 5)
                break
    finally:
        # 只把内容清空（0 字节），不删文件 —— 下一批还会复用同一批路径
        for p in used:
            _truncate(p)
    return out


def _read_downloaded(path: str, tq_symbol: str) -> pd.DataFrame:
    """读 DataDownloader 写出的 CSV。读完只清空内容，不删文件（见 `_dl_path`）。"""
    if not os.path.exists(path):
        return pd.DataFrame()
    try:
        raw = pd.read_csv(path)
    except Exception:
        _truncate(path)
        return pd.DataFrame()
    _truncate(path)
    if raw.empty:
        return pd.DataFrame()
    ren = {c: c[len(tq_symbol) + 1:] for c in raw.columns if c.startswith(tq_symbol + ".")}
    raw = raw.rename(columns=ren)
    keep = [c for c in ("datetime", "open", "high", "low", "close",
                        "volume", "open_oi", "close_oi") if c in raw.columns]
    if "datetime" not in keep:
        return pd.DataFrame()
    out = raw[keep].copy()
    out["dt"] = pd.to_datetime(out["datetime"])
    out = out.drop(columns=["datetime"]).dropna(subset=["close"])
    return out.sort_values("dt").drop_duplicates("dt", keep="last").reset_index(drop=True)


def _truncate(path: str) -> None:
    """把文件清成 0 字节。

    刻意不用 `os.remove()`：一轮跑下来要清几十次，运行环境对「单次批量删除」
    有阈值保护，删到第 50 个就会被拦下来把整轮下载打断。清空是写操作，
    不受这个限制，而且槽位下次复用本来就会被 `open(..., "w")` 截断。
    """
    try:
        if os.path.exists(path):
            with open(path, "w"):
                pass
    except OSError:
        pass


def _contract_ym(ts_code: str) -> tuple[int, int] | None:
    """从 Tushare 合约名取出 (年, 月)。`CU2601.SHF` → (2026, 1)。

    郑商所的 3 位月份在 `to_ts()` 里已经补成 4 位，所以这里统一按 4 位解析。
    """
    m = re.search(r"(\d{4})\.", str(ts_code))
    if not m:
        return None
    yymm = int(m.group(1))
    return 2000 + yymm // 100, yymm % 100


def _expired(ts_code: str, today: date) -> bool:
    """合约月份早于当前月，就当它已经到期。

    到期日可能是月份中旬（商品）或第三个周五（股指），这里不做精确判断 ——
    只用来决定「要不要跳过重下」，差几天无所谓：没到期的会被重下（便宜），
    真到期了再下一次也只是一次空请求。
    """
    ym = _contract_ym(ts_code)
    return bool(ym and ym < (today.year, today.month))


def _query_contracts(api, sym: str, ex: str) -> list[str]:
    """品种的全部合约：**在交易的 + 已摘牌的**。

    `expired=True` 在不同版本的天勤 SDK 上语义变过：早期是「包含已摘牌」，
    现在实测只回已摘牌的 —— 只查一次的话，还没到期的合约一个都下不到，
    期限结构就永远停在最后一个摘牌日（实测停在了 2026-09-10，之后六周空着，
    展期因子在最近的交易日全是 NaN，实盘信号直接断掉）。

    所以两个都查、并起来去重。任何一个失败都不影响另一个 —— 只查到一个也
    比整段失败强。
    """
    pid = _tq_product_of(sym, ex)
    out: set[str] = set()
    err: Exception | None = None
    for exp in (False, True):
        try:
            out.update(api.query_quotes(
                ins_class="FUTURE", exchange_id=ex, product_id=pid, expired=exp))
        except Exception as exc:  # noqa: BLE001
            err = exc
    if not out and err is not None:
        raise err
    return sorted(out)

def _pick_ts_code(c: str, end: date, have: dict) -> str:
    """增量对账用的「代表代码」。

    真正写库的合约代码按每根 bar 的日期定（见 `_ts_codes_for_bars`），这里只
    决定「库里有没有下过这个合约」——取 `have` 里实际存在的那个候选；都没有
    就取不晚于明年的最新候选（新合约），免得把老合约当成新合约的已下记录。
    """
    cands = to_ts_candidates(c)
    for code in cands:
        if code in have:
            return code
    for code in cands:
        digits = code.rsplit(".", 1)[0][-4:]
        if 2000 + int(digits[:2]) <= end.year + 1:
            return code
    return cands[-1]


def _ts_codes_for_bars(c: str, df: pd.DataFrame, end: date, ex: str):
    """每根 bar 按自己的交易日消歧合约代码。

    🔴 郑商所 3 位月份不能统一按 `end` 解析：2016 年的 `MA701` 是 2017-01，
    2026 年的 `MA701` 是 2027-01，按今天解析会把 2016 年那段写成 2027 年，
    展期选腿整段错位。4 位月份的交易所不受影响，走原来的 `to_ts()` 即可。
    """
    if ex != "CZCE" or len(to_ts_candidates(c)) == 1:
        return to_ts(c, end)
    days = pd.to_datetime(df["dt"])
    from .tqdata import trading_days

    days = trading_days(days)
    cache: dict[pd.Timestamp, str] = {}
    out: list[str] = []
    for d in days:
        key = pd.Timestamp(d)
        if key not in cache:
            cache[key] = to_ts(c, key)
        out.append(cache[key])
    return pd.Series(out, index=df.index).to_numpy()


def write_contracts(api, sym: str, ex: str, period: str, years: int,
                    days: int = 0, cancel=None, force: bool = False) -> dict:
    """下载一个品种的全部真实合约（不复权，单个合约本身没有换月跳空）。

    十年全品种是几千个合约、上亿行的量级，所以三件事必须做对：

    1. **按合约增量**：已到期的合约有数据就整段跳过，没到期的从最后一根往前推
       3 天续下。没有这层跳过，重跑一次等于重下全部。
    2. **并发下载**：见 `download_many()`。串行下一个品种十年要 11 分钟。
    3. **区间外与空合约也记账**：`_query_contracts` 会把品种上市以来
       所有合约都返回，十年前就摘牌的那些整段都不需要；另外有些远月合约从挂牌
       到摘牌一笔没成交，每次跑都会白请求一次。前者按到期月份直接过滤，后者写进
       meta，下次跳过。

    免费账户也能跑：已摘牌合约的 `get_kline_serial` 照样有数据（实测 rb2101
    日线 243 根）。差别只在单次请求上限 `RECENT_BARS`（2026-11-10 实测 10000）——
    日线一个合约一辈子才 240 根，等于**完整**；5m 只拿得到最后一万根（约 7 个月），
    更早的那段取不到，展期因子在那种合约上会退回日线口径。

    `force=True` 用于**补历史缺口**：默认那套增量对「已到期但只下了一部分」的
    合约会整段跳过，2018–2020 的缺口正好属于这种。force 会让每个合约都从
    `start` 重新下，落库仍是 `INSERT OR REPLACE`，不会丢掉已有 key。
    """
    key = f"{sym}_{ex}"
    # 15m/30m 归到 5m、2h/4h 归到 1h：合约明细只有 5m/1h 两种，其余周期在读取时
    # 合并。不归一的话 `PERIOD_SEC[period]` 直接 KeyError
    period = source_period(period)
    # 终点统一到「最新交易日」（`updater.latest_day`）：交易日就是今天（盘中半根
    # 也照写并打标记），周末退到周五。起点按回溯区间 / 库尾算，终点不许跟着变。
    from .updater import latest_day

    end = latest_day(closed_only=False)
    start = window_start(years, days)

    try:
        conts = _query_contracts(api, sym, ex)
    except Exception as exc:
        return {"key": key, "period": period, "rows": 0, "status": f"查合约失败 {exc}"}

    have = S.contract_last_dt(sym, ex, period)
    empty = set(S.meta_get(f"empty::{key}::{period}", []) or [])
    todo: list[tuple[str, str, date]] = []   # (天勤合约, Tushare 合约, 起始日)
    skipped = old = blank = 0
    for c in conts:
        try:
            ts_code = _pick_ts_code(c, end, have)
        except Exception:
            ts_code = c  # 解析不了就保留天勤原名，至少不丢数据
        ym = _contract_ym(ts_code)
        if ym is not None and ym < (start.year, start.month):
            old += 1                      # 到期月份早于回溯区间，整段都不需要
            continue
        last = have.get(ts_code)
        # 🔴 已到期（月份早于当前月）且有数据才跳过；**没到期的一律续补到最新日**。
        # 以前这里还有一条「`not fresh` 且库尾在 5 天内就跳过」的规则：看着像
        # 省请求，实际是把「落后 4~5 天」的活跃合约（比如全市场 795 个合约停在
        # 12-10，今天 12-15 正好差 5 天）每天跳过 —— 于是主连日线天天到最新，
        # 真实合约的 1h / 5m 却永远停在旧日期，展期族因子整列断掉还不报错。
        # 「最近 3 天必下」的初衷（半根要当轮覆盖）已由「没到期的全在 todo 里」
        # 自然满足：它们会从 last-3 天重下到 end。
        if not force:
            if last is not None and _expired(ts_code, end):
                skipped += 1
                continue
            if last is None and ts_code in empty and _expired(ts_code, end):
                blank += 1                # 摘牌时就没数据，不会再有
                continue
        # 同理**不能**用 `max(start, ...)` 夹：定时任务 days=1 时 start 是昨天，
        # 合约要是停在更早（主连在补、真实合约没跟上），夹完就从昨天开始，
        # 中间那截永远缺，展期因子照样算得出来，只是算错。
        # force 时对每个合约都从 start 重下，覆盖已有的那部分。
        cstart = start if (force or last is None) else (last - timedelta(days=3)).date()
        todo.append((c, ts_code, cstart))

    added = n_con = 0
    new_empty: list[str] = []
    failed: dict[str, str] = {}
    CHUNK = 24  # 每批 24 个合约、8 并发，跑 3 轮；批次太大内存里堆的 DataFrame 会多
    batches = [todo[i : i + CHUNK] for i in range(0, len(todo), CHUNK)]

    # 失败重试一轮：合约级失败基本是下载器偶发（连接抖动、文件句柄），换个批次
    # 再来一次大多能成。**不能静默当成「没数据」** —— 上一轮就是 54 个品种的
    # 合约全被吞掉，日志只写「新下 0 个合约」，看着像正常跳过。
    stopped = False
    for attempt in (1, 2):
        retry: list[tuple[str, str, date]] = []
        for batch in batches:
            # 只在批次之间检查：一批 24 个合约正在飞，掐断只会留下一堆半截文件。
            # 一批最多几十秒，界面上点「取消」等这么久是可以接受的。
            if cancel is not None and cancel():
                stopped = True
                break
            errs: dict[str, str] = {}
            frames = download_many(
                api, [(c, s, end) for c, _, s in batch], period, tq_root(), key,
                max_parallel=8, errors=errs,
            )
            # 整批共用一个写连接：一个合约一次 connect 的话，十年全品种要开关几千次，
            # 每次都要跑一遍 DDL，纯属浪费。
            with S.connect() as con:
                for c, ts_code, cstart in batch:
                    df = frames.get(c)
                    if df is not None and not df.empty:
                        df = df.copy()
                        try:
                            df["contract"] = _ts_codes_for_bars(c, df, end, ex)
                        except Exception:
                            df["contract"] = ts_code
                        added += S.upsert_contracts(con, sym, ex, period, df)
                        n_con += 1
                        failed.pop(c, None)
                        continue
                    if c in errs:
                        failed[c] = errs[c]
                        retry.append((c, ts_code, cstart))
                    elif _expired(ts_code, end):
                        new_empty.append(ts_code)
        if stopped or attempt == 2 or not retry:
            break
        print(f"    {key} {period}: {len(retry)} 个合约失败，重试一轮", flush=True)
        batches = [retry[i : i + CHUNK] for i in range(0, len(retry), CHUNK)]

    if new_empty:
        S.meta_set(f"empty::{key}::{period}", sorted(empty | set(new_empty)))

    if failed:
        status = f"{len(failed)} 个合约失败：{next(iter(failed.values()))[:70]}"
    elif stopped:
        status = "已取消"
    elif added or skipped or old or blank:
        status = "ok"
    else:
        status = "无数据"
    return {"key": key, "period": period, "rows": added, "contracts": n_con,
            "skipped": skipped, "old": old, "blank": blank + len(new_empty),
            "failed": len(failed), "cancelled": stopped, "status": status}


def _tq_product_of(sym: str, ex: str) -> str:
    from ttrade.tqsdk_symbols import tq_product

    return tq_product(sym, ex)


# ----------------------------------------------------------------- 主连


def write_main_many(api, pairs: list[tuple[str, str]], period: str, years: int,
                    on_row=None, max_parallel: int = 8,
                    cancel=None, days: int = 0, on_note=None,
                    who: str = "download") -> dict[str, int]:
    """批量下载主连并写库（原始价 + adj_factor，复权在读取时做）。

    一个品种十年 5m 串行要几分钟，78 个品种两个周期就是几小时。这里走 8 路并发，
    批次大小正好取一波 —— 断线最多丢一波，已经落库的品种靠 `S.last_dt()` 的
    增量跳过不会重下。

    `on_row(key, rows, first_dt)` 是进度回调：命令行用它打日志，界面用它刷状态。
    `on_note(text)` 是**对账**回调：补完之后拿日线日历比一遍，把「仍缺 N 个交易日」
    的品种单独报出来 —— 行数只说明写了多少，说明不了全了没有。传 None 就不对账。
    返回 `{品种_交易所: 本次写入行数}`。

    **`period` 会先归一成源周期**（`tqdata.source_period`）：天勤只下 5m 和 1h，
    15m/30m 是 5m 合并、2h/4h 是 1h 合并。传 15m 进来也只会去补 5m —— 这才和
    读取端对得上，也顺带避开 `PERIOD_SEC` 里没有 15m 的 KeyError。
    """
    period = source_period(period)
    from .updater import latest_day

    end = latest_day(closed_only=False)
    hard_start = window_start(years, days)
    # 免费账户只能取最近一段，补历史缺口那段会拿到同一批数据、白跑一倍请求
    free_mode = not can_download(api)
    # 日线日历（进程缓存，0.2 秒）：判「库里中间缺没缺交易日」用
    cal = S.calendar()

    tail: list[tuple[str, date, date, str, str]] = []
    head: list[tuple[str, date, date, str, str]] = []
    factors: dict[tuple[str, str], pd.Series] = {}
    # 🔴 写库就按**本周期**对齐换月日：JM 日线 12-15 已切 jm2705，而小时线
    # 12-16 才切。若这里按全局表落因子，日线新下的那几根又会带 0.907785，
    # 下次补库把刚修好的 qfq 尾段重新写坏。
    try:
        with S.connect(read_only=True) as _fcon:
            for sym, ex in pairs:
                factors[(sym, ex)] = switch_series_via(_fcon, sym, ex, period)
    except Exception:                          # noqa: BLE001 - 读表失败退回原口径
        factors = {}
        for sym, ex in pairs:
            rec = S.load_switch(sym, ex)
            factors[(sym, ex)] = (adj_factor_series(rec) if len(rec)
                                  else pd.Series(dtype=float))
    for sym, ex in pairs:
        tq = main_symbol(sym, ex)
        last = S.last_dt(sym, ex, period)
        first = S.first_dt(sym, ex, period)
        if last is None:
            tail.append((tq, hard_start, end, sym, ex))
            continue
        # 起点 = 「现有数据到哪儿了」→ 从那儿补到现在。一句话就够：
        # 🔴 起点**不能**拿回溯区间去夹（老写法 `max(hard_start, last-3d)`）。
        # 定时任务固定 `days=1`，`hard_start` 就是昨天；库尾要落后了（IF 的 5m
        # 停在 11-10），夹出来就是「从 11-16 开始补」，中间 11-11~11-13 那一截
        # **永远补不上**，而日志每天照样报「+14 行」，看着像正常增量
        # （2026-11-17 的现场）。
        tail_start = (last - timedelta(days=3)).date()
        # 库尾之前**中间**缺的那几天同理：从最早缺的那天补到现在，一次就够，
        # 顺带把尾巴也接上。不这么做的话（实测 11-02 全库 31 个品种都缺那一天），
        # 策略端会一直判「K 线缺交易日」而不交易，比补一遍严重得多。
        miss = S.miss_days(sym, ex, period, cal)
        if miss:
            tail_start = min(tail_start, miss[0])
        tail.append((tq, tail_start, end, sym, ex))
        # 头段：库里最早那根比回溯区间晚，说明前面那段从来没下过。早期版本用两年
        # 窗口跑过一轮，之后增量只看 last_dt，于是那几年永远补不上 —— RB 的 1h
        # 就这样停在 2024-10，每次日志还显示「+14 行」像正常增量。
        if first is not None and not free_mode:
            head_end = (first - timedelta(days=1)).date()
            if head_end > hard_start + timedelta(days=1):
                head.append((tq, hard_start, head_end, sym, ex))

    out: dict[str, int] = {}
    first_seen: dict[str, pd.Timestamp] = {}
    chunk = max(1, int(max_parallel))

    def run(batch: list[tuple[str, date, date, str, str]], label: str, report: bool) -> None:
        frames = download_many(
            api, [(t, s, e) for t, s, e, _, _ in batch], period, tq_root(),
            label, max_parallel=chunk,
        )
        with S.connect() as con:
            for tq_sym, _s, _e, sym, ex in batch:
                key = f"{sym}_{ex}"
                df = frames.get(tq_sym)
                if df is None or df.empty:
                    out.setdefault(key, 0)
                    if report and on_row is not None:
                        on_row(key, out[key], first_seen.get(key))
                    continue
                # 尾根**正在走**的那根也写进去（用户 2026-12-03 要求：「手动补和
                # 定时补都要补到 T 时刻」）。库尾停在上一根的样子就是「补过了，
                # 今天还是没有」—— 盘中补完尤其明显。
                #
                # 为什么这次不会重演 11-02 那次事故（53 个品种的日线被写成半根，
                # 收盘价差 316 点、量只有一半，而且永久留在库里）：现在的增量
                # 起点是 `last - 3 天`，**尾巴每轮都在重下范围内**，写入又是
                # `INSERT OR REPLACE` ⇒ 下一轮就被完整值覆盖。当年是「增量只追加
                # 更晚的」，才谁都修不好。
                #
                # 🔴 但必须留标记：半根的 close/volume 是快照，收盘之后没法再用
                # 时间判它是否完整（`is_unfinished` 事后一律 False）。标记由读取端
                # `load_main` 消费，把尾根切掉再算信号/回测。判据仍走 `barclock`。
                from ttrade import barclock

                partial_at = None
                tail_dt = pd.Timestamp(df["dt"].iloc[-1])
                if barclock.is_unfinished(tail_dt, sym, ex, period):
                    partial_at = tail_dt
                df["adj_factor"] = factor_at(factors[(sym, ex)], trading_days(df["dt"]))
                n = S.upsert_bars(con, sym, ex, period, df)
                # 每轮都写（`None` 就是清空）：这轮尾巴已经走完，上一轮的标记
                # 必须跟着撤掉，否则读取端会白白切掉一根完整的 bar。
                S.mark_partial(con, sym, ex, period, partial_at)
                # 「这段是谁写进来的」：用户 2026-12-10 发现库里凭空多出 IM 12-10
                # 的数据，查下来是研究页「启动实时」补历史时写的。写入本身有用、
                # 保留，但要能回答「哪来的」—— 一行 meta 的事。
                try:
                    S.mark_written_by(con, sym, ex, period, who,
                                      df["dt"].iloc[-1])
                except Exception:      # noqa: BLE001 - 标记失败不该打断补数
                    pass
                # 上面那行只覆盖本次新下的 bar；切换表一变，历史段的因子也跟着变
                # （新 ratio 要乘到全部历史上）。这里整段重刷一遍，自愈。
                # 先对齐换月点：天勤的映射和序列偶尔差一个交易日，因子要跟序列走。
                realign_switch(con, sym, ex)
                refresh_factors(con, sym, ex, period)
                out[key] = out.get(key, 0) + n
                dt0 = df["dt"].iloc[0]
                if key not in first_seen or dt0 < first_seen[key]:
                    first_seen[key] = dt0
                if report and on_row is not None:
                    on_row(key, out[key], first_seen[key])

    # 头段先跑：补历史缺口。这一段不回调 —— 同一个品种稍后还会跑尾段，
    # 回调两次会让调用方的「第几个品种」计数翻倍。
    for i in range(0, len(head), chunk):
        if cancel is not None and cancel():
            return out
        run(head[i : i + chunk], f"MAIN_{period}_head", report=False)
    for i in range(0, len(tail), chunk):
        # 只在批次之间检查：一批 8 个品种正在飞，掐断它们只会留下一堆半截文件
        if cancel is not None and cancel():
            break
        run(tail[i : i + chunk], f"MAIN_{period}", report=True)

    # 写完日线就把日历缓存作废。日历（`S.calendar()`）是从 1d 表推的、按天缓存，
    # 而 GUI 一开一整天不重启：缓存里没有今天 ⇒ 接着补 1h/5m 时
    # `miss_days()` 认不出「今天这一天该有数据却没补上」，洞检测静默失效，
    # 策略端那条缺口闸也一起失灵。定时任务把 1d 排在第一个，就是让这里先刷新。
    if period == "1d":
        try:
            S.calendar(refresh=True)
        except Exception:  # noqa: BLE001
            pass

    # ---- 补完对账：**「+N 行」不等于「补全了」** ----
    # 2026-11-17 的现场：IF 的 5m 停在 11-10，每日任务只往后接，中间那几天
    # 永远补不上，日志却天天显示「+14 行」。修了增量口径之后新洞不会再产生，
    # 但**已经存在的洞**必须报出来 —— 否则用户看到「补完了」继续让策略跑，
    # 指标跨断口算，信号和回测对不上，还完全无痕。
    if on_note is not None:
        try:
            cal = S.calendar()
            cov = S.coverage(period)
            holes: list[tuple[str, str, int]] = []
            for sym, ex in pairs:
                lo, hi, n = cov.get((sym, ex), (None, None, 0))
                if lo is None or not cal:
                    continue
                want = [d for d in cal if lo <= d <= min(hi, max(cal))]
                if len(want) > n:
                    holes.append((sym, ex, len(want) - n))
            if holes:
                holes.sort(key=lambda x: -x[2])
                shown = "、".join(f"{s}_{e}(缺{k}天)" for s, e, k in holes[:6])
                more = f"……共 {len(holes)} 个品种" if len(holes) > 6 else ""
                on_note(
                    f"{period} 仍缺交易日：{shown}{more}。"
                    "增量补不上这些洞（只往库尾接），请在界面选「近 1 年」重跑一次该周期"
                )
        except Exception:  # noqa: BLE001
            # 对账失败不该让「已经补进去的数据」跟着报错
            pass
    return out


def switch_stamp(sym: str, ex: str) -> str:
    """切换表「上次算过」的元数据键。"""
    return f"switch_at::{sym}_{ex}"


def switch_fresh(sym: str, ex: str, days: int = 1) -> bool:
    """切换表「最近算过」吗 —— 默认同一品种一天之内不重算。

    判据是**上次计算时间**，不是「最后一次换月日期」：低流动性品种可能两个月才
    换一次月，按后者判断会让它们每次重跑都白跑一遍（78 个品种里 28 个中招）。

    老数据没有时间戳（加这一列之前算的），补一个今天的，之后就走日期判断。
    """
    ts = S.meta_get(switch_stamp(sym, ex))
    if ts:
        try:
            return (pd.Timestamp.today().normalize() - pd.Timestamp(str(ts))).days < days
        except (ValueError, TypeError):
            pass
    if len(S.load_switch(sym, ex)) == 0:
        return False
    S.meta_set(switch_stamp(sym, ex), str(date.today()))
    return True


def apply_switch(api, sym: str, ex: str, rec: pd.DataFrame,
                 precise: bool = False) -> tuple[int, int]:
    """把从天勤推导出的切换记录并进已有表，**只给新出现的换月算 ratio**。

    「新」按 `(旧合约, 新合约)` 认，**不按日期认**：`realign_switch()` 会把切换日
    挪一天去对齐真实的跳空位置，按日期比就会把同一次换月再当成新的插一条 ——
    两条都留在表里，复权因子就把它连乘两遍，价格在换月处凭空跳 3%。

    只补新的，是因为这一步唯一贵的活儿在 `fill_ratio()`：每条记录要取新旧两个
    合约的 K 线（一个品种几十次请求）。全量重算 78 个品种要半小时，只算新换月
    通常几秒 —— 定时任务每天能不能跑得起，全看这一点。

    返回 (新增到表里的条数, 取不到价格而丢掉的条数)。后者不是 0 说明那几次换月
    的价格在本地取不到（合约刚上市 / 已摘牌太早），复权会在那里断一截。
    """
    if rec is None or rec.empty:
        return 0, 0
    known = S.load_switch(sym, ex)
    have: set[tuple[str, str]] = set()
    if len(known):
        have = {(str(a), str(b)) for a, b in zip(known["old_tq"], known["new_tq"])}
    mask = [(str(a), str(b)) not in have for a, b in zip(rec["old_tq"], rec["new_tq"])]
    fresh = rec[mask].reset_index(drop=True)
    if fresh.empty:
        return 0, 0
    # 缓存只在**一个品种内**复用：合约名自带品种前缀，跨品种根本命中不了，
    # 留着只会白占内存（78 个品种各几十个合约，5m 口径下能吃掉几百 MB）
    filled = fill_ratio(api, fresh, {}, "5m" if precise else "1d")
    if len(filled):
        with S.connect() as con:
            S.upsert_switch(con, sym, ex, filled)
    return len(filled), len(fresh) - len(filled)


def update_switch(api, pairs: list[tuple[str, str]], days: int = 1,
                  force: bool = False, precise: bool = False,
                  only_empty: bool = False, on_row=None,
                  cancel=None) -> dict:
    """从天勤**下载并刷新**主力切换表 —— 已有的表也会更新。

    跟 `ensure_switch()` 的区别就在这一句：那个只给**空表**补一张，已经算过的表
    永不刷新。于是最后一次算完之后新发生的换月再也进不来，`adj_factor` 停在旧
    口径上，主连序列在换月处留一根假跳空（JD 2026-11-17 从 jd2612 换到 jd2701，
    表里还停在 10-12，前复权图上就是当天 09:00 一根 −10%）。

    `days`：同一品种多久之内不重算，默认 1 天。`fetch_switch()` 是批量接口
    （30 个品种一个请求，78 个品种 3 个请求），本身很便宜；限流是为了不重复
    做同一件事，不是怕慢。`force=True` 无视它（手动点「开始补充」用，用户按下去
    就是想要最新的）。

    `only_empty=True` 退回「只补空表」的老语义，给 `ensure_switch()` 用。

    返回统计：`checked` 实际处理品种数、`added` 新增换月条数、`touched` 有新换月
    的品种数、`skipped` 因较新跳过、`empty` 天勤没给映射、`failed` 取不到换月价。
    调用方拿 `added` 决定要不要接着 `refresh_all()` 把因子刷到历史上。
    """
    st: dict = {"checked": 0, "added": 0, "touched": 0, "skipped": 0,
                "empty": [], "failed": []}
    todo: list[tuple[str, str]] = []
    for sym, ex in pairs:
        if only_empty:
            if len(S.load_switch(sym, ex)):
                st["skipped"] += 1
                continue
        elif not force and switch_fresh(sym, ex, days):
            st["skipped"] += 1
            continue
        todo.append((sym, ex))
    if not todo:
        return st

    maps = fetch_switch(api, todo)
    for sym, ex in todo:
        if cancel is not None and cancel():
            break
        key = f"{sym}_{ex}"
        df = maps.get(key)
        if df is None or len(df) < 2:
            # 天勤没有这个品种的历史主力映射（本地池子里有几个对不上的假合约）。
            # 时间戳照样写，否则每天都要把同一批再问一遍。
            st["empty"].append(key)
            S.meta_set(switch_stamp(sym, ex), str(date.today()))
            continue
        n_new, n_lost = apply_switch(api, sym, ex,
                                     switch_records(df, sym, ex), precise)
        S.meta_set(switch_stamp(sym, ex), str(date.today()))
        st["checked"] += 1
        st["added"] += n_new
        if n_new:
            st["touched"] += 1
        if n_lost:
            st["failed"].append(key)
        if on_row is not None:
            on_row(key, n_new)
    return st


def ensure_switch(api, pairs: list[tuple[str, str]], on_row=None) -> int:
    """只给**还没有切换表**的品种补一张，返回补了几个。

    留着是给老调用点用的：新代码一律走 `update_switch()`，它连已有的表一起刷新。
    界面第一次补分钟线时曾经必须先走这一步 —— `write_main_many` 用切换表算复权
    因子，表空了 `adj_factor` 全是 1.0，价格看着正常、复权全错。
    """
    return update_switch(api, pairs, only_empty=True, on_row=on_row)["checked"]


def refresh_all(pairs: list[tuple[str, str]], on_msg=None) -> tuple[int, int]:
    """对齐换月点 + 按当前切换表重刷所有品种、所有已落库周期的复权因子。

    两步都必须做：

    1. **对齐**：天勤的每日主力映射和主连 K 线偶尔差一个交易日（LH 27 次换月里
       20 次如此），切换日要挪到序列真正跳空的那天；
    2. **重刷**：新 ratio 要乘到**全部历史**上，而 K 线表里的 `adj_factor` 只是
       上次写库时的快照。不刷的话切换表补全了历史价格却没动 —— CJ、LH 曾整段
       停在 1.0。

    纯本地计算，78 个品种秒级完成。返回 (校正的换月日数, 刷新的品种周期数)。
    """
    moved = touched = 0
    with S.connect() as con:
        # 先删重复换月记录：同合约对比率写相邻两天会让因子连乘两遍（A_DCE 实测
        # 8 组、0.86% 假跳空）。删完下面逐周期重刷因子就会用干净的表。
        clean_duplicate_switches(con)
        for sym, ex in pairs:
            periods = sorted(S.periods_of(sym, ex, con=con))
            if not periods:
                continue
            k = realign_switch(con, sym, ex)
            if k:
                moved += k
                if on_msg is not None:
                    on_msg(f"{sym}_{ex}: 校正 {k} 个换月日")
            for period in periods:
                if refresh_factors(con, sym, ex, period):
                    touched += 1
    return moved, touched


def update_main(symbol: str, exchange: str, period: str = "5m",
                years: int = MAIN_YEARS, on_row=None,
                who: str = "download") -> int:
    """补齐一个品种的历史，自己开会话、用完就关。

    界面在「选中品种 + 周期」之后调它把本地缺口补上，再交给实时推送。
    断线时抛异常由调用方决定要不要重试 —— 这里不吞。

    `period` 传目标周期即可（15m / 2h 都行），下载时按源周期补：1h 以下（不含
    1h）补 5m，1h 到日线之间补 1h，再由 `tqdata.load_main` 合并成目标周期。
    """
    sess = Session()
    try:
        got = write_main_many(sess.get(), [(symbol, exchange)], period, years,
                              on_row, who=who)
    finally:
        sess.close()
    return int(got.get(f"{symbol}_{exchange}", 0))
