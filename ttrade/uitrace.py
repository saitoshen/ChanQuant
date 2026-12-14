"""界面卡顿取证：**主线程卡在哪一行、卡了多久**。

## 为什么要有它

用户 2026-12-14：「这几天新的功能更新后，启动工作区会出现卡顿，是不是为了标注
策略颜色导致有和主线程抢的情况出现？」

这类问题靠猜没用。`ttrade/crashlog.py` 的 `heartbeat.log` 每 10 秒才把所有线程
的栈拍一次，用来查**崩溃**够，查**卡顿**太粗：卡 1.5 秒的槽在 10 秒的相纸上
大概率一次都没被拍到。而「启动工作区」这一下，卡的就是一两秒。

所以这里做两件事：

1. **卡顿看门狗**（`install()` 之后生效）：主线程上挂一个 50ms 的 QTimer 打卡，
   另起一条 Python 线程盯着这个卡。**超过 `stall_ms`（默认 400ms）没打上卡**，
   就把主线程当前调用栈整份拍下来落盘 —— Qt 槽里那坨同步代码，一行都跑不掉。
   顺便把「当时正卡在哪个 `span` 里、已经卡了多久」一起写出来。
2. **分段计时**（`span("名字")`）：`with` 进出各取一次 `monotonic()`。超过
   `span_ms`（默认 30ms）记一行 `SLOW`，退出时按累计耗时排个榜写进同一个文件。

## 怎么开

        set CHANQUANT_LAGDBG=1          # Windows cmd
        python launcher.py

不设这个变量时**一行都不写**、也不起线程（`enabled()` 为假，`install()` 直接
返回）。开关是环境变量而不是界面选项：这种取证只在排障时开，平时开着会往
`logs/` 里堆文件，用户不会记得关。

产物：`%LOCALAPPDATA%\\ChanQuant\\logs\\uitrace.log`（和 `selftest.log` 同目录），
每次启动追加一段 `=== 启动 ===` 分隔；同一个文件里既有 `STALL` 也有 `SLOW`。

## 阈值为什么要 400ms

人眼对界面响应的容忍度大概在 100~200ms，400ms 是「明显卡了一下」。低于这个数
的抖动会写满整个文件（表格每 0.4 秒刷一屏，本来就有几十毫秒的绘制），反而看不到
真问题。真要抓小抖动，`CHANQUANT_LAGDBG_STALL=150`。同理 `SLOW` 的阈值用
`CHANQUANT_LAGDBG_SPAN` 调。
"""

from __future__ import annotations

import os
import sys
import threading
import time
import traceback

#: 落盘文件名（在 `eventlog.log_dir()` 那个目录里）
LOG_NAME = "uitrace.log"

_LOCK = threading.Lock()
_READY = False              # install() 成功装上了没有
_WATCH = None               # 看门狗线程
_STOP = False
_BEAT = 0.0                 # 主线程最后一次打卡的时刻（monotonic）
_MAIN_IDENT = 0
_STALL_MS = 400
_SPAN_MS = 30.0
_FH = None                  # 打开着的日志文件（行缓冲，边跑边看得见）
#: 每个线程当前套着的 span：ident -> [(名字, 起始时刻), ...]。卡顿时要靠它说话
_CURRENT: dict[int, list] = {}
#: 各 span 的累计：名字 -> [次数, 累计毫秒, 最长毫秒]
_AGG: dict[str, list] = {}
_STALL_TOTAL = 0
#: 上一次写汇总之后有没有新的计量。没有就不要再写一遍（退出路径会调两次 report）
_DIRTY = False


def enabled() -> bool:
    """开关。`1`/`yes`/`on` 都算开，其它一律关（不认识的写法不猜）。"""
    return str(os.environ.get("CHANQUANT_LAGDBG", "") or "").strip().lower() in (
        "1", "yes", "on", "true")


def _env_ms(name: str, default: float) -> float:
    try:
        v = float(str(os.environ.get(name, "") or default))
        return v if v > 0 else default
    except (TypeError, ValueError):
        return default


def log_path() -> str:
    """日志路径。和事件日志同一目录，`eventlog` 改路径这里跟着变。"""
    try:
        from ttrade import eventlog

        return os.path.join(eventlog.log_dir(), LOG_NAME)
    except Exception:                        # noqa: BLE001
        return os.path.join(os.path.expanduser("~"), LOG_NAME)


