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

from ttrade import riskguard
from ttrade.paths import user_dir

# 交易所口径的**默认**上限，每个交易所各一份。写 1000 / 500 是保守值：多数
# 期货公司给客户的是这个量级，具体数字各家不同，宁早停不要被限制。
#
# 🔴 2026-12-14 起这两个常量只是**默认值**：实际生效值读 `riskguard.limits()`
# （界面可改、落盘 `risk_limits.json`）。保留常量是为了自检和外部文案的兼容，
# 但任何**判定**都必须走 `order_limit()` / `cancel_limit()` —— 否则界面改了
# 阈值、判断还是老的（3.3.2 的测试点就是「设置后要生效」）。
DAY_ORDER_LIMIT = riskguard.DEFAULTS["order"]
DAY_CANCEL_LIMIT = riskguard.DEFAULTS["cancel"]


def order_limit() -> int:
    """当前生效的日内报单上限（账户 × 交易所）。"""
    return int(riskguard.limits().get("order") or DAY_ORDER_LIMIT)


def cancel_limit() -> int:
    """当前生效的日内撤单上限（账户 × 交易所）。"""
    return int(riskguard.limits().get("cancel") or DAY_CANCEL_LIMIT)

LIMIT_FILE = "trade_limits.json"

#: 交易所认不出来时落到的桶。界面上显示成「未知」
UNKNOWN_EX = ""
#: 今天还没报过单的账户占位行（界面上显示成「—」）。和「未知」桶是两件事：
#: 未知 = 合约认不出交易所，真正发过单；「—」= 一笔都还没有。
NOTRADED_EX = "—"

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


def stamp() -> tuple:
    """计数文件此刻的「版本」：(mtime_ns, 大小)。读不到就给空元组。

    界面每 3 秒刷一次「日内额度」按钮，而 `all_rows()` 每次都要 open+parse 一份
    json。2026-12-14 实测这一下在主线程上是 30~536ms（Windows 上 open 会被实时
    扫描拖住），3 秒一次的抖动最容易被体感成「卡」。

    有了这个戳就能「没变就不读」：本进程自己报单会写文件（mtime 变），别的进程
    （手工单 / 另一个实例）写了也一样变；没变就说明计数没动，界面上那行字也不会变。
    """
    try:
        st = os.stat(_path())
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return ()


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


def all_rows(accounts: list[str] | None = None) -> list[dict]:
    """所有账户 × 交易所的额度行，**含今天一笔都没报的账户**（占位行 `—`）。

    给「日内额度」弹窗用。以前弹窗只拿组合页正在跑的账户快照（`limit_rows`），
    于是「只手动下过单」或「刚登录还没挂策略」的账户整行都不出现 ——
    2026-12-14 中信评测就撞上：账户锁了、单也下了，日内额度里找不到它。

    `accounts` 传账户表里的 `label()`（和策略侧同一个键），没有的会给一行 0。
    """
    ol, cl = order_limit(), cancel_limit()
    data = _read()
    listed = [str(a or "").strip() for a in (accounts or [])]
    keys = listed + [str(k) for k in data if str(k or "").strip()]
    want = {k for k in listed if k}
    out: list[dict] = []
    for acc in dict.fromkeys(k for k in keys if k):
        ex = _row(data, acc).get("ex") or {}
        if not ex:
            # 今天还没动过手：**账户表里的**账户给一行占位（不然用户找不到它），
            # 计数文件里的历史账户（改过名的、自检写的）就不列了 —— 一堆「—」
            # 只会把真账户挤出屏幕。
            if acc in want:
                out.append({"account": acc, "exchange": NOTRADED_EX, "orders": 0,
                            "cancels": 0, "order_limit": ol, "cancel_limit": cl})
            continue
        for e, sub in ex.items():
            out.append({
                "account": acc,
                "exchange": e,
                "orders": int(sub.get("orders", 0) or 0),
                "cancels": int(sub.get("cancels", 0) or 0),
                "order_limit": ol,
                "cancel_limit": cl,
            })
    out.sort(key=lambda r: (-(r["cancels"] / max(1, r["cancel_limit"])),
                            -(r["orders"] / max(1, r["order_limit"])),
                            r["account"], r["exchange"]))
    return out


