"""本程序下过、还没确认结束的委托号，落盘。

为什么需要：程序被强杀（或者直接关机）时 `close()` 跑不到，限价单会一直挂在
交易所。下次打开账户，用户什么都没点，委托却在成交 —— 那其实是上一次留下的。
所以每发一笔单就记下 order_id，下次连上账户时把这些还活着的单撤掉。

只撤**自己下过的**单，不碰手工单：快期客户端里手点的委托没有这里的 id。
"""

from __future__ import annotations

import json
import os
import threading

from ttrade.daylimit import trading_day
from ttrade.paths import user_dir

ORDER_FILE = "live_orders.json"

# 🔴 必须是 **可重入** 锁（2026-12-14）：`_read()` 自己拿锁，而
# `remember` / `forget` / `clear` 是「拿锁 → `_read()` → `_write()`」，
# 而 `_write()` 又要调 `_forget()` 再拿一次锁。`threading.Lock` 不可重入，
# 这几条路径会**静默死锁**（界面不动、也没有异常）。
_LOCK = threading.RLock()
#: `_read()` 的缓存：(内容, 文件戳)。见 `_read()` 的说明
_CACHE = None
_STAMP = None


def _path() -> str:
    return os.path.join(user_dir(), ORDER_FILE)


def _read() -> dict:
    """读台账。**按文件戳缓存**（mtime_ns + 大小）。

    🔴 2026-12-14：委托表「来源」列是逐行查的（`_order_source` → `source_of`），
    每一行都 open 一次这个 json，而 Windows 上单次 open 要 470~570ms（`uitrace`
    连续拍到 16 次同样栈）—— 十几笔委托刷一轮就把主线程冻住十几秒。
    台账只在**本进程发单那一刻**变（`remember()` 会顺手刷缓存），别的进程写了
    mtime 也会变，所以「戳没变就直接返回内存里那份」不会读到旧数据。
    """
    global _CACHE, _STAMP
    try:
        st = os.stat(_path())
        stamp = (st.st_mtime_ns, st.st_size)
    except OSError:
        return {}
    with _LOCK:
        if _CACHE is not None and stamp == _STAMP:
            return _CACHE
    try:
        with open(_path(), encoding="utf-8") as fh:
            data = json.load(fh)
        data = data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}
    with _LOCK:
        _CACHE, _STAMP = data, stamp
    return data


def load_all() -> dict:
    """一次取整份台账（界面逐行查来源时别每行读一次文件）。

    名字带 `all`：本模块早就有一个 `load(account)`（返回该账户还挂着的
    委托号），同名会把它覆盖掉 —— 那样 `load()` 少参数直接 TypeError，
    界面上「来源」列永远空白。
    """
    return _read()


def _forget() -> None:
    """写完之后让缓存失效（下次 `_read` 重读，保证看到刚写进去的）。"""
    global _CACHE, _STAMP
    with _LOCK:
        _CACHE, _STAMP = None, None


def _write(data: dict) -> None:
    try:
        os.makedirs(os.path.dirname(_path()), exist_ok=True)
        tmp = _path() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, _path())
    except Exception:  # noqa: BLE001
        pass


def _ids(data: dict, account: str) -> list[str]:
    """当天还挂着的委托号。跨交易日的直接丢掉 —— 那些单交易所已经作废了。"""
    row = data.get(account) or {}
    if row.get("day") != trading_day():
        return []
    return [str(x) for x in (row.get("ids") or []) if x]


def load(account: str) -> list[str]:
    data = _read()                 # 提到锁外：`_read()` 自己会拿锁
    with _LOCK:
        return _ids(data, account)


