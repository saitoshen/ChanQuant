"""实盘数据就绪检查 / 自动补全 / 日内衍生列现算。

## 为什么要有这一层

实盘引擎以前只做两件事：订主连 K 线、把本地衍生 CSV 挂到 df 上。于是三种
「看着在跑、其实是死的」：

1. 本地日线停在几天前，没人补；
2. 期限结构 / 期权 IV 的 CSV 停在几天前，`_check_aux_fresh` 只写一行日志，
   展期 / 期权因子照用旧快照；
3. 分钟 / 小时级策略要的展期、IV 只有**日频**快照，日内那一段根本没有值
   （`roll_intra` 靠分钟级真实合约，IV 靠期权实时报价）。

这里把「用到什么 → 够不够新 → 不够怎么补 → 日内怎么现算」集中在一处：

- `needed_aux()`：按因子名判定要不要期限结构 / 期权；
- `freshness()`：行情、展期、IV 三末日对照上一交易日；
- `supplement()` / `SupplementThread`：后台补日线、真实合约、重算展期 / IV；
- `watch_symbols()`：日内需要的真实合约 / 期权合约清单（交给行情源订阅）；
- `LiveAux`：用订阅到的实时报价现算 `roll_intra` 和 IV 摘要，覆盖到当前 bar。

所有联网 / 写库动作都在后台线程且吞掉异常 —— 补数据失败不该把策略打死，
但会在日志里说清楚缺什么。
"""

from __future__ import annotations

import os
import threading
import time
from datetime import date, timedelta

import numpy as np
import pandas as pd

#: 展期族：读 `data_futures_aux/<SYM>.csv` 的 c/o3/o6 列，读不到就没值
ROLL_PREFIXES = ("roll_", "near_oi_share")
#: 期权族：读 `iv_*` / `pcr` / `skew` / `curv`，`roll_intra` 例外（它走真实合约）
OPT_PREFIXES = ("iv_", "pcr", "skew", "curv", "opt_")


def need_live_opt(period: str, factor_keys, trigger_keys=()) -> bool:
    """**必须靠盘中期权报价现算**的因子组合：只有「不粗于 1h + IV 档仍是 1h」。

    2026-12-11 用户把期权订阅规则定死了：

    > 日线级别的期权因子，就没有必要订阅期权合约了，只需要同样的下载和计算来
    > 补充就可以了。1h 级别的期权因子，判断下是不是过去一段时间 1h 数据断更了？
    > 断更了就退档到日线级别，那也按照日线的同样下载处理即可，记得如果已经有
    > 昨日的日线期权因子就是和展期因子一样，连下载都不需要了。只有一种情况需要
    > 订阅，就是用 1h 级别以下的期权因子，而且 1h 期权因子的值没有断更的情况下。

    拆成三条判据（全部满足才订阅）：

    1. 这一族因子真的用到期权（`needed_aux()["opt"]`）；
    2. 行情周期**不比 1h 更粗**（`1m` / `3m` / `5m` / `10m` / `15m` / `30m`
       **以及 `1h` 本身**）。`2h` / `4h` / 日线及以上不订 —— 那些周期一根 bar
       本来就跨过整个 1h，用 1h 档快照就够。
       🔴 「1h 本身也算」（2026-12-11 用户明确纠正）：1h 策略如果 1h 档在更，
       盘中那根活 bar 现算出来的 IV 比「上一根 1h 快照」新 —— 该订就订。
    3. `iv_tier_of(period, symbol) == "1h"` —— 也就是 1h 档**没断更**、没退到 1d。
       1h 档停更了就只能吃日频，订阅也没意义。

    注意判据 3 需要品种名（期权库按品种查覆盖），所以签名里带 `symbol`。
    """
    if not needed_aux(period, factor_keys, trigger_keys).get("opt"):
        return False
    p = str(period or "1d").split("@")[0]
    if p not in ("1m", "3m", "5m", "10m", "15m", "30m", "1h"):
        return False                      # 2h/4h/日线及以上不订阅
    return True                           # 档位判定由调用方用 iv_tier_of() 补