def _write(text: str) -> None:
    """往日志追加一段。开不了文件就退回 stderr —— 取证工具自己不能把程序搞崩。"""
    global _FH
    stamp = time.strftime("%H:%M:%S") + f".{int(time.time() * 1000) % 1000:03d}"
    lines = [f"{stamp} {ln}" for ln in str(text).rstrip("\n").split("\n")]
    block = "\n".join(lines) + "\n"
    with _LOCK:
        try:
            if _FH is None:
                os.makedirs(os.path.dirname(log_path()), exist_ok=True)
                _FH = open(log_path(), "a", encoding="utf-8", buffering=1)
            _FH.write(block)
            _FH.flush()
            return
        except Exception:                    # noqa: BLE001
            pass
    try:
        if sys.stderr is not None:
            sys.stderr.write(block)
    except Exception:                        # noqa: BLE001
        pass


def beat() -> None:
    """主线程打卡。由 `install()` 挂的 QTimer 调用，别处不要调。"""
    global _BEAT
    _BEAT = time.monotonic()


def _stack_of(ident: int, limit: int = 40) -> list[str]:
    """拍某个线程的 Python 调用栈（从外到内）。"""
    try:
        frames = sys._current_frames()
    except Exception:                        # noqa: BLE001
        return ["    （拿不到线程栈）"]
    fr = frames.get(ident)
    if fr is None:
        return ["    （线程已退出）"]
    try:
        # extract_stack 只读、不会惊动目标线程；深度截断避免一次拍几千行
        recs = traceback.extract_stack(fr, limit=limit)
    except Exception:                        # noqa: BLE001
        return ["    （取栈失败）"]
    out = []
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for r in recs:
        name = os.path.basename(r.filename)
        # 项目内的帧画个箭头：一眼看到是「我们自己的哪一行」，不是 Qt 深处
        mark = "→" if os.path.abspath(r.filename).startswith(root) else " "
        code = (r.line or "").strip()
        if len(code) > 90:
            code = code[:87] + "..."
        out.append(f"  {mark} {name}:{r.lineno} {r.name}()  {code}")
    return out or ["    （空栈）"]


def _current_span(ident: int) -> str:
    with _LOCK:
        st = _CURRENT.get(ident) or []
    if not st:
        return ""
    name, t0 = st[-1]
    return f"{name}（已 {((time.monotonic() - t0) * 1000):.0f} ms）"


def _watch_loop() -> None:
    """看门狗：主线程该打卡没打 ⇒ 拍照。同一次卡顿只拍一次。"""
    global _STALL_TOTAL
    last_seen = 0.0
    while not _STOP:
        time.sleep(0.1)
        gap = time.monotonic() - _BEAT
        if gap * 1000.0 < _STALL_MS:
            last_seen = 0.0
            continue
        # 一次卡顿只记一次：记住这次已经在报的「起始时刻」，等主线程恢复再清
        if last_seen and abs(last_seen - _BEAT) < 1e-9:
            continue
        last_seen = _BEAT
        _STALL_TOTAL += 1
        span = _current_span(_MAIN_IDENT)
        _write(
            f"STALL 主线程已 {gap * 1000:.0f} ms 没响应"
            + (f"，正卡在 {span}" if span else "（不在任何 span 里）") + "\n"
            + "\n".join(_stack_of(_MAIN_IDENT)))


def install(win=None, stall_ms: float | None = None,
            span_ms: float | None = None) -> bool:
    """装看门狗。`win` 只是给 QTimer 找个父对象，可以传 None。

    没设 `CHANQUANT_LAGDBG` 就直接返回 False，什么都不做 —— 这条路径必须在
    「用户没开开关」时是**零成本**的，不然取证工具本身成了卡顿源。
    """
    global _READY, _WATCH, _MAIN_IDENT, _STALL_MS, _SPAN_MS, _BEAT
    if not enabled():
        return False
    if _READY:
        return True
    _STALL_MS = float(stall_ms or _env_ms("CHANQUANT_LAGDBG_STALL", 400))
    _SPAN_MS = float(span_ms or _env_ms("CHANQUANT_LAGDBG_SPAN", 30))
    _MAIN_IDENT = threading.main_thread().ident or 0
    _BEAT = time.monotonic()
    try:
        from PySide6.QtCore import QTimer
    except Exception:                        # noqa: BLE001
        QTimer = None
    if QTimer is not None:
        # 20ms 一打卡：比阈值细一个数量级，卡顿的起点才量得准
        t = QTimer(win) if win is not None else QTimer()
        t.setInterval(20)
        t.timeout.connect(beat)
        t.start()
        globals()["_BEAT_TIMER"] = t         # 留住引用，否则被回收就停了
    _WATCH = threading.Thread(target=_watch_loop, name="uitrace-watch",
                              daemon=True)
    _WATCH.start()
    _READY = True
    _write(f"=== 启动 uitrace === {sys.executable}\n"
           f"    卡顿阈值 {_STALL_MS:.0f} ms；慢调用阈值 {_SPAN_MS:.0f} ms\n"
           f"    日志 {log_path()}")
    return True


