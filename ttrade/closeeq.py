"""昨收盘权益 —— 「当日盈亏 = 最新权益 − 昨收盘权益」里的那个基准。

## 为什么要有这个文件（2026-12-09 用户）

用户要求账户表加一列「昨收盘权益」，并把「当日盈亏」改成
「最新权益 − 昨收盘权益」。原来那列用的是**柜台给的昨结算**：

| 柜台 | 原来用的字段 | 口径 |
|---|---|---|
| 天勤 | `account.pre_balance` | **昨结算**权益（收盘后按结算价重算过） |
| CTP / 融航 | `TradingAccount.PreBalance` | 同上 |

两者都是「昨结算」，不是「昨收盘」。差别在**昨收 → 昨结算**那一段：那是
按结算价盯市的价差，属于昨天的钱，却被算进了今天的「当日盈亏」。用户要的是
「今天真正赚了多少」，所以基准换成**上一个交易日收盘那一刻的动态权益**。

## 为什么要落盘

收盘那一刻的权益没有任何柜台会保留 —— 过了一夜，`pre_balance` 就变成昨结算
了。所以只能在**收盘时自己记一份**：`take()` 在交易日切换时把当天最后一次看到
的动态权益写进 `last_close_equity.json`，第二天读出来当基准。

- 键是「账户名」，值是 `{"day": 收盘所属交易日, "equity": 权益, "at": 记录时刻}`；
- 只在**权益真的拿到**（> 0）时记 —— 没连上的账户不能拿 0 去覆盖上一份；
- 文件坏了/没有就退化成「柜台昨结算」，并在界面上标出来（`source` 字段），
  绝不把 0 当基准（那会把权益整个显示成当日盈亏）。

## 口径（写清楚，免得以后又串）

1. **交易日切换点**：按 `daylimit.trading_day()`，夜盘 20:00 起算下一个交易日。
   所以 21:00 夜盘一开，`take()` 就会把上一场（日盘收盘）的权益定格成
   「上一交易日收盘权益」，和新交易日的柜台 `pre_balance` 同一天，对得上。
2. **同一交易日重复 `take()`**：只**更新**、不回退 —— 盘中程序重启后再连上，
   拿到的仍是「今天收盘时」的最后一份（那之前都是今天、还没收盘）。
   唯一的例外是**跨交易日**：`day` 变了就换新值。
3. **没记过**（第一次用 / 那天程序没开）：退回柜台昨结算，并在 `source` 里
   写 `"pre_balance"`，界面在 tooltip 里说明。
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime

from ttrade.daylimit import trading_day
from ttrade.paths import user_dir

FILE_NAME = "last_close_equity.json"
REV = 1

#: 问天勤补一根日线的**总时间预算**（秒）。超时就放弃、退回品指数口径。
#: 12 秒够建连接 + 等首帧（实测 2~3 秒），又不至于在夜盘里被一个没行情的合约
#: 挂住 —— 这条路径是同步的，就挂在账户表刷新的调用栈上。
FETCH_BUDGET_SEC = 12.0

#: 本地具体合约日线「还算昨日收盘」的最大间隔（自然日）。周五收盘到下周一开盘
#: 是 3 天，国庆 / 春节长假会到 9 天 —— 取 10 天。超过就说明库停更了，那时宁可
#: 去问天勤（`_tq_fetch_close`），也不拿两周前的收盘冒充昨天。
STALE_DAYS = 10

_LOCK = threading.RLock()


def _path() -> str:
    return os.path.join(user_dir(), FILE_NAME)


def load() -> dict:
    """整份读出来：`{账户名: {"day": "YYYY-MM-DD", "equity": float, "at": iso}}`。"""
    with _LOCK:
        try:
            with open(_path(), encoding="utf-8") as fh:
                raw = json.load(fh)
        except Exception:          # noqa: BLE001 - 坏了就当没有，不能挡住界面
            return {}
    out = {}
    for name, row in (raw.get("accounts") or {}).items() if isinstance(raw, dict) else []:
        if not isinstance(row, dict):
            continue
        try:
            eq = float(row.get("equity") or 0.0)
        except (TypeError, ValueError):
            continue
        if eq <= 0 or not row.get("day"):
            continue
        out[str(name)] = {"day": str(row["day"]), "equity": eq,
                          "at": str(row.get("at") or "")}
    return out


def save(data: dict) -> None:
    """原子落盘。写失败**静默**（这只是个基准值，不能因为它让交易页报错）。"""
    payload = {"rev": REV, "accounts": data}
    path = _path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=1)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except OSError:
        pass


def close_equity(name: str, equity, pre_balance=0.0, day: str = "",
                 data: dict | None = None, snap_now: bool = False
                 ) -> tuple[float, str, bool]:
    """这一户的「昨收盘权益」以及它是怎么来的。

    返回 `(权益, 来源, 要不要落盘)`：

    - 来源 `"post_close"`：上一份记录是**上一个交易日**的 ⇒ 那就是昨收盘，直接用；
    - 来源 `"intraday"`：今天记过（同一交易日重启）⇒ 拿今天那一份当基准 ——
      今天还没收盘，所以它必然就是今天的收盘权益，等价；
    - 来源 `"snapshot"`：没有上一交易日的记录，退回柜台给的昨结算权益；
    - 来源 `"snapshot_now"`：没有记录、`snap_now=True`（收盘时程序才开），
      拿**此刻**的权益当基准 —— 近似，tooltip 里会说；
    - 来源 `"none"`：连柜台昨结算都没有 ⇒ 界面显示「—」，绝不当 0 用。

    🔴 记录语义（这是整个模块的关键）：文件里永远是「**最近一次收盘**那一刻
    的权益」。所以：

    - `今天` 和 `记录日` **不同** ⇒ 记的是上一个交易日收盘 ⇒ 先用它当基准，
      然后**换成今天这份**（下一拍就是同日更新了）；
    - 同一个交易日重复调用 ⇒ 只**更新**成最新值（就是今天的收盘权益），
      早上的值不能被留在文件里冒充收盘。

    `equity <= 0`（没连上 / 还没拿到资金）时**什么都不改**，也不落盘 ——
    否则一次断线就会把收盘记录冲成 0。
    """
    today = day or trading_day()
    book = load() if data is None else data
    try:
        eq = float(equity or 0.0)
    except (TypeError, ValueError):
        eq = 0.0
    old = book.get(name) or {}
    old_day = str(old.get("day") or "")
    old_eq = float(old.get("equity") or 0.0)
    should = False
    if eq > 0:
        # 先算出「基准」再用今天这份覆盖文件 —— 顺序不能反
        if old_eq > 0 and old_day == today:
            base, src = old_eq, "intraday"
        elif old_eq > 0 and old_day and old_day < today:
            base, src = old_eq, "post_close"
        elif old_eq > 0:
            base, src = old_eq, "intraday"      # 记录日比今天还新（时间被改过）
        else:
            base, src = 0.0, ""
        if old_day != today or eq != old_eq:
            row = {"day": today, "equity": eq,
                   "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
            if data is not None:
                data[name] = row
            should = True
        if base > 0:
            return base, src, should
    try:
        pre = float(pre_balance or 0.0)
    except (TypeError, ValueError):
        pre = 0.0
    if pre > 0:
        return pre, "snapshot", should
    if eq > 0 and snap_now:
        return eq, "snapshot_now", should
    return 0.0, "none", should


def day_profit(equity, base) -> float | None:
    """当日盈亏 = 最新权益 − 昨收盘权益。任一拿不到就返回 None（界面显示「—」）。"""
    try:
        eq = float(equity or 0.0)
        b = float(base or 0.0)
    except (TypeError, ValueError):
        return None
    if eq <= 0 or b <= 0:
        return None
    return eq - b


def prior_close_equity(equity, today_pnl, pre_balance=0.0) -> float | None:
    """昨日收盘权益 = 最新权益 − 柜台今日盈亏。

    柜台（天勤 / CTP / 融航）给的「今日盈亏」是按**昨结算**逐日盯市的，它把
    成交、手续费、平仓盈亏都算进去了 —— 倒推出来的「昨日收盘权益」比自己记
    一份权益更稳，也不怕程序昨天没开。

    拿不到今日盈亏时退回柜台昨结算权益 `pre_balance`（那至少是同一量级的钱，
    界面会标灰说明口径不同）；两个都没有返回 None。
    """
    try:
        eq = float(equity or 0.0)
    except (TypeError, ValueError):
        return None
    if eq <= 0:
        return None
    try:
        pnl = float(today_pnl)
    except (TypeError, ValueError):
        pnl = None
    if pnl is not None:
        return eq - pnl
    try:
        pre = float(pre_balance or 0.0)
    except (TypeError, ValueError):
        pre = 0.0
    return pre if pre > 0 else None


def prev_close_px_src(symbol: str, variety: str, day: str) -> tuple[float, str]:
    """`prev_close_px` 的带来源版本：`(收盘价, "contract" | "tq" | "variety" | "")`。

    界面要能看出这一腿的昨收到底是「本地精确值」还是「品指数兜底」（差一个
    基差），所以把走通的哪一级回传出来。实现就写在 `prev_close_px` 里，这里
    只做无来源的薄包装，免得两份逻辑漂移。
    """
    con = _tq_contract(str(symbol or ""), str(day or ""))
    px, px_day = _contract_close_before(con, day) if con else (0.0, "")
    if con and px > 0 and px_day and px_day >= _prev_trading_day(day):
        return px, "contract"
    if con:
        got = _tq_fetch_close(con, day)
        if got > 0:
            return got, "tq"
        if px > 0 and px_day and _gap_days(px_day, day) <= STALE_DAYS:
            return px, "contract"
    px2 = _variety_close(str(symbol or ""), str(variety or ""), str(day or ""))
    return (px2, "variety") if px2 > 0 else (0.0, "")


def _variety_close(symbol: str, variety: str, day: str) -> float:
    """品指数日线兜底（`data_futures/<品种>_<交易所>.csv`）。"""
    vari = str(variety or "")
    try:
        from ttrade import symbols_info

        if not vari:
            vari = symbols_info.contract_product(symbol)[0]
        ex = symbols_info.contract_product(symbol)[1]
        if not vari or vari.startswith("KQ"):
            return 0.0
        from ttrade import tqlive as TQ

        return float(TQ._last_daily_close_before(vari, ex or "", day) or 0.0)
    except Exception:              # noqa: BLE001 - 取不到就当没有
        return 0.0


def prev_close_px(symbol: str, variety: str, day: str) -> float:
    """这个**具体合约**在 `day` 之前最后一个交易日的收盘价（= 昨日收盘价）。

    用户 2026-12-09：本地库本来就有真实合约的日线（`contract_bars`），优先取它；
    本地还没下到昨天，就**直接从天勤补这一根**。顺序：

    1. `tqstore.contract_bars`（period=1d）里那根是不是**上一个交易日** ——
       是就直接用；
    2. 本地没有 / 停更 ⇒ 问天勤要这一根（`_tq_fetch_close`，带总时间预算）；
    3. 都不行才退回**品指数**日线（`_variety_close`），界面会标灰。

    为什么第 3 步要留着：轻量库没有 `contract_bars`、天勤当时连不上 —— 这时
    品指数虽然差一个基差，也比拿柜台昨结算强。取不到返回 0（调用方退回昨结算
    口径），不抛。
    """
    px, _src = prev_close_px_src(symbol, variety, day)
    return px


#: `(合约, 日期)` → 本地具体合约日线的收盘价。账户表 0.4 秒刷一拍，一天一次就够
_PX_CACHE: dict[tuple, float] = {}
#: 已经问过天勤的 `(合约, 日期)` —— 拿不到也不反复问
_FETCHED: set[tuple] = set()


def _tq_contract(symbol: str, day: str = "") -> str:
    """持仓行里的合约代码 → **天勤库里的写法** `RB2601.SHF`。

    两种入参都认：天勤的 `SHFE.rb2601` / 裸的 `rb2601`。`day` 是消歧用的参考
    日期 —— 郑商所的 3 位月份（`SA701`）在 2017 和 2027 是同一个字符串，
    不给日期就只能猜十年（`to_ts` 的注释里写着这条红线）。
    """
    raw = str(symbol or "").strip()
    if not raw:
        return ""
    try:
        from ttrade.tqsdk_symbols import contract_from_input, to_ts

        # `contract_from_input` 返回 `(天勤写法, 交易所)` 二元组
        tq, _ex = contract_from_input(raw, "")
        if not tq or "." not in tq:
            return ""
        return to_ts(tq, day or None) or ""
    except Exception:              # noqa: BLE001 - 认不出来就当没有
        return ""


def _tq_api_symbol(contract: str) -> str:
    """天勤**库**里的写法 `RB2601.SHF` → 天勤 **API** 的写法 `SHFE.rb2601`。

    🔴 这两套不能混用（2026-12-09 实测）：`contract_bars` 里存的是 Tushare 口径
    （`AG2702.SHF`），而 `get_kline_serial` 只认 `SHFE.ag2702` —— 拿错的直接报
    `contains non-existent instrument`。
    """
    s = str(contract or "").strip()
    if "." not in s:
        return ""
    head, tail = s.rsplit(".", 1)
    try:
        from ttrade.tqsdk_symbols import _TS_SUFFIX_REV

        ex = _TS_SUFFIX_REV.get(tail.upper(), "")
    except Exception:              # noqa: BLE001
        ex = ""
    if not ex:
        return ""
    return f"{ex}.{head.lower()}"


def _contract_close_before(contract: str, day: str) -> tuple[float, str]:
    """本地 `contract_bars`(1d) 里这个合约「严格早于 day」的最后一根：`(收盘, 日期)`。

    日期一起返回来，调用方要判断这根**够不够新**（库停更要转去问天勤）。
    查不到返回 `(0.0, "")`；轻量库没有 `contract_bars` 也一样，不抛。
    """
    key = (contract, day)
    if key in _PX_CACHE:
        return _PX_CACHE[key]
    got = (0.0, "")
    try:
        from ttrade import tqstore

        if not tqstore.exists():
            return got
        with tqstore.connect(read_only=True) as con:
            row = con.execute(
                "SELECT close, CAST(trading_day AS VARCHAR) FROM contract_bars"
                " WHERE contract=? AND period='1d'"
                "   AND CAST(trading_day AS VARCHAR) < ?"
                " ORDER BY dt DESC LIMIT 1",
                [contract, day],
            ).fetchone()
        if row and row[0]:
            got = (float(row[0]), str(row[1] or "")[:10])
    except Exception:              # noqa: BLE001 - 轻量库没有 contract_bars
        return got
    _PX_CACHE[key] = got
    return got


def _prev_trading_day(day: str) -> str:
    """`day` 的**上一个交易日**（YYYY-MM-DD）。用于判断本地那根够不够新。

    不查交易日历（`trading_days()` 要读库、代价不小，而且这条路径在 0.4 秒
    刷新的账户表上）：只按周末跳。节假日会让它算成「上个工作日」，于是本地那根
    被判成「旧」→ 去问天勤 —— 天勤本来就知道真实交易日，多问一次没有副作用
    （有 `_FETCHED` 记账，一天每合约只问一次）。
    """
    from datetime import date, timedelta

    try:
        d = date.fromisoformat(str(day)[:10]) - timedelta(days=1)
    except (ValueError, TypeError):
        return ""
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d.isoformat()


def _gap_days(d1: str, d2: str) -> int:
    """两个 `YYYY-MM-DD` 相差的自然日数。解析不了返回 999。"""
    from datetime import date

    try:
        a = date.fromisoformat(str(d1)[:10])
        b = date.fromisoformat(str(d2)[:10])
        return abs((b - a).days)
    except (ValueError, TypeError):
        return 999


def _tq_fetch_close(contract: str, day: str, budget: float = FETCH_BUDGET_SEC) -> float:
    """本地没有「昨天那根」时，**直接问天勤**要这一根日线收盘。

    只问一次（`_FETCHED` 记账），拿不到也不反复打天勤 —— 账户表是 0.4 秒一刷的，
    在上面同步打网络请求会把界面拖死。**整段（建连 + 等首帧）受 `budget` 约束**，
    超时就返回 0，调用方退回品指数口径。失败返回 0，不抛。
    """
    key = (contract, day)
    if key in _FETCHED or not contract:
        return 0.0
    api_sym = _tq_api_symbol(contract)
    if not api_sym:
        _FETCHED.add(key)
        return 0.0
    _FETCHED.add(key)
    self_budget = float(budget or 0.0)
    try:
        from ttrade.tqsdk_symbols import read_account
        from tqsdk import TqApi, TqAuth

        user, pwd = read_account()
        if not user or not pwd:
            return 0.0
        api = TqApi(auth=TqAuth(user, pwd), web_gui=False)
        try:
            # 要 5 根日线：`day` 之前那根通常在倒数第二根，留余量给周末/短假
            ser = api.get_kline_serial(api_sym, 24 * 60 * 60, data_length=5)
            # 🔴 `get_kline_serial` 返回的是**活引用**，投递后立刻返回 —— 不先
            # `wait_update()` 读到的要么是空、要么全是 NaN（2026-12-09 实测：
            # 不加这一步恒返回 0，看着像「天勤没有这根数据」）。
            # 但也不能裸写 `while` 死等：夜盘里刚挂牌 / 长期无成交的合约，天勤不
            # 会为它推行情，`wait_update()` 能一直挂在那儿（实测 RB2612 卡了 60 秒
            # 还不返回）—— 这里每轮带 deadline，累计超过预算就放弃，返回 0 让上层
            # 退回品指数口径。宁可精度差一点，也不能把界面冻住。
            deadline = time.monotonic() + self_budget
            while time.monotonic() < deadline:
                api.wait_update(deadline=deadline)
                if len(ser) and float(ser.iloc[-1]["close"] or 0) > 0:
                    break
            for i in range(len(ser) - 1, -1, -1):
                row = ser.iloc[i]
                ts = row.get("datetime")
                if ts is None or float(ts or 0) <= 0:
                    continue
                # 天勤的 datetime 是纳秒时间戳（+8 区），换成交易日
                from datetime import datetime as _dt

                d = _dt.fromtimestamp(float(ts) / 1e9).strftime("%Y-%m-%d")
                if d < day:
                    c = float(row.get("close") or 0.0)
                    if c > 0:
                        return c
            return 0.0
        finally:
            try:
                api.close()
            except Exception:      # noqa: BLE001
                pass
    except Exception:              # noqa: BLE001 - 网络 / 登录失败都退回别的口径
        return 0.0