def need_live_opt_tier(period: str, symbol: str, factor_keys,
                       trigger_keys=()) -> bool:
    """`need_live_opt()` 的完整版：连期权库覆盖一起判（要开 DuckDB，会慢一点）。"""
    if not need_live_opt(period, factor_keys, trigger_keys):
        return False
    from ttrade import auxdata

    try:
        return auxdata.iv_tier_of(period, symbol) == "1h"
    except Exception:                                   # noqa: BLE001
        return False


def needed_aux(period: str, factor_keys, trigger_keys=()) -> dict[str, bool]:
    """这批因子在 `period` 上要哪些衍生数据源（**只回答「要不要这份数据」**）。

    因子 id 可能带周期后缀（`roll_main_oi@1d_tq`），比较前先剥掉。

    🔴 这里的 `"curve": True` **不等于**「要订阅真实合约」。要订阅的只有
    `need_live_curve()` 那一族（日内漂移）—— 见那里的说明。
    """
    keys = [str(k) for k in list(factor_keys or []) + list(trigger_keys or [])]
    keys = [k.split("@", 1)[0] for k in keys if k]
    return {
        "curve": any(k.startswith(ROLL_PREFIXES) or k == "near_oi_share"
                     for k in keys),
        "opt": any(k.startswith(OPT_PREFIXES) for k in keys),
    }


def need_live_curve(period: str, factor_keys, trigger_keys=()) -> bool:
    """**必须靠盘中真实合约报价**才算得出来的展期因子：只有 `roll_intraday`。

    为什么单独拎出来（2026-12-11 用户）：
    「启动实时有展期因子的策略，其实有做展期因子的值，就是说展期因子日频够用了，
    但是这个策略还是去订阅真实合约，这是浪费了 …… 只有一个展期日内漂移的因子
    用到日内展期数据，这个要区分下」

    其余 22 个展期族因子（`roll_yield` / `roll_annual` / `roll_change` /
    `*_o3` / `*_o6` / `roll_main_*` / `term_slope` / `near_oi_share` …）读的都是
    **日频快照**（`data_tq/curve/*.csv` 里 D-1 那一行），昨天的值已经有了，
    订阅真实合约只是白烧订阅名额和 CPU。

    `roll_intra`（`roll_intraday` 读它）虽然也是从 `curve` CSV 读，但那一列是
    **当天**第一根到收盘的价差漂移 —— 不订阅就只能拿到 D-1 的，盘中那根会滞后
    一整天，正是它需要现算。
    """
    if not is_intraday(period):
        return False
    keys = [str(k) for k in list(factor_keys or []) + list(trigger_keys or [])]
    keys = [k.split("@", 1)[0] for k in keys if k]
    return any(k == "roll_intraday" or k == "roll_intra" for k in keys)


def is_intraday(period: str) -> bool:
    """比日线更细就要日内更新（含 `1h` / `5m` / `15m`…）。

    日线级（含两套合成周期 2d/1w、2d_tq/1w_tq）都不做日内订阅。
    """
    return str(period or "1d").split("@")[0] not in (
        "1d", "1d_tq", "2d", "1w", "2d_tq", "1w_tq", "1mo")


def prev_trading_day(today=None) -> date:
    """上一个交易日。优先用库日历，取不到就退到「昨天，跳过周末」。"""
    try:
        from ttrade import tqstore

        cal = tqstore.calendar()
        if cal:
            ref = pd.Timestamp(today or date.today()).normalize().date()
            past = [d for d in cal if pd.Timestamp(d).date() < ref]
            if past:
                return max(past)
    except Exception:                                   # noqa: BLE001
        pass
    d = pd.Timestamp(today or date.today()).normalize().date() - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def _last_date(x) -> date | None:
    if x is None:
        return None
    try:
        if isinstance(x, pd.DataFrame):
            if x.empty:
                return None
            x = x.index[-1]
        return pd.Timestamp(x).normalize().date()
    except Exception:                                   # noqa: BLE001
        return None


def _daily_csv_last(sym: str, ex: str) -> date | None:
    """Tushare 日线 CSV 的末日（主连日线的另一份权威来源）。"""
    try:
        from .paths import data_dir

        path = os.path.join(data_dir("cn"), f"{sym}_{ex}.csv")
        if not os.path.exists(path):
            return None
        tail = pd.read_csv(path, usecols=["date"]).tail(1)
        return _last_date(tail["date"].iloc[0]) if len(tail) else None
    except Exception:                                   # noqa: BLE001
        return None


