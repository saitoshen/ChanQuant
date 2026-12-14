"""四类事件日志：交易 / 系统 / 监测 / 错误。

给《期货程序化交易系统功能测试指引》3.3.5 用，也顺手解决 3.3.1.1 的
「连接正常 / 连接异常 / 重新连接」三态留痕 —— 三态文字本身是瞬时状态，
下一拍就被覆盖，只有事件日志能截出时间线。

为什么要独立模块：CTP 的回调跑在 C++ 自己的线程上，`ttrade` 层不能 import
`gui`。这里只做「事件 → 落盘 + 订阅者」，界面把 `Signal.emit` 挂上来看
（Qt 的 queued connection 自动排队到主线程）。

落盘：`<用户目录>/logs/{kind}_YYYYMMDD.log`，追加写、重启不清、按天分文件。
"""

from __future__ import annotations

import os
import threading
from datetime import datetime

#: 类别 → 中文名（界面上的勾选框）
KINDS = {
    "trade": "交易",
    "system": "系统",
    "monitor": "监测",
    "error": "错误",
}

_LOCK = threading.Lock()
_LISTENERS: list = []


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def log_dir() -> str:
    from ttrade.paths import user_dir

    d = os.path.join(user_dir(), "logs")
    os.makedirs(d, exist_ok=True)
    return d


def log_path(kind: str, when: datetime | None = None) -> str:
    k = kind if kind in KINDS else "system"
    day = (when or datetime.now()).strftime("%Y%m%d")
    return os.path.join(log_dir(), f"{k}_{day}.log")


def subscribe(fn) -> None:
    """挂监听器。`fn(kind, line)` 在**调用 emit 的线程**里被调 ——
    界面侧请传 `Signal.emit`，不要直接改控件。"""
    with _LOCK:
        if fn not in _LISTENERS:
            _LISTENERS.append(fn)


def unsubscribe(fn) -> None:
    with _LOCK:
        try:
            _LISTENERS.remove(fn)
        except ValueError:
            pass


def muted() -> bool:
    """自检期间不落盘（`launcher.py --selftest` 会设这个环境变量）。

    自检要跑真实的下单 / 撤单 / 拒单路径，这些都会 `emit`。落盘目录是真实
    用户目录，混进去就变成「中信要截图的那两个日志文件里有测试单」。内存里
    照常走监听器，界面逻辑该测的照测。
    """
    return str(os.environ.get("CHANQUANT_NO_EVENTLOG", "") or "") not in ("", "0")


def emit(kind: str, text: str, persist: bool = True) -> str:
    """记一条。返回写出去的整行（带时间戳）。"""
    k = kind if kind in KINDS else "system"
    line = f"[{_now()}] {text}"
    if persist and not muted():
        try:
            with _LOCK:
                with open(log_path(k), "a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
        except Exception:                # noqa: BLE001 - 写不了盘不能影响交易
            pass
    with _LOCK:
        listeners = list(_LISTENERS)
    for fn in listeners:
        try:
            fn(k, line)
        except Exception:                # noqa: BLE001
            pass
    return line


def tail(kind: str | None = None, n: int = 200) -> list[tuple[str, str]]:
    """读回最近 n 行。`kind=None` 读四类合并，按行首时间戳排序。"""
    kinds = [kind] if kind in KINDS else list(KINDS)
    rows: list[tuple[str, str]] = []
    for k in kinds:
        try:
            with open(log_path(k), encoding="utf-8", errors="replace") as fh:
                for ln in fh.readlines()[-n:]:
                    rows.append((k, ln.rstrip("\n")))
        except OSError:
            continue
    if kind is None:
        rows.sort(key=lambda r: r[1][:21])   # "[YYYY-MM-DD HH:MM:SS]"
    return rows[-n:]


def clear_today() -> None:
    """清掉今天的四类日志（界面上的「清空今日日志」，不删历史）。"""
    for k in KINDS:
        try:
            os.remove(log_path(k))
        except OSError:
            pass
