"""CTP 登录审计（穿透式留痕）—— `eventlog` 的兼容壳。

2026-12-14 中信期货要看「AppID 认证通过 + 登录时间」的截图，当时只做了这一个
文件。现在 3.3.5 要求四类日志，真正的落盘在 `ttrade/eventlog.py`（按
交易 / 系统 / 监测 / 错误分文件），这里做两件事：

1. 登录相关的行**额外**并进 `logs/ctp_login_audit.log` —— 已经交付给中信的
   那份文件格式不能变，也不能因为改架构就断供；
2. 保留 `audit.emit()` / `audit.tail()` 这两个老入口，`ctp_client` 和界面的
   调用点不用改。

新代码请直接用 `eventlog.emit("monitor", ...)`。
"""

from __future__ import annotations

import os
import threading

from ttrade import eventlog

_LOCK = threading.Lock()


def log_path() -> str:
    return os.path.join(eventlog.log_dir(), "ctp_login_audit.log")


def subscribe(fn) -> None:
    """老入口：转给 eventlog，回调签名变成 `fn(kind, line)`。"""
    eventlog.subscribe(fn)


def unsubscribe(fn) -> None:
    eventlog.unsubscribe(fn)


def emit(text: str, persist: bool = True) -> str:
    """记一条登录审计。同时进「监测」分类和专属审计文件（同一行、同一时间戳）。"""
    line = eventlog.emit("monitor", text, persist=persist)
    if persist and not eventlog.muted():
        try:
            with _LOCK:
                with open(log_path(), "a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
        except Exception:                # noqa: BLE001
            pass
    return line


def tail(n: int = 200) -> list[str]:
    """读回最近 n 行（界面启动时把上次的登录记录带出来）。"""
    try:
        with open(log_path(), encoding="utf-8", errors="replace") as fh:
            return [ln.rstrip("\n") for ln in fh.readlines()[-n:]]
    except OSError:
        return []