def freshness(sym: str, ex: str, need: dict[str, bool],
              source: str | None = None) -> dict:
    """行情 / 展期 / IV 三末日 + 缺哪几样。只读，不发网络请求。

    `source` 决定检查哪一份衍生数据：Tushare 周期查 `data_futures_aux/`，
    天勤周期（含实盘）查 `data_tq/curve/` + 期权库。不传 = 旧行为（Tushare），
    兼容老调用。两个源严格分开，不能拿一家的末日判断另一家新不新。
    """
    want = prev_trading_day()
    out: dict = {"want": want, "price_1d": None, "curve": None, "opt": None,
                 "stale": []}
    try:
        from ttrade import tqstore

        out["price_1d"] = _last_date(tqstore.last_dt(sym, ex, "1d"))
    except Exception:                                   # noqa: BLE001
        pass
    csv_last = _daily_csv_last(sym, ex)
    if csv_last is not None:
        out["price_1d"] = (csv_last if out["price_1d"] is None
                           else max(out["price_1d"], csv_last))
    try:
        from ttrade import auxdata

        aux = auxdata._default_dir()
        if need.get("curve"):
            out["curve"] = _last_date(auxdata.load_curve(aux, sym, ex, source))
        if need.get("opt"):
            out["opt"] = _last_date(auxdata.load_opt(aux, sym, ex, "1d",
                                                    source=source))
    except Exception:                                   # noqa: BLE001
        pass
    for k in ("price_1d", "curve", "opt"):
        if k == "curve" and not need.get("curve"):
            continue
        if k == "opt" and not need.get("opt"):
            continue
        if out[k] is None or out[k] < want:
            out["stale"].append(k)
    return out


