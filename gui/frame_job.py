"""把 `frame_build.build_frame()` 丢到线程池跑 —— 装配不占主线程。

## 为什么（2026-12-09 用户：图形刷新别卡主程序）

`build_frame()` 是纯 CPU + 本地 IO（读 DuckDB、挂衍生列、拼帧），一帧实测
**0.3~0.9 秒**（RB 1h 814ms / I 5m 869ms）。它原来跑在 Qt 主线程的
`_apply_live_bars` 里，于是：

- 实时推送 0.4~0.8 秒一帧，装配又要 0.8 秒 ⇒ 事件队列越积越长，界面「点了没反应」；
- 用户切到别的页面、点下单按钮，都得排在一次装配后面。

现在装配整体进 `QThreadPool`，主线程只做两件事：收结果、画图。规则和
`_apply_live_bars` 已有的「正在画就丢帧」配合起来：

    push(live)          # 主线程：只记下最新一帧的参数
        ↓
    worker.build_frame  # 线程池：装配（可被新一帧覆盖）
        ↓
    on_frame(Frame)     # 主线程：算末根信号 + 画图（这一段才是必须串行的）

**同一时刻只允许一个在算**（`_busy`）：实时图只关心最新那帧，排三个旧帧没有意义。
新帧到来时覆盖 `_pending`，正在算的那个跑完再看有没有新的。
"""

from __future__ import annotations

import time

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal

from ttrade import frame_build as FB


class _Job(QRunnable):
    """一次装配。信号在构造时绑好 —— worker 线程里不能直接调 Qt 对象。"""

    def __init__(self, token: int, req: FB.FrameReq, emit) -> None:
        super().__init__()
        self.token = token
        self.req = req
        self._emit = emit

    def run(self) -> None:                  # noqa: D102 - QRunnable 接口
        import pandas as pd

        try:
            f = FB.build_frame(self.req)
        except Exception as exc:            # noqa: BLE001 - 装配失败不能打死线程池
            f = FB.Frame(pd.DataFrame(), FB.NO_HISTORY,
                         f"装配失败：{type(exc).__name__}: {exc}")
        self._emit(self.token, f)


class FrameWorker(QObject):
    """一个「装配槽」：研究页一个、回测页一个，互不排队。

    - `submit(req)`：投一帧（旧的在算就覆盖待算的，最多积 1 帧）；
    - `frame_ready(token, Frame)`：装配完成；
    - `dropped`：统计被覆盖掉的帧数（诊断卡顿用）。
    """

    frame_ready = Signal(int, object)
    dropped = Signal(int)

    def __init__(self, parent=None, max_threads: int = 1) -> None:
        super().__init__(parent)
        self._pool = QThreadPool(self)
        # 装配是 CPU 密集（读库 + pandas），一个槽一个线程就够：多开会和主线程
        # 抢 GIL，反而更卡
        self._pool.setMaxThreadCount(max(1, int(max_threads)))
        self._busy = False
        self._pending: tuple[int, FB.FrameReq] | None = None
        self._token = 0
        self._dropped = 0
        self.last_cost = 0.0

    # ---- 对外 ----

    def submit(self, req: FB.FrameReq) -> int:
        """投一帧，返回 token。正在算的话只保留最新那一个待算。"""
        self._token += 1
        tok = self._token
        if self._busy:
            if self._pending is not None:
                self._dropped += 1
                self.dropped.emit(self._dropped)
            self._pending = (tok, req)
            return tok
        self._start(tok, req)
        return tok

    def cancel_pending(self) -> None:
        """丢掉待算的那帧（切品种 / 关页面时用）。正在算的那帧会跑完再报。"""
        self._pending = None

    def wait(self, ms: int = 5000) -> bool:
        return self._pool.waitForDone(ms)

    @property
    def busy(self) -> bool:
        return self._busy

    # ---- 内部 ----

    def _start(self, tok: int, req: FB.FrameReq) -> None:
        self._busy = True
        self._t0 = time.monotonic()
        job = _Job(tok, req, self._done)
        job.setAutoDelete(True)
        self._pool.start(job)

    def _done(self, tok: int, f: FB.Frame) -> None:
        # 注意：这里可能还跑在**线程池线程**里（QRunnable 里 emit 的槽默认直连）。
        # 不能碰 Qt 控件 —— 所以只改自己的状态、转发信号；真正画图由主线程的
        # 槽去做（`frame_ready` 跨线程会自动排队）。
        self._busy = False
        self.last_cost = max(0.0, time.monotonic() - getattr(self, "_t0", 0.0))
        nxt = self._pending
        self._pending = None
        self.frame_ready.emit(tok, f)
        if nxt is not None:
            self._start(*nxt)
