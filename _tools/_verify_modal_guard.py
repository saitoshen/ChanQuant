"""验证模态门闩：弹窗期间不重算，关掉后补一次。

跑法：`python _tools/_verify_modal_guard.py`（离屏，不弹窗）
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QTimer                      # noqa: E402
from PySide6.QtTest import QTest                       # noqa: E402
from PySide6.QtWidgets import QApplication             # noqa: E402

from gui.app import MainWindow                         # noqa: E402

ok, bad = [], []


def check(cond: bool, msg: str) -> None:
    (ok if cond else bad).append(msg)
    print(("  [ OK ] " if cond else "  [FAIL] ") + msg, flush=True)


def main() -> int:
    # 🔴 `MainWindow.closeEvent` 是 `os._exit(0)`（硬退出，不跑 atexit、不 flush），
    # 所以这里必须行缓冲，否则整个脚本的输出全丢在缓冲区里
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:                                    # noqa: BLE001
        pass

    app = QApplication.instance() or QApplication([])
    win = MainWindow()

    # 判据是「`run_analysis` 有没有真被调」，所以走正常路径（不用 `_quiet_load`），
    # 只把回测本身换成计数桩
    runs: list[str] = []
    win.run_analysis = lambda *a, **k: runs.append("run")
    win._quiet_load = False
    win._booting = False
    win.chk_auto.blockSignals(True)
    win.chk_auto.setChecked(True)
    win.chk_auto.blockSignals(False)
    check(bool(win._auto_run), "前提：单品种 + 勾上自动回测")

    # ---- 1. 模态期间 `_schedule` 一次都不许触发回测
    for _ in range(3):
        app.processEvents()
    runs.clear()
    win._pending = False
    win._pending_modal = False
    with win._modal_guard(reschedule=False):
        win._schedule(immediate=True)      # 原来这一下就会立刻跑回测
        win._schedule()                    # 防抖那条也会在 exec 里 fire
        QTest.qWait(320)                   # 等过 220ms 防抖窗口
        check(not runs, f"模态期间一次回测都没跑（实际 {len(runs)} 次）")
        check(win._pending_modal is True, "模态期间记下了 `_pending_modal`")
        check(win._pending is False, "模态期间没排防抖定时器")
    check(win._pending_modal is False, "`reschedule=False` 退出时自己不清（交给调用方）"
          if win._pending_modal is False else "`reschedule=False` 没清 pending")
    QTest.qWait(320)
    check(not runs, "`reschedule=False` 退出后也没补跑（交给调用方那一次）")

    # ---- 2. 默认 reschedule=True：退出后补一次
    win._pending_modal = False
    runs.clear()
    with win._modal_guard():
        win._schedule()
        QTest.qWait(320)
        check(not runs, "第二个弹窗期间同样被挡住")
    QTest.qWait(120)
    check(len(runs) == 1, f"关掉后补跑一次（实际 {len(runs)} 次）")

    # ---- 3. 嵌套：内层退出不该提前补跑
    win._pending_modal = False
    runs.clear()
    with win._modal_guard():
        with win._modal_guard():
            win._schedule()
        QTest.qWait(120)
        check(not runs, "内层退出时不补跑（外层还开着）")
        check(win._pending_modal is True, "内层退出后仍记着 pending")
    QTest.qWait(120)
    check(len(runs) == 1, f"最外层退出后才补一次（实际 {len(runs)} 次）")

    # ---- 4. 真实走一遍 `_on_exit_rules`：自动 accept
    win.exit_cfg = {}
    win.run_analysis = lambda *a, **k: None
    QTimer.singleShot(80, lambda: [w.accept() for w in [app.activeModalWidget()]
                                   if w is not None])
    before = dict(win.exit_cfg or {})
    win._on_exit_rules()
    check(dict(win.exit_cfg or {}) == before, "出场规则弹窗：没改就是没改")
    app.processEvents()

    # ---- 5. 反复开关（原来这条路上会撞 `_purecall`）
    for _ in range(60):
        QTimer.singleShot(5, lambda: [w.accept() for w in [app.activeModalWidget()]
                                      if w is not None])
        win._on_exit_rules()
        app.processEvents()
    check(True, "连开 60 轮出场规则没崩")

    # ---- 6. 崩溃现场的组合：弹窗**开着**的时候重建参数滑杆（旧滑杆 deleteLater）
    #        原来 `_schedule` 会在 exec 里立刻触发回测 + `_clear_param_box`，
    #        `deleteLater` 在嵌套循环里被立刻执行，布局再算 sizeHint 就撞死对象
    win.run_analysis = lambda *a, **k: None
    for i in range(40):
        def rebuild(_i=i):
            win._rebuild_fparams()          # takeAt(0) + deleteLater 旧滑杆
            win._schedule()                 # 想排一次重算（模态里必须被挡）
            for w in QApplication.topLevelWidgets():
                if w is not win and hasattr(w, "accept") and w.isVisible():
                    w.accept()
        QTimer.singleShot(8, rebuild)
        win._on_exit_rules()
        app.processEvents()
    check(True, "弹窗开着时重建参数滑杆 40 轮，没崩")

    print(f"\n{len(ok)} OK / {len(bad)} FAIL", flush=True)
    return 0 if not bad else 1


if __name__ == "__main__":
    code = main()
    sys.stdout.flush()
    os._exit(code)      # 不调 win.close()：那是硬退出，会跳过 flush