def supplement(sym: str, ex: str, need: dict[str, bool], progress=None,
               global_aux: bool = True) -> dict:
    """联网补齐日线与衍生数据。慢，必须放后台线程调用。

    `updater.update_futures` 只补这一条品种（新增 `symbols` 过滤），随后用天勤
    真实合约重算展期、用期权库重算 IV。某一步失败不阻断后面的步骤，结果里逐项
    写明原因，由调用方打日志。

    `global_aux=False` 只跳**Tushare 那条全市场 aux**（`update_aux` 扫的是全市场
    的交易日，一次就把所有品种都补了），天勤那条按品种的展期 / 期权照样跑。
    补数线程按品种排队，几十个品种各跑一遍全市场 aux 纯属白烧 —— 见
    `SupplementThread.submit`（2026-12-08）。默认 True 保持老调用 / 自检的口径。
    """
    # 🔴 按数据源分流（2026-11-25）：tushare 那条链写 data_futures_aux/，天勤那条
    # 写 data_tq/（curve + 期权库）。两套严格分开，不传 source 时两套都补（兼容
    # 老调用）。绝对不能用一家的补数结果去填另一家的缺。
    src = need.get("source") or "both"
    out: dict = {"symbol": f"{sym}_{ex}", "source": src,
                 "price": "", "price_tq": "", "curve": "", "opt": ""}
    # K 线历史只有天勤能补（2026-11-30 用户）：CTP / 融航是柜台行情，只给实时
    # tick，根本没有历史；把它们的序列写进 data_tq 等于用另一家的价污染主连库。
    # `price_tq=True` 是实盘专用的「补主连 K 线」通道，走 tqfetch 自己的会话，
    # 和当前选的行情源**无关**。仍保留老的 `price` 给数据管理页（Tushare 日线）。
    if need.get("price_tq"):
        try:
            from ttrade import tqfetch

            n = tqfetch.update_main(sym, ex,
                                    need.get("price_period") or "5m",
                                    who="live")
            out["price_tq"] = f"+{n} 根（天勤主连）"
        except Exception as exc:                        # noqa: BLE001
            out["price_tq"] = f"失败：{type(exc).__name__}: {str(exc)[:100]}"
    if need.get("price") is not False and not need.get("price_tq"):  # 默认补日线
        try:
            from ttrade import updater

            r = updater.update_futures(symbols=[f"{sym}_{ex}"], range_key="1m",
                                       progress=progress)
            out["price"] = f"+{r.added} 根，错误 {r.failed}"
        except Exception as exc:                        # noqa: BLE001
            out["price"] = f"失败：{type(exc).__name__}: {str(exc)[:100]}"
    # Tushare 那条链：update_aux 写 data_futures_aux 的展期 CSV + opt_*.csv
    #
    # 🔴 这是**全市场**操作（`update_aux` 一次把所有品种、所有缺的交易日都补掉），
    # 不是「补这一个品种」。补数线程按品种排队，几十个品种各来一遍 = 几十遍全市场
    # 扫描（2026-12-08 实测：每遍光凑交易日历就 1.64s，还带 CSV 重写）。
    # 所以由调用方按**批**决定跑不跑：`global_aux=False` 时直接跳过，天勤那条
    # 按品种的展期 / 期权不受影响。
    try:
        if src in ("tushare", "both") and (need.get("curve") or need.get("opt")):
            if not global_aux:
                out["aux"] = "本批已补过（全市场操作，按批跑一次）"
            else:
                from ttrade import updater

                res = updater.update_aux(
                    None, range_key="1y",
                    want_contracts=bool(need.get("curve")),
                    want_options=bool(need.get("opt")),
                    progress=progress)
                out["aux"] = f"补了 {getattr(res, 'days', 0)} 个交易日"
    except Exception as exc:                            # noqa: BLE001
        out["aux"] = f"失败：{type(exc).__name__}: {str(exc)[:100]}"
    sess = None
    # 天勤那条链：真实合约 → 展期 CSV（data_tq/curve），不碰 Tushare CSV
    try:
        if src in ("tq", "both") and need.get("curve"):
            from ttrade import tqcurve, tqfetch

            sess = sess or tqfetch.Session()
            api = sess.get()
            tqfetch.write_contracts(api, sym, ex, "1d", years=1, days=7)
            tqcurve.build_all([(sym, ex)], "1d")
            out["curve"] = "已重算"
    except Exception as exc:                            # noqa: BLE001
        out["curve"] = f"失败：{type(exc).__name__}: {str(exc)[:100]}"
    # 天勤期权库（data_tq/option.duckdb），不碰 Tushare opt_*.csv
    try:
        if src in ("tq", "both") and need.get("opt"):
            from ttrade import optfetch, tqfetch

            # 🔴 必须按品种过滤：不传 varieties 会对全市场 2974 条期权链逐条检查
            # （实测品种过滤能砍掉 98.3%），实盘后台补数会被它拖死。
            # 🔴 大小写两种都要传：variety_of() 对商品期权返回小写（rb/au/m），
            # 对中金所返回大写（IO/MO/HO）—— 只传小写会把股指期权全过滤掉。
            sess = sess or tqfetch.Session()
            varieties = list({sym.lower(), sym.upper()})
            optfetch.update(sess, periods=("1d", "1h"), varieties=varieties)
            out["opt"] = "已重算"
    except Exception as exc:                            # noqa: BLE001
        out["opt"] = f"失败：{type(exc).__name__}: {str(exc)[:100]}"
    finally:
        if sess is not None:
            try:
                sess.close()
            except Exception:                           # noqa: BLE001
                pass
    try:
        from ttrade import auxdata

        auxdata.clear_cache()
    except Exception:                                   # noqa: BLE001
        pass
    return out


