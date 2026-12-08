"""最小复现：反复创建 / exec / 销毁 ExitRuleDialog，看是否崩。

用法：
    python _tools/_repro_exit_dialog.py [次数] [--show]

默认 offscreen（不弹窗）；加 `--show` 用真实窗口。
退出码 0 = 跑完没崩；非 0 = 崩了（Windows 上 abort 一般是 0xc0000409）。
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

N = int(sys.argv[1]) if len(sys.argv) > 1 and sys.argv[1].isdigit() else 40
SHOW = "--show" in sys.argv
if not SHOW:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QTimer                      # noqa: E402
from PySide6.QtWidgets import QApplication, QDialog, QMainWindow, QPushButton  # noqa: E402

from gui.exit_dialog import ExitRuleDialog             # noqa: E402

MODES = ("score", "tier", "abs", "box")


def one_round(win, i: int) -> None:
    cfg = {"exit_mode": MODES[i % 4], "exit_sl": bool(i % 2),
           "exit_tiers": [[2.0, 2.0], [4.0, 1.2], [6.0, 0.8]]}
    dlg = ExitRuleDialog(cfg, win)
    # 模拟用户在弹窗里折腾：切口径、点恢复默认、再点确定
    QTimer.singleShot(10, lambda: dlg.rb[MODES[(i + 1) % 4]].setChecked(True))
    QTimer.singleShot(20, dlg._reset)
    QTimer.singleShot(30, lambda: dlg.rb[MODES[i % 4]].setChecked(True))
    QTimer.singleShot(45, dlg.accept)
    if dlg.exec() != QDialog.Accepted:
        print(f"  [{i}] 非 Accepted")
    print(f"[{i}] mode={MODES[i % 4]} 关闭后 ok，引用 {sys.getrefcount(dlg)}")


def main() -> int:
    app = QApplication(sys.argv[:1])
    win = QMainWindow()
    btn = QPushButton("x", win)
    win.setCentralWidget(btn)
    win.show()
    print(f"跑 {N} 轮，QPA={os.environ.get('QT_QPA_PLATFORM', 'windows')}")
    for i in range(N):
        one_round(win, i)
        app.processEvents()
    print("全部跑完，没崩")
    return 0


if __name__ == "__main__":
    sys.exit(main())
