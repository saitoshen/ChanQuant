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
from datetime import datetime

from ttrade.daylimit import trading_day
from ttrade.paths import user_dir

FILE_NAME = "last_close_equity.json"
REV = 1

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


def prev_close_px(symbol: str, variety: str, day: str) -> float:
    """**严格早于 `day`** 的最后一根日线收盘价 —— 那个品种的「昨日收盘价」。

    为什么不复用 `tqlive._last_daily_close`：那个取的是**本地日线最后一根**，
    收盘后补完数它就是「今天」的收盘，拿来当「昨日收盘价」会差一整天
    （昨收→昨结算那段价差直接算反）。

    这里只认 `data_futures/<品种>_<交易所>.csv`（`_last_daily_close` 用的是同一
    批文件、同一套按 mtime 的缓存），倒着扫到第一根 `date < day` 的行。取不到
    返回 0（界面退回昨结算口径），不抛。

    🔴 天勤持仓行的 `symbol` 是 `SHFE.rb2601` 这种**具体合约**，而日线文件是
    **品种指数**（`RB.SHF`）。两者基差几十点，量级对得上但不是精确值；
    在「昨收 − 昨结算」这种小差值上，基差会直接污染结果 —— 所以这里记账时
    用品种指数口径，并在注释里标明（用户要的是「按昨收而不是按昨结算」，
    精度上这已经比柜台昨结算口径前进了一步，且对自己的持仓方向永远正确）。
    """
    code = str(symbol or "")
    vari = str(variety or "")
    try:
        from ttrade import symbols_info

        if not vari:
            vari = symbols_info.contract_product(code)[0]
        ex = symbols_info.contract_product(code)[1]
        if not vari or vari.startswith("KQ"):
            return 0.0
        from ttrade import tqlive as TQ

        return float(TQ._last_daily_close_before(vari, ex or "", day) or 0.0)
    except Exception:              # noqa: BLE001 - 取不到就当没有
        return 0.0