class SupplementThread:
    """单例后台补数线程。同时只跑一个任务，重复请求合并，失败过 10 分钟再试。"""

    _inst: "SupplementThread | None" = None
    _lock = threading.Lock()

    @classmethod
    def get(cls) -> "SupplementThread":
        with cls._lock:
            if cls._inst is None:
                cls._inst = cls()
            return cls._inst

    def __init__(self) -> None:
        self._q: list[tuple[str, str, dict, bool]] = []
        self._busy = False
        self._last: dict[str, float] = {}
        self._log = None
        #: 上一次跑「全市场 aux」的时刻（monotonic）。见 `submit` 里的说明。
        self._aux_at = 0.0

    def submit(self, sym: str, ex: str, need: dict[str, bool], log=None) -> bool:
        # key 带上 source：同一品种 Tushare / 天勤是两条独立链路，各自节流，
        # 否则第二个源会被第一个源的 10 分钟窗口吞掉，永远补不了。
        # 天勤补 K 线和 Tushare 补日线是两条独立链路，节流也必须分开
        key = (f"{sym}_{ex}#{need.get('source') or 'both'}"
               f"#{'tqp' if need.get('price_tq') else ''}")
        now = time.monotonic()
        if now - self._last.get(key, 0.0) < 600:
            return False
        self._last[key] = now
        if log is not None:
            self._log = log
        # 🔴 「全市场 aux」按**批**跑一次（2026-12-08）：`update_aux` 一次就把
        # 所有品种、所有缺的交易日都补了，跟具体是哪个品种无关。原来每个品种
        # 各跑一遍，几十个品种就是几十遍全市场扫描（每遍 1.64s 起步，还带 CSV
        # 重写）。这里给排队项打个标记，只有「距上次 ≥10 分钟」的那一条才做；
        # 天勤那条按品种的展期 / 期权仍然每条都做（它真的只补这一个品种）。
        want_global = bool(need.get("curve") or need.get("opt")) \
            and need.get("source") in (None, "tushare", "both")
        batch_aux = False
        if want_global and now - self._aux_at >= 600:
            self._aux_at = now
            batch_aux = True
        self._q.append((sym, ex, dict(need), batch_aux))
        if not self._busy:
            self._busy = True
            threading.Thread(target=self._run, daemon=True,
                             name="live-data-supplement").start()
        return True

    def _run(self) -> None:
        while True:
            if not self._q:
                self._busy = False
                return
            sym, ex, need, batch_aux = self._q.pop(0)
            log = self._log
            try:
                r = supplement(sym, ex, need, global_aux=batch_aux)
                if log is not None:
                    log(f"{sym}_{ex}：数据补齐 {r}")
            except Exception as exc:                    # noqa: BLE001
                if log is not None:
                    log(f"{sym}_{ex}：数据补齐失败 "
                        f"{type(exc).__name__}: {exc}")


def watch_symbols(sym: str, ex: str, need: dict[str, bool],
                  period: str = "1d", max_options: int = 12,
                  source: str | None = None) -> dict[str, list[str]]:
    """日内因子要额外订阅哪些天勤合约。

    - 展期：期限结构表最后一天的 `c1_code` / `c2_code`（Tushare 格式）转成
      天勤格式；日内价差漂移必须有这两个真实合约的报价才算得出来；
    - 期权：最近两个到期月里离平值最近的若干档（再远没有流动性，订阅了也是
      白烧服务端订阅名额）。

    返回 `{"curve": [...], "opt": [...]}`。读库失败返回空表，不抛。

    `source` 决定从哪份展期表取远近月代码：实盘 / 日内现算一律天勤（`tq`），
    不能拿 Tushare 那份表的合约名去订阅天勤行情（两套合约代码和到期安排不同）。
    """
    out: dict[str, list[str]] = {"curve": [], "opt": []}
    try:
        from ttrade import auxdata, tqsdk_symbols as TS

        curve = auxdata.load_curve(auxdata._default_dir(), sym, ex,
                                   source or "tq")
        if need.get("curve") and not curve.empty and "c1_code" in curve.columns:
            row = curve.iloc[-1]
            for col in ("c1_code", "c2_code"):
                code = str(row.get(col) or "")
                if not code or code == "nan":
                    continue
                try:
                    out["curve"].append(TS.to_tq(code))
                except Exception:                       # noqa: BLE001
                    continue
    except Exception:                                   # noqa: BLE001
        pass
    try:
        from ttrade import optstore as OS

        if need.get("opt") and OS.exists():
            months = OS.list_months()
            if months is not None and not months.empty:
                m = months[months["variety"].astype(str).str.upper() == sym.upper()]
                m = m[m["expiry"] >= pd.Timestamp(date.today())]
                for _, r in m.sort_values("expiry").head(2).iterrows():
                    strikes = OS.list_strikes(str(r["variety"]),
                                              str(r["underlying"]), r["expiry"])
                    if strikes.empty:
                        continue
                    mid = float(pd.to_numeric(strikes["strike"],
                                              errors="coerce").median())
                    s = strikes.assign(
                        _d=(pd.to_numeric(strikes["strike"], errors="coerce") - mid).abs()
                    ).nsmallest(max_options, "_d")
                    out["opt"].extend(str(c) for c in s["contract"])
    except Exception:                                   # noqa: BLE001
        pass
    return out


