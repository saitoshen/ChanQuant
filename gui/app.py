"""ChanQuant 禅量 —— PySide6 桌面程序。

功能：
- 左侧选择标的 / 策略族（规则 or 因子）/ 参数 / 显示区间 / 仓位口径
- 「K线与信号」页：**前复权** K 线（最新一根等于真实盘面价，实盘按它算手数）、
  策略指标线、持仓区间底色、买卖信号标记（画在信号后的下一根开盘）、成交量，
  因子策略下额外画一行因子分数；双击出十字光标读单根行情
- 「绩效对比」页：策略 vs 买入持有的资金曲线、回撤曲线、指标对比表
- 「因子分析」页：全因子 IC/ICIR/t 值一览 + IC 时序、衰减、分位收益、
  模型重要度
"""

from __future__ import annotations

import copy
import os
import re
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, replace

# 直接运行 gui/app.py 时，sys.path[0] 是 gui/ 目录，需要把项目根目录补进去，
# 否则 from ttrade.* 会报 ModuleNotFoundError（双击 bat 启动时同样受影响）。
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from ttrade.paths import bundle_root, cache_dir, data_dir as resolve_data_dir, log_dir

# 资源根目录：源码运行时是项目目录，PyInstaller 打包后是 sys._MEIPASS。
# 数据目录、matplotlib 缓存都必须走 ttrade.paths，不能再用 ROOT 拼——
# 打包成 macOS .app 后 ROOT 所在的卷是只读的，写入会静默失败。
ASSET_ROOT = bundle_root()

#: 自检进程。`ttrade/selftest.py` 会建主窗口、跑几十项检查之后再 `win.close()`，
#: 而 `closeEvent` 在正常运行时是**硬退出**（见那里的注释）—— 自检里必须放行，
#: 否则检查被拦腰砍断，还会留下一个 exit=0 的假绿。
def _in_selftest() -> bool:
    """当前进程是不是自检。三条路都认：`--selftest`、`python -m ttrade.selftest`、
    环境变量（打包后的 exe 也是 `--selftest`，但脚本调起时要能显式指定）。"""
    return ("--selftest" in sys.argv
            or "ttrade.selftest" in " ".join(sys.argv[:3])
            or str(os.environ.get("CHANQUANT_SELFTEST", "")).strip()
            not in ("", "0"))


_SELFTEST_MODE = _in_selftest()


def app_icon():
    """窗口图标。找不到就返回空 QIcon，绝不让它把启动搞挂。

    打包后 `packaging/icon.png` 随 datas 一起进包；源码运行时就在项目目录下。
    exe 自己的图标由 PyInstaller 从 icon.ico 嵌，但窗口图标 Windows 只在没有
    显式设置时才拿 exe 的 —— 源码运行（python launcher.py）根本没 exe 图标，
    所以这里统一设一次，两种运行方式看起来一样。
    """
    from PySide6.QtGui import QIcon

    # 优先用**带多尺寸**的那份：Windows 认 .ico、macOS 认 .icns，它们里面
    # 16/32/48 各有一张，任务栏和 Alt+Tab 才不会把 1024 的图硬缩成糊的。
    # .png 只是兜底（Linux、或者图标没重新生成过的时候）
    names = ("icon.ico", "icon.icns") if sys.platform == "win32" else \
            ("icon.icns", "icon.ico") if sys.platform == "darwin" else \
            ("icon.png",)
    for name in names + ("icon.png",):
        path = os.path.join(ASSET_ROOT, "packaging", name)
        if os.path.exists(path):
            icon = QIcon(path)
            if not icon.isNull():
                return icon
    return QIcon()

# matplotlib 缓存目录必须在导入 pyplot 之前指定。放在用户缓存目录而不是包内，
# 因为 .app 签名后不可写，且字体缓存重建一次要几秒。
os.environ.setdefault("MPLCONFIGDIR", cache_dir("mpl"))

import matplotlib

matplotlib.use("QtAgg")

import matplotlib.pyplot as plt
import pandas as pd

from PySide6.QtCore import QObject, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLayout,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QSpinBox,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ttrade import (barclock, costs, factors, live_data, mlmodels, symbols_info,
                    tqdata, tqlive)
from ttrade import cross as cross_engine
from ttrade import factor_strategy as fstrat
from ttrade import frame_build
from ttrade import replay
from ttrade import strategy_filter as sfilter
# 崩溃取证：主线程「现在在干什么」。心跳栈平时只到 `exec()`，看不出死在
# 回测的哪一步（2026-12-07 那次 0xc0000409 就卡在这儿）。只做一次字符串赋值
from ttrade.crashlog import stage as _stage
from ttrade import strategy_store as SStore
from ttrade.tqsdk_symbols import contract_key
from ttrade import strategy_templates as TPL
from gui.agent_page import AgentPage
from gui.cross_dialog import CrossSetupDialog
from gui.data_page import DataPage
from gui.live import LiveController
from gui.pickers import ContractPicker, SymbolPicker
from gui.portfolio_page import LibraryDialog, PortfolioPage
from gui.range_picker import RangePicker
from gui.result_view import ResultView, ViewCtx, set_tab_visible
from gui.trade_page import TradePage
from ttrade.backtest import (
    BacktestConfig, _to_daily, bars_per_year, buy_and_hold, combine,
    combine_trades, run_backtest,
)
from ttrade.eastmoney import load_local
from ttrade.strategies import (
    STRATEGIES, available_text, param_label, resolve_key, run_strategy,
)
from ttrade.universe import UNIVERSE, cn_name, sector_of

DATA_DIR = resolve_data_dir("us")

# ------------------------------------------------------------------ 样式常量
# 图表的配色和 K 线窗口常量都在 `gui/result_view.py` 里 —— 这一页只剩侧边栏和
# 状态灯，用到颜色的地方只有下面四个。
C_TEXT = "#1f2937"
C_MUTED = "#6b7280"
C_UP = "#d92b2b"      # 红涨
C_DOWN = "#0f9d58"    # 绿跌

# ---- 策略研究页的版面尺寸（2026-12-09 按用户要求放大）
#
# 两者都是「原值 × 倍率」，改的时候一起改，别只改一处：
# `SIDE_W` = 原 360 × 1.5 —— 因子表 6 列（因子/周期/用/反/口径/权重）在 360px
#   下周期按钮会被挤成两行，横向滚动条常驻；
# `FACTOR_TABLE_H` = 原 176 × 3 —— 库里两百多个因子，176px 只露 8 行，
#   勾三个就得来回滚。
SIDE_W = 540
FACTOR_TABLE_H = 528

# 周期。日线有**两个源**：Tushare（20 年、复权因子）和天勤（十年出头）。
# 分钟级只有天勤。两个日线的主力换月口径不同（天勤按自己的规则，Tushare 按
# 自己的），所以跨周期的绝对价位会有细微差异 —— 这是数据源差异，不是 bug。
#
# 键名特意分开：老配置里的 `period="1d"` 一直是 Tushare，不能因为加了天勤日线
# 就悄悄换源（历史长度和价格都会变），所以天勤日线用 `1d_tq`。
PERIOD_1D = "1d"            # Tushare 日线，显示为「日线Tushare」
PERIOD_1D_TQ = "1d_tq"      # 天勤日线，显示为「日线」
# 2 日 / 周线由**日线合成**，不下载，两套并存（2026-11-25）：
# `2d`/`1w` 底料是 Tushare 日线、`2d_tq`/`1w_tq` 底料是天勤日线；展期源各跟各的
# 底料（Tushare 合成配 Tushare 展期、天勤合成配天勤展期），两套不混。
GUI_PERIODS = (
    [PERIOD_1D_TQ, PERIOD_1D]
    + [p for p in tqdata.PERIOD_ORDER if p != PERIOD_1D_TQ]
)
PERIOD_LABEL = dict(tqdata.PERIOD_LABEL, **{PERIOD_1D: "日线Tushare"})


def live_bar_key(ts, period: str):
    """实时帧的「这一根 bar」稳定标识，用来判断是不是真换了 bar。

    🔴 不能直接拿 `df.index[-1]` 比。天勤原生周期的时间戳是 bar 起点，一根之内
    不变；但 15m/30m/2h/4h 是 `tqdata.resample()` 用 5m/1h 现合的，`merge_bars`
    把**最后一根源 bar 的时间**当合成 bar 的索引 —— 15m 在 09:10、09:15、
    09:20 会给出三个不同的时间戳，而它们其实是同一根 09:00 的 bar。老代码
    `ts_new != _live_last` 因此一根 bar 重算三遍（1h 十二遍），每遍都跑完整
    回测 + `show_result()` 重建五页，研究页一开实时就被拖住。

    这里把时间戳折到**目标周期的桶起点**：5m 按 5 分钟、15m 按 15 分钟……
    日线按自然日。有了它，同一根 bar 内无论来多少帧都只算价格刷新。
    """
    if ts is None:
        return None
    t = pd.Timestamp(ts)
    sec = int(barclock.rt_sec(period) or 0)
    if sec <= 0 or sec >= 86400:
        return t.normalize()
    return t.floor(pd.Timedelta(seconds=sec))


def join_keep_attrs(left: pd.DataFrame, right: pd.DataFrame, **kw) -> pd.DataFrame:
    """`left.join(right, **kw)` 并把 `left.attrs` 原样带过去。

    🔴 pandas 的 `join`（merge 系列）**不传播 `df.attrs`**，而
    `factors_ext._symbol()` 靠 `attrs["symbol"]` 认品种。研究页实时帧为了把
    上次回测的结果列接回历史段，会 `calc.join(base[extra])` —— attrs 一丢，
    `_fund()` 直接返回全 NaN，基本面因子（仓单 / 库存 / 利润 / 现货 / 基差…）
    在最新那根 bar 上全部变成 NaN。

    2026-12-17 用户现场：P（棕榈油）日线 12-17，研究页「仓单变化 5 日」NaN、
    查看回测同一根有值；而展期族（读已挂上的 c1_/o6_ 列）不受影响 —— 差的
    就是这一条 attrs。
    """
    attrs = dict(getattr(left, "attrs", {}) or {})
    out = left.join(right, **kw)
    if attrs:
        try:
            out.attrs.update(attrs)
        except Exception:                        # noqa: BLE001 - 带不过去就按原样
            pass
    return out


# ------------------------------------------------------------------ 策略族
# 两个大类：规则策略（原有 5 个）、因子策略（单/多/机器学习）。
# 「因子过滤」不是独立大类，而是规则策略的一个可选开关 —— 它只做减法，
# 拿掉规则本来要开的仓，不自己产生信号。
FAMILY_RULE = "rule"
FAMILY_FACTOR = "factor"
FAMILY_CROSS = "cross"

# 多因子表格的列号。**一律用常量**：这张表从 4 列扩到 5 列时（加了「周期」），
# 散在各处的 `item(r, 2)` 全是「反」还是「用」这种问题，靠肉眼是查不出来的
COL_NAME, COL_PERIOD, COL_USE, COL_REV, COL_METHOD, COL_W = 0, 1, 2, 3, 4, 5


class _StayOpenMenu(QMenu):
    """点了勾选项不收起，能连着勾好几档周期。

    QMenu 默认点一下就关。周期要「本周期 + 日线 + 周线」三档时，关一次就得
    重新展开一次 —— 一屏八行、每行都要这么点，没人受得了。这里只对**可勾选**
    的项拦一道：点它等于翻状态，菜单留着；点空白或别的项还是正常关闭。
    """

    def mouseReleaseEvent(self, event):  # noqa: N802 - Qt 的命名
        act = self.actionAt(event.position().toPoint())
        if act is not None and act.isCheckable():
            act.trigger()
            return
        super().mouseReleaseEvent(event)


# 周期短名：表格那一列只有 84px，全称拼起来会被省略号截掉。单档时用全称
# （「本周期」「周线」都放得下），多档时用这套短名 + 加号（「本+日+周」）
_PERIOD_SHORT = {"": "本", "1d_tq": "日", "1d": "日T", "2d": "2日", "1w": "周"}


def _short_period(p: str) -> str:
    p = str(p or "")
    return _PERIOD_SHORT.get(p, p)


class PeriodButton(QToolButton):
    """周期选择：同一个因子可以同时勾几档周期。

    做成「按钮 + 勾选菜单」而不是 QComboBox：Qt 的下拉单击就收起，勾第二档
    得重新展开一次。按钮上的字是这个因子当前用到的周期，一行里就能看出
    「本+日+周」这种组合。
    """

    changed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setPopupMode(QToolButton.InstantPopup)
        self.setToolButtonStyle(Qt.ToolButtonTextOnly)
        # 行高只有 21px，全局样式里的 padding / min-height 会把控件撑到 30px
        # 压到下一行去，这里单独压扁
        self.setStyleSheet(
            "QToolButton{border:1px solid #3b4353; border-radius:3px;"
            " padding:0 1px; font-size:11px; background:transparent;}"
            "QToolButton::menu-indicator{width:0px; height:0px;}"
            "QToolButton:hover{border-color:#5a6478;}"
        )
        self.setFixedHeight(19)
        self.setCursor(Qt.PointingHandCursor)
        self._menu = _StayOpenMenu(self)
        self._acts: list = []
        self._quiet = False
        # `InstantPopup` 只是「点一下就把菜单弹出来」，菜单本身得挂上去 ——
        # 忘了这一句按钮就是个纯装饰，点了什么都不发生（而且不报错）
        self.setMenu(self._menu)
        self._add("本周期", "")
        for p in GUI_PERIODS:
            self._add(PERIOD_LABEL.get(p, p), p)
        self.setPeriods([""])

    def _add(self, text: str, data: str) -> None:
        act = self._menu.addAction(text)
        act.setCheckable(True)
        act.setData(data)
        act.triggered.connect(lambda _checked=False, a=act: self._on_pick(a))
        self._acts.append(act)

    # ---- 读写
    def periods(self) -> list[str]:
        """勾中的周期，空串表示「跟策略周期走」。"""
        return [str(a.data() or "") for a in self._acts if a.isChecked()]

    def setPeriods(self, periods) -> None:
        want = [str(p or "") for p in (periods or [])] or [""]
        self._quiet = True
        for a in self._acts:
            a.setChecked(str(a.data() or "") in want)
        self._quiet = False
        self._refresh()

    # ---- 交互
    def _on_pick(self, act) -> None:
        # 至少留一档：一档都不勾等于「这个因子不参与合成」，那件事该由「用」列
        # 表达。两处都能表达同一件事，出问题时查不出是谁干的
        if not self.periods():
            act.setChecked(True)
        self._refresh()
        if not self._quiet:
            self.changed.emit()

    def _label(self, ps: list[str]) -> str:
        """按钮上的字。列宽只有 58px，放不下就一层层退化。

        「本周期+日线+周线」这种全称一定放不下；短名拼（本+日+周）多数时候够，
        四档以上就只剩「N 档」了 —— 完整的勾选永远在菜单和 tooltip 里，按钮上
        只需要「这行跟别人不一样」这个信息。
        """
        if ps == [""]:
            return "本周期"
        shorts = [_short_period(p) for p in ps]
        room = max(0, self.width() - 8)
        fm = self.fontMetrics()
        # 「本+日+周」放不下就换细一点的间隔号（本·日·周），再放不下就只报档数
        for sep in ("+", "·"):
            txt = sep.join(shorts)
            if room <= 0 or fm.horizontalAdvance(txt) <= room:
                return txt
        return f"{len(ps)} 档"

    def resizeEvent(self, event):  # noqa: N802 - Qt 的命名
        super().resizeEvent(event)
        # 宽度变了要重算一次：`_label` 是按当前宽度决定用全名还是「N 档」的
        self._refresh()

    def _refresh(self) -> None:
        ps = self.periods() or [""]
        self.setText(self._label(ps))
        names = [PERIOD_LABEL.get(p, p) for p in ps if p]
        self.setToolTip(
            "这个因子在哪些周期上各算一份。\n\n"
            "「本周期」= 跟策略的周期走。勾了别的周期就是跨周期引用，"
            "同一个因子可以在几个周期上同时用 —— 比如日线动量 + 周线动量"
            "各占一列一起合成。\n\n"
            "大周期的 bar 只在**收完之后**才允许被小周期看到，"
            "所以不会用到未来数据。\n\n"
            "当前：" + "、".join(["本周期"] + names if "" in ps else names)
        )


FAMILIES = [
    (FAMILY_RULE, "规则策略", "经典技术指标，阈值/交叉直接产生信号"),
    (FAMILY_FACTOR, "因子策略", "因子分数过阈值进出场，可单因子/多因子/机器学习"),
    (FAMILY_CROSS, "截面策略",
     "拿一批品种横向比强弱：截面对冲（多强空弱），或截面选品种后再跑时序策略"),
]

# 截面策略的两种玩法
CROSS_MODES = [
    ("hedge", "截面对冲", "多最强的 top X%、空最弱的 bottom X%，多空合在一起分钱"),
    ("select", "截面选品种 + 时序交易",
     "池内每个品种各分一份钱，由自己的时序策略决定多空；截面分数只决定分多少钱"),
]

# 截面策略「资金分配」（多空**合在一起**分）。**默认风险平价**：铜的日波动是
# 玉米的两三倍，等权等于让铜一个人决定整条净值曲线；按波动率倒数分，各品种
# 承担的风险才拉得平。2026-11-23 之前是「多空各 50%、腿内再分」，见 cross.py
CROSS_WEIGHTS = [
    ("risk", "风险平价", "波动率越大分到的钱越少，让每条腿承担的风险差不多"),
    ("equal", "等权", "每一条腿分到同样的名义金额"),
    ("score", "按分数加权", "截面分数越高，多头腿分到的钱越多"),
    ("tier", "分档（排名越靠前给越多）",
     "把选中的几只按分数降序切成 N 档，第 1 档拿最多份、最后一档最少。\n"
     "默认按 2 的幂递减：3 档是 4/2/1，4 档是 8/4/2/1。"),
]

# 资金分配的**范围**：分母取「多+空合起来」还是「各腿自己」
CROSS_SCOPES = [
    ("pooled", "合并分配（默认）",
     "选中的多头和空头放在一张表里归一化。\n"
     "✅ 谁更该多拿钱由风险/分数决定，不被腿数绑住。\n"
     "⚠️ 代价是**净敞口不再钉 0** —— 多头整体波动更低时，组合会自己偏向多头。"),
    ("legs", "多空各半仓",
     "多头腿内归一、空头腿内归一，两边各占一半。\n"
     "✅ 净敞口恒为 0，是「对冲」的定义式（HL point 那类严格中性策略用这个）。\n"
     "⚠️ 两边谁更该多拿钱完全不看 —— 多头 5 只低波动、空头 1 只高波动，照样平分。"),
]

# 截面机器学习的标签口径。默认 volret：铁矿的日常波动是玉米的两三倍，
# 直接用收益当标签，模型会偏爱高波动品种
CROSS_LABELS = [
    ("volret", "收益 ÷ 波动（推荐）",
     "未来收益先除以自身波动率，再减截面均值。\n"
     "把「涨了 3%」换算成「涨了 1.2 个标准差」，高波动品种不再天然占优。"),
    ("excess", "收益 − 截面均值（老口径）",
     "未来收益直接减截面均值。有量纲问题：波动大的品种标签天然更大。"),
    ("rank", "截面分位",
     "未来收益的截面排名减 0.5。最抗极端值，代价是丢掉幅度信息。"),
    ("volret_rank", "收益÷波动 再取分位",
     "先按波动标准化再排名。抗极端值，且跨品种可比。"),
]

# 时序策略（只对「选品种 + 时序交易」生效）
TIMING_FAMILIES = [
    ("rule", "规则策略", "用下面的规则策略决定这一腿何时开平"),
    ("factor", "因子策略", "用因子分数决定这一腿何时开平"),
]

# 因子模式（因子策略与因子过滤共用）
FACTOR_MODES = [
    ("single", "单因子", "一个因子的标准化分数过阈值进出场"),
    ("multi", "多因子组合",
     "多个因子按 PIT 方向取号后合成\n"
     "（等权 / 因子与 / 因子或 / 自定权重 / 滚动 IC）"),
    ("ml", "机器学习多因子", "模型学因子权重，walk-forward 滚动训练预测"),
]

# 多因子组合的权重口径。等权是默认 —— 权重这东西拍脑袋定，
# 效果往往不如不设，先让人从等权起步再逐项试
FACTOR_WEIGHTS = [
    ("equal", "等权", "所有参与合成的因子权重相同，直接取平均。"),
    ("and", "因子与（全部满足才进场）",
     "不设权重，和等权一样没有权重可填。\n"
     "每个因子各自比阈值，**都**越过进场线才开仓；有一个不满足就不进。\n"
     "合成分数取这几个因子里最靠近零的那个 —— 它都过线了，等于全都过线。\n"
     "方向打架（有因子看多、有因子看空）时分数记 0，不算成立。\n"
     "信号少但更硬，适合「几个独立维度同时确认」。"),
    ("or", "因子或（任一满足就进场）",
     "不设权重，和等权一样没有权重可填。\n"
     "每个因子各自比阈值，**任意一个**越过进场线就开仓。\n"
     "合成分数取绝对值最大的那个因子 —— 谁喊得最响听谁的。\n"
     "多个因子方向打架时按强度定：|分数| 大的那一边胜出。\n"
     "信号多但更杂，适合「几个因子互为替代」。"),
    ("custom", "不等权（逐因子设权重）",
     "在下面的因子表「权重」列里逐个人为设定。\n"
     "权重按比例起作用（填 3 和填 1.5 等于 2:1），不用凑成 100。\n"
     "填 0 = 这个因子不参与合成，和取消勾选等价。"),
    ("ic", "滚动 IC 加权",
     "每 N 根用过去一个窗口的 |IC| 当权重，IC 强的因子说话更响。\n"
     "方向仍由「方向」那一项决定，这里只调强度 —— 否则自动定向已经翻过\n"
     "一次号，再乘一次负权重等于反两次。\n"
     "IC 统计量滞后预测期数，不含未来信息。"),
]

# 因子方向口径。auto 是「让数据说」，另两档是固定方向，跨品种可比。
FACTOR_ORIENTS = [
    ("自动（按滚动 IC 定向）", "auto",
     "方向 = sign(扩张窗口 IC)，滞后预测期数，不含未来信息。\n\n"
     "注意：这个符号**每个品种不一样，同一品种还会中途翻**。\n"
     "所以「反转」在自动模式下是相对各品种自己的基线，"
     "同一个勾选框在不同品种上可能落到相反的绝对方向。\n"
     "要做跨品种一致的比较，请选下面两档固定方向。"),
    ("固定：因子高做多", "long_high",
     "不看 IC，一律「因子分数高就做多、低就做空」。\n"
     "反转后 = 因子分数高就做空，跨品种完全一致。"),
    ("固定：因子低做多", "long_low",
     "不看 IC，一律「因子分数低就做多、高就做空」。\n"
     "对 rev_5 这类反转因子，这一档就是教科书的短期反转策略。"),
]

# 仓位口径。研究页、组合页回放、实盘三处必须用同一个口径 —— 同一条策略在
# 三个地方算出三个收益曲线的话，用户只会认为程序算错了。
SIZE_MODES = [
    ("按资金分配", "capital",
     "拿本金的百分之多少去开仓（默认 30%），按每手保证金算能开几手：\n"
     "手数 = 本金 × 比例 ÷ (价格 × 合约乘数 × 保证金比例)。\n"
     "杠杆就是保证金比例给的：商品 / 股指约 10 倍，国债 30~50 倍。"),
    ("按止损金额", "risk",
     "每笔最多亏本金的百分之多少（默认 1%）：\n"
     "手数 = 本金 × 比例 ÷ (止损倍数 × ATR × 合约乘数)。\n"
     "波动大的品种自动少开，和价格高低无关。"),
    ("固定手数", "fixed", "每笔固定下 N 手，不看价格和资金。"),
    ("按本金全额", "unit",
     "名义敞口 = 全部本金，**固定不随盈亏变**（股票口径）。\n"
     "期货上等于不加杠杆，只用来和旧结果对照。"),
]

# 因子策略的参数：名字 -> (标签, 最小, 最大, 步长, 默认值)
FACTOR_PARAMS = {
    # 窗口的单位是**交易日**（3.9.12 起）：252 就是一年，5m 上自动折成一万
    # 两千根，不用自己乘 48。换算在 `factor_strategy.bind_window` 里按数据的
    # bar 密度做。
    #
    # 🔴 库里 778 条老策略存的是 **bar 根数**（1h 的 1764、30m 的 2822 = 252 ×
    # 每天根数），载入时靠 `window_unit="bar"` 认出来、照旧按根用，标签也会换成
    # 「（根・旧口径）」。老策略当交易日读会变成七八年窗口、因子整条全空。
    "window": ("标准化窗口（交易日）", 20, 1000, 10, 252),
    # 上限放到 100：预测期数就是前向收益的跨度，做周级调仓 / 月级品种轮动时
    # 5 天不够用。下限仍是 1
    "horizon": ("预测期数", 1, 100, 1, 5),
    # 下限 0.1：分数在 ±4 之间，0.1 大约是十分位，想「几乎一直有仓」时能设到。
    # 离场阈值会跟着压到它下面（见 _tie_exit_to_entry）
    "entry_z": ("进场阈值", 0.1, 3.0, 0.1, 1.0),
    # 离场阈值可以取负：0 是「分数转负就平」，负值是「反向坐实了才平」，
    # 持仓更长、不容易被一次回抽扫出去。上限受 entry_z 牵制（见 _rebuild_fparams）
    "exit_z": ("离场阈值", -2.0, 2.0, 0.1, 0.3),
    # 单位是**交易日**不是 bar 根数：5m 和日线的「1000」不该是同一段历史。
    # 换算在 factor_strategy._to_bars() 里做，按数据的 bar 密度来
    "train_window": ("训练窗口（交易日）", 400, 2500, 100, 1000),
    "step": ("重训间隔（交易日）", 60, 400, 20, 180),
    "long_th": ("多头门槛", -1.5, 1.5, 0.1, 0.0),
    "short_th": ("空头门槛", -1.5, 1.5, 0.1, 0.0),
}
ML_ONLY_PARAMS = ("train_window", "step")
FILTER_ONLY_PARAMS = ("long_th", "short_th")

from ttrade.plotstyle import setup_matplotlib_fonts

setup_matplotlib_fonts()
# 大样本加速：路径简化 + 分块渲染，5000 根 K 线时可显著降低绘制开销
plt.rcParams["path.simplify"] = True
plt.rcParams["path.simplify_threshold"] = 0.6
plt.rcParams["agg.path.chunksize"] = 20000


def setup_light_palette(app: QApplication) -> None:
    app.setStyle("Fusion")
    pal = QPalette()
    pal.setColor(QPalette.Window, QColor("#f1f5f9"))
    pal.setColor(QPalette.WindowText, QColor(C_TEXT))
    pal.setColor(QPalette.Base, QColor("#ffffff"))
    pal.setColor(QPalette.AlternateBase, QColor("#f8fafc"))
    pal.setColor(QPalette.Text, QColor(C_TEXT))
    pal.setColor(QPalette.Button, QColor("#ffffff"))
    pal.setColor(QPalette.ButtonText, QColor(C_TEXT))
    pal.setColor(QPalette.Highlight, QColor("#2563eb"))
    pal.setColor(QPalette.HighlightedText, QColor("#ffffff"))
    pal.setColor(QPalette.ToolTipBase, QColor("#ffffff"))
    pal.setColor(QPalette.ToolTipText, QColor(C_TEXT))
    app.setPalette(pal)


STYLE_SHEET = """
QWidget { font-family: 'Microsoft YaHei', 'Segoe UI'; font-size: 12px; color: #1f2937; }
QMainWindow, QWidget#SidePanel { background: #f1f5f9; }
QScrollArea#SideScroll, QScrollArea#SideScroll > QWidget > QWidget { background: transparent; border: none; }
QWidget#Card { background: #ffffff; border: 1px solid #e2e8f0; border-radius: 8px; }
QFrame#SubCard { background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 7px; }
QTableWidget#FactorTable {
    background: #ffffff; border: 1px solid #cbd5e1; border-radius: 6px;
    font-size: 11px; gridline-color: transparent;
}
QTableWidget#FactorTable::item { padding: 1px 3px; }
QTableWidget#FactorTable::item:hover { background: #f1f5f9; }
QTableWidget#FactorTable QHeaderView::section {
    background: #f8fafc; color: #64748b; border: none;
    border-bottom: 1px solid #e2e8f0; font-size: 10px; padding: 2px 4px;
}
QLabel#SectionTitle { font-size: 11px; font-weight: 600; color: #64748b; letter-spacing: 1px; }
QLabel#AppTitle { font-size: 17px; font-weight: 700; color: #0f172a; }
QLabel#AppSub { font-size: 11px; color: #64748b; }
QLabel#MetricValue { font-size: 16px; font-weight: 700; }
QLabel#MetricLabel { font-size: 10px; color: #64748b; }
QLabel#Hint { font-size: 11px; color: #64748b; }
QComboBox, QSpinBox, QDoubleSpinBox {
    background: #ffffff; border: 1px solid #cbd5e1; border-radius: 6px;
    padding: 3px 8px; min-height: 22px;
}
QComboBox:hover, QSpinBox:hover, QDoubleSpinBox:hover { border-color: #94a3b8; }
QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus { border-color: #2563eb; }
QComboBox::drop-down { border: none; width: 18px; }
/* 因子表「口径」列里的三态下拉（跟 / z / 分）。
   全局的 QComboBox 有 `padding: 3px 8px` 加 18px 的 drop-down，列宽只有
   38px —— 内容区只剩 4px，文字直接被挤没，渲染出来是一片空白，看着像
   控件根本没建出来（实测截图就是这样）。这里把 padding 和箭头一起压到最小 */
QComboBox#MethodCell {
    padding: 0px 1px; min-height: 17px; border-radius: 4px; font-size: 10px;
}
/* 箭头区压到 4px。本项目的下拉框本来就不画三角（全局 `::drop-down` 只设了
   border:none，没有 image），这里再留 12px 就是在列宽里白占位置 ——
   因子名本来就只能露五六个字，多出来的像素全给它更划算 */
QComboBox#MethodCell::drop-down { width: 4px; border: none; }
QComboBox QAbstractItemView {
    background: #ffffff; border: 1px solid #cbd5e1; selection-background-color: #dbeafe;
    selection-color: #1e40af; outline: none;
}
QPushButton {
    background: #2563eb; color: #ffffff; border: none; border-radius: 6px;
    padding: 7px 14px; font-weight: 600;
}
QPushButton:hover { background: #1d4ed8; }
    QPushButton:pressed { background: #1e40af; }
/* 禁用态。此前整个 QSS 里一条 `:disabled` 都没有 ⇒ `setEnabled(False)` 之后
   按钮还是蓝的、下拉框还是白的，看着跟能点一样（截面参数里「筛池＝关闭」时
   整片左栏都该灰下去，界面上却一点变化都没有）。统一给一套灰。 */
QPushButton:disabled { background: #e2e8f0; color: #94a3b8; }
QPushButton#Ghost:disabled {
    background: #f8fafc; color: #cbd5e1; border: 1px solid #e2e8f0;
}
QComboBox:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled,
QLineEdit:disabled {
    background: #f8fafc; color: #94a3b8; border: 1px solid #e2e8f0;
}
QCheckBox:disabled, QRadioButton:disabled, QLabel:disabled { color: #94a3b8; }
/* 上面那条 `QPushButton:disabled` 会给**所有**按钮刷灰底，页签和实时按钮
   原本是透明的，被刷上一层灰就成了一块砖。按同一个选择器优先级盖回来 */
QPushButton#PageTab:disabled { background: transparent; color: #cbd5e1; }
QPushButton#LiveBtn:disabled {
    background: #f8fafc; color: #cbd5e1; border: 1px solid #e2e8f0;
}
QPushButton#Ghost { background: #ffffff; color: #334155; border: 1px solid #cbd5e1; }
QPushButton#Ghost:hover { background: #f8fafc; border-color: #94a3b8; }
/* 研究页的「启动实时」：默认是普通描边按钮，跑起来变绿 —— 和顶部那个
   「● 实时」同一套颜色，扫一眼就知道现在吃的是实时还是本地历史 */
QPushButton#LiveBtn {
    background: #ffffff; color: #334155; border: 1px solid #cbd5e1;
    padding: 4px 12px; font-weight: 600;
}
QPushButton#LiveBtn:hover { background: #f8fafc; border-color: #94a3b8; }
QPushButton#LiveBtn:checked {
    background: #dcfce7; color: #15803d; border: 1px solid #86efac;
}
QPushButton#LiveBtn:checked:hover { background: #bbf7d0; }
QSlider::groove:horizontal { height: 4px; background: #e2e8f0; border-radius: 2px; }
QSlider::sub-page:horizontal { background: #93c5fd; border-radius: 2px; }
QSlider::handle:horizontal {
    background: #2563eb; width: 13px; height: 13px; margin: -5px 0; border-radius: 6px;
}
QSlider::handle:horizontal:hover { background: #1d4ed8; }
QTabWidget::pane { border: 1px solid #e2e8f0; border-radius: 8px; background: #ffffff; top: -1px; }
QTabBar::tab {
    background: transparent; color: #64748b; padding: 8px 18px; border: none;
    border-bottom: 2px solid transparent; font-weight: 600;
}
QTabBar::tab:selected { color: #2563eb; border-bottom: 2px solid #2563eb; }
QTabBar::tab:hover { color: #1f2937; }

/* 顶层两个大页面的切换按钮。刻意做成「下划线标签」而不是页签方块：
   内层已经有一套 QTabWidget，外层再用方块页签会变成两层页签，分不清层级。 */
QPushButton#PageTab {
    background: transparent; color: #64748b; border: none;
    border-bottom: 2px solid transparent; border-radius: 0;
    padding: 6px 16px; font-size: 13px; font-weight: 600;
}
QPushButton#PageTab:hover { color: #1f2937; background: #f8fafc; }
QPushButton#PageTab:checked { color: #2563eb; border-bottom: 2px solid #2563eb; }
QTableWidget { background: #ffffff; border: none; gridline-color: #eef2f7; }
QTableWidget::item { padding: 4px 6px; }
QHeaderView::section {
    background: #f8fafc; color: #475569; border: none; border-bottom: 1px solid #e2e8f0;
    padding: 6px; font-weight: 600; font-size: 11px;
}
QSplitter::handle { background: #e2e8f0; }
QSplitter::handle:horizontal { width: 4px; }
QScrollBar:vertical { background: transparent; width: 10px; margin: 0; }
QScrollBar::handle:vertical { background: #cbd5e1; border-radius: 5px; min-height: 30px; }
QScrollBar::handle:vertical:hover { background: #94a3b8; }
QScrollBar::add-line, QScrollBar::sub-line { height: 0; }
QScrollBar:horizontal { background: #f1f5f9; height: 10px; margin: 0; border-radius: 5px; }
QScrollBar::handle:horizontal { background: #cbd5e1; border-radius: 5px; min-width: 48px; }
QScrollBar::handle:horizontal:hover { background: #94a3b8; }
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width: 0; }
"""


# ------------------------------------------------------------------ 数据仓库
FUT_DIR = resolve_data_dir("cn")
AUX_DIR = resolve_data_dir("aux")
# A 股数据走独立 DuckDB（天勤 + Tushare 两套日线分表存储），不走 CSV 目录。
# 路径和 stockstore.db_path() 保持一致，但这里在导入期就解析好，避免 GUI 启动时
# 才发现路径不对。TRENDDESK_STOCK_DB 环境变量可以覆盖（测试 / 换盘用）。
_STOCK_DB = os.environ.get("TRENDDESK_STOCK_DB") or os.path.join(
    os.path.dirname(FUT_DIR.rstrip("/\\")), "data_tq", "stock.duckdb"
)

EXCHANGE_CN = {
    "SHFE": "上期所",
    "DCE": "大商所",
    "CZCE": "郑商所",
    "CFFEX": "中金所",
    "INE": "能源中心",
    "GFEX": "广期所",
}

# 启动时选中的市场。国内期货是现在主要用的那个，美股留着但不再是默认
DEFAULT_MARKET = "cn"

# 市场元信息：目录、副标题、价格说明、回测成本假设。
# 成本三项来自 `ttrade.replay.MARKET_COST`：组合页的离线回放用同一份数字，
# 否则同一条策略在两个页面会算出不同的收益。
MARKETS = {
    "us": {
        "label": "美股",
        "dir": DATA_DIR,
        "sub": "美股 · 20年日线 · 后复权 · 东方财富",
        "price_note": "价格（后复权）",
        **replay.MARKET_COST["us"],
        "legend": (
            "▲ 紫色向上三角＝开多　▼ 紫色向下三角＝平多　三角旁数字＝手数　"
            "浅蓝底色＝多头持仓　红色虚线＝这笔交易盈利　绿色虚线＝亏损　"
            "价格均为后复权（含分红再投资），保证收益率连续　"
            "信号在下一根开盘成交　双击 K 线出十字光标"
        ),
    },
    "cn": {
        "label": "国内期货",
        "dir": FUT_DIR,
        "sub": "国内期货 · 日线 20 年（Tushare）/ 5 分钟·1 小时 10 年（天勤）· 主力连续 · 前复权",
        "price_note": "价格（前复权·主力连续）",
        **replay.MARKET_COST["cn"],
        "legend": (
            "▲紫＝开多　▼紫＝平多　▼琥珀＝开空　▲琥珀＝平空　三角旁数字＝手数　"
            "浅蓝底色＝多头持仓　浅红底色＝空头持仓　"
            "红色虚线＝这笔交易盈利　绿色虚线＝亏损　"
            "分钟级按天勤自己的主力切换口径复权，与日线的 Tushare 口径不同　"
            "前复权：最新一根＝真实盘面价　"
            "波幅突破/箱体这类 K 线内策略当根触价成交，其余信号下一根开盘成交　"
            "双击 K 线出十字光标"
        ),
    },
    "cn_stock": {
        "label": "A 股",
        "dir": _STOCK_DB,
        "sub": "A 股 · 日线（天勤 + Tushare 双源）· 1 小时 / 5 分钟（天勤）· 前复权",
        "price_note": "价格（前复权）",
        **replay.MARKET_COST["cn_stock"],
        "legend": (
            "▲ 紫色向上三角＝开多　▼ 紫色向下三角＝平多　三角旁数字＝手数　"
            "浅蓝底色＝多头持仓　红色虚线＝这笔交易盈利　绿色虚线＝亏损　"
            "日线有两个源：天勤（1d_tq）和 Tushare（1d），价格口径略有差异　"
            "前复权：最新一根＝真实盘面价　信号在下一根开盘成交　双击 K 线出十字光标"
        ),
    },
}


# 六个平行大页面的序号。`_page_btns` 和 `_switch_page` 都按这个顺序排，
# 别再写裸数字 —— 加一页要改十几处 `if idx == 3`
PAGE_STUDY = 0
PAGE_TRADE = 1
PAGE_PORT = 2
PAGE_AGENT = 3
PAGE_VERIFY = 4
PAGE_DATA = 5
#: 因子面板：单品种、逐个因子看效用（和数据管理同级）
PAGE_FACTOR = 6

# 启动落在哪一页。这套系统的主题是 Agent 量化：先跟它说清楚要什么，
# 研究页是它调出来的工具页，不是入口
DEFAULT_PAGE = PAGE_AGENT


def split_key(key: str) -> tuple[str, str]:
    """品种键拆成 (代号, 交易所)。

    - 期货 `RB_SHFE` → (`RB`, `SHFE`)
    - A 股 `SSE.600000` → (`SSE.600000`, `SSE`) —— 代码里自带交易所，不能再按
      下划线拆（拆出来是 ("", "SSE.600000")）
    - 美股 `AAPL` → (`AAPL`, ``)
    """
    k = str(key or "")
    if "." in k:
        head = k.split(".", 1)[0].upper()
        if head in ("SSE", "SZSE", "BSE"):
            return k, head
    sym, _, ex = k.rpartition("_")
    if ex and ex.isalpha() and ex.isupper():
        return sym, ex
    return k, ""


def load_futures_csv(key: str, data_dir: str, attach: bool = True) -> pd.DataFrame:
    """读取期货 CSV（key 形如 CU_SHFE）。不依赖 tushare，避免 GUI 启动时加载重依赖。

    剔除价格非正的占位行：部分品种（动力煤、强麦等）在无成交日返回 0 价，
    留在序列里会让 K 线塌到 0、指标失真。

    复权：OHLC 乘以 `adj_factor / adj_factor[-1]`（前复权），最后一根 K 线等于
    真实盘面价，历史价格按换月价差回溯调整，K 线上不会出现换月跳空。
    成交量/成交额/持仓量不复权。早期下载的 CSV 若没有 adj_factor 列，按不复权处理。
    """
    path = os.path.join(data_dir, f"{key}.csv")
    df = pd.read_csv(path)
    df["date"] = pd.to_datetime(df["date"])
    df = df.sort_values("date").drop_duplicates("date").reset_index(drop=True)
    px = df[["open", "high", "low", "close"]]
    df = df[px.gt(0).all(axis=1)].reset_index(drop=True)

    if "adj_factor" in df.columns and len(df):
        f = pd.to_numeric(df["adj_factor"], errors="coerce").fillna(1.0).to_numpy(dtype=float)
        base = f[-1] if f[-1] > 0 else 1.0
        f = f / base
        for col in ("open", "high", "low", "close"):
            df[col] = df[col].to_numpy(dtype=float) * f

    df = df.set_index("date")
    sym, _, ex = key.rpartition("_")
    # 品种要挂在 attrs 上：`factors_ext._symbol()` 靠它认品种，基本面（EDB
    # 仓单 / 库存 / 现货 / 交割 / 利润）、板块、季节性这几片因子都从这儿取。
    # 以前只有 `tqdata.load_main()` 挂，走 CSV 的日线没挂 —— 于是日线图上
    # 基本面因子整列 NaN，因子分析页一律显示「无数据」，其实数据是有的。
    df.attrs["symbol"] = sym
    df.attrs["exchange"] = ex
    # 并入期限结构 / 期权波动率列（展期因子、期权因子要用）。缺文件时静默跳过。
    # `attach=False`：DataStore 缓存里只留纯本地 OHLCV，衍生列统一在「合并实时段
    # 之后」按实盘引擎同一口径挂（见 `frame_build.build_frame`）—— 先挂后合会把
    # 合并入口的因子列搞成整列 NaN（#410）。
    if not attach:
        return df
    try:
        from ttrade.auxdata import attach as attach_aux

        df = attach_aux(df, sym, ex, AUX_DIR, curve_source="tq")
    except Exception:
        pass
    df.attrs["symbol"] = sym
    df.attrs["exchange"] = ex
    return df


class DataStore:
    """本地缓存，按需读取。支持美股 / 国内期货 / A 股三个市场、多个周期。

    期货的日线走 Tushare CSV（20 年），分钟级走天勤 DuckDB（10 年）。A 股的
    日线走独立 DuckDB（天勤 + Tushare 双源分表），分钟级走天勤。美股走 CSV。
    缓存按 (标的, 周期) 存，并限制条目数。
    """

    CACHE_MAX = 6

    def __init__(self, market: str = "us"):
        self.market = market
        self.data_dir = MARKETS[market]["dir"]
        self._cache: dict[tuple[str, str], pd.DataFrame] = {}
        self._periods: dict[str, set[str]] = {}
        self.last_error = ""
        self.items: list[dict] = []
        self._scan()

    @property
    def symbols(self) -> list[str]:
        return [it["key"] for it in self.items]

    def _scan(self) -> None:
        if self.market == "us":
            self._scan_us()
        elif self.market == "cn_stock":
            self._scan_stock()
        else:
            self._scan_futures()

    def _scan_us(self) -> None:
        found = []
        for fn in os.listdir(self.data_dir):
            if fn.endswith(".csv") and not fn.startswith("_"):
                found.append(fn[:-4].replace("_", "."))
        order = {s: i for i, s in enumerate(UNIVERSE.keys())}
        found.sort(key=lambda s: (order.get(s, 9999), s))
        for sym in found:
            name = cn_name(sym) or ""
            sector = sector_of(sym)
            label = f"{sym}　{name}" + (f"　·　{sector}" if sector else "")
            self.items.append(
                {"key": sym, "label": label, "symbol": sym, "name": name, "exchange": ""}
            )

    def _scan_futures(self) -> None:
        """按清单加载，并与批量回测共用同一套「活跃 + 流动性」筛选规则。"""
        rows: list[dict] = []
        try:
            from ttrade.futures import list_local

            rows = list_local(self.data_dir)
        except Exception:
            rows = []
        if not rows:
            for fn in os.listdir(self.data_dir):
                if fn.endswith(".csv") and not fn.startswith("_"):
                    stem = fn[:-4]
                    if "_" in stem:
                        sym, ex = stem.rsplit("_", 1)
                        rows.append(
                            {"symbol": sym, "name": "", "exchange": ex,
                             "exchange_cn": EXCHANGE_CN.get(ex, ex)}
                        )
        ex_order = {"SHFE": 0, "DCE": 1, "CZCE": 2, "CFFEX": 3, "INE": 4, "GFEX": 5}
        rows.sort(key=lambda r: (ex_order.get(r.get("exchange"), 9), r.get("symbol", "")))
        for r in rows:
            sym, ex = r.get("symbol", ""), r.get("exchange", "")
            key = r.get("key") or f"{sym}_{ex}"
            if not os.path.exists(os.path.join(self.data_dir, f"{key}.csv")):
                continue
            cn = r.get("exchange_cn") or EXCHANGE_CN.get(ex, ex)
            sector = r.get("sector") or ""
            label = f"{sym}　{r.get('name', '')}　·　{sector or cn}"
            self.items.append(
                {"key": key, "label": label, "symbol": sym,
                 "name": r.get("name", ""), "exchange": ex}
            )

    def _scan_stock(self) -> None:
        """从 stock.duckdb 的 stock_meta 表扫描全部 A 股标的。

        和期货不同：期货扫 CSV 目录，A 股扫 DuckDB 元数据表。DB 不存在或
        表为空时 items 留空，上层会提示「请先运行 download_stock_tq.py」。
        """
        if not os.path.isfile(self.data_dir):
            return
        try:
            from ttrade.stockstore import load_meta

            df = load_meta()
        except Exception:
            return
        if df is None or df.empty:
            return
        rows = df.to_dict("records")
        # 按代码排序：SSE 在前、SZSE 在后，各自按数字排
        rows.sort(key=lambda r: (r.get("exchange", ""), r.get("ts_code", "")))
        for r in rows:
            code = r.get("ts_code", "")     # SSE.600000 格式
            ex = r.get("exchange", "")       # SSE / SZSE
            name = r.get("name", "")
            board = r.get("board", "")       # 主板 / 创业板 / 科创板
            tag = f" · {board}" if board else ""
            label = f"{code.replace('.', '　')}　{name}{tag}" if name else code
            self.items.append(
                {"key": code, "label": label, "symbol": code,
                 "name": name, "exchange": ex}
            )

    def local(self, key: str, period: str = PERIOD_1D) -> pd.DataFrame | None:
        """纯本地历史（期货为前复权），**不带实时尾巴、不挂衍生列** —— 缓存里
        存的就是这一份。

        2026-12-17 统一口径（实盘引擎保持不动，研究页 / 查看回测对齐它）：三处
        构造信号帧的第一步都是「本地历史 + 原始实时段」，顺序固定为
        `frame_build.merge_for_signal`（换月按切换表复权）→
        `frame_build.attach_aux`（天勤源衍生列）。这里保证拿到的「本地历史」
        和引擎 `tqdata.load_main(qfq)` 是同一份。
        """
        ck = (key, period)
        if ck in self._cache:
            return self._cache[ck]
        try:
            if tqdata.is_multiday(period):
                # 2 日 / 周线不落盘，由日线合成。底料按周期分：`2d`/`1w` ←
                # Tushare 日线；`2d_tq`/`1w_tq` ← 天勤日线。衍生列在合并实时段
                # 之后统一按最终周期挂（同引擎）。
                base_period = tqdata.MULTIDAY_BASE[period]
                base = self.local(key, base_period)
                if base is None or base.empty:
                    raise RuntimeError(
                        f"{key} 的{tqdata.PERIOD_LABEL.get(base_period, base_period)}还没有，"
                        f"{tqdata.PERIOD_LABEL.get(period, period)} 合成不出来")
                df = tqdata.merge_days(base, period)
            elif self.market == "cn_stock":
                df = self._load_stock(key, period)
            elif self.market == "us" or period in (None, "", PERIOD_1D):
                df = load_local(key, self.data_dir) if self.market == "us" \
                    else load_futures_csv(key, self.data_dir, attach=False)
            else:
                sym, _, ex = key.rpartition("_")
                # qfq：最后一根等于真实盘面价，和日线的口径一致
                df = tqdata.load_main(sym, ex, period, adjust="qfq")
        except Exception as exc:  # noqa: BLE001
            # 最常见的是下载脚本正持有 DuckDB 的排他锁。把原因记下来，
            # 上层据此提示「正在下载」，而不是含糊的「数据缺失」。
            self.last_error = str(exc)
            return None
        self.last_error = ""
        while len(self._cache) >= self.CACHE_MAX:
            self._cache.pop(next(iter(self._cache)))
        self._cache[ck] = df
        return df

    def get(self, key: str, period: str = PERIOD_1D) -> pd.DataFrame | None:
        """本地历史 + 原始实时段 → 与实盘引擎同一套函数、同一顺序的帧。

        顺序（和 `strategy_runner._signal_frame` + `_with_aux` 对齐）：
        纯本地 qfq → `tqlive.live_tail`（worker 登记的**原始**实时段）或
        `_fetch_tail` 补数段 → `frame_build.build_frame()`（换月按切换表复权
        → 补 trading_day → `attach_for_period(..., curve_source="tq")` 挂衍生列）。

        以前这里是「缓存里先挂 aux（按 curve_source_of）→ `_with_live_tail` 拿
        **已复权合并帧**再拼一次」—— 状态反复叠加，三处信号对不上（#409/#410）。
        """
        local = self.local(key, period)
        if local is None:
            return None
        if self.market != "cn":
            # 非期货（美股 / A 股）没有换月复权，实时段直接 merge_live
            try:
                tail = tqlive.live_tail(key, period)
                if tail is not None and len(tail) and tail.index[-1] > local.index[-1]:
                    return tqlive.merge_live(local, tail)
            except Exception:  # noqa: BLE001
                pass
            return local
        sym, _, ex = str(key).rpartition("_")
        if not (sym and ex):
            return local
        tail = None
        try:
            tail = tqlive.live_tail(key, period)
            if tail is None or not len(tail) or tail.index[-1] <= local.index[-1]:
                tail = self._fetch_tail(key, period, local)
        except Exception:  # noqa: BLE001
            tail = None
        if tail is not None and len(tail) and tail.index[-1] > local.index[-1]:
            return frame_build.build_frame(local, tail, sym, ex, period,
                                           aux_dir=AUX_DIR)
        # 没有实时段也要挂衍生列（口径与引擎 `_with_aux` 一样是天勤源）
        return frame_build.attach_aux(local, sym, ex, period, aux_dir=AUX_DIR)

    #: 主线程是否允许阻塞式补数。默认 **False**（「没启动实时也卡」的根治）。
    #: 只有**明确知道要等**的场合才临时打开 —— 目前只有组合页「查看回测」的
    #: 后台预取（`_prepare` 虽然跑在主线程，但它本来就是「点了按钮在等结果」，
    #: 不是「随手看一眼就卡住」那种）。
    _allow_tail_on_main = False

    def set_live_api_provider(self, fn) -> None:
        """注入「拿已有会话 api」的函数（由主窗口接到 LiveController）。

        第 ② 层用它：有会话、但这条会话没在推这个品种/周期时，借**同一条连接**
        补「库尾 → 现在」那一段，不新建登录。
        """
        self._live_api_provider = fn

    def _live_api(self):
        fn = getattr(self, "_live_api_provider", None)
        if not callable(fn):
            return None
        try:
            return fn()
        except Exception:                              # noqa: BLE001
            return None

    def fetch_tail(self, key: str, period: str, df):
        """公开入口：借已有会话补「库尾 → 现在」那一段。

        组合页的「查看回测」也要补（多品种 / 截面的每一腿都要），但那边不该
        复制一份「取天勤主连符号 → `get_kline_serial` → 对齐列」的逻辑：两处
        各写一遍，口径迟早分叉（一边补 `volume` 一边忘了 `close_oi`）。
        这里只是 `_fetch_tail` 的转发，补不到返回 None，调用方保留本地帧。
        """
        return self._fetch_tail(key, period, df)

    def _fetch_tail(self, key: str, period: str, df):
        """第 ② 层：借已有会话补「库尾 → 现在」那一段（结果缓存 60 秒）。

        只在**本地库尾明显落后**（今天这根还没落库）且**有会话**时才动手；
        补不到就返回 None，调用方照旧用本地帧 —— 绝不因为补数失败让回测打不开。

        🔴 **绝不在 GUI 主线程上调用**（2026-12-10 用户：「策略研究页没启动实时
        也经常卡住」）。`get_kline_serial` 是同步阻塞的 —— 它内部要等天勤那边
        把这一段数据准备好，网络慢时几秒到十几秒。而这个方法被
        `DataStore.get()` 调用，`get()` 又在研究页的取数链上跑在主线程：
        只要交易页连着账户（`_live_api_provider` 会优先借它的 api），
        **没点「启动实时」也照样卡**。

        所以主线程一律不连网，直接返回 None 让调用方用本地帧 ——
        少几根跟卡死比，后者严重得多。要补数请到后台线程里调
        `fetch_tail()`（组合页逐腿补数就是这么走的）。
        """
        import time as _t

        if (threading.current_thread() is threading.main_thread()
                and not self._allow_tail_on_main):
            # 记一次原因，界面上要能看出「这段是没补，不是没有」
            self.last_error = "库尾补数已跳过（GUI 主线程不做阻塞式取数）"
            return None
        api = self._live_api()
        if api is None or df is None or not len(df):
            return None
        cache = getattr(self, "_tail_cache", None)
        if cache is None:
            cache = self._tail_cache = {}
        stamp = cache.get((key, period))
        if stamp and _t.time() - stamp[0] < 60:
            return stamp[1]
        try:
            from ttrade import tqfetch, tqsdk_symbols
            from ttrade import tqdata as _tq

            sym, _, ex = str(key).rpartition("_")
            tq_sym = tqsdk_symbols.main_symbol(sym, ex)
            raw = tqfetch.fetch_recent(api, tq_sym, period)
            if raw is None or raw.empty:
                return None
            out = raw.set_index(pd.DatetimeIndex(pd.to_datetime(raw["dt"])))
            out = out[[c for c in ("open", "high", "low", "close", "volume")
                       if c in out.columns]]
            if out.empty or out.index[-1] <= df.index[-1]:
                return None            # 补回来也不比库尾新，白忙
            cache[(key, period)] = (_t.time(), out)
            while len(cache) > 8:
                cache.pop(next(iter(cache)))
            return out
        except Exception as exc:                       # noqa: BLE001
            self.last_error = f"补数失败：{type(exc).__name__}: {exc}"
            return None

    def _with_live_tail(self, df, key: str, period: str):
        """把**原始实时段**按实盘引擎同一套函数拼到本地历史上（并挂衍生列）。

        2026-12-17 起：`set_live_tail()` 登记的是 worker 拿到的原始实时段
        （`MarketFeed.bars`：纯 OHLCV、原始价、无因子列），这里不再做 `pd.concat`
        + 二次 `attach_for_period` + 再 merge 那套叠加状态 —— 直接走
        `frame_build.build_frame()`：合并/换月复权（`roll_merge`/`merge_live`）
        → 补 trading_day → `attach_for_period(..., curve_source="tq")`。顺序与
        引擎 `_signal_frame` + `_with_aux` 一致，也是「先合并后挂 aux」。
        """
        try:
            if df is None or not len(df):
                return df
            tail = tqlive.live_tail(key, period)
            if tail is None or not len(tail) or tail.index[-1] <= df.index[-1]:
                tail = self._fetch_tail(key, period, df)
            if tail is None or not len(tail) or tail.index[-1] <= df.index[-1]:
                return df
            sym, _, ex = str(key).rpartition("_")
            if not (sym and ex):
                return tqlive.merge_live(df, tail)
            return frame_build.build_frame(df, tail, sym, ex, period,
                                           aux_dir=AUX_DIR)
        except Exception:  # noqa: BLE001 - 拼不上就原样返回本地帧
            return df

    def invalidate(self, key: str, period: str | None = None) -> None:
        """作废缓存。补齐历史后必须调，否则实时段会接在旧尾巴上。"""
        for ck in [c for c in self._cache
                   if c[0] == key and (period is None or c[1] == period)]:
            self._cache.pop(ck, None)
        if period is None:
            self._periods.pop(key, None)

    def has_period(self, key: str, period: str) -> bool:
        """这个标的有没有该周期的数据。按品种缓存，切换品种时只查一次库。"""
        if tqdata.is_multiday(period):
            # 合成周期：底料日线在就有（Tushare 合成看 1d，天勤合成看 1d_tq）
            return self.has_period(key, tqdata.MULTIDAY_BASE[period])
        if self.market == "cn_stock":
            # 日线一定有（只要元数据存在）；分钟级查天勤表
            if period in (None, "", PERIOD_1D, PERIOD_1D_TQ):
                return True
            if key not in self._periods:
                try:
                    from ttrade.stockstore import available_periods as _ap
                    self._periods[key] = set(_ap(key))
                except Exception:
                    return False
            return period in self._periods[key]
        if self.market == "us" or period in (None, "", PERIOD_1D):
            return True
        if key not in self._periods:
            sym, _, ex = key.rpartition("_")
            try:
                self._periods[key] = set(tqdata.available_periods(sym, ex))
            except Exception:  # noqa: BLE001
                return False      # 拿不到就返回 False，但不要把失败结果缓存住
        return period in self._periods[key]

    def _load_stock(self, key: str, period: str) -> pd.DataFrame:
        """从 stock.duckdb 加载 A 股 K 线。

        - 日线有两个源：``1d_tq``（天勤）和 ``1d``（Tushare）。默认用 Tushare
          （全历史、有复权因子），天勤日线作为备选。
        - 分钟级（1h / 5m）走天勤表。
        - 前复权：用 adj_factor 把 OHLC 乘以 ``adj / adj.iloc[-1]``，最后一根
          等于真实盘面价。成交量 / 成交额不复权。
        - 返回的 DataFrame 列名和期货 / 美股一致：date / open / high / low /
          close / volume / amount，下游因子计算和回测不关心来源。
        """
        from ttrade import stockstore as SS

        code = key  # SSE.600000 格式，库内主键
        if period in (None, "", PERIOD_1D):
            # Tushare 日线（全历史 + 复权因子），没有就退回天勤日线
            df = SS.load_one_ts(code)
            if df is None or df.empty:
                df = SS.load_one_tq(code, "1d")
            adj = SS.load_one_adj(code)
        elif period == PERIOD_1D_TQ:
            # 「日线（天勤）」这一档优先天勤，但**必须能退回 Tushare**：
            # 天勤股票日线要专业版，绝大多数账户根本没有这张表。以前这里没有
            # 兜底，选中「日线（天勤）」就是一片空白 —— 参数栏摆着品种、图上
            # 一根 K 线都没有，看起来像数据坏了
            df = SS.load_one_tq(code, "1d")
            if df is None or df.empty:
                df = SS.load_one_ts(code)
            adj = SS.load_one_adj(code)
        else:
            # 分钟级：天勤表
            df = SS.load_one_tq(code, period)
            adj = None

        if df is None or df.empty:
            return pd.DataFrame()

        # 统一列名 → 和期货/美股一致
        df = df.rename(columns={"dt": "date"})
        df["date"] = pd.to_datetime(df["date"])
        df = df.sort_values("date").drop_duplicates("date").reset_index(drop=True)

        # 前复权：adj 是以日期为 index 的 Series，按 K 线日期对齐
        if adj is not None and not adj.empty and "close" in df.columns:
            ratio = adj.reindex(df["date"]).ffill().bfill()
            ratio = (ratio / ratio.iloc[-1]).fillna(1.0)
            for col in ("open", "high", "low", "close"):
                if col in df.columns:
                    df[col] = df[col] * ratio.values

        # 剔除价格为 0 的占位行（停牌日可能返回 0）
        px = df[["open", "high", "low", "close"]]
        df = df[px.gt(0).all(axis=1)].reset_index(drop=True)

        # 和期货 / 美股一致：返回时 date 已经是索引（下游直接 df.index 取日期）
        df = df.set_index("date").sort_index()

        # 挂衍生列（PE/PB/换手率、资金流、复权因子、概念板块数）。和期货的
        # `auxdata.attach` 同一个套路：因子函数退化成读列，三条链路都不用改。
        # 分钟 bar 要整体后移一个交易日 —— 上午 10 点不可能知道当天收盘后的换手率。
        try:
            from ttrade.stockaux import attach as attach_stock

            df = attach_stock(df, code, intraday=period not in
                              (None, "", PERIOD_1D, PERIOD_1D_TQ))
        except Exception:  # noqa: BLE001
            # 衍生数据缺失不该让 K 线也读不出来
            pass
        return df


# ------------------------------------------------------------------ 因子计算线程
class FactorWorker(QObject):
    """在后台线程里跑因子策略。

    机器学习模式要跑几十折 walk-forward：LightGBM 约 1s，Transformer 约 18s。
    放在主线程里窗口会直接假死（连取消都点不动），所以统一走线程。
    单因子/多因子本身只要几十毫秒，但走同一条路径能少一套分支。
    """

    progress = Signal(int, int, str)   # done, total, message
    done = Signal(object)              # FactorOutcome
    failed = Signal(str)

    def __init__(self, df: pd.DataFrame, mode: str, keys: list[str],
                 cfg: fstrat.FactorConfig, rule_signal=None,
                 extra: dict | None = None, base_period: str = ""):
        super().__init__()
        self.df = df
        self.mode = mode
        self.keys = keys
        self.cfg = cfg
        self.rule_signal = rule_signal
        # 跨周期因子要用的别的周期行情：主线程里读好，线程里只算
        self.extra = dict(extra or {})
        self.base_period = base_period
        self.strategy_filter = None
        self._cancel = False

    def cancel(self) -> None:
        self._cancel = True

    def run(self) -> None:
        cb = lambda d, t, m: self.progress.emit(d, t, m)  # noqa: E731
        try:
            if self.strategy_filter is not None:
                kw = dict(self.strategy_filter)
                out = sfilter.run_rule_with_strategy_filter(
                    self.df, self.rule_signal, **kw)
            elif self.rule_signal is None:
                out = fstrat.run_factor_strategy(
                    self.df, self.mode, self.keys, self.cfg,
                    progress=cb, cancel=lambda: self._cancel,
                    extra=self.extra, base_period=self.base_period,
                )
            else:
                out = fstrat.run_rule_with_filter(
                    self.df, self.rule_signal, self.mode, self.keys, self.cfg,
                    progress=cb, cancel=lambda: self._cancel,
                    extra=self.extra, base_period=self.base_period,
                )
        except fstrat.Cancelled:
            return
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(f"{type(exc).__name__}: {exc}")
            return
        self.done.emit(out)


class CrossWorker(QObject):
    """在后台线程里跑截面回测。

    **所有截面回测都走这里**，不再分同步 / 异步两条路：几十个品种的 5 分钟历史
    上，光分数面板 + 排序 + 成本向量就不是几十毫秒的事，主线程里跑窗口会假死；
    机器学习还要几十折 walk-forward。两条路并存的话，收尾逻辑迟早走偏。
    """

    progress = Signal(int, int, str)   # done, total, message
    done = Signal(object)              # CrossResult
    failed = Signal(str)

    def __init__(self, frames: dict, cfg, bt, profile: str, label: str,
                 step1_frames: dict | None = None,
                 timing_extra: dict | None = None,
                 factor_extra: dict | None = None,
                 step2_frames: dict | None = None) -> None:
        super().__init__()
        self.frames = frames
        self.step1_frames = step1_frames
        # 第二步（截面因子排名）自己的行情，和 step1 互不影响
        self.step2_frames = step2_frames
        # 跨周期因子行情：{品种: {周期: 行情}}，主线程读好再进线程。
        # 两条腿各一份 —— 截面腿和时序腿的因子可以指到不同周期上
        self.timing_extra = dict(timing_extra or {})
        self.factor_extra = dict(factor_extra or {})
        self.cfg = cfg
        self.bt = bt
        self.profile = profile
        self.label = label
        self._cancel = False

    def cancel(self) -> None:
        self._cancel = True

    def run(self) -> None:
        cb = lambda d, t, m: self.progress.emit(d, t, m)  # noqa: E731
        try:
            out = cross_engine.run(
                self.frames, self.cfg, self.bt, profile=self.profile,
                label=self.label, progress=cb, cancel=lambda: self._cancel,
                step1_frames=self.step1_frames,
                timing_extra=self.timing_extra,
                factor_extra=self.factor_extra,
                step2_frames=self.step2_frames,
            )
        except fstrat.Cancelled:
            return
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(f"{type(exc).__name__}: {exc}")
            return
        self.done.emit(out)


@dataclass(frozen=True)
class BacktestJob:
    """一个品种的一次回测。**所有字段都是纯数据** —— 后台线程不许碰控件。

    配置必须在主线程里按品种算好（成本要查 tick / 手续费，乘数查品种信息），
    进了线程就只剩「跑策略 + 跑回测」。
    """

    key: str
    label: str
    df: pd.DataFrame
    cfg: BacktestConfig
    family: str
    rule_key: str
    rule_params: dict
    factor_mode: str
    factor_keys: tuple
    factor_cfg: object
    filtered: bool
    # 跨周期因子要用的别的周期行情：{周期: DataFrame}。同样必须在主线程里
    # 读好 —— 后台线程不许碰行情仓库
    factor_extra: dict = None
    factor_base_period: str = ""
    # 按策略过滤的参考策略数据（纯数据：{ref_cfg, ref_df, base_period, ref_period,
    # extra}），同样在主线程里读好，后台线程只算式
    strategy_filter: dict = None
    # 反向交易：多品种也要按同一个方向跑。这个开关属于「策略」而不是
    # `BacktestConfig`，所以不能指望 `job.cfg.rule_reverse` —— 那个字段根本不存在
    reverse: bool = False


# 左侧状态栏（`Hint`，固定 360 px）只放「几个、哪几个、为什么」。
# 多品种失败清单是**逐品种**一条的：「AD 铸造铝合金　有色：选中的因子在该标的
# 上都没有足够数据（如美股无持仓量）」—— 40 个品种就是 40 段同样的原因，
# 整栏被撑到占满侧边栏、下面的图挤成一条，用户翻十屏只读到同一句话。
_REASON_TAG = (
    ("没有行情", "无行情"),
    ("没有产生信号", "无信号"),
    ("足够数据", "因子无数据"),
)


def _short_reason(reason: str, limit: int = 12) -> str:
    """把失败原因压成短标签：能归到已知几类就用标签，否则截断。"""
    r = str(reason or "").strip()
    for key, tag in _REASON_TAG:
        if key in r:
            return tag
    return r if len(r) <= limit else r[:limit] + "…"


def split_failed(item: str) -> tuple[str, str]:
    """「品种标签：原因」→ `(品种, 原因)`。

    只在**第一个**全角冒号处切 —— 原因自己可能带冒号
    （如「跨周期因子缺行情：日线（mom_20）」），从右边切会把品种名切走。
    """
    name, sep, reason = str(item).partition("：")
    return (name, reason) if sep else (str(item), "")


def brief_failed(failed, max_names: int = 4,
                 max_reasons: int = 2) -> tuple[str, str]:
    """逐品种失败清单 → `(短句, 完整 tooltip)`。

    短句只留总数、前几个品种名和原因归类：
      - 原因都一样：`缺 40 个（因子无数据）：AD、AL、AO、BR…`
      - 原因不止一种：`缺 3 个（2 种原因）：AD（因子无数据）、AL（无信号）…`
    tooltip 保留逐条原文（一条一行）：想追到底时鼠标一悬停就有，
    不用为了看一眼「哪个品种因为什么失败」把侧边栏翻十屏。
    """
    items = [str(x) for x in (failed or []) if str(x).strip()]
    if not items:
        return "", ""
    pairs = [split_failed(x) for x in items]
    # 短名：`job.label` 是「AD 铸造铝合金　有色」，状态栏里只留代码
    short = [(str(n).split("　")[0].strip() or str(n), r) for n, r in pairs]
    tags: list[str] = []
    for _, r in short:
        tag = _short_reason(r)
        if tag and tag not in tags:
            tags.append(tag)
    head = "、".join(n for n, _ in short[:max_names])
    if len(short) > max_names:
        head += "…"
    if len(tags) <= 1:
        why = f"（{tags[0]}）" if tags else ""
        brief = f"缺 {len(short)} 个{why}：{head}"
    else:
        shown, used = [], []
        for n, r in short:
            tag = _short_reason(r)
            if tag in used:
                continue
            used.append(tag)
            shown.append(f"{n}（{tag}）" if tag else n)
            if len(shown) >= max_reasons:
                break
        brief = (f"缺 {len(short)} 个（{len(tags)} 种原因）："
                 + "、".join(shown) + "…")
    full = "\n".join(f"{n}：{r}" if r else n for n, r in pairs)
    return brief, full


def run_backtest_job(job: BacktestJob, progress=None, cancel=None):
    """跑一个品种，返回 `Result`；没有信号时返回 None。

    等价于原来主窗口里的 `_backtest_one`，区别只有一个：这里不读界面，
    所以能在后台线程里跑。

    `progress` / `cancel` 只有机器学习那条路用得上 —— walk-forward 一折一回调，
    一折几秒，几十折就是一个品种几十秒到几分钟。单因子 / 多因子几十毫秒算完，
    传进来也只是被忽略。

    **机器学习在这里是「每个品种各训一遍」**：`job.df` 是这一个品种的行情，
    walk-forward 的每一折都在它自己的历史上训练、预测自己的未来。品种之间
    不共享模型 —— 共享等于用螺纹的形态去预测沪铜，多品种回测就变成了「同一
    个模型套在 N 条曲线上」，回答不了「这套参数换一批品种还灵不灵」。
    """
    rule_signal = None
    base = job.df
    label = ""
    if job.family == FAMILY_RULE:
        if not job.rule_key:
            return None
        base = run_strategy(job.df, job.rule_key, job.rule_params,
                            reverse=bool(job.reverse))
        rule_signal = base["signal"].to_numpy(int)
        label = STRATEGIES[job.rule_key].label + ("（反向）" if job.reverse else "")

    sf = getattr(job, "strategy_filter", None)
    if sf is not None and rule_signal is not None:
        if not sf or sf.get("ref_df") is None or sf["ref_df"].empty:
            return None
        out = sfilter.run_rule_with_strategy_filter(
            job.df, rule_signal, **dict(sf))
        return run_backtest(out.df, job.cfg, label=f"{label} + 策略过滤")

    if not (job.family == FAMILY_FACTOR or job.filtered):
        return run_backtest(base, job.cfg, label=label)

    keys = list(job.factor_keys)
    if not keys:
        return None
    extra = dict(getattr(job, "factor_extra", None) or {})
    base_period = getattr(job, "factor_base_period", "") or ""
    if rule_signal is None:
        out = fstrat.run_factor_strategy(job.df, job.factor_mode, keys,
                                         job.factor_cfg, progress=progress,
                                         cancel=cancel,
                                         extra=extra, base_period=base_period)
    else:
        out = fstrat.run_rule_with_filter(
            job.df, rule_signal, job.factor_mode, keys, job.factor_cfg,
            progress=progress, cancel=cancel,
            extra=extra, base_period=base_period,
        )
    return run_backtest(out.df, job.cfg, label=out.label)


class MultiWorker(QObject):
    """多品种等权回测的后台线程。

    一次跑 N 个品种，5 分钟十年每个几秒，20 个品种就是十几分钟。以前只有
    「多品种强制手动」这一道防线，可只要点了按钮，窗口就冻在那儿 —— 连
    「停止」都点不动。现在整批扔进线程，主线程只管最后那一下画图。

    每个品种之间查一次 `_cancel`；机器学习还要在每个训练折之间查（一折几秒，
    最多多等一折）。没有这层，用户点了「停止回测」得等整个品种训完才停下。
    """

    progress = Signal(int, int, str)   # done, total, label
    done = Signal(object)              # (results, named, failed)
    failed = Signal(str)

    def __init__(self, jobs: list[BacktestJob], pooled: bool = False) -> None:
        super().__init__()
        self.jobs = jobs
        # 合并训练：N 个品种的样本训一个模型，再各自回测。训练是一次性的，
        # 不能按品种拆开跑 —— 所以整批交给 `run_pooled_strategy` 一次算完
        self.pooled = bool(pooled)
        self._cancel = False

    def cancel(self) -> None:
        self._cancel = True

    def run(self) -> None:
        if self.pooled:
            self._run_pooled()
            return
        results, named, failed = [], [], []
        total = len(self.jobs)
        try:
            for i, job in enumerate(self.jobs):
                if self._cancel:
                    return
                self.progress.emit(i, total, job.label)

                # 折级进度。机器学习一个品种要训几十折，只在换品种时报一次的话，
                # 界面会连着几分钟停在「正在跑 X」—— 和卡死没区别。折号跟在品种
                # 名后面，一眼能看出还在动；单因子 / 多因子不回调，这里也就
                # 只有换品种那一条
                def _cb(done: int, tot: int, msg: str,
                        _label: str = job.label, _i: int = i) -> None:
                    self.progress.emit(_i, total, f"{_label} · {msg}")

                try:
                    res = run_backtest_job(job, progress=_cb,
                                           cancel=lambda: self._cancel)
                except fstrat.Cancelled:
                    # 用户点了「停止回测」：手上这个品种训到一半，直接收摊。
                    # 不能当成失败记一笔 —— 那是他自己叫停的
                    return
                except Exception as exc:  # noqa: BLE001
                    failed.append(f"{job.label}：{exc}")
                    continue
                if res is None:
                    failed.append(f"{job.label}：没有产生信号")
                    continue
                results.append(res)
                # 腿的键用**品种键**（AG_SHFE），不用显示标签：交易记录里
                # `Trade.symbol` 盖的是品种键，两处不一致的话「按品种筛」
                # 会筛出空表（2026-11-19）
                named.append((job.key, res))
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(f"{type(exc).__name__}: {exc}")
            return
        self.done.emit((results, named, failed))

    def _run_pooled(self) -> None:
        """合并训练：一个模型训完，再各自回测。

        训练是整批一次算完的（`run_pooled_strategy` 要同时看所有品种），所以
        进度只能按「折」报，报不了「第几个品种」。折跑完之后才是逐个品种回测，
        那一段很快，一条进度就过去了。
        """
        jobs = self.jobs
        total = len(jobs)
        frames = {j.key: j.df for j in jobs}
        # 跨周期行情是**逐品种一份**（`job.factor_extra` 已经在主线程读好）
        extras = {j.key: (j.factor_extra or {}) for j in jobs if j.factor_extra}
        first = jobs[0]
        try:
            outs = fstrat.run_pooled_strategy(
                frames, list(first.factor_keys), first.factor_cfg,
                progress=lambda d, t, m: self.progress.emit(0, total, m),
                cancel=lambda: self._cancel,
                extras=extras, base_period=first.factor_base_period,
            )
        except fstrat.Cancelled:
            return
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(f"{type(exc).__name__}: {exc}")
            return

        results, named, failed = [], [], []
        for i, job in enumerate(jobs):
            if self._cancel:
                return
            self.progress.emit(i, total, job.label)
            out = outs.get(job.key)
            if out is None:
                failed.append(f"{job.label}：合并训练没有给出这个品种的预测")
                continue
            try:
                res = run_backtest(out.df, job.cfg, label=out.label)
            except Exception as exc:  # noqa: BLE001
                failed.append(f"{job.label}：{exc}")
                continue
            results.append(res)
            # 同上：腿的键必须是品种键，否则交易记录按品种筛不到
            named.append((job.key, res))
        self.done.emit((results, named, failed))


class SwitchFetchWorker(QObject):
    """夜盘启动全部之前，借**已有的天勤会话**刷一次主力切换表。

    账户定时 20:55 登录后马上 `启动全部`，而盘后 15:30 那条切换表日程只覆盖到
    当天日盘 —— 夜盘 21:00 才生效的换月（主力映射当天下午/傍晚才有）进不了表，
    策略一启动就拿旧合约的复权因子算信号和盈亏（2026-12-16 用户要求提前取一次）。

    只做两件事，不补行情、不新建登录（78 个品种每条单独登录要十几分钟）：

    1. `tqfetch.update_switch(api, pairs, force=True)`：每次都真取，不用「今天算过
       就跳过」的缓存；`update_switch` 只对表里没有的换月取价，日常几秒。
    2. 真新增了换月就 `refresh_all()`：库里的 `adj_factor` 是上次写库时的快照，
       不重刷等于表更新了、历史复权还停在旧口径。

    放在线程里：主线程等一次批量 `query_his_cont_quotes` 会卡住界面。
    """

    done = Signal(object)              # update_switch 统计 dict（可能带 refreshed）
    failed = Signal(str)

    def __init__(self, api, pairs: list) -> None:
        super().__init__()
        self.api = api
        self.pairs = list(pairs or [])

    def run(self) -> None:
        try:
            from ttrade import tqfetch as TQ

            st = TQ.update_switch(self.api, self.pairs, force=True)
            if int(st.get("added") or 0):
                try:
                    _moved, touched = TQ.refresh_all(self.pairs)
                    st["refreshed"] = int(touched or 0)
                except Exception:       # noqa: BLE001 - 表已更新，重刷失败要留话
                    st["refreshed"] = -1
            # UI 侧的因子序列有 15 秒短缓存；刷新完立刻作废，别让新表过 15 秒才生效
            try:
                from ttrade import tqlive

                tqlive._ROLL_SER.clear()
            except Exception:           # noqa: BLE001
                pass
            self.done.emit(dict(st))
        except Exception as exc:        # noqa: BLE001
            self.failed.emit(f"{type(exc).__name__}: {exc}")


# ------------------------------------------------------------------ 主窗口
class MainWindow(QMainWindow):
    # 回测算完了：把结论摊成纯文本推给 Agent 页右下角的「运行输出」。
    # 第二个参数是「这一条允许被下一条覆盖」—— 拖滑杆时 220ms 就重算一次，
    # 不许覆盖的话输出框一秒刷十几条，人根本看不清。
    backtest_done = Signal(str, bool)

    #: 风控阈值触发（3.3.2 的「触发预警」截图）。**必须走 Signal**：
    #: `riskguard.touch()` 是在下单线程里调的，直接弹 QMessageBox 会崩。
    risk_warn = Signal(dict)

    def __init__(self):
        super().__init__()
        self._risk_boxes: list = []
        # 夜盘定时「启动全部」前的切换表预刷（worker / 线程只在那一轮存在）
        self._switch_worker = None
        self._switch_thread = None
        self._switch_prefetch_done = False
        self.setWindowTitle("ChanQuant 禅量 · 静定有界，以智助量化")
        # 自适应屏幕：小屏（如 1536x864）下不超出可视区域
        screen = QApplication.primaryScreen()
        avail = screen.availableGeometry() if screen else None
        w = min(1480, int(avail.width() * 0.94)) if avail else 1480
        h = min(940, int(avail.height() * 0.92)) if avail else 900
        self.resize(max(w, 1180), max(h, 720))
        self.setMinimumSize(1100, 700)

        self.stores = {k: DataStore(k) for k in MARKETS}
        # 默认开在国内期货：这是现在主要用的市场，美股只是备着。MARKETS 的
        # 字典顺序是 us 在前，所以这里必须显式指定，不能靠 items() 的第一项
        self.market = DEFAULT_MARKET
        self.store = self.stores[self.market]
        self.cfg = self._new_cfg(MARKETS[self.market])
        # 规则触发用的参数：{规则 key: {参数名: 值}}。按规则分开存 —— 换成另一条
        # 触发规则再换回来，原来调好的那套还在；合成一个 dict 的话切一次就串味了
        self.trig_rule_params: dict[str, dict] = {}
        # 出场规则（因子策略）。和 `trig_rule_params` 同一个道理：存一份 dict，
        # 弹窗开合不会把调好的档位改回默认。空 dict = 全默认（分数出场）
        self.exit_cfg: dict = {}
        self.df_raw: pd.DataFrame | None = None
        self.df_sig: pd.DataFrame | None = None
        self.res = None
        self.bh = None
        self.param_widgets: dict[str, QWidget] = {}
        self.param_scales: dict[str, int] = {}
        self.fparam_widgets: dict[str, QWidget] = {}
        self.fparam_scales: dict[str, int] = {}
        self._pending = False
        # `run_analysis` 的重入计数（0 = 没在算）。见那个函数开头的注释：
        # 定时器会在弹窗的嵌套事件循环里触发，两次回测抢同一批画布会崩在 C 层
        self._in_analysis = 0
        # 模态对话框嵌套层数（0 = 没有弹窗）。见 `_modal_guard`：
        # `dlg.exec()` 开的是**嵌套事件循环**，那期间排着的定时器照常触发、
        # `deleteLater()` 也会被立刻执行 —— 边重画边删控件树会崩在 C 层
        self._modal_depth = 0
        #: 模态期间被挡下的重算。弹窗关掉后补跑一次
        self._pending_modal = False
        # 灌配置期间掐掉回测调度。「加载策略」和启动恢复都走它 —— 有些策略
        # 跑一遍要几分钟，用户只是想把参数摆到界面上改一改
        self._quiet_load = False
        # 「改参数自动回测」的用户偏好。**出厂是关的**：勾上要先弹框讲清楚
        # 「以后每动一次界面都重跑」，不然改个滑块等三分钟会以为死机。
        # 多品种会把它强制关掉，但不能改掉这份偏好本身 —— 回到单品种时要还原
        self._auto_pref = False
        # 灌配置时会顺带触发好几次计算（切市场、换品种各算一遍），那些都是中间态。
        # 这段时间的输出先攒着，等最后一次算完再发 —— 否则 Agent 会拿着上一个品种
        # 的数字讨论这一笔，而且看着毫无破绽
        self._pub_guard = 0
        self._pub_queue: tuple[str, bool] | None = None

        # 因子相关状态
        self.family = FAMILY_RULE
        self.factor_mode = "single"
        self.factor_keys: list[str] = list(factors.DEFAULT_MULTI)
        self.factor_outcome = None        # 最近一次 FactorOutcome
        self._strategy_label = ""         # 当前策略在图上的标题文字
        self._f_thread: QThread | None = None
        self._f_worker: FactorWorker | None = None
        self._f_seq = 0                   # 用于丢弃过期的计算结果
        self._f_report: pd.DataFrame | None = None
        self._f_report_key = ""           # 缓存键：标的+市场，避免重复评估
        # 关窗后仍有排队的信号可能被投递到已销毁的控件上，PySide6 会抛
        # "Internal C++ object already deleted"。用一个标志把它们挡在门外。
        self._closing = False
        self._f_applied = -1              # 已落地的结果序号，防止同一结果重复应用
        # 截面机器学习同理：几十折 walk-forward 不能放主线程
        self._c_thread: QThread | None = None
        self._c_worker: CrossWorker | None = None
        self._c_seq = 0
        self._c_applied = -1
        # 多品种等权回测：N 个品种就是 N 遍「策略 + 回测」，同样不能放主线程
        self._m_thread: QThread | None = None
        self._m_worker: MultiWorker | None = None
        self._m_seq = 0
        self._m_applied = -1
        # 这批多品种跑的是什么（各自训练 / 合并训练 / 普通回测）—— 进度回调
        # 靠它决定状态栏抬头
        self._m_head = ""

        # 实时与交易
        self._live_base: pd.DataFrame | None = None   # 订阅时的本地历史，实时段接在它后面
        self._live_state = None                        # 最近一次 LiveState
        self._live_key = ""
        self._live_period = ""
        # 当前喂这张图的是哪条会话：`trade`（账户页连的）/ `study`（研究页
        # 「启动实时」）/ 空（只画本地历史）。两条同时跑时只让其中一条画
        self._live_src = ""
        # 交易页刚发出「连接账户」、还没收到 started/failed 的那段空窗。
        # 顶栏那行「正在连接…」靠它兜底：连接失败 / 全部断开时也要把它收回去，
        # 不能因为 `_live_src` 还是空串就永远挂在「正在连接…」（2026-12-16 现场）
        self._live_pending = False
        self._live_last = None                         # 上一根 bar 的时间，用来判断「新 bar」
        self._live_bar_key = None                      # 稳定 bar 桶（`live_bar_key`）
        self._live_aux_snap: dict = {}                 # 实时现算的展期 / IV 摘要
        self._live_seq = 0                             # 每次起停自增，丢掉过期的推送
        self._live_patch_ts = 0.0                      # 上次刷未走完那根 bar 的时刻

        self._build_ui()
        self._populate_symbols()
        self._sync_auto_run()
        # 延后一拍：等界面完全建好、第一次分析排上队之后再灌配置，
        # 否则 apply_config 里的 _schedule(immediate=True) 会和首帧抢数据加载。
        QTimer.singleShot(0, self._restore_last_config)
        # **这里不连天勤**。研究页默认只看本地库里的历史；要实时得在「K线与信号」
        # 页点「启动实时」，换品种 / 换周期会自动断开 —— 回测调参不该顺手登录
        self.lbl_live_msg.setText("本地历史（要实时看 K 线，点上面的「启动实时」）")

    # ---------------------------------------------------------- UI 构建
    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        outer = QVBoxLayout(central)
        outer.setContentsMargins(14, 10, 14, 12)
        outer.setSpacing(8)

        outer.addWidget(self._build_page_bar())

        # 四个平行的大页面：策略研究 / 账户透视和交易 / 策略交易和组合 / ChanAgent。
        # 用 QStackedWidget 而不是外层 QTabWidget：页签放在顶部一条自绘的按钮条上，
        # 视觉上和侧边栏的卡片、内层的三个页签区分得开，不会变成「两层页签」。
        self.pages = QStackedWidget()
        self.study_page = self._build_study_page()
        self.pages.addWidget(self.study_page)
        self.live = LiveController(self)
        # 研究页自己的行情会话。**不复用 `self.live`**：那条连接绑着账户，起停会
        # 把「账户透视和交易」页的持仓/委托一起断掉；而研究页要的是纯行情，不带
        # 账户也能连（见 `LiveHub.start` 的空账户分支）。
        self.study_live = LiveController(self)
        from gui.cross_refresh import CrossRefresh
        self._study_cross_refresh = CrossRefresh(self)
        self._study_cross_refresh.ready.connect(self._study_cross_ready)
        self._study_cross_refresh.failed.connect(
            lambda msg: self._log_live(f"截面实时刷新失败：{msg}"))
        self._study_cross_plan = None
        self.trade_page = TradePage(self.live)
        self.pages.addWidget(self.trade_page)
        self.portfolio_page = PortfolioPage(
            loader=self._load_bars,
            # 「查看回测」多品种 / 截面逐腿补「库尾 → 现在」用（和单品种同一条路）
            tail=self._load_tail,
            # 组合页的「设置参数」要能改品种，得知道每个市场有哪些标的。
            # 递函数而不是快照：切页 / 补数据之后清单会变
            universe=lambda mk: [it for it in self.stores[mk].items]
            if mk in self.stores else [],
        )
        # 组合页就地补完数据之后，主窗口这份 DataStore 的缓存就过期了 ——
        # 不重建的话，那边补了、这边画出来的还是补之前那份
        self.portfolio_page.data_updated.connect(self._on_data_updated)
        self.pages.addWidget(self.portfolio_page)
        self.agent_page = AgentPage()
        # 行情库递进去：Agent 要能查 K 线、算因子值、列品种。传两个市场的
        # store，因为它不跟当前市场走（可能在看美股、却问螺纹）
        self.agent_page.attach(self.stores)
        self.pages.addWidget(self.agent_page)
        # 策略验证：逐根重放 + 前视偏差检测。取的是研究页当前那套配置，
        # 所以它必须排在研究页之后、数据页之前 —— 按钮条的序号和栈索引一一对应
        from gui.verify_page import VerifyPage

        self.verify_page = VerifyPage()
        self.pages.addWidget(self.verify_page)
        # 市场单选归数据页自己管（和本页的品种类别解耦），这里只把两个市场的
        # 标签和目录递进去，省得数据页反过来 import 主窗口造成循环依赖
        self.data_page = DataPage(MARKETS)
        # 智能表格读的是**交易页那条会话**的最新快照（共用 CTP/天勤连接，
        # 不另开一条 —— 同账户第二条会话查不到持仓与资金）
        # 研究页/结果页取数时，第 ② 层用它借已有会话补「库尾→现在」（不新建登录）
        # 三个市场的 DataStore 都要接（切市场会换 store）
        try:
            _ctl = lambda: (self.study_live.live_api()          # noqa: E731
                            or self.trade_page.live.live_api())
            for _st in getattr(self, "stores", {}).values():
                _st.set_live_api_provider(_ctl)
        except Exception:                                  # noqa: BLE001
            pass
        self.data_page.set_live_provider(
            lambda: getattr(self.trade_page, "latest_state", lambda: None)())
        self.pages.addWidget(self.data_page)
        # 因子面板和数据管理同级（用户 2026-12-04）。`stores` 是各市场的
        # `DataStore`，行情口径和回测/研究页同一份
        from .factor_panel import FactorPanel

        self.factor_page = FactorPanel(self.stores, self)
        self.pages.addWidget(self.factor_page)
        # 首屏是 ChanAgent（见 `DEFAULT_PAGE` 的说明）。直接设索引而不是走
        # `_switch_page`：那一版会在启动时顺手 reload 一遍 Agent 页的三个清单，
        # 而 `AgentPage.__init__` 已经填过了，等于开窗多读一次盘
        self.pages.setCurrentIndex(DEFAULT_PAGE)
        outer.addWidget(self.pages, 1)

        # 数据补完之后标的池可能变了（新上市品种、刚补的分钟线），主窗口要重读
        self.data_page.data_changed.connect(self._on_data_changed)
        self.data_page.cost_changed.connect(self._on_global_cost_changed)
        # 四类事件日志（交易 / 系统 / 监测 / 错误）挂到数据管理的「日志」栏：
        # 中信期货要的穿透式留痕、连接三态、错误记录都在这一块。
        # 订阅的是 `event_line.emit` 而不是 `_append_log` —— CTP 回调在自己的
        # 线程上，只发 Signal 才是线程安全的（见 `ttrade/eventlog.py`）。
        try:
            from ttrade import eventlog

            eventlog.subscribe(self.data_page.event_line.emit)
        except Exception:                    # noqa: BLE001
            pass
        # 滑动窗口阈值触发 → 非模态弹窗（3.3.2 的「触发预警」截图）
        try:
            from ttrade import riskguard

            self.risk_warn.connect(self._show_risk_warn)
            riskguard.subscribe(self.risk_warn.emit)
        except Exception:                    # noqa: BLE001
            pass
        # 组合页点「启动全部 / 启动工作区」时，如果今天还没更新过宏观 / 基本面，
        # 就转给 DataPage 起那条链（2026-12-11 用户要求，保证数据当天是新的）。
        # 走 DataPage 的入口而不是在组合页自己起线程：取消、进度、失败弹窗都在
        # 那一边，同一套状态机才不会被两个页面各按各的节奏推。
        self.portfolio_page.macro_refresh_requested.connect(
            self._on_macro_refresh_requested)

        self.agent_page.study_requested.connect(self._on_agent_study)
        self.agent_page.trade_requested.connect(self._on_agent_trade)
        self.agent_page.portfolio_requested.connect(self._on_agent_portfolio)
        # Agent 注册了新因子/新策略之后，对应下拉要重建，否则库里有了却选不到
        self.agent_page.factor_added.connect(self._on_factor_added)
        self.agent_page.strategy_added.connect(self._on_strategy_added)
        # 删掉同理：不重建的话下拉里还留着一条，选中就报「因子不存在」
        self.agent_page.factor_removed.connect(self._on_factor_removed)
        self.agent_page.strategy_removed.connect(self._on_strategy_removed)
        # 回测结论同步到 Agent 页的输出框。这条链是单向的：研究页算完就往那儿推，
        # 输出框不反过来驱动计算
        self.backtest_done.connect(self.agent_page.push_output)

        self.trade_page.connect_requested.connect(self._on_trade_connect)
        self.trade_page.disconnect_requested.connect(self._on_live_stop)
        # 行情源切了：正在跑的 K 线会话要跟着换源（全系统只有一个源）
        self.trade_page.source_changed.connect(self._on_feed_source_changed)
        # 账户表每行的「登出」：只断开这一个账户，别的会话照跑
        self.trade_page.disconnect_one.connect(self._on_live_stop_one)
        # 账户定时 → 整批启停策略（2026-11-24）。从交易页发信号给主窗口，
        # 不经过账户线程：启停必须在 GUI 主线程里做，否则会撞 Qt 控件。
        # 夜盘那一场先借天勤会话刷一次主力切换表，再进 `_start_all`（见槽）；
        # 其余场次和手动点击仍直接启动，不被网络请求拖住。
        self.trade_page.start_all_requested.connect(self._on_scheduled_start_all)
        self.trade_page.stop_all_requested.connect(self.portfolio_page._stop_all)
        self.portfolio_page.btn_stop.clicked.connect(
            lambda: self.trade_page._cancel_scheduled_start("手动停止全部"))
        self._wire_live()
        self._wire_study_live()
        # 行情源：**程序打开就连上默认源**（天勤），不等用户点。
        # 它和账号无关、所有账户 / 策略共用一条 —— 策略因此不必等账户登录就能跑。
        # 放后台线程：TqApi 登录要几秒，主线程等它会把首帧卡住。
        from ttrade.market_feed import MarketFeed

        MarketFeed.warm_up()

    def _build_page_bar(self) -> QWidget:
        bar = QWidget()
        bar.setObjectName("Card")
        lay = QHBoxLayout(bar)
        lay.setContentsMargins(8, 4, 8, 4)
        lay.setSpacing(4)

        self.btn_page_study = QPushButton("策略研究")
        self.btn_page_trade = QPushButton("账户透视和交易")
        self.btn_page_port = QPushButton("策略交易和组合")
        self.btn_page_agent = QPushButton("ChanAgent")
        # 新名字第一次出现，得有一处解释：Chan Quant Agent AI
        self.btn_page_agent.setToolTip(
            "ChanAgent · Chan Quant Agent AI\n"
            "大模型助手：自然语言生成因子 / 策略 / 研报、读附件、扫全市场、一句话下单"
        )
        self.btn_page_verify = QPushButton("策略验证")
        self.btn_page_verify.setToolTip(
            "策略验证 · 逐根重放 + 前视偏差检测\n"
            "把当前 bar 之后的数据改掉重算：信号变了就说明因子偷看了未来"
        )
        self.btn_page_data = QPushButton("数据管理")
        self.btn_page_factor = QPushButton("因子面板")
        self.btn_page_factor.setToolTip(
            "单品种、单周期上逐个因子看效用\n"
            "点「分析」把因子库里所有因子算一遍排进表；换单因子看它的 IC 走势、"
            "衰减、分位收益和单独当策略的绩效对比")
        self._page_btns = (
            self.btn_page_study, self.btn_page_trade, self.btn_page_port,
            self.btn_page_agent, self.btn_page_verify, self.btn_page_data,
            self.btn_page_factor,
        )
        for i, b in enumerate(self._page_btns):
            b.setObjectName("PageTab")
            b.setCheckable(True)
            b.setMinimumWidth(132)
            b.clicked.connect(lambda _c=False, k=i: self._switch_page(k))
            lay.addWidget(b)
        self._page_btns[DEFAULT_PAGE].setChecked(True)
        lay.addStretch(1)

        self.lbl_live = QLabel("本地历史")
        self.lbl_live.setObjectName("Hint")
        lay.addWidget(self.lbl_live)

        # 详细的实时状态（最新价 / 连接进度 / 失败原因）。这一堆 setText 打在
        # 一个从没创建过的属性上，每次连实时都抛 AttributeError —— 槽函数里的
        # 异常只打到 stderr，pythonw 下看不见，表现就是「连上了但什么提示都没有」。
        self.lbl_live_msg = QLabel("")
        self.lbl_live_msg.setObjectName("Hint")
        lay.addWidget(self.lbl_live_msg)
        return bar

    def _show_risk_warn(self, info: dict) -> None:
        """滑动窗口阈值预警（非模态，不挡交易）。

        3.3.2 要求「预警方式包括但不限于弹窗提示、短信或邮件通知」——
        弹窗满足「至少一种」。这里**不能**用 `exec()`：它会在下单线程的事件
        循环里再起一个循环，交易回报全卡住（自检里 `_purecall` 那类崩溃的成因）。
        """
        try:
            what = "报单" if str(info.get("kind")) == "orders" else "撤单"
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Warning)
            box.setWindowTitle("阈值预警")
            box.setText(
                f"{info.get('account')} · {info.get('exchange')}"
                f" · {info.get('sec')} 秒内{what} {info.get('used')} 笔")
            stop = str(info.get("severity")) == "stop"
            box.setInformativeText(
                f"预警阈值 {info.get('limit')} 笔。"
                + ("已超过 2 倍，建议立即停手检查策略。" if stop
                   else "请关注是否异常（连点、追单、策略死循环）。"))
            box.setStandardButtons(QMessageBox.Ok)
            box.setModal(False)
            box.show()
            # 非模态窗口必须留引用，否则 Python 一回收窗口就消失
            self._risk_boxes.append(box)
            if len(self._risk_boxes) > 20:
                self._risk_boxes = self._risk_boxes[-10:]
        except Exception:                    # noqa: BLE001
            pass

    def _switch_page(self, idx: int) -> None:
        for i, b in enumerate(self._page_btns):
            b.setChecked(i == idx)
        self.pages.setCurrentIndex(idx)
        # 切到组合页时重读磁盘：「策略研究」里刚存的配置要立刻能看到
        if idx == PAGE_PORT:
            self.portfolio_page.reload()
        elif idx == PAGE_AGENT:
            self.agent_page.reload()
        elif idx == PAGE_DATA:
            self._sync_data_page()
        elif idx == PAGE_FACTOR:
            self.factor_page.set_market(self.market)

    def _sync_data_page(self) -> None:
        """把当前市场告诉数据页：Tushare 按市场走，天勤只有期货。

        `_populate_symbols()` 在数据页创建**之前**就会调到这里（页面栈按顺序建），
        所以必须能容忍 `data_page` 还不存在。
        """
        if not hasattr(self, "data_page"):
            return
        info = MARKETS[self.market]
        self.data_page.set_market(self.market, info["label"], info["dir"])

    def _on_data_changed(self, market: str) -> None:
        """补完数据：标的池、分钟线覆盖都可能变了，重读一遍。"""
        self._reload_store(market)

    # ---------------------------------------------------------- ChanAgent

    def _on_agent_study(self, cfg) -> None:
        """Agent 要「用某策略回测某品种」：切到研究页并套上配置。

        内置模板没有品种（`cfg.symbol` 为空），这时候只换策略和参数，
        品种保持用户当前选的那个 —— 换个品种不该顺带把标的也换掉。

        灌配置的过程里，切市场、换品种、换策略各会触发一次重算，那些都是**中间
        态**（上一个品种、上一个策略算出来的）。这些输出先攒着，只把最后一次发
        出去 —— 不然 Agent 会拿着 AAPL 的双均线数字，一本正经地讨论螺纹。
        """
        self._switch_page(PAGE_STUDY)
        self._pub_guard += 1
        try:
            if cfg.symbol:
                self.apply_config(cfg)
            else:
                f = self.cb_family.findData("rule")
                if f >= 0:
                    self.cb_family.setCurrentIndex(f)
                r = self.cb_strategy.findData(cfg.rule_key)
                if r >= 0:
                    self.cb_strategy.setCurrentIndex(r)
                for name, val in (cfg.rule_params or {}).items():
                    w = self.param_widgets.get(name)
                    if w is None:
                        continue
                    try:
                        w.setValue(int(round(float(val) * self.param_scales.get(name, 1))))
                    except (TypeError, ValueError):
                        continue
                # 灌参数属于「加载一条已存的策略」，是显式动作：手动模式下也算
                self._schedule(immediate=True, force=True)
        finally:
            self._pub_guard -= 1
        self._flush_publish()

    def _on_agent_portfolio(self, cfg) -> None:
        self._switch_page(PAGE_PORT)
        self.portfolio_page.accept(cfg)

    def _load_bars(self, market: str, key: str, period: str):
        """给「策略交易和组合」取行情。走主窗口的 DataStore，共用同一份缓存。

        🔴 这条路上**允许**主线程阻塞式补数（2026-12-11）：组合页「查看回测」
        本来就是一按按钮在等结果的动作，不是「随手切页就卡住」那种。而它取数
        确实在主线程（`_prepare` 的注释写着「取数留在主线程」）。

        不开这个口子的话，`_fetch_tail` 的主线程闸门会把补数段整段跳过
        ⇒ 补数的那几根**没有衍生列** ⇒ 期权因子（`iv_near` / `pcr`）整列 NaN
        ⇒ 分数和策略研究页不一致 ⇒ **信号一边出场、一边还持空单**
        （用户 2026-12-11 现场：查看回测「当前状态：空仓」、研究页「空头持仓」、
        实盘理论仓也还持着空单）。
        """
        store = self.stores.get(market)
        if store is None:
            return None
        prev = getattr(store, "_allow_tail_on_main", False)
        if hasattr(store, "_allow_tail_on_main"):
            store._allow_tail_on_main = True
        try:
            # 组合页 / 查看回测：交**纯本地历史**给 `_merge_seg`，由它按
            # `frame_build` 合并实时段并挂 aux（不再在已合并帧上二次拼接）
            return store.local(key, period or PERIOD_1D)
        finally:
            if hasattr(store, "_allow_tail_on_main"):
                store._allow_tail_on_main = prev

    def _load_tail(self, market: str, key: str, period: str, df):
        """给「策略交易和组合」补「库尾 → 现在」：和单品种同一条路。

        🔴 单品种的「查看回测」一直有补数（`DataStore.get` 里就接了
        `_with_live_tail` / `_fetch_tail`），多品种和截面没有 —— 于是同一页上
        净值跑到了今天、K 线却停在库里最后一根（用户 2026-12-07）。
        这里把同一个 `fetch_tail` 递给组合页，让它逐腿补，口径不另开一套。
        """
        store = self.stores.get(market)
        if store is None or not hasattr(store, "fetch_tail"):
            return None
        # 同 `_load_bars`：这是「点了按钮在等」的路径，允许主线程补数。
        prev = getattr(store, "_allow_tail_on_main", False)
        if hasattr(store, "_allow_tail_on_main"):
            store._allow_tail_on_main = True
        try:
            return store.fetch_tail(key, period or PERIOD_1D, df)
        finally:
            if hasattr(store, "_allow_tail_on_main"):
                store._allow_tail_on_main = prev

    def _agent_config(self, p: dict, note: str = ""):
        """把 Agent 的动作块翻成一份配置。翻不出来返回 `(None, 原因)`。

        `"strategy"` 这个字段模型有三种可能写法，都得认 —— 它只看得见**名字**，
        截图里没有 key：

        1. `STRATEGIES` 的代号（`ma_cross`）—— 没有歧义，先认这个
        2. **策略库里的模板**（`a62cd55e1389` / `碳酸锂动量60-5m`）—— 用户自己存
           好的整份配置，品种、周期、参数都定了，要整套搬走。用户说「把碳酸锂
           那个策略加进组合」指的就是这个，它**不是**一条规则策略
        3. `STRATEGIES` 的显示名（`双均线交叉`、`双均线交叉 · 内置`）

        以前只拿 `key in STRATEGIES` 硬比，第 2、3 种写法一律回「平台没有这个
        策略」，模型再怎么试都没用 —— 它没有别的信息可用了。
        """
        name = str(p.get("strategy", "") or "").strip()
        if not name:
            return None, "动作块里没有 strategy 字段"
        try:
            vol = int(p.get("volume", 0) or 0)
        except (TypeError, ValueError):
            vol = 0

        key = name if name in STRATEGIES else ""
        lib = None if key else SStore.find_library(name)
        if not key and lib is None:
            key = resolve_key(name)
        if not key and lib is None:
            # 名字去重：同一个模板存过几版（「白银动量60-1h」现在有三条），
            # 报错里连着列三遍只会让人以为坏了
            libs = "、".join(dict.fromkeys(c.title() for c in SStore.load_library()))
            return None, (f"平台没有这个策略：{name}。策略库里现在有：{libs or '（空）'}；"
                          f"另有 {len(TPL.keys())} 条内置模板（ChanAgent → 策略库）；"
                          f"规则策略代号有：{available_text()}")

        if lib is not None:
            # 模板是一整份配置：品种、周期、参数全照搬，只让手数听动作块的。
            # 不让 payload 里的 symbol/period 覆盖 —— 那是模型自己从截图猜的，
            # 猜错一个周期就是另一个策略，静默换掉比报错更糟。
            cfg = lib.clone()
            cfg.name = lib.title()
            if vol > 0:
                cfg.sizing, cfg.volume = "fixed", vol
            cfg.note = self._agent_short_note(note, cfg)
            return cfg, ""

        # A 股代码三种写法（`600000` / `600000.SH` / `SSE.600000`）先收敛，
        # 否则模型说「用茅台回测双均线」会被回一句「品种不存在」
        sym, ex = SStore.normalize_symbol(p.get("symbol", ""), p.get("exchange", ""))
        cfg = SStore.StrategyConfig(
            symbol=sym,
            exchange=ex,
            period=p.get("period", "1d"),
            rule_key=key,
            rule_params=dict(p.get("params") or {}),
            # Agent 明说了几手就按固定手数，没说就走「分配资金」口径
            sizing="fixed" if vol else "capital",
            volume=vol or 1,
        )
        # 交易所确定之后才能判市场，所以 note 放在构造完再填（见下）
        cfg.note = self._agent_short_note(note, cfg)
        return cfg, ""

    @staticmethod
    def _agent_short_note(note: str, cfg) -> str:
        """Agent 造出来的配置该不该允许做空。

        `note` 这个字段是「做空标记」（`"short"` = 允许做空）。它以前还被当成
        备注文本传过 —— `_agent_config(p, note="Agent 回测")` —— 而那个字符串
        从来没被显示过，实际效果只是「悄悄退化成只做多」。期货策略绝大多数是
        多空双向的（双均线、唐奇安、MACD），只做多等于跑的是另半个策略，
        收益对不上策略说明，而且**不报错**。

        现在：Agent 明确说 short 就照办，没说就按市场默认（期货勾上、A 股 / 美股
        不勾），判据统一走 `replay.resolve_allow_short()` —— 别再用
        `default_allow_short()`，那会把用户显式取消勾选（`note="long"`）也一起
        翻回允许做空。

        ⚠️ 这里 `cfg.note` 还没赋值（本函数的返回值就是要赋给它的），所以显式意图
        得先自己接住，再落到「市场默认」那一档。
        """
        if note == "short":
            return "short"
        if note == "long":
            return ""
        return "short" if replay.resolve_allow_short(cfg) else ""

    def _on_agent_trade(self, action) -> None:
        """Agent 给了交易动作。动作**已经在界面上确认过**才走到这里。"""
        p = action.payload
        if action.kind == "backtest":
            cfg, why = self._agent_config(p, note="")
            if cfg is None:
                self.agent_page.notify(why, bad=True)
                return
            # 先告诉 Agent 页「这次结果要喂回模型」。用户自己点回测不该触发一轮
            # 对话，只有模型问出来的结果才值得它接着往下说。放在解析**之后**：
            # 解析失败就直接返回了，标记挂着会让下一次用户自己点的回测莫名
            # 触发一轮对话
            self.agent_page.begin_backtest_feedback()
            # 结果落在**策略研究页**，并顺手把配置灌回那排控件。
            #
            # 早先这里是切到「策略交易和组合」再 `show_config`，理由是「研究页是
            # 用户手上正在调的那套参数，模型问一句就把它冲掉说不过去」。但实际用
            # 下来相反：模型跑完回测，用户十次有九次是接着在那儿改参数再跑一遍，
            # 结果落在组合页意味着「改参数得先切页、再把配置重灌一遍」。而且组合
            # 页只有结果，没有参数面板，看完想调一下无从下手。
            #
            # 灌配置期间（切市场 / 换品种 / 换策略各触发一次重算）只把最后一次
            # 结果发出去，见 `_on_agent_study` 里的 `_pub_guard`。
            self._on_agent_study(cfg)
            return


        if action.kind != "trade":
            return

        if p.get("mode") == "manual":
            self._agent_manual(p)
            return

        cfg, why = self._agent_config(p, note="short")
        if cfg is None:
            self.agent_page.notify(why, bad=True)
            return
        self._switch_page(PAGE_PORT)
        msg = self.portfolio_page.accept(cfg)
        # 回执里把**实际用上的**品种/周期/手数写全：模型可能报的是「碳酸锂
        # 动量60-5m」而模板里定的是 1h，让用户一眼看出到底跑的是哪一套
        self.agent_page.notify(
            f"{msg}（{cfg.title()}：{cfg.key() or '未选品种'} {cfg.period}"
            f" · {cfg.strategy_label()} · {cfg.size_text()}）")

    def _agent_manual(self, p: dict) -> None:
        """主观买卖：只对**当前实时会话**的品种生效。

        合约代码必须取实时会话的 `underlying`（真实主力），不能拿品种名拼 ——
        主连 `KQ.m@` 只能看行情、不能下单。
        """
        sym, ex = SStore.normalize_symbol(p.get("symbol", ""), p.get("exchange", ""))
        want = contract_key(sym, ex)
        if not self.live.running or self._live_state is None:
            self.agent_page.notify("还没连上天勤，先到「账户透视和交易」连上账户", bad=True)
            return
        if self._live_key != want:
            self.agent_page.notify(
                f"当前实时会话是 {self._live_key or '空'}，和 {want} 不一致。"
                "先在「账户透视和交易」页把实时切到这个品种", bad=True)
            return
        und = getattr(self._live_state, "underlying", "") or ""
        if not und:
            self.agent_page.notify("还没拿到真实主力合约，等行情推一帧再试", bad=True)
            return
        ok = self.live.place(und, p["side"], p["offset"], int(p.get("volume", 1)), None)
        if ok:
            side = "买入" if p["side"] == "BUY" else "卖出"
            self.agent_page.notify(
                f"已提交：{side} {p['offset']} {und} {p.get('volume', 1)} 手（市价）")

    def _build_study_page(self) -> QWidget:
        page = QWidget()
        root = QHBoxLayout(page)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(12)

        # 侧边栏要够宽才放得下「日窗起(分)」这类参数名和带单位的数值。
        # 296 那会儿一列滑杆挤成一条缝，参数一多就得靠猜
        self.sidebar = self._build_sidebar()
        root.addWidget(self.sidebar)

        # 五页结果由 `ResultView` 统一提供。「策略交易和组合」里双击一条策略
        # 打开的是同一个类 —— 一处实现两处挂载，不会出现「这边改好了那边还是
        # 老图」的情况。
        self.view = ResultView("single", self)
        self.tabs = QTabWidget()
        for title, w in self.view.pages():
            self.tabs.addTab(w, title)
        self.view.status.connect(self.lbl_status.setText)
        # 「启动实时」挂在 K 线与信号页的标题行上：它只影响这张图，放侧边栏会
        # 让人以为它跟回测参数有关
        self.view.add_chart_action(self._build_live_btn())
        # 多品种 / 截面策略是**组合净值**，没有「某一条策略的 K 线」可言，用另一套
        # 视图（绩效 / 阶段 / 交易记录三页）。两个视图叠在一个 QStackedWidget 里，
        # 按当前模式切换 —— 把两套页签硬塞进同一个 QTabWidget 会变成 8 个页签。
        self.view_port = ResultView("portfolio", self)
        self.tabs_port = QTabWidget()
        for title, w in self.view_port.pages():
            self.tabs_port.addTab(w, title)
        self.view_port.status.connect(self.lbl_status.setText)
        self.view_stack = QStackedWidget()
        self.view_stack.addWidget(self.tabs)
        self.view_stack.addWidget(self.tabs_port)
        root.addWidget(self.view_stack, 1)
        return page

    def _show_single_view(self) -> None:
        if hasattr(self, "view_stack"):
            self.view_stack.setCurrentIndex(0)

    def _show_port_view(self) -> None:
        if hasattr(self, "view_stack"):
            self.view_stack.setCurrentIndex(1)

    def _set_cross_factor_tab_visible(self, on: bool) -> None:
        """「截面因子分析」只在截面策略跑完时有内容。

        多品种等权组合把它藏起来 —— 那页写的是「这一页只对截面策略有效」，
        摆在那儿等于提醒用户「我们做了个用不上的页签」。
        """
        if hasattr(self, "tabs_port"):
            set_tab_visible(self.tabs_port, "截面因子分析", on)

    def _build_live_btn(self) -> QPushButton:
        """研究页的实时开关。**手动**：换品种 / 换周期就断开，要再看得自己点。"""
        self.btn_live = QPushButton("启动实时")
        self.btn_live.setObjectName("LiveBtn")
        self.btn_live.setCheckable(True)
        self.btn_live.setToolTip(
            "连天勤，按当前品种和周期补齐本地历史，再把实时推送拼到 K 线上。\n"
            "手动开关：换品种或换周期会自动断开 —— 研究页是调参的地方，\n"
            "不该边拖滑杆边反复登录天勤。\n"
            "「日线Tushare」没有实时，要实时日线请把周期切到「日线」（天勤）。"
        )
        self.btn_live.toggled.connect(self._on_study_live_toggled)
        return self.btn_live

    def _build_sidebar(self) -> QWidget:
        content = QWidget()
        content.setObjectName("SidePanel")
        lay = QVBoxLayout(content)
        lay.setContentsMargins(0, 0, 6, 0)
        lay.setSpacing(10)
        # 关键：让布局的最小尺寸等于内容真实尺寸，否则 QScrollArea 会把控件压扁
        lay.setSizeConstraint(QLayout.SetMinimumSize)

        # 标题
        head = QWidget()
        hl = QVBoxLayout(head)
        hl.setContentsMargins(4, 0, 4, 4)
        hl.setSpacing(2)
        t = QLabel("ChanQuant 禅量")
        t.setObjectName("AppTitle")
        self.lbl_sub = QLabel(MARKETS[self.market]["sub"])
        self.lbl_sub.setObjectName("AppSub")
        self.lbl_sub.setWordWrap(True)
        hl.addWidget(t)
        hl.addWidget(self.lbl_sub)
        lay.addWidget(head)

        # 选择卡片
        card = QFrame()
        card.setObjectName("Card")
        cl = QVBoxLayout(card)
        cl.setContentsMargins(12, 12, 12, 12)
        cl.setSpacing(8)

        cl.addWidget(self._section("市场"))
        self.cb_market = QComboBox()
        for mk, info in MARKETS.items():
            n = len(self.stores[mk].items)
            self.cb_market.addItem(f"{info['label']}（{n} 个标的）", mk)
        # 信号还没连（在 _populate_symbols 里才 connect），这时改选中不会触发重算
        i = self.cb_market.findData(self.market)
        if i >= 0:
            self.cb_market.setCurrentIndex(i)
        cl.addWidget(self.cb_market)

        cl.addWidget(self._section("标的"))
        self.cb_symbol = QComboBox()
        self.cb_symbol.setMaxVisibleItems(18)
        cl.addWidget(self.cb_symbol)
        # 合约层：主连 / 具体合约 / 期权合约。**品种和合约不是一回事** ——
        # 品种是连续复权的主连，回测和截面都基于它；合约有到期日、曲线是断的，
        # 只适合看图。这一层默认「主连」，选合约不会改变回测口径。
        self.contract_pick = ContractPicker()
        self.contract_pick.changed.connect(self._on_contract_changed)
        cl.addWidget(self.contract_pick)
        # T 型报价：合约层一次只能看一个合约，而「平值在哪、两边 IV 差多少」
        # 是横截面问题。这一层开一张表，双击任意档回到上面那层画 K 线
        self.btn_quote = QPushButton("期权链 / T 型报价")
        self.btn_quote.setObjectName("Ghost")
        self.btn_quote.setToolTip(
            "一条期权链上所有行权价的认购/认沽并排看：最新价、涨跌、成交量、\n"
            "持仓量、现场反解的 IV。双击左侧看认购、右侧看认沽。"
        )
        self.btn_quote.clicked.connect(self._open_option_quote)
        cl.addWidget(self.btn_quote)
        # 多品种勾选：截面策略要一批品种，多品种回测也是。按钮上直接写「已选
        # N 个」，不点开就知道现在是单品种还是组合
        self.sym_pick = SymbolPicker("多品种回测")
        self.sym_pick.setToolTip(
            "勾选多个品种：同一套策略在每个品种上各跑一遍，净值等权平均。\n"
            f"截面策略要求至少 {cross_engine.MIN_CROSS} 个品种。"
        )
        cl.addWidget(self.sym_pick)
        # A 股 5577 只，勾选框面板装不下（几千个 QCheckBox 会直接卡死），
        # 所以 A 股多一条「按条件选股」的入口，筛完把结果灌进 sym_pick
        self.btn_stock_pick = QPushButton("按条件选股…")
        self.btn_stock_pick.setToolTip(
            "按板块 / 行业 / 成交额 / 市值 / 关键词筛 A 股，选中的直接进品种池。\n"
            "默认只留近 20 日日均成交额 ≥ 1 亿的，流动性太差的票回测结论不可信。"
        )
        self.btn_stock_pick.clicked.connect(self._open_stock_pick)
        self.btn_stock_pick.setVisible(False)
        cl.addWidget(self.btn_stock_pick)
        self.lbl_pick = QLabel("")
        self.lbl_pick.setObjectName("Hint")
        self.lbl_pick.setWordWrap(True)
        cl.addWidget(self.lbl_pick)

        cl.addWidget(self._section("周期"))
        self.cb_period = QComboBox()
        for p in GUI_PERIODS:
            self.cb_period.addItem(PERIOD_LABEL.get(p, p), p)
        self.cb_period.setToolTip(
            "日线来自 Tushare（20 年）；5 分钟 / 1 小时来自天勤（10 年），\n"
            "15/30 分钟由 5 分钟合并、2/4 小时由 1 小时合并。\n"
            "2 日 / 周线由日线合成：2 日线是「连续两根日线成对」，周线按自然周\n"
            "（周一到周日）分组，都不需要额外下载。\n"
            "两个数据源的主力换月口径不同，跨周期的绝对价位会有细微差异。"
        )
        cl.addWidget(self.cb_period)
        self.lbl_period = QLabel("")
        self.lbl_period.setObjectName("Hint")
        self.lbl_period.setWordWrap(True)
        cl.addWidget(self.lbl_period)

        cl.addWidget(self._section("策略类型"))
        self.cb_family = QComboBox()
        for key, label, tip in FAMILIES:
            self.cb_family.addItem(label, key)
            self.cb_family.setItemData(
                self.cb_family.count() - 1, tip, Qt.ToolTipRole
            )
        cl.addWidget(self.cb_family)

        # ---------------------------------------------- 截面策略（两步弹窗）
        #
        # 截面策略天生是**两步**：第一步决定「拿哪些品种、多哪几个空哪几个」，
        # 第二步决定「选出来的这些品种怎么下单」。两件事竖着排在侧边栏里，一屏
        # 放不下；更麻烦的是第二步的内容会随第一步变（截面对冲根本没有时序腿），
        # 并排摆着会让人以为那些参数是一回事，改一个也不知道影响了哪一步。
        #
        # 所以侧边栏只留一个按钮 + 一段摘要，参数全在弹窗里左右并排：左边第一步，
        # 右边第二步。格局参照期权 T 型报价。
        self.cross_step1, self.cross_step2 = self._build_cross_panels()
        self.cross_dlg = CrossSetupDialog(self)
        self.cross_dlg.attach(self.cross_step1, self.cross_step2)

        self.box_cross = QWidget()
        pc = QVBoxLayout(self.box_cross)
        pc.setContentsMargins(0, 0, 0, 0)
        pc.setSpacing(8)
        self.btn_cross_setup = QPushButton("配置截面策略（两步）…")
        self.btn_cross_setup.setToolTip(
            "打开两步配置窗：左边第一步只筛品种（截面模式、第一步因子周期、\n"
            "筛池因子与筛池频率）；右边第二步选多空（因子模式 / 截面因子表 /\n"
            "等权、因子参数、调仓频率、多空腿数、资金分配、时序腿）。\n"
            "截面对冲没有时序腿，右边就不显示那一块。"
        )
        self.btn_cross_setup.clicked.connect(self._open_cross_setup)
        pc.addWidget(self.btn_cross_setup)

        self.lbl_cross_sum = QLabel("")
        self.lbl_cross_sum.setObjectName("Hint")
        self.lbl_cross_sum.setWordWrap(True)
        pc.addWidget(self.lbl_cross_sum)

        self.lbl_cross_hint = QLabel("")
        self.lbl_cross_hint.setObjectName("Hint")
        self.lbl_cross_hint.setWordWrap(True)
        pc.addWidget(self.lbl_cross_hint)
        cl.addWidget(self.box_cross)

        # ---------------------------------------------- 规则策略页
        # 用 show/hide 而不是 QStackedWidget：堆叠容器的高度取所有页的最大值，
        # 规则模式下会被因子页的因子列表撑出一大块空白。
        self.box_rule = QWidget()
        pr = QVBoxLayout(self.box_rule)
        pr.setContentsMargins(0, 0, 0, 0)
        pr.setSpacing(8)
        pr.addWidget(self._section("规则策略"))
        self.cb_strategy = QComboBox()
        self._fill_strategy_combo()
        pr.addWidget(self.cb_strategy)

        # 反向交易：把信号整体翻过来（多 ↔ 空）。有些规则反过来做才有 alpha ——
        # 与其为每个方向各写一条策略，不如留一个开关。信号在 `run_strategy` 里
        # 就翻掉，研究页 / 组合回放 / 实盘用的是同一份，不会「图上做多、实盘做空」
        self.chk_reverse = QCheckBox("反向交易（多 ↔ 空）")
        self.chk_reverse.setToolTip(
            "勾上之后，原先做多的地方做空、原先做空的地方做多，空仓不变。\n"
            "取反发生在策略算出信号之后、因子过滤和回测之前 —— 参数不用改，\n"
            "因子过滤的方向也跟着一起翻。存进策略配置，实盘按同一个方向下单。"
        )
        pr.addWidget(self.chk_reverse)

        self.lbl_desc = QLabel("")
        self.lbl_desc.setObjectName("Hint")
        self.lbl_desc.setWordWrap(True)
        self.lbl_desc.setMinimumHeight(44)
        pr.addWidget(self.lbl_desc)

        pr.addWidget(self._section("参数"))
        self.param_box = QVBoxLayout()
        self.param_box.setContentsMargins(0, 0, 0, 0)
        self.param_box.setSpacing(8)
        pr.addLayout(self.param_box)
        cl.addWidget(self.box_rule)

        # ---------------------------------------------- 因子策略页
        self.box_factor = QWidget()
        pf = QVBoxLayout(self.box_factor)
        pf.setContentsMargins(0, 0, 0, 0)
        pf.setSpacing(8)
        pf.addWidget(self._section("因子模式"))
        self.cb_fmode = QComboBox()
        for key, label, tip in FACTOR_MODES:
            self.cb_fmode.addItem(label, key)
            self.cb_fmode.setItemData(self.cb_fmode.count() - 1, tip, Qt.ToolTipRole)
        pf.addWidget(self.cb_fmode)

        self.lbl_fmode = QLabel("")
        self.lbl_fmode.setObjectName("Hint")
        self.lbl_fmode.setWordWrap(True)
        pf.addWidget(self.lbl_fmode)
        cl.addWidget(self.box_factor)

        # ---------------------------------------------- 样本稀疏采样（仅 ML）
        #
        # 分钟线上每根 bar 都当样本的话，相邻样本的标签重叠 horizon 根 —— 同一段
        # 行情被数了 horizon 遍。模型学到的是「这几天在涨」，不是「这种形态之后
        # 会涨」。而且 5 分钟一年 6 万根，绝大多数是横盘噪声。
        #
        # 这里让用户用**一组因子或一条规则**决定「哪几根值得学」，再按触发强度
        # 分档：强突破和弱突破分成不同档，各档都成样本 —— 标签才够丰富。
        self.box_sparse = QFrame()
        self.box_sparse.setObjectName("SubCard")
        sp = QVBoxLayout(self.box_sparse)
        sp.setContentsMargins(10, 9, 10, 9)
        sp.setSpacing(7)

        self.chk_sparse = QCheckBox("只在信号触发时建样本（稀疏采样）")
        self.chk_sparse.setToolTip(
            "开启后训练集只保留「触发」的那几根 bar，模型的观点也只在这几根刷新，\n"
            "触发点之间沿用上一次的分数。\n\n"
            "为什么需要：分钟线上每根 bar 都是样本的话，相邻样本的标签重叠 horizon 根，\n"
            "等于同一段行情被数了好几遍；而真正值得学的「突破那一刻」只占几个百分点。\n\n"
            "进场：只在触发点，方向由触发给（向上突破做多、向下破位做空），\n"
            "模型分数在那一侧过进场阈值才真的开仓。\n"
            "出场：每根都看触发强度，回落到离场阈值以内就平 —— 分数在触发点之间是\n"
            "阶梯常值，拿它出场等于永远等不到。规则触发的仓位跟规则自己的 signal 平。\n\n"
            "触发因子可以都选「不用」，那就只用规则触发（方向全由规则给）。\n"
            "「反转因子 / 反转规则」把对应那条通道的方向取反。"
        )
        self.chk_sparse.toggled.connect(self._on_sparse_toggled)
        sp.addWidget(self.chk_sparse)

        self.sparse_body = QWidget()
        sb = QVBoxLayout(self.sparse_body)
        sb.setContentsMargins(0, 0, 0, 0)
        sb.setSpacing(6)

        r1 = QHBoxLayout()
        r1.setContentsMargins(0, 0, 0, 0)
        r1.setSpacing(6)
        self.cb_trig1 = QComboBox()
        self.cb_trig1.setToolTip(
            "触发因子一：它的时序 Z-score 越过阈值就算触发。\n"
            "选「不用」表示这一侧不采样本 —— 两个因子都选「不用」时，\n"
            "触发就只剩规则那一条路（只用规则）。"
        )
        self._fill_factor_combo(self.cb_trig1, "mom_20", empty="（不用触发因子）")
        self.cb_trig2 = QComboBox()
        self.cb_trig2.setToolTip("触发因子二（可选）：和第一个取均值，两个都高才算强触发")
        self._fill_factor_combo(self.cb_trig2, "vol_20", empty="（不用第二个因子）")
        # 一行一个：卡片里再嵌一层之后只剩 ~300 px，两个下拉并排装不下
        # 「趋势 · 动量 120 日」这种长名字，硬塞会把整张卡片撑宽、右边被裁掉
        sb.addWidget(self.cb_trig1)
        sb.addWidget(self.cb_trig2)

        r2 = QHBoxLayout()
        r2.setContentsMargins(0, 0, 0, 0)
        r2.setSpacing(6)
        self.cb_trig_rule = QComboBox()
        self.cb_trig_rule.setToolTip(
            "规则触发（可选）：这条规则刚开仓的那一根也建样本。\n"
            "和因子触发是「或」的关系 —— 任一命中就采。\n\n"
            "点右边「参数」改这条规则自己的参数：和主策略那组滑杆是两套，\n"
            "改这里不会动到「策略」下拉里选的规则。按钮上带 * 表示参数已改过。"
        )
        self.cb_trig_rule.addItem("（不用规则触发）", "")
        for key, st in STRATEGIES.items():
            self.cb_trig_rule.addItem(st.label, key)
        self._fit_width(self.cb_trig_rule)
        # 参数按钮就摆在选规则的地方：规则触发的参数和主策略那组滑杆是**两套**
        # （一个决定在哪儿建样本，一个决定策略本身怎么走），放远了没人找得到
        r2a = QHBoxLayout()
        r2a.setContentsMargins(0, 0, 0, 0)
        r2a.setSpacing(6)
        r2a.addWidget(self.cb_trig_rule, 1)
        self.btn_trig_params = QPushButton("参数")
        # 次要按钮用 Ghost：默认样式是主操作蓝，一个调参数的辅助按钮不该抢眼
        self.btn_trig_params.setObjectName("Ghost")
        self.btn_trig_params.setCursor(Qt.PointingHandCursor)
        self.btn_trig_params.setFixedHeight(26)
        self.btn_trig_params.setToolTip("设置这条规则触发用的参数")
        self.btn_trig_params.clicked.connect(self._on_trig_rule_params)
        r2a.addWidget(self.btn_trig_params, 0)
        sb.addLayout(r2a)

        # 反转：因子那侧和规则那侧各一个。反的是「往哪边算触发」，不是把策略做成
        # 反手 —— 标签仍是前向收益，模型学到的仍是「之后会涨」，只是样本来自反方向
        r2b = QHBoxLayout()
        r2b.setContentsMargins(0, 0, 0, 0)
        r2b.setSpacing(6)
        self.chk_trig_flip = QCheckBox("反转因子")
        self.chk_trig_flip.setToolTip(
            "把触发因子的强度取负号：向上突破变成向下破位，向下破位变成向上突破。\n"
            "样本方向、进场方向、「只采向上 / 只采向下」的筛法都跟着翻。\n\n"
            "什么时候用：这个因子你读反了 —— 动量类因子在震荡市里「突破即回落」，\n"
            "突破那根之后往往是往回走，这时该把触发方向反过来。\n\n"
            "注意：反转的是「在哪儿学、往哪边做」，不是把策略做成反手策略。\n"
            "标签还是前向收益，模型学的还是「之后会涨」。"
        )
        self.chk_trig_rule_flip = QCheckBox("反转规则")
        self.chk_trig_rule_flip.setToolTip(
            "把规则自己的 signal 取负号：规则本来做多的位置改做空，反之亦然。\n"
            "规则通道的进场方向、出场（signal 变 0 或翻向就平）都跟着翻。\n\n"
            "什么时候用：这条规则在你的品种 / 周期上方向是反的（比如均线在\n"
            "震荡品种上「金叉即见顶」），又不想另外写一条规则。"
        )
        r2b.addWidget(self.chk_trig_flip)
        r2b.addWidget(self.chk_trig_rule_flip)
        r2b.addStretch(1)
        sb.addLayout(r2b)

        self.cb_trig_side = QComboBox()
        self.cb_trig_side.addItem("向上向下都采", "both")
        self.cb_trig_side.addItem("只采向上", "up")
        self.cb_trig_side.addItem("只采向下", "down")
        sb.addWidget(self.cb_trig_side)

        r3 = QHBoxLayout()
        r3.setContentsMargins(0, 0, 0, 0)
        r3.setSpacing(6)
        self.sp_trig_z = QDoubleSpinBox()
        self.sp_trig_z.setRange(0.0, 4.0)
        self.sp_trig_z.setSingleStep(0.1)
        self.sp_trig_z.setDecimals(1)
        self.sp_trig_z.setValue(1.0)
        self.sp_trig_z.setPrefix("阈值 ")
        self.sp_trig_z.setSuffix(" σ")
        self.sp_trig_z.setToolTip(
            "触发强度（因子 Z-score 的绝对值）要多大才算数。\n"
            "1.0 大约留下 5~10% 的 bar；调到 0.5 会多一倍，调到 2.0 只剩百分之几。"
        )
        self.sp_trig_tiers = QSpinBox()
        self.sp_trig_tiers.setRange(0, 5)
        self.sp_trig_tiers.setValue(3)
        self.sp_trig_tiers.setPrefix("分 ")
        self.sp_trig_tiers.setSuffix(" 档")
        self.sp_trig_tiers.setToolTip(
            "把触发强度分成几档，每档各自成一个样本。\n"
            "0 = 不分档（所有触发点一个样）。3 档意味着「1.0~1.5σ」「1.5~2.0σ」\n"
            "「2.0σ 以上」各采一次 —— 弱突破和强突破是两种样本。"
        )
        r3.addWidget(self.sp_trig_z, 1)
        r3.addWidget(self.sp_trig_tiers, 1)
        sb.addLayout(r3)

        # 和下面那行同一个毛病：带前后缀的两个数字框，最小宽度各按整串文字算
        # （143 + 107 px），并排就比卡片可用宽度（~304 px）还宽，整张卡片被撑到
        # 326 px、右边被裁掉。宽度交给布局，文字挤了由控件自己省
        for w in (self.sp_trig_z, self.sp_trig_tiers):
            w.setSizePolicy(QSizePolicy.Ignored, w.sizePolicy().verticalPolicy())

        r4 = QHBoxLayout()
        r4.setContentsMargins(0, 0, 0, 0)
        r4.setSpacing(6)
        self.sp_trig_span = QDoubleSpinBox()
        self.sp_trig_span.setRange(0.1, 3.0)
        self.sp_trig_span.setSingleStep(0.1)
        self.sp_trig_span.setDecimals(1)
        self.sp_trig_span.setValue(0.5)
        self.sp_trig_span.setPrefix("每档 ")
        self.sp_trig_span.setSuffix(" σ")
        self.sp_trig_span.setToolTip(
            "相邻两档之间隔多少个 σ。0.5 表示 1.0~1.5、1.5~2.0、2.0 以上。"
        )
        self.sp_trig_cool = QSpinBox()
        self.sp_trig_cool.setRange(0, 500)
        self.sp_trig_cool.setValue(10)
        self.sp_trig_cool.setPrefix("冷却 ")
        self.sp_trig_cool.setSuffix(" 根")
        self.sp_trig_cool.setToolTip(
            "同一档在这么多根之内不重复采样。一次突破持续 20 根的话，\n"
            "不设冷却就会建 20 个几乎一样的样本。"
        )
        r4.addWidget(self.sp_trig_span, 1)
        r4.addWidget(self.sp_trig_cool, 1)
        sb.addLayout(r4)
        # 这两个带前后缀的数字框，最小宽度按「每档 0.5 σ」整串文字算（各 127 px），
        # 两个并排正好比可用宽度多 8 px。让宽度跟着布局走，文字挤了由控件自己省略
        for w in (self.sp_trig_span, self.sp_trig_cool):
            w.setSizePolicy(QSizePolicy.Ignored, w.sizePolicy().verticalPolicy())

        sp.addWidget(self.sparse_body)
        self.sparse_body.setVisible(False)
        cl.addWidget(self.box_sparse)

        # ---------------------------------------------- 因子过滤（仅规则模式）
        self.box_filter = QFrame()
        self.box_filter.setObjectName("SubCard")
        fl = QVBoxLayout(self.box_filter)
        fl.setContentsMargins(10, 9, 10, 9)
        fl.setSpacing(7)

        self.chk_filter = QCheckBox("用因子过滤规则信号")
        self.chk_filter.setToolTip(
            "只做减法：规则说要开仓时，因子不同意就不开。\n"
            "因子永远不会让规则策略开出它本来不想开的仓。"
        )
        fl.addWidget(self.chk_filter)

        self.cb_filter_mode = QComboBox()
        for key, label, _tip in FACTOR_MODES:
            self.cb_filter_mode.addItem(label, key)
        fl.addWidget(self.cb_filter_mode)

        self.cb_filter_when = QComboBox()
        self.cb_filter_when.addItem("只在开仓时否决", "entry")
        self.cb_filter_when.addItem("等因子转好再进", "delay")
        self.cb_filter_when.addItem("转差就离场", "hold")
        self.cb_filter_when.setToolTip(
            "只在开仓时否决：规则开仓那一刻因子不同意，整笔跳过，\n"
            "等规则先平掉再重新开仓才给下一次机会。最严格。\n\n"
            "等因子转好再进：因子不同意就先等着，转好了再进。\n"
            "只推迟入场，几乎每笔最终都会进去，对仓位影响很小。\n\n"
            "转差就离场：持仓期间因子一旦转向立即平仓。\n"
            "回撤改善最明显，但换手会大幅上升。"
        )
        fl.addWidget(self.cb_filter_when)

        # -------------------------------- 按策略过滤（与因子过滤互斥）
        # 只做减法：规则要开多时，当前时刻必须落在参考策略的多头持仓时段；
        # 要开空时落在它的空头持仓时段。只在开仓那一刻判，不干预出场。
        self.chk_sfilter = QCheckBox("用策略过滤规则信号")
        self.chk_sfilter.setToolTip(
            "规则策略要开多时，当前时刻必须落在参考策略的**多头持仓时段**；\n"
            "要开空时落在它的**空头持仓时段**。只否决开仓，不干预出场。\n\n"
            "候选只列策略库里与当前品种相同、且周期 ≥ 当前策略周期的策略\n"
            "（大周期定方向、小周期找入场）。与「用因子过滤」二选一。"
        )
        fl.addWidget(self.chk_sfilter)

        self.box_sfilter = QWidget()
        sl = QVBoxLayout(self.box_sfilter)
        sl.setContentsMargins(0, 0, 0, 0)
        sl.setSpacing(5)
        self.lbl_sfilter_hint = QLabel(
            "只列策略库里同品种、且周期 ≥ 本策略的策略（按持仓方向过滤开仓）")
        self.lbl_sfilter_hint.setObjectName("Hint")
        self.lbl_sfilter_hint.setWordWrap(True)
        sl.addWidget(self.lbl_sfilter_hint)
        self.cb_sfilter = QComboBox()
        self.cb_sfilter.setToolTip(
            "参考策略来自策略库：只列与当前规则策略品种相同、且周期不小于\n"
            "当前策略周期的条目。选择后，只在开仓时核对参考策略的持仓方向。"
        )
        sl.addWidget(self.cb_sfilter)
        fl.addWidget(self.box_sfilter)
        cl.addWidget(self.box_filter)

        # ---------------------------------------------- 因子选择（两处共用）
        # 因子策略和因子过滤不会同时生效，所以共用一套控件：切换时只换标题，
        # 选中的因子保留下来，从「策略」改成「过滤」不用重新勾一遍。
        self.box_fsel = QWidget()
        sf = QVBoxLayout(self.box_fsel)
        sf.setContentsMargins(0, 0, 0, 0)
        sf.setSpacing(8)

        self.lbl_fsel = self._section("因子选择")
        sf.addWidget(self.lbl_fsel)

        # 打分范围写在因子列表**上面**：进场阈值滑杆是 0.1~3.0，而分数本身
        # 被截断在 ±4 —— 不说明的话，「为什么阈值最大只能设 3」和「为什么分数
        # 永远到不了 5」两个疑问会一直存在
        self.lbl_frange = QLabel(
            "打分范围 −4 ~ +4：每个因子先做滚动标准化（只用过去 252 根），"
            "两种口径都映射到同一区间 —— z-score 减均值除标准差后按 ±4 截断，"
            "分位把同一窗口内的排名映射到 ±4（中位 0、最高 +4、最低 −4）。"
            "换口径不用换阈值，但同一个阈值的分位含义不同：z 的 1.0 约是 84 分位，"
            "分位的 1.0 只有 62.5 分位 —— 想把频率拉平，分位取 z 的 2~2.5 倍。"
            "多因子组合时，表格里的「口径」列可以给单个因子单独设（默认「跟」）。"
        )
        self.lbl_frange.setObjectName("Hint")
        self.lbl_frange.setWordWrap(True)
        sf.addWidget(self.lbl_frange)

        self.cb_fsingle = QComboBox()
        self._fill_single_combo()

        # 单因子模式：下拉框 + 反转勾选框同一行。
        # 反转状态不在这个勾选框里单独存，而是回写到下面表格的「反」列 ——
        # 这样单因子和多因子共用一份反转状态，切模式时勾过的不会丢，也不会打架。
        self.box_fsingle = QWidget()
        bfl = QHBoxLayout(self.box_fsingle)
        bfl.setContentsMargins(0, 0, 0, 0)
        bfl.setSpacing(6)
        bfl.addWidget(self.cb_fsingle, 1)
        self.chk_frev = QCheckBox("反转")
        self.chk_frev.setToolTip(
            "勾上 = 这个因子反向使用（等效于把因子取负号）。\n"
            "本来分数高做多的，改成分数高做空；分数低做空的，改成分数低做多。\n\n"
            "与多因子表格里的「反」列是同一份状态。"
        )
        bfl.addWidget(self.chk_frev)
        sf.addWidget(self.box_fsingle)

        # 单因子模式下的周期选择。和「反转」一样：状态存在表格的「周期」列里，
        # 这里只是那一格的镜像，切到多因子不会出现两套周期
        self.cb_fperiod = QComboBox()
        self._fill_period_combo(self.cb_fperiod)
        self.cb_fperiod.setToolTip(
            "在哪个周期上算这个因子。\n\n"
            "「本周期」= 跟策略的周期走（老口径）。选别的周期就是跨周期引用 ——\n"
            "比如周线策略调日线因子：大方向按周线，具体动手看日线有没有走坏。\n\n"
            "单因子模式只取一档；想让同一个因子在几个周期上**各算一份**，\n"
            "切到「多因子组合」，表格里的「周期」列可以勾好几档。\n\n"
            "大周期的 bar 只在**收完之后**才允许被小周期看到，所以不会用到未来数据。"
        )
        self.cb_fperiod.currentIndexChanged.connect(self._on_single_period_changed)
        sf.addWidget(self.cb_fperiod)

        # 多因子选择：六列表 —— 因子 / 周期 / 用 / 反 / 口径 / 权重。
        # 用 QTableWidget 而不是 QListWidget：每个因子需要独立开关
        # （参与合成、反向使用、权重），QListWidget 只有一列勾选框，塞不下。
        # 「权重」列只在「不等权」时露出来 —— 等权模式下摆一列全 1，
        # 只会让人以为调它有用。
        # 「周期」列是**多选**（`PeriodButton`）：一个因子勾几档周期就是几个
        # 因子实例（`mom_60` / `mom_60@1w`），各占一列一起进合成
        #
        # 「口径」列（3.7.4 新增）：逐因子覆盖标准化方法。默认「跟」
        # 表示跟着上面那个全局下拉框走；选「z」或「分」就只对这一个因子生效。
        # 为什么需要：一个组合里常常「仓单要分位、动量要 z」——仓单变化偏度
        # 9.6，滚 z 之后 88% 的样本挤在 ±1 内，默认阈值根本开不出仓；而动量
        # 类接近正态，换分位反而丢掉幅度信息（实测见 reports/factor_norm_ab.md）。
        # 🔴 因子搜索框（2026-12-11 用户）：库里已经两百多个因子，逐个滚着找很费劲。
        # 三处（因子策略的「因子选择」、截面对冲的「截面因子」、规则策略的
        # 「用因子过滤规则信号」）用的是**同一个** `box_fsel`（由 `_lend()` 借到
        # 不同位置），所以这一个框三处都有，不必各加一份。
        self.ed_fsearch = QLineEdit()
        self.ed_fsearch.setPlaceholderText("搜索因子：名字 / 类别，比如「宏观」「动量」「SHIBOR」")
        self.ed_fsearch.setClearButtonEnabled(True)
        self.ed_fsearch.setToolTip(
            "按因子中文名、类别、代号、说明做子串匹配。\n"
            "**不影响已勾选的因子** —— 过滤只是把不匹配的行藏起来，\n"
            "勾选状态、权重、周期、口径都原样保留（`_multi_state` 存的是全表状态，"
            "不是可见行）。\n"
            "清空搜索框就恢复完整列表。"
        )
        self.ed_fsearch.textChanged.connect(lambda _t: self._fill_multi_table())
        sf.addWidget(self.ed_fsearch)

        self.tbl_fmulti = QTableWidget(0, 6)
        self.tbl_fmulti.setObjectName("FactorTable")
        self.tbl_fmulti.setFixedHeight(FACTOR_TABLE_H)
        self.tbl_fmulti.setHorizontalHeaderLabels(
            ["因子", "周期", "用", "反", "口径", "权重"])
        self.tbl_fmulti.verticalHeader().setVisible(False)
        # 行高压紧到 21px：`FACTOR_TABLE_H` = 528 能露 24 行（原来 176 只露 8 行，
        # 而库里已经两百多个因子，勾两三个就得来回滚）。放不下仍然滚动
        self.tbl_fmulti.verticalHeader().setDefaultSectionSize(21)
        self.tbl_fmulti.setShowGrid(False)
        self.tbl_fmulti.setSelectionMode(QAbstractItemView.NoSelection)
        # 只有「权重」列可编辑（那一列的 item 才带 ItemIsEditable）。
        # 其余列保持只读，靠勾选框 / 下拉框交互
        self.tbl_fmulti.setEditTriggers(QAbstractItemView.DoubleClicked
                                        | QAbstractItemView.EditKeyPressed)
        self.tbl_fmulti.setFocusPolicy(Qt.NoFocus)
        hh = self.tbl_fmulti.horizontalHeader()
        hh.setSectionResizeMode(COL_NAME, QHeaderView.Stretch)
        for _c in (COL_PERIOD, COL_USE, COL_REV, COL_METHOD, COL_W):
            hh.setSectionResizeMode(_c, QHeaderView.Fixed)
        hh.setFixedHeight(22)
        # 五列固定宽度，剩下全给「因子」——因子名最长能到 288px（
        # 「时段 · 非活跃时段反转 13:30-14:00」）。
        # 周期列 68（2026-12-09 从 52 加宽）：52 只够放「本+日」，多档时
        # `PeriodButton._label` 退化成「本周…」，看不出是哪一档；侧栏加到
        # 540 之后因子列仍有三百多，让 16px 换一个不截断的周期按钮划算。
        # 「口径」只放 40px：显示的是单字（跟 / z / 分），再宽纯属浪费
        self.tbl_fmulti.setColumnWidth(COL_PERIOD, 68)
        self.tbl_fmulti.setColumnWidth(COL_USE, 24)
        self.tbl_fmulti.setColumnWidth(COL_REV, 24)
        self.tbl_fmulti.setColumnWidth(COL_METHOD, 40)
        self.tbl_fmulti.setColumnWidth(COL_W, 30)
        self.tbl_fmulti.setColumnHidden(COL_W, True)
        self._fill_multi_table()
        sf.addWidget(self.tbl_fmulti)

        # 权重口径（只在「多因子组合」时露出来）
        self.box_fweight = QWidget()
        wl = QVBoxLayout(self.box_fweight)
        wl.setContentsMargins(0, 0, 0, 0)
        wl.setSpacing(6)
        self.cb_fweight = QComboBox()
        for key, label, tip in FACTOR_WEIGHTS:
            self.cb_fweight.addItem(label, key)
            self.cb_fweight.setItemData(self.cb_fweight.count() - 1, tip, Qt.ToolTipRole)
        self.cb_fweight.currentIndexChanged.connect(self._on_fweight_changed)
        wl.addWidget(self.cb_fweight)

        # 滚动 IC 的重算间隔。60 根 ≈ 日线上三个月调一次权重：
        # 再短就是在跟着 IC 的日间噪声抖，换手会飙起来
        self.row_ic_rebal = QWidget()
        irl = QHBoxLayout(self.row_ic_rebal)
        irl.setContentsMargins(0, 0, 0, 0)
        irl.setSpacing(6)
        lbl = QLabel("IC 重算间隔")
        lbl.setObjectName("Hint")
        irl.addWidget(lbl, 1)
        self.sp_ic_rebal = QSpinBox()
        # 上限 2000：与 `window` 同理，IC 重算间隔也跟着「天数 × 每日根数」走
        # （30m 上 60 天 × 19 根 = 1140）。原来卡 500，库里 119/737 条超限，
        # 载入再保存就会被静默改小。
        self.sp_ic_rebal.setRange(10, 2000)
        self.sp_ic_rebal.setSingleStep(10)
        self.sp_ic_rebal.setValue(60)
        self.sp_ic_rebal.setSuffix(" 根")
        self.sp_ic_rebal.setToolTip(
            "每多少根重新算一次各因子的 |IC| 权重，中间沿用上一次的值。\n"
            "IC 的日间噪声很大，逐根跟着抖只会把换手率顶起来。"
        )
        self.sp_ic_rebal.valueChanged.connect(lambda _v: self._schedule())
        irl.addWidget(self.sp_ic_rebal)
        wl.addWidget(self.row_ic_rebal)
        sf.addWidget(self.box_fweight)

        sel_row = QWidget()
        srl = QHBoxLayout(sel_row)
        srl.setContentsMargins(0, 0, 0, 0)
        srl.setSpacing(6)
        self.btn_fall = QPushButton("全选")
        self.btn_fall.setObjectName("Ghost")
        self.btn_fall.setFixedHeight(24)
        self.btn_fnone = QPushButton("清空")
        self.btn_fnone.setObjectName("Ghost")
        self.btn_fnone.setFixedHeight(24)
        srl.addWidget(self.btn_fall)
        srl.addWidget(self.btn_fnone)
        srl.addStretch(1)
        self.box_fbtns = sel_row
        sf.addWidget(sel_row)

        self.lbl_fmodel = self._section("模型")
        sf.addWidget(self.lbl_fmodel)
        self.cb_fmodel = QComboBox()
        # 缺依赖的模型不列出来，但要在下拉框上留一句提示 ——
        # 否则「XGBoost 不见了」和「本来就没有 XGBoost」在界面上长得一模一样。
        _why: dict = {}
        for k in mlmodels.available(why=_why):
            self.cb_fmodel.addItem(mlmodels.MODELS[k]["label"], k)
            self.cb_fmodel.setItemData(
                self.cb_fmodel.count() - 1, mlmodels.MODELS[k]["desc"], Qt.ToolTipRole
            )
        if _why:
            self.cb_fmodel.setToolTip(
                "以下模型在本机不可用（依赖缺失）：\n"
                + "\n".join(
                    f"· {mlmodels.MODELS[k]['label']}：{msg}" for k, msg in _why.items()
                )
            )
        sf.addWidget(self.cb_fmodel)

        # 多品种合并训练：默认**关**。合训学的是「这个池子的共同形态」，单品种
        # 的个性会被稀释，换池子就得重训 —— 它是「换一批品种还灵不灵」这个问题
        # 的另一种问法，不是更准的问法
        self.chk_ml_pool = QCheckBox("多品种合并训练（所有品种的样本一起学）")
        self.chk_ml_pool.setToolTip(
            "只在「多品种回测 + 因子策略 + 机器学习」时生效。\n\n"
            "不勾（默认）：每个品种各训一个模型，各自学各自的形态。\n"
            "勾上：把 N 个品种的样本堆成一张长表训一个模型，再各自交易。\n\n"
            "合训的代价：学出来的是「这个池子的平均形态」，单品种的个性被稀释，\n"
            "换一批品种就得重训。好处是样本量变 N 倍，稀疏采样时尤其明显 ——\n"
            "一个品种几十个触发点不够训，N 个品种凑起来就够了。\n"
            "标签会按各品种自己的波动率折算（涨一个标准差在所有品种上是同一件事），\n"
            "否则铁矿 2% 的日波动会把玉米 0.5% 的信号完全淹没。"
        )
        sf.addWidget(self.chk_ml_pool)

        # ---- 因子参数。**单独做成一个 QWidget**，不摊在 `box_fsel` 里：
        # 截面策略要把这一整块借到「第二步 策略落地」那一栏（截面对冲的右栏本来
        # 是空的，而「窗口 / 预测期数 / 标准化口径」这类参数属于「怎么把分数变成
        # 仓位」，不是「选哪些品种」）。做成布局就搬不动了 —— QWidget 才能
        # `_lend()`。用户 2026-11-23 明确要求，见 `_sync_family_panels`。
        self.box_fparams = QWidget()
        fp = QVBoxLayout(self.box_fparams)
        fp.setContentsMargins(0, 0, 0, 0)
        fp.setSpacing(8)

        self.lbl_fparam = self._section("因子参数")
        fp.addWidget(self.lbl_fparam)

        # 标准化口径。两种都落在 ±4，所以阈值在两者之间可以照抄 ——
        # 但**同一个阈值的含义不一样**：z 的 1.0 是 84 分位，分位的 1.0 是
        # 62.5 分位。想等价比较，分位的阈值要乘 2.5 左右（工具提示里写了）
        #
        # 3.7.4 起它是**默认口径**：多因子表格里可以逐因子覆盖（「口径」列）。
        self.cb_fmethod = QComboBox()
        self.cb_fmethod.addItem("z-score（±4 截断）", "z")
        self.cb_fmethod.addItem("分位（±4 映射）", "rank")
        self.cb_fmethod.setToolTip(
            "**默认**标准化口径。多因子组合里可以在表格的「口径」列逐因子覆盖。\n\n"
            "z-score：减去过去 252 根的均值、除以标准差，再按 ±4 截断。\n"
            "分位：同一窗口内的排名映射到 ±4（中位 0，最高 +4，最低 −4）。\n"
            "分位对极端值免疫 —— 一个 10σ 的毛刺和 3σ 排同一档；代价是丢掉幅度，\n"
            "涨 2% 和涨 20% 的分数可能一样。\n\n"
            "注意阈值不等价：z 的 1.0 约等于 84 分位，分位的 1.0 只有 62.5 分位。\n"
            "想把交易频率拉平，分位这边的阈值取 z 的 2~2.5 倍\n"
            "（实测 z 0.6 / 1.0 / 1.5 对应分位 1.54 / 2.31 / 2.97）。\n\n"
            "逐因子怎么选（22 品种 × 5 周期实测）：仓单变化、仓单水平、主力持仓这类\n"
            "右偏重的走分位（默认阈值下的通过率 41% → 90%）；动量、波动这类接近\n"
            "正态的保持 z。已经内置分位的因子（如「仓单分位 3 年」）二次标准化\n"
            "优先 z —— 再套一层分位等于「秩的秩」，把细粒度排序压掉了。"
        )
        # 之前**没连信号**：改了口径不会重算，图上还是旧的，只能手动点回测。
        # 换口径等于换了一条策略（阈值含义都不同），不重算等于让界面说谎。
        self.cb_fmethod.currentIndexChanged.connect(self._on_global_method_changed)
        fp.addWidget(self.cb_fmethod)

        # 方向口径。这一项之前只在 FactorConfig 里存在、界面没暴露，导致「反转」
        # 是相对「自动定向」的 —— 而自动定向取 sign(扩张 IC)，每个品种不一样、
        # 同一品种还会中途翻。于是同一个「反转」勾选框在 ZN 上≈高分做空、
        # 在 C 上≈高分做多，看起来像 bug。选了固定方向，反转就是绝对的、跨品种可比的。
        self.cb_forient = QComboBox()
        for label, key, tip in FACTOR_ORIENTS:
            self.cb_forient.addItem(label, key)
            self.cb_forient.setItemData(self.cb_forient.count() - 1, tip, Qt.ToolTipRole)
        fp.addWidget(self.cb_forient)

        self.fparam_box = QVBoxLayout()
        self.fparam_box.setContentsMargins(0, 0, 0, 0)
        self.fparam_box.setSpacing(8)
        fp.addLayout(self.fparam_box)
        # 🔴 必须挂在 `cl` 上、和 `box_fsel` 做**兄弟**，不能 `sf.addWidget`：
        # `sf` 是 `box_fsel` 自己的布局，挂进去就成了它的子控件，`_lend(box_fsel)`
        # 时整块跟着走（搬不到第二步），而且它不在 `_panel_slots` 里 —— 截面对冲
        # 一切就直接 KeyError，把后面的 `_sync_cross_controls` / `_sync_factor_panel`
        # 全跳过（表现为「切了策略类型参数区不刷新」）。2026-11-23 实测。
        cl.addWidget(self.box_fsel)
        cl.addWidget(self.box_fparams)

        # ---------------------------------------------- 出场规则（因子策略专用）
        #
        # 四种口径、每种 2~6 个参数，平铺在侧边栏比整个因子参数区还长。
        # 做成一个按钮 + 一行摘要：平时只占两行，要看的时候一次看全。
        self.box_fexit = QWidget()
        ex = QVBoxLayout(self.box_fexit)
        ex.setContentsMargins(0, 0, 0, 0)
        ex.setSpacing(6)
        ex.addWidget(self._section("出场规则"))
        self.btn_fexit = QPushButton("出场规则…")
        self.btn_fexit.setObjectName("Ghost")
        self.btn_fexit.setFixedHeight(26)
        self.btn_fexit.clicked.connect(self._on_exit_rules)
        ex.addWidget(self.btn_fexit)
        self.lbl_fexit = QLabel("")
        self.lbl_fexit.setObjectName("Hint")
        self.lbl_fexit.setWordWrap(True)
        ex.addWidget(self.lbl_fexit)
        cl.addWidget(self.box_fexit)
        self._sync_exit_summary()

        cl.addWidget(self._section("回测区间"))
        # 和策略交易「设置参数」用同一个控件：年份档 + 精确起止日。
        # 以前两处各写一个下拉，档位顺序还不一样（研究页 0=近1年、组合页
        # 0=全部历史），同一份配置在两边切出不同区间却看不出差别。
        self.cb_range = RangePicker()
        cl.addWidget(self.cb_range)

        # 交易成本。只对国内期货有效：美股没有「交易所手续费」和「最小变动
        # 价位」这两回事，一直按 5bp + 5bp 算，选项对它没意义。
        self.lbl_cost = self._section("交易成本")
        cl.addWidget(self.lbl_cost)
        self.cb_cost = QComboBox()
        for key, p in costs.load()["profiles"].items():
            self.cb_cost.addItem(p["label"], key)
            self.cb_cost.setItemData(
                self.cb_cost.count() - 1, costs.short_text(p), Qt.ToolTipRole,
            )
        i = self.cb_cost.findData(costs.current())
        self.cb_cost.setCurrentIndex(max(i, 0))
        self.cb_cost.setToolTip(
            "国内期货的成本口径：交易所手续费 × 倍数 + 滑点。\n"
            "滑点有两种口径：按跳（× 最小变动价位）或按 ‱（× 价格，不看 tick）。\n"
            "乐观 / 中性 / 压力 / 按 bp 四档在「数据管理」页里可以改，品种的手续费和 "
            "tick 也在那里维护。"
        )
        cl.addWidget(self.cb_cost)
        self.lbl_cost_hint = QLabel("")
        self.lbl_cost_hint.setObjectName("Hint")
        self.lbl_cost_hint.setWordWrap(True)
        cl.addWidget(self.lbl_cost_hint)

        # 仓位口径。和「策略交易和组合」页编辑框里的那一组是同一套字段，
        # 存进同一份 StrategyConfig —— 研究页调出来的手数，保存之后实盘和
        # 组合回放必须照着走，否则「研究页赚 30%、实盘亏 5%」会反复上演。
        cl.addWidget(self._section("仓位"))
        self.cb_size = QComboBox()
        for label, key, tip in SIZE_MODES:
            self.cb_size.addItem(label, key)
            self.cb_size.setItemData(self.cb_size.count() - 1, tip, Qt.ToolTipRole)
        cl.addWidget(self.cb_size)

        # 本金：这条策略的账户规模。资金曲线从它起步，下面两个百分比都按它算。
        # 放在口径选择器**上面**，因为它和选哪种口径无关 —— 换成固定手数时
        # 本金照样决定净值曲线的起点。
        self.sp_principal = QDoubleSpinBox()
        self.sp_principal.setRange(10_000, 1_000_000_000)
        self.sp_principal.setSingleStep(500_000)
        self.sp_principal.setDecimals(0)
        self.sp_principal.setPrefix("本金 ")
        self.sp_principal.setSuffix(" 元")
        self.sp_principal.setValue(1_000_000)
        self.sp_principal.setToolTip(
            "这条策略的账户规模，默认 100 万。\n"
            "资金曲线从它起步；「按资金分配」「按止损金额」都按它的百分比折算，"
            "改了本金手数跟着变。"
        )
        cl.addWidget(self.sp_principal)

        self.sp_capital = QDoubleSpinBox()
        self.sp_capital.setRange(0.1, 500.0)
        self.sp_capital.setSingleStep(5.0)
        self.sp_capital.setDecimals(1)
        self.sp_capital.setPrefix("资金 ")
        self.sp_capital.setSuffix(" %")
        self.sp_capital.setValue(30.0)
        self.sp_capital.setToolTip(
            "拿本金的百分之多少去开仓，默认 30%。\n"
            "手数 = 本金 × 比例 ÷ 每手保证金（价格 × 乘数 × 保证金比例）。"
        )
        cl.addWidget(self.sp_capital)

        self.sp_risk = QDoubleSpinBox()
        self.sp_risk.setRange(0.01, 100.0)
        self.sp_risk.setSingleStep(0.5)
        self.sp_risk.setDecimals(2)
        self.sp_risk.setPrefix("止损 ")
        self.sp_risk.setSuffix(" %")
        self.sp_risk.setValue(1.0)
        self.sp_risk.setToolTip(
            "每笔最多亏本金的百分之多少，默认 1%。\n"
            "手数 = 本金 × 比例 ÷（止损倍数 × ATR × 合约乘数）。"
        )
        cl.addWidget(self.sp_risk)

        self.sp_atr = QSpinBox()
        self.sp_atr.setRange(2, 200)
        self.sp_atr.setPrefix("ATR ")
        self.sp_atr.setSuffix(" 根")
        self.sp_atr.setValue(14)
        cl.addWidget(self.sp_atr)

        self.sp_stop = QDoubleSpinBox()
        self.sp_stop.setRange(0.5, 50.0)
        self.sp_stop.setSingleStep(0.5)
        self.sp_stop.setDecimals(1)
        self.sp_stop.setPrefix("× ")
        self.sp_stop.setSuffix(" 倍")
        self.sp_stop.setValue(5.0)
        self.sp_stop.setToolTip("止损距离 = 倍数 × ATR。手数按「止损金额 ÷ 每手止损金额」反推。")
        cl.addWidget(self.sp_stop)

        self.sp_vol = QSpinBox()
        self.sp_vol.setRange(1, 1000)
        self.sp_vol.setPrefix("固定 ")
        self.sp_vol.setSuffix(" 手")
        self.sp_vol.setValue(1)
        cl.addWidget(self.sp_vol)
        self._sync_size()
        self._apply_sizing(self.cfg)      # 控件建好了，把默认口径灌进配置
        self._sync_cost_controls()        # 成本提示要按品种刷新

        self.chk_ma = QComboBox()
        cl.addWidget(self._section("K线叠加"))
        self.chk_ma.addItem("显示策略指标线", True)
        self.chk_ma.addItem("仅 K 线", False)
        cl.addWidget(self.chk_ma)

        cl.addWidget(self._section("交易方向"))
        self.chk_short = QCheckBox("允许做空（多空双向）")
        self.chk_short.setChecked(bool(MARKETS[self.market]["allow_short"]))
        self.chk_short.setToolTip(
            "勾选后策略会同时做多和做空（signal 取 -1/0/1）；\n"
            "不勾选则把空头信号裁掉，只做多。期货默认勾选。"
        )
        cl.addWidget(self.chk_short)

        # 「禁止做多」是「允许做空」的另一半。两个都不勾 = 只做多，两个都勾 =
        # 一笔不做 —— 那种组合没有意义，所以勾一个就把另一个的状态顶掉（见
        # `_sync_dir_flags`），不留一个「策略永远空仓」的入口
        self.chk_no_long = QCheckBox("禁止做多（只做空）")
        self.chk_no_long.setChecked(False)
        self.chk_no_long.setToolTip(
            "勾选后只保留空头信号（signal 取 -1/0），多头信号一律不做。\n"
            "和「允许做空」互斥：要做空必须先允许做空。默认不勾。"
        )
        cl.addWidget(self.chk_no_long)

        # ---------------------------------------------- 策略配置（保存 / 入库）
        cl.addWidget(self._section("策略配置"))
        self.ed_cfg_name = QLineEdit()
        self.ed_cfg_name.setPlaceholderText("给这套配置起个名字（可留空）")
        self.ed_cfg_name.setToolTip(
            "留空时用「品种 · 策略」自动命名，列表里也能改。"
        )
        cl.addWidget(self.ed_cfg_name)

        cfg_row = QWidget()
        crl = QHBoxLayout(cfg_row)
        crl.setContentsMargins(0, 0, 0, 0)
        crl.setSpacing(6)
        self.btn_save_cfg = QPushButton("保存配置")
        self.btn_save_cfg.setObjectName("Ghost")
        self.btn_save_cfg.setToolTip(
            "保存当前这套配置：下次打开程序自动恢复。\n"
            "勾了下面那一项时，同时作为一项加进「策略交易和组合」。"
        )
        self.btn_load_lib = QPushButton("加载策略")
        self.btn_load_lib.setObjectName("Ghost")
        self.btn_load_lib.setToolTip(
            "从策略库挑一条模板，把它的品种、周期、策略和参数灌回左边。\n"
            "只是灌界面，不保存 —— 想让它下次自动恢复还得点「保存配置」。"
        )
        self.btn_save_lib = QPushButton("存入策略库")
        self.btn_save_lib.setObjectName("Ghost")
        self.btn_save_lib.setToolTip(
            "作为模板存进策略库，之后在「策略交易和组合」里可以反复取用。"
        )
        crl.addWidget(self.btn_load_lib)
        crl.addWidget(self.btn_save_cfg)
        crl.addWidget(self.btn_save_lib)
        cl.addWidget(cfg_row)

        self.chk_to_portfolio = QCheckBox("同时加入策略交易列表")
        self.chk_to_portfolio.setToolTip(
            "勾上后，保存配置 / 存入策略库时会同时把这份配置加进\n"
            "「策略交易和组合」的策略列表，可以直接启动自动交易。"
        )
        cl.addWidget(self.chk_to_portfolio)

        lay.addWidget(card)

        # 放进滚动容器：小屏（如 1536x864）下控件不会被挤压重叠
        scroll = QScrollArea()
        scroll.setObjectName("SideScroll")
        scroll.setWidget(content)
        scroll.setWidgetResizable(True)
        scroll.setFixedWidth(SIDE_W)
        # 横向滚动条**按需**出现，不是永远关掉。关掉的话，某个控件的最小宽度
        # 一旦超过侧边栏（换了系统字号 / 高 DPI / 以后又加了新控件），超出去的部分
        # 不是变窄，是直接看不见 —— 用户只能猜右边还有什么。宁可偶尔出现一条
        # 滚动条，也别让控件凭空消失
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        scroll.setFrameShape(QFrame.NoFrame)

        # 状态和「策略回测」**钉在底部**，不跟着侧边栏滚：手动模式下这个按钮是
        # 唯一的触发入口，滚到看不见就等于没有
        wrap = QWidget()
        wl = QVBoxLayout(wrap)
        wl.setContentsMargins(0, 0, 0, 0)
        wl.setSpacing(8)
        wl.addWidget(scroll, 1)

        self.btn_run = QPushButton("策略回测")
        self.btn_run.setToolTip(
            "按左边这套参数跑一遍，结果画到右边。\n"
            "勾了下面「改参数自动回测」时不用点它，改参数就会自己重算。"
        )
        self.btn_run.setMinimumHeight(34)
        self.btn_run.clicked.connect(self._run_from_button)
        wl.addWidget(self.btn_run)

        # 只在多品种后台回测跑着的时候露出来。十几分钟的任务没有中止手段，
        # 用户只能杀进程 —— 这个按钮就是为那一步准备的
        self.btn_stop = QPushButton("停止回测")
        self.btn_stop.setToolTip(
            "多品种回测正在后台跑：点这里叫停。\n"
            "已经跑完的品种不画，省得半套结果看着像整套。"
        )
        self.btn_stop.setMinimumHeight(28)
        self.btn_stop.clicked.connect(self._stop_backtest)
        self.btn_stop.setVisible(False)
        wl.addWidget(self.btn_stop)

        self.chk_auto = QCheckBox("改参数自动回测")
        # 出厂不勾。勾上要先过一道提示（`_on_auto_run_toggled`）——
        # 用户得先知道「勾了之后每动一次界面都会重跑」再决定
        self.chk_auto.setChecked(bool(getattr(self, "_auto_pref", False)))
        self.chk_auto.setToolTip(
            "勾上：改参数 / 换品种立刻重算。单品种一次几秒，研究起来很顺手。\n"
            "不勾：只改界面，点上面的「策略回测」才算。\n"
            "多品种一律手动 —— 一次要跑 N 个品种，自动重算只会让你等更久。"
        )
        self.chk_auto.toggled.connect(self._on_auto_run_toggled)
        wl.addWidget(self.chk_auto)

        self.lbl_status = QLabel("就绪")
        self.lbl_status.setObjectName("Hint")
        self.lbl_status.setWordWrap(True)
        wl.addWidget(self.lbl_status)

        # 截面模式下这四块面板要「借」进弹窗（见 `_lend`）。QWidget 只能有一个
        # 父，搬过去就得从侧边栏布局里摘掉，所以先把原位记下来 —— 还回来时插回
        # 原处，不然来回切几次策略类型，侧边栏的顺序会乱
        self._panel_slots = {
            w: (cl, cl.indexOf(w))
            for w in (self.box_factor, self.box_fsel, self.box_fparams,
                      self.box_rule, self.box_filter)
        }

        wrap.setFixedWidth(SIDE_W)
        return wrap

    def _section(self, text: str) -> QLabel:
        lbl = QLabel(text)
        lbl.setObjectName("SectionTitle")
        return lbl

    # ------------------------------------------------------ 截面策略的两步面板
    def _build_cross_panels(self):
        """造截面策略的两步面板：第一步「截面选品种」、第二步「策略落地」。

        控件全部挂在这个类上（`self.sp_cross_pct` / `self.cb_timing` 等），弹窗
        只是个摆放容器 —— 参数收集、保存配置、自检都不用知道它们现在在哪个窗口
        里。所以这里**不新建参数控件**，只是把原来那一串竖排搬到两个竖列里。
        """
        # ------------------------------------------------ 第一步：截面选品种
        step1 = QWidget()
        p1 = QVBoxLayout(step1)
        p1.setContentsMargins(0, 0, 0, 0)
        p1.setSpacing(8)

        p1.addWidget(self._section("截面模式"))
        self.cb_cross_mode = QComboBox()
        for key, label, tip in CROSS_MODES:
            self.cb_cross_mode.addItem(label, key)
            self.cb_cross_mode.setItemData(
                self.cb_cross_mode.count() - 1, tip, Qt.ToolTipRole)
        p1.addWidget(self.cb_cross_mode)

        # 第一步用哪个周期的因子。默认跟随策略周期；5 分钟策略想按「日线成交额」
        # 选品种时切到日线 —— 流动性是几天的量级，用 5 分钟成交额排名只会被当天
        # 的消息面带着走
        p1.addWidget(self._section("第一步因子周期"))
        self.cb_step1_period = QComboBox()
        self.cb_step1_period.addItem("跟随策略周期", "")
        for _p in GUI_PERIODS:
            self.cb_step1_period.addItem(PERIOD_LABEL.get(_p, _p), _p)
        self.cb_step1_period.setToolTip(
            "第一步（筛品种池）用的因子，按哪个周期的行情算。\n\n"
            "跟随策略周期（默认）：5 分钟策略就用 5 分钟因子。\n"
            "选别的周期：比如策略跑 5 分钟、第一步用日线的「成交额 20」筛池 ——\n"
            "流动性是几天的量级，用 5 分钟成交额排名会被当天消息面带偏。\n\n"
            "跨周期时只用**已经收完**的那一根：日线那根要到收盘才知道，所以当天\n"
            "所有 bar 用的都是前一交易日的值（不会把收盘结果提前灌进上午的 bar）。\n\n"
            "和第二步的因子周期**各自独立**（右边那个管排名 / 分强弱）；\n"
            "选中品种之后的时序腿仍然按策略周期跑。"
        )
        p1.addWidget(self.cb_step1_period)

        # 截面因子（模式下拉 + 因子表 + 等权 / 全选清空）本来在侧边栏里，切到
        # 截面策略时由 `_sync_family_panels` 借进这个空槽 —— 见 `_lend()`。
        # 🔴 2026-11-23 起这块归**第二步**：它决定的是「怎么选多空、怎么合成
        # 强度」，不是「筛哪些品种」。左边第一步只留筛池那几项，槽位在下面 `p2`。
        self.cross_factor_host = QWidget()
        hf = QVBoxLayout(self.cross_factor_host)
        hf.setContentsMargins(0, 0, 0, 0)
        hf.setSpacing(8)

        # ---- 筛品种池
        self.grp_pool = QWidget()
        gp = QVBoxLayout(self.grp_pool)
        gp.setContentsMargins(0, 0, 0, 0)
        gp.setSpacing(8)
        gp.addWidget(self._section("先筛品种池（可选）"))
        self.chk_pool = QCheckBox("先按一个简单因子筛池，第二步只在池内排序")
        self.chk_pool.setToolTip(
            "两步走：第一步用「能不能交易」的因子（金额、持仓）筛池，\n"
            "第二步用「谁强谁弱」的因子（动量、基差）排序。\n\n"
            "混在一张分数里的话，金额大的品种会因为金额因子 z 值高被排到前面，\n"
            "但它涨不涨是另一回事 —— 流动性把权重带偏了。"
        )
        gp.addWidget(self.chk_pool)
        self.row_pool = QWidget()
        rp = QHBoxLayout(self.row_pool)
        rp.setContentsMargins(0, 0, 0, 0)
        rp.setSpacing(6)
        self.cb_pool_factor = QComboBox()
        self.cb_pool_factor.setToolTip(
            "筛池因子。默认「成交额 20（对数）」—— 流动性差的品种信号噪声大、\n"
            "滑点高，留在池里只会稀释排名。"
        )
        self._fill_factor_combo(self.cb_pool_factor, "log_amount_20")
        self.sp_pool_pct = QDoubleSpinBox()
        self.sp_pool_pct.setRange(10.0, 100.0)
        self.sp_pool_pct.setDecimals(0)
        self.sp_pool_pct.setSingleStep(5.0)
        self.sp_pool_pct.setValue(70.0)
        self.sp_pool_pct.setPrefix("保留 ")
        self.sp_pool_pct.setSuffix(" %")
        self.sp_pool_pct.setToolTip(
            "池里留下分数最高的百分之几。70% 表示 10 个品种留 7 个。\n"
            "留太少的话第二步的腿数会跟着少（腿数按池内品种数算）。"
        )
        rp.addWidget(self.cb_pool_factor, 1)
        rp.addWidget(self.sp_pool_pct)
        gp.addWidget(self.row_pool)

        # ---- 筛品种频率（2026-11-23 用户要求，单位：交易日 / 月）
        #
        # 池子是按「第一步因子」的横截面分位判的，那个分位一天才动一次（金额 20
        # 这种因子更是慢变量）。每根 bar 重排一次不只是白算：盘中的抖动会让池子
        # 边界上的品种进进出出，换手凭空变高，而池子本身根本没变。
        # 间隔内**沿用上一次的池**（回测里就是把那一段的判定 ffill 下去）。
        self.row_pool_reb = QWidget()
        rpp = QHBoxLayout(self.row_pool_reb)
        rpp.setContentsMargins(0, 0, 0, 0)
        rpp.setSpacing(6)
        self.sp_pool_reb = QSpinBox()
        self.sp_pool_reb.setRange(1, 240)
        self.sp_pool_reb.setValue(1)
        self.sp_pool_reb.setPrefix("每 ")
        self.sp_pool_reb.setToolTip(
            "多久重排一次品种池。\n\n"
            "1 个交易日 = 每天开盘按筛池因子重排一次（默认，和大多数人手工筛池的\n"
            "节奏一致）；3 个月 = 一个季度调一次池，换手最低。\n\n"
            "两次重排之间**沿用上一次的池** —— 池外的品种这一段不参与排名，\n"
            "池内的照常比强弱。"
        )
        self.cb_pool_reb_unit = QComboBox()
        self.cb_pool_reb_unit.addItem("交易日", "day")
        self.cb_pool_reb_unit.addItem("个月", "month")
        self.cb_pool_reb_unit.setToolTip(
            "筛池的频率单位。只有「交易日 / 个月」两种 —— 按根筛没有意义：\n"
            "筛池因子本身是按天算的，同一根日线里换几次都是同一组数。"
        )
        rpp.addWidget(self.sp_pool_reb, 1)
        rpp.addWidget(self.cb_pool_reb_unit)
        gp.addWidget(self.row_pool_reb)
        self.lbl_pool_reb = QLabel()
        self.lbl_pool_reb.setObjectName("Hint")
        self.lbl_pool_reb.setWordWrap(True)
        gp.addWidget(self.lbl_pool_reb)
        p1.addWidget(self.grp_pool)

        # 调仓频率 / 机器学习标签原来在左边，2026-11-23 挪到第二步 —— 它们
        # 管的是「怎么下单」（多久换一次、预测什么），和筛哪些品种无关。
        # 创建代码在第二步那一段里，见 `_build_cross_panels` 的 p2 部分。

        # ------------------------------------------------ 第二步：策略落地
        step2 = QWidget()
        p2 = QVBoxLayout(step2)
        p2.setContentsMargins(0, 0, 0, 0)
        p2.setSpacing(8)

        # ---- 时序腿：只有「截面选品种 + 时序交易」才有
        self.grp_timing = QWidget()
        gt = QVBoxLayout(self.grp_timing)
        gt.setContentsMargins(0, 0, 0, 0)
        gt.setSpacing(8)
        self.lbl_cross_timing = self._section("时序策略")
        gt.addWidget(self.lbl_cross_timing)
        self.cb_timing = QComboBox()
        for key, label, tip in TIMING_FAMILIES:
            self.cb_timing.addItem(label, key)
            self.cb_timing.setItemData(
                self.cb_timing.count() - 1, tip, Qt.ToolTipRole)
        gt.addWidget(self.cb_timing)

        # 时序腿的因子用**独立**的下拉：截面因子那边可能已经占了单因子下拉，
        # 共用一个的话「截面用动量、时序用反转」这种配置根本表达不出来
        self.lbl_tfactor = QLabel("时序因子")
        self.lbl_tfactor.setObjectName("SectionTitle")
        gt.addWidget(self.lbl_tfactor)
        self.cb_tfactor = QComboBox()
        self.cb_tfactor.setToolTip("这条时序腿用哪个因子决定开平（分数过阈值进出场）")
        self._fill_tfactor_combo()
        gt.addWidget(self.cb_tfactor)

        # 时序腿选了「规则策略」时，规则面板（box_rule）借到这个槽里；
        # 选「因子策略」则只用一个时序因子下拉，不需要额外参数
        self.cross_timing_host = QWidget()
        ht = QVBoxLayout(self.cross_timing_host)
        ht.setContentsMargins(0, 0, 0, 0)
        ht.setSpacing(8)
        gt.addWidget(self.cross_timing_host)
        p2.addWidget(self.grp_timing)

        # ---- 第二步因子周期
        #
        # 和第一步那个**各管各的**（用户 2026-11-23：「第一步和第二步都需要有
        # 自己独立的因子周期」）：第一步拿日线成交额筛流动性，第二步照样可以拿
        # 1 小时动量排强弱。以前只有一个口子，为了「用日线筛池」不得不把
        # 「谁强谁弱」也换成日线 —— 等于顺手换了一条策略。
        p2.addWidget(self._section("第二步因子周期"))
        self.cb_step2_period = QComboBox()
        self.cb_step2_period.addItem("跟随策略周期", "")
        for _p in GUI_PERIODS:
            self.cb_step2_period.addItem(PERIOD_LABEL.get(_p, _p), _p)
        self.cb_step2_period.setToolTip(
            "第二步（截面因子排名 / 分强弱）按哪个周期的行情算。\n\n"
            "跟随策略周期（默认）：5 分钟策略就用 5 分钟因子排名。\n"
            "选别的周期：5 分钟策略可以拿 1 小时动量排强弱 —— 日内动量在\n"
            "5 分钟上太吵，排名一天换好几遍，换手全花在手续费上。\n\n"
            "和第一步**互不影响**：第一步用日线筛池、第二步用 1 小时排名，可以。\n"
            "跨周期时只用**已经收完**的那一根，不会把还没收盘的结果提前用上。\n"
            "「选中哪个品种之后怎么交易」仍然是策略周期 —— 这一项只管排名。"
        )
        p2.addWidget(self.cb_step2_period)

        # ---- 因子模式 + 截面因子表（从第一步挪过来）
        #
        # 「多因子组合 / 打分范围 / 用哪几个因子 / 等权 / 全选清空」全是**选多空**
        # 的事：它们决定谁强谁弱、强度怎么合成（乘以名义额才是钱）。第一步只
        # 负责「哪些品种有资格进场」，那是筛池那几项的事。用户 2026-11-23 明说
        # 「左边的选项都是用于第一步筛选品种的，第二步截面选多空的内容放在右边」。
        p2.addWidget(self.cross_factor_host)

        # ---- 因子参数（从第一步「借」过来的那一块，见 `_sync_family_panels`）
        #
        # 为什么放第二步：截面策略的「窗口 / 预测期数 / 标准化口径」不是「选哪些
        # 品种」，而是「怎么把分数变成仓位」—— 和腿数、资金分配是一组。左边第一
        # 步已经有「截面因子」和「先筛品种池」两处选品种的设置，再堆一套参数只会
        # 让人以为它也管排名。用户 2026-11-23 指的就是这个。
        self.cross_fparam_host = QWidget()
        hfp = QVBoxLayout(self.cross_fparam_host)
        hfp.setContentsMargins(0, 0, 0, 0)
        hfp.setSpacing(8)
        p2.addWidget(self.cross_fparam_host)

        # ---- 机器学习标签口径（只在因子模式=机器学习时显示）
        self.lbl_label = QLabel("机器学习标签")
        self.lbl_label.setObjectName("SectionTitle")
        p2.addWidget(self.lbl_label)
        self.cb_label = QComboBox()
        for key, label, tip in CROSS_LABELS:
            self.cb_label.addItem(label, key)
            self.cb_label.setItemData(
                self.cb_label.count() - 1, tip, Qt.ToolTipRole)
        p2.addWidget(self.cb_label)

        # ---- 调仓频率（2026-11-23 从第一步挪到第二步）
        #
        # 「每 N 根」和「每 N 天/月」是两种口径，摆在一起比藏在两处好：
        # 截面对冲按根给（多空同时换，换手天然低），选品种按天/月给（一次换
        # 整篮子，5 分钟周期上按根给等于每半小时重下一遍，成本能把收益吃光）
        p2.addWidget(self._section("调仓"))
        row_reb = QWidget()
        rb = QHBoxLayout(row_reb)
        rb.setContentsMargins(0, 0, 0, 0)
        rb.setSpacing(6)
        self.sp_cross_reb = QSpinBox()
        self.sp_cross_reb.setRange(1, 2000)
        self.sp_cross_reb.setValue(5)
        self.sp_cross_reb.setPrefix("每 ")
        self.cb_cross_reb_unit = QComboBox()
        self.cb_cross_reb_unit.addItem("根", "bar")
        self.cb_cross_reb_unit.addItem("交易日", "day")
        self.cb_cross_reb_unit.addItem("个月", "month")
        rb.addWidget(self.sp_cross_reb, 1)
        rb.addWidget(self.cb_cross_reb_unit)
        # 日线截面的固定调仓时刻。留空 = 按篮子自动（全夜盘 21:05 /
        # 含无夜盘商品 09:05 / 含金融期货 09:35），回测按这根 5m 取成交价
        self.ed_cross_time = QLineEdit()
        self.ed_cross_time.setPlaceholderText("自动时刻")
        self.ed_cross_time.setMaxLength(5)
        self.ed_cross_time.setToolTip(
            "日线截面每天固定调仓时刻 HH:MM，留空按品种自动：\n"
            "全夜盘 21:05；含无夜盘商品 09:05；含金融期货 09:35。\n"
            "回测也用该时刻的 5m 价格成交。")
        rb.addWidget(self.ed_cross_time)
        p2.addWidget(row_reb)
        self.lbl_cross_reb = QLabel()
        self.lbl_cross_reb.setObjectName("Hint")
        self.lbl_cross_reb.setWordWrap(True)
        p2.addWidget(self.lbl_cross_reb)

        # ---- 多空腿数：**只有截面对冲要**。
        #
        # 选品种模式下池内品种全进时序腿，方向由时序信号逐品种给，「多最强的
        # X%、空最弱的 Y%」根本不适用 —— 摆在那里只会让人以为它还在起作用
        self.grp_legs = QWidget()
        gleg = QVBoxLayout(self.grp_legs)
        gleg.setContentsMargins(0, 0, 0, 0)
        gleg.setSpacing(8)
        gleg.addWidget(self._section("多空腿数"))
        # 多空各选百分之几。早先是一个「选最强的 X%」同时管两头 —— 对称写法
        # 常见，但「多最强的 10%、空最弱的 20%」也讲得通（下跌时弱者更弱），
        # 而且用户看不出来空头到底选了多少
        self.sp_cross_pct = QDoubleSpinBox()
        self.sp_cross_pct.setRange(1.0, 50.0)
        self.sp_cross_pct.setDecimals(1)
        self.sp_cross_pct.setSingleStep(1.0)
        self.sp_cross_pct.setValue(10.0)
        self.sp_cross_pct.setPrefix("多最强的 ")
        self.sp_cross_pct.setSuffix(" %")
        self.sp_cross_pct.setToolTip(
            "多头腿：选截面分数最高的 top X%。6 个品种、10% 就是 1 个；\n"
            "品种少的时候至少算 1 个，最多不超过有效品种数的一半。"
        )
        gleg.addWidget(self.sp_cross_pct)

        self.sp_cross_bot = QDoubleSpinBox()
        self.sp_cross_bot.setRange(1.0, 50.0)
        self.sp_cross_bot.setDecimals(1)
        self.sp_cross_bot.setSingleStep(1.0)
        self.sp_cross_bot.setValue(10.0)
        self.sp_cross_bot.setPrefix("空最弱的 ")
        self.sp_cross_bot.setSuffix(" %")
        self.sp_cross_bot.setToolTip(
            "空头腿：选截面分数最低的 bottom X%。\n"
            "多空**合在一起**按「资金分配」那一项分钱，所以腿数不同、两边的钱也\n"
            "不必相等 —— 净敞口不再是 0。\n"
            "要净敞口恒为 0（严格对冲）就把下面的资金分配范围改成「多空各半仓」。"
        )
        gleg.addWidget(self.sp_cross_bot)
        p2.addWidget(self.grp_legs)

        # ---- 资金分配：两种模式都有（对冲是「选中的多空品种合在一起怎么分」，
        #      选品种是「池内这几只怎么分」）
        self.grp_legweight = QWidget()
        gl = QVBoxLayout(self.grp_legweight)
        gl.setContentsMargins(0, 0, 0, 0)
        gl.setSpacing(8)
        gl.addWidget(self._section("资金分配"))
        self.cb_cross_w = QComboBox()
        for key, label, tip in CROSS_WEIGHTS:
            self.cb_cross_w.addItem(label, key)
            self.cb_cross_w.setItemData(
                self.cb_cross_w.count() - 1, tip, Qt.ToolTipRole)
        gl.addWidget(self.cb_cross_w)

        # 资金分配的范围（分母取「多+空合起来」还是「各腿自己」）。默认合并；
        # 复现 HL point 那类严格中性策略时切成「多空各半仓」
        self.cb_cross_scope = QComboBox()
        for key, label, tip in CROSS_SCOPES:
            self.cb_cross_scope.addItem(label, key)
            self.cb_cross_scope.setItemData(
                self.cb_cross_scope.count() - 1, tip, Qt.ToolTipRole)
        gl.addWidget(self.cb_cross_scope)

        # 分档：排名越靠前拿越多。选「分档」时才显示
        self.row_tiers = QWidget()
        rt = QHBoxLayout(self.row_tiers)
        rt.setContentsMargins(0, 0, 0, 0)
        rt.setSpacing(6)
        self.sp_tiers = QSpinBox()
        self.sp_tiers.setRange(2, 6)
        self.sp_tiers.setValue(3)
        self.sp_tiers.setPrefix("分 ")
        self.sp_tiers.setSuffix(" 档")
        self.sp_tiers.setToolTip(
            "把选中的那几只按截面分数降序切成 N 档。\n"
            "档数不能超过选中的只数 —— 超了按实际只数切。"
        )
        self.ed_tier_units = QLineEdit()
        self.ed_tier_units.setPlaceholderText("份数 4,2,1（留空＝按 2 的幂递减）")
        self.ed_tier_units.setToolTip(
            "每一档拿几份钱，逗号分隔，从第一档往后写。\n"
            "只填 2 个而分 3 档时，最后那一档沿用最后一个数字。"
        )
        rt.addWidget(self.sp_tiers)
        rt.addWidget(self.ed_tier_units, 1)
        gl.addWidget(self.row_tiers)

        # 按当前参数算出来的「大概持几条腿」。参数都在这个窗里，腿数却要回到
        # 侧边栏才看得见的话，调腿数的时候得来回切窗口
        self.lbl_cross_preview = QLabel("")
        self.lbl_cross_preview.setObjectName("Hint")
        self.lbl_cross_preview.setWordWrap(True)
        gl.addWidget(self.lbl_cross_preview)
        p2.addWidget(self.grp_legweight)
        return step1, step2

    def _open_cross_setup(self) -> None:
        """打开两步配置窗。侧边栏只剩按钮和摘要，参数都在这里改。"""
        self._sync_cross_controls()      # 开窗之前先把显隐和摘要对齐
        self.cross_dlg.show()
        self.cross_dlg.raise_()
        self.cross_dlg.activateWindow()

    # ------------------------------------------------- 面板借用（侧边栏 ⇄ 弹窗）
    def _lend(self, w: QWidget, host: QWidget) -> None:
        """把侧边栏里的一块面板借给弹窗。

        QWidget 只能有一个父，所以「搬进弹窗」= 从侧边栏布局里摘掉再挂到弹窗
        的槽上。摘的时候位置记在 `self._panel_slots` 里，还回来时插回原处 ——
        不记的话来回切几次策略类型，侧边栏的顺序就乱了。
        """
        if w.parentWidget() is host:
            return
        lay, _idx = self._panel_slots[w]
        lay.removeWidget(w)
        host.layout().addWidget(w)
        w.setVisible(True)

    def _recall(self, w: QWidget) -> None:
        """把借出去的面板还回侧边栏原位。"""
        lay, idx = self._panel_slots[w]
        if lay.indexOf(w) >= 0:
            return
        cur = w.parentWidget()
        if cur is not None and cur.layout() is not None:
            cur.layout().removeWidget(w)
        lay.insertWidget(min(idx, lay.count()), w)

    # ---------------------------------------------------------- 数据填充
    def _populate_symbols(self) -> None:
        # 信号只连一次，避免切换市场后重复触发
        if not getattr(self, "_wired", False):
            self.cb_market.currentIndexChanged.connect(self._on_market_changed)
            self.cb_symbol.currentIndexChanged.connect(self._on_symbol_changed)
            self.cb_period.currentIndexChanged.connect(self._on_period_changed)
            self.cb_strategy.currentIndexChanged.connect(self._on_strategy_changed)
            self.chk_reverse.toggled.connect(lambda *_: self._schedule(immediate=True))
            self.cb_range.changed.connect(self._schedule)
            self.cb_cost.currentIndexChanged.connect(self._on_cost_changed)
            self.cb_size.currentIndexChanged.connect(self._on_size_changed)
            for w in (self.sp_principal, self.sp_capital, self.sp_risk, self.sp_atr,
                      self.sp_stop, self.sp_vol):
                w.valueChanged.connect(lambda *_: self._schedule())
            # 本金 / 资金分配改了，截面摘要里的「名义敞口 ×N」要跟着变
            for w in (self.sp_principal, self.sp_capital):
                w.valueChanged.connect(lambda *_: self._refresh_cross_summary())
            self.chk_ma.currentIndexChanged.connect(self._schedule)
            self.chk_short.toggled.connect(self._on_short_toggled)
            self.chk_no_long.toggled.connect(self._on_short_toggled)

            self.cb_family.currentIndexChanged.connect(self._on_family_changed)
            self.cb_cross_mode.currentIndexChanged.connect(self._on_cross_mode_changed)
            self.cb_step1_period.currentIndexChanged.connect(self._on_cross_param_changed)
            self.cb_step2_period.currentIndexChanged.connect(self._on_cross_param_changed)
            self.sp_cross_reb.valueChanged.connect(self._on_cross_param_changed)
            self.cb_cross_reb_unit.currentIndexChanged.connect(self._on_cross_param_changed)
            self.sp_cross_pct.valueChanged.connect(self._on_cross_param_changed)
            self.sp_cross_bot.valueChanged.connect(self._on_cross_param_changed)
            self.cb_cross_w.currentIndexChanged.connect(self._on_cross_param_changed)
            self.sp_tiers.valueChanged.connect(self._on_cross_param_changed)
            self.ed_tier_units.editingFinished.connect(self._on_cross_param_changed)
            self.chk_pool.toggled.connect(self._on_cross_param_changed)
            self.cb_pool_factor.currentIndexChanged.connect(self._on_cross_param_changed)
            self.sp_pool_pct.valueChanged.connect(self._on_cross_param_changed)
            self.sp_pool_reb.valueChanged.connect(self._on_cross_param_changed)
            self.cb_pool_reb_unit.currentIndexChanged.connect(self._on_cross_param_changed)
            self.cb_label.currentIndexChanged.connect(self._on_cross_param_changed)
            for _w in (self.cb_trig1, self.cb_trig2, self.cb_trig_rule, self.cb_trig_side):
                _w.currentIndexChanged.connect(lambda *_: self._on_trigger_src_changed())
            for _w in (self.chk_trig_flip, self.chk_trig_rule_flip):
                _w.toggled.connect(lambda *_: self._schedule())
            for _w in (self.sp_trig_z, self.sp_trig_span):
                _w.valueChanged.connect(lambda *_: self._schedule())
            for _w in (self.sp_trig_tiers, self.sp_trig_cool):
                _w.valueChanged.connect(lambda *_: self._schedule())
            self.cb_timing.currentIndexChanged.connect(self._on_timing_changed)
            self.cb_tfactor.currentIndexChanged.connect(self._on_timing_changed)
            self.sym_pick.changed.connect(self._on_pick_changed)
            self.cb_fmode.currentIndexChanged.connect(self._on_fmode_changed)
            self.cb_filter_mode.currentIndexChanged.connect(self._on_fmode_changed)
            self.chk_filter.toggled.connect(self._on_filter_toggled)
            self.chk_sfilter.toggled.connect(self._on_sfilter_toggled)
            self.cb_sfilter.currentIndexChanged.connect(
                lambda *_: self._schedule(immediate=True)
            )
            self.cb_filter_when.currentIndexChanged.connect(
                lambda *_: self._schedule(immediate=True)
            )
            self.cb_fsingle.currentIndexChanged.connect(self._on_single_factor_changed)
            self.chk_frev.toggled.connect(self._on_frev_toggled)
            self.cb_forient.currentIndexChanged.connect(
                lambda *_: self._schedule(immediate=True)
            )
            self.tbl_fmulti.itemChanged.connect(self._on_factor_selection)
            self.cb_fmodel.currentIndexChanged.connect(self._on_model_changed)
            self.btn_fall.clicked.connect(lambda: self._check_all_factors(True))
            self.btn_fnone.clicked.connect(lambda: self._check_all_factors(False))
            self.btn_load_lib.clicked.connect(self._on_load_library)
            self.btn_save_cfg.clicked.connect(self._on_save_config)
            self.btn_save_lib.clicked.connect(self._on_save_library)
            self._wired = True

        self._fill_symbols()
        # 启动时如果记忆的周期没数据（典型：新装包没有天勤分钟库），
        # 自动退到日线再出图，别让首屏空白
        self._sync_period_controls(fallback=True)
        self._on_strategy_changed()
        self._on_family_changed()
        self._sync_data_page()
        self._schedule(immediate=True)

    def _fill_single_combo(self) -> None:
        """重建单因子下拉。注册了新因子之后要重来一遍，否则选不到它。"""
        self._fill_factor_combo(self.cb_fsingle, factors.DEFAULT_SINGLE)

    def _fill_tfactor_combo(self) -> None:
        """重建「时序因子」下拉（截面选品种模式的那条腿）。"""
        self._fill_factor_combo(self.cb_tfactor, factors.DEFAULT_SINGLE)

    def _fill_factor_combo(self, combo: QComboBox, default: str,
                           empty: str = "") -> None:
        keep = combo.currentData()
        combo.blockSignals(True)
        combo.clear()
        # 「不用这个因子」必须是下拉自己的第一项，不能在外面 insertItem 补 ——
        # 切市场时这个方法会把下拉清空重填，外面补的那一项就没了，用户会莫名其妙
        # 发现「不用第二个因子」这个选项消失了
        if empty:
            combo.addItem(empty, "")
        # 按当前大类过滤：A 股不显示展期/期权/持仓量，美股不显示期货专属因子
        valid = set(factors.filter_by_market(self.market))
        for cat in factors.CATEGORIES:
            keys = [k for k, s in factors.FACTORS.items()
                    if s.category == cat and k in valid]
            if not keys:
                continue
            for i, k in enumerate(keys):
                spec = factors.FACTORS[k]
                text = f"{cat} · {spec.label}" if i == 0 else f"　　{spec.label}"
                combo.addItem(text, k)
        target = keep if combo.findData(keep) >= 0 else default
        idx = combo.findData(target)
        if idx < 0 and empty and combo.count() > 1:
            # 默认因子在这个市场上没有：退回第一个真因子，而不是掉进「不用」——
            # 静默关掉一个触发源，用户只会看到「策略突然不交易了」
            idx = 1
        if idx >= 0:
            combo.setCurrentIndex(idx)
        combo.blockSignals(False)
        # 因子名很长（「趋势 · 动量 120 日」），下拉的最小宽度会按最长那条算，
        # 侧边栏只有 360 px，两个这样的下拉并排就能把整张卡片撑宽、右边被裁掉。
        # 这里让它的宽度跟着布局走（Ignored），文字过长时由 Qt 自己省略
        self._fit_width(combo)

    @staticmethod
    def _fit_width(w) -> None:
        """让控件不再拿「内容宽度」去撑布局的最小宽度。

        Qt 的 `minimumSizeHint` 会按最长的那条下拉项 / 带前后缀的数字算，侧边栏
        这种 360 px 的窄容器里，两个并排就超宽 —— 而 `QScrollArea` 的横向滚动条
        是关掉的，超出去的部分直接看不见（不是变窄，是被裁）。设成 `Ignored`
        之后最小宽度归零，宽度完全由布局分配，放不下的文字由控件自己省略。
        """
        w.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        w.setMinimumContentsLength(6)
        w.setSizePolicy(QSizePolicy.Ignored, w.sizePolicy().verticalPolicy())

    def _fill_strategy_combo(self) -> None:
        """重建规则策略下拉。注册了新策略之后要重来一遍，否则选不到它。

        内置的排在前面、用户注册的排后面 —— 库里越加越多之后，用户自己的东西
        不该把内置那几套挤到下面去。

        按市场过滤：`StrategySpec.markets` 非空时只在列出的市场里出现。A 股
        选股策略挂在期货品种上只会缺列报错，摆在期货的下拉里就是让人点一次、
        看一次报错。**切市场时必须重来一遍**（`_on_market_changed` 里调），
        否则下拉里留着上一个市场的策略。
        """
        keep = self.cb_strategy.currentData()
        allowed = [k for k in STRATEGIES
                   if not STRATEGIES[k].markets or self.market in STRATEGIES[k].markets]
        builtin = [k for k in allowed if not STRATEGIES[k].code]
        mine = [k for k in allowed if STRATEGIES[k].code]
        self.cb_strategy.blockSignals(True)
        self.cb_strategy.clear()
        for key in builtin + mine:
            self.cb_strategy.addItem(STRATEGIES[key].label, key)
        idx = self.cb_strategy.findData(keep)
        self.cb_strategy.setCurrentIndex(idx if idx >= 0 else 0)
        self.cb_strategy.blockSignals(False)

    def _on_strategy_added(self, key: str) -> None:
        """Agent 注册了新策略：重建下拉并选中它，顺手把参数滑杆也换过去。"""
        self._fill_strategy_combo()
        idx = self.cb_strategy.findData(key)
        if idx >= 0:
            self.cb_strategy.setCurrentIndex(idx)
            f = self.cb_family.findData("rule")
            if f >= 0:
                self.cb_family.setCurrentIndex(f)

    def _on_factor_removed(self, _key: str) -> None:
        """删掉自定义因子：两个因子控件都要重建。

        不选中任何东西 —— 删完再跳到别的因子上，会让人以为「删的是那个」。
        当前选中的正好是被删的那个时，重建后自然落到第一项。
        """
        self._fill_single_combo()
        self._fill_tfactor_combo()
        self._fill_multi_table()

    def _on_strategy_removed(self, _key: str) -> None:
        self._fill_strategy_combo()

    def _fill_period_combo(self, cb) -> None:
        """周期下拉框：本周期 + 各档周期。

        **不按当前品种过滤**：这张表可能被多品种回测共用，各品种能读到的周期
        不一样；在这里滤掉只会让人以为「这个因子不能跨周期」。真的缺数据时
        由 `build_score` 报「跨周期因子缺行情」，一句话说清缺哪个。
        """
        cb.blockSignals(True)
        cb.clear()
        cb.addItem("本周期", "")
        for p in GUI_PERIODS:
            cb.addItem(PERIOD_LABEL.get(p, p), p)
        cb.blockSignals(False)

    def _row_periods(self, key: str) -> list[str]:
        """某个因子勾中的周期（空串 = 跟策略周期走）。"""
        r = self._row_of_factor(key)
        if r < 0:
            return [""]
        w = self.tbl_fmulti.cellWidget(r, COL_PERIOD)
        ps = w.periods() if isinstance(w, PeriodButton) else [""]
        return ps or [""]

    def _set_row_periods(self, key: str, periods) -> None:
        r = self._row_of_factor(key)
        if r < 0:
            return
        w = self.tbl_fmulti.cellWidget(r, COL_PERIOD)
        if isinstance(w, PeriodButton):
            w.setPeriods(periods)

    def _row_period(self, key: str) -> str:
        """某个因子选中的**第一档**周期（空串 = 跟策略周期走）。

        单因子模式那一行下拉只放得下一档，所以取第一档；多因子表格里每行可以
        勾好几档，真正的周期集合见 `_row_periods`。
        """
        ps = self._row_periods(key)
        return "" if "" in ps else ps[0]

    def _set_row_period(self, key: str, period: str) -> None:
        """单因子模式的下拉只有一档 —— 改它就是把这一行的周期集合换成这一档。"""
        self._set_row_periods(key, [period])

    def _factor_periods(self) -> dict[str, str]:
        """`{因子实例: 周期}`，只收非「本周期」的那些。

        实例 id 里本来就带着周期（`mom_60@1d_tq`），这份映射是给**老配置**和
        那些只认 `factor_periods` 的地方（产物拦截、策略摘要）留的备份。
        """
        out: dict[str, str] = {}
        for r in range(self.tbl_fmulti.rowCount()):
            item = self.tbl_fmulti.item(r, COL_NAME)
            if item is None:
                continue
            k = str(item.data(Qt.UserRole))
            w = self.tbl_fmulti.cellWidget(r, COL_PERIOD)
            if not isinstance(w, PeriodButton):
                continue
            for p in w.periods():
                if p:
                    out[factors.make_spec(k, p)] = p
        return out

    def _factor_method_of(self) -> dict[str, str]:
        """`{因子键: "z"|"rank"}`，只收**覆盖了全局**的那些。

        空值不写进去，这一点很关键：如果每个因子都存一份和全局相同的值，
        用户下次改默认口径时这些格子**不会跟着变**（因为它们是显式覆盖），
        界面上看起来就是「全局下拉框坏了」。
        """
        out: dict[str, str] = {}
        for r in range(self.tbl_fmulti.rowCount()):
            item = self.tbl_fmulti.item(r, COL_NAME)
            if item is None:
                continue
            cb = self.tbl_fmulti.cellWidget(r, COL_METHOD)
            if not isinstance(cb, QComboBox):
                continue
            v = str(cb.currentData() or "").strip()
            if v:
                out[str(item.data(Qt.UserRole))] = v
        return out

    def _on_global_method_changed(self, _i: int = 0) -> None:
        """默认口径变了就把「跟」的那些重算一遍。

        这一项以前**没连信号**：改了下拉框，图一动不动，要手动点回测才更新。
        换口径等于换了一条策略（同一个阈值在两口径里含义都不同），
        不重算等于让界面显示的是另一套参数的结果。
        """
        self._schedule()

    def _sync_single_period(self) -> None:
        """把当前单因子那一行的周期刷到下拉框上（不触发重算）。"""
        k = self.cb_fsingle.currentData()
        p = self._row_period(k) if k else ""
        self.cb_fperiod.blockSignals(True)
        i = self.cb_fperiod.findData(p)
        self.cb_fperiod.setCurrentIndex(i if i >= 0 else 0)
        self.cb_fperiod.blockSignals(False)

    def _on_single_period_changed(self, *_args) -> None:
        k = self.cb_fsingle.currentData()
        if k:
            self._set_row_period(k, str(self.cb_fperiod.currentData() or ""))
        self._schedule(immediate=True)

    def _multi_state(self) -> dict:
        """每个因子的 (参与合成, 反转, 权重, 周期列表, 口径)。重建时用它保住勾选。"""
        out: dict[str, tuple[bool, bool, str, list[str], str]] = {}
        for r in range(self.tbl_fmulti.rowCount()):
            item = self.tbl_fmulti.item(r, COL_NAME)
            if item is None:
                continue
            k = item.data(Qt.UserRole)
            use = self.tbl_fmulti.item(r, COL_USE)
            rev = self.tbl_fmulti.item(r, COL_REV)
            wt = self.tbl_fmulti.item(r, COL_W)
            pcell = self.tbl_fmulti.cellWidget(r, COL_PERIOD)
            ps = pcell.periods() if isinstance(pcell, PeriodButton) else [""]
            mcell = self.tbl_fmulti.cellWidget(r, COL_METHOD)
            meth = (mcell.currentData() or "") if isinstance(mcell, QComboBox) else ""
            out[k] = (
                bool(use is not None and use.checkState() == Qt.Checked),
                bool(rev is not None and rev.checkState() == Qt.Checked),
                ((wt.text().strip() if wt is not None else "") or "1"),
                list(ps or [""]),
                str(meth or ""),
            )
        return out

    def _make_method_combo(self, value: str = "") -> QComboBox:
        """一格「口径」下拉框。

        `value` 为空表示跟随全局 —— 这是默认，也是绝大多数因子的处境：
        逐因子覆盖是为了解决「仓单要分位、动量要 z」这种混搭，不是让每个
        因子都要单独设一遍。所以空值必须是一等公民（存盘时直接不写这个键），
        而不是存一个和全局相同的值 —— 后者在用户改全局口径时会**不动**，
        看起来像「全局下拉坏了」。
        """
        cb = QComboBox()
        cb.setObjectName("MethodCell")
        for label, data, tip in (
            ("跟", "", "跟随上面的「默认口径」。改全局下拉，这一格跟着变。"),
            ("z", "z", "z-score：减均值除标准差再按 ±4 截断。保留幅度信息，"
                      "但对右偏重的因子会把分数压扁（仓单变化 z 后 88% 落在 ±1 内）。"),
            ("分", "rank", "分位：窗口内排名映射到 ±4。对极端值免疫，默认阈值下"
                          "更容易开出仓；代价是两端被等距化。"),
        ):
            cb.addItem(label, data)
            cb.setItemData(cb.count() - 1, tip, Qt.ToolTipRole)
        i = cb.findData(str(value or ""))
        cb.setCurrentIndex(i if i >= 0 else 0)
        cb.setToolTip(
            "这个因子用哪种标准化口径。\n\n"
            "「跟」= 跟上方的默认口径（默认）。\n"
            "「z」/「分」= 只对这个因子生效，其它因子不受影响。\n\n"
            "为什么需要逐因子：仓单变化偏度 9.6，滚动 z 之后 88% 的样本挤在 ±1 内，\n"
            "默认阈值 1.0 时八成时间开不出仓；换成分位后笔数翻三倍。而动量/波动\n"
            "类因子接近正态，换分位反而丢掉幅度。\n"
            "在同一个组合里「仓单分位 + 动量 z」才是对的，全换或全不换都不对。"
        )
        # 换口径就是换了一条策略（阈值含义都不同），必须重算
        cb.currentIndexChanged.connect(self._on_factor_selection)
        return cb

    def _multi_weights(self) -> dict[str, float]:
        """「不等权」模式下每个因子的权重。非数字当 1，负数也当 1。

        负数不放过：负权重等于「这个因子反着用」，那件事该由「反」列表达。
        两处都能翻方向，出问题时根本查不出是谁翻的。
        """
        out: dict[str, float] = {}
        for r in range(self.tbl_fmulti.rowCount()):
            item = self.tbl_fmulti.item(r, COL_NAME)
            if item is None:
                continue
            k = item.data(Qt.UserRole)
            wt = self.tbl_fmulti.item(r, COL_W)
            try:
                v = float((wt.text() if wt is not None else "") or 1)
            except (TypeError, ValueError):
                v = 1.0
            out[str(k)] = v if v > 0 else 1.0
        return out

    def _fill_multi_table(self) -> None:
        """重建多因子表格。保留用户已勾的「用 / 反 / 权重 / 周期」—— 加一个因子
        不该把之前的勾选全清掉。

        🔴 支持搜索过滤（2026-12-11 用户，三处共用这个表）：`ed_fsearch` 有词时
        只列命中的行。**勾选状态不受影响** —— `_multi_state()` 读的是重建前
        **全表**的状态，所以被过滤掉的行回到列表里时勾选、权重都还在。
        """
        picked = self._multi_state() if self.tbl_fmulti.rowCount() else {}
        q = ""
        if hasattr(self, "ed_fsearch"):
            q = self.ed_fsearch.text().strip().lower()
        # 重建会逐格 setItem，每格都触发 itemChanged；不挡住的话重建 47 行
        # 就排 47 次回测
        self.tbl_fmulti.blockSignals(True)
        self.tbl_fmulti.setRowCount(0)
        valid = set(factors.filter_by_market(self.market))
        for cat in factors.CATEGORIES:
            for k, spec in factors.FACTORS.items():
                if spec.category != cat or k not in valid:
                    continue
                full = f"{cat} · {spec.label}"
                # 搜索：类别 / 中文名 / 代号 / 说明 都参与匹配。
                # 只搜「因子」相关字段，不搜周期口径那些列的当前值 ——
                # 那会让人输入「1.5」（权重）就把列表清空。
                if q and not (q in full.lower() or q in k.lower()
                              or q in str(spec.label).lower()
                              or q in str(getattr(spec, "desc", "")).lower()):
                    continue
                r = self.tbl_fmulti.rowCount()
                self.tbl_fmulti.insertRow(r)
                full = f"{cat} · {spec.label}"
                name = QTableWidgetItem(full)
                name.setData(Qt.UserRole, k)
                # 列宽有限，长名字会被省略号截掉。悬停先把**全名**给出来（desc
                # 太长，放第二段），至少能确认这一行到底是哪个因子
                name.setToolTip(f"{full}\n\n{spec.desc}")
                # 显式去掉 ItemIsEditable：表格为了「权重」列开了双击编辑，
                # 名字列默认是可编辑的，不改的话双击就能把因子名改乱
                name.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                self.tbl_fmulti.setItem(r, COL_NAME, name)
                use_on, rev_on, wt, pers, meth = picked.get(
                    k, (k in factors.DEFAULT_MULTI, False, "1", [""], ""))
                btn = PeriodButton()
                btn.setPeriods(pers)
                btn.changed.connect(self._on_factor_selection)
                self.tbl_fmulti.setCellWidget(r, COL_PERIOD, btn)
                for col, tip, default in (
                    (COL_USE, "勾上表示参与合成", use_on),
                    (COL_REV, "勾上表示这个因子反向使用（取负号）", rev_on),
                ):
                    cell = QTableWidgetItem("")
                    cell.setFlags(Qt.ItemIsEnabled | Qt.ItemIsUserCheckable)
                    cell.setCheckState(Qt.Checked if default else Qt.Unchecked)
                    cell.setTextAlignment(Qt.AlignCenter)
                    cell.setToolTip(tip)
                    self.tbl_fmulti.setItem(r, col, cell)
                # 口径：逐因子覆盖（空 = 跟随全局）。用 cellWidget 而不是
                # 可勾选的 item —— 三态（跟 / z / 分）塞不进一个勾选框
                self.tbl_fmulti.setCellWidget(r, COL_METHOD,
                                              self._make_method_combo(meth))
                wcell = QTableWidgetItem(wt)
                wcell.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable
                               | Qt.ItemIsEditable)
                wcell.setTextAlignment(Qt.AlignCenter)
                wcell.setToolTip(
                    "合成权重（只在「不等权」模式下生效）。\n"
                    "按比例起作用：填 3 和 1.5 等于 2:1，不用凑成 100。\n"
                    "填 0 = 不参与合成，和取消「用」等价。"
                )
                self.tbl_fmulti.setItem(r, COL_W, wcell)
        self.tbl_fmulti.blockSignals(False)

    def _on_factor_added(self, key: str) -> None:
        """Agent 注册了新因子：两个因子控件都得重建，然后选中它。"""
        self._fill_single_combo()
        self._fill_tfactor_combo()
        self._fill_multi_table()
        idx = self.cb_fsingle.findData(key)
        if idx >= 0:
            self.cb_fsingle.setCurrentIndex(idx)
            self.cb_family.setCurrentIndex(self.cb_family.findData("factor"))
            self.cb_fmode.setCurrentIndex(self.cb_fmode.findData("single"))
        # 不再往对话流里补一句「已加入因子库」：`_register_factor` 刚说过一遍，
        # 同一个动作回两行只会让人以为注册了两次。

    def _fill_symbols(self) -> None:
        self.cb_symbol.blockSignals(True)
        self.cb_symbol.clear()
        if self.market == "cn" or self.market == "cn_stock":
            # 按交易所分组。期货 78 个品种 / A 股 5000 只平铺在一个下拉里，
            # 找目标品种得从头滚到尾；分组的组头做成**不可选**的灰条。
            groups: dict[str, list[dict]] = {}
            for it in self.store.items:
                groups.setdefault(it.get("exchange") or "", []).append(it)
            if self.market == "cn":
                order = [k for k in symbols_info.EXCHANGES if k in groups]
                exch_names = symbols_info.EXCHANGES
            else:
                # A 股交易所名
                exch_names = {"SSE": "上交所", "SZSE": "深交所", "BSE": "北交所"}
                order = [k for k in ("SSE", "SZSE", "BSE") if k in groups]
            order += [k for k in groups if k not in order]
            for ex in order:
                rows = groups[ex]
                head = exch_names.get(ex, ex)
                self.cb_symbol.addItem(f"—— {head}（{len(rows)}）——", None)
                item = self.cb_symbol.model().item(self.cb_symbol.count() - 1)
                if item is not None:
                    item.setEnabled(False)
                for it in rows:
                    self.cb_symbol.addItem("　" + it["label"], it["key"])
        else:
            for it in self.store.items:
                self.cb_symbol.addItem(it["label"], it["key"])
        if self.store.items:
            default = "AAPL" if self.market == "us" else \
                      "SSE.600000" if self.market == "cn_stock" else "CU_SHFE"
            idx = self.cb_symbol.findData(default)
            if idx < 0:
                # 默认品种不在池子里（比如删了数据）：落到第一个**真品种**，
                # 不能停在组头上 —— 组头的 data 是 None，选中它等于没选品种
                idx = next((i for i in range(self.cb_symbol.count())
                            if self.cb_symbol.itemData(i)), 0)
            self.cb_symbol.setCurrentIndex(idx)
        self.cb_symbol.blockSignals(False)
        if hasattr(self, "sym_pick"):
            # 换市场要重填清单：保留还在池子里的勾选，没了的自动丢掉
            self.sym_pick.set_items(self.store.items)
            self._on_pick_changed()
        self._sync_period_hint()

    def _multi_symbols(self) -> list[str]:
        """多品种勾选里的键。**少于 2 个就当单品种**，走原来那条路。"""
        if not hasattr(self, "sym_pick"):
            return []
        sel = self.sym_pick.selected()
        return sel if len(sel) >= 2 else []

    def _on_pick_changed(self) -> None:
        sel = self._multi_symbols()
        if hasattr(self, "lbl_pick"):
            self.lbl_pick.setText(
                f"多品种：{len(sel)} 个，每个品种各跑一遍再等权平均" if sel else ""
            )
        self._sync_cross_controls()
        self._sync_auto_run()
        # 勾选是**连续动作**：勾 6 个品种会连发 6 次，一次截面回测几秒，用立即
        # 模式等于让人等 6 遍。走防抖，手停 220ms 之后只算最后一次
        self._schedule()

    def _short_enabled(self) -> bool:
        """当前是否允许做空。美股默认不允许，期货默认允许。"""
        if not hasattr(self, "chk_short"):
            return bool(MARKETS.get(self.market, {}).get("allow_short", False))
        return self.chk_short.isChecked()

    def _no_long_enabled(self) -> bool:
        """当前是否禁止做多（只做空）。它必须有「允许做空」打底才算数。"""
        if not hasattr(self, "chk_no_long"):
            return False
        return bool(self.chk_no_long.isChecked() and self._short_enabled())

    def _sync_dir_flags(self) -> None:
        """让两个方向开关始终处于「有意义」的状态。

        只有四种组合，其中「不允许做空 + 禁止做多」等于永远空仓，没有任何
        意义 —— 与其让它算出一条平线，不如在界面上就顶掉：关掉「允许做空」
        时把「禁止做多」清掉并置灰；勾「禁止做多」时自动把「允许做空」勾上。
        """
        if not hasattr(self, "chk_no_long") or not hasattr(self, "chk_short"):
            return
        allow = self._short_enabled()
        self.chk_no_long.setEnabled(allow)
        if not allow and self.chk_no_long.isChecked():
            self.chk_no_long.blockSignals(True)
            self.chk_no_long.setChecked(False)
            self.chk_no_long.blockSignals(False)
        elif allow and self.chk_no_long.isChecked() and not self.chk_short.isChecked():
            # 理论上进不来（allow 为真说明 chk_short 已勾），保险起见补一下
            self.chk_short.blockSignals(True)
            self.chk_short.setChecked(True)
            self.chk_short.blockSignals(False)

    def _new_cfg(self, info: dict) -> BacktestConfig:
        """按当前界面重建回测配置。

        `self.cfg` 在切市场、切方向时都会整体重建 —— 仓位口径必须一起带过去，
        否则用户调好的「50 万」会在勾一下「允许做空」之后悄悄变回 1 手。
        """
        cfg = BacktestConfig(
            fee_rate=info["fee"], slippage=info["slippage"],
            long_only=not (info["allow_short"] and self._short_enabled()),
            short_only=self._no_long_enabled(),
        )
        if self.market == "cn":
            self._apply_cost(cfg)
        self._apply_sizing(cfg)
        return cfg

    def _apply_cost(self, cfg: BacktestConfig) -> BacktestConfig:
        """把「当前品种 + 当前档位」的成本灌进回测配置。

        必须在**品种确定之后**再调一次：`_new_cfg` 在切市场时就会跑，那时候
        下拉里还是上一个品种。成本是按品种查 tick 和手续费的，早调一次就会
        把螺纹的成本算到铜头上。
        """
        if not hasattr(self, "cb_symbol"):
            # 界面还没建好（`__init__` 里第一次 `_new_cfg` 就走这条路）。
            # 这里不套品种，等 `run_analysis` 拿到品种后再算一次
            return cfg
        item = self._current_item()
        key = self.cb_cost.currentData() if hasattr(self, "cb_cost") else None
        return costs.apply(cfg, item.get("symbol", "") or "",
                           item.get("exchange", "") or "", key or None)

    def _apply_sizing(self, cfg: BacktestConfig) -> None:
        """把「仓位」那一组控件灌进配置。控件还没建好时什么都不做。"""
        if not hasattr(self, "cb_size"):
            return
        cfg.sizing = self.cb_size.currentData() or "capital"
        # 界面收的是「本金的百分之多少」，配置里存的是折算后的绝对金额 ——
        # 回测和实盘引擎只认绝对金额（手数 = 金额 ÷ 每手保证金），两边都改会让
        # 「改了本金手数没变」这种 bug 到处冒
        principal = float(self.sp_principal.value())
        cfg.capital = principal * float(self.sp_capital.value()) / 100.0
        cfg.risk_amount = principal * float(self.sp_risk.value()) / 100.0
        cfg.stop_atr_n = int(self.sp_atr.value())
        cfg.stop_mult = float(self.sp_stop.value())
        cfg.volume = int(self.sp_vol.value())
        if principal > 0:
            # 资金曲线从**本金**起步，不是从「分给这条策略的那笔钱」起步。
            # 只改手数不改本金的话，界面上写「100 万本金」，图上的净值还是从
            # 10 万开始，收益百分比看着对、金额全对不上；按止损金额定仓时更糟
            # —— 1 万止损压在 10 万本金上就是每笔赌 10%
            cfg.initial_cash = principal

    def _sync_size(self) -> None:
        """只显示当前口径用得到的输入框。

        本金**一直显示**：它决定净值曲线的起点，四种口径都用得上，藏起来只会
        让人以为改了没用。
        """
        mode = self.cb_size.currentData()
        for w, on in ((self.sp_principal, True),
                      (self.sp_capital, mode == "capital"),
                      (self.sp_risk, mode == "risk"),
                      (self.sp_atr, mode == "risk"),
                      (self.sp_stop, mode == "risk"),
                      (self.sp_vol, mode == "fixed")):
            w.setVisible(on)

    def _on_size_changed(self, *_a) -> None:
        # 用户自己动过仓位口径 ⇒ 之后切策略不再自动拨回「按止损金额」
        if not getattr(self, "_sizing_auto", False):
            self._size_user = True
        self._sync_size()
        self._apply_sizing(self.cfg)
        # 截面的名义敞口是从这一组控件推出来的，摘要要跟着变
        self._refresh_cross_summary()
        self._schedule()

    def _refresh_cross_summary(self) -> None:
        """只重画侧边栏那段摘要（本金 / 资金分配改了要跟着变）。"""
        if hasattr(self, "lbl_cross_sum"):
            self.lbl_cross_sum.setText(self._cross_summary())

    def _on_short_toggled(self, checked: bool) -> None:
        # 两个方向开关走同一个处理，所以要先看是谁被点了：
        #   勾「禁止做多」→ 必须有「允许做空」打底，没勾就替它勾上
        #   取消「允许做空」→ 把「禁止做多」清掉（`_sync_dir_flags` 负责）
        # 反过来做（只要禁止做多勾着就强制勾回允许做空）会让人关不掉做空
        src = self.sender()
        if (src is getattr(self, "chk_no_long", None) and checked
                and not self._short_enabled()):
            self.chk_short.blockSignals(True)
            self.chk_short.setChecked(True)
            self.chk_short.blockSignals(False)
        self._sync_dir_flags()
        self.cfg = self._new_cfg(MARKETS[self.market])
        self._schedule(immediate=True)

    def _sync_cost_controls(self) -> None:
        """成本控件只对国内期货有意义，并把「这一档在这个品种上收多少」写出来。

        光写「乐观 / 中性 / 压力」等于没说 —— 用户没法判断压力档到底贵多少。
        """
        if not hasattr(self, "cb_cost"):
            return
        on = self.market == "cn"
        for w in (self.lbl_cost, self.cb_cost, self.lbl_cost_hint):
            w.setVisible(on)
        if not on:
            return
        item = self._current_item()
        sym, ex = item.get("symbol", "") or "", item.get("exchange", "") or ""
        if not sym:
            self.lbl_cost_hint.setText("")
            return
        self.lbl_cost_hint.setText(
            costs.describe(sym, ex, self.cb_cost.currentData() or None)
        )

    def _on_cost_changed(self, *_a) -> None:
        self._sync_cost_controls()
        key = self.cb_cost.currentData() or ""
        if key:
            # 研究页选的档位顺手记成全局默认：新存的策略、组合页的回放都用它，
            # 免得「研究页按压力档看、组合页按乐观档算」这种口径分裂
            costs.set_current(key)
        if self.market == "cn":
            self._apply_cost(self.cfg)
        self._schedule(immediate=True)

    def _on_macro_refresh_requested(self, with_edb: bool = True) -> None:
        """组合页说「今天还没更新宏观 / 基本面」⇒ 交给数据页那条链去跑。

        2026-12-11 用户原话：「如果当天还没有更新过宏观和基本面，则在点击启动
        全部或者启动工作区的时候更新下宏观和基本面；如果已经更新过一次了，则
        点击这两个地方，不再重复更新」。

        🔴 自己**不再判一次**「今天更新过没有」：判据在 `DataPage._start_macro`
        和库里那两个时间戳上，这里再判一遍就多一份会分叉的判据。
        组合页只负责「我发现可能过期了」，跑不跑由数据页的状态机决定（它 `busy()`
        时自己会退出去并写日志）。
        """
        try:
            self.data_page._start_macro(with_edb=bool(with_edb))
        except Exception as exc:            # noqa: BLE001 - 不能因此拦住启动
            self.data_page._log(
                f"起宏观/基本面更新失败（不影响策略启动）：{type(exc).__name__}: {exc}")

    def _on_global_cost_changed(self) -> None:
        """数据页里改了成本档位 / 品种信息：把研究页的下拉对齐，然后重算。"""
        if hasattr(self, "cb_cost"):
            i = self.cb_cost.findData(costs.current())
            if i >= 0:
                self.cb_cost.blockSignals(True)
                self.cb_cost.setCurrentIndex(i)
                self.cb_cost.blockSignals(False)
        self._sync_cost_controls()
        if self.market == "cn":
            self._apply_cost(self.cfg)
        self._schedule(immediate=True)

    def _on_market_changed(self) -> None:
        mk = self.cb_market.currentData()
        if mk == self.market:
            return
        self.market = mk
        self.store = self.stores[mk]
        info = MARKETS[mk]
        self._stop_study_live()
        if hasattr(self, "chk_short"):
            self.chk_short.blockSignals(True)
            self.chk_short.setChecked(bool(info["allow_short"]))
            self.chk_short.blockSignals(False)
        if hasattr(self, "chk_no_long"):
            # 换市场等于换一条新策略的方向：禁止做多回到默认的「不勾」
            self.chk_no_long.blockSignals(True)
            self.chk_no_long.setChecked(False)
            self.chk_no_long.blockSignals(False)
            self.chk_no_long.setEnabled(bool(info["allow_short"]))
        self.cfg = self._new_cfg(info)
        self.lbl_sub.setText(info["sub"])
        self._sync_data_page()
        self._fill_symbols()
        # 切换大类后因子列表要重建：展期/期权/持仓量只在期货上有，
        # A 股切到期货时要加回来，反之要隐掉。
        # **一个都不能漏**：漏掉的那个会留着上一个市场的因子，用户看到的
        # 就是「期货里能选 A 股因子」—— 截面策略的「先筛品种池」下拉就是
        # 这么漏过一次。
        if hasattr(self, "cb_fsingle"):
            self._fill_single_combo()
            self._fill_tfactor_combo()
            self._fill_multi_table()
        # 规则策略下拉也要按市场重填：`a_vol_breakout` 这类只标了 cn_stock 的
        # 策略，切到期货之后还留在下拉里就是「选了必报错」
        if hasattr(self, "cb_strategy"):
            self._fill_strategy_combo()
        if hasattr(self, "cb_pool_factor"):
            self._fill_factor_combo(self.cb_pool_factor, "log_amount_20")
        # 触发因子也得重填：期货上的展期 / 期权因子在美股上算不出来，留着就是
        # 一个「选了但没数据」的触发源 —— 决策点会变成 0，看起来像策略坏了
        if hasattr(self, "cb_trig1"):
            self._fill_factor_combo(self.cb_trig1, "mom_20",
                                    empty="（不用触发因子）")
            self._fill_factor_combo(self.cb_trig2, "vol_20",
                                    empty="（不用第二个因子）")
            self._sync_trigger_src()
        self._sync_period_controls()
        self._sync_cost_controls()      # 美股没有这一组，期货才显示
        if not self.store.items:
            if mk == "us":
                cmd = "python download.py"
            elif mk == "cn_stock":
                cmd = "python download_stock_tq.py --periods 1d"
            else:
                cmd = "python download_futures.py"
            self.lbl_status.setText(f"{info['label']} 本地无数据，请先运行 {cmd}")
            return
        self._schedule(immediate=True)

    # ---------------------------------------------------------- 周期
    def _period(self) -> str:
        if not hasattr(self, "cb_period"):
            return PERIOD_1D
        return self.cb_period.currentData() or PERIOD_1D

    def _sync_period_controls(self, fallback: bool = False) -> None:
        """美股没有分钟数据，周期锁在日线；期货按品种实际下载情况标注。"""
        if not hasattr(self, "cb_period"):
            return
        # 策略周期一改，「第一步因子周期」里和它相同的那一项就要跟着灰/亮
        self._sync_step1_period_items()
        if self.market == "us":
            self.cb_period.blockSignals(True)
            idx = self.cb_period.findData(PERIOD_1D)
            self.cb_period.setCurrentIndex(max(idx, 0))
            self.cb_period.setEnabled(False)
            self.cb_period.blockSignals(False)
            self.lbl_period.setText("美股只有日线")
            return
        self.cb_period.setEnabled(True)
        self._sync_period_hint(fallback)
        self._sync_contract_picker()

    def _sync_period_hint(self, fallback: bool = False) -> None:
        """在当前下拉项上标出「已下载 / 未下载」，避免选到空周期一脸问号。

        `fallback=True`（启动、换市场、换品种）时，当前周期一根都没有就自动退到
        Tushare 日线。包内自带 96 个品种的日线，新装用户没有天勤分钟库，首屏
        不该是「一张空白图 + 先跑 download_tq.py」。**用户手动选周期时不退**
        （`fallback=False`），否则他刚点开 5m 就被弹回日线，看着像下拉框坏了。
        """
        if self.market == "us" or not hasattr(self, "cb_period"):
            return
        key = self.cb_symbol.currentData() if hasattr(self, "cb_symbol") else None
        cur = self._period()
        switched = ""
        if fallback and key and cur != PERIOD_1D and not self.store.has_period(key, cur):
            # 用 get() 而不是猜文件名：日线走的是另一条读取路径（复权 + 换月拼接），
            # 只有它真的读得出来才值得切
            if self.store.get(key, PERIOD_1D) is not None:
                i = self.cb_period.findData(PERIOD_1D)
                if i >= 0:
                    self.cb_period.blockSignals(True)
                    self.cb_period.setCurrentIndex(i)
                    self.cb_period.blockSignals(False)
                    switched = PERIOD_LABEL.get(cur, cur)
                    cur = PERIOD_1D
        miss = []
        for i in range(self.cb_period.count()):
            p = self.cb_period.itemData(i)
            base = PERIOD_LABEL.get(p, p)
            ok = True if (key is None or p == PERIOD_1D) else self.store.has_period(key, p)
            self.cb_period.setItemText(i, base if ok else f"{base}（未下载）")
            if not ok:
                miss.append(p)
        if switched:
            self.lbl_period.setText(f"{switched} 数据还没下载，已切到日线")
        elif cur != PERIOD_1D and not (key and self.store.has_period(key, cur)):
            src = tqdata.source_period(cur)
            self.lbl_period.setText(
                f"{PERIOD_LABEL.get(cur, cur)} 数据还没下载：\n"
                f"python download_tq.py --main {src} --symbols ..."
            )
        elif miss:
            self.lbl_period.setText(
                f"行情已覆盖 {len(GUI_PERIODS) - len(miss)}/{len(GUI_PERIODS)} 个周期")
        else:
            self.lbl_period.setText("")

    def _on_period_changed(self) -> None:
        self._stop_study_live()
        self._sync_period_hint()
        self._sync_sfilter_combo()
        was_contract = bool(getattr(self, "contract_pick", None)
                            and self.contract_pick.contract())
        self._sync_contract_picker()
        if was_contract:
            # 刚才在看合约，换周期后清单重填、回到主连 —— 图必须跟着换，
            # 不然左边写着「主连」，右边还是上一张合约的 K 线
            self.run_analysis()
            return
        self._schedule(immediate=True)

    def _on_symbol_changed(self) -> None:
        self._stop_study_live()
        self._sync_sfilter_combo()
        # 每个品种下载到的周期不一样，换品种必须重标一次下拉项；
        # 新品种没有当前周期就退到日线（同启动，别让用户面对空图）
        self._sync_period_hint(fallback=True)
        was_contract = bool(getattr(self, "contract_pick", None)
                            and self.contract_pick.contract())
        self._sync_contract_picker()    # 合约清单跟着品种换，并回到主连
        self._sync_cost_controls()      # tick / 手续费跟着品种走
        if was_contract:
            self.run_analysis()         # 同 `_on_period_changed`：图要跟着回主连
            return
        self._schedule()

    # ---------------------------------------------------- 合约层
    def _sync_contract_picker(self) -> None:
        """换品种 / 换周期时重填合约清单。

        **必须挡信号**：`set_symbol` 会回到「主连」，那一下发 `changed` 的话
        就地在 `_on_symbol_changed` 里又调一次 `_schedule(immediate=True)`，
        一次换品种跑两遍回测。
        """
        pick = getattr(self, "contract_pick", None)
        if pick is None:
            return
        # A 股的「按条件选股」入口跟着市场走：期货只有 78 个品种，勾选框就够
        if hasattr(self, "btn_stock_pick"):
            self.btn_stock_pick.setVisible(self.market == "cn_stock")
        # 美股没有合约层，藏起来比摆一个空下拉诚实
        pick.setVisible(self.market == "cn")
        if self.market != "cn":
            return
        sym, ex = self._key_parts(self.cb_symbol.currentData() or "")
        pick.blockSignals(True)
        try:
            pick.set_symbol(sym, ex, self._period())
        finally:
            pick.blockSignals(False)

    def _on_contract_changed(self) -> None:
        """合约层变了。

        - 主连：什么都不变，走正常那条回测
        - 具体合约 / 期权合约：**只画 K 线**，不跑策略、不算因子、不出绩效
        """
        pick = getattr(self, "contract_pick", None)
        if pick is None or getattr(self, "_booting", False):
            return
        if not pick.contract():
            # 回到主连。选合约是「我要看这一条」的明确动作，回主连同样是 ——
            # 都直接重算，不守「改参数自动回测」那个偏好，否则图会停在合约上，
            # 左边却写着「主连」
            self.run_analysis()
            return
        # 选合约是「我要看这一条」的明确动作，不该被「手动模式」拦下来
        self._show_single_view()
        self._stop_study_live()
        # 合约是**一个**具体品种，谈不上组合。勾着的多品种会让按钮写着
        # 「已选 N 个」、图上却只有一条合约，互相打架 —— 直接清掉
        if self.sym_pick.selected():
            self.sym_pick.blockSignals(True)
            self.sym_pick.clear()
            self.sym_pick.blockSignals(False)
            if hasattr(self, "lbl_pick"):
                self.lbl_pick.setText("")
        self.run_analysis()

    def _open_stock_pick(self) -> None:
        """A 股按条件选股 → 直接灌进多品种勾选。

        不新造一套「品种池」状态：`sym_pick` 已经是所有下游（多品种回测、
        截面、组合）读的唯一来源，选股结果塞进它，后面全都不用改。
        """
        if self.market != "cn_stock":
            return
        from gui.stock_picker import StockPickDialog

        dlg = StockPickDialog(self.sym_pick.selected(), self)
        with self._modal_guard(dlg):
            if dlg.exec() != dlg.Accepted:
                return
            keys = dlg.selected()
        if not keys:
            self.lbl_status.setText("没选中任何股票")
            return
        # 挡信号：`set_selected` 会发 changed，那一下会触发一次完整回测，
        # 而我们紧接着还要手动跑一次，等于跑两遍
        self.sym_pick.blockSignals(True)
        try:
            self.sym_pick.set_selected(keys)
        finally:
            self.sym_pick.blockSignals(False)
        self._on_pick_changed()
        self.lbl_status.setText(f"已选 {len(keys)} 只股票进品种池")

    def _open_option_quote(self) -> None:
        """开 T 型报价窗。选中一档之后交给合约层，走它那条「只画 K 线」的路。

        **不在这个函数里直接画图**：合约层是唯一知道「当前周期 / 成本口径 /
        品种乘数」的地方，绕过它自己画，换周期、换品种之后就会有一堆状态对不上。
        能对齐就对齐；对不齐（期权库里找不到那个合约）才自己兜底画一次。
        """
        if self.market != "cn":
            self.lbl_status.setText("期权库只有国内品种")
            return
        from gui.option_dialog import OptionQuoteDialog

        sym, _ex = self._key_parts(self.cb_symbol.currentData() or "")
        dlg = OptionQuoteDialog(self, variety=sym)
        dlg.picked.connect(self._on_option_picked)
        with self._modal_guard(dlg):
            dlg.exec()

    def _on_option_picked(self, contract: str) -> None:
        pick = getattr(self, "contract_pick", None)
        if pick is not None and pick.select_option(str(contract)):
            return                      # 合约层会发 changed，剩下的它自己走
        # 对不齐（品种下拉里没有这个期权品种、或者库里缺这条链的元信息）：
        # 图还是要给出来，不能因为界面同步失败就什么都不显示
        from ttrade import optchain as OC

        df = OC.contract_bars(str(contract), self._period())
        if df is None or df.empty:
            self._clear_chart(f"{contract} 在本地没有 {self._period()} 数据")
            return
        self._show_single_view()
        self._show_contract(str(contract), df, is_opt=True)

    def _contract_df(self, contract: str) -> pd.DataFrame:
        """按选中的合约取 K 线。

        **不走 `DataStore` 缓存**：那个缓存只有 6 条，合约有几十万个，
        点两下就把主连挤出去了。合约是单条查询，读一次几十毫秒。
        """
        period = self._period()
        if self.contract_pick.mode() == ContractPicker.MODE_OPTION:
            from ttrade import optfetch as OF

            df = OF.load_contract(contract, period)
        else:
            from ttrade import tqstore as S

            sym, ex = self._key_parts(self.cb_symbol.currentData() or "")
            df = S.load_contracts(sym, ex, period, contract)
            df = df.drop(columns=["contract"], errors="ignore")
        if df is None or df.empty:
            return pd.DataFrame()
        return df.set_index("dt").sort_index()

    def _range_ctx(self) -> dict:
        """ViewCtx 的区间三件套。标题里的「近 N 年 / 起止日」从这儿来。"""
        years, start, end = self.cb_range.value()
        return {"range_years": years or None, "bt_start": start, "bt_end": end}

    def _window_config(self):
        """研究页的回测与实时合并共用当前区间、因子过滤和标准化单位。"""
        from types import SimpleNamespace

        active = self.family in (FAMILY_FACTOR, FAMILY_CROSS) or self._filter_active()
        return SimpleNamespace(**self._range_ctx(), family=self.family,
                               factor_mode="multi" if active else "",
                               factor_cfg=self._factor_cfg() if active else None)

    def _sync_range(self, cfg):
        """把区间控件的当前值写进配置（回测和看图的唯一入口）。

        不让调用点各自读 `currentData()`：加了自定义起止日后，三档区间的判据
        只能在 `replay.range_of()` 一处，控件这边只负责收集 `(years, start, end)`。
        """
        cfg.range_years, cfg.bt_start, cfg.bt_end = self.cb_range.value()
        return cfg

    def _show_contract(self, contract: str, df: pd.DataFrame,
                       is_opt: bool | None = None) -> None:
        """合约 K 线收尾：仓位/成本口径照旧，但不出策略信号。

        `is_opt` 默认从合约层读；T 型报价那条路可能对不齐控件，得自己传。
        """
        if is_opt is None:
            is_opt = self.contract_pick.mode() == ContractPicker.MODE_OPTION
        label = f"{contract}（{'期权' if is_opt else '合约'}）"
        self._sync_range(self.cfg)
        df = replay.window_of(df, self._window_config())
        self.cfg.bars_per_year = bars_per_year(df.index)
        self._apply_sizing(self.cfg)
        if self.market == "cn":
            self._apply_cost(self.cfg)
            item = self._current_item()
            si = symbols_info.info(item.get("symbol", ""), item.get("exchange", ""))
            self.cfg.multiplier = float(si.get("mult") or 0) or 1.0
            self.cfg.margin_rate = float(si.get("margin") or 0) or 0.1

        self.df_raw = df
        self.df_sig = None
        self.res = None
        self.bh = None
        self.factor_outcome = None
        self._strategy_label = label

        note = (
            f"{contract}　{df.index[0]:%Y-%m-%d} → {df.index[-1]:%Y-%m-%d}"
            f"（{len(df)} 根）\n"
            "合约有到期日、曲线是断的，**只画 K 线** —— 回测、因子、绩效"
            "都要回「主连」。"
        )
        self.view.show_bars(df, self._view_ctx(label), note)
        self.lbl_status.setText(note)
        # 让 Agent 那边知道用户现在看的是哪个合约，省得它再问一遍
        self._publish(note, True)

    def _on_data_updated(self) -> None:
        """组合页补完数据：重建这一市场的 DataStore 并重算当前这张图。

        `rerun=True` 是**故意绕过**「改参数自动回测」那个偏好的：数据刚补进来，
        图上还是补之前那一段，不重算就是「补了跟没补一样」。
        """
        self._reload_store(self.market, rerun=True)

    def _reload_store(self, market: str, rerun: bool = False) -> None:
        """重建该市场的 DataStore（清掉 DataFrame 缓存），保留当前选中的标的。"""
        self.stores[market] = DataStore(market)
        for i in range(self.cb_market.count()):
            mk = self.cb_market.itemData(i)
            if mk == market:
                self.cb_market.setItemText(
                    i, f"{MARKETS[mk]['label']}（{len(self.stores[mk].items)} 个标的）"
                )
        if market != self.market:
            return
        keep = self.cb_symbol.currentData()
        self.store = self.stores[market]
        self._fill_symbols()
        idx = self.cb_symbol.findData(keep)
        if idx >= 0:
            self.cb_symbol.blockSignals(True)
            self.cb_symbol.setCurrentIndex(idx)
            self.cb_symbol.blockSignals(False)
        if rerun:
            self.run_analysis()
        else:
            self._schedule(immediate=True)

    def _on_strategy_changed(self) -> None:
        key = self.cb_strategy.currentData()
        spec = STRATEGIES[key]
        self.lbl_desc.setText(spec.desc)
        self._rebuild_params(spec)
        self._auto_size_for(key)
        self._schedule(immediate=True)

    def _auto_size_for(self, key: str) -> None:
        """选了「按止损金额定仓」的策略，就把它切成那个口径。

        这些策略的止损距离写在**策略参数**里（`atr_n` × `stop_mult`），手数再用
        「资金分配 / 固定手数」定，等于风险大小交给运气 —— 同一个止损距离下，
        本金 100 万和 50 万下的「每笔亏多少钱」差一倍。

        只在用户**没手动改过**仓位口径时自动切：手动选过「资金分配」就尊重他的
        选择，不每次切策略都把它拨回去。恢复配置（`_booting`）期间也不动 ——
        那时候下面会按存档里的值灌一遍。
        """
        if getattr(self, "_booting", False) or getattr(self, "_size_user", False):
            return
        if key not in getattr(SStore, "RISK_SIZED", set()):
            return
        idx = self.cb_size.findData("risk")
        if idx < 0 or self.cb_size.currentIndex() == idx:
            return
        self._sizing_auto = True
        try:
            self.cb_size.setCurrentIndex(idx)
        finally:
            self._sizing_auto = False
        self._sync_size()

    def _rule_reverse(self) -> bool:
        """「反向交易」有没有勾上。只有规则族用得上，其它族一律 False。"""
        if self.family != FAMILY_RULE:
            return False
        w = getattr(self, "chk_reverse", None)
        return bool(w is not None and w.isChecked())

    # ---------------------------------------------------------- 策略族 / 因子面板
    def _filter_active(self) -> bool:
        """规则策略是否启用了因子过滤。"""
        return self.family == FAMILY_RULE and self.chk_filter.isChecked()

    def _strategy_filter_active(self) -> bool:
        """规则策略是否启用了「按策略过滤」。和因子过滤互斥。"""
        return (self.family == FAMILY_RULE
                and hasattr(self, "chk_sfilter")
                and self.chk_sfilter.isChecked())

    def _sync_sfilter_combo(self, want_sid: str = "") -> None:
        """只把策略库里**同品种 + 周期 ≥ 当前**的策略填进参考策略下拉框。

        `want_sid` 用于载入配置时保住原来的选择；候选变了（换品种 / 换周期）
        就不声不响清掉旧选择，免得跑出一条跟界面完全不符的曲线。
        """
        cb = getattr(self, "cb_sfilter", None)
        if cb is None:
            return
        key = self.cb_symbol.currentData() or ""
        period = self._period()
        try:
            lib = SStore.library_view()
        except Exception:                           # noqa: BLE001 - 库坏了不挡界面
            lib = []
        cands = sfilter.candidates(lib, key, period) if key else []
        cur = str(want_sid or cb.currentData() or "")
        cb.blockSignals(True)
        cb.clear()
        cb.addItem("（请先选一条参考策略）", "")
        for c in cands:
            cb.addItem(f"{c.title()}｜{c.period}", c.sid)
        idx = cb.findData(cur) if cur else -1
        cb.setCurrentIndex(idx if idx >= 0 else 0)
        cb.blockSignals(False)
        if hasattr(self, "lbl_sfilter_hint"):
            self.lbl_sfilter_hint.setText(
                f"当前 {key or '未选标的'} · {tqdata.PERIOD_LABEL.get(period, period)}："
                f"库中匹配 {len(cands)} 条（同品种、周期 ≥ 本策略，只在开仓时核对持仓方向）")

    def _strategy_filter_cfg(self):
        """当前选中的参考策略配置；没选中返回 None。"""
        sid = (self.cb_sfilter.currentData()
               if hasattr(self, "cb_sfilter") else "")
        return SStore.find_library(sid) if sid else None

    def _factor_mode(self) -> str:
        """当前生效的因子模式。过滤时取过滤方式，否则取因子策略模式。"""
        if self._filter_active():
            return self.cb_filter_mode.currentData() or "single"
        return self.cb_fmode.currentData() or "single"

    def _on_family_changed(self) -> None:
        self.family = self.cb_family.currentData() or FAMILY_RULE
        if self.family != FAMILY_CROSS:
            # 切走之后还在后台跑的那条截面回测不该再把结果挂回来
            self._cancel_cross_worker()
        self._sync_family_panels()
        # 手动切到截面就把配置窗开出来：参数都搬进窗里了，侧边栏只剩一个按钮，
        # 不开窗的话用户面对的是「界面怎么变空了」。灌配置时不弹 —— 开机就蹦一
        # 个窗出来会挡住首屏
        if self.family == FAMILY_CROSS and not getattr(self, "_booting", False):
            self._open_cross_setup()
        self._schedule(immediate=True)

    def _sync_family_panels(self) -> None:
        """按策略族切换左边那几块面板，截面时把参数面板借进两步弹窗。

        截面策略的参数全在弹窗里（`gui/cross_dialog.py`），侧边栏只留一个按钮和
        一段摘要。截面**总是**要用因子（强弱靠它排），所以截面因子那一块也跟着
        借过去；时序腿选了规则策略时，规则面板一起借到第二步。

        借和还都走 `_lend` / `_recall`：QWidget 只能有一个父，搬过去就得从侧边栏
        布局里摘掉，还回来要插回原位。
        """
        fam = self.family
        is_rule = fam == FAMILY_RULE
        is_factor = fam == FAMILY_FACTOR
        is_cross = fam == FAMILY_CROSS
        # 时序腿只在「选品种」模式下存在。截面对冲没有单腿进出场这回事
        mode = self._cross_mode()
        timing = self._timing_family() if (is_cross and mode == "select") else ""

        self.box_cross.setVisible(is_cross)
        if is_cross:
            self._lend(self.box_factor, self.cross_factor_host)
            self._lend(self.box_fsel, self.cross_factor_host)
            # 因子参数整块去**第二步**（不是第一步）：它管的是「分数怎么变成
            # 仓位」，不是「选哪些品种」。截面对冲时右栏只有腿数和分钱，把它
            # 放过去正好（用户 2026-11-23 提的）。
            self._lend(self.box_fparams, self.cross_fparam_host)
            if timing == "rule":
                self._lend(self.box_rule, self.cross_timing_host)
            else:
                # 还回侧边栏只是「放回原位」，不代表要显示 —— 对冲模式下这块
                # 面板没有意义，留在侧边栏里会让人以为它管着对冲的进出场
                self._recall(self.box_rule)
                self.box_rule.setVisible(False)
            # 因子过滤是规则策略专用，截面上没有它的位置
            self._recall(self.box_filter)
            self.box_filter.setVisible(False)
        else:
            # **按原位升序**还回去：先还 index 小的，后面的位置才对得上。
            # 乱序还的话，插回去的位置会被前面那几次插入挤偏，侧边栏顺序就乱了
            for w in sorted(self._panel_slots, key=lambda x: self._panel_slots[x][1]):
                self._recall(w)
            self.box_rule.setVisible(is_rule)
            self.box_factor.setVisible(is_factor)
            self.box_filter.setVisible(is_rule)
            # 反向开关只对规则族有意义；规则面板借去当截面的时序腿时要藏起来 ——
            # 那条腿没有「反向」这个配置项，露出来会让人以为勾了会生效
            self.chk_reverse.setVisible(is_rule)

        self.cross_dlg.set_mode(mode, timing)
        self._sync_cross_controls()
        self._sync_sfilter_combo()
        self._sync_factor_panel()

    def _timing_family(self) -> str:
        """截面「选品种」模式下的时序策略类型。"""
        if not hasattr(self, "cb_timing"):
            return "rule"
        return self.cb_timing.currentData() or "rule"

    def _cross_mode(self) -> str:
        """截面模式：hedge（多强空弱）/ select（选品种 + 时序）。"""
        if not hasattr(self, "cb_cross_mode"):
            return "hedge"
        return self.cb_cross_mode.currentData() or "hedge"

    def _cross_reb_unit(self) -> str:
        """调仓间隔的单位：bar / day / month。"""
        if not hasattr(self, "cb_cross_reb_unit"):
            return "bar"
        return self.cb_cross_reb_unit.currentData() or "bar"

    def _cross_scope(self) -> str:
        """资金分配范围：pooled（多空合并，默认）/ legs（多空各半仓）。"""
        if not hasattr(self, "cb_cross_scope"):
            return "pooled"
        return self.cb_cross_scope.currentData() or "pooled"

    def _sync_step1_period_items(self) -> None:
        """把「和策略周期一样」的那一项灰掉。

        选了等于没选（`_run_cross` 里 `p1 != period` 才另取数据），灰掉比让用户
        选完发现结果没变要诚实。策略周期改了之后原来那项也可能变成同周期，这时
        顺手退回「跟随策略周期」，免得界面上写着「日线」、实际按 5 分钟在算。

        **第一步和第二步各一份、互不影响**（用户 2026-11-23 要求两者独立）。
        """
        self._sync_period_combo(getattr(self, "cb_step1_period", None))
        self._sync_period_combo(getattr(self, "cb_step2_period", None))

    def _sync_period_combo(self, cb) -> None:
        """一个「跟随策略周期 / 具体周期」下拉的灰项 + 同步。"""
        if cb is None:
            return
        cur = self._period()
        model = cb.model()
        if model is not None:
            for i in range(cb.count()):
                it = model.item(i)
                if it is None:
                    continue
                data = cb.itemData(i)
                # 第 0 项是「跟随策略周期」，永远可用
                it.setEnabled(not data or data != cur)
        if (cb.currentData() or "") == cur:
            cb.blockSignals(True)
            cb.setCurrentIndex(0)
            cb.blockSignals(False)

    def _step1_period(self) -> str:
        """第一步（筛池）用哪个周期的因子。空串 = 跟随策略周期。"""
        if not hasattr(self, "cb_step1_period"):
            return ""
        return self.cb_step1_period.currentData() or ""

    def _step2_period(self) -> str:
        """第二步（截面因子排名 / 分强弱）用哪个周期的因子。空串 = 跟随策略周期。"""
        if not hasattr(self, "cb_step2_period"):
            return ""
        return self.cb_step2_period.currentData() or ""

    def _sync_cross_reb(self, hedge: bool) -> None:
        """调仓间隔那一行的单位和提示。

        **选品种模式不提供「根」**：那条路换一次就是整篮子重下一遍，5 分钟
        周期上「每 5 根」等于 25 分钟重下一次，成本能把收益全吃掉。按交易日 /
        月给，回测时再按数据密度折成根数（一天可能是 48 根也可能是 68 根，
        写死根数在不同品种上对不齐）。对冲模式仍然按根 —— 多空两侧同时换一次，
        换手本来就低。

        换模式时把选中的单位带过去（带不过去就落到该模式的第一个），
        中间 `blockSignals` 一下：清空 / 重填会连发好几次 `currentIndexChanged`，
        每次都去重算摘要没必要。
        """
        if not hasattr(self, "lbl_cross_reb"):
            return
        allow_bar = bool(hedge)
        if getattr(self, "_reb_allow_bar", None) != allow_bar:
            self._reb_allow_bar = allow_bar
            cur = self.cb_cross_reb_unit.currentData()
            self.cb_cross_reb_unit.blockSignals(True)
            self.cb_cross_reb_unit.clear()
            if allow_bar:
                self.cb_cross_reb_unit.addItem("根", "bar")
            self.cb_cross_reb_unit.addItem("交易日", "day")
            self.cb_cross_reb_unit.addItem("个月", "month")
            idx = self.cb_cross_reb_unit.findData(cur)
            self.cb_cross_reb_unit.setCurrentIndex(max(0, idx))
            self.cb_cross_reb_unit.blockSignals(False)

        n = int(self.sp_cross_reb.value())
        unit = self._cross_reb_unit()
        if unit == "month":
            head = f"调仓间隔：每 {n} 个月。"
            tail = "一个月按 21 个交易日折算，再按数据的实际密度换成根数。"
        elif unit == "day":
            head = f"调仓间隔：每 {n} 个交易日。"
            tail = "回测时按数据的实际密度换成根数（5 分钟周期约 48 根一天）。"
        else:
            head = f"调仓间隔：每 {n} 根 K 线。"
            tail = "5 分钟周期约 48 根一个交易日，48 根≈1 天。"
        self.lbl_cross_reb.setText(head + tail)
        self.sp_cross_reb.setToolTip(
            "调仓间隔的**数量**，单位在右边（根 / 交易日 / 个月）。\n"
            "间隔越短换手越高，成本吃掉的越多。")
        self.cb_cross_reb_unit.setToolTip(
            "根：按 K 线根数（只有截面对冲用）。\n"
            "交易日 / 个月：按天数给，回测时按实际密度换算成根数\n"
            "（不同品种夜盘时长不同，一天可能是 48 根也可能是 68 根）。")

    def _pool_reb(self) -> tuple[int, str]:
        """筛品种频率：(数量, 单位)。单位只有 day / month。"""
        if not hasattr(self, "sp_pool_reb"):
            return 1, "day"
        n = max(1, int(self.sp_pool_reb.value()))
        unit = self.cb_pool_reb_unit.currentData() or "day"
        return n, ("month" if unit == "month" else "day")

    def _sync_pool_reb(self) -> None:
        """筛品种频率那一行的提示。

        和调仓频率分开说清楚：**筛池**决定「谁有资格进场」，**调仓**决定「多久
        换一次仓」。两个都按交易日/月给，但语义完全不同 —— 筛池不动的时候，
        池外的品种这一段连排名都不参与，哪怕它这几天变强了也进不来。
        """
        if not hasattr(self, "lbl_pool_reb"):
            return
        n, unit = self._pool_reb()
        if unit == "month":
            head = f"筛品种频率：每 {n} 个月重排一次池。"
            tail = "一个月按 21 个交易日折算。间隔内沿用上一次的池。"
        else:
            head = f"筛品种频率：每 {n} 个交易日重排一次池。"
            tail = "间隔内沿用上一次的池（池外的品种这一段不参与排名）。"
        self.lbl_pool_reb.setText(head + tail)

    def _cross_leverage(self) -> float | None:
        """截面组合的名义敞口倍数（按「仓位」那一组控件算）。

        `unit` 就是 1 倍；`capital` 是「资金分配比例 ÷ 保证金率」，取池子里
        各品种保证金率的中位数；`fixed` / `risk` 定不出「占权益多少」，返回
        None（引擎那边也按 1 倍算）。
        """
        mode = (self.cb_size.currentData() if hasattr(self, "cb_size") else "unit") or "unit"
        if mode != "capital":
            return 1.0
        pct = float(self.sp_capital.value()) / 100.0
        margins = []
        for key in (self._multi_symbols() or []):
            sym, _, ex = key.rpartition("_")
            try:
                m = float(symbols_info.info(sym, ex).get("margin") or 0.0)
            except Exception:  # noqa: BLE001
                m = 0.0
            margins.append(m if m > 0 else 0.1)
        if not margins:
            return pct / 0.1
        margins.sort()
        return pct / margins[len(margins) // 2]

    def _sync_cross_controls(self) -> None:
        """截面面板的提示：够不够品种、这一组参数大概持几条腿。"""
        if not hasattr(self, "cb_cross_mode"):
            return
        sel = self._multi_symbols()
        mode = self._cross_mode()
        hedge = mode == "hedge"
        # 「时序策略」只对选品种模式有意义，截面对冲没有单腿进出场这回事
        on = self.family == FAMILY_CROSS and mode == "select"
        self.grp_timing.setVisible(on)
        timing_factor = on and self._timing_family() == "factor"
        for w in (self.lbl_tfactor, self.cb_tfactor):
            w.setVisible(timing_factor)
        # 多空腿数只对冲模式用：选品种模式下方向由时序信号逐品种给，
        # 「多最强的 X%、空最弱的 Y%」不适用
        self.grp_legs.setVisible(hedge)
        # 只做多时没有空头腿，那个百分比控件摆着只会让人以为它有用
        self.sp_cross_bot.setVisible(not self.cfg.long_only)
        # 分档只在「资金分配＝分档」时才有意义，其余档位下摆着是个摆设
        tier_on = (self.cb_cross_w.currentData() == "tier")
        self.row_tiers.setVisible(tier_on)
        # 池过滤两种模式都能用：对冲是「池内多强空弱」，选品种是「池内全进时序腿」
        self.row_pool.setVisible(self.chk_pool.isChecked())
        # 筛池频率跟着「先筛品种池」的开关走：没开筛池就没有频率这回事
        for w in (self.row_pool_reb, self.lbl_pool_reb):
            w.setVisible(self.chk_pool.isChecked())
        self._sync_pool_reb()
        ml_on = self.factor_mode == "ml"
        for w in (self.lbl_label, self.cb_label):
            w.setVisible(ml_on)
        self._sync_cross_reb(hedge)
        self._sync_step1_period_items()
        # 参数都搬进弹窗了，侧边栏这一段是唯一的「一眼看见」的地方
        if hasattr(self, "lbl_cross_sum"):
            self.lbl_cross_sum.setText(self._cross_summary())
        if self.family != FAMILY_CROSS:
            return
        n = len(sel)
        # 池过滤之后腿数是按**池内**品种算的，提示里要跟着缩，否则用户看到
        # 「10 个品种多 2 个」，跑出来只有 1 个，会以为算错了
        n_pool = n
        pool_note = ""
        if self.chk_pool.isChecked() and n:
            n_pool = max(cross_engine.MIN_CROSS,
                         int(round(n * float(self.sp_pool_pct.value()) / 100.0)))
            pool_note = f"第一步筛完剩约 {n_pool} 个，"
        if n < cross_engine.MIN_CROSS:
            text = (f"截面策略至少要 {cross_engine.MIN_CROSS} 个品种，现在选了 {n} 个。"
                    "在「多品种回测」里勾一下（同一个周期、同一个市场）。")
        elif hedge:
            pct_l = float(self.sp_cross_pct.value())
            pct_s = float(self.sp_cross_bot.value())
            legs_l = max(1, int(round(n_pool * pct_l / 100.0)))
            legs_s = max(1, int(round(n_pool * pct_s / 100.0)))
            text = (pool_note + f"每次调仓多最强的 {legs_l} 个、"
                    + ("只做多。" if self.cfg.long_only else f"空最弱的 {legs_s} 个。")
                    + f"多空合在一起按{self.cb_cross_w.currentText()}分钱（两边不必等值）。")
        else:
            text = (pool_note + f"池内 {n_pool} 个品种各分 1/{n_pool}，"
                    "由时序策略决定每个品种是多是空还是空仓。"
                    "没出信号的那几只，那部分钱留现金（不会加到别的品种上）。"
                    f"再按{self.cb_cross_w.currentText()}分钱。"
                    "\n截面是**一个**账户：权重每根都拉回目标，个别品种亏光不会"
                    "把组合亏穿。「多品种回测」是 N 个独立账户各 10 万再取平均，"
                    "个别品种亏光就少一份本金 —— 同样的品种、同样的时序策略，"
                    "两条曲线本来就不会一样。")
        # 侧边栏和弹窗第二步各显示一份：一个在窗里调参数时看，一个不开窗时看
        self.lbl_cross_hint.setText(text)
        self.lbl_cross_preview.setText(text)

    def _reb_text(self) -> str:
        """调仓间隔的人话：「每 5 根」/「每 5 个交易日」/「每 3 个月」。"""
        n = int(self.sp_cross_reb.value())
        unit = self._cross_reb_unit()
        if unit == "month":
            return f"每 {n} 个月"
        if unit == "day":
            return f"每 {n} 个交易日"
        return f"每 {n} 根"

    def _cross_summary(self) -> str:
        """侧边栏那段摘要：不开弹窗也知道现在配的是什么。

        参数全搬进弹窗之后，侧边栏只剩一个按钮 —— 不补这段的话，用户切到截面
        策略会看到一块空白，不知道自己上次配的是什么，只能挨个开窗确认。
        """
        n = len(self._multi_symbols())
        mode = self._cross_mode()
        head = "截面对冲" if mode == "hedge" else "截面选品种 + 时序"
        lines = [f"{head} · {n} 个品种 · {self._reb_text()}调仓"]

        fm = self.cb_fmode.currentData() or "multi"
        if fm == "single":
            fac = self.cb_fsingle.currentText()
            if self.chk_frev.isChecked():
                fac += "（反转）"
        elif fm == "ml":
            fac = f"机器学习（{self.cb_fmodel.currentText()}）"
        else:
            names = [factors.spec_label(k) for k in self._selected_factor_keys()]
            fac = "、".join(names[:3])
            if len(names) > 3:
                fac += f" 等 {len(names)} 个"
        lines.append(f"截面因子：{fac or '（未选）'}")

        if self.chk_pool.isChecked():
            _pn, _pu = self._pool_reb()
            lines.append(f"先筛池：{self.cb_pool_factor.currentText()} 留 "
                         f"{self.sp_pool_pct.value():.0f}%"
                         f"（每 {_pn} {'个月' if _pu == 'month' else '个交易日'}重排）")
        # 跨周期是「同一组参数、两套数据」，不写出来就没法解释两次结果为什么不同
        p1 = self._step1_period()
        p2 = self._step2_period()
        _pn = PERIOD_LABEL.get(self._period(), self._period())
        if p1:
            lines.append(f"第一步因子：{PERIOD_LABEL.get(p1, p1)}（策略 {_pn}）")
        if p2:
            lines.append(f"第二步因子：{PERIOD_LABEL.get(p2, p2)}（策略 {_pn}）")
        # 杠杆：截面原来恒按 1 倍名义额算，和多品种回测（按资金分配 ÷ 保证金）
        # 对不上。现在统一了，摘要里得写出来 —— 不然用户还是不知道为什么
        # 「选 100% 等于没选」时两条曲线不一样
        lev = self._cross_leverage()
        if lev is not None and abs(lev - 1.0) > 0.02:
            lines.append(f"名义敞口：×{lev:.1f}（{self.cb_size.currentText()}）")
        if mode == "select":
            leg = "规则" if self._timing_family() == "rule" else "因子"
            # 选品种模式没有多空两条腿：方向是逐品种的时序信号给的，钱分的是
            # **整个池子**的 1.0，所以这里写「池内」
            lines.append(f"时序腿：{leg} · 池内{self.cb_cross_w.currentText()}")
        else:
            # 腿数只对冲模式有，摘要里得带上 —— 它已经不在第一步面板里了
            _scope_cn = "多空合并" if self._cross_scope() == "pooled" else "多空各半仓"
            lines.append(f"多 {self.sp_cross_pct.value():g}% / "
                         f"空 {self.sp_cross_bot.value():g}% · "
                         f"资金{self.cb_cross_w.currentText()}（{_scope_cn}）")
        return "\n".join(lines)

    def _on_cross_mode_changed(self, *_a) -> None:
        self._sync_family_panels()
        self._schedule(immediate=True)

    def _on_cross_param_changed(self, *_a) -> None:
        self._sync_cross_controls()
        self._schedule()

    def _on_timing_changed(self, *_a) -> None:
        self._sync_family_panels()
        self._schedule(immediate=True)

    def _on_filter_toggled(self, _checked: bool) -> None:
        # 两条过滤通道互斥：勾上因子过滤就把策略过滤放下，免得界面显示一套、
        # 执行层却因为两个字段打架而变成另一套
        if self.chk_filter.isChecked() and self.chk_sfilter.isChecked():
            self.chk_sfilter.blockSignals(True)
            self.chk_sfilter.setChecked(False)
            self.chk_sfilter.blockSignals(False)
        self._sync_sfilter_combo()
        self._sync_factor_panel()
        self._schedule(immediate=True)

    def _on_sfilter_toggled(self, _checked: bool) -> None:
        if self.chk_sfilter.isChecked() and self.chk_filter.isChecked():
            self.chk_filter.blockSignals(True)
            self.chk_filter.setChecked(False)
            self.chk_filter.blockSignals(False)
        self._sync_sfilter_combo()
        self._sync_factor_panel()
        self._schedule(immediate=True)

    def _on_fmode_changed(self) -> None:
        self._sync_factor_panel()
        self._schedule(immediate=True)

    # ---------------------------------------------------------- 权重 / 出场
    def _on_fweight_changed(self) -> None:
        """权重口径变了：只有「不等权」才露出权重列，只有「滚动 IC」才露出间隔。

        「因子与 / 因子或」不设权重，和等权一样把权重列藏起来。
        """
        self._sync_weight_ui()
        self._schedule(immediate=True)

    def _sync_weight_ui(self) -> None:
        mode = (self.cb_fweight.currentData() if hasattr(self, "cb_fweight")
                else "equal") or "equal"
        if hasattr(self, "tbl_fmulti"):
            # 等权模式下摆一列全 1 的权重，只会让人以为调它有用
            self.tbl_fmulti.setColumnHidden(COL_W, mode != "custom")
        if hasattr(self, "row_ic_rebal"):
            self.row_ic_rebal.setVisible(mode == "ic")

    def _on_exit_rules(self) -> None:
        """出场规则弹窗。四种口径的参数 + 独立止损都在里面，侧边栏只留一行摘要。"""
        from gui.exit_dialog import ExitRuleDialog

        dlg = ExitRuleDialog(self.exit_cfg, self)
        # 关掉弹窗后这段代码自己会补一次重算，所以这里 `reschedule=False`
        with self._modal_guard(dlg, reschedule=False):
            if dlg.exec() != QDialog.Accepted:
                # 取消也要补：模态期间用户可能刚改过因子，那次重算被挡掉了
                if self._pending_modal:
                    self._pending_modal = False
                    QTimer.singleShot(0, lambda: self._schedule(immediate=True))
                return
            vals = dlg.values()
        # 全都回到默认（分数出场 + 没开止损 + 各参数默认值）就**清空**，
        # 而不是存一份快照 —— 存下来之后升级改了默认档位，它不会跟着走
        # （品种信息那边同一个道理）
        dflt = (vals.get("exit_mode") == "score"
                and not vals.get("exit_sl")
                and not vals.get("exit_no_score")
                and not vals.get("exit_no_flip")
                and abs(float(vals.get("exit_abs_atr", 2.0)) - 2.0) < 1e-9
                and int(vals.get("exit_box_bars", 20)) == 20
                and abs(float(vals.get("exit_box_buf", 0.0))) < 1e-9
                and int(vals.get("exit_atr_n", 14)) == 14
                and [[float(a), float(b)] for a, b in vals.get("exit_tiers") or []]
                == [[2.0, 2.0], [4.0, 1.2], [6.0, 0.8]])
        self.exit_cfg = {} if dflt else dict(vals)
        self._sync_exit_summary()
        # 🔴 不能在这里同步 `_schedule(immediate=True)`（2026-12-07 崩溃）。
        #
        # 此刻还在 `dlg.exec()` 的**模态嵌套事件循环**里：`accept()` 只是标记退出，
        # 对话框的窗口还没销毁、Qt 的内部状态还没回到外层循环。这时候直接
        # 跑一遍回测 + 重画 matplotlib，等于「在模态收尾途中销毁/重建顶层控件」——
        # 现场 dump 是 `fastfail=7`（CRT 主动 abort），栈上
        # `VCRUNTIME140.dll+0x5a5a`（紧跟 `_CxxThrowException`）+ `Qt6Widgets` +
        # `shiboken6`，正是「C++ 析构/异常跨 Qt↔Python 边界」那一类。
        #
        # 改成一个**0ms 单次定时器**：它排在当前这一轮事件的末尾，等这次
        # `exec()` 彻底返回、模态循环退出之后才跑。用户感知不出差别（本来就是
        # 关掉窗口才看到图），但崩溃窗口没了。
        QTimer.singleShot(0, lambda: self._schedule(immediate=True))

    def _sync_exit_summary(self) -> None:
        from gui.exit_dialog import summarize

        if not hasattr(self, "lbl_fexit"):
            return
        self.lbl_fexit.setText(summarize(self.exit_cfg))
        # 改过就在按钮上留个记号：摘要要读一行才知道，而「我明明设过」是
        # 最常见的困惑
        self.btn_fexit.setText("出场规则… *" if self.exit_cfg else "出场规则…")

    def _on_sparse_toggled(self, on: bool) -> None:
        """稀疏采样开关：只展开/收起参数区，不立刻重算 —— 刚打开时参数还是
        默认值，用户多半要先调阈值。真重算由参数改动触发。"""
        if hasattr(self, "sparse_body"):
            self.sparse_body.setVisible(bool(on))
            self._sync_trigger_src()
        if not on:
            self._schedule(immediate=True)

    def _trigger_keys(self) -> list[str]:
        """稀疏采样的触发因子。两个都可以留空 —— 那就只剩规则那条触发路。"""
        out = []
        for cb in (getattr(self, "cb_trig1", None), getattr(self, "cb_trig2", None)):
            k = cb.currentData() if cb is not None else ""
            if k and k not in out:
                out.append(str(k))
        return out

    def _on_trigger_src_changed(self) -> None:
        """触发源变了：顺手把对应的「反转」勾选框灰掉。

        没有因子触发时「反转因子」什么也反不了，没有规则触发时「反转规则」同理。
        留着一个能勾但不生效的开关，比不给这个开关更让人糊涂。
        """
        self._sync_trigger_src()
        self._schedule()

    def _sync_trigger_src(self) -> None:
        has_f = bool(self._trigger_keys())
        has_r = bool(self.cb_trig_rule.currentData()) if hasattr(
            self, "cb_trig_rule") else False
        for w, on in ((getattr(self, "chk_trig_flip", None), has_f),
                      (getattr(self, "chk_trig_rule_flip", None), has_r)):
            if w is not None:
                w.setEnabled(on)
        btn = getattr(self, "btn_trig_params", None)
        if btn is not None:
            key = self.cb_trig_rule.currentData() or ""
            spec = STRATEGIES.get(key) if key else None
            cur = dict(self.trig_rule_params.get(key) or {}) if spec else {}
            btn.setEnabled(bool(spec is not None and spec.params))
            # 改过参数就在按钮上留个记号：跑出来的样本点跟默认参数不一样，
            # 而提示要悬停才看得见，多数人不会去悬停
            btn.setText("参数 *" if cur else "参数")
            if spec is None:
                btn.setToolTip("先在「规则触发」里选一条规则")
            elif not spec.params:
                btn.setToolTip(f"{spec.label} 没有可调参数")
            elif cur:
                txt = "、".join(f"{param_label(spec, k)} {v:g}"
                                for k, v in cur.items())
                btn.setToolTip(f"{spec.label} 用的是改过的参数：{txt}\n点这里再改")
            else:
                btn.setToolTip(f"设置 {spec.label} 的参数（现在是默认值）")

    def _on_trig_rule_params(self) -> None:
        """规则触发的参数。按规则 key 各存一份，和主策略那组滑杆互不影响。"""
        from gui.info_dialogs import RuleParamsDialog

        key = self.cb_trig_rule.currentData() or ""
        spec = STRATEGIES.get(key) if key else None
        if spec is None:
            self.lbl_status.setText("先在「规则触发」里选一条规则，再设置它的参数")
            return
        if not spec.params:
            self.lbl_status.setText(f"{spec.label} 没有可调参数")
            return
        cur = dict(self.trig_rule_params.get(key) or {})
        rows = []
        for name, dflt in spec.params.items():
            lo, hi, step = spec.param_meta.get(name, (1, 100, 1))
            rows.append((name, param_label(spec, name), lo, hi, step, dflt,
                         cur.get(name, dflt)))
        dlg = RuleParamsDialog(spec.label, rows, self)
        with self._modal_guard(dlg):
            if dlg.exec() != QDialog.Accepted:
                return
            vals = dlg.values()
        # 全都改回默认值：把这一项删掉，而不是存一份「和默认一样」的快照 ——
        # 存下来之后升级改了默认值，它不会跟着走（品种信息那边同一个道理）
        if all(abs(float(vals[k]) - float(v)) < 1e-9
               for k, v in spec.params.items() if k in vals):
            self.trig_rule_params.pop(key, None)
        else:
            self.trig_rule_params[key] = vals
        self._sync_trigger_src()
        # 同 `_on_exit_rules`：别在模态 `exec()` 的收尾里同步跑回测 + 重画图
        QTimer.singleShot(0, lambda: self._schedule(immediate=True))

    def _on_model_changed(self) -> None:
        self._schedule(immediate=True)

    def _sync_factor_panel(self) -> None:
        """按「在做因子策略」还是「在做因子过滤」切换因子面板的标题与可见性。

        两处共用同一套控件：因子策略和因子过滤不可能同时生效，共用能省一半控件，
        而且从策略改成过滤时勾好的因子还在，不用重勾一遍。
        """
        if self.family == FAMILY_CROSS:
            self._sync_cross_factor_panel()
            return
        # 稀疏采样只对**时序** ML 开放：截面那边是所有品种堆成长表，触发信号
        # 得逐品种算再拼起来，语义还没定，先不摆出来
        if hasattr(self, "box_sparse"):
            self.box_sparse.setVisible(False)
        self.factor_mode = self._factor_mode()
        sf_on = self._strategy_filter_active()
        show = (self.family == FAMILY_FACTOR) or self._filter_active()
        # 因子过滤的两个下拉只在「因子过滤」露出；策略过滤的下拉只在
        # 「按策略过滤」露出。两条通道互斥，绝不出现两套控件同时亮着
        self.cb_filter_mode.setVisible(self._filter_active())
        self.cb_filter_when.setVisible(self._filter_active())
        self.box_sfilter.setVisible(sf_on)
        self.box_fsel.setVisible(show)
        if not show:
            return

        filtering = self._filter_active()
        self.lbl_fsel.setText("过滤因子" if filtering else "因子选择")
        single = self.factor_mode == "single"
        self.box_fsingle.setVisible(single)
        # 周期下拉跟着单因子一起显隐：多因子模式下周期在表格里逐行给，
        # 这里再摆一个「当前因子的周期」只会让人以为它管全局
        self.cb_fperiod.setVisible(single)
        self.tbl_fmulti.setVisible(not single)
        self.box_fbtns.setVisible(not single)
        if single:
            self._sync_single_rev()
            # 周期也要跟着刷：多因子表格里每行可以勾好几档，单因子那个下拉只
            # 放得下一档。不刷的话切过来看到的还是上次那一档，而实际用的是这行
            # 现在的第一档 —— 界面和结果对不上
            self._sync_single_period()
        # 权重口径只对「多因子组合」有意义
        if hasattr(self, "box_fweight"):
            self.box_fweight.setVisible(self.factor_mode == "multi")
            self._sync_weight_ui()
        # 出场规则只对「因子策略」生效：因子过滤只做减法（否决 / 延后 / 离场），
        # 仓位还是规则的，套一层 ATR 出场会把规则自己的止损逻辑搅乱
        if hasattr(self, "box_fexit"):
            self.box_fexit.setVisible(not filtering)

        is_ml = self.factor_mode == "ml"
        self.lbl_fmodel.setVisible(is_ml)
        self.cb_fmodel.setVisible(is_ml)
        # 合并训练只对时序多品种有意义：截面那边本来就是合并训练的（另一个口径）
        self.chk_ml_pool.setVisible(is_ml)
        # 方向口径对 ML 没意义：模型自己学方向和权重，orient 根本不参与
        self.cb_forient.setVisible(not is_ml)
        # 标准化口径对「因子过滤」同样管用：过滤也是拿因子分数去否决 / 延后
        # 规则信号，分数按 z 还是按分位算，直接决定门槛有多难触发。以前只在
        # 因子策略下摆着，规则 + 过滤时因子块都出来了、唯独口径藏着，配置里
        # 存的 `method` 载回来也看不见 —— 用户只能以为「过滤没读出来」。
        # ML 不看它（模型自己标准化，见 `factor_strategy`）
        self.cb_fmethod.setVisible(not is_ml)
        if hasattr(self, "box_sparse"):
            self.box_sparse.setVisible(is_ml and self.family == FAMILY_FACTOR)
            # 参数区的显隐跟着勾选框走。恢复配置时是 blockSignals 之后 setChecked
            # 的，不会触发 `toggled` —— 只靠 `_on_sparse_toggled` 会出现「勾上了，
            # 但下面的因子 / 阈值一个都不展开」，看着像这个功能没生效
            self.sparse_body.setVisible(bool(self.chk_sparse.isChecked()))
            # 反转开关的灰 / 亮也得在恢复配置时同步一次：启动时规则下拉是空的，
            # 但「反转规则」默认是亮的，要等用户动一下下拉才对 —— 那就是个假开关
            self._sync_trigger_src()

        if is_ml and not mlmodels.available():
            self.lbl_fmode.setText("当前环境没有可用的机器学习库，请先安装依赖。")

        self._rebuild_fparams()
        self._refresh_fmode_hint()

    def _sync_cross_factor_panel(self) -> None:
        """截面模式下的因子面板。

        截面因子和时序因子一样有**三种**模式：单因子 / 多因子 / 机器学习。
        机器学习在截面上尤其对路 —— 它学的就是「同期谁比谁强」，正好是截面
        策略要的那个排序。

        时序腿（选品种模式）用**另一组**控件（`cb_tfactor`），和截面因子互不
        覆盖：两条腿共用一份选择的话，「截面用动量、时序用反转」这种配置根本
        表达不出来，改一个还会顺手改掉另一个。
        """
        self.factor_mode = self.cb_fmode.currentData() or "multi"
        if hasattr(self, "box_sparse"):
            self.box_sparse.setVisible(False)
        # 截面那条路不摆出场规则：截面是「一排品种里挑强的」，出场由调仓
        # （换池子 / 换排名）决定，套 ATR 出场和它的语义冲突
        if hasattr(self, "box_fexit"):
            self.box_fexit.setVisible(False)
        single = self.factor_mode == "single"
        self.box_fsel.setVisible(True)
        self.lbl_fsel.setText("截面因子")
        self.box_fsingle.setVisible(single)
        # 周期下拉跟着单因子一起显隐：多因子模式下周期在表格里逐行给，
        # 这里再摆一个「当前因子的周期」只会让人以为它管全局
        self.cb_fperiod.setVisible(single)
        self.tbl_fmulti.setVisible(not single)
        self.box_fbtns.setVisible(not single)
        # 权重口径在截面上同样成立：截面多因子也是「几个因子合成一个分数」，
        # 等权 / 因子与 / 因子或 / 自定 / 滚动 IC 五选一，用的是同一个 `build_score`
        if hasattr(self, "box_fweight"):
            self.box_fweight.setVisible(self.factor_mode == "multi")
            self._sync_weight_ui()
        is_ml = self.factor_mode == "ml"
        self.lbl_fmodel.setVisible(is_ml)
        self.cb_fmodel.setVisible(is_ml)
        # 截面有自己的合并口径（横截面去均值），这里的复选框不适用
        self.chk_ml_pool.setVisible(False)
        self.cb_forient.setVisible(not is_ml)
        if single:
            self._sync_single_rev()
            self._sync_single_period()
        self._rebuild_fparams()
        if is_ml and not mlmodels.available():
            self.lbl_fmode.setText("当前环境没有可用的机器学习库，请先安装依赖。")
        else:
            self._refresh_fmode_hint()

    def _refresh_fmode_hint(self) -> None:
        if self.family not in (FAMILY_FACTOR, FAMILY_CROSS):
            self.lbl_fmode.setText("")
            return
        for key, _label, tip in FACTOR_MODES:
            if key == self.factor_mode:
                self.lbl_fmode.setText(
                    ("截面：" + tip) if self.family == FAMILY_CROSS else tip
                )
                break

    def _check_all_factors(self, on: bool) -> None:
        self.tbl_fmulti.blockSignals(True)
        state = Qt.Checked if on else Qt.Unchecked
        for r in range(self.tbl_fmulti.rowCount()):
            cell = self.tbl_fmulti.item(r, COL_USE)
            if cell is not None:
                cell.setCheckState(state)
        self.tbl_fmulti.blockSignals(False)
        self._on_factor_selection()

    # ---------------------------------------------------------- 因子反转
    # 反转状态只有一份，存在多因子表格的「反」列里；单因子模式那个勾选框
    # 只是它的一个镜像。两份状态各存一份的话，切模式就会出现「这里勾了那里没勾」。
    def _row_of_factor(self, key: str) -> int:
        for r in range(self.tbl_fmulti.rowCount()):
            it = self.tbl_fmulti.item(r, COL_NAME)
            if it is not None and it.data(Qt.UserRole) == key:
                return r
        return -1

    def _rev_state(self, key: str) -> bool:
        r = self._row_of_factor(key)
        if r < 0:
            return False
        cell = self.tbl_fmulti.item(r, COL_REV)
        return bool(cell is not None and cell.checkState() == Qt.Checked)

    def _set_rev_state(self, key: str, on: bool) -> None:
        r = self._row_of_factor(key)
        if r < 0:
            return
        cell = self.tbl_fmulti.item(r, COL_REV)
        if cell is None:
            return
        self.tbl_fmulti.blockSignals(True)
        cell.setCheckState(Qt.Checked if on else Qt.Unchecked)
        self.tbl_fmulti.blockSignals(False)

    def _sync_single_rev(self) -> None:
        """把当前单因子的反转状态刷到勾选框上（不触发重算）。"""
        k = self.cb_fsingle.currentData()
        self.chk_frev.blockSignals(True)
        self.chk_frev.setChecked(bool(k) and self._rev_state(k))
        self.chk_frev.blockSignals(False)

    def _on_single_factor_changed(self, *_args) -> None:
        self._sync_single_rev()
        self._sync_single_period()
        self._on_factor_selection()

    def _on_frev_toggled(self, on: bool) -> None:
        k = self.cb_fsingle.currentData()
        if k:
            self._set_rev_state(k, bool(on))
        self._schedule(immediate=True)

    def _reversed_factor_keys(self) -> set[str]:
        """勾了「反」的因子。

        这里**不**看「用」列：单因子模式下因子一定是参与计算的（取下拉框那一个），
        但它在多因子表里的「用」可能是没勾的。若这里也要求「用」勾上，
        单因子就会「勾了反转却不生效」。未参与合成的因子由 build_score 里的
        列交集自然忽略，不需要在这一层挡。
        """
        out = set()
        for r in range(self.tbl_fmulti.rowCount()):
            name = self.tbl_fmulti.item(r, COL_NAME)
            rev = self.tbl_fmulti.item(r, COL_REV)
            if name is None or rev is None:
                continue
            if rev.checkState() == Qt.Checked:
                out.add(name.data(Qt.UserRole))
        return out

    def _on_factor_selection(self, *_args) -> None:
        keys = self._selected_factor_keys()
        if self.factor_mode == "ml" and len(keys) < 2:
            self.lbl_status.setText("机器学习多因子至少需要勾选 2 个因子")
        self._schedule()

    def _selected_factor_keys(self) -> list[str]:
        """当前选中的因子**实例**（`mom_60` / `mom_60@1d_tq`），保持库内顺序。

        同一个因子勾了几档周期就是几个实例 —— 它们各自是一列，一起进合成。
        行序就是库内顺序（表格是按类别 + 库序建的），所以直接按行取即可。
        """
        if self.factor_mode == "single":
            k = self.cb_fsingle.currentData()
            if not k:
                return []
            return [factors.make_spec(k, str(self.cb_fperiod.currentData() or ""))]
        out: list[str] = []
        seen: set[str] = set()
        for r in range(self.tbl_fmulti.rowCount()):
            name = self.tbl_fmulti.item(r, COL_NAME)
            use = self.tbl_fmulti.item(r, COL_USE)
            if name is None or use is None or use.checkState() != Qt.Checked:
                continue
            k = str(name.data(Qt.UserRole))
            w = self.tbl_fmulti.cellWidget(r, COL_PERIOD)
            ps = w.periods() if isinstance(w, PeriodButton) else [""]
            for p in (ps or [""]):
                spec = factors.make_spec(k, p)
                if spec in seen:
                    continue
                seen.add(spec)
                out.append(spec)
        return out

    # ---------------------------------------------------------- 参数滑块
    def _clear_param_box(self, box, widgets: dict, scales: dict) -> None:
        while box.count():
            item = box.takeAt(0)
            wdg = item.widget()
            if wdg:
                wdg.deleteLater()
        widgets.clear()
        scales.clear()

    def _add_param_slider(self, box, widgets: dict, scales: dict,
                          pname: str, label: str, lo, hi, step, default) -> None:
        """一个参数一行：标签 + 滑杆 + 数值。整数参数 scale=1，小数参数 scale=10。"""
        scale = 10 if isinstance(default, float) else 1

        row = QWidget()
        row.setFixedHeight(28)
        rl = QHBoxLayout(row)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.setSpacing(6)

        lbl = QLabel(label)
        lbl.setFixedWidth(78)
        lbl.setFixedHeight(28)
        lbl.setStyleSheet(f"color: {C_MUTED}; font-size: 11px;")

        sld = QSlider(Qt.Horizontal)
        sld.setRange(int(round(lo * scale)), int(round(hi * scale)))
        sld.setSingleStep(max(1, int(round(step * scale))))
        sld.setPageStep(max(1, int(round(step * scale))) * 2)
        sld.setValue(int(round(float(default) * scale)))
        sld.setFixedHeight(24)
        sld.setCursor(Qt.PointingHandCursor)

        val = QLabel(f"{default:g}")
        val.setFixedWidth(42)
        val.setFixedHeight(20)
        val.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        val.setStyleSheet(
            "color: #1e293b; font-size: 11px; font-weight: 600;"
            "background: #f1f5f9; border-radius: 4px; padding: 1px 4px;"
        )

        def on_change(v, _s=scale, _l=val):
            _l.setText(f"{v / _s:g}")

        sld.valueChanged.connect(on_change)
        sld.valueChanged.connect(self._schedule)

        rl.addWidget(lbl)
        rl.addWidget(sld, 1)
        rl.addWidget(val)

        box.addWidget(row)
        widgets[pname] = sld
        scales[pname] = scale
        # 标签挂在滑杆上（不用另开一张表）：`_apply_factor_cfg` 载入老策略时
        # 要把「标准化窗口（交易日）」改成「（根・旧口径）」，得摸到这个 label
        sld._label = lbl

    def _rebuild_params(self, spec) -> None:
        self._clear_param_box(self.param_box, self.param_widgets, self.param_scales)
        for pname, default in spec.params.items():
            lo, hi, step = spec.param_meta.get(pname, (1, 100, 1))
            self._add_param_slider(
                self.param_box, self.param_widgets, self.param_scales,
                pname, param_label(spec, pname), lo, hi, step, default,
            )

    def _rebuild_fparams(self) -> None:
        """因子参数。按模式动态增减：ML 才有训练参数，过滤才有门槛参数。

        🔴 **截面对冲不摆进场 / 离场阈值**（用户 2026-11-23）：对冲那条路根本
        没有「单腿进场」这回事 —— 它对着一排品种比强弱，多头腿 = 排名最高那
        几个、空头腿 = 最低那几个，换仓由调仓周期决定。阈值摆在那里既不会被读，
        又会让人以为「分数不过 1.0 就不开仓」，调半天仓位不动。
        「选品种 + 时序腿=因子」仍然要这两个参数（时序腿按分数过阈值开平），
        所以只在对冲模式下拿掉。
        """
        self._clear_param_box(self.fparam_box, self.fparam_widgets, self.fparam_scales)
        filtering = self._filter_active()
        hedge = (self.family == FAMILY_CROSS and self._cross_mode() == "hedge")
        names = ["window", "horizon"]
        if filtering:
            names += ["long_th", "short_th"]
        else:
            if not hedge:
                names += ["entry_z", "exit_z"]
            if self.factor_mode == "ml":
                names += ["train_window", "step"]
        for pname in names:
            label, lo, hi, step, default = FACTOR_PARAMS[pname]
            self._add_param_slider(
                self.fparam_box, self.fparam_widgets, self.fparam_scales,
                pname, label, lo, hi, step, default,
            )
        # 🔴 窗口单位**做成一档可选的下拉**（用户 2026-12-07）：
        #
        # 以前它只是标签上的说明 —— 从策略库载入是「根」还是「交易日」全靠
        # `_apply_factor_cfg` 认存档，界面上**改不了**。可同一个 `window=252`
        # 在两档下差十倍（1 小时：252 根≈2 个月 / 252 交易日≈1100 根），
        # 实测同一份因子策略：根 → +105.62% / 324 笔；交易日 → +205.78% / 298 笔。
        # 而因子面板那边是按交易日算的，两边对不上就是这个字段。
        self.cb_fwinunit = QComboBox()
        self.cb_fwinunit.addItem("交易日", "day")
        self.cb_fwinunit.addItem("根（旧口径）", "bar")
        self.cb_fwinunit.setToolTip(
            "「标准化窗口」那个数的单位。\n\n"
            "交易日：252 = 一年。换到分钟周期会自动折算根数。\n"
            "根：252 = 最近 252 根 bar（1 小时上约 2 个月）。\n\n"
            "🔴 两档在分钟周期上差十几倍。3.9.12 之前存的策略是「根」——\n"
            "载入时会自动落到这一档，数字原样不动；新建的默认「交易日」。\n"
            "改这一档等于换了一条策略（同一个 252 表示的时长完全不同）。")
        self.cb_fwinunit.setCurrentIndex(
            0 if str(getattr(self, "_fwin_unit", "day")) != "bar" else 1)
        self._fwin_sel = self.cb_fwinunit
        self.cb_fwinunit.currentIndexChanged.connect(self._on_fwin_unit)
        self.fparam_box.addWidget(self.cb_fwinunit)
        # 重建会把标签换成 `FACTOR_PARAMS` 里那句默认文案，这里补一次：
        # 载入的是老策略就得立刻显示「（根・旧）」，不能等下一次载入
        self._sync_window_unit_label()
        self._tie_exit_to_entry()
        if "exit_z" in names:
            # 滑杆量程从 0 放开到 -2 之后，「负的离场阈值是什么意思」必须写出来：
            # 直觉上负数像是更容易触发，实际正好相反
            hint = QLabel(
                "离场阈值可以取负：0 = 分数一转负就平；−1 = 分数要反向跌到 −1 "
                "才平，中间那段「方向已经不对、但还没坐实」照样拿着 —— 想拿久一点"
                "就往负里调。上限压在进场阈值以内，不会倒挂。"
            )
            hint.setObjectName("Hint")
            hint.setWordWrap(True)
            self.fparam_box.addWidget(hint)

    def _tie_exit_to_entry(self) -> None:
        """把离场阈值的滑杆上限拴在进场阈值上。

        迟滞要求 `exit_z < entry_z`。倒挂之后分数刚越过进场线就同时满足出场
        条件，信号每根都在开平之间抖一次 —— 而界面上两个数字都「合法」，从
        参数面板完全看不出问题，只会觉得「这策略怎么天天进出」。所以不做提示、
        直接在滑杆范围上堵死。

        上限还要再压一层：`entry_z` 能拖到 3.0，但离场阈值本身的上限是 2.0，
        跟着放大就白扩了量程。
        """
        se = self.fparam_widgets.get("entry_z")
        sx = self.fparam_widgets.get("exit_z")
        if se is None or sx is None:
            return
        s = self.fparam_scales.get("exit_z", 10)
        cap = int(round(2.0 * s))
        gap = max(1, int(round(0.1 * s)))       # 至少留一档，等于 0.1

        def _tie(v, _sx=sx, _cap=cap, _gap=gap):
            _sx.setMaximum(min(_cap, max(_sx.minimum(), int(v) - _gap)))

        se.valueChanged.connect(_tie)
        _tie(se.value())

    def _current_params(self) -> dict:
        out = {}
        for name, wdg in self.param_widgets.items():
            scale = self.param_scales.get(name, 1)
            v = wdg.value() / scale
            out[name] = int(round(v)) if scale == 1 else v
        return out

    # ---------------------------------------------------------- 策略配置存取
    def _cross_new_params(self) -> dict:
        """分档 / 第一步筛池 / 标签口径 —— 这两处构造截面配置都要用。

        抽出来是因为「跑回测」和「保存配置」各写一遍的话，早晚有一处漏字段：
        存下来的配置回放时少了分档，净值对不上，还查不出是哪一步丢的。
        """
        units: list[float] = []
        if hasattr(self, "ed_tier_units"):
            for tok in re.split(r"[,，\s]+", self.ed_tier_units.text().strip()):
                if not tok:
                    continue
                try:
                    v = float(tok)
                except ValueError:
                    continue
                if v > 0:
                    units.append(v)
        pool_key = ""
        if getattr(self, "chk_pool", None) is not None and self.chk_pool.isChecked():
            pool_key = self.cb_pool_factor.currentData() or ""
        return {
            "tiers": (int(self.sp_tiers.value())
                      if self.cb_cross_w.currentData() == "tier" else 0),
            "units": units,
            "pool_key": pool_key,
            "pool_pct": float(self.sp_pool_pct.value()),
            # 筛品种频率：多久重排一次池（单位 day / month）
            "pool_reb": int(self._pool_reb()[0]),
            "pool_reb_unit": self._pool_reb()[1],
            "label": self.cb_label.currentData() or "volret",
            # 资金分配范围：pooled / legs。取不到控件（自检替身）就按默认
            "scope": (self.cb_cross_scope.currentData()
                      if getattr(self, "cb_cross_scope", None) is not None
                      else "pooled") or "pooled",
        }

    def _current_config(self) -> SStore.StrategyConfig:
        """把界面上这一套选择收成一份可保存的配置。

        非当前策略族的那一组字段也照收（规则参数在因子模式下照样保留）——
        用户在两边切来切去不该丢参数。
        """
        skey = self.cb_symbol.currentData() or ""
        if self.market == "cn":
            sym, _, ex = skey.rpartition("_")
        elif self.market == "cn_stock":
            # A 股的键是 `SSE.600000`：代号里自带交易所，拆出来存进 exchange，
            # 保存 / 恢复 / 组合页都靠它判市场（见 `replay.market_of`）
            ex = skey.split(".", 1)[0] if "." in skey else ""
            sym = skey
        else:
            # 美股的 key 就是代码本身（AAPL），没有「交易所」这一维。
            # 不能一律 rpartition("_")：AAPL 会被拆成 ("", "", "AAPL")。
            sym, ex = skey, ""
        is_factor = self.family == FAMILY_FACTOR
        is_cross = self.family == FAMILY_CROSS
        # 「规则策略 + 因子过滤」也要把因子那一组字段带上。
        #
        # 这里原来只看 `is_factor or is_cross`，于是过滤用的因子、过滤方式、
        # 过滤时机**一个都没进配置**：存进策略库再载回来就是一条没有过滤的
        # 规则策略，回测结果当然对不上（用户报的「夜盘策略存进去，再加载就
        # 没有这个设置」就是这个）。`replay.run` 判「有没有过滤」看的是
        # `factor_mode` 非空，所以只要它空着，整条过滤就凭空消失
        has_factor = is_factor or is_cross or self._filter_active()
        fc = self._factor_cfg() if has_factor else None
        sf_on = self._strategy_filter_active()
        ref_cfg = self._strategy_filter_cfg() if sf_on else None
        _cx = self._cross_new_params()
        _years, _bt_start, _bt_end = self.cb_range.value()
        return SStore.StrategyConfig(
            name=self.ed_cfg_name.text().strip(),
            symbol=sym,
            exchange=ex,
            period=self._period(),
            family=self.family,
            rule_key=self.cb_strategy.currentData() or "",
            rule_params=self._current_params(),
            rule_reverse=self._rule_reverse(),
            factor_mode=(self.factor_mode if has_factor else ""),
            factor_keys=self._selected_factor_keys() if has_factor else [],
            factor_reverse={k: True for k in self._reversed_factor_keys()},
            factor_cfg=dict(vars(fc)) if fc is not None else {},
            strategy_filter_sid=ref_cfg.sid if sf_on and ref_cfg else "",
            strategy_filter_name=ref_cfg.title() if sf_on and ref_cfg else "",
            sizing=self.cb_size.currentData() or "capital",
            principal=float(self.sp_principal.value()),
            capital_pct=float(self.sp_capital.value()),
            risk_pct=float(self.sp_risk.value()),
            stop_atr_n=int(self.sp_atr.value()),
            stop_mult=float(self.sp_stop.value()),
            volume=int(self.sp_vol.value()),
            note="short" if self.chk_short.isChecked() else "long",
            short_only=self._no_long_enabled(),
            range_years=_years,
            bt_start=_bt_start,
            bt_end=_bt_end,
            cost_profile=(self.cb_cost.currentData() or "") if self.market == "cn" else "",
            # 多品种勾选：不管当前是哪个策略族都要存。以前只有截面存了
            # （`cross_symbols`），规则 / 因子族的多品种清单存盘后直接丢了，
            # 重开一份 78 个品种的策略只剩 1 个品种。
            #
            # 🔴 **只勾 1 个不算多品种**（用户 2026-12-07）：勾选面板里留着一个
            # 品种时，回测走的是「单品种」那条路、用的是上面 `cb_symbol` 那个
            # 标的；但存盘如果把它写进 `multi_symbols`，`StrategyConfig.symbols`
            # 属性**优先返回 multi_symbols** ⇒ 存进库的品种和界面上正在跑的不是
            # 同一个。用户原话：「存入策略库的品种和在策略研究页的品种会不一致」。
            # 判据和 `_multi_symbols()` 完全一致（<2 就当单品种），两边必须同一套，
            # 否则「存的」和「跑回测的」又会分叉。
            multi_symbols=self._multi_symbols(),
            # 截面族的池子是另一件事：它在研究页按勾选算腿数，1 个也照存
            cross_symbols=(list(self.sym_pick.selected())
                           if hasattr(self, "sym_pick") else []),
            cross_mode=self._cross_mode(),
            cross_rebalance=int(self.sp_cross_reb.value()),
            cross_rebalance_unit=self._cross_reb_unit(),
            cross_rebalance_time=self.ed_cross_time.text().strip(),
            cross_top_pct=float(self.sp_cross_pct.value()),
            cross_bot_pct=float(self.sp_cross_bot.value()),
            cross_weight=self.cb_cross_w.currentData() or "risk",
            cross_weight_scope=_cx["scope"],
            cross_tiers=_cx["tiers"],
            cross_tier_units=_cx["units"],
            cross_pool_mode="single" if _cx["pool_key"] else "off",
            cross_pool_keys=[_cx["pool_key"]] if _cx["pool_key"] else [],
            cross_pool_pct=_cx["pool_pct"],
            cross_pool_reb=_cx["pool_reb"],
            cross_pool_reb_unit=_cx["pool_reb_unit"],
            cross_step1_period=self._step1_period(),
            cross_step2_period=self._step2_period(),
            cross_label_mode=_cx["label"],
            timing_family=self._timing_family(),
            timing_rule_key=self.cb_strategy.currentData() or "",
            timing_rule_params=self._current_params(),
            timing_factor_mode="single",
            timing_factor_keys=[self.cb_tfactor.currentData()] if self.cb_tfactor.currentData() else [],
            timing_factor_reverse={k: True for k in self._reversed_factor_keys()},
            timing_factor_cfg=dict(vars(fc)) if fc is not None else {},
        )

    def apply_config(self, cfg: SStore.StrategyConfig) -> None:
        """把一份配置灌回界面。组合页双击一行、启动时恢复上次配置都走这里。

        顺序不能乱：切市场会重建品种列表，所以必须先把市场切过去，再找品种。
        """
        mk = cfg.market
        i = self.cb_market.findData(mk)
        if i >= 0 and i != self.cb_market.currentIndex():
            self.cb_market.setCurrentIndex(i)      # 同步触发 _on_market_changed

        # 用 `cfg.key()` 而不是自己拼：A 股的代码里本来就带交易所前缀
        # （`SSE.600000`），再拼一次 `SSE.600000_SSE` 就永远找不到
        skey = cfg.key()
        j = self.cb_symbol.findData(skey)
        if j >= 0:
            self.cb_symbol.setCurrentIndex(j)

        k = self.cb_period.findData(cfg.period)
        if k >= 0:
            self.cb_period.setCurrentIndex(k)
        # 恢复出来的周期可能一根数据都没有：换台机器没下分钟库、或者这个品种
        # 只下了别的周期。这里也要退一次日线 —— `_populate_symbols` 里那次
        # 降级发生在恢复配置**之前**，会被这里 setCurrentIndex 覆盖回去。
        # 自检在没打包 data_tq 的环境里就是卡在这条上（首屏空白 → 首次回测
        # 没结果 → 自检红）。
        self._sync_period_controls(fallback=True)

        f = self.cb_family.findData(cfg.family)
        if f >= 0:
            self.cb_family.setCurrentIndex(f)
        # 品种勾选要在任何按族分支之前恢复：截面要按勾选数算腿数，规则 / 因子族
        # 的多品种回测也靠它。老配置只有 `cross_symbols`，`symbols` 属性兜住
        syms = [s for s in (cfg.symbols or [])
                if s in {it.get("key") for it in self.store.items}]
        if syms and hasattr(self, "sym_pick"):
            self.sym_pick.set_selected(syms)
            if hasattr(self, "lbl_pick"):
                self.lbl_pick.setText(
                    f"多品种：{len(syms)} 个，每个品种各跑一遍再等权平均"
                    if len(syms) >= 2 else ""
                )
        r = self.cb_strategy.findData(cfg.rule_key)
        if r >= 0:
            self.cb_strategy.setCurrentIndex(r)     # 重建参数控件
        self.chk_reverse.blockSignals(True)
        self.chk_reverse.setChecked(bool(getattr(cfg, "rule_reverse", False)))
        self.chk_reverse.blockSignals(False)
        for name, val in (cfg.rule_params or {}).items():
            w = self.param_widgets.get(name)
            if w is not None:
                try:
                    w.setValue(int(round(float(val) * self.param_scales.get(name, 1))))
                except (TypeError, ValueError):
                    continue

        if cfg.family == FAMILY_FACTOR:
            m = self.cb_fmode.findData(cfg.factor_mode)
            if m >= 0:
                self.cb_fmode.setCurrentIndex(m)
            self._apply_factor_keys(cfg.factor_keys, cfg.factor_reverse,
                                    (cfg.factor_cfg or {}).get("factor_periods"),
                                    (cfg.factor_cfg or {}).get("method_of"))
            self._apply_factor_cfg(cfg.factor_cfg)

        if cfg.family == FAMILY_RULE:
            # 规则策略 + 因子过滤：`factor_mode` 非空就说明这份配置带着过滤条件
            # （`replay.run` 用的是同一个判据）。勾选框、过滤方式、过滤时机、
            # 因子清单都得灌回去 —— 以前这一段完全没有，载入之后界面上过滤是
            # 关着的，跟配置里那份对不上，用户只能以为「策略库里没存」
            on = bool(cfg.factor_mode)
            self.chk_filter.blockSignals(True)
            self.chk_filter.setChecked(on)
            self.chk_filter.blockSignals(False)
            sf_sid = str(getattr(cfg, "strategy_filter_sid", "") or "")
            self.chk_sfilter.blockSignals(True)
            self.chk_sfilter.setChecked(bool(sf_sid))
            self.chk_sfilter.blockSignals(False)
            self._sync_sfilter_combo(sf_sid)
            if on:
                fm = self.cb_filter_mode.findData(cfg.factor_mode)
                if fm >= 0:
                    self.cb_filter_mode.setCurrentIndex(fm)
                self._apply_factor_keys(cfg.factor_keys, cfg.factor_reverse,
                                        (cfg.factor_cfg or {}).get("factor_periods"),
                                        (cfg.factor_cfg or {}).get("method_of"))
                # `filter_mode`（否决 / 延后 / 离场）在 `_apply_factor_cfg` 里
                self._apply_factor_cfg(cfg.factor_cfg)
            # 信号被屏蔽过，面板的显隐 / 标题要手动同步一次
            self._sync_factor_panel()

        if cfg.family == FAMILY_CROSS:
            # 品种勾选已经在上面统一恢复过了（`cfg.symbols`），这里只处理截面
            # 自己的参数
            cm = self.cb_cross_mode.findData(cfg.cross_mode or "hedge")
            if cm >= 0:
                self.cb_cross_mode.setCurrentIndex(cm)
            self.sp_cross_reb.setValue(max(1, int(cfg.cross_rebalance or 5)))
            # 单位要在数量**之后**恢复：`setValue` 会触发 `_on_cross_param_changed`
            # → 摘要重算，先设单位的话那一次算出来的是旧数量配新单位
            ru = self.cb_cross_reb_unit.findData(
                getattr(cfg, "cross_rebalance_unit", "bar") or "bar")
            if ru >= 0:
                self.cb_cross_reb_unit.setCurrentIndex(ru)
            self.ed_cross_time.setText(str(getattr(cfg, "cross_rebalance_time", "") or ""))
            # 第一步因子周期。老配置里没有这个字段，findData("") 会落到「跟随
            # 策略周期」那一项，正好是原来的行为
            sp1 = self.cb_step1_period.findData(
                getattr(cfg, "cross_step1_period", "") or "")
            if sp1 >= 0:
                self.cb_step1_period.setCurrentIndex(sp1)
            # 第二步因子周期。老配置没有这个字段 ⇒ findData("") 落到「跟随策略
            # 周期」，正好是原来的行为
            sp2 = self.cb_step2_period.findData(
                getattr(cfg, "cross_step2_period", "") or "")
            if sp2 >= 0:
                self.cb_step2_period.setCurrentIndex(sp2)
            self.sp_cross_pct.setValue(float(cfg.cross_top_pct or 10.0))
            self.sp_cross_bot.setValue(float(getattr(cfg, "cross_bot_pct", 0) or 10.0))
            # ---- 先筛品种池（含 2026-11-23 新增的筛池频率）
            #
            # 这一段以前**完全没恢复**：存下来的 `cross_pool_keys / pct` 只在
            # `_current_config` 里写、回放时读，界面上却永远是「不筛池」。
            # 用户从策略库双击一条带筛池的截面策略，看到的是一份没筛池的配置。
            pkeys = list(getattr(cfg, "cross_pool_keys", []) or [])
            p_on = (str(getattr(cfg, "cross_pool_mode", "off") or "off").lower()
                    != "off") and bool(pkeys)
            self.chk_pool.blockSignals(True)
            self.chk_pool.setChecked(p_on)
            self.chk_pool.blockSignals(False)
            if p_on:
                pi = self.cb_pool_factor.findData(pkeys[0])
                if pi >= 0:
                    self.cb_pool_factor.setCurrentIndex(pi)
            self.sp_pool_pct.setValue(
                float(getattr(cfg, "cross_pool_pct", 60.0) or 60.0))
            # 频率：先数量、后单位（和上面调仓同一套理由：setValue 会触发一次
            # 摘要重算，那时单位还是旧的）
            self.sp_pool_reb.setValue(
                max(1, int(getattr(cfg, "cross_pool_reb", 1) or 1)))
            pu = self.cb_pool_reb_unit.findData(
                getattr(cfg, "cross_pool_reb_unit", "day") or "day")
            if pu >= 0:
                self.cb_pool_reb_unit.setCurrentIndex(pu)
            cw = self.cb_cross_w.findData(cfg.cross_weight or "risk")
            if cw >= 0:
                self.cb_cross_w.setCurrentIndex(cw)
            cs = self.cb_cross_scope.findData(
                getattr(cfg, "cross_weight_scope", "pooled") or "pooled")
            if cs >= 0:
                self.cb_cross_scope.setCurrentIndex(cs)
            tf = self.cb_timing.findData(cfg.timing_family or "rule")
            if tf >= 0:
                self.cb_timing.setCurrentIndex(tf)
            fm = self.cb_fmode.findData(cfg.factor_mode or "multi")
            if fm >= 0:
                self.cb_fmode.setCurrentIndex(fm)     # 重建因子参数控件
            self._apply_factor_keys(cfg.factor_keys, cfg.factor_reverse,
                                    (cfg.factor_cfg or {}).get("factor_periods"),
                                    (cfg.factor_cfg or {}).get("method_of"))
            self._apply_factor_cfg(cfg.factor_cfg)
            # 时序腿的规则参数在 `timing_rule_params` 里，和主规则参数是两套：
            # 截面对冲时用户可能在两个模式下调过不同的参数
            tk = self.cb_strategy.findData(cfg.timing_rule_key or cfg.rule_key)
            if tk >= 0 and tk != self.cb_strategy.currentIndex():
                self.cb_strategy.setCurrentIndex(tk)
            for name, val in (cfg.timing_rule_params or {}).items():
                w = self.param_widgets.get(name)
                if w is not None:
                    try:
                        w.setValue(int(round(float(val) * self.param_scales.get(name, 1))))
                    except (TypeError, ValueError):
                        continue
            tk = cfg.timing_factor_keys or []
            if tk:
                i = self.cb_tfactor.findData(tk[0])
                if i >= 0:
                    self.cb_tfactor.setCurrentIndex(i)
            self._sync_cross_controls()

        self.chk_short.setChecked(replay.resolve_allow_short(cfg))
        if hasattr(self, "chk_no_long"):
            self.chk_no_long.blockSignals(True)
            self.chk_no_long.setChecked(bool(getattr(cfg, "short_only", False)))
            self.chk_no_long.blockSignals(False)
        self._sync_dir_flags()
        i = self.cb_size.findData(getattr(cfg, "sizing", "capital") or "capital")
        if i >= 0:
            self.cb_size.setCurrentIndex(i)
        self.sp_principal.setValue(float(getattr(cfg, "principal", 0) or 1_000_000))
        self.sp_capital.setValue(float(getattr(cfg, "capital_pct", 0) or 30.0))
        self.sp_risk.setValue(float(getattr(cfg, "risk_pct", 0) or 1.0))
        self.sp_atr.setValue(int(getattr(cfg, "stop_atr_n", 0) or 14))
        self.sp_stop.setValue(float(getattr(cfg, "stop_mult", 0) or 5.0))
        self.sp_vol.setValue(int(getattr(cfg, "volume", 0) or 1))
        self._sync_size()
        self.ed_cfg_name.setText(cfg.name)
        self.cb_range.set_value(
            float(getattr(cfg, "range_years", 0) or 0),
            getattr(cfg, "bt_start", "") or "",
            getattr(cfg, "bt_end", "") or "",
        )                                  # 内部信号会触发一次重算，窗口跟着换
        # 成本档位跟着配置走。屏蔽信号：这里改只是恢复显示，重算由下面那句
        # `_schedule(immediate=True)` 统一发起，不然会多算一遍
        cp = getattr(cfg, "cost_profile", "") or ""
        if cp and hasattr(self, "cb_cost"):
            i = self.cb_cost.findData(cp)
            if i >= 0:
                self.cb_cost.blockSignals(True)
                self.cb_cost.setCurrentIndex(i)
                self.cb_cost.blockSignals(False)
        self._sync_cost_controls()
        # 加载一条已存的策略是显式动作：手动模式下也要立刻算一遍
        self._schedule(immediate=True, force=True)

    def _apply_factor_keys(self, keys, reverse, periods=None, methods=None) -> None:
        """恢复因子选择：单因子设下拉，多因子勾表格，反向勾「反」列。

        `keys` 里可能是**实例**（`mom_60@1d_tq`，新写法），也可能是纯键 + 另一份
        `periods` 映射（老配置）。两种都读，老策略读回来一个字都不用改。
        `methods` 是逐因子标准化口径（`factor_cfg["method_of"]`），没配的落回「跟」。
        """
        keys = [str(k) for k in (keys or [])]
        # 每个因子行要用到的周期集合：实例 id 自带周期，纯键去 periods 里查
        want: dict[str, list[str]] = {}
        for k in keys:
            base, p = factors.split_spec(k)
            p = p or str((periods or {}).get(k) or "")
            want.setdefault(base, [])
            if p not in want[base]:
                want[base].append(p or "")
        if not want:
            want = {}
        picked = set(want)
        if picked:
            first = keys[0] if keys else ""
            i = self.cb_fsingle.findData(factors.split_spec(first)[0])
            if i < 0:
                i = self.cb_fsingle.findData(sorted(picked)[0])
            if i >= 0:
                self.cb_fsingle.setCurrentIndex(i)
        # 逐行 setCheckState 会逐行触发 itemChanged，每行都排一次重算 ——
        # 47 行就是 47 次。整段屏蔽信号，最后一次统一刷。
        self.tbl_fmulti.blockSignals(True)
        try:
            for r in range(self.tbl_fmulti.rowCount()):
                name = self.tbl_fmulti.item(r, COL_NAME)
                if name is None:
                    continue
                k = name.data(Qt.UserRole)
                use = self.tbl_fmulti.item(r, COL_USE)
                rev = self.tbl_fmulti.item(r, COL_REV)
                if use is not None:
                    use.setCheckState(Qt.Checked if k in picked else Qt.Unchecked)
                if rev is not None:
                    on = bool((reverse or {}).get(k))
                    rev.setCheckState(Qt.Checked if on else Qt.Unchecked)
                # 跨周期：勾中的周期集合，没配就是「本周期」
                pcell = self.tbl_fmulti.cellWidget(r, COL_PERIOD)
                if isinstance(pcell, PeriodButton):
                    pcell.setPeriods(want.get(k, [""]))
                # 逐因子口径：没配的落回「跟」。`blockSignals` 必须单独挡 ——
                # 表格那次 blockSignals 管不到 cellWidget 里的下拉框，
                # 47 行各触发一次就排 47 次回测
                mcell = self.tbl_fmulti.cellWidget(r, COL_METHOD)
                if isinstance(mcell, QComboBox):
                    mcell.blockSignals(True)
                    mi = mcell.findData(str((methods or {}).get(k) or ""))
                    mcell.setCurrentIndex(mi if mi >= 0 else 0)
                    mcell.blockSignals(False)
        finally:
            self.tbl_fmulti.blockSignals(False)
        self._sync_single_period()

    def _on_fwin_unit(self, _i: int = 0) -> None:
        """用户手动换窗口单位。

        **数字不动，只换解释**：252 根 ↔ 252 交易日是两条完全不同的策略，
        悄悄乘 24 等于替用户改参数。想「同一段时长」的人自己改数字，
        标签会立刻跟着说实话（见 `_sync_window_unit_label`）。
        """
        cb = getattr(self, "cb_fwinunit", None)
        if cb is None:
            return
        self._fwin_unit = "bar" if str(cb.currentData() or "day") == "bar" else "day"
        self._sync_window_unit_label()
        self._schedule()

    def _sync_window_unit_label(self) -> None:
        """把「标准化窗口」那一行的单位写清楚：交易日 / 根（旧口径）。

        两种口径差几十倍（1h 上 252 天 = 1764 根），标签写错等于让用户以为
        自己在调一年窗口、实际在调七年 —— 而且数字看着完全合法。
        """
        sld = (getattr(self, "fparam_widgets", {}) or {}).get("window")
        lbl = getattr(sld, "_label", None) if sld is not None else None
        # 下拉框也跟着存档走：载入策略时 `_fwin_unit` 已被 `_apply_factor_cfg`
        # 改掉，不同步的话界面上写着「交易日」而实际按「根」在跑
        cb = getattr(self, "cb_fwinunit", None)
        if cb is not None:
            want = "bar" if str(getattr(self, "_fwin_unit", "day")) == "bar" else "day"
            j = cb.findData(want)
            if j >= 0 and cb.currentIndex() != j:
                cb.blockSignals(True)
                cb.setCurrentIndex(j)
                cb.blockSignals(False)
        if lbl is None:
            return
        if str(getattr(self, "_fwin_unit", "day")) == "bar":
            lbl.setText("标准化窗口（根・旧）")
            lbl.setToolTip(
                "这条策略是老口径：窗口单位是 **bar 根数**（当年按「252 × 每天\n"
                "根数」算出来直接存下来的）。数值原样保留，一个数字都没动。\n\n"
                "新建的策略按**交易日**：252 = 一年，换到分钟周期会自动折算。")
        else:
            lbl.setText("标准化窗口（交易日）")
            lbl.setToolTip(
                "单位是**交易日**。252 = 一年。\n"
                "5 分钟图上会自动折成约一万两千根（同一段时间），不用自己乘 48。\n"
                "这条窗口同时是标准化窗口和 IC 统计窗口。")

    def _apply_factor_cfg(self, cfg: dict) -> None:
        if not cfg:
            return
        # 窗口单位先定：老存档里没有 `window_unit`，那批 window 存的是 **bar
        # 根数**（库里 778 条策略，1h 的 1764、30m 的 2822 都是「252 × 每天
        # 根数」）。当交易日显示的话，用户看到的「252」其实是一条七年窗口，
        # 标签必须跟着说实话；保存时也照旧写回「根」，不动它的数字
        unit = str(cfg.get("window_unit") or "bar").strip().lower()
        self._fwin_unit = "bar" if unit == "bar" else "day"
        self._sync_window_unit_label()
        for name, wdg in self.fparam_widgets.items():
            if name not in cfg:
                continue
            try:
                v = int(round(float(cfg[name]) * self.fparam_scales.get(name, 1)))
            except (TypeError, ValueError):
                continue
            # 🔴 滑块会把超量程的值**静默钳到上限**：库里 window=4788 的策略载入后
            # 变成 500，用户什么都没动、一保存就把这条策略改掉了，而且界面上看不出
            # 任何异常（数字就那么显示着，像个合法值）。载入时遇到超量程就把量程
            # 撑到那个值 —— 宁可不整齐，也不能替用户改数据。
            if v > wdg.maximum():
                wdg.setMaximum(v)
            wdg.setValue(v)
        for key, cb in (("model", self.cb_fmodel), ("orient", self.cb_forient),
                        ("method", getattr(self, "cb_fmethod", None)),
                        # 过滤时机（否决 / 延后 / 离场）。`_factor_cfg()` 一直在
                        # 往外写它，这里却没读回来 —— 「规则 + 因子过滤」存进
                        # 策略库再载入，三个时机永远回到默认的「只在开仓时否决」
                        ("filter_mode", self.cb_filter_when)):
            if cb is None:
                continue
            v = cfg.get(key)
            if v:
                i = cb.findData(v)
                if i >= 0:
                    # 载入配置不是用户操作：必须挡住信号。`method` 那一项
                    # 现在连着 `_on_global_method_changed`，不挡的话每次
                    # 载入策略都白排一次回测
                    cb.blockSignals(True)
                    cb.setCurrentIndex(i)
                    cb.blockSignals(False)
        # 合并训练的勾选框：之前没存进配置，导致回测走合训、训练和实盘走
        # 逐品种，三者不一致。现在从 `factor_cfg` 里恢复
        if hasattr(self, "chk_ml_pool"):
            self.chk_ml_pool.setChecked(bool(cfg.get("pooled", False)))
        # ---- 稀疏采样（只在信号触发时建样本）----
        #
        # `_factor_cfg()` 一直把 `sample_mode` / `trigger_*` 写进 `factor_cfg`，
        # 但这里一个都没读回来 —— 存进策略库再从库里载入，勾是空的、档位全是
        # 默认值。用户看到的是「策略库里没有这一项」，实际是存了没恢复。
        #
        # 只在 `sample_mode == "trigger"` 时动那组触发控件：老配置（非稀疏）
        # 里存的是占位默认值（档数 0、每档 1.0σ、冷却 0），无条件灌回去会把
        # 用户调好的 3 档 / 0.5σ / 10 根悄悄改成 0 / 1.0 / 0。
        sparse = str(cfg.get("sample_mode") or "all") == "trigger"
        if hasattr(self, "chk_sparse"):
            self.chk_sparse.blockSignals(True)
            self.chk_sparse.setChecked(sparse)
            self.chk_sparse.blockSignals(False)
            # 参数区跟着展开：`_on_sparse_toggled` 会顺手排一次回测，这里只要
            # 显隐（`apply_config` 末尾自己会算一遍）
            if hasattr(self, "sparse_body"):
                self.sparse_body.setVisible(sparse)
        if sparse:
            self._apply_trigger_cfg(cfg)
        # 规则触发的参数：`factor_cfg` 里只存了**当时那条规则**那一份（配置是
        # 一份，不是一张表），所以按它自己的 `trigger_rule` 归位
        tp = cfg.get("trigger_params") or {}
        tr = str(cfg.get("trigger_rule") or "")
        if isinstance(tp, dict) and tp and tr:
            self.trig_rule_params[tr] = {k: v for k, v in tp.items()}
        self._sync_trigger_src()

        # ---- 多因子组合的权重口径 ----
        if hasattr(self, "cb_fweight"):
            i = self.cb_fweight.findData(str(cfg.get("weight_mode") or "equal"))
            if i >= 0:
                self.cb_fweight.blockSignals(True)
                self.cb_fweight.setCurrentIndex(i)
                self.cb_fweight.blockSignals(False)
            if hasattr(self, "sp_ic_rebal") and cfg.get("ic_rebal"):
                _v = int(cfg["ic_rebal"])
                # 同 `_apply_factor_cfg`：超量程先撑量程，别让 QSpinBox 悄悄改数
                if _v > self.sp_ic_rebal.maximum():
                    self.sp_ic_rebal.setMaximum(_v)
                self.sp_ic_rebal.setValue(_v)
            # 权重列：只把配置里有的键写回去，其余保持表格里的现值。
            # 整表重灌会把用户在界面上刚改过的权重冲掉
            wts = cfg.get("weights") or {}
            if isinstance(wts, dict) and wts:
                for r in range(self.tbl_fmulti.rowCount()):
                    item = self.tbl_fmulti.item(r, COL_NAME)
                    wt = self.tbl_fmulti.item(r, COL_W)
                    if item is None or wt is None:
                        continue
                    k = str(item.data(Qt.UserRole))
                    if k in wts:
                        wt.setText(f"{float(wts[k]):g}")
            self._sync_weight_ui()

        # ---- 出场规则 ----
        em = str(cfg.get("exit_mode") or "score")
        sl = bool(cfg.get("exit_sl"))
        ns = bool(cfg.get("exit_no_score"))
        nf = bool(cfg.get("exit_no_flip"))
        # 口径是 score、没开止损、也没勾「不按分数出场」= 全默认，清空。
        # **不能只看 exit_mode**：只勾了止损（或只勾了「不按分数出场」）、
        # 口径仍是「分数出场」时，按老写法会把那一项一起丢掉，表现就是
        # 「存进策略库再载回来，止损 / 不按分数出场没了」
        self.exit_cfg = {} if (em == "score" and not sl and not ns and not nf) else {
            "exit_mode": em,
            "exit_tiers": [[float(a), float(b)] for a, b in
                           (cfg.get("exit_tiers") or [[2.0, 2.0], [4.0, 1.2], [6.0, 0.8]])],
            "exit_abs_atr": float(cfg.get("exit_abs_atr") or 2.0),
            "exit_box_bars": int(cfg.get("exit_box_bars") or 20),
            "exit_box_buf": float(cfg.get("exit_box_buf") or 0.0),
            "exit_atr_n": int(cfg.get("exit_atr_n") or 14),
            "exit_sl": sl,
            "exit_sl_atr": float(cfg.get("exit_sl_atr") or 2.0),
            "exit_no_score": ns,
            "exit_no_flip": nf,
        }
        self._sync_exit_summary()

    def _apply_trigger_cfg(self, cfg: dict) -> None:
        """把 `factor_cfg` 里那组触发参数灌回控件（只在稀疏采样开启时调）。"""
        keys = [str(k) for k in (cfg.get("trigger_keys") or []) if k]
        for cb, key in ((getattr(self, "cb_trig1", None), keys[0] if keys else ""),
                        (getattr(self, "cb_trig2", None),
                         keys[1] if len(keys) > 1 else "")):
            if cb is None:
                continue
            i = cb.findData(key) if key else 0
            cb.blockSignals(True)
            cb.setCurrentIndex(i if i >= 0 else 0)
            cb.blockSignals(False)
        rule = str(cfg.get("trigger_rule") or "")
        if hasattr(self, "cb_trig_rule"):
            i = self.cb_trig_rule.findData(rule) if rule else 0
            self.cb_trig_rule.blockSignals(True)
            self.cb_trig_rule.setCurrentIndex(i if i >= 0 else 0)
            self.cb_trig_rule.blockSignals(False)
        if hasattr(self, "cb_trig_side"):
            i = self.cb_trig_side.findData(str(cfg.get("trigger_side") or "both"))
            self.cb_trig_side.blockSignals(True)
            self.cb_trig_side.setCurrentIndex(i if i >= 0 else 0)
            self.cb_trig_side.blockSignals(False)
        for name, val, is_int in (("sp_trig_z", cfg.get("trigger_z"), False),
                                  ("sp_trig_tiers", cfg.get("trigger_tiers"), True),
                                  ("sp_trig_span", cfg.get("trigger_span"), False),
                                  ("sp_trig_cool", cfg.get("trigger_cool"), True)):
            wdg = getattr(self, name, None)
            if wdg is None or val is None:
                continue
            try:
                wdg.blockSignals(True)
                wdg.setValue(int(val) if is_int else float(val))
            except (TypeError, ValueError):
                pass
            finally:
                wdg.blockSignals(False)
        for name, key in (("chk_trig_flip", "trigger_flip"),
                          ("chk_trig_rule_flip", "trigger_rule_flip")):
            wdg = getattr(self, name, None)
            if wdg is not None:
                wdg.blockSignals(True)
                wdg.setChecked(bool(cfg.get(key, False)))
                wdg.blockSignals(False)

    def _on_load_library(self) -> None:
        """从策略库挑一条，把它的品种 / 周期 / 策略 / 参数灌回界面。

        只灌界面、不写 `last_config`：用户多半是「拿这条当起点改一改」，
        直接落盘的话下次启动会被它顶掉，而他原来那套配置就找不回来了。
        """
        lib = SStore.library_view()
        if not lib:
            self.lbl_status.setText("策略库是空的。先调好一套参数，点「存入策略库」")
            return
        dlg = LibraryDialog(
            lib, self, title="加载策略",
            hint="选一条模板，把它的品种、周期、策略和参数灌回左边。"
                 "［内置］那批是随版本发布的教学范例，载入只是填界面，"
                 "不会改动它们，也不会自动保存。",
        )
        with self._modal_guard(dlg):
            if dlg.exec() != QDialog.Accepted:
                return
            sid = dlg.sid()
        cfg = next((c for c in lib if c.sid == sid), None)
        if cfg is None:
            return
        try:
            # **加载不自动回测**：有些策略跑一遍要几分钟，用户只是想把参数摆到
            # 界面上改一改。灌配置期间把 `_schedule` 关掉，灌完由他自己点
            # 「策略回测」
            self._quiet_load = True
            self.apply_config(cfg)
        except Exception as exc:  # noqa: BLE001
            self.lbl_status.setText(f"加载失败：{exc}")
            return
        finally:
            self._quiet_load = False
            self._pending = False
        self.lbl_status.setText(
            f"已加载「{cfg.title()}」。参数已摆好，点「策略回测」跑一遍"
            "（改完想留住就点「保存配置」）"
        )

    def _on_save_config(self) -> None:
        cfg = self._current_config()
        if not cfg.symbol:
            self.lbl_status.setText("还没选标的，无法保存配置")
            return
        SStore.save_last(cfg)
        msg = "已保存配置，下次打开自动恢复"
        if self.chk_to_portfolio.isChecked():
            # 连点两下会加两条一模一样的策略，跑起来就是双倍仓位。同一个策略
            # 的同一套参数已经在组合里就不再追加。
            same = [c for c in SStore.load_portfolio() if c.same_shape(cfg)]
            if same:
                msg += "；组合里已有相同配置，没有重复添加"
            else:
                item = SStore.add_to_portfolio(cfg)
                msg += f"；已加入策略交易列表：{item.title()}"
        self.lbl_status.setText(msg)

    def _on_save_library(self) -> None:
        cfg = self._current_config()
        if not cfg.symbol:
            self.lbl_status.setText("还没选标的，无法存入策略库")
            return
        replaced = False
        try:
            saved = SStore.add_to_library(cfg)
        except SStore.NameConflict as exc:
            if exc.builtin or exc.item is None:
                # 和内置模板重名：不能存，只能改名。左侧列表分「内置 / 我的」
                # 两组，同名之后用户和 Agent 都指代不清
                self.lbl_status.setText(str(exc))
                self._publish(str(exc), True)
                return
            # 和自己库里的一条重名：可以存，问一句要不要覆盖它
            if not self._confirm_overwrite(exc.item):
                self.lbl_status.setText(
                    f"没有覆盖，「{exc.item.title()}」保持原样，这次没存")
                return
            try:
                saved = SStore.add_to_library(cfg, overwrite=True)
                replaced = True
            except ValueError as exc2:      # noqa: BLE001 - 兜底，别再炸一次
                self.lbl_status.setText(f"覆盖失败：{exc2}")
                self._publish(f"覆盖失败：{exc2}", True)
                return
        except ValueError as exc:
            self.lbl_status.setText(str(exc))
            self._publish(str(exc), True)
            return
        msg = (f"已覆盖策略库里的「{saved.title()}」" if replaced
               else f"已存入策略库：{saved.title()}")
        if self.chk_to_portfolio.isChecked():
            item = SStore.add_to_portfolio(cfg)
            msg += f"；已加入策略交易列表：{item.title()}"
        self.lbl_status.setText(msg)

    def _confirm_overwrite(self, old) -> bool:
        """「库里已经有同名的了，要覆盖吗」。默认停在「不覆盖」上。

        默认按钮给「取消」：覆盖会把原来那条的参数换成现在这套，点错一次
        之前调好的东西就没了，而且不可撤销。想覆盖的人多按一下不费事，
        误触一次代价很大。
        """
        box = QMessageBox(self)
        box.setWindowTitle("策略已存在")
        box.setIcon(QMessageBox.Question)
        box.setText(f"策略库里已经有「{old.title()}」了")
        box.setInformativeText(
            "同名可以存，但会覆盖库里那一条：参数换成现在这套，"
            "名字、创建时间和它在列表里的位置保持不变。\n\n"
            "不想覆盖的话点「取消」，然后给这次的策略改个名字再存。"
        )
        yes = box.addButton("覆盖", QMessageBox.AcceptRole)
        no = box.addButton("取消", QMessageBox.RejectRole)
        box.setDefaultButton(no)
        with self._modal_guard(box):
            box.exec()
            return box.clickedButton() is yes

    def _restore_last_config(self) -> None:
        """启动时恢复上次保存的配置。

        失败就静默留在默认状态 —— 一份配置读不出来不该挡住程序启动。

        **没有存过配置（首次启动 / 换机器）时也要算一次首屏。** 以前这里直接
        return，于是全新安装打开程序看到的是空白的 K 线区 —— 参数栏里明明摆着
        「沪铜 · MA 双均线」，图上一根 K 线都没有，看起来像没加载出数据。默认
        品种 + 默认策略本来就有结果可算，先算一遍再让用户去点按钮才是对的。
        """
        try:
            cfg = SStore.load_last()
        except Exception:  # noqa: BLE001
            cfg = None
        if cfg is None or not cfg.symbol:
            self._run_first_screen()
            return
        # 多品种一跑就是 N 条曲线（78 个品种的 5 分钟能跑几分钟）。启动时不该
        # 悄悄占住界面 —— 参数照样摆好，等用户自己点「策略回测」
        multi = len(cfg.symbols or []) >= 2
        try:
            self._booting = True
            if multi:
                self._quiet_load = True
            self.apply_config(cfg)
            if multi:
                # 首屏不能是一片空白：图区写一句话说清「为什么没跑」，而不是让
                # 人对着空画布怀疑数据没加载出来
                self.view.clear(
                    f"已恢复多品种配置（{len(cfg.symbols)} 个品种 · {cfg.period}）。\n"
                    "启动时不自动回测 —— 点「策略回测」看等权组合的净值曲线。"
                )
            self.lbl_status.setText(
                f"已恢复上次配置：{cfg.title()}"
                + ("。多品种不自动回测，点「策略回测」跑一遍" if multi else "")
            )
        except Exception as exc:  # noqa: BLE001
            self.lbl_status.setText(f"恢复上次配置失败：{exc}")
        finally:
            self._booting = False
            self._quiet_load = False
            self._pending = False

    def _run_first_screen(self) -> None:
        """首次启动：拿默认品种 + 默认策略把首屏算出来。

        和恢复配置走同一条「先画窗口再算」的路径（`_booting` 让 `_schedule` 走
        220ms 定时器），不然同步算会让窗口等回测跑完才第一次绘制。
        这里不看自动回测开关 —— 首屏本来就该有东西，不是「改参数触发的重算」。
        """
        if not self.store.symbols:
            return
        try:
            self._booting = True
            self._schedule(immediate=True, force=True)
        except Exception as exc:  # noqa: BLE001
            self.lbl_status.setText(f"首屏回测失败：{exc}")
        finally:
            self._booting = False

    # ---------------------------------------------------------- 调度
    def _run_from_button(self) -> None:
        """「策略回测」按钮：显式跑一次，不看自动开关。

        不能直接把 `clicked` 连到 `run_analysis` —— `clicked` 带一个 bool，
        会当成 `df_override=False` 传进去，后面 `df.empty` 就炸了。
        """
        self._pending = False
        # 上一批的失败清单还挂在状态栏 tooltip 上会把新结果说成失败，先清
        self._set_status_tip("")
        self.run_analysis()

    def _on_auto_run_toggled(self, on: bool) -> None:
        # 勾上之前先讲清楚代价：勾了之后**每动一次界面**都会重跑，单品种几秒、
        # 多品种几分钟。用户点了「还是手动」就把勾退回去
        if on and not getattr(self, "_booting", False) and not self._confirm_auto_run():
            # `setChecked` 会再进来一次走关闭分支，所以这里直接返回，不碰 `_auto_pref`
            self.chk_auto.setChecked(False)
            return
        # 记住用户自己的选择：勾了多品种会被强制关掉，回到单品种时得还原成
        # 他上次选的那样，不能把「我本来开着自动」这个偏好一起清掉
        self._auto_pref = bool(on)
        # 从「手动」切回「自动」时，界面上的参数可能已经和右边结果对不上了 ——
        # 补算一次，否则要等到下次改参数才更新
        if on and not getattr(self, "_booting", False):
            self._schedule()

    def _confirm_auto_run(self) -> bool:
        """勾「改参数自动回测」时的说明。返回用户是不是真的要开。"""
        box = QMessageBox(self)
        box.setWindowTitle("改参数自动回测")
        box.setIcon(QMessageBox.Question)
        box.setText("勾上之后，这个页面每动一次都会重跑一遍回测")
        box.setInformativeText(
            "会触发重算的改动：参数滑块、策略、周期、回测区间、仓位、\n"
            "品种、品种类别、市场。\n\n"
            "单品种一次几秒以内 —— 改完直接看曲线，不用每次点「策略回测」，"
            "做单品种研究效率很高。\n"
            "多品种一次要跑 N 个品种，几分钟到十几分钟都正常（多品种会放到"
            "后台跑，界面不会卡，但勾着它只会让你等得更久，所以多品种仍是手动）。"
        )
        yes = box.addButton("开启自动回测", QMessageBox.AcceptRole)
        box.addButton("还是手动", QMessageBox.RejectRole)
        box.setDefaultButton(yes)
        with self._modal_guard(box):
            box.exec()
            return box.clickedButton() is yes

    @property
    def _auto_run(self) -> bool:
        """改参数要不要自动重算。多品种一律 False（勾选框此时是灰的）。"""
        if not hasattr(self, "chk_auto"):
            return True
        return bool(self.chk_auto.isChecked()) and not self._multi_symbols()

    def _sync_auto_run(self) -> None:
        """多品种强制手动：勾选框置灰且不勾。

        多品种一次要跑 N 个品种，自动重算等于「改一下等十几分钟」。后台线程
        只保证界面不卡，不会让这一批跑得更快 —— 所以这里仍然不给选。
        """
        if not hasattr(self, "chk_auto"):
            return
        multi = bool(self._multi_symbols())
        want = False if multi else bool(getattr(self, "_auto_pref", False))
        self.chk_auto.blockSignals(True)
        self.chk_auto.setChecked(want)
        self.chk_auto.blockSignals(False)
        self.chk_auto.setEnabled(not multi)
        self.chk_auto.setToolTip(
            "多品种一律手动：一次要跑 N 个品种，几分钟到十几分钟，\n"
            "自动重算只会让你等得更久。点上面的「策略回测」才开始。"
            if multi else
            "勾上：改参数 / 换品种立刻重算。单品种一次几秒，研究起来很顺手。\n"
            "不勾：只改界面，点上面的「策略回测」才算。"
        )

    def _hint_manual(self) -> None:
        """手动模式下参数变了：告诉用户去点按钮，别让人以为界面卡了。"""
        if hasattr(self, "lbl_status"):
            self.lbl_status.setText("参数已改 —— 点「策略回测」重算")

    @contextmanager
    def _modal_guard(self, dlg=None, reschedule: bool = True):
        """跑模态对话框的上下文：期间冻结重算，退出时把弹窗交给 Qt 删。

        两件事（都是 2026-12-08 三次 `_purecall` 崩溃的修复）：

        1. **冻结 `_schedule`**：`exec()` 的嵌套循环会让 220/600ms 的定时器
           照常触发，`run_analysis` 于是边重画边 `deleteLater()` 旧控件 ——
           布局重算撞上死掉的 QWidget，就是 dump 里那条
           `_purecall` → `ucrtbase!abort` → fastfail=7。
        2. **`deleteLater()` 显式收尾**：对话框是每次新建的局部变量，
           交给 Python GC 删会和 Qt 的父子析构抢同一个 QObject（dump 栈上正
           是 shiboken 的 `runDeletionInMainThread` 在删一个半死的 QDialog）。
           交给 Qt 自己排删除，Python 侧只留一个失效包装器。

        用法：`with self._modal_guard(dlg): rc = dlg.exec()`
        注意 `dlg.values()` 要在这个 with **里面**读（外面已经被标删了）。
        调用方自己会补一次重算时传 `reschedule=False`，免得算两遍。
        """
        self._modal_depth = getattr(self, "_modal_depth", 0) + 1
        try:
            yield
        finally:
            self._modal_depth -= 1
            if dlg is not None:
                dlg.deleteLater()
            if not self._modal_depth:
                had = getattr(self, "_pending_modal", False)
                self._pending_modal = False
                # 弹窗期间攒下的那一次重算，等这一轮事件处理完再补
                if had and reschedule:
                    QTimer.singleShot(0, lambda: self._schedule(immediate=True))

    def _schedule(self, *_, immediate: bool = False, force: bool = False) -> None:
        if getattr(self, "_modal_depth", 0):
            # 🔴 弹窗的 `exec()` 是**嵌套事件循环**（2026-12-08 三次崩溃）：
            # 那期间排着的 220/600ms 定时器照常 fire，`deleteLater()` 也会被
            # 立刻执行。于是「重建参数滑杆 → 旧滑杆 deleteLater → 布局还在算
            # sizeHint」会撞到一个已经析构的 QWidget：dump 里是
            # `_purecall`（纯虚函数，vptr 已被回退到基类）→ `_invoke_watson`
            # → fastfail=7，进程直接消失，Python 抓不到。
            # 所以模态期间只记账，等弹窗彻底关掉再补跑一次（见 `_modal_guard`）。
            self._pending_modal = True
            return
        if not self.store.symbols:
            return
        if getattr(self, "_quiet_load", False):
            # 正在灌一份配置（加载策略 / Agent 换配置）。中间会触发几十次
            # `currentIndexChanged`，每一次都排一次回测的话，一条 78 品种的策略
            # 光「加载」就要跑好几分钟。灌完由调用方决定要不要算
            self._pending = False
            return
        if immediate:
            # 立刻算这一下已经把「等会儿要算」的那次抵掉了。不清掉 `_pending`，
            # 220ms 后那个定时器还会再跑一遍 —— 恢复上次配置时启动就白白多算
            # 一次（一次 1 秒起，图上还要重画一遍），看着像卡住。
            self._pending = False
            if getattr(self, "_booting", False):
                # 启动阶段恢复配置：先让窗口画出来再算。同步算的话，窗口要等
                # 回测跑完才第一次绘制 —— 用户看到的就是「打开就卡住」。
                self._schedule(force=True)
                return
            if not force and not self._auto_run:
                # 手动模式连「换品种 / 换策略族」也不自动算：多品种一次几分钟，
                # 用户要的是「参数摆好，点一下」。界面照常跟着变，只是不动结果
                self._hint_manual()
                return
            self.run_analysis()
            return
        if not force and not self._auto_run:
            # 手动模式：参数只改界面，不动结果。多品种永远走这条 —— 一次跑
            # 几分钟，谁也不想改个下拉等三分钟
            self._pending = False
            self._hint_manual()
            return
        if self._pending:
            return
        self._pending = True
        # 机器学习要跑几十折 walk-forward，拖滑杆时 220ms 就重算一次会把线程
        # 反复打断。给 ML 更长的防抖，让人先拖完再算。
        # 截面整条路现在也在后台线程里，一次要算几十个品种的分数面板 —— 同样
        # 给 600ms，不然拖一下滑杆会排出七八个线程
        slow = self.family == FAMILY_CROSS or (
            self.factor_mode == "ml"
            and (self.family == FAMILY_FACTOR or self._filter_active()))
        delay = 600 if slow else 220
        QTimer.singleShot(delay, self._deferred_run)

    def _deferred_run(self) -> None:
        if not self._pending:
            return                  # 已经被一次 immediate 顶掉了
        self._pending = False
        self.run_analysis()

    # ---------------------------------------------------------- 核心计算
    def _current_item(self) -> dict:
        key = self.cb_symbol.currentData()
        for it in self.store.items:
            if it["key"] == key:
                return it
        return {"key": key, "symbol": key or "", "name": "", "exchange": ""}

    def _factor_cfg(self) -> fstrat.FactorConfig:
        """从滑块读出因子配置。缺失的参数（被隐藏的）走默认值。"""
        def get(name, default):
            sld = self.fparam_widgets.get(name)
            if sld is None:
                return default
            return sld.value() / self.fparam_scales.get(name, 1)

        sparse = bool(getattr(self, "chk_sparse", None) and self.chk_sparse.isChecked())
        # 出场规则只在「因子策略」下带出去（见下面 exit_mode 那段）
        _ex = self.exit_cfg if self.family == FAMILY_FACTOR else {}
        return fstrat.FactorConfig(
            window=int(get("window", 252)),
            # 单位跟着**载入的那条策略**走：老策略是「根」，改任何别的参数
            # 都不该顺手把它换成交易日（那会把 252 根变成 252 天，窗口直接
            # 放大几十倍，而且存下去就再也回不来了）
            window_unit=str(getattr(self, "_fwin_unit", "day") or "day"),
            horizon=int(get("horizon", 5)),
            entry_z=float(get("entry_z", 1.0)),
            exit_z=float(get("exit_z", 0.3)),
            orient=self.cb_forient.currentData() or "auto",
            # 标准化口径：z-score 还是分位。两者都映射到 ±4，
            # 所以换口径不用重算阈值（但同一阈值的分位含义不同）
            method=((self.cb_fmethod.currentData() or "z")
                    if hasattr(self, "cb_fmethod") else "z"),
            # 逐因子覆盖（只有表格里选了 z / 分的才在里面）。组合里可以
            # 「仓单走分位 + 动量走 z」，依据见 reports/factor_norm_ab.md
            method_of=(self._factor_method_of()
                       if hasattr(self, "tbl_fmulti") else {}),
            reverse={k: True for k in self._reversed_factor_keys()},
            # 跨周期因子：{因子键: 周期}，没配的因子跟策略周期走
            factor_periods=self._factor_periods(),
            model=self.cb_fmodel.currentData() or mlmodels.DEFAULT_MODEL,
            train_window=int(get("train_window", 1000)),
            step=int(get("step", 180)),
            filter_mode=self.cb_filter_when.currentData() or "entry",
            long_th=float(get("long_th", 0.0)),
            short_th=float(get("short_th", 0.0)),
            sample_mode="trigger" if sparse else "all",
            trigger_keys=self._trigger_keys() if sparse else [],
            trigger_rule=(self.cb_trig_rule.currentData() or "") if sparse else "",
            # 参数跟着选中的那条规则走：换规则就换一套，别把上一条规则的参数
            # 塞给这一条（`run_strategy` 会忽略多余键，但「参数明明调过却没用上」
            # 这种错更难查）
            trigger_params=(dict(self.trig_rule_params.get(
                self.cb_trig_rule.currentData() or "") or {}) if sparse else {}),
            trigger_side=(self.cb_trig_side.currentData() or "both") if sparse else "both",
            trigger_z=float(self.sp_trig_z.value()) if sparse else 1.0,
            trigger_tiers=int(self.sp_trig_tiers.value()) if sparse else 0,
            trigger_span=float(self.sp_trig_span.value()) if sparse else 1.0,
            trigger_cool=int(self.sp_trig_cool.value()) if sparse else 0,
            trigger_flip=bool(sparse and self.chk_trig_flip.isChecked()),
            trigger_rule_flip=bool(sparse and self.chk_trig_rule_flip.isChecked()),
            pooled=bool(getattr(self, "chk_ml_pool", None)
                        and self.chk_ml_pool.isChecked()
                        and self.family == FAMILY_FACTOR
                        and self.factor_mode == "ml"),
            # 多因子组合的权重口径。等权时不带权重表 —— 带上了也没人看，
            # 还会让「参数」那一列的字变长
            weight_mode=((self.cb_fweight.currentData() or "equal")
                         if hasattr(self, "cb_fweight") else "equal"),
            weights=(self._multi_weights()
                     if hasattr(self, "cb_fweight")
                     and self.cb_fweight.currentData() == "custom" else {}),
            ic_rebal=(int(self.sp_ic_rebal.value())
                      if hasattr(self, "sp_ic_rebal") else 60),
            # 出场规则：空 dict = 全默认（分数出场）。只在「因子策略」下带出去 ——
            # 截面 / 因子过滤不摆这个入口，配置里却可能残留上一次设的值，
            # 带出去就会在截面时序腿里悄悄生效（那边没有出场这个概念）
            exit_mode=str(_ex.get("exit_mode") or "score"),
            exit_tiers=list(_ex.get("exit_tiers")
                            or [[2.0, 2.0], [4.0, 1.2], [6.0, 0.8]]),
            exit_abs_atr=float(_ex.get("exit_abs_atr") or 2.0),
            exit_box_bars=int(_ex.get("exit_box_bars") or 20),
            exit_box_buf=float(_ex.get("exit_box_buf") or 0.0),
            exit_atr_n=int(_ex.get("exit_atr_n") or 14),
            # 止损独立于 exit_mode：口径选「分数出场」也照样带出去
            exit_sl=bool(_ex.get("exit_sl")),
            exit_sl_atr=float(_ex.get("exit_sl_atr") or 2.0),
            # 「不使用离场阈值出场」同理，也是独立开关
            exit_no_score=bool(_ex.get("exit_no_score")),
            # 更彻底一层：分数反向也不平（隐含上一条）
            exit_no_flip=bool(_ex.get("exit_no_flip")),
        )

    def run_analysis(self, df_override: pd.DataFrame | None = None) -> None:
        # 🔴 重入保护（2026-12-07）。`run_analysis` 有三条进入口：
        # `_deferred_run` 的 220ms 定时器、`_schedule(immediate=True)`、
        # 以及实时推送。其中定时器是在 Qt 事件循环里跑的，而弹窗的
        # `exec()` 会开**嵌套循环** —— 那期间排着的定时器照样会触发。
        # 两次回测同时操作同一批 matplotlib 画布 / 同一个 `ResultView`，
        # 就是「C++ 层崩、Python 抓不到」那种现场（dump: fastfail=7）。
        #
        # 用**计数器**而不是布尔：`_finish` 里还会同步回调一次（规则策略那条
        # 路），布尔会在自己内部把自己挡掉。
        if getattr(self, "_in_analysis", 0):
            # 正在算就只记一笔，等这次算完由 `_pending` 那一轮接手
            self._pending = True
            return
        if getattr(self, "_modal_depth", 0):
            # 🔴 模态弹窗的嵌套事件循环里一律不算（2026-12-08 三次 `_purecall`）。
            # `_schedule` 那道门闩管的是定时器入口，这里再拦一道：实时推送、
            # 后台线程 `finished` 回调也是投递到主线程的，`exec()` 期间照样
            # 会被处理，同样是「边重画边删控件树」。
            self._pending_modal = True
            return
        self._in_analysis = 1
        try:
            self._run_analysis_inner(df_override)
        finally:
            self._in_analysis = 0

    def _run_analysis_inner(self, df_override: pd.DataFrame | None = None) -> None:
        # 崩溃取证：进来先记一笔，崩在取数 / 算信号 / 画图哪一段都能看出来
        _stage(f"回测-准备（{self.cb_symbol.currentData() or '-'} "
               f"{self._period()} {self.family}）")
        # 上一批多品种还在后台跑的话先叫停：新一轮一起手它就过时了，
        # 不叫停的话它跑完还会把图抢回去
        self._drop_stale_multi()
        # 选了具体合约 / 期权合约：整张图只画那一条 K 线，策略和回测都不跑。
        # 放在截面 / 多品种之前 —— 合约是一个具体的到期品种，谈不上组合。
        # 也放在 `df_override` 之前：实时只喂主连，合约不走那条路。
        pick = getattr(self, "contract_pick", None)
        ckey = pick.contract() if pick is not None else ""
        if ckey:
            self._show_single_view()
            cdf = self._contract_df(ckey)
            if cdf is None or cdf.empty:
                per = PERIOD_LABEL.get(self._period(), self._period())
                extra = ("\n5 分钟期权只下了中金所的 IO / MO / HO —— 换成日线或 1 小时看"
                         if self._period() == "5m" and
                         pick.mode() == ContractPicker.MODE_OPTION else
                         "\n合约没成交过就没有 K 线 —— 换一个行权价 / 月份，"
                         "或者去「数据管理 → 天勤」补一次")
                self._clear_chart(f"{ckey} 在本地没有 {per} 数据" + extra)
                return
            self._show_contract(ckey, cdf)
            return
        # 截面策略和多品种回测都是「一批品种 → 一条组合净值」，和单品种那条
        # K 线路径完全不是一回事，先分出去
        if self.family == FAMILY_CROSS:
            _stage("回测-截面策略")
            self._run_cross()
            return
        syms = self._multi_symbols()
        if syms:
            _stage(f"回测-多品种（{len(syms)} 个）")
            self._run_multi(syms)
            return
        self._show_single_view()
        skey = self.cb_symbol.currentData()
        if not skey:
            return
        period = self._period()
        # 实时推送时由调用方把「本地历史 + 实时段」拼好的表递进来，
        # 否则从本地仓库读。
        _stage(f"回测-读行情（{skey} {period}）")
        df = df_override if df_override is not None else self.store.get(skey, period)
        if df is None or df.empty:
            why = getattr(self.store, "last_error", "")
            if "另一个程序正在使用" in why or "Cannot open file" in why:
                self._clear_chart(
                    "行情库正被下载脚本占用（DuckDB 单文件排他锁）\n"
                    "等下载跑完，或先停掉 download_tq.py 再看图"
                )
            elif period == PERIOD_1D:
                self._clear_chart(f"{skey} 数据缺失")
            elif period == PERIOD_1D_TQ:
                self._clear_chart(
                    f"{skey} 没有天勤日线数据\n"
                    "先跑：python download_tq.py --main 1d --all"
                )
            else:
                self._clear_chart(
                    f"{skey} 没有 {PERIOD_LABEL.get(period, period)} 数据\n"
                    f"先跑：python download_tq.py --main {period} --all"
                )
            return

        # 「回测区间」不只是显示窗口：策略和回测都只算这一段。5 分钟十年
        # 26 万根，因子评估 / 机器学习跑一遍要几十秒，而用户通常只想看最近两年。
        # 前面多留的预热段让均线一进入窗口就是暖的，图上会按区间裁掉。
        self._sync_range(self.cfg)
        df = replay.window_of(df, self._window_config())

        # 年化口径必须跟着周期走：5 分钟一年约 1.2 万根，按 252 算会把波动
        # 低估一个数量级、夏普虚高一个数量级。
        self.cfg.bars_per_year = bars_per_year(df.index)
        # 仓位口径每次重算都从界面读一遍：控件改了不一定重建 cfg，但这里一定跑
        self._apply_sizing(self.cfg)
        # 成本也要每次重算：换了品种 tick / 手续费就变了，档位也可能刚改过
        if self.market == "cn":
            self._apply_cost(self.cfg)
        item = self._current_item()
        if self.market == "cn":
            # 乘数和保证金率走「品种信息」：用户在数据页改过就以他改的为准，
            # 没改过就是 `specs` 反推出来的默认值（见 `symbols_info.defaults`）
            si = symbols_info.info(item.get("symbol", ""), item.get("exchange", ""))
            self.cfg.multiplier = float(si.get("mult") or 0) or 1.0
            self.cfg.margin_rate = float(si.get("margin") or 0) or 0.1
        else:
            self.cfg.multiplier, self.cfg.margin_rate = 1.0, 1.0

        self.df_raw = df
        rule_signal = None
        base_df = df

        if self.family == FAMILY_RULE:
            rkey = self.cb_strategy.currentData()
            if not rkey:
                return
            try:
                base_df = run_strategy(df, rkey, self._current_params(),
                                       reverse=self._rule_reverse())
            except Exception as exc:  # noqa: BLE001
                self.lbl_status.setText(f"策略计算失败：{exc}")
                self._publish(f"策略计算失败：{exc}", True)
                return
            rule_signal = base_df["signal"].to_numpy(int)

        if self._strategy_filter_active():
            sf = self._strategy_filter_payload(skey, period, df)
            if not sf:
                self.lbl_status.setText(
                    "按策略过滤还没选到有效的参考策略：只列同品种、周期 ≥ 本策略的库内策略")
                return
            if sf.get("ref_df") is None or sf["ref_df"].empty:
                self.lbl_status.setText(
                    f"参考策略「{sf['ref_cfg'].title()}」在 {skey} "
                    f"的 {sf['ref_period']} 周期没有行情数据")
                return
            self._start_factor_worker(df, [], None, rule_signal,
                                      base_period=period,
                                      strategy_filter=sf)
            return

        need_factor = (self.family == FAMILY_FACTOR) or self._filter_active()
        if not need_factor:
            _stage(f"回测-规则策略出结果（{self.cb_strategy.currentData() or '-'}）")
            self._finish(rule_signal_df=base_df,
                         label=STRATEGIES[self.cb_strategy.currentData()].label
                         + ("（反向）" if self._rule_reverse() else ""))
            _stage("")
            return

        keys = self._selected_factor_keys()
        if not keys:
            self.lbl_status.setText("没有选中因子")
            return
        if self.factor_mode == "ml" and len(keys) < 2:
            self.lbl_status.setText("机器学习多因子至少需要勾选 2 个因子")
            return

        cfg = self._factor_cfg()
        # 跨周期因子：先把别的周期的行情读出来（主线程，走仓库缓存）
        extra = self._extra_periods(cfg, keys, period, skey)
        # 🔴 **一律走后台线程**，不再只给机器学习开。原来这里写着「单因子 /
        # 多因子只要几十毫秒，同步算完即可」—— 那句只在几万根时成立。5m 十年
        # 是 **22 万根**，十几个因子 + 分位标准化实测要几秒，那几秒主线程转不动，
        # 用户看到的就是「策略研究页卡住」（2026-11-20）。
        # `FactorWorker` 两条分支本来就都写好了（`rule_signal=None` 走纯因子、
        # 否则走规则+过滤），和下面删掉的同步段是**同一对函数**，不存在第二套口径。
        self._start_factor_worker(df, keys, cfg, rule_signal,
                                  extra=extra, base_period=period)

    # ---------------------------------------------------- 多品种 / 截面
    def _key_parts(self, key: str) -> tuple[str, str]:
        """品种键拆成 (代码, 交易所)。美股的键就是代码本身，没有交易所。"""
        if self.market == "cn":
            sym, _, ex = key.rpartition("_")
            return sym, ex
        return key, ""

    def _key_label(self, key: str) -> str:
        for it in self.store.items:
            if it.get("key") == key:
                return it.get("label") or key
        return key

    def _frames_for(self, keys: list[str], period: str) -> tuple[dict, list[str]]:
        """按一批品种键取行情，统一裁到「回测区间」。缺数据的单独记下来。"""
        window_cfg = self._window_config()
        frames: dict[str, pd.DataFrame] = {}
        missing: list[str] = []
        for key in keys:
            df = self.store.get(key, period)
            if df is None or df.empty:
                missing.append(self._key_label(key))
                continue
            frames[key] = replay.window_of(df, window_cfg)
        return frames, missing

    def _backtest_job(self, key: str, df: pd.DataFrame,
                      n_legs: int = 1) -> BacktestJob:
        """把「界面上这套设置」+ 一个品种打包成一份能扔进线程的活。

        配置要**每个品种单独建一份**：成本按各自的 tick / 手续费算，乘数和保证金
        也各不相同。共用一份 `self.cfg` 会把上一个品种的 tick 带到下一个头上。

        `n_legs` 是多品种一次跑几个。多品种的含义是「一个账户的钱按品种数均分」，
        所以每个品种只拿 本金 ÷ N —— 和策略交易里的 `children_of` 同一个口径。
        不减的话同一份 540 万配置在回测里每个品种都按 540 万算手数，敞口是实盘的
        27 倍（2026-11-19 用户报的口径不一致）。

        这里读控件是**故意**的 —— 必须在主线程读完、打包成纯数据，线程里只跑算。
        """
        cfg = copy.copy(self.cfg)
        cfg.bars_per_year = bars_per_year(df.index)
        self._apply_sizing(cfg)
        if n_legs >= 2 and (getattr(cfg, "sizing", "capital") or "capital").lower() != "fixed":
            # 手数口径（capital / risk）和曲线起点都按同一份额折。
            # `fixed` 不折：手数写死在配置里，本来就不看本金
            cfg.capital = float(cfg.capital or 0) / n_legs
            cfg.risk_amount = float(cfg.risk_amount or 0) / n_legs
            cfg.initial_cash = float(cfg.initial_cash or 0) / n_legs
        sym, ex = self._key_parts(key)
        # 交易记录页按品种分开看要用它（多品种回测的每一笔都得知道自己是哪条腿）
        cfg.symbol = key
        if self.market == "cn":
            costs.apply(cfg, sym, ex, self.cb_cost.currentData() or None)
            si = symbols_info.info(sym, ex)
            cfg.multiplier = float(si.get("mult") or 0) or 1.0
            cfg.margin_rate = float(si.get("margin") or 0) or 0.1
        else:
            cfg.multiplier, cfg.margin_rate = 1.0, 1.0

        rule_key = (self.cb_strategy.currentData() or "") if self.family == FAMILY_RULE else ""
        fcfg = self._factor_cfg()
        fkeys = tuple(self._selected_factor_keys())
        return BacktestJob(
            key=key, label=self._key_label(key), df=df, cfg=cfg,
            family=self.family, rule_key=rule_key,
            rule_params=dict(self._current_params()) if rule_key else {},
            factor_mode=self.factor_mode,
            factor_keys=fkeys,
            factor_cfg=fcfg,
            filtered=bool(self._filter_active()),
            reverse=self._rule_reverse(),
            factor_extra=self._extra_periods(fcfg, list(fkeys),
                                             self._period(), key),
            factor_base_period=self._period(),
            strategy_filter=self._strategy_filter_payload(key, self._period(), df),
        )

    def _extra_periods(self, cfg, keys, base_period: str, key: str) -> dict:
        """跨周期因子要用的别的周期行情：`{周期: DataFrame}`。

        **必须在主线程里读**：行情仓库的缓存不是线程安全的，多品种又是 N 个
        线程同时跑；这里读成纯数据再进线程，线程里只算。

        取的是**全历史**，不按回测区间裁 —— 跨周期因子要的是「那个周期的根数」，
        裁到「近一年」的话周线只剩五十来根，252 根的窗口凑不满，因子全成 NaN。
        对齐时只用得上基准 bar 之前的那些值，多给的部分不会被看到
        （见 `align_to_base`）。

        取数口径同实盘引擎 `_period_extra()`：`store.local`（纯本地前复权，
        不拼实时尾巴）+ `frame_build.attach_aux`（天勤源衍生列）。
        """
        if not key:
            return {}
        sym, _, ex = str(key).rpartition("_")

        def _aux_only(p: str):
            df = self.store.local(key, p)
            if df is None or not len(df) or not (sym and ex):
                return df
            try:
                return frame_build.attach_aux(df, sym, ex, p, aux_dir=AUX_DIR)
            except Exception:  # noqa: BLE001 - 挂不上就按纯行情算
                return df

        # 不能拿 `cfg.factor_periods` 当闸门：周期已经编进因子实例 id
        # （`mom_60@1d_tq`），那个映射在新配置里是空的。要哪些周期由
        # `period_frames` 从 keys 里算，没有跨周期时它自然返回空 dict
        return fstrat.period_frames(
            cfg, list(keys), base_period,
            _aux_only,
            extra_keys=list(getattr(cfg, "trigger_keys", None) or []),
        )

    def _strategy_filter_payload(self, key: str, period: str,
                                 df: pd.DataFrame) -> dict | None:
        """主线程里把参考策略的数据备齐，进后台线程就只剩纯计算。

        返回 `None` 表示没开策略过滤；开了但库里找不到参考策略时返回
        `{}` 让调用方给出人话提示（绝不静默按「不过滤」跑）。
        """
        if not self._strategy_filter_active():
            return None
        ref = self._strategy_filter_cfg()
        if ref is None:
            return {}
        ref_period = str(ref.period or period)

        def _load(p: str):
            if p == period and df is not None:
                return df
            d = self.store.local(key, p)
            if d is not None and len(d) and "_" in str(key):
                try:
                    sym, _, ex = str(key).rpartition("_")
                    d = frame_build.attach_aux(d, sym, ex, p, aux_dir=AUX_DIR)
                except Exception:                   # noqa: BLE001
                    pass
            return d

        ref_df = _load(ref_period)
        # 参考策略本身若带跨周期因子，同样在主线程把副周期读好
        fcfg = replay.factor_config(ref.factor_cfg or {})
        extra = fstrat.period_frames(
            fcfg, list(ref.factor_keys or []), ref_period, _load)
        return {"ref_cfg": ref, "ref_df": ref_df,
                "base_period": period, "ref_period": ref_period,
                "extra": extra}

    def _run_multi(self, keys: list[str]) -> None:
        """多品种回测：同一套策略在每个品种上各跑一遍，净值等权平均。

        和截面策略不是一回事 —— 各品种之间没有任何比较，也没有多空配对，只是
        把 N 条独立回测拼成一条曲线，回答「这套参数换一批品种还灵不灵」。

        整批走后台（见 `MultiWorker`）：N 个品种就是 N 遍策略 + N 遍回测，
        5 分钟十年一个品种几秒，20 个品种十几分钟。同步跑的话窗口会冻在那儿，
        连「停止」都点不动 —— 这也是「自动回测」以前只能单品种用的原因。

        机器学习**也走这条路**：每个品种在自己的历史上各训一遍 walk-forward
        （见 `run_backtest_job` 的说明），所以耗时是单品种的 N 倍。以前这里
        直接拦下来说「不支持」，可用户真正要的就是「这套参数换一批品种还灵不
        灵」—— 拦掉等于这个问题永远问不了。现在放开了：折级进度会一路报上来，
        嫌慢点「停止回测」即可，停在一折之间，不用等整个品种跑完。
        """
        period = self._period()
        frames, missing = self._frames_for(keys, period)
        if not frames:
            self._show_single_view()
            self._clear_chart(
                f"勾选的品种都没有 {PERIOD_LABEL.get(period, period)} 数据"
            )
            return
        # 机器学习至少要 2 个因子。不先拦一下的话，每个品种都会以「至少需要
        # 2 个因子」失败一次，N 条失败信息淹掉真正的结论
        if self.factor_mode == "ml" and (
            self.family == FAMILY_FACTOR or self._filter_active()
        ) and len(self._selected_factor_keys()) < 2:
            self.lbl_status.setText("机器学习多因子至少需要勾选 2 个因子")
            return

        jobs = [self._backtest_job(key, df, n_legs=len(frames))
                for key, df in frames.items()]
        self._start_multi_worker(jobs, missing, period, pooled=self._pooled_ml())

    def _pooled_ml(self) -> bool:
        """多品种要不要合并训练。

        只在「因子族 + 机器学习 + 勾了复选框」时生效：规则策略那条路的仓位由规则
        决定，合并训练学出来的分数只做过滤，混在一起说不清是谁在起作用。
        """
        w = getattr(self, "chk_ml_pool", None)
        return bool(
            w is not None and w.isChecked()
            and self.family == FAMILY_FACTOR
            and self.factor_mode == "ml"
        )

    def _start_multi_worker(self, jobs: list[BacktestJob], missing: list[str],
                            period: str, pooled: bool = False) -> None:
        """起后台线程。已经在跑的先取消 —— 旧结果盖掉新结果比慢更糟。"""
        self._cancel_multi_worker()
        self._m_seq += 1
        seq = self._m_seq

        worker = MultiWorker(jobs, pooled=pooled)
        # 收尾要用的上下文挂在 worker 上，靠 `sender()` 取回来。**不能**用
        # `connect(lambda ...)` 把 seq 带过去：lambda 没有 QObject 接收者，
        # PySide 会当成直连，`done` 于是在工作线程里直接跑 `_finish_multi`，
        # 一碰控件就是 "Internal C++ object already deleted"
        worker.seq = seq
        # 反向标记一起带过去：收尾时界面上的勾选框可能已经变了，标题要按**这一批
        # 实际怎么跑的**来写
        worker.ctx = (missing, period, bool(jobs[0].reverse) if jobs else False,
                      float(self.sp_principal.value() or 0))
        thread = QThread(self)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.progress.connect(self._on_multi_progress)
        worker.done.connect(self._on_multi_done)
        worker.failed.connect(self._on_multi_failed)
        worker.done.connect(thread.quit)
        worker.failed.connect(thread.quit)
        thread.finished.connect(thread.deleteLater)

        self._m_worker, self._m_thread = worker, thread
        self.btn_stop.setVisible(True)
        # 机器学习要把「每个品种单独训练」说在前面：同一批品种，多因子几秒出
        # 结果、机器学习要好几分钟，不解释一句用户会以为卡死了。记在 `_m_head`
        # 上是因为进度回调会不停改写状态栏，光靠开头一句撑不到第一次刷新
        ml = bool(jobs) and jobs[0].factor_mode == "ml" and (
            jobs[0].family == FAMILY_FACTOR or jobs[0].filtered)
        self._m_head = ("机器学习多因子（合并训练）" if pooled else
                        "机器学习多因子" if ml else "多品种回测")
        if pooled:
            self.lbl_status.setText(
                f"机器学习多因子：{len(jobs)} 个品种合并训练，训完再各自回测"
                f"（后台运行，可点「停止回测」）…"
            )
        elif ml:
            self.lbl_status.setText(
                f"机器学习多因子：{len(jobs)} 个品种各自训练一遍"
                f"（0 / {len(jobs)}，后台运行，可点「停止回测」）…"
            )
        else:
            self.lbl_status.setText(f"多品种回测：0 / {len(jobs)} 个品种（后台运行）…")
        thread.start()

    def _cancel_multi_worker(self) -> None:
        """叫停多品种回测。线程最多再跑完手上那个品种就退出。"""
        if self._m_worker is not None:
            self._m_worker.cancel()
            # 只断开三个界面回调，**留着 `thread.quit`**：整条 `disconnect()`
            # 会把 quit 一起摘掉，线程的事件循环就没人叫停了，run() 返回后
            # 还挂在那儿 —— 关窗口时 Qt 会报「Destroyed while thread is
            # still running」
            for sig, slot in ((self._m_worker.done, self._on_multi_done),
                              (self._m_worker.failed, self._on_multi_failed),
                              (self._m_worker.progress, self._on_multi_progress)):
                try:
                    sig.disconnect(slot)
                except (RuntimeError, TypeError):
                    pass
        thread = self._m_thread
        if thread is not None:
            try:
                if thread.isRunning():
                    thread.quit()
                    thread.wait(4000)
            except RuntimeError:
                pass
        self._m_worker = None
        self._m_thread = None

    def _stop_backtest(self) -> None:
        """「停止回测」按钮：只在多品种后台跑着的时候有用。"""
        if self._m_thread is None:
            self.btn_stop.setVisible(False)
            return
        self._cancel_multi_worker()
        self.btn_stop.setVisible(False)
        self.lbl_status.setText("已停止多品种回测")

    def _drop_stale_multi(self) -> None:
        """新一轮计算开始了：还在后台跑的那批已经过时，叫停。

        不叫停的话它跑完会把图抢回去 —— 用户明明已经换了参数，看到的却是
        上一套的结果，而且毫无破绽。
        """
        if self._m_thread is None:
            return
        self._cancel_multi_worker()
        if hasattr(self, "btn_stop"):
            self.btn_stop.setVisible(False)

    def _on_multi_progress(self, done: int, total: int, label: str) -> None:
        # 抬头跟着这批实际跑的算法走：机器学习一个品种要训几十折，进度一直在
        # 跳，抬头写「多品种回测」会让人以为很快就完，写清楚是在训练才对得上
        head = getattr(self, "_m_head", "") or "多品种回测"
        self.lbl_status.setText(
            f"{head}：{done} / {total} 个品种（正在跑 {label}，后台运行）"
        )

    def _on_multi_done(self, payload) -> None:
        # 上下文从发信号的 worker 上取（见 `_start_multi_worker` 里的说明）
        w = self.sender()
        seq = int(getattr(w, "seq", -1))
        ctx = getattr(w, "ctx", ([], "", False))
        missing, period = ctx[0], ctx[1]
        rev = bool(ctx[2]) if len(ctx) > 2 else False
        # 本金在点「回测」那一刻就定下来了。收尾时再读控件的话，用户中途改了
        # 本金，组合曲线会按新本金缩放，和各腿实际跑的那份对不上
        cash = float(ctx[3]) if len(ctx) > 3 else 0.0
        self._m_worker = None
        self._m_thread = None
        self.btn_stop.setVisible(False)
        if self._closing or seq != self._m_seq or seq == self._m_applied:
            return
        self._m_applied = seq
        results, named, failed = payload
        self._finish_multi(results, named, failed, missing, period, rev,
                           base_cash=cash)

    def _on_multi_failed(self, msg: str) -> None:
        w = self.sender()
        seq = int(getattr(w, "seq", -1))
        self._m_worker = None
        self._m_thread = None
        self.btn_stop.setVisible(False)
        if self._closing or seq != self._m_seq:
            return
        self._show_single_view()
        self._clear_chart(f"多品种回测失败：{msg}")

    def _finish_multi(self, results: list, named: list, failed: list,
                      missing: list[str], period: str, reverse: bool = False,
                      base_cash: float = 0.0) -> None:
        """多品种回测收尾：拼净值、画图、把结论推给 Agent 页。"""
        failed = list(failed) + [f"{m}：没有行情数据" for m in missing]
        if not results:
            self._show_single_view()
            brief, full = brief_failed(failed)
            # 全失败时也不能把 40 条原文糊到图上：图里的字和侧边栏是同一件事，
            # 两边都撑满就等于两边都读不了
            self._clear_chart("多品种回测没有结果 —— " + (brief or "没有可用的品种"))
            self._set_status_tip(full)
            return

        # 反向要写在标题里：同一批品种、同一套参数，正着跑和反着跑的两条曲线
        # 是镜像的，标题不写清楚就只能靠翻交易记录猜
        tag = "多品种等权" + ("（反向）" if reverse else "")
        # 本金是**一个账户**的钱。每条腿只带 1/N（见 `_backtest_job` 的 `n_legs`），
        # 归一化后要乘回**全额**本金，组合的金额才等于「一个账户同时铺 N 个品种」。
        # 拿 `results[0].metrics["initial_cash"]` 当基数会只剩 1/N
        base = float(base_cash or 0) \
            or float(self.sp_principal.value() or 0) \
            or float((results[0].metrics or {}).get("initial_cash") or 0.0)
        res = combine(results, label=tag, initial_cash=base or 100_000.0)
        # 绩效页的「品种」下拉框读它，切到单个品种看谁在赚。标签换成品种名，
        # 腿自己的 label 原本是策略名
        res.legs = {str(k): replace(r, label=str(k)) for k, r in named}
        trades = combine_trades(named)
        bpy = bars_per_year(res.equity.index)
        ctx = ViewCtx(
            symbol="", name=f"{len(results)} 个品种", exchange="",
            period=period, market=self.market, label=tag,
            legend=MARKETS[self.market]["legend"], price_note="净值",
            **self._range_ctx(),
            long_only=self.cfg.long_only, bars_per_year=bpy,
            overlay=False, selected_keys=[],
        )
        self._show_port_view()
        self._set_cross_factor_tab_visible(False)
        self.view_port.show_result(None, None, res, None, ctx, trades=trades)
        self.res, self.bh, self.df_raw, self.df_sig = res, None, None, None
        self.factor_outcome = None
        self._strategy_label = tag
        # 组合曲线的标签只有「多品种等权」一件事，看不出这批到底跑的是哪套策略
        # —— 机器学习 / 多因子 / 规则策略在这个页面长得一模一样。把成分的策略名
        # 补在抬头里：同一个标签下换了模型，一眼就能分辨
        strat = next((str(getattr(r, "label", "") or "") for r in results
                      if getattr(r, "label", "")), "")
        head = f"多品种（{len(results)} 个）" + (f" · {strat}" if strat else "")
        # 有品种一笔没做：机器学习最常见（历史太短、一折都训不出来），组合曲线
        # 就只剩别的品种在动。不点出来的话，用户看到一条几乎水平的线会以为
        # 「多品种不好使」，其实只是那几个品种没样本
        idle = [str(lbl).split("　")[0] for lbl, r in named
                if not int(r.metrics.get("n_trades") or 0)]
        idle_txt = ""
        if idle:
            idle_txt = "　空仓：" + "、".join(idle[:4]) + ("…" if len(idle) > 4 else "")
        # 本金亏光的品种必须点名：等权组合被拖到 -47% 时，用户看到每个品种
        # 单独跑都没这么差，会以为是组合算错了。真相往往是「20 个品种在杠杆下
        # 亏光了」，而这 20 个在组合里各占 1/N，加起来就是那几十个点。
        # 判定和 `combine` 里一致：日频净值跌破 0 就算亏光（组合里按份额 0 算）
        blown = [str(lbl).split("　")[0] for lbl, r in named
                 if len(r.equity.dropna())
                 and float(_to_daily(r.equity).min()) <= 0]
        blown_txt = ""
        if blown:
            blown_txt = (f"　本金亏光 {len(blown)} 个："
                         + "、".join(blown[:4]) + ("…" if len(blown) > 4 else ""))
        # 「缺哪些品种」压成一句，完整清单进 tooltip：原文是逐品种一条，
        # 四十个品种会把固定 360 px 的状态栏撑到占满整栏，把图挤成一条缝
        brief, full = brief_failed(failed) if failed else ("", "")
        self.lbl_status.setText(
            f"{head} · {res.label} · 累计 {res.metrics['total_return'] * 100:+.1f}%"
            + idle_txt + blown_txt
            + (f"　{brief}" if brief else "")
        )
        self._set_status_tip(full)
        self._publish_port(res, head, period, bpy)

    def _pick_usable_single(self, key: str, frames: dict,
                            extra: dict | None = None,
                            base_period: str = "") -> list[str]:
        """单因子模式：选中的因子在这批品种上算不出数，就换一个能算的。

        日内因子放到日线上、展期/期权因子放到没有这些列的品种上，结果全是 NaN。
        单因子只取一个，碰上这种就只剩一句「这些因子都没有数据」，用户还得从四
        十个因子里猜哪个能用 —— 直接换成第一个算得出来的，下拉里同步过去。

        `key` 可能是因子实例（`mom_60@1d_tq`）：判可用性要拿它自己那一档周期
        的行情判，判完还得把周期带回去 —— 换掉周期等于换了另一个因子。
        """
        base, p = factors.split_spec(key)
        srcs = [((extra or {}).get(p) if p and p != str(base_period or "") else None)
                or df for df in frames.values()]
        if key and any(factors.available(df, base) for df in srcs):
            return [key]
        alt = next((k for k in factors.FACTORS
                    if any(factors.available(df, k) for df in frames.values())), "")
        if not alt:
            return [key] if key else []
        old = factors.spec_label(key) if key else ""
        self.cb_fsingle.blockSignals(True)
        idx = self.cb_fsingle.findData(alt)
        if idx >= 0:
            self.cb_fsingle.setCurrentIndex(idx)
        self.cb_fsingle.blockSignals(False)
        # 换了因子，周期也跟着回到「本周期」：新因子未必有那一档数据
        self._set_row_period(alt, "")
        self._sync_single_period()
        self.lbl_status.setText(
            f"单因子「{old}」在这个周期上没有数据，已改用「{factors.FACTORS[alt].label}」")
        return [alt]

    def _run_cross(self) -> None:
        """截面策略：一批品种一起排强弱，多强的空弱的（或选出强的再走时序）。"""
        keys = self.sym_pick.selected() if hasattr(self, "sym_pick") else []
        if len(keys) < cross_engine.MIN_CROSS:
            self._show_single_view()
            self._clear_chart(
                f"截面策略至少要勾 {cross_engine.MIN_CROSS} 个品种，"
                f"现在选了 {len(keys)} 个 —— 在「多品种回测」里勾（同市场、同周期）"
            )
            return
        period = self._period()
        frames, missing = self._frames_for(keys, period)
        if len(frames) < cross_engine.MIN_CROSS:
            self._show_single_view()
            self._clear_chart(
                f"只有 {len(frames)} 个品种有 {PERIOD_LABEL.get(period, period)} 数据，"
                f"截面策略至少要 {cross_engine.MIN_CROSS} 个"
            )
            return

        fkeys = self._selected_factor_keys()
        if not fkeys:
            self.lbl_status.setText("截面策略要先选因子 —— 横截面强弱靠它排序")
            return
        if self.factor_mode == "ml" and len(fkeys) < 2:
            self.lbl_status.setText("机器学习截面至少需要勾选 2 个因子")
            return
        rev = {k: True for k in self._reversed_factor_keys()}
        fc = self._factor_cfg()
        # 第二步自己的因子周期（和第一步各管各的，用户 2026-11-23 要求）
        p2 = self._step2_period()
        # 截面因子腿的跨周期行情：逐品种在主线程里读好，线程里只算。
        # 基准是**第二步周期**（没配就是策略周期）—— 「本周期」指的就是那一档，
        # 拿它当 base 才不会把 `mom_60@本周期` 和 `@1d` 算成同一列
        _base2 = p2 or period
        factor_extra = {}
        for _k in frames:
            _ex = self._extra_periods(fc, list(fkeys), _base2, _k)
            if _ex:
                factor_extra[_k] = _ex
        if self.factor_mode == "single":
            fkeys = self._pick_usable_single(fkeys[0], frames, factor_extra, _base2)
        _cx = self._cross_new_params()
        _rng = self._range_ctx()
        # 第一步的行情：配了别的周期就另取一份（典型：5 分钟策略用日线成交额
        # 筛池）。取不到就退回策略周期，并在状态栏说清楚 —— 悄悄降级比报错更糟
        p1 = self._step1_period()
        step1_frames = None
        if p1 and p1 != period:
            step1_frames, miss1 = self._frames_for(keys, p1)
            if len(step1_frames) < cross_engine.MIN_CROSS:
                self._show_single_view()
                self._clear_chart(
                    f"第一步因子要用 {PERIOD_LABEL.get(p1, p1)} 行情，"
                    f"但这批品种只有 {len(step1_frames)} 个有该周期数据"
                    + (f"（缺：{'、'.join(miss1[:6])}）" if miss1 else "")
                    + "\n换成「跟随策略周期」，或者先去「数据管理 → 天勤」补这个周期"
                )
                return
        # 第二步的行情：配了别的周期就另取一份。取不到就退回策略周期并说清楚
        # —— 悄悄降级比报错更糟（和第一步同一套处理）
        step2_frames = None
        if p2 and p2 != period:
            step2_frames, miss2 = self._frames_for(keys, p2)
            if len(step2_frames) < cross_engine.MIN_CROSS:
                self._show_single_view()
                self._clear_chart(
                    f"第二步因子要用 {PERIOD_LABEL.get(p2, p2)} 行情，"
                    f"但这批品种只有 {len(step2_frames)} 个有该周期数据"
                    + (f"（缺：{'、'.join(miss2[:6])}）" if miss2 else "")
                    + "\n换成「跟随策略周期」，或者先去「数据管理 → 天勤」补这个周期"
                )
                return
        ccfg = cross_engine.CrossConfig(
            mode=self._cross_mode(),
            rebalance=int(self.sp_cross_reb.value()),
            rebalance_unit=self._cross_reb_unit(),
            rebalance_time=self.ed_cross_time.text().strip(),
            step1_period=p1 if step1_frames is not None else "",
            step2_period=p2 if step2_frames is not None else "",
            top_pct=float(self.sp_cross_pct.value()),
            bot_pct=float(self.sp_cross_bot.value()),
            long_only=self.cfg.long_only,
            short_only=self.cfg.short_only,
            weight=self.cb_cross_w.currentData() or "risk",
            weight_scope=_cx["scope"],
            tiers=_cx["tiers"],
            tier_units=_cx["units"],
            pool_mode="single" if _cx["pool_key"] else "off",
            pool_keys=[_cx["pool_key"]] if _cx["pool_key"] else [],
            pool_top_pct=_cx["pool_pct"],
            pool_reb=_cx["pool_reb"],
            pool_reb_unit=_cx["pool_reb_unit"],
            label_mode=_cx["label"],
            # 预热段只给因子暖机，净值/交易记录必须从用户选的开始日算起
            bt_start=_rng["bt_start"],
            bt_end=_rng["bt_end"],
            period=period,
            factor_mode=self.factor_mode,
            factor_keys=fkeys,
            factor_reverse=rev,
            factor_cfg=dict(vars(fc)),
            timing_family=self._timing_family(),
            timing_rule_key=self.cb_strategy.currentData() or "",
            timing_rule_params=self._current_params(),
            timing_factor_mode="single",
            timing_factor_keys=[self.cb_tfactor.currentData()] if self.cb_tfactor.currentData() else [],
            timing_factor_reverse=rev,
            timing_factor_cfg=dict(vars(fc)),
        )
        if ccfg.mode == "select" and ccfg.timing_family == "factor" and not ccfg.timing_factor_keys:
            self.lbl_status.setText("时序腿选了「因子」，但没选时序因子")
            return

        panel = cross_engine.close_panel(frames)
        bt = copy.copy(self.cfg)
        bt.bars_per_year = bars_per_year(panel.index)
        self._apply_sizing(bt)

        mode_cn = "截面对冲" if ccfg.mode == "hedge" else "截面选品种"
        fcn = {"single": "单因子", "multi": "多因子", "ml": "机器学习"}.get(
            ccfg.factor_mode, ccfg.factor_mode)
        # 调仓间隔按数据的实际密度说人话：「每 5 个交易日」比「每 240 根」好懂，
        # 但根数也一起给出来 —— 用户心里对「多少根」有个量
        _bpd = fstrat.panel_density(frames, ccfg.period, panel.index)
        label = (f"{mode_cn} · {fcn} · {len(frames)} 品种 · "
                 f"{ccfg.step_text(_bpd)}调仓")
        if ccfg.pool_keys:
            _pu = "月" if str(getattr(ccfg, "pool_reb_unit", "day")) == "month" else "交易日"
            label += (f" · 先筛池 {ccfg.pool_top_pct:g}%"
                      f"/每{int(getattr(ccfg, 'pool_reb', 1) or 1)}{_pu}")
        if ccfg.step1_period:
            # 跨周期是「同一组参数、两套数据」，不写出来就没法解释两次结果为什么
            # 不一样
            label += f" · 第一步因子用{PERIOD_LABEL.get(ccfg.step1_period, ccfg.step1_period)}"
        if ccfg.step2_period:
            label += f" · 第二步因子用{PERIOD_LABEL.get(ccfg.step2_period, ccfg.step2_period)}"
        if ccfg.weight == "tier" and ccfg.tiers >= 2:
            label += f" · {ccfg.tiers} 档"
        # 杠杆：截面的名义敞口跟着「仓位」那一组控件走，和多品种回测同一个口径。
        # 不写出来就没法解释「同样的品种、同样的时序策略，两条曲线差一倍」
        _lev = float(cross_engine.leverage_vector(frames, bt).mean() or 1.0)
        if abs(_lev - 1.0) > 1e-9:
            label += f" · ×{_lev:.1f} 杠杆"

        # 全部走后台线程。单因子 / 多因子在几十个品种的 5 分钟历史上也不是
        # 几十毫秒的事（分数面板 + 排序 + 成本向量都在这个量级），主线程里跑
        # 窗口会假死，连「取消」都点不动；机器学习更要跑几十折 walk-forward。
        # 统一走线程能少一套分支，也免得两条路的结果口径慢慢走偏
        # 时序腿的跨周期因子：逐个品种把它要的别的周期行情读出来（主线程）
        timing_extra = {}
        if ccfg.timing_family == "factor" and ccfg.timing_factor_keys:
            for _k in frames:
                ex = self._extra_periods(fc, list(ccfg.timing_factor_keys),
                                         period, _k)
                if ex:
                    timing_extra[_k] = ex
        self._start_cross_worker(frames, ccfg, bt, label, period, missing,
                                 step1_frames=step1_frames,
                                 timing_extra=timing_extra,
                                 factor_extra=factor_extra,
                                 step2_frames=step2_frames)

    def _finish_cross(self, out, label: str, ccfg, frames: dict, period: str,
                      bt: BacktestConfig, missing: list[str],
                      step1_frames: dict | None = None,
                      step2_frames: dict | None = None, live=False) -> None:
        """截面回测收尾：包成 `Result` 挂到组合视图上。同步和线程两条路共用。"""
        if not out.ok:
            self._show_single_view()
            self._clear_chart(f"截面回测失败：{out.error or '没有算出净值'}")
            return

        # 用 `out.step`（引擎按密度换算好的根数），不要自己再调一次 `ccfg.step()`
        res = self._cross_result(out, label, out.step, bt.bars_per_year,
                                 initial_cash=bt.initial_cash)
        ctx = ViewCtx(
            symbol="", name=f"{len(frames)} 个品种", exchange="",
            period=period, market=self.market, label=label,
            legend=MARKETS[self.market]["legend"], price_note="净值",
            **self._range_ctx(),
            long_only=ccfg.long_only, bars_per_year=bt.bars_per_year,
            overlay=False, selected_keys=[],
            # 「截面因子分析」要拿品种池重算一遍横截面 IC，光有净值画不出来。
            # 跨周期时用**第二步自己的**那份行情和分数（排名就是它算的）：
            # 把日线分数铺到每根 5 分钟 bar 上再算 IC，等于同一个观测重复几十遍，
            # t 值会被吹起来
            cross=((step2_frames or frames), ccfg,
                   (out.score_step1 if getattr(out, "score_step1", None)
                    is not None else out.score)),
        )
        if not live:
            self._show_port_view()
        self._set_cross_factor_tab_visible(True)
        # 交易记录按「品种」分：截面的每一笔只属于一个品种，名字写策略名会让
        # 几百行看起来像同一笔重复了
        self.view_port.show_result(
            None, None, res, None, ctx,
            trades=[(t.symbol or label, t) for t in res.trades], keep_window=live,
        )
        self.res, self.bh, self.df_raw, self.df_sig = res, None, None, None
        self.factor_outcome = None
        self._strategy_label = label
        m = res.metrics
        # 杠杆下净值可能被亏穿。钉在 0 之后曲线还在，但那已经不是「回撤」而是
        # 「本金没了」—— 不说清楚，用户只会看到一条贴地的线
        blown_txt = "　已爆仓（净值归零）" if float(out.equity.min()) <= 0 else ""
        # 截面一次几十个品种，缺行情的那几个也要压：原样列出来同样撑爆侧边栏
        miss_txt = ""
        if missing:
            miss_txt = (f"　缺 {len(missing)} 个："
                        + "、".join(str(x).split("　")[0] for x in missing[:4])
                        + ("…" if len(missing) > 4 else ""))
        self.lbl_status.setText(
            f"{label} · 累计 {m['total_return'] * 100:+.1f}%"
            f" · 年化 {m['cagr'] * 100:+.2f}% · 回撤 {m['max_dd'] * 100:.1f}%"
            f" · 调仓 {m['n_trades']} 次"
            + blown_txt
            + miss_txt
        )
        self._set_status_tip("\n".join(str(x) for x in missing))
        if not live:
            self._publish_port(res, label, period, bt.bars_per_year)

    def _start_study_cross_refresh(self):
        plan = self._study_cross_plan
        if not plan or self.family != FAMILY_CROSS:
            return
        ccfg, bt, frames, market, label, missing, s1, s2, fe, te = plan
        if market != self.market:
            return
        try:
            self._study_cross_refresh.start(
                ccfg, bt, frames, lambda key, period: self.store.local(key, period),
                market, AUX_DIR, s1, s2, fe, te)
        except Exception as exc:
            self._log_live(f"截面实时准备失败：{exc}")

    def _study_cross_ready(self, value):
        if not self.study_live.running or self.family != FAMILY_CROSS:
            return
        out, frames, s1, s2 = value
        ccfg, bt, _, market, label, missing, *_ = self._study_cross_plan
        if market == self.market:
            self._finish_cross(out, label, ccfg, frames, ccfg.period, bt, missing,
                               step1_frames=s1, step2_frames=s2, live=True)

    def _start_cross_worker(self, frames, ccfg, bt, label: str, period: str,
                            missing: list[str] | None = None,
                            step1_frames: dict | None = None,
                            timing_extra: dict | None = None,
                            factor_extra: dict | None = None,
                            step2_frames: dict | None = None) -> None:
        """截面回测走后台线程。已经在跑的先取消，避免旧结果盖掉新结果。"""
        self._cancel_cross_worker()
        self._c_seq += 1
        seq = self._c_seq

        worker = CrossWorker(frames, ccfg, bt,
                             self.cb_cost.currentData() or None, label,
                             step1_frames=step1_frames,
                             timing_extra=timing_extra,
                             factor_extra=factor_extra,
                             step2_frames=step2_frames)
        # 收尾要用的上下文挂在 worker 上，靠 `sender()` 取回来。**不能**用
        # `connect(lambda ...)` 把 seq/上下文带过去：lambda 没有 QObject 接收者，
        # PySide 会当成直连，`done` 于是在**工作线程**里直接跑 `_finish_cross`，
        # 一碰控件就是 "Internal C++ object already deleted" / 随机崩溃
        worker.seq = seq
        worker.ctx = (ccfg, frames, period, bt, list(missing or []), step1_frames,
                      step2_frames)
        thread = QThread(self)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.progress.connect(self._on_cross_progress)
        worker.done.connect(self._on_cross_done)
        worker.failed.connect(self._on_cross_failed)
        worker.done.connect(thread.quit)
        worker.failed.connect(thread.quit)
        thread.finished.connect(thread.deleteLater)

        self._c_worker, self._c_thread = worker, thread
        # 不在这里切到组合页：结果还没出来，切过去是一张空表，用户以为算完了
        # 又没东西。状态栏给一句「正在算」，算完 `_finish_cross` 再切
        if ccfg.factor_mode == "ml":
            self.lbl_status.setText(
                f"{label}：正在滚动训练（{len(frames)} 个品种，"
                f"{ccfg.factor_cfg.get('train_window', 500)} 交易日窗口）…"
            )
        else:
            self.lbl_status.setText(
                f"{label}：正在算截面分数并回测（{len(frames)} 个品种）…")
        thread.start()

    def _cancel_cross_worker(self) -> None:
        """叫停上一轮截面回测。

        只摘掉**界面的**三个槽位，**不动** `done/failed → thread.quit`：那条
        连接要是被一起断掉，旧线程的事件循环就再也退不出来，线程会一直挂着。

        也不 `wait()`：截面回测的大头（分数面板、排序）是 numpy 里一口气算完的，
        `quit()` 打断不了它，`wait(4000)` 只会在主线程上白等四秒 —— 每拖一次
        滑杆卡四秒，比不同步还难受。旧线程跑完会自己 quit + deleteLater，结果
        靠 `seq` 丢掉。
        """
        worker = self._c_worker
        if worker is not None:
            worker.cancel()
            for sig, slot in ((worker.done, self._on_cross_done),
                              (worker.failed, self._on_cross_failed),
                              (worker.progress, self._on_cross_progress)):
                try:
                    sig.disconnect(slot)
                except (RuntimeError, TypeError):
                    pass
        self._c_worker = None
        self._c_thread = None

    def _on_cross_progress(self, done: int, total: int, msg: str) -> None:
        # 只有机器学习那条路会发进度（walk-forward 的折数）；单因子 / 多因子
        # 不报进度，状态栏就停在「正在算截面分数并回测」那句上
        self.lbl_status.setText(f"截面回测：{msg}（{done}/{total} 折）")

    def _on_cross_done(self, out) -> None:
        # 上下文从发信号的 worker 上取（见 `_start_cross_worker` 里的说明）
        w = self.sender()
        seq = int(getattr(w, "seq", -1))
        ctx = getattr(w, "ctx", (None, {}, "", None, []))
        ccfg, frames, period, bt = ctx[:4]
        missing = list(ctx[4]) if len(ctx) > 4 else []
        step1_frames = ctx[5] if len(ctx) > 5 else None
        step2_frames = ctx[6] if len(ctx) > 6 else None
        self._c_worker = None
        self._c_thread = None
        if self._closing or seq != self._c_seq or seq == self._c_applied:
            return
        self._c_applied = seq
        if out.ok:
            self._study_cross_plan = (ccfg, bt, frames, self.market, out.label, missing,
                                      step1_frames, step2_frames,
                                      getattr(w, "factor_extra", None),
                                      getattr(w, "timing_extra", None))
            if self.study_live.running and self.family == FAMILY_CROSS:
                self._start_study_cross_refresh()
        self._finish_cross(out, out.label, ccfg, frames, period, bt, missing,
                           step1_frames=step1_frames,
                           step2_frames=step2_frames)

    def _on_cross_failed(self, msg: str) -> None:
        w = self.sender()
        seq = int(getattr(w, "seq", -1))
        self._c_worker = None
        self._c_thread = None
        if self._closing or seq != self._c_seq:
            return
        self._show_single_view()
        self._clear_chart(f"截面回测失败：{msg}")

    def _cross_result(self, out, label: str, step: int, bpy: float,
                      initial_cash: float = 100_000.0):
        """把 `CrossResult` 包成 `Result`（细节在 `cross.to_result`）。

        `initial_cash` 一定要传真的本金：截面净值是归一化曲线，逐笔金额和
        「期末资金」都要靠它折回钱，用默认的 10 万会和实际仓位对不上。
        """
        return cross_engine.to_result(out, label=label, step=step, bpy=bpy,
                                      initial_cash=initial_cash)

    def _publish_port(self, res, head: str, period: str, bpy: float) -> None:
        """组合类结果（多品种 / 截面）没有基准也没有原始行情，单独摊一段文本。

        `_result_text` 要求同时有 `df_raw` 和 `bh`，组合两样都没有 —— 复用它会
        直接返回空串，模型那边就看不到任何数字。
        """
        rp = replay.Replay(res=res, bh=None, period=period,
                           bars_per_year=bpy, long_only=self.cfg.long_only,
                           label=res.label)
        text = replay.summary(rp, head, PERIOD_LABEL.get(period, period))
        if text:
            self._publish(text, False)

    def _start_factor_worker(self, df, keys, cfg, rule_signal,
                             extra=None, base_period="",
                             strategy_filter=None) -> None:
        """因子 / 按策略过滤都走后台线程。已经在跑的先取消，避免旧结果盖掉新结果。"""
        self._cancel_factor_worker()
        self._f_seq += 1
        seq = self._f_seq
        # 崩在这里时能从心跳看出「在等因子计算」，而不是只看到 `exec()`
        _stage("回测-按策略过滤计算中"
               if strategy_filter is not None
               else f"回测-因子计算中（{len(keys)} 因子 / {self.factor_mode}）")
        # 排障用：喂进来的行情有多长、起止在哪。「补数段因子 NaN」那类问题
        # 先看这一行就知道是「数据没到」还是「算了但没传出去」。
        try:
            _n = 0 if df is None else len(df)
            _rng = (f"{df.index[0]:%m-%d %H:%M} ~ {df.index[-1]:%m-%d %H:%M}"
                    if _n else "-")
            _diag = getattr(self, "_log", None)
            # 补数段判据：`_live_base` 是启动实时那一刻的纯本地帧，比它新的行
            # 就是「补数段」。这几个数一起打出来，才能分清是数据没到、
            # 还是算完没传。
            _lb = getattr(self, "_live_base", None)
            _lb_n = 0 if _lb is None else len(_lb)
            _lb_end = (f"{_lb.index[-1]:%m-%d %H:%M}"
                       if _lb is not None and len(_lb) else "-")
            _tail_n = 0
            if _lb is not None and len(_lb) and _n:
                try:
                    _tail_n = int((df.index > _lb.index[-1]).sum())
                except Exception:            # noqa: BLE001
                    _tail_n = -1
            _msg = (f"因子计算输入 {_n} 根（{_rng}）"
                    f"｜库尾 {_lb_n} 根到 {_lb_end}｜补数段 {_tail_n} 根")
            if callable(_diag):
                _diag(_msg)
            print(f"[因子] {_msg}", flush=True)
        except Exception:                    # noqa: BLE001 - 排障不许影响主流程
            pass

        worker = FactorWorker(df, self.factor_mode, keys, cfg, rule_signal,
                              extra=extra, base_period=base_period)
        worker.strategy_filter = strategy_filter
        # 同 `_start_cross_worker`：seq 挂在 worker 上，别用 lambda 带过去 ——
        # 那种连法是直连，收尾会在工作线程里跑，一碰控件就崩
        worker.seq = seq
        thread = QThread(self)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.progress.connect(self._on_factor_progress)
        worker.done.connect(self._on_factor_done)
        worker.failed.connect(self._on_factor_failed)
        worker.done.connect(thread.quit)
        worker.failed.connect(thread.quit)
        thread.finished.connect(thread.deleteLater)

        self._f_worker, self._f_thread = worker, thread
        # 状态文字要分开：单因子也走这条线程之后，非 ML 模式写着「正在训练…」
        # 会让人以为它在训模型
        if strategy_filter is not None:
            self.lbl_status.setText(
                f"正在按「{strategy_filter['ref_cfg'].title()}」的持仓方向过滤开仓…")
        elif self.factor_mode == "ml":
            self.lbl_status.setText(
                f"正在训练 {mlmodels.MODELS.get(cfg.model, {}).get('label', cfg.model)}"
                f"（{len(keys)} 因子，{cfg.train_window} 交易日训练窗口）…"
            )
        else:
            self.lbl_status.setText(f"正在计算 {len(keys)} 个因子…")
        thread.start()

    def _cancel_factor_worker(self) -> None:
        if self._f_worker is not None:
            self._f_worker.cancel()
            # 断开信号再退出：否则排队中的 done 会在窗口销毁后才被投递，
            # PySide6 抛 "Internal C++ object already deleted"。
            for sig in (self._f_worker.done, self._f_worker.failed,
                        self._f_worker.progress):
                try:
                    sig.disconnect()
                except (RuntimeError, TypeError):
                    pass
        thread = self._f_thread
        if thread is not None:
            try:
                if thread.isRunning():
                    thread.quit()
                    thread.wait(4000)
            except RuntimeError:
                # C++ 对象已被 deleteLater 销毁，没什么可等的
                pass
        self._f_worker = None
        self._f_thread = None

    def _on_factor_progress(self, done: int, total: int, msg: str) -> None:
        self.lbl_status.setText(f"{msg}（共 {total} 折）")

    def _on_factor_done(self, out) -> None:
        seq = int(getattr(self.sender(), "seq", -1))
        self._f_worker = None
        self._f_thread = None
        if self._closing or seq != self._f_seq or seq == self._f_applied:
            return              # 关窗中 / 过期 / 已落地
        self._f_applied = seq
        _stage("回测-因子结果落地画图")
        try:
            self._apply_outcome(out, None)
        finally:
            _stage("")

    def _on_factor_failed(self, msg: str) -> None:
        seq = int(getattr(self.sender(), "seq", -1))
        self._f_worker = None
        self._f_thread = None
        if self._closing or seq != self._f_seq:
            return
        self.lbl_status.setText(f"机器学习训练失败：{msg}")
        self._publish(f"机器学习训练失败：{msg}", True)

    def _view_ctx(self, label: str) -> ViewCtx:
        """把左边那排控件当前的选择收成画图需要的上下文。

        `ResultView` 不知道自己被谁挂着，所以要什么就一次给全 —— 它不该反过来
        读 `self.cb_symbol`，那样就没法在组合页复用了。
        """
        item = self._current_item()
        return ViewCtx(
            symbol=item.get("symbol") or "",
            name=item.get("name") or "",
            exchange=item.get("exchange") or "",
            period=self._period(),
            market=self.market,
            label=label,
            legend=MARKETS[self.market]["legend"],
            price_note=MARKETS[self.market]["price_note"],
            **self._range_ctx(),
            rule_key=self.cb_strategy.currentData() or "",
            overlay=bool(self.chk_ma.currentData()),
            long_only=self.cfg.long_only,
            bars_per_year=self.cfg.bars_per_year,
            factor_cfg=self._factor_cfg(),
            filter_active=self._filter_active(),
            # 🔴 只有**真的在用因子**时才把因子列表传下去（2026-12-11 用户：
            # 「LI 的策略在策略研究页的透明框，显示了没有用到的因子值，这个策略
            # 没有选中用因子过滤规则，所以其实没必要显示因子的值。有选择因子
            # 过滤才显示」）。
            #
            # 判据是 `_filter_active()`（规则 + 勾了「因子过滤」）或者是因子族
            # 本身（`family == factor`：单因子/多因子/机器学习，它们本来就靠因子
            # 出信号）。规则策略没勾过滤 ⇒ 传空表 ⇒ 光标框不再列那一堆没人看的数。
            selected_keys=(
                self._selected_factor_keys()
                if (self.family == FAMILY_FACTOR or self._filter_active())
                else []),
            outcome=(self.factor_outcome
                     if getattr(self.factor_outcome, "pack", None) is not None
                     else None),
        )

    def _set_status_tip(self, text: str) -> None:
        """状态栏的完整清单挂在 tooltip 上；空串就清掉。

        侧边栏只有 360 px，几十个品种的原文塞不进正文 —— 正文留汇总，
        鼠标一悬停看逐条。**每次重跑都要先清**，否则上一批的清单会挂在新结果
        上，看起来像是这一批也失败了。
        """
        if not hasattr(self, "lbl_status"):
            return
        self.lbl_status.setToolTip(str(text or ""))

    def _clear_chart(self, msg: str) -> None:
        """没有数据时把图清空并写一句话。

        不清的话会留着上一个品种/上一个周期的图，配上一句「数据缺失」，
        看起来像是这个品种算出来了但结论为空 —— 比直接空白更误导。
        """
        self.df_raw = None
        self.df_sig = None
        self.res = None
        self.bh = None
        self.factor_outcome = None
        self.view.clear(msg)
        # 算不出来也得让 Agent 那边看见原因。「没有结果」和「结果是 0」在界面上
        # 长得一模一样，模型分不清就只能反过来问用户
        self._publish(f"没有结果：{msg}", True)

    def _finish(self, rule_signal_df: pd.DataFrame, label: str) -> None:
        """规则策略（不含因子）的收尾：回测 + 重绘。"""
        self.factor_outcome = None
        self.df_sig = rule_signal_df
        self._strategy_label = label
        _stage("回测-规则策略跑净值")
        self.res = run_backtest(rule_signal_df, self.cfg, label=label)
        self.bh = buy_and_hold(self.df_raw, self.cfg)
        _stage("回测-规则策略画图")
        self.view.show_result(self.df_sig, self.df_raw, self.res, self.bh,
                              self._view_ctx(label))
        self._publish_result()
        _stage("")

    def _apply_outcome(self, out: fstrat.FactorOutcome, rule_signal) -> None:
        """因子计算完成后的统一收尾。"""
        if self._closing:
            return
        pack = getattr(out, "pack", None)
        self.factor_outcome = out if pack is not None else None
        self.df_sig = out.df
        if self.family == FAMILY_FACTOR:
            label = out.label
        elif pack is None:
            rlabel = STRATEGIES[self.cb_strategy.currentData()].label
            label = f"{rlabel} + 策略过滤（{out.label}）"
        else:
            rlabel = STRATEGIES[self.cb_strategy.currentData()].label
            label = f"{rlabel} + 因子过滤（{pack.label}）"
        self._strategy_label = label
        _stage("回测-因子策略跑净值")
        self.res = run_backtest(out.df, self.cfg, label=label)
        self.bh = buy_and_hold(self.df_raw, self.cfg)
        _stage("回测-因子策略画图")
        self.view.show_result(self.df_sig, self.df_raw, self.res, self.bh,
                              self._view_ctx(label))

        # 展期/期权因子需要额外的合约与期权数据。美股没有，部分期货品种也可能
        # 没下过衍生数据 —— 这种情况分数全为 NaN，回测结果是「一笔交易都没有」。
        # 不解释一句的话，看起来就像策略本身没信号，实际是数据没到。
        score = getattr(out.pack, "score", None)
        if score is not None and int(score.notna().sum()) == 0:
            why = "需要真实合约 / 期权数据" if self.market == "cn" else "美股没有合约与期权数据"
            self.lbl_status.setText(
                f"所选因子在当前标的没有任何可用值（{why}），因此不会产生信号"
            )
        self._publish_result()
        _stage("")

    # ---------------------------------------------------------- 实时行情
    def _wire_live(self) -> None:
        self.live.started.connect(self._on_live_started)
        self.live.stopped.connect(self._on_live_stopped)
        self.live.bars.connect(self._on_live_bars)
        self.live.aux_snapshot.connect(self._on_live_aux)
        self.live.state.connect(self._on_live_state)
        self.live.failed.connect(self._on_live_failed)
        self.live.log.connect(self._on_live_log)

    def _wire_study_live(self) -> None:
        """研究页那条行情会话。信号各走各的槽，但画的是同一张图。"""
        self.study_live.started.connect(self._on_study_live_started)
        self.study_live.stopped.connect(self._on_study_live_stopped)
        self.study_live.bars.connect(self._on_study_live_bars)
        self.study_live.aux_snapshot.connect(self._on_live_aux)
        self.study_live.state.connect(self._on_study_live_state)
        self.study_live.failed.connect(self._on_study_live_failed)
        self.study_live.log.connect(self._on_study_live_log)

    def _current_pair(self) -> tuple[str, str] | None:
        item = self._current_item()
        if not item:
            return None
        sym, ex = split_key(item["key"])
        if not sym:
            return None
        # 美股没有交易所这一维，`(AAPL, "")` 是合法的
        if not ex and self.market != "us":
            return None
        return sym, ex

    # ---- 夜盘定时启动：先刷一次主力切换表 ----

    def _on_scheduled_start_all(self) -> None:
        """账户定时的「启动全部」入口：夜盘先把切换表刷到最新再启策略。

        夜盘 20:55 登录 → 21:00 开盘之间只有几分钟，而盘后 15:30 那条天勤
        日程刷的是日盘口径；21:00 才换月的品种（主力映射傍晚才更新）在表里
        还是老合约，策略一启动就用旧复权因子算信号 / 盈亏。这里在启动前
        **同步等一次**轻量刷新（后台线程，界面不卡），最多等 45 秒 ——
        拿不到会话 / 超时也要启动，不能让一晚的策略全停在网络请求上。
        """
        session = str(getattr(self.trade_page, "_acc_start_session", "") or "")
        if session != "夜盘":
            self._start_all_now()
            return
        th = getattr(self, "_switch_thread", None)
        if th is not None:
            if self._switch_ticket is not self.trade_page._acc_ticket:
                self.trade_page.on_log("夜盘启动前：上一批仍在预刷，按现有切换表启动")
                self._start_all_now()
            return
        api = None
        try:
            api = (self.trade_page.live.live_api()
                   or self.study_live.live_api())
        except Exception:                   # noqa: BLE001
            api = None
        if api is None:
            self.trade_page.on_log(
                "夜盘启动前：拿不到天勤会话，跳过切换表预刷，直接启动全部")
            self._start_all_now()
            return
        try:
            from ttrade import tqstore

            pairs = list(tqstore.switch_symbols() or [])
        except Exception:                   # noqa: BLE001
            pairs = []
        if not pairs:
            self.trade_page.on_log(
                "夜盘启动前：切换表品种为空，跳过预刷，直接启动全部")
            self._start_all_now()
            return
        self._switch_prefetch_done = False
        self._switch_ticket = ticket = self.trade_page._acc_ticket
        worker = SwitchFetchWorker(api, pairs)
        thread = QThread(self)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.done.connect(self._on_switch_fetched)
        worker.failed.connect(self._on_switch_fetch_failed)
        worker.done.connect(thread.quit)
        worker.failed.connect(thread.quit)
        thread.finished.connect(self._switch_finished)
        thread.finished.connect(thread.deleteLater)
        self._switch_worker, self._switch_thread = worker, thread
        # 看门狗：网络慢 / 天勤不回也不能拖到开盘之后
        QTimer.singleShot(45_000, lambda: self._on_switch_fetch_timeout(ticket))
        self.trade_page.on_log(
            f"夜盘启动前：先从已有天勤会话刷一次主力切换表（{len(pairs)} 个品种）")
        thread.start()

    def _on_switch_fetched(self, st: dict) -> None:
        st = dict(st or {})
        added = int(st.get("added") or 0)
        touched = int(st.get("touched") or 0)
        note = f"夜盘启动前：切换表已刷新（新增 {added} 次换月 / {touched} 个品种"
        refreshed = int(st.get("refreshed") or 0)
        if refreshed > 0:
            note += f"，已重刷 {refreshed} 个品种周期的复权因子"
        elif refreshed < 0:
            note += "，历史复权重刷失败（表已更新，请留意因子口径）"
        if st.get("failed"):
            note += f"，{len(st['failed'])} 个品种取价失败"
        note += "），现在启动全部策略"
        self._finish_switch_prefetch(note)

    def _on_switch_fetch_failed(self, msg: str) -> None:
        self._finish_switch_prefetch(
            f"夜盘启动前：切换表刷新失败（{msg}），按旧表启动全部策略")

    def _switch_finished(self):
        self._switch_worker = self._switch_thread = None

    def _on_switch_fetch_timeout(self, ticket) -> None:
        if ticket is self._switch_ticket and not self._switch_prefetch_done:
            self._finish_switch_prefetch(
                "夜盘启动前：切换表刷新超时（45 秒），按旧表启动全部策略")

    def _finish_switch_prefetch(self, note: str) -> None:
        if self._switch_prefetch_done:
            return
        self._switch_prefetch_done = True
        if self._switch_ticket is not self.trade_page._acc_ticket:
            self.trade_page.on_log("夜盘启动前：原场次已取消，忽略预刷结果")
            return
        self.trade_page.on_log(note)
        self._start_all_now()

    def _start_all_now(self) -> None:
        page = self.trade_page
        if self._closing or not page._start_authorized():
            page._cancel_scheduled_start("启动前复核未通过")
            return
        # 先消费再调用，避免重入或迟到事件重复启动。
        page._acc_ticket = None
        page._acc_start_session = ""
        try:
            groups = self.portfolio_page._start_all()
            if groups:
                self.portfolio_page._track_scheduled_start(groups)
            else:
                page.on_log("账户定时：启动全部未通过检查，" + self.portfolio_page.lbl_msg.text())
        except Exception as exc:
            page.on_log(f"账户定时：启动全部失败，{type(exc).__name__} {exc}")

    def _on_trade_connect(self, payload) -> None:
        """从「账户透视和交易」页点「连接」：这是**唯一**会去连柜台的入口。

        `payload` 是 `(specs, feed)`：勾选的账户 + 行情源。账户可以跨柜台
        （天勤 + CTP + 融航）混选 —— 每个柜台各自一条连接，同时登录；K 线只取
        `feed` 指定的那一家，持仓 / 委托 / 成交全部合并。

        沿用当前选中的品种与周期，只为了有盘口 / 持仓 / 委托可看。

        **不补本地历史**。这个动作的语义是「登录账户」，用户要看的是持仓/资金/
        委托，而 `hub.start()` 之后这些东西就有了。补历史一个品种十年 5m 要几十
        秒到几分钟，撞上天勤运维窗口（19:00-19:30）还会一直等到 19:31 —— 为了
        画 K 线把「登录」卡住几分钟是不划算的。

        研究页不再自动接实时（早先换品种 / 换周期各接一次，回测的时候动不动就
        登录一遍天勤）。这里连上之后，如果品种和周期跟研究页当前选的一致，那页
        的 K 线照样会跟着实时刷新 —— 走的是同一条 `_on_live_bars`，不用再单开
        一个连接。
        """
        if isinstance(payload, tuple) and len(payload) == 2:
            specs, feed = payload
        else:                       # 兼容老调用（直接传 specs 列表）
            specs, feed = payload, ""
        # 🔴 **行情源全系统只有一份**（2026-12-04 用户）：真源是「账户透视和交易」
        # 页工具栏那个「行情源」（`MarketFeed`），策略引擎、K 线、组合页都跟它走。
        # 这里**不再用页面传上来的键**：那个键来自「勾选账户所属柜台」的隐藏下拉框，
        # 单柜台登录时退化成那家柜台（现场：组合页「行情源 融航」、交易页「天勤」），
        # 于是图用融航、策略用天勤，理论仓与账户实际永远对不上账。
        try:
            from ttrade.market_feed import MarketFeed as _MF

            # 🔴 用 `peek()` 不用 `get()`（2026-12-04 用户）：登录账户**不许**顺手
            # 把行情连起来。`get()` 在首次调用时会连默认源，等于「行情连接挂到
            # 账户登录上」，正是要解耦掉的那件事。启动时 `MarketFeed.warm_up()`
            # 已经在后台连了，这里只读当前选中的源。
            mf = _MF.peek()
            feed = (mf.source if mf is not None else "") or feed
        except Exception:                        # noqa: BLE001 - 取不到就沿用传值
            pass
        # 记下这一批账户：切行情源时要按同一批重连（K 线跟着换源）
        self._live_specs = list(specs)

        if self.market not in ("cn", "cn_stock"):
            self.trade_page.on_failed("交易只接了国内期货 / A 股")
            return
        if not specs:
            self.trade_page.on_failed("先在账户列表里勾选要连接的账户")
            return
        # 柜台（CTP / 融航）只做国内期货。**不再禁止和天勤混选** —— 混选时每个
        # 柜台各开一条连接，这正是「同时登录」；但市场必须是国内期货
        counters = [s for s in specs if getattr(s, "backend", "tq") != "tq"]
        if counters and self.market != "cn":
            names = "、".join(sorted({getattr(s, "backend", "") for s in counters}))
            self.trade_page.on_failed(
                f"{names} 账户只交易国内期货，请把市场切到「国内期货」")
            return
        pair = self._current_pair()
        period = "5m" if tqdata.is_daily(self._period()) else self._period()
        if pair is None:
            self.trade_page.on_failed("先在「策略研究」页选一个品种")
            return
        # 两条会话画的是同一张图，同品种同周期会互相把 `_live_last` 顶掉。账户
        # 这条连上之后本来就会喂研究页的 K 线（见上面的说明），研究页那条先收掉
        self._stop_study_live()
        self._live_pending = True
        self.live.start(specs, pair[0], pair[1], period, need_history=False,
                        feed=feed or "")
        self.lbl_live_msg.setText("正在连接…")

    def _on_feed_source_changed(self, key: str) -> None:
        """行情源切了：只改「K 线读哪条 hub」，**一根连接都不动**。

        🔴 原来这里 `self.live.stop()` + 重新 `_on_trade_connect()` 整条会话重起 ——
        那会把天勤账户会话的引用放掉（refs 归零就 close），用户看到的就是
        「切到融航，快期模拟被登出」（2026-12-04 现场）。行情切换不该影响账户，
        所以改成**就地换 feed**：`HubSet.feed` 指向新源那条 hub 即可，订阅不动。

        新源没有已登录的 hub 时（比如没登过 CTP 账户）**保持原样**，并在实时提示
        里说清楚 —— 宁可图暂时还用老源，也不去踢账户。
        """
        try:
            ok = bool(self.live.set_feed(key))
        except Exception:                        # noqa: BLE001
            ok = False
        if ok:
            # 新源那条 hub 可能从没订过当前品种 —— 补一次订阅（不重连账户）。
            # `HubSet.subscribe()` 是幂等的：参数没变就跳过，不会重置正在攒的 bar
            try:
                self.live.resubscribe()
            except Exception:                    # noqa: BLE001
                pass
        if not ok:
            self.lbl_live_msg.setText(
                f"行情源已切到 {key}，但该源还没有已登录的账户："
                "K 线继续用现有连接（账户登录状态未受影响）")
        else:
            # 🔴 切成功了也**刷一次角标**（2026-12-11）：角标那句「行情源 …」
            # 是启动时 `LiveWorker` 打的一行日志，之后没人改。用户切完源再看
            # 角标还是旧的，又会以为是没生效。
            try:
                self.lbl_live_msg.setText(self._live_feed_text())
            except Exception:                    # noqa: BLE001 - 刷新失败不影响切换
                pass

    def _live_feed_text(self) -> str:
        """切源后重算角标那句「实时 · 已连接 …；行情源 …」。

        🔴 2026-12-11：角标原来是启动时 `LiveWorker` 打的一行日志，之后没人改 ——
        用户切完行情源，角标还是旧的，又以为没生效。

        口径和 `LiveWorker._feed_note()` **一致**（那一条只在 `run()` 里发一次，
        这里在切源后补发）。因为 `HubSet` 是 `run()` 里的局部对象、没挂在 worker
        上，这里按「会话后端 + 全局源」直接推导，不依赖它：

          · 全局源（`MarketFeed.source`）= 策略引擎 / K 线 / 研究页读的那份；
          · 柜台侧 = 有已登录会话的后端里，正好是全局源的那一家才写；
            不是就不写「行情源 XX」，免得又拿别家冒充行情源。
        """
        from gui.live import BACKEND_LABELS

        names, backs = [], []
        for name, sess in (getattr(self.live, "_sessions", {}) or {}).items():
            names.append(BACKEND_LABELS.get(name, name))
            backs.append(str(name))
        try:
            from ttrade.market_feed import MarketFeed

            glob = str(MarketFeed.get().source or "")
        except Exception:                        # noqa: BLE001
            glob = ""
        gname = BACKEND_LABELS.get(glob, glob) if glob else ""
        head = ("已连接：" + "、".join(names)) if names else "未连接账户"
        if not gname:
            tail = "；行情源未设"
        elif glob in backs:
            tail = f"；行情源 {gname}"
        else:
            # 全局源那家没有登录会话：柜台侧取不到行情，但 K 线走 MarketFeed
            # 不受影响 —— 这一点必须写出来，否则用户以为「行情源没生效」
            tail = f"；行情源 {gname}（柜台侧未指定，K 线不受影响）"
        return f"● 实时 {head}{tail}"

    def _on_live_stop(self) -> None:
        self.live.stop(wait=False)
        self.lbl_live_msg.setText("实时已停止")

    def _on_live_stop_one(self, name: str) -> None:
        """只断开一个账户（账户表每行的「登出」）。

        不断研究页那条行情会话：它和账户是两条独立的连接，账户全断完了 K 线
        也不必跟着停（用户可能正拿它看图）。
        """
        if self.live.stop_one(name):
            self.trade_page.on_log(f"已断开「{name}」")
        else:
            self.trade_page.on_log(f"「{name}」本来就没连着")

    # ---- 研究页的实时（手动） ----

    def _on_study_live_toggled(self, on: bool) -> None:
        if not on:
            self.study_live.stop(wait=False)
            self.lbl_live_msg.setText("实时已停止（只显示本地历史）")
            return
        err = self._start_study_live()
        if err:
            self._sync_live_btn(False)
            self.lbl_live_msg.setText(err)
            return
        self._sync_live_btn(True)

    def _start_study_live(self) -> str:
        """起研究页的行情会话。返回空串表示已经发出去，否则是要显示的原因。"""
        if self.market not in ("cn", "cn_stock"):
            return "实时行情只接了国内期货 / A 股"
        pair = self._current_pair()
        if pair is None:
            return "先选一个品种"
        period = self._period()
        if tqdata.is_multiday(period):
            # 2 日 / 周线是由日线合成的：盘中那根日线还没收，合成出来的粗周期
            # bar 也就是半成品；2 日线更麻烦 —— 它的配对是按行序两两成对，
            # 新来一根日线会让配对整体错位一格，实时段和历史段算出来的不是同一根
            return (f"「{PERIOD_LABEL.get(period, period)}」由日线合成，没有实时行情；"
                    "要实时请把周期切到「日线」")
        if period not in tqdata.PERIODS:
            # `1d` 是 Tushare 的日线 CSV，没有实时源；天勤日线的键是 `1d_tq`
            return "「日线Tushare」没有实时行情，要实时日线请把周期切到「日线」（天勤）"
        # 不清 `_live_src`：连上之前让原来那条会话继续画（多半就是同一个品种），
        # 连不上也不会把图冻住。接管发生在 `started` 里
        self.lbl_live_msg.setText(
            f"正在连接 {pair[0]} {PERIOD_LABEL.get(period, period)}，先补本地历史…"
        )
        # 补历史放在 worker 线程里（十年 5m 要几十秒），界面不冻；`ready` 之后
        # 才开始收 bar，所以这里不用等
        # 把当前选中的因子一起交给 worker：只有选了展期 / 期权族因子时才需要
        # 订真实合约和期权报价、盘中现算并覆盖活 bar（跨周期因子也算进来）。
        keys = list(self._selected_factor_keys()) + list(self._trigger_keys())
        try:
            fc = self._factor_cfg()
            keys += list(getattr(fc, "trigger_keys", None) or [])
            keys += list((getattr(fc, "factor_periods", None) or {}).keys())
        except Exception:                               # noqa: BLE001
            pass
        tf = getattr(self, "cb_tfactor", None)
        if tf is not None and tf.currentData():
            keys.append(str(tf.currentData()))
        self.study_live.start(None, pair[0], pair[1], period, need_history=True,
                              aux_keys=keys)
        return ""

    def _sync_live_btn(self, on: bool) -> None:
        """按钮状态跟着会话走。必须屏蔽信号，否则 setChecked 又触发一轮 toggled。"""
        if not hasattr(self, "btn_live"):
            return
        self.btn_live.blockSignals(True)
        self.btn_live.setChecked(on)
        self.btn_live.setText("■ 实时中" if on else "启动实时")
        self.btn_live.blockSignals(False)

    def _stop_study_live(self) -> None:
        """换品种 / 换周期 / 换市场：实时一律断开，按钮回到未点状态。

        研究页是调参的地方。每换一次就重连天勤、重补一遍历史，边拖滑杆边登录
        既慢又占连接 —— 要实时得自己再点一次。
        """
        self._study_analysis_cache = None
        self._study_cross_refresh.stop()
        if hasattr(self, "study_live") and self.study_live.running:
            self.study_live.stop(wait=False)
        if self._live_src == "study":
            self._live_src = ""
            self._live_last = None
            self._live_bar_key = None
            self.lbl_live.setText("本地历史")
            self.lbl_live.setStyleSheet(f"color: {C_MUTED}; font-size: 11px;")
        self._sync_live_btn(False)

    def _on_live_started(self, key: str) -> None:
        # 🔴 交易页的账户会话**不接管研究页**：研究页没点「启动实时」就只看本地
        # 历史。以前这里无条件 `_live_started_from(key, "trade")`，于是用户在
        # 交易页连上账户后，研究页会「偷偷」跟着实时重算（每帧 `merge_live` +
        # 重绘），界面卡顿、日志刷满 `[LIVE]`，按钮却还是「启动实时」。
        if not (hasattr(self, "study_live") and self.study_live.running):
            # 但顶栏那行「正在连接…」必须收掉：连上了就换成连接摘要，否则它会
            # 一直挂在「本地历史，正在连接…」（2026-12-16 TL 现场）
            if self._live_pending:
                self._live_pending = False
                try:
                    self.lbl_live_msg.setText(self._live_feed_text())
                except Exception:                # noqa: BLE001
                    pass
            return
        self._live_pending = False
        self._live_started_from(key, "trade")

    def _on_study_live_started(self, key: str) -> None:
        self._live_started_from(key, "study")
        if self.family == FAMILY_CROSS:
            self._start_study_cross_refresh()

    def _live_started_from(self, key: str, src: str) -> None:
        sym, _ex = split_key(key)
        self._study_analysis_cache = None
        self._live_pending = False
        self._live_key = key
        # 图归最后启动的那条会话。两条同时跑时（研究页点了实时、交易页也连着），
        # 让各自的推送都往上画会互相把 `_live_last` 顶掉，表现是「一根 bar 反复重算」。
        self._live_src = src
        # 用会话自己的周期，不是研究页当前选的那个 —— 交易页可能按 5m 连，
        # 而研究页停在日线上，拿错了会去拼「5 分钟 bar + 日线历史」这种垃圾
        ctl = self.study_live if src == "study" else self.live
        self._live_period = ctl.period or self._period()
        self._live_seq += 1
        self._live_last = None
        self._live_bar_key = None
        self._live_patch_ts = 0.0
        self._live_aux_snap = {}   # 上一品种的现算值不能带进这一轮
        # 工作线程刚把缺口补进库，缓存里的旧数据要作废，否则实时段会接在旧尾巴上
        self.store.invalidate(key, self._live_period)
        # 纯本地历史（不带实时尾巴、不含 aux）—— 与引擎 `_qfq_base` 同源同口径
        self._live_base = self.store.local(key, self._live_period)
        # 从交易页连的账户不补历史（见 `_on_trade_connect`），这时本地一根都没有。
        # 写「0 根历史」看着像出错，直接说清楚是没补。
        n_base = 0 if self._live_base is None else len(self._live_base)
        tail = f"{n_base:,} 根历史" if n_base else "未补本地历史"
        extra = ""
        if self._live_period != self._period():
            # 交易页按 5m 连的，这边在看日线 —— 图不会跟着动，别让人以为卡住了
            extra = f"；当前图是 {PERIOD_LABEL.get(self._period(), '')}，不跟随"
        self.lbl_live_msg.setText(
            f"实时中 · {sym} {PERIOD_LABEL.get(self._live_period, '')}（{tail}）{extra}"
        )
        self.lbl_live.setText("● 实时")
        self.lbl_live.setStyleSheet(f"color: {C_UP}; font-size: 11px; font-weight: 600;")

    def _on_live_stopped(self) -> None:
        if self.live.running:
            return      # 换品种时旧线程收尾，新的已经在跑了，别把标签刷回去
        if self._live_src == "study":
            return      # 图还在研究页那条会话上，别把它的状态刷掉
        if self._live_src != "trade":
            # 连接还没 started 就全断了（例如全部账户登录失败）：把顶栏的
            # 「正在连接…」收回；已经写过失败原因的别覆盖
            if self._live_pending:
                self._live_pending = False
                self.lbl_live.setText("本地历史")
                self.lbl_live.setStyleSheet(f"color: {C_MUTED}; font-size: 11px;")
                try:
                    if self.lbl_live_msg.text() == "正在连接…":
                        self.lbl_live_msg.setText(
                            "实时已停止（只显示本地历史；连接在「账户透视和交易」页）")
                except Exception:                # noqa: BLE001
                    pass
            return      # 交易页会话从没接管研究页，别动研究页的本地历史标签
        self._live_src = ""
        self.lbl_live.setText("本地历史")
        self.lbl_live.setStyleSheet(f"color: {C_MUTED}; font-size: 11px;")
        self.lbl_live_msg.setText("实时已停止（只显示本地历史；连接在「账户透视和交易」页）")

    def _on_study_live_stopped(self) -> None:
        self._study_cross_refresh.stop()
        if self.study_live.running:
            return
        self._sync_live_btn(False)
        if self._live_src != "study":
            return
        self._live_src = ""
        self._live_last = None
        self._live_bar_key = None
        self.lbl_live.setText("本地历史")
        self.lbl_live.setStyleSheet(f"color: {C_MUTED}; font-size: 11px;")
        self.lbl_live_msg.setText("实时已停止（只显示本地历史）")

    def _on_live_log(self, msg: str) -> None:
        if self._live_src == "trade":
            self.lbl_live_msg.setText(msg)
        self.trade_page.on_log(msg)

    def _on_live_failed(self, msg: str) -> None:
        if self._live_src == "trade":
            self.lbl_live_msg.setText(msg)
        elif self._live_pending:
            # 连接还没 started 就失败：`_live_src` 是空串，以前这里直接不更新，
            # 顶栏就一直停在「正在连接…」
            self.lbl_live.setText("本地历史")
            self.lbl_live.setStyleSheet(f"color: {C_MUTED}; font-size: 11px;")
            self.lbl_live_msg.setText(msg)
        self.trade_page.on_failed(msg)

    def _on_live_state(self, st) -> None:
        # 只有带账户的那条连接才更新 `_live_state`：Agent 下单要读它的持仓和
        # 报单额度，行情会话覆盖上去就成了「有行情、没账户」的空状态
        self._live_state = st
        self._show_quote(st)

    def _on_study_live_state(self, st) -> None:
        self._show_quote(st)

    def _show_quote(self, st) -> None:
        """顶部这条**只显示状态 / 日志**，不再显示报价。

        用户 2026-11-20 明确要求：交易页下面已经有「报价」表（合约 / 最新 /
        涨跌 / 买价 / 卖价 / 时间），顶部再来一行 `cu2612 ... 买 x 卖 y` 是
        同一份数字的第二出处 —— 两处的保留位数、量口径还不一样，看的人会
        以为行情在跳。

        老实现每次 `LiveState` 推送（0.4 秒一次）都把 `lbl_live_msg` 覆盖成
        一行报价，于是连「ProxyError」「实时已停止」这类真正要看的状态提示
        也会被刷掉。现在这条只由 `_on_live_log` / `_on_live_failed` 写，
        行情不再抢它。
        """
        return

    def _on_study_live_log(self, msg: str) -> None:
        self.lbl_live_msg.setText(msg)

    def _on_study_live_failed(self, msg: str) -> None:
        self.lbl_live_msg.setText(msg)
        self._sync_live_btn(False)

    def _on_live_aux(self, snap) -> None:
        """worker 现算出展期 / IV 摘要：缓存起来，下一帧拼 K 线时只用一份。"""
        if (self._live_src != "trade"
                and not (hasattr(self, "study_live") and self.study_live.running)):
            return          # 研究页没开实时，交易页会话的快照不往研究页塞
        self._live_aux_snap = dict(snap or {})

    def _on_live_bars(self, live_df) -> None:
        self._apply_live_bars(live_df, "trade")

    def _on_study_live_bars(self, live_df) -> None:
        self._apply_live_bars(live_df, "study")

    def _apply_live_bars(self, live_df, src: str) -> None:
        """实时帧入口：**重入保护 + 慢帧计时**（2026-12-03，用户报「实时中卡壳」）。

        🔴 卡壳的机理不在「等数据」：worker 每 0.4~0.8 秒推一帧，而一帧里
        「`merge_live` + 因子尾窗重算 + 整张 K 线重绘」可能要几百毫秒。Qt 的排队
        事件**不会丢**，前一帧还没画完后一帧又到了 ⇒ 队列越积越长，界面表现就是
        「点了没反应、越跑越卡」。所以：
          ① 正在画的时候来的帧直接丢掉（实时图只需要最新那帧）；
          ② 单帧超过 250ms 落一行 `[LIVE]` 耗时，把「合并 / 信号 / 绘制」分开记，
             下次再有人报卡，直接看是哪一段，不用猜。
        """
        if getattr(self, "_live_busy", False):
            self._live_dropped = getattr(self, "_live_dropped", 0) + 1
            return
        self._live_busy = True
        t0 = time.monotonic()
        try:
            self._apply_live_bars_impl(live_df, src)
        finally:
            self._live_busy = False
            cost = time.monotonic() - t0
            if cost >= 0.25:
                self._live_slow = getattr(self, "_live_slow", 0) + 1
                self._log_live(
                    f"[LIVE] 单帧 {cost * 1000:.0f}ms"
                    f"（丢弃 {getattr(self, '_live_dropped', 0)} 帧）"
                    f" stage={getattr(self, '_live_stage', '?')}"
                    f" src={src} {self._live_period or self._period()}")

    def _log_live(self, text: str) -> None:
        """实时慢帧日志：进「数据管理 → 日志」那一栏 + 标准日志文件。

        不弹窗、不写状态栏 —— 卡顿的现场不该再触发一次界面动作。
        """
        try:
            import logging
            logging.getLogger("ttrade.live").warning(text)
        except Exception:                              # noqa: BLE001
            pass
        page = getattr(self, "data_page", None)
        logger_fn = getattr(page, "_log", None)
        if callable(logger_fn):
            try:
                logger_fn(text)
            except Exception:                          # noqa: BLE001
                pass

    def _study_cache(self):
        cache = getattr(self, "_study_analysis_cache", None)
        if cache is None:
            from ttrade.live_analysis_cache import LiveAnalysisCache
            cache = self._study_analysis_cache = LiveAnalysisCache()
        return cache

    def _apply_live_bars_impl(self, live_df, src: str) -> None:
        """实时 K 线到了：新 bar 就整体重算，同一根内只刷价格。"""
        if src != self._live_src:
            return          # 另一条会话在画这张图，这条的推送丢掉
        if self._closing or live_df is None or live_df.empty:
            return
        pair = self._current_pair()
        if pair is None or self._live_key != contract_key(pair[0], pair[1]):
            return          # 推送还是上一个品种的，丢掉
        if self._live_period and self._live_period != self._period():
            return          # 品种对上了但周期不一样（交易页按 5m 连的，研究页在看日线）
        # 人不在研究页就不画。一次重绘是 matplotlib 整图重建，实测 8000 根 1h
        # 要 100~230ms；实时每秒最多推 2.5 帧，主线程三成时间耗在画一张看不见的
        # 图上 —— 表现就是「在账户页点下单，按钮要顿一下才反应」。
        # `_live_last` 故意不更新：切回研究页的下一帧会判成「新 bar」，走一次
        # 完整重算把不在的这一段补上。
        if self.pages.currentWidget() is not self.study_page:
            return
        # 没走完的那根 bar，收盘价每来一个 tick 就变一次。天勤一秒推十几笔，
        # 每笔都 `merge_live` + 重画整张 K 线，主线程直接被占满 —— 界面看着
        # 就是「一打开就卡住」。同一根内限到 2.5 次/秒，肉眼看不出差别。
        ts_new = live_df.index[-1]
        # 🔴 判「新 bar」用**周期桶**，不能用裸时间戳（见 live_bar_key 的说明）。
        # 15m 由 5m 现合，同一根 09:00 的 bar 在 09:10/09:15/09:20 会给出三个
        # 不同的 index[-1]；老代码因此一根 bar 重算三遍，1h 十二遍。
        key = live_bar_key(ts_new, self._live_period or self._period())
        now = time.monotonic()
        # 🔴 同一根 bar 内的「刷价格」= **一次 matplotlib 整图重建**
        # （`_render_kline_impl()` 里先 `canvas.fresh()` 再建所有图元，实测
        # 500~900ms/帧）。原来限到 0.4 秒一次，等于主线程一半以上时间在重画
        # 一张只差最后几毛钱的图 —— 用户看到的就是「实时中，卡壳」。
        # 2026-12-03 起 result_view 有了 blit 快路径（存背景 + 只改最后一根的
        # 三个集合，10ms 量级），所以这里可以调回「跟手」的 0.3 秒；
        # 万一那一帧出界/根数变了回落整图重建，也就慢这一次。
        interval = float(getattr(self, "_live_patch_sec", 0.3))
        # 价格没变（同一个 tick 被重复推下来）就什么都不做 —— 重建一次 500ms
        # 换一个一模一样的画面，纯浪费
        px_now = round(float(live_df["close"].iloc[-1]), 6)
        px_same = (getattr(self, "_live_px", None) == px_now)
        if (self._live_bar_key is not None and key == self._live_bar_key
                and (now - self._live_patch_ts < interval or px_same)):
            return
        self._live_px = px_now
        self._live_patch_ts = now
        # 本地一根都没有（这个周期还没补过历史，或者补历史失败了）时也要画：
        # 实时段自己就是全部行情，3000 根 1h 足够算指标。早先这里在
        # `_live_base is None` 上直接 return，表现是「标签写着实时中、图一动不动」
        # 统一口径（2026-12-17，实盘引擎不动、研究页对齐它）：
        #   worker 推来的 `live_df` 是原始实时段（MarketFeed.bars / 纯 OHLCV、
        #   原始价、无因子列）。先登记给「查看回测」用（存**原始段**，不再存
        #   已合并帧 —— 免得下游把它当原始段再合并一次），再用
        #   `frame_build.build_frame`：纯本地 qfq + 原始实时段 → 换月按切换表
        #   复权合并（同引擎 `_roll_merge`）→ 补 trading_day → 挂天勤源衍生列
        #   （同引擎 `_with_aux`）。
        _period_now = self._live_period or self._period()
        _sym_now, _, _ex_now = str(self._live_key).rpartition("_")
        tqlive.set_live_tail(self._live_key, _period_now, live_df)
        if _sym_now and _ex_now:
            merged = frame_build.build_frame(
                self._live_base, live_df, _sym_now, _ex_now, _period_now,
                aux_dir=AUX_DIR, cfg=self._window_config(), live_window=True,
                prefix_cache=self._study_cache().frame(self._live_key, _period_now))
        else:
            merged = tqlive.merge_live(self._live_base, live_df)
        if merged is None or merged.empty:
            return
        # 日内因子：把 worker 刚算出来的 roll_intra / IV 摘要写到最后那根活 bar。
        # 历史那段仍是 attach_for_period 挂的上一交易日快照，绝不回写（前视）。
        if self._live_aux_snap:
            merged = live_data.overlay_snapshot(
                merged, self._live_aux_snap, _period_now)
        prev = self._live_bar_key
        if prev is not None and key < prev:
            return          # 晚到的旧帧：拿它重算会把新 bar 顶回去
        new_bar = prev is not None and key != prev
        first = prev is None
        self._live_last = ts_new
        self._live_bar_key = key
        if not (first or new_bar):
            self._live_stage = "patch"
            self._patch_live_bar(merged)
            return
        # 多品种 / 截面没有「这一根主连 K 线」的单一视图：研究页的实时只订了当前
        # 主连那一条会话，拿它去重跑 N 条腿的组合回测（每次几条到几十条，还要
        # 重建整页 K 线）纯属把界面拖死。这类策略要看实时请去组合页。
        if self.family == FAMILY_CROSS or self._multi_symbols():
            return
        self._live_stage = "signal+render"
        self._live_refresh(merged)

    # 实时只算最后一根的信号：走实盘引擎 `_refresh_signal` 那套思路 ——
    # 不回放、不回测、不重建结果页；历史 signal 一根都不重算。
    # 🔴 `_LIVE_SIGNAL_TAIL` 已删除（2026-12-11）：原来实时帧只在最后 600 根上
    # 算因子，而实测 600 根上 IM 5m 多因子 `factor_score` **整列 NaN**，
    # 要 15,000 根才和整段一致。整段 51,096 根只要 87ms（新 bar 才触发一次，
    # 5 分钟一回），没有理由截。见 `_live_signal_only`。「补数完后重新回测一遍」。

    def _live_refresh(self, merged: pd.DataFrame) -> None:
        """实时新 bar：按实盘引擎同一口径重建整帧、只重算信号后刷画布。

        2026-12-17 起不再在 `view.df` / 已合并帧上二次 `merge_live_rolled`：
        `calc` 直接由「纯本地历史（`store.local`）+ 原始实时段（`live_tail`）」
        经 `frame_build.build_frame` 构造 —— 与实盘引擎 `_signal_frame` +
        `_with_aux` 同函数同顺序，还顺带避免状态叠加（P 12-04 尖峰 / 二次复权）。
        显示仍是用户原来的窗口（`view.df` 索引 + 新 bar），计算保留同回测的预热段。
        """
        base = getattr(self.view, "df", None)
        if base is None or not len(base):
            base = self.df_sig
        if base is None or not len(base):
            # 还没跑过一次完整回测：没有信号可增量，只把 K 线画出来
            self.view.update_kline(merged)
            return
        period = self._live_period or self._period()
        calc = merged
        key = self._live_key
        sym, _, ex = str(key).rpartition("_")
        try:
            raw = tqlive.live_tail(key, period)
            local = self.store.local(key, period) if (sym and ex) else None
            # The incoming frame already uses _live_base. Rebuild only if
            # the store has replaced that base after a history refresh.
            if (local is not None and local is not self._live_base and len(local)
                    and raw is not None and len(raw)):
                calc = frame_build.build_frame(
                    local, raw, sym, ex, period, aux_dir=AUX_DIR,
                    cfg=self._window_config(), live_window=True,
                    prefix_cache=self._study_cache().frame(key, period))
                if self._live_aux_snap:
                    calc = live_data.overlay_snapshot(calc, self._live_aux_snap, period)
        except Exception:                    # noqa: BLE001
            calc = merged
        # 纯行情帧（OHLCV + 衍生列，还没接旧结果列 / signal）：给下方
        # `_present_live_result()` 当 `raw`（换个 bar 的 IC / 买卖持有基准要用）
        calc = replay.window_of(calc, self._window_config(), live=True)
        raw_all = calc
        # 把上一次回测的结果列（signal / factor_score / f_* / s_* / entry_*）
        # 接回历史段：`build_frame` 只产 OHLCV + 衍生列，历史 signal 按设计不
        # 重算（见 `_live_signal_only`）。不接回去的话规则 / ML 分支会把历史
        # signal 当成「没有」（整段变 0），画出来的持仓和上次回测对不上。
        try:
            if base is not None and len(base):
                extra = [c for c in base.columns if c not in calc.columns]
                if extra:
                    # 必须经 `join_keep_attrs`：直接 join 会丢 `attrs["symbol"]`，
                    # 基本面（仓单/库存/利润/现货…）因子在最新这根 bar 上全变 NaN
                    # （2026-12-17 P 日线 12-17「仓单变化 5 日」研究页 NaN、
                    # 查看回测有值）。
                    calc = join_keep_attrs(calc, base[extra], how="left")
        except Exception:                    # noqa: BLE001 - 接不上就按纯行情走
            pass
        calc = self._live_signal_only(calc)
        # 只把**图上要画的那几根**（原窗口索引 + 新 bar）取回来，预热段 / 更早的
        # 历史不留 —— 原窗口之外的行不回填，免得把「近 N 年」的视图撑成全史
        idx = None
        try:
            idx = base.index.union(merged.index)
            idx = idx[idx >= base.index[0]]
            show = calc.reindex(idx)
            if show is None or show.empty:
                show = calc
        except Exception:                    # noqa: BLE001
            show = calc
        raw_show = None
        try:
            if idx is not None and raw_all is not None and len(raw_all):
                raw_show = raw_all.reindex(idx)
        except Exception:                    # noqa: BLE001
            raw_show = None
        # 新 bar 到了：整页结果（K 线 / 交易记录 / 绩效对比 / 因子分析 / 阶段
        # 分析）一起按新帧重算展示 —— 只更 K 线会让交易记录里那笔空单一直停在
        # 「持仓中」、绩效 / 阶段停在上次回测（2026-12-17 用户现场）。
        self._present_live_result(show, raw_show)

    def _present_live_result(self, show, raw=None) -> None:
        """实时新 bar：用同一份 `cfg` 重跑回测，把结果页整页刷新（保留看盘窗口）。

        交易记录 / 绩效对比 / 因子分析 / 阶段分析全部由 `res` / `trades` / `bh` /
        `raw` 算出来，而它们原来停在上一次完整回测：用户 2026-12-17 现场 ——
        K 线已经显示 12-17 平空、当前状态空仓，但「交易记录」还是「共 204 笔
        （已平 203 笔 · 持仓中 1 笔）」、末笔止于 12-16，绩效 / 阶段也是旧的。
        这里在「原回测区间 + 新 bar」上 `run_backtest`，再走
        `show_result(..., keep_window=True)`（它本来就是给「同一条策略实时多了
        几根、用户还看原来那一段」用的）：K 线窗口不动，其余几页一起对上查看
        回测。重算失败就退回只刷 K 线，不能因为这一步把实时打断。
        """
        view = getattr(self, "view", None)
        try:
            if show is None or not len(show):
                return
            cfg = getattr(self, "cfg", None)
            if cfg is None or view is None or "signal" not in show.columns:
                # 没有 signal / 还没有回测配置：至少把新 K 线画上
                if view is not None:
                    view.update_kline(show)
                return
            label = str(getattr(self, "_strategy_label", "") or "策略")
            res = run_backtest(show, cfg, label=label)
            rdf = (raw if raw is not None and len(raw) == len(show)
                   else getattr(self, "df_raw", None))
            bh = (buy_and_hold(rdf, cfg) if rdf is not None and len(rdf)
                  else getattr(self, "bh", None))
            self.df_sig = show
            if rdf is not None and len(rdf):
                self.df_raw = rdf
            self.res = res
            self.bh = bh
            view.show_result(show, rdf, res, bh, self._view_ctx(label),
                             keep_window=True)
        except Exception:                    # noqa: BLE001 - 失败就退回只刷 K 线
            try:
                if view is not None and show is not None and len(show):
                    view.update_kline(show)
            except Exception:                # noqa: BLE001
                pass

    def _live_rule_state(self, key):
        cache = self._study_cache().signal(
            self._live_key, self._live_period or self._period(),
            ("rule", self._live_seq, key, self._current_params(), self._rule_reverse()))
        return cache

    def _live_rule(self, df, key):
        cache = self._live_rule_state(key)
        from ttrade.rule_incremental import RuleCache
        if cache.rule_cache is None:
            cache.rule_cache = RuleCache()
        return cache.rule_cache.compute(df, key, self._current_params(), self._rule_reverse())

    def _live_signal_only(self, df: pd.DataFrame) -> pd.DataFrame:
        """只给最后一根写 signal；不跑 `run_backtest`、不碰 res/trades。

        绩效、交易记录、因子分析停在「上次完整回测」那一刻 —— 实时帧只回答
        「最新这根是做多/做空/空仓」，这正是实盘引擎每个 bar 做的事。
        """
        out = df.copy()
        try:
            period = self._live_period or self._period()
            if self._strategy_filter_active():
                rk = self.cb_strategy.currentData()
                if not rk:
                    return out
                sf = self._strategy_filter_payload(
                    self._live_key or self.cb_symbol.currentData(), period, out)
                if not sf or sf.get("ref_df") is None or sf["ref_df"].empty:
                    return out
                rule = self._live_rule(out, rk)
                res = sfilter.run_rule_with_strategy_filter(
                    out, rule["signal"].to_numpy(int),
                    signal_cache=self._live_rule_state(rk), **sf)
                for c in ("entry_long", "entry_short", "exit_long",
                          "exit_short", "stop_dist"):
                    if c in out.columns:
                        out = out.drop(columns=[c])
                out["rule_signal"] = rule["signal"].to_numpy(int)
                out["ref_pos"] = res.df["ref_pos"]
                out["signal"] = res.df["signal"]
                return out
            if not (self.family == FAMILY_FACTOR or self._filter_active()):
                rk = self.cb_strategy.currentData()
                if not rk:
                    return out
                # 规则策略同样**整段**重算：递归状态机（SBBox 那族）的
                # `pos` / `epx` / `entry_bar` 要一路带到今天，实测 sbbox_mini LC 5m
                # 一笔持仓 4316 根 > 尾窗 600 根，从空仓起步会直接算错。
                # 用户 2026-12-11：「其实应该是补数完后，重新回测一遍」。
                sig = self._live_rule(out, rk)
                # 补数段整段回填（同因子分支）：只写最后一根会让中间几根
                # 留着完整回测时的旧值，和补进来的行情对不上。
                # 只有**确知库尾**时才回填补数段；不知道库尾（还没取过本地帧）
                # 就只写最后一根 —— 否则会把整段历史 signal 一起改写，
                # 那等于用实时参数覆盖回测结果（自检当场抓到：12-11）。
                base = getattr(self, "_live_base", None)
                if base is not None and len(base):
                    patch_idx = [i for i in out.index[out.index > base.index[-1]]
                                 if i in sig.index] or [out.index[-1]]
                else:
                    patch_idx = [out.index[-1]]
                for c in ("signal", "entry_long", "entry_short", "exit_long",
                          "exit_short", "stop_dist"):
                    if c not in sig.columns:
                        continue
                    if c not in out.columns:
                        out[c] = False if c != "stop_dist" else float("nan")
                    vals = sig.loc[patch_idx, c]
                    # 🔴 列类型对齐：回测结果里 `entry_long` 等是 bool 列，而
                    # `run_strategy` 给的是 0/1 数值 → pandas 2.x 直接抛
                    # `TypeError: Invalid value '[0 0 0]' for dtype 'bool'`
                    if c != "stop_dist" and out[c].dtype == bool:
                        vals = pd.to_numeric(vals, errors="coerce").fillna(0).astype(bool)
                    out.loc[patch_idx, c] = vals.to_numpy()
                return out

            cfg = self._factor_cfg()
            keys = list(self._selected_factor_keys())
            # 机器学习整段 walk-forward 是分钟级，实时帧绝不能碰：复用上次算好
            # 的分数（新 bar 用前值），只把分数过一遍阈值状态机。
            if self.factor_mode == "ml" and "factor_score" in out.columns:
                last = out.index[-1]
                if "signal" not in out.columns:
                    out["signal"] = 0
                if cfg.trigger_keys:
                    # 触发态没法从分数重建；新 bar 沿用上一次决策，绝不重训
                    new_sig = out["signal"].ffill().iloc[-1]
                else:
                    score = out["factor_score"].ffill()
                    sig = fstrat.hysteresis(
                        score.to_numpy(dtype=float), cfg.entry_z, cfg.exit_z)
                    new_sig = sig[-1]
                out.loc[last, "signal"] = 0 if pd.isna(new_sig) else new_sig
                return out
            # 🔴 **整段重算，不再截尾窗**（2026-12-11 用户：「其实应该是补数完后，
            # 重新回测一遍」）。
            #
            # 原来 `tail = out.tail(600)` —— 实测 600 根上 `factor_score` **整列
            # NaN**（IM 5m 多因子），要 **15,000 根**才和整段算的一致。
            # 而整段（51,096 根）只要 **87ms**，尾窗 15,000 根是 32ms，只省 55ms。
            # 也就是说：截尾窗既算不对、也没省到多少 —— 用户看到的
            # 「补数段因子 NaN」就是这么来的。
            #
            # 现在整段算。触发条件是「新 bar 到达」（5m 周期 = 5 分钟一次），
            # 不是每 tick，87ms 完全跟得上。
            tail = out
            extra = self._extra_periods(cfg, keys, period, self._live_key)
            signal_cache = self._study_cache().signal(
                self._live_key, period, (self._live_seq, self.factor_mode, keys, cfg))
            # 副周期（周线等）同样整段，理由同上：截了会和主周期口径不一致
            if self._filter_active():
                rk = self.cb_strategy.currentData()
                rule = self._live_rule(tail, rk)
                res = fstrat.run_rule_with_filter(
                    tail, rule["signal"].to_numpy(int),
                    self.factor_mode or "single", keys, cfg,
                    extra=extra, base_period=period, signal_cache=signal_cache)
            else:
                res = fstrat.run_factor_strategy(
                    tail, self.factor_mode or "single", keys, cfg,
                    extra=extra, base_period=period, signal_cache=signal_cache)
            last = out.index[-1]
            if res.df is None or res.df.empty:
                return out
            # 🔴 **补数段整段回填**，不只是最后一根（2026-12-11 用户：
            # 「补进来的这些因子值算出来，也要用于策略的信号生成，这样才完整」）。
            #
            # `res` 是在 `tail`（最后 600 根，含补数段）上算的，所以 `res.df`
            # 里补数段那些行**已经有按新因子算出来的 signal 和 factor_score** ——
            # 原来只取 `iloc[-1]` 一根，中间几根全丢了，图上就出现「补数段
            # 因子 NaN、信号也是旧的」。
            #
            # 现在按索引交集整段写。历史段（`<= 库尾`）不覆盖：那段的 signal
            # 来自完整回测，重算一遍只会引入口径差异。
            # 🔴 回填范围**不看库尾，看「out 里这一行的因子值是不是空的」**
            # （2026-12-11 用户连报三次「补数段还是 NaN」）。
            #
            # 原来按 `out.index > _live_base.index[-1]` 判补数段，两个坑：
            #   ① `_live_base` 是**启动实时那一刻**读的，如果那时库里已经含了
            #      补数段，`index[-1]` 就等于补数段末尾 ⇒ 判空 ⇒ 只剩 `[last]`；
            #   ② 库里原本有值、但被 merge 覆盖成 NaN 的行，永远进不了范围。
            # 两种都会让「明明算了却显示 NaN」。
            #
            # 现在的判据只看结果：`res.df` 里**算出来有值**、而 `out` 里
            # **还是空**的行，一律补上。这是「补数段该有什么」最直接的定义，
            # 不依赖任何时序假设。历史段天然不会被碰（那里本来就有值）。
            patch_idx = []
            _out_idx_set = set(out.index)
            for i in res.df.index:
                if i not in _out_idx_set:
                    continue
                _cur = out.at[i, "factor_score"] if "factor_score" in out.columns else None
                _new = (res.df.at[i, "factor_score"]
                        if "factor_score" in res.df.columns else None)
                _cur_empty = True if _cur is None else bool(pd.isna(_cur))
                _new_ok = not (_new is None or pd.isna(_new))
                if _cur_empty and _new_ok:
                    patch_idx.append(i)
            if not patch_idx:
                patch_idx = [last]
            for c in ("signal", "factor_score", "entry_note", "exit_note"):
                if c not in res.df.columns:
                    continue
                if c not in out.columns:
                    out[c] = ("" if c.endswith("_note") else float("nan"))
                if out[c].dtype == object or c.endswith("_note"):
                    out.loc[patch_idx, c] = res.df.loc[patch_idx, c].to_numpy()
                elif out[c].dtype == bool:
                    out.loc[patch_idx, c] = (pd.to_numeric(res.df.loc[patch_idx, c],
                                                           errors="coerce")
                                             .fillna(0).astype(bool).to_numpy())
                else:
                    out.loc[patch_idx, c] = res.df.loc[patch_idx, c].astype(float).to_numpy()
            # 因子列同样整段回填：`f_` 是原始量、`s_` 是标准化值（参与合成
            # 综合分的那个）。不补的话光标框落在补数段上就是 NaN。
            fcols = [c for c in res.df.columns
                     if c.startswith(("f_", "s_")) or c == "factor_score"]
            if fcols:
                take = patch_idx
                if take:
                    for c in fcols:
                        if c not in out.columns:
                            out[c] = float("nan")
                        out.loc[take, c] = res.df.loc[take, c].to_numpy()
            # 排障：回填了几行、还剩几行是空的。这两个数决定「图上还看不看得到 NaN」。
            try:
                _tot = len(out)
                _nan = (int(out["factor_score"].isna().sum())
                        if "factor_score" in out.columns else -1)
                print(f"[实时] 整段重算 {len(res.df)} 根，回填 {len(patch_idx)} 行，"
                      f"回填后仍 NaN {_nan}/{_tot}", flush=True)
            except Exception:                # noqa: BLE001
                pass
            return out
        except Exception as exc:                         # noqa: BLE001
            # 🔴 异常必须**落到日志**，不能只在状态栏一闪（2026-12-11）：
            # 「补数段因子 NaN」查了半天，所有链路看着都对，实际是这里抛了
            # 异常被静默吞掉、原样返回没算因子的 `out`。状态栏那行字几秒后
            # 就被下一个操作盖掉了，没人看得到。
            import traceback as _tb
            _msg = f"实时信号刷新失败：{type(exc).__name__}: {exc}"
            self.lbl_status.setText(_msg)
            try:
                print(f"[实时] {_msg}", flush=True)
                _tb.print_exc()
                _log = getattr(self, "_log", None)
                if callable(_log):
                    _log(f"{_msg}（详见控制台堆栈）")
            except Exception:                # noqa: BLE001
                pass
            return out

    def _patch_live_bar(self, merged: pd.DataFrame) -> None:
        """把还没走完的那根 bar 的最新价刷到图上，不重算策略。

        视图里的 `df` 就是 `self.df_sig` 的同一个对象，所以这里只需要改一次；
        滚到历史位置时窗口最后一根是历史 bar，视图会自己拒掉（改它等于篡改历史）。
        """
        self.view.patch_last_bar(merged)

    # 下单不在这里：「启动交易」那套开关已经下线，实盘下单统一走
    # 「账户透视和交易」页的 `strategy_runner`（按配置、按手数、拆平今平昨）。
    # 研究页只负责看行情和调参数。

    # ---------------------------------------------------------- 结果文本

    def _result_text(self) -> str:
        """把这次回测的结论摊成一段纯文本。

        两个用处：Agent 页右下角的「运行输出」，以及模型自己发起回测时喂回去的
        那段结果。所以写的是**数字**，不是「回测完成」这种话 —— 模型要的就是数字，
        少一行它就要反过来问用户，而用户手上只有这张图。

        正文由 `ttrade.replay.summary` 生成：「策略交易和组合」页双击回放出来的
        结果也要喂回模型，两处必须一字不差，否则模型看到两种格式会当成两回事。
        """
        if self.res is None or self.bh is None or self.df_raw is None:
            return ""
        item = self._current_item()
        sym = item.get("symbol") or item.get("key") or ""
        ex = item.get("exchange") or ""
        head = contract_key(sym, ex)
        period = self._period()
        rp = replay.Replay(
            df=self.df_sig, raw=self.df_raw, res=self.res, bh=self.bh,
            label=self._strategy_label or "策略", period=period,
            long_only=self.cfg.long_only, bars_per_year=self.cfg.bars_per_year,
        )
        return replay.summary(rp, head, PERIOD_LABEL.get(period, period))

    def _publish_result(self) -> None:
        """算完了就推一份到 Agent 页。算不出来时由 `_clear_chart` 推错误。"""
        text = self._result_text()
        if text:
            self._publish(text, False)

    def _publish(self, text: str, coalesce: bool) -> None:
        """往 Agent 页推一条输出。`_pub_guard` 期间只留最后一条。"""
        if self._pub_guard:
            self._pub_queue = (text, coalesce)
            return
        self.backtest_done.emit(text, coalesce)

    def _flush_publish(self) -> None:
        item, self._pub_queue = self._pub_queue, None
        if item is not None:
            self.backtest_done.emit(*item)

    # ---------------------------------------------------------- 生命周期
    def closeEvent(self, event) -> None:
        """关窗前先让更新线程收尾，避免线程还在写 CSV 就被强杀。

        🔴 这条路以前**每次关窗都崩一次**：`0xc0000005`，模块恒为
        `thosttraderapi_se-….dll`、偏移恒为 `0x25d9e0`（11/23 19:57 / 20:33 /
        21:09 / 21:39，11/24 9:29 / 16:27 共 6 次，没有一次在盘中）。真凶是
        `hub.close() → TraderClient.stop() → Release()`：`Release()` 停掉 CTP 的
        C++ 工作线程时，那条线程可能正踩在 Python 帧里。见 `ctp_client.APP_EXITING`。

        处置分两步：
        ① 从这里开始不再 `Release()`（只摘句柄）；
        ② 该收的都收完以后**硬退出**，跳过解释器 finalize —— 否则 C++ 工作线程
           会在 Python 正在销毁时回调进来，照样是访问违例。
        """
        self._closing = True
        try:
            from ttrade import crashlog

            crashlog.breadcrumb("closeEvent 开始")
        except Exception:      # noqa: BLE001 - 取证失败不能拦着关窗
            pass
        # 自检里**不许**改这两处全局状态：自检 `win.close()` 之后还要接着跑几十
        # 项检查，`APP_EXITING` 留成真会让后面的 CTP 检查全变成「不 Release」，
        # `logging.shutdown()` 会把自检自己的日志句柄一起关掉。
        if not _SELFTEST_MODE:
            try:
                from ttrade import ctp_client

                ctp_client.APP_EXITING = True
            except Exception:      # noqa: BLE001
                pass
        self.data_page.shutdown()
        self._cancel_factor_worker()
        self._cancel_cross_worker()
        self._cancel_multi_worker()
        # 组合页每条账户连接一个 QThread，窗口关掉时线程还在跑 wait_update
        # 会让解释器退出时崩在 TqApi 上。这里等它们真的停下来再放行。
        self.portfolio_page.shutdown()
        self.agent_page.shutdown()
        self.live.stop(wait=True)
        # 研究页那条行情连接同理：线程还卡在 wait_update 里，解释器退出会崩在 TqApi
        self.study_live.stop(wait=True)
        super().closeEvent(event)

        # 到这里该收的都收完了。剩下的是解释器自己的收尾，而那正是第二个
        # 崩溃点（C++ 线程在 Python 销毁期间回调）。直接 `os._exit`：不跑
        # atexit、不 GC、不析构任何 SWIG director。
        # 自检进程里**不许**硬退：`ttrade/selftest.py` 会 `win.close()` 之后
        # 接着跑几十项检查，硬退等于把自检拦腰砍断、还留下一个 exit=0 的假绿。
        if _SELFTEST_MODE:
            return
        try:
            import logging

            logging.shutdown()          # 日志落盘；os._exit 之后不会再有机会
        except Exception:      # noqa: BLE001
            pass
        try:
            from ttrade import crashlog

            crashlog.mark_clean_exit("关窗正常退出")
        except Exception:      # noqa: BLE001
            pass
        os._exit(0)


_INSTANCE_NAME = "ChanQuant-single-instance-7f3a"


def _claim_instance(app) -> bool:
    """单实例：已经有窗口在跑就把那个叫到前面，自己退出。

    两个进程连同一个天勤账户时，后连上的那个**拿不到资金和持仓** —— 服务端
    只把账户数据喂给其中一个，界面上就是「已连接，但六个资金卡片全是 —、
    三张表全空」，看着跟卡死一样。更糟的是前一个进程如果还停在组合页的调仓
    循环里，两个进程会互相把仓位改来改去（一个平、一个开，来回刷）。

    用 `QLocalServer` 而不是文件锁：进程被强杀时命名管道由系统回收，不会留下
    一个「上次没删掉的锁文件」把人挡在外面。
    """
    try:
        from PySide6.QtNetwork import QLocalServer, QLocalSocket
    except Exception:      # noqa: BLE001 - 没有 QtNetwork 就别拦，别耽误启动
        return True

    probe = QLocalSocket()
    probe.connectToServer(_INSTANCE_NAME)
    if probe.waitForConnected(300):
        probe.write(b"show")
        probe.flush()
        probe.waitForBytesWritten(300)
        probe.disconnectFromServer()
        return False

    QLocalServer.removeServer(_INSTANCE_NAME)
    server = QLocalServer(app)
    if not server.listen(_INSTANCE_NAME):
        return True        # 服务端起不来也不能拦人，宁可多开也不要打不开

    def _on_conn() -> None:
        conn = server.nextPendingConnection()
        if conn is not None:
            conn.disconnected.connect(conn.deleteLater)
        win = getattr(app, "_main_window", None)
        if win is not None:
            win.showNormal()
            win.raise_()
            win.activateWindow()

    server.newConnection.connect(_on_conn)
    app._instance_server = server      # 挂住，别被 GC 回收
    return True


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("ChanQuant")
    app.setApplicationDisplayName("ChanQuant 禅量 · 静定有界，以智助量化")
    icon = app_icon()
    if not icon.isNull():
        app.setWindowIcon(icon)
    setup_light_palette(app)
    app.setStyleSheet(STYLE_SHEET)

    if not _claim_instance(app):
        return 0

    win = MainWindow()
    app._main_window = win
    win.show()

    # 主线程卡顿取证（`CHANQUANT_LAGDBG=1` 才开，平时零成本）。
    # 2026-12-14 用户报「启动工作区卡顿」：靠猜没用，这里挂一个 20ms 的打卡定时器
    # 和一条看门狗线程，主线程 400ms 没打上卡就把当前调用栈拍进 logs/uitrace.log。
    # 必须放在 `show()` 之后：要在事件循环开始前把 timer 挂上，又得先有个窗口当父对象。
    try:
        from ttrade import uitrace

        uitrace.install(win)
    except Exception:  # noqa: BLE001 - 取证装不上不能拦着开窗
        pass

    # 上一轮是不是崩的（见 ttrade/crashlog.py）。以前这件事**只有用户自己知道**：
    # 界面被 0xc0000005 带走之后重开，一切看着正常，于是「昨晚跑了一夜」和
    # 「昨晚十点就死了」在界面上长得一模一样。这里把结论直接写进交易页日志，
    # 并指向 logs/heartbeat.log —— 里面有出事那一刻每个线程的栈。
    try:
        from ttrade import crashlog

        if crashlog.LAST_EXIT:
            win._on_live_log("⚠ " + crashlog.LAST_EXIT)
    except Exception:  # noqa: BLE001 - 取证提示失败不能拦着开窗
        pass

    if not win.store.symbols:
        if getattr(sys, "frozen", False):
            hint = (
                "安装包内未找到行情数据。\n\n"
                f"期望目录：\n    {DATA_DIR}\n\n"
                "请重新下载完整安装包，或把 data/ 与 data_futures/ 放到\n"
                f"{ASSET_ROOT} 下。"
            )
        else:
            hint = (
                f"未在 {DATA_DIR} 找到行情数据。\n\n"
                "请先在项目目录运行：\n    python download.py\n"
                "    python download_futures.py\n\n下载完成后再启动本程序。"
            )
        QMessageBox.information(win, "缺少数据", hint)
    return app.exec()


def _log_fatal(exc: BaseException) -> None:
    """pythonw / .app 启动时没有控制台，把致命错误写入日志便于排查。

    日志目录走 ttrade.paths.log_dir()，打包后落在用户目录
    （Windows: %LOCALAPPDATA%\\ChanQuant\\logs，macOS: ~/Library/Logs 同级）。
    """
    import datetime
    import traceback

    try:
        log_path = os.path.join(log_dir(), "error.log")
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(f"\n[{datetime.datetime.now():%Y-%m-%d %H:%M:%S}] 启动失败\n")
            fh.write("".join(traceback.format_exception(type(exc), exc, exc.__traceback__)))
    except Exception:
        pass


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except BaseException as exc:  # noqa: BLE001 - 兜底记录后继续抛出
        _log_fatal(exc)
        raise
