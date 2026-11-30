"""回测区间选择器：年份档 + 精确起止日。

策略研究页（`gui/app.py`）和策略交易「设置参数」对话框（`gui/portfolio_page.py`）
都要选「回测算哪一段」。**两处必须是同一个控件**：以前各写一个 `QComboBox`，
两边的档位顺序就不一样（研究页 0=近1年、组合页 0=全部历史），自检里按索引点
选区间的用例因此指着两个不同的东西。

三档语义（判据在 `ttrade.replay.range_of()`，这里只负责收集）：

* 「全部历史」/「近 N 年」—— 写 `cfg.range_years`，起止日留空；
* 「自定义起止日」—— 写 `cfg.bt_start` / `cfg.bt_end`，`range_years` 归零。

结束日期留空 = **到最新**（默认就是这个）；开始日期默认取「今天往前一年」，
和用户直觉一致（选自定义的人绝大多数就是想说「最近这一年，但我要自己看日期」）。
"""

from __future__ import annotations

from PySide6.QtCore import QDate, Signal
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDateEdit, QHBoxLayout,
                               QLabel, QVBoxLayout, QWidget)

#: 下拉里「年数档」的顺序。0.0 = 全部历史。**顺序就是界面顺序**，别在调用点
#: 再写一份 —— 自检和 smoke 用例都按这里的索引点选。
YEAR_CHOICES = [
    ("全部历史", 0.0),
    ("近 1 年", 1.0),
    ("近 2 年", 2.0),
    ("近 3 年", 3.0),
    ("近 5 年", 5.0),
    ("近 10 年", 10.0),
]

#: 自定义档在下拉里的数据值。字符串而不是 `None`：`findData(None)` 在 Qt 里
#: 会把 None 当成「没找到」的返回标志，用起来分不清。
CUSTOM = "custom"

TEXT_CUSTOM = "自定义起止日"

_DATE_FMT = "yyyy-MM-dd"


def _qdate(s: str) -> QDate | None:
    """`YYYY-MM-DD` → QDate，认不出来返回 None。"""
    s = str(s or "").strip()
    if not s:
        return None
    d = QDate.fromString(s, _DATE_FMT)
    return d if d.isValid() else None