def live_aux_snapshot(sym: str, ex: str, period: str, factor_keys,
                      spot: float = 0.0, wait: float = 1.5,
                      feed=None) -> dict:
    """**按需**订真实合约 / 期权合约，现算一份日内 aux（展期 / IV）。

    🔴 **只在「盘中那根活 bar」上用**（2026-12-11 用户）：
    「想起来了，这个补昨日数据是不需要订阅的，只需要下载来算好就行」

    所以调用方必须先过 `aux_stale_days()` —— 昨天（D-1）的日频快照缺了，
    正确动作是**下载**（`supplement()` 走天勤会话拉真实合约 / 期权再重算，
    不属于实时订阅），不是在这里现算。这里现算的语义只有一种：
    「今天这根还在走，昨天的快照已经有了，但盘中的变化要按当前 tick 更新」。

    🔴🔴 **只加不减、绝不释放**（用户同日明确）：
    「订阅了就不要释放，因为可能误操作释放了别的策略订阅的」

    所以这里**只调 `feed.request_quote()`，没有任何退订动作**。
    `request_quote` 天然幂等（同一合约重复请求不会多占名额），实盘的订阅因此
    不会被查看回测踩掉；查看回测关掉之后，这些订阅继续留给下一次复用，
    进程退出时随连接一起释放。

    返回 `LiveAux.snapshot()` 那份 dict（写进最后那根 bar 用）；拿不到报价
    返回空 dict —— 调用方据此保留日频快照，绝不因为现算失败把整列弄成 NaN。
    """
    from ttrade.market_feed import MarketFeed

    need = needed_aux(period, factor_keys)
    if not (need.get("curve") or need.get("opt")):
        return {}
    # 🔴 展期族里只有 `roll_intraday` 需要盘中真实合约报价；其余 22 个展期因子
    # 读的是日频快照（D-1 已经有了），不订阅（2026-12-11 用户：「只有一个展期
    # 日内漂移的因子用到日内展期数据」）。
    curve_live = need_live_curve(period, factor_keys)
    if not curve_live:
        need = dict(need)
        need["curve"] = False
    # 期权同理：只有「不粗于 1h（含 1h）+ 1h 档没断更」才现算（2026-12-11）
    if need.get("opt") and not need_live_opt_tier(period, sym, factor_keys):
        need = dict(need)
        need["opt"] = False
    if not (need.get("curve") or need.get("opt")):
        return {}
    if feed is None:
        try:
            feed = MarketFeed.get()
        except Exception:                               # noqa: BLE001
            return {}
    if feed is None:
        return {}
    watch = watch_symbols(sym, ex, need, period, source="tq")
    # 关掉 curve 之后 watch["curve"] 本来就是空的；这里再兜一道，
    # 防止 watch_symbols 内部的 need 字典被别处改过
    syms = (watch["curve"] if curve_live else []) + list(watch["opt"])
    if not syms:
        return {}
    aux = LiveAux()
    aux.set_watch(syms, watch["curve"] if curve_live else [])

    def _quotes() -> dict:
        out: dict = {}
        for s in syms:
            try:
                q = feed.peek_quote(s)
            except Exception:                           # noqa: BLE001
                q = None
            if q is not None:
                out[s] = q
        return out

    quotes = _quotes()
    if not quotes:
        # 一条报价都还没有 ⇒ 追加订阅（幂等、不释放），等第一笔
        for s in syms:
            try:
                feed.request_quote(s)
            except Exception:                           # noqa: BLE001
                pass
        deadline = time.monotonic() + max(0.0, float(wait))
        while time.monotonic() < deadline:
            time.sleep(0.1)
            quotes = _quotes()
            if len(quotes) >= min(2, len(syms)):
                break
    if not quotes:
        return {}
    try:
        return aux.snapshot(quotes, sym, ex, need, spot=float(spot or 0.0))
    except Exception:                                   # noqa: BLE001
        return {}


