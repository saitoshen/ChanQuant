"""日内报单 / 撤单次数限制。

国内期货交易所和期货公司对「日内报单笔数」「日内撤单笔数」都有硬上限：超了
轻则当天限制开仓、重则被交易所列入重点监控。天勤不替我们拦，只能自己数。

三条原则：

- **按账户、按交易日**。夜盘 21:00 起算的是**下一个**交易日，所以计数器不能按
  自然日切 —— 否则 23:59 用完 1000 次、过 0 点又是一条好汉，而交易所眼里还是
  同一个交易日。
- 🔴**按交易所分开数**（2026-11-30 用户：「撤单次数按照交易所分开，每个交易所
  500 次的上限」）。交易所各算各的：上期所撤满 500 笔不影响大商所的额度。以前
  一个账户共用一个池子，早上开盘追单把池子打满，**六个交易所一起被停机** ——
  那不是交易所的规矩，是我们自己算错了口径。
- **落盘**。重启程序不清零。交易所记的是账户当天已经发出去多少笔，重启一下就
  绕过限制是自欺欺人。

计数只在真正要发报文时 +1（撤单同理），所以「算出来的手数是 0」「盘口还没来」
这些情况不会白吃额度。
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timedelta

from ttrade.paths import user_dir

# 交易所口径的硬上限，**每个交易所各一份**。写 1000 是保守值：多数期货公司给
# 客户的是这个量级，具体数字各家不同，宁早停不要被限制。
DAY_ORDER_LIMIT = 1000
DAY_CANCEL_LIMIT = 500

LIMIT_FILE = "trade_limits.json"

#: 交易所认不出来时落到的桶。界面上显示成「未知」
UNKNOWN_EX = ""

_LOCK = threading.Lock()


def trading_day(now: datetime | None = None) -> str:
    """现在属于哪个交易日（YYYY-MM-DD）。

    夜盘 20:00 之后算**下一个**工作日：周五夜盘归下周一，周一凌晨 01:00 仍算
    周一。周末顺延。法定节假日不处理 —— 那些日子本来就不交易，计数用不上。
    """
    t = now or datetime.now()
    d = t.date()
    if t.hour >= 20:
        d += timedelta(days=1)
    while d.weekday() >= 5:          # 5 = 周六，6 = 周日
        d += timedelta(days=1)
    return d.isoformat()


def _path() -> str:
    return os.path.join(user_dir(), LIMIT_FILE)


def _read() -> dict:
    try:
        with open(_path(), encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001 - 文件坏了就当没有，不能因此挡住交易
        return {}


def _write(data: dict) -> None:
    try:
        os.makedirs(os.path.dirname(_path()), exist_ok=True)
        tmp = _path() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, _path())      # 原子替换，断电也不会留半个文件
    except Exception:  # noqa: BLE001
        pass


def _row(data: dict, account: str) -> dict:
    """取该账户当天的计数。跨交易日就归零 —— 但不写盘，读的时候顺手算。"""
    day = trading_day()
    row = data.get(account) or {}
    if row.get("day") != day:
        return {"day": day, "orders": 0, "cancels": 0, "ex": {}}
    out = {
        "day": day,
        "orders": int(row.get("orders", 0) or 0),
        "cancels": int(row.get("cancels", 0) or 0),
        "ex": {},
    }
    raw = row.get("ex")
    if isinstance(raw, dict):
        for ex, sub in raw.items():
            if not isinstance(sub, dict):
                continue
            out["ex"][str(ex)] = {
                "orders": int(sub.get("orders", 0) or 0),
                "cancels": int(sub.get("cancels", 0) or 0),
            }
    return out


def _ex_row(row: dict, exchange: str) -> dict:
    return row["ex"].setdefault(exchange, {"orders": 0, "cancels": 0})


def _bump(account: str, exchange: str, field: str, limit: int) -> tuple[bool, int]:
    """给「某账户 + 某交易所」的某个计数 +1。额度已满则不加、返回 False。"""
    with _LOCK:
        data = _read()
        row = _row(data, account)
        sub = _ex_row(row, exchange)
        used = int(sub.get(field, 0) or 0)
        if used >= limit:
            data[account] = row
            _write(data)
            return False, used
        sub[field] = used + 1
        row[field] = int(row.get(field, 0) or 0) + 1   # 账户合计（只做展示）
        data[account] = row
        _write(data)
        return True, used + 1


class DayLimit:
    """某个账户当天、**按交易所分开**的报单 / 撤单额度。

    组合页的 `PortfolioRunner` 和账户页的 `LiveHub` 各持有一个实例，但读写的是
    同一份文件 —— 同一个账户在同一个进程里只能有一份计数，不然两边各数各的，
    加起来就超了。

    所有 `order/cancel/order_left/cancel_left` 都要带 `exchange`：交易所各算各的。
    带空串会落到「未知」桶，那只是兜底，调用方应当尽量把交易所给对 —— 给不对
    就等于大家又共用一个池子，回到 2026-11-30 那个「六个交易所一起停机」的老路上。
    """

    def __init__(self, account: str) -> None:
        self.account = account or "default"

    # ---- 读 ----

    def state(self) -> dict:
        """账户当天合计（含每个交易所的明细，`ex` 字段）。"""
        with _LOCK:
            return _row(_read(), self.account)

    def rows(self) -> list[dict]:
        """每个交易所一行的明细，给界面弹窗用。按「撤单用得最满」排前面。"""
        s = self.state()
        out = []
        for ex, sub in (s.get("ex") or {}).items():
            out.append({
                "account": self.account,
                "exchange": ex,
                "orders": int(sub.get("orders", 0) or 0),
                "cancels": int(sub.get("cancels", 0) or 0),
                "order_limit": DAY_ORDER_LIMIT,
                "cancel_limit": DAY_CANCEL_LIMIT,
            })
        out.sort(key=lambda r: (-(r["cancels"] / max(1, r["cancel_limit"])),
                                -(r["orders"] / max(1, r["order_limit"])), r["exchange"]))
        return out

    # ---- 计数 ----

    def order(self, exchange: str = UNKNOWN_EX) -> bool:
        """记一笔报单。额度用尽返回 False，调用方**不能**再发。"""
        return _bump(self.account, exchange or UNKNOWN_EX, "orders", DAY_ORDER_LIMIT)[0]

    def cancel(self, exchange: str = UNKNOWN_EX) -> bool:
        """记一笔撤单。额度用尽返回 False。"""
        return _bump(self.account, exchange or UNKNOWN_EX, "cancels", DAY_CANCEL_LIMIT)[0]

    # ---- 余量 ----

    def order_left(self, exchange: str = UNKNOWN_EX) -> int:
        sub = (self.state().get("ex") or {}).get(exchange or UNKNOWN_EX) or {}
        return max(0, DAY_ORDER_LIMIT - int(sub.get("orders", 0) or 0))

    def cancel_left(self, exchange: str = UNKNOWN_EX) -> int:
        sub = (self.state().get("ex") or {}).get(exchange or UNKNOWN_EX) or {}
        return max(0, DAY_CANCEL_LIMIT - int(sub.get("cancels", 0) or 0))

    def exhausted(self, exchange: str | None = None) -> bool:
        """额度已经用尽。

        `exchange` 给了就看那一个交易所；**不给就看全部**（任何一个交易所用尽
        都算 True）—— 界面据此把那一格标红。
        """
        rows = self.rows()
        if exchange is not None:
            rows = [r for r in rows if r["exchange"] == (exchange or UNKNOWN_EX)]
        return any(r["orders"] >= r["order_limit"] or r["cancels"] >= r["cancel_limit"]
                   for r in rows)

    # ---- 一行字（给状态栏 / tooltip 用） ----

    def worst(self) -> dict | None:
        """用得最满的那条（界面上只需要一句短的，明细去弹窗看）。"""
        rows = self.rows()
        return rows[0] if rows else None

    def summary(self) -> str:
        w = self.worst()
        if w is None:
            return f"报单 0/{DAY_ORDER_LIMIT} · 撤单 0/{DAY_CANCEL_LIMIT}"
        ex = w["exchange"] or "未知"
        return (f"{ex} 报单 {w['orders']}/{w['order_limit']} · "
                f"撤单 {w['cancels']}/{w['cancel_limit']}")

    def detail_text(self) -> str:
        """多行明细，给 tooltip / 弹窗顶部。"""
        rows = self.rows()
        if not rows:
            return "今天还没有报单 / 撤单记录。"
        lines = []
        for r in rows:
            lines.append(f"{r['exchange'] or '未知'}：报单 {r['orders']}/{r['order_limit']}，"
                         f"撤单 {r['cancels']}/{r['cancel_limit']}")
        return "\n".join(lines)