def clear_unknown(account: str | None = None) -> int:
    """清掉今天「未知交易所」桶的计数，返回清掉的笔数。

    未知桶**不是**某个交易所的额度：它是「合约认不出交易所」时的兜底，交易所
    那边没有这个配额。修好解析（`symbols_info.exchange_of` 认裸代码）之后新
    数据不会再落这里，历史残留留着只会让「日内额度」看着莫名其妙（2026-12-14
    用户问「未知交易所是怎么回事」）。**不自动清** —— 动的是计数，要给用户
    一个明确的动作。
    """
    with _LOCK:
        data = _read()
        today = trading_day()
        n = 0
        for acc, row in list(data.items()):
            if account is not None and acc != account:
                continue
            if str(row.get("day") or "") != today:
                continue
            ex = row.get("ex")
            if not isinstance(ex, dict) or UNKNOWN_EX not in ex:
                continue
            sub = ex.pop(UNKNOWN_EX) or {}
            o, c = int(sub.get("orders", 0) or 0), int(sub.get("cancels", 0) or 0)
            n += o + c
            row["orders"] = max(0, int(row.get("orders", 0) or 0) - o)
            row["cancels"] = max(0, int(row.get("cancels", 0) or 0) - c)
            data[acc] = row
        if n:
            _write(data)
        return n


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
        ol, cl = order_limit(), cancel_limit()
        out = []
        for ex, sub in (s.get("ex") or {}).items():
            out.append({
                "account": self.account,
                "exchange": ex,
                "orders": int(sub.get("orders", 0) or 0),
                "cancels": int(sub.get("cancels", 0) or 0),
                "order_limit": ol,
                "cancel_limit": cl,
            })
        out.sort(key=lambda r: (-(r["cancels"] / max(1, r["cancel_limit"])),
                                -(r["orders"] / max(1, r["order_limit"])), r["exchange"]))
        return out

    # ---- 计数 ----

    def order(self, exchange: str = UNKNOWN_EX) -> bool:
        """记一笔报单。额度用尽返回 False，调用方**不能**再发。

        同时喂给 `riskguard` 的滑动窗口（3.3.2 的「单位时间内」口径）：
        超了只发预警，**不**在这里拦截 —— 日内总量才是硬闸，窗口是让用户
        在大爆发之前收到提示（要不要停手由策略/界面决定）。
        """
        ex = exchange or UNKNOWN_EX
        ok = _bump(self.account, ex, "orders", order_limit())[0]
        if ok:
            riskguard.touch(self.account, ex, "orders")
        return ok

    def cancel(self, exchange: str = UNKNOWN_EX) -> bool:
        """记一笔撤单。额度用尽返回 False。同样喂窗口计数。"""
        ex = exchange or UNKNOWN_EX
        ok = _bump(self.account, ex, "cancels", cancel_limit())[0]
        if ok:
            riskguard.touch(self.account, ex, "cancels")
        return ok

    # ---- 余量 ----

    def order_left(self, exchange: str = UNKNOWN_EX) -> int:
        sub = (self.state().get("ex") or {}).get(exchange or UNKNOWN_EX) or {}
        return max(0, order_limit() - int(sub.get("orders", 0) or 0))

    def cancel_left(self, exchange: str = UNKNOWN_EX) -> int:
        sub = (self.state().get("ex") or {}).get(exchange or UNKNOWN_EX) or {}
        return max(0, cancel_limit() - int(sub.get("cancels", 0) or 0))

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
            return f"报单 0/{order_limit()} · 撤单 0/{cancel_limit()}"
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