def aux_stale_days(sym: str, ex: str, need: dict[str, bool]) -> dict:
    """日频 aux 快照落后几天：`{"curve": n, "opt": n}`（缺的越大越旧）。

    🔴 判据用「昨天」：分钟 bar 用 D-1 快照是 PIT 要求，不是缺陷。所以
    `n <= 1` 算正常（昨天就有）；`n >= 2` 才是「昨天也缺」，这时该**下载**
    （`supplement()`），不是订阅现算（2026-12-11 用户：「这个补昨日数据是不
    需要订阅的，只需要下载来算好就行」）。

    返回的 dict 只含 `need` 里要求的项；快照整天缺（文件都没有）给 `999`。
    """
    from ttrade import auxdata

    want = prev_trading_day()
    out: dict = {}
    aux_dir = auxdata._default_dir()
    for k, loader in (("curve", lambda: auxdata.load_curve(aux_dir, sym, ex, "tq")),
                      ("opt", lambda: auxdata.load_opt(aux_dir, sym, ex, "1d",
                                                       source="tq"))):
        if not need.get(k):
            continue
        try:
            last = _last_date(loader())
        except Exception:                               # noqa: BLE001
            last = None
        if last is None:
            out[k] = 999
        else:
            out[k] = int((want - last).days)
    return out


def overlay_snapshot(df: pd.DataFrame, snapshot: dict, period: str) -> pd.DataFrame:
    """把一份现算快照写到**最后那根活 bar**，历史一律不碰。

    抽成独立函数是为了让研究页（不在 `PortfolioRunner` 里）能复用同一套 PIT
    约束：只写 `iloc[-1]`，不回写历史，日线级周期整段跳过。
    """
    if df is None or df.empty or not snapshot or not is_intraday(period):
        return df
    out = df
    for col, val in snapshot.items():
        if col not in out.columns:
            out[col] = np.nan
        try:
            out.iloc[-1, out.columns.get_loc(col)] = val
        except Exception:                               # noqa: BLE001
            pass
    return out


