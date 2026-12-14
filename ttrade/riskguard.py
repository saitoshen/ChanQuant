"""风控阈值：可配置上限 + 滑动窗口计数 + 触发通知。

给《期货程序化交易系统功能测试指引》3.3.2 用：

- 3.3.2.1 / 3.3.2.2「报单笔数、撤单笔数阈值**可设置**」—— 原来是
  `daylimit.py` 里写死的 `DAY_ORDER_LIMIT = 1000` / `DAY_CANCEL_LIMIT = 500`，
  界面上既不能改、也截不出「设置」那一张。
- 「**4 个单位时间内**数据的设置和预警」—— 指滑动窗口（如 5 秒 20 笔），
  和日内累计是两个口径，两个都要有：交易所盯日内累计，程序自己该盯瞬时爆发。

两层阈值：

| 层 | 口径 | 默认 | 谁在用 |
|---|---|---|---|
| 日内累计 | 账户 × 交易所 × 交易日 | 报单 1000 / 撤单 500 | `daylimit.py` |
| 滑动窗口 | 账户 × 交易所 × N 秒 | 5 秒 20 笔 / 10 撤单 | 本模块 `touch()` |

配置落盘 `<用户目录>/risk_limits.json`，界面改完即时生效（按 mtime 重读，
不用重启）。写盘走临时文件 + 原子替换，断电不会留半个 json。
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections import deque

FILE = "risk_limits.json"

#: 默认值。报单 1000 / 撤单 500 是原来写死的保守值，用户 2026-12-14 确认
#: 「按照现在默认的写的值，设计成可配置，到时候再设置」。
DEFAULTS = {
    "order": 1000,          # 日内报单上限（账户 × 交易所）
    "cancel": 500,          # 日内撤单上限（账户 × 交易所）
    "window_on": True,      # 滑动窗口预警总开关
    "window_sec": 5,        # 窗口长度（秒）
    "window_orders": 20,    # 窗口内报单笔数预警线
    "window_cancels": 10,   # 窗口内撤单笔数预警线
}

_LOCK = threading.Lock()
_cache: tuple[float, dict] = (0.0, {})
_WIN: dict[tuple, deque] = {}
#: 这一轮窗口里已经提示过的级别（`warn` / `stop`）。窗口清空时一起清掉 ——
#: 否则 5 秒 20 笔的线一破，后面每一笔都弹一次窗，能把界面糊死。
_NOTIFIED: dict[tuple, set[str]] = {}
_LISTENERS: list = []


def path() -> str:
    from ttrade.paths import user_dir

    return os.path.join(user_dir(), FILE)


def _sanitize(d: dict) -> dict:
    """坏值一律退回默认 —— 配置文件被手改坏不能把交易挡死。"""
    out = dict(DEFAULTS)
    for k, dv in DEFAULTS.items():
        v = d.get(k, dv) if isinstance(d, dict) else dv
        try:
            if isinstance(dv, bool):
                out[k] = bool(v)
            else:
                n = int(v)
                out[k] = n
        except (TypeError, ValueError):
            out[k] = dv
    # 下限保护：0 会让「一笔都发不出去」，负数更没意义
    out["order"] = max(1, min(100000, out["order"]))
    out["cancel"] = max(1, min(100000, out["cancel"]))
    out["window_sec"] = max(1, min(3600, out["window_sec"]))
    out["window_orders"] = max(1, min(10000, out["window_orders"]))
    out["window_cancels"] = max(1, min(10000, out["window_cancels"]))
    return out


def limits() -> dict:
    """当前阈值。按文件 mtime 缓存，改完不用重启。"""
    global _cache
    p = path()
    try:
        mt = os.path.getmtime(p)
    except OSError:
        return dict(DEFAULTS)
    with _LOCK:
        if _cache[0] == mt and _cache[1]:
            return dict(_cache[1])
    try:
        with open(p, encoding="utf-8") as fh:
            raw = json.load(fh)
    except Exception:  # noqa: BLE001 - 文件坏了按默认走
        raw = {}
    data = _sanitize(raw)
    with _LOCK:
        _cache = (mt, data)
    return dict(data)


def save(values: dict) -> dict:
    """保存并立即生效。返回落盘后的最终值（经过净化）。"""
    global _cache
    data = _sanitize(values)
    p = path()
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, p)
        with _LOCK:
            _cache = (os.path.getmtime(p), data)
    except Exception:  # noqa: BLE001
        pass
    return data


# ---------------------------------------------------------------- 滑动窗口

def subscribe(fn) -> None:
    """挂触发监听器。`fn(info: dict)` 在**调用 touch 的线程**里被调 ——
    界面侧请传 `Signal.emit`（Qt 会自动排队到主线程）。"""
    with _LOCK:
        if fn not in _LISTENERS:
            _LISTENERS.append(fn)


def unsubscribe(fn) -> None:
    with _LOCK:
        try:
            _LISTENERS.remove(fn)
        except ValueError:
            pass


def reset() -> None:
    """清空窗口计数（自检与「重置计数」用）。"""
    with _LOCK:
        _WIN.clear()
        _NOTIFIED.clear()


def touch(account: str, exchange: str, kind: str) -> dict | None:
    """记一笔并判窗口阈值。`kind` 取 `orders` / `cancels`。

    返回触发信息（没触发返回 None）：
        {"account","exchange","kind","used","limit","sec","severity"}
    `severity`：`warn` = 触到预警线；`stop` = 触到 2 倍预警线（建议直接停手）。
    """
    cfg = limits()
    if not cfg.get("window_on"):
        return None
    sec = int(cfg.get("window_sec") or 5)
    limit = int(cfg.get("window_orders" if kind == "orders" else "window_cancels") or 0)
    if limit <= 0:
        return None
    now = time.monotonic()
    key = (str(account or "default"), str(exchange or ""), kind)
    with _LOCK:
        q = _WIN.get(key)
        if q is None:
            q = _WIN[key] = deque()
        cut = now - sec
        while q and q[0] < cut:
            q.popleft()
        q.append(now)
        used = len(q)
        if used <= 1:                    # 窗口刚清过一轮，提示记录跟着重置
            _NOTIFIED.pop(key, None)
        seen = _NOTIFIED.setdefault(key, set())
    if used < limit:
        return None
    info = {
        "account": key[0],
        "exchange": key[1] or "未知",
        "kind": kind,
        "used": used,
        "limit": limit,
        "sec": sec,
        "severity": "stop" if used >= limit * 2 else "warn",
    }
    # 同一轮窗口里每个级别只提示一次：`warn` 一条、升到 `stop` 再一条，
    # 之后继续超线不重复弹（截图有两条就够，弹窗刷屏反而挡着看行情）。
    with _LOCK:
        fresh = info["severity"] not in seen
        if fresh:
            seen.add(info["severity"])
    if fresh:
        _notify(info)
    return info


def _notify(info: dict) -> None:
    try:
        from ttrade import eventlog

        what = "报单" if info["kind"] == "orders" else "撤单"
        eventlog.emit(
            "monitor",
            f"阈值预警 · 账户={info['account']} · {info['exchange']}"
            f" · {info['sec']} 秒内{what} {info['used']} 笔（阈值 {info['limit']}）"
            f" · 级别={'停手' if info['severity'] == 'stop' else '提示'}")
    except Exception:  # noqa: BLE001
        pass
    with _LOCK:
        listeners = list(_LISTENERS)
    for fn in listeners:
        try:
            fn(info)
        except Exception:  # noqa: BLE001
            pass


def window_state(account: str, exchange: str) -> dict:
    """给界面看当前窗口内计数（不 append）。"""
    cfg = limits()
    sec = int(cfg.get("window_sec") or 5)
    now = time.monotonic()
    out = {}
    with _LOCK:
        for kind in ("orders", "cancels"):
            q = _WIN.get((str(account or "default"), str(exchange or ""), kind))
            used = 0
            if q:
                cut = now - sec
                while q and q[0] < cut:
                    q.popleft()
                used = len(q)
            out[kind] = used
    return out