def remember(account: str, order_id: str, source: str = "") -> None:
    """记住「这笔单是本程序发的」，顺便记下**来源**（哪个策略 / 手动 / 一键对齐）。

    `source` 用于委托表「说明」列（2026-12-11 用户：模型自动触发就填策略名，
    手动下单 / 一键对齐也各自标出来）。原来是空的 —— 柜台回报里根本没有
    「谁发的」这个字段，只能自己记。

    老数据没有 `src` 键也能读，`source_of()` 返回空串，向后兼容。
    """
    if not order_id:
        return
    with _LOCK:
        data = _read()
        ids = _ids(data, account)
        if order_id not in ids:
            ids.append(order_id)
        entry = {"day": trading_day(), "ids": ids[-1000:]}
        # 来源单独存一份映射，和 `ids` 一样跟着这一天的单子走
        srcs = dict(data.get(account, {}).get("src") or {})
        if source:
            srcs[str(order_id)] = str(source)
        # 只留还在 ids 里的，免得越攒越大（一天几千单也不涨内存）
        alive = set(ids[-1000:])
        srcs = {k: v for k, v in srcs.items() if k in alive}
        if srcs:
            entry["src"] = srcs
        data[account] = entry
        _write(data)


def source_of(account: str, order_id: str, data: dict | None = None) -> str:
    """这笔单的来源（策略名 / 「手动下单」/「一键对齐」）。没记过返回空串。

    🔴 **账户名有两种写法，必须都能查到**（2026-12-11 用户现场）：

      · `remember()` 里记的是**短名**（`融航zxqhmn01`、`快期模拟`、`Simnow091438`）；
      · 界面委托表传进来的是**长名**（`融航zxqhmn01 · 融航资管中台（CTP 兼容接口）`）。

    两套名字从来没对齐过，于是 `融航` / `Simnow` 的委托「说明」列只剩柜台播报，
    而同样的机制在「快期模拟」上却显示得出策略名（天勤的 `last_msg` 自带策略名，
    走的是另一条路）。用户看到的就是「快期的没被覆盖、融航的被覆盖了」。

    🔴 **但绝不能见到同名就配**：CTP 的订单号是**每个账户各自编号**的，
    `Simnow091435` 和 `Simnow091438` 里都有 `95962`，但那是两笔不同的委托。
    （实测：`091435` 的 95962 是「一键对齐」、`091438` 的 95962 是
    「sbbox多品种波段1h」。）按前缀乱配就是**把别人的策略名安到这笔单上**，
    比留空危险得多。

    所以：
      ① 先按账户名原样精确匹配；
      ② 查不到再按「短名」（` · ` 之前那段）匹配，且**必须唯一命中**
         —— 两个以上账户共用同一短名就放弃，返回空串；
      ③ 都没有 ⇒ 空串（界面留白。不是我们发的，或者号对不上）。
    """
    if not order_id:
        return ""
    oid = str(order_id)
    acc = str(account or "")
    short = acc.split(" · ")[0].strip()
    if data is None:
        # 界面逐行查来源时会把整份台账传进来，只读一次文件；
        # 🔴 **不能**在这里套 `_LOCK` 再调 `_read()` —— `_read()` 自己会拿锁，
        # `threading.Lock` 不可重入，那样是死锁（2026-12-14 改缓存时差点踩到）。
        data = _read()
    with _LOCK:
        # ① 精确
        hit = str((((data.get(acc) or {}).get("src") or {}).get(oid, "")) or "")
        if hit or not short:
            return hit
        # ② 短名 —— 只认**唯一**那一个
        cands = []
        for name, row in data.items():
            if str(name).split(" · ")[0].strip() != short:
                continue
            v = str((((row or {}).get("src") or {}).get(oid, "")) or "")
            if v:
                cands.append(v)
        return cands[0] if len(cands) == 1 else ""


def forget(account: str, order_id: str) -> None:
    data = _read()                 # 同上：别在锁里调 `_read()`
    with _LOCK:
        ids = _ids(data, account)
        if order_id in ids:
            ids.remove(order_id)
            data[account] = {"day": trading_day(), "ids": ids}
            _write(data)


def clear(account: str) -> None:
    data = _read()                 # 同上
    with _LOCK:
        if account in data:
            data.pop(account, None)
            _write(data)