class LiveAux:
    """用订阅到的实时报价现算日内衍生列，覆盖到 df 的最后一根。

    保持 PIT：日线 / 分钟历史那一段仍是 `attach_for_period` 给的上一交易日快照，
    **只改当前正在走的那根**。合约开盘价按自然日在缓存里记一份，收工后不会串到
    下一天；换日时自动清掉。
    """

    def __init__(self) -> None:
        self.open_px: dict[str, tuple[date, float]] = {}
        self.quote_syms: list[str] = []
        # 展期只能拿「真实合约」的报价算：quote_syms 是 curve+opt 的扁平合并，
        # 期权合约混进前两位时，一旦真实合约还没报价，就会把期权价当远近月价，
        # 算出一个完全是噪声的 roll_intra。分开记一份，取价只认这一组。
        self.curve_syms: list[str] = []
        self.last: dict = {}

    def set_watch(self, syms: list[str], curve_syms: list[str] | None = None) -> None:
        self.quote_syms = list(dict.fromkeys(list(syms)))
        self.curve_syms = (list(dict.fromkeys(list(curve_syms)))
                           if curve_syms is not None else [])

    def _px(self, q) -> tuple[float, float]:
        # CTP 的 watch 给的是普通 dict（键名和天勤对象不同），天勤给的是活引用。
        # 两种都要能吃，不然选 CTP 当行情源时日内现算会永远拿到 0。
        def val(name: str, alt: str) -> float:
            if isinstance(q, dict):
                v = q.get(name, q.get(alt, 0))
            else:
                v = getattr(q, name, getattr(q, alt, 0))
            try:
                return float(v or 0)
            except (TypeError, ValueError):             # noqa: BLE001
                return 0.0

        return val("last_price", "last"), val("open_interest", "oi")

    def snapshot(self, quotes: dict, sym: str, ex: str, need: dict[str, bool],
                 spot: float = 0.0) -> dict:
        """算一份当前 tick 的衍生值。`quotes` 是 `{天勤合约: quote}`。

        `spot` 是标的现价（主连最新价）—— 期权 IV 反解必须用标的价当 F，
        绝不能用某个期权合约的报价（那是权利金，不是标的）。
        """
        today = date.today()
        out: dict = {}
        if need.get("curve"):
            # 🔴 只认 curve_syms（真实合约），别用扁平的 quote_syms —— 后者在
            # 期权因子同时启用时前两位可能是期权，拿期权价当远近月价会算出噪声。
            # 没显式给 curve_syms 的老调用（例如单测只订了真实合约）回退用全表。
            csyms = [s for s in (self.curve_syms or self.quote_syms) if s in quotes][:2]
            c = [quotes[s] for s in csyms]
            px = [self._px(q)[0] for q in c]
            if len(px) == 2 and min(px) > 0:
                now = px[0] / px[1] - 1.0
                opens = []
                for s, q in zip(csyms, c):
                    p = self._px(q)[0]
                    d0, p0 = self.open_px.get(s, (today, p))
                    if d0 != today or not (p0 > 0):
                        p0 = p
                    self.open_px[s] = (today, p0)
                    opens.append(p0)
                if min(opens) > 0:
                    out["roll_intra"] = now - (opens[0] / opens[1] - 1.0)
        if need.get("opt"):
            out.update(self._iv_snapshot(quotes, sym, ex, spot))
        self.last = out
        return out

    def _iv_snapshot(self, quotes: dict, sym: str, ex: str,
                     spot: float = 0.0) -> dict:
        """用期权实时报价反解近 / 次近两个到期月的 IV 摘要。"""
        try:
            from ttrade import optstore as OS, options as OP
        except Exception:                               # noqa: BLE001
            return {}
        if not OS.exists():
            return {}
        want: dict = {}
        try:
            meta = OS.load_meta(varieties=[sym])
            if meta.empty:
                return {}
            today = pd.Timestamp(date.today())
            meta = meta[pd.to_datetime(meta["expiry"]) > today]
            if meta.empty:
                return {}
            rows = []
            for exp, grp in meta.groupby("expiry", sort=True):
                sel = grp[grp["contract"].astype(str).isin(self.quote_syms)]
                if len(sel) < 4:
                    continue
                dte = int((pd.Timestamp(exp) - today).days)
                if not (OP.MIN_DTE <= dte <= OP.MAX_DTE):
                    continue
                # 🔴 F 必须是标的价（引擎传主连最新价）。原来这里从 quotes 里
                # 抓第一个报价当 spot —— 那是期权权利金（几十块），不是标的
                # （几千点），money=ln(K/F) 全部超出区间 ⇒ IV 恒算不出来。
                if not (spot > 0):
                    continue
                recs = []
                call_oi = put_oi = 0.0
                for _, r in sel.iterrows():
                    c = str(r["contract"])
                    if c not in quotes:
                        continue
                    px, oi = self._px(quotes[c])
                    k = float(r["strike"])
                    if not (px > OP.MIN_PRICE and k > 0):
                        continue
                    is_call = str(r["opt_class"]).upper().startswith("C")
                    if oi > 0:
                        if is_call:
                            call_oi += oi
                        else:
                            put_oi += oi
                    # 只用虚值：实值的时间价值太少，一个跳动就能让 IV 翻倍
                    if not ((k >= spot and is_call) or (k < spot and not is_call)):
                        continue
                    money = float(np.log(k / spot))
                    if abs(money) > OP.MONEY_BAND:
                        continue
                    iv = float(OP.implied_vol(np.array([px]), spot, np.array([k]),
                                              dte / 365.0,
                                              np.array([is_call]))[0])
                    if not (OP.IV_LO * 1.2 < iv < OP.IV_HI * 0.95):
                        continue
                    recs.append((money, iv, np.sqrt(max(oi, 1.0))))
                if len(recs) < 4:
                    continue
                moneys, ivs, ws = (np.array([x[i] for x in recs])
                                   for i in range(3))
                fit = OP.fit_smile(moneys, ivs, ws)
                if fit is None:
                    continue
                iv, skew, curv = (float(x) for x in fit)
                rows.append((dte, iv, skew, curv,
                             put_oi / call_oi if call_oi > 0 else np.nan,
                             len(recs)))
            rows.sort(key=lambda x: x[0])
            if not rows:
                return {}
            n, iv, skew, curv, pcr, cnt = rows[0]
            want = {"iv_near": round(iv, 4), "dte_near": n,
                    "skew": round(skew, 4), "curv": round(curv, 4),
                    "pcr": float(pcr), "n_opt": int(cnt)}
            if len(rows) > 1:
                want["iv_next"] = round(rows[1][1], 4)
                want["dte_next"] = rows[1][0]
        except Exception:                               # noqa: BLE001
            return {}
        return want

    def overlay(self, df: pd.DataFrame, period: str,
                need: dict[str, bool]) -> pd.DataFrame:
        """把当前 tick 的值写到最后一根（只写活 bar，历史一律不碰）。"""
        return overlay_snapshot(df, self.last, period)