def timed(fn=None, name: str = ""):
    """类方法用：`@uitrace.timed`（也可以 `@uitrace.timed(name="启动工作区")`）。

    用装饰器而不是在函数体里套 `with`：这些函数都是几十行的槽，套一层要整份
    重排缩进，改错一行就是一个**静默的**槽异常（见 `#402`）。装饰器只动 `def`
    上面一行，而且装饰在**类创建时**就生效，Qt 信号连到的是包好的那个版本。
    """

    def deco(f):
        nm = name or f"{getattr(f, '__qualname__', '') or f.__name__}"
        import functools

        @functools.wraps(f)
        def inner(*a, **kw):
            with span(nm):
                return f(*a, **kw)

        return inner

    return deco(fn) if callable(fn) else deco


class span:
    """`with span("名字"):` —— 计时，超阈值记一行 `SLOW`，退出时进累计榜。
    `span` 是**函数名**而不是 `profile`：和 `crashlog` / `eventlog` 的用词对齐，
    日志里 grep `SLOW` 就能把所有慢点捞出来。

    没开开关时只做两次 `monotonic()`，可以放心留在热路径上（每 bar 每条策略都
    调的那些地方也留了）。
    """

    __slots__ = ("name", "t0", "ident")

    def __init__(self, name: str) -> None:
        self.name = str(name)
        self.t0 = 0.0
        self.ident = 0

    def __enter__(self):
        self.t0 = time.monotonic()
        self.ident = threading.get_ident()
        with _LOCK:
            _CURRENT.setdefault(self.ident, []).append((self.name, self.t0))
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        global _DIRTY
        dt = (time.monotonic() - self.t0) * 1000.0
        _DIRTY = True
        with _LOCK:
            lst = _CURRENT.get(self.ident)
            if lst:
                # 正常是后进先出；异常路径下万一错位，按名字把它摘掉
                if lst and lst[-1][0] == self.name:
                    lst.pop()
                else:
                    for i in range(len(lst) - 1, -1, -1):
                        if lst[i][0] == self.name:
                            del lst[i]
                            break
            a = _AGG.setdefault(self.name, [0, 0.0, 0.0])
            a[0] += 1
            a[1] += dt
            if dt > a[2]:
                a[2] = dt
        if dt >= _SPAN_MS and (_READY or enabled()):
            note = f"  ← {type(exc).__name__}" if exc is not None else ""
            _write(f"SLOW {self.name} {dt:.0f} ms{note}")
        return False


def mark(text: str) -> None:
    """打一个零时长标记（阶段切换、点了哪个按钮）。没开开关就当没调。"""
    if _READY or enabled():
        _write(f"MARK {text}")


def report(top: int = 15) -> str:
    """把累计榜写进日志并返回文本（退出前 / 手动排查时调）。

    没有新计量就不重复写 —— `run()` 退出时会显式调一次、`stop()` 里还会再调一次，
    不去重就在日志尾巴上写两遍一样的汇总。
    """
    global _DIRTY
    with _LOCK:
        items = [(k, list(v)) for k, v in _AGG.items()]
    items.sort(key=lambda kv: kv[1][1], reverse=True)
    lines = [f"=== 汇总 === 卡顿 {_STALL_TOTAL} 次；共 {len(items)} 个 span"]
    lines.append(f"{'累计ms':>9} {'次数':>6} {'最长ms':>8}  名字")
    for name, (n, total, mx) in items[:top]:
        lines.append(f"{total:9.0f} {n:6d} {mx:8.0f}  {name}")
    text = "\n".join(lines)
    if (_READY or enabled()) and (_DIRTY or top < 0):
        _write(text)
        _DIRTY = False
    return text


def stop() -> None:
    """收工：写汇总、停线程、关文件。"""
    global _STOP, _READY
    if not _READY:
        return
    report()
    _STOP = True
    _READY = False
    global _FH
    with _LOCK:
        try:
            if _FH is not None:
                _FH.close()
        except Exception:                    # noqa: BLE001
            pass
        _FH = None
