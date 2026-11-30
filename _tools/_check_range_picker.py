# -*- coding: utf-8 -*-
"""RangePicker 的取值 / 回填 / 默认值自检（真 QApplication，不落屏）。"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtCore import Qt, QDate
from PySide6.QtWidgets import QApplication

from gui.range_picker import RangePicker, YEAR_CHOICES, CUSTOM

app = QApplication.instance() or QApplication(sys.argv)
p = RangePicker()
p.setAttribute(Qt.WA_DontShowOnScreen, True)

assert p.value() == (0.0, "", ""), f"默认应是全部历史：{p.value()}"
assert p.summary() == "全部历史"
assert p.box_custom.isHidden()      # 父窗口没显示，isVisible() 恒 False

start = p.dt_start.date()
assert start.addYears(1) == QDate.currentDate() or abs(start.daysTo(QDate.currentDate()) - 365) <= 1, \
    f"开始日期默认不是一年前：{start.toString()}"
assert p.chk_latest.isChecked(), "结束日期默认应不设（到最新）"

p.cb.setCurrentIndex(p.cb.findData(3.0))
assert p.value() == (3.0, "", "") and p.summary() == "近 3 年"

p.cb.setCurrentIndex(p.cb.findData(CUSTOM))
assert not p.box_custom.isHidden(), "选自定义后日期行没展开"
y, s, e = p.value()
assert y == 0.0 and s == start.toString("yyyy-MM-dd") and e == "", \
    f"自定义默认值不对：{p.value()}"
assert p.summary() == f"{s} ~ 最新"

p.chk_latest.setChecked(False)
p.dt_end.setDate(QDate(2026, 6, 30))
y, s, e = p.value()
assert (y, e) == (0.0, "2026-06-30"), f"结束日期没写进 value：{p.value()}"

p.set_value(2.0)
assert p.value() == (2.0, "", "") and p.box_custom.isHidden()
p.set_value(0.0, "2025-11-30", "")
assert p.value() == (0.0, "2025-11-30", "") and p.is_custom()
assert p.summary() == "2025-11-30 ~ 最新"

# 兼容层：老用例按索引点档位
p.setCurrentIndex(0)
assert p.currentData() == 0.0 and p.value()[0] == 0.0

print("[PASS] RangePicker 默认值 / 取值 / 回填 / 兼容层")
