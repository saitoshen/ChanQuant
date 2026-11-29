# -*- coding: utf-8 -*-
"""把组合页「设置参数」对话框离屏渲染成 PNG，肉眼看两栏排版。

只用来看像素：两栏有没有并排、长标签有没有被挤成省略号、
右栏「机器学习（组合页跑会现场训练）」这类是不是撑破了宽度。

    python _tools/_shot_cross_dialog.py
"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# 别用 offscreen：那个平台下的字体没有中文字形，截出来全是方块，看不出省略号。
# 走真实 windows 平台 + WA_DontShowOnScreen，窗口不会真的弹出来。
os.environ.pop("QT_QPA_PLATFORM", None)

from PySide6.QtWidgets import QApplication, QFrame
from PySide6.QtCore import Qt
from PySide6.QtGui import QFont

from ttrade import strategy_store as SS
import gui.portfolio_page as PP

HERE = os.path.dirname(os.path.abspath(__file__))
ACCTS = ["天勤实盘", "快期模拟", "本地模拟"]


def shoot(cfg, accounts, out: str) -> None:
    app = QApplication.instance()
    dlg = PP.EditDialog(cfg, accounts, None, universe=None)
    dlg.setAttribute(Qt.WA_DontShowOnScreen, True)
    dlg.show()
    app.processEvents()
    hint = dlg.sizeHint()
    dlg.resize(max(dlg.minimumWidth(), hint.width()), hint.height())
    app.processEvents()
    dlg.grab().save(out)
    print(f"  已存 {os.path.basename(out)}  {dlg.width()} x {dlg.height()}"
          f"（理想 {hint.width()} x {hint.height()}）")
    for fr in dlg.findChildren(QFrame):
        if fr.objectName() == "SubCard":
            g = fr.geometry()
            print(f"    栏 min={fr.minimumSizeHint().width():>4} "
                  f"实际 x={g.x():>4} w={g.width():>4} h={g.height():>4}")
    lst = getattr(dlg, "lst_acct", None)
    if lst is not None:
        print(f"    账户表 {lst.count()} 行，高 {lst.height()}，"
              f"上限 {lst.maximumHeight()}")
    dlg.close()


def main():
    app = QApplication.instance() or QApplication([])
    # 真实窗口里 QSS 是 gui/app.py 的 main() 挂上去的；这里不挂就看不出卡片边框
    from gui.app import STYLE_SHEET
    app.setStyleSheet(STYLE_SHEET)
    app.setFont(QFont("Microsoft YaHei", 9))

    # 挑一条字段最全的：带筛池 + 两个周期 + legs
    lib = [c for c in SS.load_library() if getattr(c, "family", "") == "cross"]
    if not lib:
        print("策略库里没有截面策略")
        return 1
    lib.sort(key=lambda c: (str(getattr(c, "cross_pool_mode", "") or "") == "off",
                            str(getattr(c, "cross_step1_period", "") or "") == ""))

    for tag, label, cfg in (("full", "最全", lib[0]),
                            ("min", "最简", lib[-1])):
        print(f"[{label}] {cfg.title()}")
        print(f"  筛池={cfg.cross_pool_mode} 步1={cfg.cross_step1_period or '-'} "
              f"步2={cfg.cross_step2_period or '-'} "
              f"分配={cfg.cross_weight}/{cfg.cross_weight_scope}")
        shoot(cfg, [], os.path.join(HERE, f"_shot_cross_{tag}.png"))
        shoot(cfg, ACCTS, os.path.join(HERE, f"_shot_cross_{tag}_acct.png"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