class RangePicker(QWidget):
    """回测区间控件。`value()` 给出 `(years, start, end)`，直接喂给配置。"""

    changed = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(4)

        self.cb = QComboBox()
        for text, years in YEAR_CHOICES:
            self.cb.addItem(text, years)
        self.cb.addItem(TEXT_CUSTOM, CUSTOM)
        # 默认「全部历史」（index 0）：和策略库 `range_years=0` 的语义一致。
        # 以前研究页默认近 3 年、组合页默认全部，同一条策略两页显示不同笔数，
        # 用户只会认为算错了（实测 204 笔 vs 641 笔）。
        self.cb.setCurrentIndex(0)
        self.cb.setToolTip(
            "回测和策略都只算这一段（起点前多留 250 根让均线预热，图上不显示）。\n"
            "默认「全部历史」—— 和研究页 / 策略库的口径一致，两处数字才对得上。\n"
            "选「自定义起止日」可以精确指定；结束日期不填就是到最新。"
        )
        lay.addWidget(self.cb)

        # 自定义那一行：只在选了「自定义」时出现，平时不占版面高度
        self.box_custom = QWidget()
        cl = QVBoxLayout(self.box_custom)
        cl.setContentsMargins(0, 0, 0, 0)
        cl.setSpacing(4)

        row1 = QHBoxLayout()
        row1.setContentsMargins(0, 0, 0, 0)
        row1.setSpacing(6)
        row1.addWidget(QLabel("开始"))
        self.dt_start = QDateEdit()
        self.dt_start.setDisplayFormat(_DATE_FMT)
        self.dt_start.setCalendarPopup(True)
        self.dt_start.setDate(QDate.currentDate().addYears(-1))
        self.dt_start.setToolTip("从哪一天开始算（含当天）。前面会自动多留预热段。")
        row1.addWidget(self.dt_start, 1)
        cl.addLayout(row1)

        row2 = QHBoxLayout()
        row2.setContentsMargins(0, 0, 0, 0)
        row2.setSpacing(6)
        row2.addWidget(QLabel("结束"))
        self.dt_end = QDateEdit()
        self.dt_end.setDisplayFormat(_DATE_FMT)
        self.dt_end.setCalendarPopup(True)
        self.dt_end.setDate(QDate.currentDate())
        self.dt_end.setToolTip("算到哪一天（含当天）。勾上「到最新」就跟着数据走。")
        row2.addWidget(self.dt_end, 1)
        # 🔴 默认勾上：用户要的是「看到今天」。实盘侧这个字段本来就会被忽略
        # （`replay.range_of(live=True)`），勾不勾都不影响下单
        self.chk_latest = QCheckBox("到最新")
        self.chk_latest.setChecked(True)
        self.chk_latest.setToolTip(
            "结束日期不设 = 一直算到最新一根。\n"
            "不勾就固定在那里 —— 之后新进来的行情不会算进这段回测。")
        row2.addWidget(self.chk_latest)
        cl.addLayout(row2)

        lay.addWidget(self.box_custom)
        self.box_custom.setVisible(False)

        self.cb.currentIndexChanged.connect(self._on_mode)
        self.dt_start.dateChanged.connect(self._on_date)
        self.dt_end.dateChanged.connect(self._on_date)
        self.chk_latest.toggled.connect(self._on_latest)
        self._on_latest(True, emit=False)

    # ---- 内部 ----

    def _on_mode(self, *_a) -> None:
        """切到「自定义」时展开日期行。日期保持原样 —— 来回切档不该把用户
        挑好的日期冲掉（初值在 `__init__` 里已经给成「今天往前一年」）。"""
        self.box_custom.setVisible(self.is_custom())
        self._emit()

    def _on_latest(self, on: bool, emit: bool = True) -> None:
        self.dt_end.setEnabled(not on)
        if emit:
            self._emit()

    def _on_date(self, *_a) -> None:
        """起止颠倒时把终点顶到起点，别让用户存出一段空回测。"""
        if not self.chk_latest.isChecked() and self.dt_end.date() < self.dt_start.date():
            self.dt_end.setDate(self.dt_start.date())
        self._emit()

    def _emit(self, *_a) -> None:
        self.changed.emit()

    # ---- 对外 ----

    def is_custom(self) -> bool:
        return self.cb.currentData() == CUSTOM

    def value(self) -> tuple[float, str, str]:
        """`(years, start, end)`。年份档时后两个是空串；自定义时 years 为 0。"""
        if self.is_custom():
            start = self.dt_start.date().toString(_DATE_FMT)
            end = "" if self.chk_latest.isChecked() \
                else self.dt_end.date().toString(_DATE_FMT)
            return 0.0, start, end
        try:
            return float(self.cb.currentData() or 0), "", ""
        except (TypeError, ValueError):
            return 0.0, "", ""

    def set_value(self, years: float = 0.0, start: str = "",
                  end: str = "") -> None:
        """从配置回填。有 `start` 就进自定义档，否则按年数找档位。"""
        d = _qdate(start)
        if d is not None:
            self.cb.setCurrentIndex(self.cb.findData(CUSTOM))
            self.dt_start.setDate(d)
            e = _qdate(end)
            self.chk_latest.setChecked(e is None)
            if e is not None:
                self.dt_end.setDate(e)
            self.box_custom.setVisible(True)
            return
        try:
            y = float(years or 0)
        except (TypeError, ValueError):
            y = 0.0
        i = self.cb.findData(y)
        # 手改过的 json 可能写着 4 年这种没有对应档位的值 —— 落到「全部历史」
        # 会让用户以为配置丢了；就地加一档近似的，比静默改口径强
        if i < 0 and y > 0:
            label = f"近 {y:g} 年"
            self.cb.insertItem(len(YEAR_CHOICES), label, y)
            i = self.cb.findData(y)
        self.cb.setCurrentIndex(max(i, 0))

    def set_years(self, years: float) -> None:
        """只按年数选档（自检 / smoke 用，等价于以前 `cb_range.setCurrentIndex`）。"""
        self.set_value(years)

    def summary(self) -> str:
        """一句话文案，给标题和确认框用。"""
        years, start, end = self.value()
        if start:
            return f"{start} ~ {end or '最新'}"
        return f"近 {years:g} 年" if years > 0 else "全部历史"

    # ---- 兼容层：老用例按 QComboBox 的用法点这里 ----

    def setCurrentIndex(self, i: int) -> None:      # noqa: N802 - Qt 风格
        self.cb.setCurrentIndex(int(i))

    def currentIndex(self) -> int:                   # noqa: N802
        return self.cb.currentIndex()

    def currentData(self):                           # noqa: N802
        return self.cb.currentData()

    def findData(self, v):                           # noqa: N802
        return self.cb.findData(v)


__all__ = ["RangePicker", "YEAR_CHOICES", "CUSTOM", "TEXT_CUSTOM"]
