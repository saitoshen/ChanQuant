"""回测结果的展示层：K线与信号 / 绩效对比 / 因子分析 / 交易记录 / 阶段分析。

**一处实现，两处挂载**：

- 「策略研究」页 —— 边调参数边看，只有前三页（因子分析是调参的一部分）
- 「策略交易和组合」页 —— 看已保存的策略、看 Agent 跑的回测、看多策略组合报告

## 为什么要抽出来

这三页原来是 `MainWindow` 的方法，靠 `self.df_sig` / `self.canvas_k` 这一堆
属性串起来。要在另一个页面再显示一遍，只有两条路：复制一份（两份实现早晚
对不上，改了一处忘另一处），或者抽成一个独立的视图对象。这里选后者。

视图对象**不持有计算逻辑**：`show_result()` 收到的是已经算好的
`df / raw / res / bh`，它只负责画。谁算的（研究页的线程、组合页的同步计算）
它不关心。

## 为什么交易记录和阶段分析放在这里

它们是「这次回测到底发生了什么」的另一半：绩效页回答「赚了多少」，交易记录
回答「怎么赚的」（哪几笔、持了多久），阶段分析回答「什么时候赚的」（哪年哪月
在亏）。单策略和组合报告都要，所以做成两页，组合报告也直接复用。

## 组合报告为什么没有「基准」

单个策略能和「买入持有」比 —— 同一个标的、同一段时间，多空方向不同而已。
几个策略的组合是跨品种、跨周期的加权，没有天然的对照物，硬拉一个「等权买入
持有」只会误导。所以组合报告只给自己的资金曲线和统计。
"""

from __future__ import annotations

import logging
import csv
import os
import time
import traceback
from dataclasses import dataclass, field
from datetime import datetime

import numpy as np
import pandas as pd
from matplotlib.collections import LineCollection, PolyCollection
from matplotlib.colors import to_rgba
from matplotlib.dates import AutoDateLocator, DateFormatter
from matplotlib.figure import Figure
from matplotlib.ticker import FuncFormatter
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
from PySide6.QtCore import QEvent, QObject, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QScrollBar,
    QSizePolicy,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ttrade import cross as cross_engine
from ttrade import factor_metrics, factors, factors_macro, mlmodels, tqdata
from ttrade import factor_strategy as fstrat
from ttrade.backtest import drawdown_series, month_matrix, stage_table
from ttrade.replay import hold_text

# 配色：与 app.py / portfolio_page.py 同一套。不 import 那边 —— 那两个模块会
# import 本模块，反向引用就成了环。
C_BG = "#ffffff"
C_GRID = "#e5e7eb"
C_TEXT = "#1f2937"
C_MUTED = "#6b7280"
C_UP = "#d92b2b"      # 红涨
C_DOWN = "#0f9d58"    # 绿跌
C_STRAT = "#2563eb"
C_BH = "#94a3b8"
C_HOLD_BG = "#3b82f6"
C_SHORT_BG = "#ef4444"
C_LONG_SIG = "#7c3aed"    # 多头信号：紫
C_SHORT_SIG = "#f59e0b"   # 空头信号：琥珀
C_PROFIT = "#d92b2b"
C_LOSSLINE = "#0f9d58"
C_FACTOR = "#0891b2"
C_FACTOR_FILL = "#22d3ee"
C_IC = "#2563eb"
C_IC_NEG = "#dc2626"

#: 因子表第 0 行「◆ 总体组合」的伪键。
#: 它不是真因子 —— 没有 `factors.FACTORS` 条目、`factors.raw()` 也算不出来，
#: 双击它要画的是 `pack.score`（综合分数）。用一个不可能和真因子重名的串，
#: 免得哪天有因子正好叫 `__combo__`。
COMBO_KEY = "__combo__"

# K 线可视窗口（根）
K_WIN_DEFAULT = 180
K_WIN_MIN = 40
K_REDRAW_GAP = 0.15     # 滚动重绘的最小间隔（秒）

PERIOD_1D = "1d"
PERIOD_LABEL = dict(tqdata.PERIOD_LABEL, **{PERIOD_1D: "日线Tushare"})


def _aux_missing_tip(key: str, category: str, market: str = "") -> str:
    """「无数据」那一格的悬浮说明。按因子大类说清楚**缺的是哪种数据**。

    这几类都要额外数据，缺了整列 NaN，但缺的东西完全不同：展期/期权缺的是
    真实合约与期权链，基本面缺的是 EDB 覆盖（同一品种也可能只有仓单没利润），
    宏观缺的是数据源，A 股那几片在期货上根本没有对应表。一句通用文案会把人
    引到错的排查方向 —— 明明 EDB 有数据却显示「没有期权数据」时，最容易被
    当成 bug 反复查。
    """
    # 先看「市场对不对」：A 股的基本面因子也归在「基本面」大类下，但它们要
    # stock.duckdb 里的表，跟 EDB 一点关系都没有。不先分流就会指错方向。
    spec = factors.FACTORS.get(key)
    mk = tuple(getattr(spec, "markets", ()) or ())
    if mk and market and market not in mk:
        cn = {"cn_stock": "A 股", "us": "美股", "cn": "国内期货"}
        want = " / ".join(cn.get(m, m) for m in mk)
        have = cn.get(market, market)
        return f"这是 {want} 专属因子，当前是 {have} 标的，没有对应的数据表。"
    c = str(category or "")
    if c.startswith("展期"):
        return ("这个因子要真实合约的期限结构（近月 / 远月同时有报价）。\n"
                "先跑：python download_tq.py --aux --all")
    if c == "期权":
        return ("这个因子要期权链（隐含波动率、持仓、成交）。\n"
                "先跑：python download_tq.py --aux --all")
    if c == "基本面":
        return ("这个因子要 EDB 基本面数据（仓单 / 库存 / 现货价 / 交割量 / 利润），\n"
                "当前品种这一类没有覆盖 —— 不是数据没下，是源头就没有这条序列。\n"
                "看覆盖情况：「数据管理 → EDB」。")
    if c == "库存钢联":
        return ("这个因子要钢联（我的钢铁网）的库存序列，目前只导入了有色六品种\n"
                "（铜 / 铝 / 铅 / 锌 / 锡 / 镍），别的品种没有这条序列。\n"
                "导入方式：python tools/import_mysteel_inventory.py 你的文件.xlsx\n"
                "或「数据管理 → 宏观因子 → 手工录入」。")
    if c == "宏观":
        return ("这个宏观指标本地没有数据源（例如 LPR 的上游接口已下线）。\n"
                "不是没下载，是拿不到。")
    if c in ("资金流", "概念板块", "除权"):
        return "这是 A 股专属因子（要 stock.duckdb 的基本面 / 资金流 / 概念表），期货上没有。"
    return "这个因子在当前标的上算不出值（缺数据或样本不足）。"


def set_tab_visible(tabs, title: str, on: bool) -> None:
    """按标题显隐页签。Qt 的 `setTabVisible` 要下标，标题是两边唯一对得上的东西。"""
    if tabs is None:
        return
    for i in range(tabs.count()):
        if tabs.tabText(i) == title:
            tabs.setTabVisible(i, bool(on))
            return


def brief_note(text: str, limit: int = 120) -> str:
    """把一条说明压到 `limit` 字以内，完整原文由调用方挂 tooltip。

    因子勾得多的时候「已剔除 N 个在该标的上没有足够数据的因子：动量20日、
    反转5日、持仓量…」能写出几百字，因子分析页底部那条 `Hint` 会被挤成
    五六行，把四格图压小。界面上留「已剔除 12 个…：动量、反转、持仓量…」
    就够用 —— 想逐个核对，鼠标一悬停就是原文。

    截断点尽量落在顿号上：切在因子名中间（「动量2…」）比少给一个名字更难读。
    """
    s = str(text or "").strip()
    if len(s) <= limit:
        return s
    cut = s[:limit]
    j = cut.rfind("、")
    if j >= limit - 20:           # 顿号就在尾巴附近：切在它后面更整齐
        cut = cut[:j + 1]
    return cut.rstrip("，,、 ") + "…"


def _money_unit(market) -> tuple[str, str]:
    """(单位词, 金额前缀)。美股 `$`，国内（期货 / A 股）`元` / `¥`。

    绩效页原来一律写 `$`：国内期货账户上那行「总成本 $111,825」其实是一万一千
    块人民币 —— 符号错了比不写更糟，而且不会有任何地方报错。
    """
    if str(market or "").lower() == "us":
        return "$", "$"
    return "元", "¥"


def _lots_text(v: float) -> str:
    """手数的可读写法。

    `unit` 口径（股票 / 指数 / 旧结果）是份额，会出现 33.2323 这种小数；
    期货手数是整数。两种都要能读，所以按「是不是整数」分开写。
    """
    if v <= 0:
        return "—"
    return f"{v:,.0f}" if abs(v - round(v)) < 1e-6 else f"{v:,.2f}"


def _short_factor(key: str) -> str:
    """因子实例 id 的**中文可读名**，给 K 线光标那个透明框用。

    用户 2026-12-10：「因子名字目前用了系统里头的英文代码名字，改成显示因子对应的
    中文名字」。中文名在 `factors.FACTORS[键].label` 里本来就有（248 个全齐），
    不用另建一张表 —— 另建就等于多一份要维护的名单，早晚和策略对不上。

    周期必须留着：同一个 `mom_60` 在 5m 和 1w 上是两行不同的因子（配置里也是
    按实例分开勾选、分开反用的），省掉就分不清是哪一份。数据源后缀（`_tq`）砍掉，
    那是实现细节。

        `mom_60@1w_tq` → `动量 60 日@1w`
        `vol_20`       → `波动率 20`

    查不到中文名（自定义因子还没注册、键写错）就原样返回键 —— 宁可显示英文，
    也不能显示空白，那会让人以为这一行坏了。
    """
    s = str(key or "")
    head, sep, tail = s.partition("@")
    for suf in ("_tq", "_ts"):
        if tail.endswith(suf):
            tail = tail[: -len(suf)]
    base = head
    try:
        spec = factors.FACTORS.get(head)
        if spec is not None and getattr(spec, "label", ""):
            base = str(spec.label)
    except Exception:                    # noqa: BLE001 - 查不到就用原键
        base = head
    return f"{base}@{tail}" if (sep and tail) else base


def _all_positive(series) -> bool:
    """这条曲线能不能画在对数轴上（每个点都得 > 0）。

    缺值先剔掉再判：`NaN > 0` 是 False，直接把 `all()` 打成 False —— 净值序列
    中间夹一个 NaN（停牌、拼接断档）就会莫名其妙退回线性轴，而线本身还是画得
    出来的。空序列按「不行」处理，没有数据就别选对数。
    """
    v = pd.to_numeric(pd.Series(series), errors="coerce").dropna()
    return bool(len(v)) and bool((v > 0).all())


def cumulative_pnl(trades) -> list[float]:
    """逐笔的累计盈亏，**金额**，按行序累加。

    原来是「按笔复利」（每笔收益连乘）。改成累加是因为交易记录页的三列现在
    都是钱：收益、成本、累计盈亏。复利连乘在金额列里没有意义 —— 每笔的手数
    是按当时权益算的，赚到的钱本来就是一单一单加上去的，连乘等于假设每笔都
    把全部身家重新押一遍。

    持仓中那一笔的 `pnl` 是浮动的（按最后一根收盘估值），照算 —— 那一行的
    累计写的就是「现在平掉会是多少」。
    """
    total = 0.0
    out: list[float] = []
    for t in trades:
        total += float(getattr(t, "pnl", 0.0) or 0.0)
        out.append(total)
    return out


# ------------------------------------------------------------------ 图表基类


class _CanvasFrozen:
    """`MplCanvas.frozen()` 的实现体。支持嵌套：只有最外层退出时才补画。"""

    def __init__(self, canvas: "MplCanvas"):
        self.canvas = canvas

    def __enter__(self):
        self.canvas._frozen_depth += 1
        return self.canvas

    def __exit__(self, exc_type, exc, tb):
        cv = self.canvas
        cv._frozen_depth = max(0, cv._frozen_depth - 1)
        if cv._frozen_depth == 0:
            if exc_type is None:
                cv._flush_draw()
            else:
                # 重建中途出错：别补画半成品，交给下一次完整重建
                cv._dirty = False
        return False


class MplCanvas(FigureCanvasQTAgg):
    """matplotlib 画布。

    重建图元时必须用 `frozen()` 包住。原因是 `fig.clear()` 会把 axes 连同
    它下面的 collection 一起解绑，之后 `collection.get_figure()` 返回 None，
    而 `_CollectionWithSizes.draw()` 里要读 `get_figure(root=True).dpi`。
    只要重建期间插进来一次重绘（窗口缩放、切页签、控件显示/隐藏都会触发
    paintEvent，Qt 完全可以在我们两行代码之间塞一个），就会抛

        AttributeError: 'NoneType' object has no attribute 'dpi'

    所以不能靠「我们只在最后手动 draw() 一次」来保证顺序，得显式把重建期
    设成不可绘制，退出临界区再同步补画一帧。
    """

    def __init__(self, figsize=(10, 6), dpi=100):
        # 这两个标志要在 super().__init__ 之前就位：基类构造里可能触发绘制
        self._frozen_depth = 0
        self._dirty = False
        # 自己记一份事件连接清单。matplotlib 的 canvas.callbacks 并不是画布自己的
        # 注册表，而是 figure._canvas_callbacks 的属性代理：
        #     callbacks = property(lambda self: self.figure._canvas_callbacks)
        # 所以 fresh() 换掉 Figure 就等于换掉注册表，之前 mpl_connect 的连接会
        # 全部静默失效（滚轮缩放就这么消失过一次）。记下来，换完再挂一遍。
        self._conns: list[list] = []
        self.fig = Figure(figsize=figsize, dpi=dpi, facecolor=C_BG)
        super().__init__(self.fig)
        self.setStyleSheet("background: #ffffff;")
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.updateGeometry()

    def frozen(self) -> _CanvasFrozen:
        return _CanvasFrozen(self)

    def mpl_connect(self, s: str, func):
        cid = super().mpl_connect(s, func)
        self._conns.append([cid, s, func])
        return cid

    def mpl_disconnect(self, cid):
        super().mpl_disconnect(cid)
        self._conns = [c for c in self._conns if c[0] != cid]

    def _replay_conns(self) -> None:
        """把记下来的连接重新挂到当前 Figure 上，并刷新 cid。"""
        conns, self._conns = self._conns, []
        for _cid, s, func in conns:
            self.mpl_connect(s, func)

    def fresh(self) -> Figure:
        """换一张全新的 Figure 挂到本画布上，并返回它。

        重建图表时不要用 `fig.clear()`：清空之后 matplotlib 有概率留下
        「还挂在 fig.axes 上、但已经和 figure 解绑」的 collection
        （`get_figure()` 返回 None）。这种残骸肉眼看不见，要等到下一次绘制
        才在 `_CollectionWithSizes.draw` 里炸出来：

            AttributeError: 'NoneType' object has no attribute 'dpi'

        因为触发条件跟「清空」和「重绘」的先后顺序有关，偶发、难复现。
        整张图换掉最干净：新 Figure 里不可能有旧图元，这个失败模式直接消失。
        代价只是多构造一个 Figure 对象（几十微秒），比 K 线重建本身便宜得多。
        """
        old = self.fig
        fig = Figure(figsize=old.get_size_inches(), dpi=old.dpi, facecolor=C_BG)
        # matplotlib 3.11 的 Figure.set_canvas() 只写 figure.canvas，不会反过来
        # 写 canvas.figure，所以两边都要手动指过去。
        fig._original_dpi = getattr(old, "_original_dpi", old.dpi)
        fig.set_canvas(self)
        self.figure = fig
        self.fig = fig
        # 把旧 Figure 从画布上摘掉：否则它以后任何 stale 都会回调
        # canvas.draw_idle()，白白触发一帧重绘。
        old.canvas = None
        # 事件回调是挂在 Figure 上的（见 __init__ 里的说明），换完必须重挂，
        # 否则滚轮缩放、点击等交互会在第一次重建之后全部失灵。
        self._replay_conns()
        return fig

    def draw(self):
        if self._frozen_depth > 0:
            # 重建中：只记一笔，等 frozen() 退出时统一补画。
            # 顺手清掉 _draw_pending，否则 draw_idle() 会因为「已有待办」
            # 一直提前返回，重建完就再也不会重绘了。
            self._dirty = True
            self._draw_pending = False
            return
        self._dirty = False
        super().draw()

    def _flush_draw(self):
        self._dirty = False
        self._draw_pending = False
        super().draw()


class MetricCard(QFrame):
    def __init__(self, label: str, parent=None):
        super().__init__(parent)
        self.setObjectName("Card")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 7, 12, 7)
        lay.setSpacing(1)
        self.value_lbl = QLabel("—")
        self.value_lbl.setObjectName("MetricValue")
        self.name_lbl = QLabel(label)
        self.name_lbl.setObjectName("MetricLabel")
        lay.addWidget(self.value_lbl)
        lay.addWidget(self.name_lbl)

    def set_value(self, text: str, color: str = C_TEXT) -> None:
        self.value_lbl.setText(text)
        self.value_lbl.setStyleSheet(f"color: {color};")


# ------------------------------------------------------------------ 上下文


@dataclass
class ViewCtx:
    """画一张结果图需要的全部外部信息。

    这些值在「策略研究」页来自左边那排控件，在「组合」页来自保存的
    `StrategyConfig` —— 视图本身不该知道它们从哪来。
    """

    symbol: str = ""
    name: str = ""
    exchange: str = ""
    period: str = PERIOD_1D
    market: str = "cn"
    label: str = ""
    legend: str = ""                   # K 线页顶部的图例说明，随市场不同
    price_note: str = "价格"
    range_years: float | None = None   # None = 全部历史
    bt_start: str = ""                 # 自定义起点 `YYYY-MM-DD`，空 = 不设
    bt_end: str = ""                   # 自定义终点 `YYYY-MM-DD`，空 = 到最新
    rule_key: str = ""                 # 决定画哪几条指标线
    overlay: bool = True               # 画不画策略指标线
    long_only: bool = False
    bars_per_year: float = 252.0
    factor_cfg: object | None = None   # fstrat.FactorConfig
    filter_active: bool = False
    selected_keys: list = field(default_factory=list)
    # 绩效页那个下拉框叫什么：多品种组合是「品种」，多策略组合是「策略」。
    # 两者都走 `Result.legs`，只是叫法不同 —— 组合报告里写死「品种」的话，
    # 下拉框里列的全是策略名，用户会以为点错了东西
    leg_noun: str = "品种"
    outcome: object | None = None      # fstrat.FactorOutcome
    # 截面策略的上下文：(frames, CrossConfig, 分数面板)。「截面因子分析」要按
    # 品种池重算一遍因子的横截面 IC，光有结果曲线画不出来
    cross: object | None = None
    # 多品种逐条的含 signal 行情，给组合视图的「K线与信号」页按品种切着看
    leg_frames: dict = field(default_factory=dict)


# 交易所中文名。放在这里而不是从 app 引，避免环依赖
EXCHANGE_CN = {
    "SHFE": "上期所",
    "DCE": "大商所",
    "CZCE": "郑商所",
    "CFFEX": "中金所",
    "INE": "能源中心",
    "GFEX": "广期所",
}


# ------------------------------------------------------------------ 视图


def _set_last_quad(coll, x0: float, y0: float, x1: float, y1: float) -> None:
    """把集合里**最后一根**的矩形顶点原地改掉（形状按原样，闭合路径补末点）。

    模块级函数而不是方法：自检/探针常常拿一个精简替身调 `_k_blit_last`，
    用 `self._set_last_quad` 会 AttributeError，blit 就悄悄回落了。
    """
    paths = coll.get_paths()
    if not paths:
        return
    pth = paths[-1]
    n_v = len(pth.vertices)
    quad = np.array([[x0, y0], [x0, y1], [x1, y1], [x1, y0]], dtype=float)
    if n_v == 5:                           # 闭合路径：末点复制首点
        quad = np.vstack([quad, quad[0]])
    elif n_v != 4:
        raise ValueError(f"预期 4/5 个顶点，实际 {n_v}")
    pth.vertices = quad                    # 形状一致 ⇒ codes 仍然合法
    coll.stale = True


def _csv_cell(text):
    """表格里的一格 → CSV 里的一格。**数字列写成真数字**。

    界面上金额带千分位（`+1,234`），直接写进 CSV 会被 Excel 当成文本，
    求和 / 排序全废。这里去掉逗号转成 int/float；`—`（空值）写空串。
    纯文本列（备注、方向、日期）原样返回。
    """
    s = str(text if text is not None else "").strip()
    if not s:
        return ""
    t = s.replace(",", "")
    if t in ("—", "-", "–", "nan", "NaN", "None"):
        return ""
    try:
        if t.lstrip("+-").replace(".", "", 1).isdigit():
            return float(t) if "." in t else int(t)
    except ValueError:
        pass
    return s


def _ic_decay_series(series, df, cfg,
                     horizons=(1, 2, 3, 5, 10, 20, 60)) -> pd.Series:
    """给定**现成的序列**（综合分数 / `pack.fmat` 的某列）算 IC 衰减。

    `factor_metrics.ic_decay()` 只收因子**键**、自己拿 `factors.raw()` 重算，
    对「◆ 总体组合」（综合分数，根本没有对应因子）和实例列（`mom_60@1w`）
    都用不了。这里按**同一口径**实现：单点 spearman（全样本，非滚动）。
    """
    vals = {}
    for h in horizons:
        try:
            vals[h] = factor_metrics.spearman(
                series, factor_metrics.forward_return(df, h))
        except Exception:                        # noqa: BLE001
            vals[h] = float("nan")
    return pd.Series(vals, name="ic").rename_axis("horizon")


class ResultView(QObject):
    """回测结果视图。宿主只负责「给数据」和「放页面」。

    `kind="single"` 给五页（含因子分析、含基准对比）；`kind="portfolio"` 给
    绩效 / K线与信号 / 交易记录 / 阶段分析 —— 没有基准也没有因子分析（组合
    是跨品种加权的，没有单一对照物），但**逐品种的 K 线与信号要有**：
    2026-11-25 用户「多品种回测结果页面除了绩效和交易记录，也需要一个
    K线与信号页面，显示单独各个品种的 k 线和信号情况」。
    """

    status = Signal(str)      # 一行状态，宿主决定放哪（研究页放在输入框上方）

    def __init__(self, kind: str = "single", parent=None) -> None:
        super().__init__(parent)
        self.kind = kind
        self.df = None            # 含 signal 的等长表
        self.raw = None           # 原始行情
        self.res = None
        self.bh = None
        self.ctx = ViewCtx()
        self.trades: list = []    # [(策略名, Trade)]，组合报告里带名字
        self.market = "cn"
        self.period = PERIOD_1D
        self.label = ""
        self.range_years = None
        self.bt_start = ""
        self.bt_end = ""
        self.rule_key = ""
        self.overlay = True
        self.long_only = False
        self.factor_cfg = None
        self.filter_active = False
        self.selected_keys: list = []
        self.outcome = None
        # 组合视图逐品种的含 signal 行情（`ViewCtx.leg_frames` 递进来）
        self._leg_frames: dict = {}
        # 只画 K 线（具体合约 / 期权合约）。标题里不能再写「当前状态：空仓」——
        # 那是策略的仓位，这里根本没有策略，写上去像「策略空仓了」
        self.bars_only = False

        self._pages: list[tuple[str, QWidget]] = []
        self._built = False
        # 绩效 / 交易记录 / 阶段分析三页共用同一个「看哪一条腿」的选择。
        # 三个下拉框都登记在这里，任何一处切换都会把另外两处同步过去 ——
        # 否则在绩效页选了「AG_SHFE」，翻到交易记录又变回全部，得再选一次
        self._leg_combos: list[QComboBox] = []
        self._leg_labels: list[QLabel] = []
        self._leg_noun = "品种"
        self._report: pd.DataFrame | None = None
        self._report_key = ""
        # 截面因子分析的缓存：算一遍要遍历所有因子 × 所有品种，切页签不该重算
        self._cf_rep = None
        self._cf_key = ""
        # K 线窗口状态
        self._k_view = None
        self._k_total = 0
        self._k_win = K_WIN_DEFAULT
        self._k_start = 0
        # 间隔自检的结论（正常是空串）。见 `_frame_spacing()`
        self._k_spacing = ""
        self._k_last_draw = 0.0
        self._k_pending = False
        # 资金曲线的纵轴：默认线性。对数留给需要看等比例涨跌的曲线
        # （复权后的净值、跨一两个数量级的组合），等权组合用对数会把
        # 大部分时间的横向波动压平，反而不直观
        self._yscale_log = False
        # 藏着的时候收到的重画请求：画布 -> (画法, 参数)，露面时补一帧
        self._pending_draw: dict = {}
        # 十字光标：双击开/关，鼠标扫到哪根读哪根
        self._k_cross = False
        self._k_hover = -1
        # 信息框停靠侧：左侧是默认（最新 K 线在右边，框别挡它）
        self._k_tip_side = "left"
        self._k_axes: list = []
        self._k_cross_v: list = []
        self._k_cross_h = None
        self._k_tip = None
        self._k_bars = None
        self._k_notes: dict = {}
        # 窗口内的因子分（和 `_k_bars` 等长），十字光标的信息框要读它。
        # 因子模式下才有值；截面 / 只画 K 线时为 None
        self._k_score: np.ndarray | None = None
        self._k_redraw_timer = QTimer(self)
        self._k_redraw_timer.setSingleShot(True)
        self._k_redraw_timer.timeout.connect(self._flush_kline_redraw)

    # ---------------------------------------------------------- 页面

    def pages(self) -> list[tuple[str, QWidget]]:
        """(标题, 控件) 列表。第一次调用时构建，之后复用。"""
        if not self._built:
            self._pages = self._build_pages()
            self._built = True
        return self._pages

    def _build_pages(self) -> list[tuple[str, QWidget]]:
        out = []
        out.append(("K线与信号", self._build_chart_page()))
        out.append(("绩效对比" if self.kind == "single" else "绩效", self._build_perf_page()))
        if self.kind == "single":
            out.append(("因子分析", self._build_factor_page()))
        else:
            # 组合视图默认给「多品种等权」用，那一页没意义（宿主会把它藏起来）；
            # 截面策略跑完才露出来
            out.append(("截面因子分析", self._build_cross_factor_page()))
        out.append(("交易记录", self._build_trades_page()))
        out.append(("阶段分析", self._build_stages_page()))
        return out

    # ---- K 线与信号

    def add_chart_action(self, w: QWidget) -> None:
        """往「K线与信号」页标题行右侧挂一个控件（研究页的「启动实时」）。

        必须先调过 `pages()`：那一步才把这一页建出来，`chart_actions` 才有地方挂。
        主窗口建完 `ResultView` 就立刻 `pages()` 铺页签，顺序上是安全的。
        """
        self.chart_actions.addWidget(w)

    def _build_chart_page(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(8, 8, 8, 8)
        lay.setSpacing(6)

        self.lbl_chart_title = QLabel("")
        self.lbl_chart_title.setStyleSheet(
            "font-size: 11px; color: #6b7280; padding-left: 4px;"
        )
        # 标题行右侧留给宿主挂按钮：「策略研究」页的「启动实时」就放这儿。
        # 挂在 K 线与信号页而不是侧边栏，是因为它只影响这张图。
        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        head.setSpacing(6)
        head.addWidget(self.lbl_chart_title, 1)
        self.chart_actions = QHBoxLayout()
        self.chart_actions.setContentsMargins(0, 0, 0, 0)
        self.chart_actions.setSpacing(6)
        if self.kind != "single":
            # 组合没有「某一条策略的 K 线」，但可以按品种一张张看：每个品种
            # 各自跑一遍回测、各自有 signal，逐品种看才知道是普涨还是一条腿
            # 在扛（2026-11-25 需求）
            lab = QLabel("品种")
            lab.setStyleSheet("font-size: 11px; color: #6b7280;")
            self.chart_actions.addWidget(lab)
            self.cb_chart_sym = QComboBox()
            self.cb_chart_sym.setMinimumWidth(180)
            self.cb_chart_sym.currentIndexChanged.connect(
                self._on_chart_sym_changed)
            self.chart_actions.addWidget(self.cb_chart_sym)
        head.addLayout(self.chart_actions)
        lay.addLayout(head)

        # 图例文字：三角、底色的含义随市场不同（期货有做空、美股只有做多），
        # 所以由宿主通过 ViewCtx.legend 递进来，这里不写死。
        self.lbl_legend = QLabel("")
        self.lbl_legend.setObjectName("Hint")
        self.lbl_legend.setStyleSheet("padding-left: 4px;")
        self.lbl_legend.setWordWrap(True)
        lay.addWidget(self.lbl_legend)

        # 指标卡片条（横向，放在图表上方）
        cards = QHBoxLayout()
        cards.setSpacing(8)
        self.card_cagr = MetricCard("策略年化")
        self.card_dd = MetricCard("最大回撤")
        self.card_sharpe = MetricCard("夏普比率")
        self.card_excess = MetricCard("vs 持有超额")
        for c in (self.card_cagr, self.card_dd, self.card_sharpe, self.card_excess):
            cards.addWidget(c)
        lay.addLayout(cards)

        self.canvas_k = MplCanvas(figsize=(10, 7), dpi=100)
        lay.addWidget(self.canvas_k, 1)
        # 画布重新露面时补画不可见期间攒下的那一帧，见 `_render_kline`
        self.canvas_k.installEventFilter(self)

        # 横向滚动条：在**不缩放**的前提下平移可视窗口。区间选「全部 20 年」时
        # 5000 根挤在一屏根本没法看，有了它就能保持当前根数左右拖着看历史。
        self.sb_kline = QScrollBar(Qt.Horizontal)
        self.sb_kline.setFixedHeight(15)
        self.sb_kline.setVisible(False)
        self.sb_kline.valueChanged.connect(self._on_kline_scroll)
        lay.addWidget(self.sb_kline)

        # 滚轮缩放：以鼠标位置为锚点增减窗口根数，和滚动条配合使用
        self.canvas_k.mpl_connect("scroll_event", self._on_kline_wheel)
        # 双击开十字光标，移动时跟着走。看盘软件里这是最顺手的查价方式：
        # 不用点住、不用选中，鼠标扫到哪根就读哪根
        self.canvas_k.mpl_connect("button_press_event", self._on_kline_click)
        self.canvas_k.mpl_connect("motion_notify_event", self._on_kline_move)
        self.canvas_k.mpl_connect("axes_leave_event", self._on_kline_leave)
        return w

    # ---- 绩效

    def _build_perf_page(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(8, 8, 8, 8)

        # 页首横条：左边「看哪一条腿」，右边「纵轴怎么画」。两个都只换这张图，
        # 所以摆在一起，不占表格的地儿
        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 2)
        self.cb_leg = None
        self.lbl_leg = None
        if self.kind != "single":
            # 多品种才有「切到某个品种」这回事。放在页首而不是表格顶上：换的
            # 不只是右边那张指标表，左边的资金曲线和回撤也跟着换
            lab = QLabel("品种")
            lab.setStyleSheet("font-size: 11px; color: #6b7280;")
            self.lbl_leg = lab
            top.addWidget(lab)
            self.cb_leg = QComboBox()
            self.cb_leg.setMinimumWidth(200)
            self.cb_leg.addItem("全部组合（各品种合计）", "")
            self.cb_leg.currentIndexChanged.connect(self._on_leg_changed)
            top.addWidget(self.cb_leg)
            # 交易记录 / 阶段分析两页也各有一个（见 `_leg_selector`），三处同步
            self._leg_combos = [self.cb_leg]
        top.addStretch(1)
        # 纵轴口径：默认线性。等权组合的净值就在 1 附近走，线性才能看出
        # 「这一段跌了多少」；对数轴把 0.9~1.1 这一段拉平、把后面的暴涨拉开，
        # 看着像根本没波动。需要看等比例涨跌（复权净值、跨数量级的曲线）再切对数
        ylab = QLabel("纵轴")
        ylab.setStyleSheet("font-size: 11px; color: #6b7280;")
        top.addWidget(ylab)
        self.cb_yscale = QComboBox()
        self.cb_yscale.setMinimumWidth(150)
        self.cb_yscale.addItem("线性", 0)
        self.cb_yscale.addItem("对数", 1)
        self.cb_yscale.setCurrentIndex(0 if not self._yscale_log else 1)
        self.cb_yscale.setToolTip(
            "线性：净值差多少就画多少，回调看得最清楚（默认）\n"
            "对数：等比例的涨跌画成等距，适合复权净值 / 跨数量级的曲线")
        self.cb_yscale.currentIndexChanged.connect(self._on_yscale_changed)
        top.addWidget(self.cb_yscale)
        lay.addLayout(top)

        splitter = QSplitter(Qt.Horizontal)
        splitter.setChildrenCollapsible(False)

        self.canvas_p = MplCanvas(figsize=(7, 6), dpi=100)
        self.canvas_p.installEventFilter(self)
        splitter.addWidget(self.canvas_p)

        right = QWidget()
        rl = QVBoxLayout(right)
        rl.setContentsMargins(8, 0, 0, 0)
        rl.setSpacing(6)
        self.lbl_perf_cap = QLabel("绩效指标对比" if self.kind == "single" else "组合绩效指标")
        self.lbl_perf_cap.setStyleSheet("font-size: 13px; font-weight: 600; color: #0f172a;")
        rl.addWidget(self.lbl_perf_cap)

        self.table = QTableWidget(0, 3 if self.kind == "single" else 2)
        self.table.setHorizontalHeaderLabels(
            ["指标", "趋势策略", "买入持有"] if self.kind == "single" else ["指标", "组合"]
        )
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionMode(QAbstractItemView.NoSelection)
        self.table.setShowGrid(False)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        for i in range(1, self.table.columnCount()):
            self.table.horizontalHeader().setSectionResizeMode(i, QHeaderView.ResizeToContents)
        rl.addWidget(self.table, 1)
        right.setMinimumWidth(360)
        right.setMaximumWidth(470)
        splitter.addWidget(right)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 0)
        splitter.setSizes([700, 400])

        lay.addWidget(splitter)
        return w

    def _sync_leg_combo(self, res, noun: str = "品种") -> None:
        """按结果重建**所有**「看哪一条腿」下拉框。换策略时上一个策略的名字不能
        留着 —— 点进去会读到另一份数据的腿。

        `noun` 是这个下拉框叫什么：多品种组合叫「品种」，多策略组合叫「策略」。
        键都来自 `Result.legs`，只是叫法不同。

        绩效 / 交易记录 / 阶段分析三页各有一个下拉框，这里一次全刷。以前只刷
        绩效页那个，另外两页永远只有「全部」一项，等于那两页看不了单品种。
        """
        combos = [c for c in (getattr(self, "_leg_combos", None) or []) if c is not None]
        if not combos:
            return
        self._leg_noun = noun or "品种"
        lab = getattr(self, "lbl_leg", None)
        if lab is not None:
            lab.setText(self._leg_noun)
        for l in (getattr(self, "_leg_labels", None) or []):
            l.setText(self._leg_noun)
        total = ("全部组合（各品种合计）" if self._leg_noun == "品种"
                 else "全部策略（合计）")
        legs = sorted((getattr(res, "legs", None) or {}).keys()) if res is not None else []
        for cb in combos:
            cb.blockSignals(True)
            cb.clear()
            cb.addItem(total, "")
            for sym in legs:
                cb.addItem(sym, sym)
            cb.setCurrentIndex(0)
            cb.blockSignals(False)
            # 没有逐项数据（老的保存结果）时置灰，别给个点不动的空框
            cb.setEnabled(bool(legs))
        # 口径说明：交易记录 / 阶段分析上的那个下拉框没有「品种」这两个字，
        # 悬停得说清它切的是什么（单品种回测没这个框，所以只在有腿时挂）
        for cb in combos[1:]:
            cb.setToolTip(
                f"切到某一个{self._leg_noun}，只看它自己的交易 / 阶段收益；"
                "和绩效页那个下拉框是同一个选择")

    def _sync_chart_sym(self, res) -> None:
        """组合视图的「K线与信号」页按品种填下拉框。

        优先用 `ViewCtx.leg_frames` 里真有 K 线的品种 —— 只有净值没有行情时
        下拉框填了也画不出东西，宿主会把整个页签藏起来。
        """
        cb = getattr(self, "cb_chart_sym", None)
        if cb is None:
            return
        keys = sorted(self._leg_frames or {}) or sorted(
            (getattr(res, "legs", None) or {}).keys())
        cb.blockSignals(True)
        cb.clear()
        for k in keys:
            cb.addItem(str(k), str(k))
        cb.setEnabled(bool(keys))
        cb.blockSignals(False)

    def _hide_chart_if_no_frames(self) -> None:
        """组合视图没拿到逐品种行情时把「K线与信号」页收起来。

        研究页 / 多策略组合报告也会建 portfolio 视图，它们只有合成净值、没有
        逐品种 K 线；留一页空白图会让人以为数据坏了。宿主若自己调过
        `set_tab_visible`，这里只是再按数据判一次，两边口径一致。
        """
        page = next((w for name, w in getattr(self, "_pages", [])
                     if name == "K线与信号"), None)
        tabs = page.parentWidget() if page is not None else None
        while tabs is not None and not hasattr(tabs, "setTabVisible"):
            tabs = tabs.parentWidget()
        if tabs is not None:
            set_tab_visible(tabs, "K线与信号", bool(self._leg_frames))

    def _on_chart_sym_changed(self, _i: int = 0) -> None:
        """换品种：只重画 K 线，并让绩效 / 交易 / 阶段三页切到同一个品种。"""
        cb = getattr(self, "cb_chart_sym", None)
        key = str(cb.currentData() or "") if cb is not None else ""
        df = (self._leg_frames or {}).get(key)
        if df is None or not len(df):
            return
        self.df = df
        self._safe_draw("K线绘制", self._draw_kline)
        for other in (getattr(self, "_leg_combos", None) or []):
            if other is cb:
                continue
            j = other.findData(key)
            if j >= 0 and str(other.currentData() or "") != key:
                other.blockSignals(True)
                other.setCurrentIndex(j)
                other.blockSignals(False)

    def update_leg_kline(self, sym: str, df) -> None:
        """实时刷新**某一个品种**的 K 线（组合视图 5 秒一趟，只重画那一块）。"""
        if df is None or not len(df):
            return
        sym = str(sym or "")
        self._leg_frames[sym] = df
        cb = getattr(self, "cb_chart_sym", None)
        if cb is None:
            return self.update_kline(df)
        if cb.findData(sym) < 0:
            cb.blockSignals(True)
            cb.addItem(sym, sym)
            cb.blockSignals(False)
        if str(cb.currentData() or "") == sym:
            self.df = df
            self._safe_draw("K线绘制", self._draw_kline, keep_window=True)

    def update_leg_trades(self, fresh: dict) -> None:
        """多品种 / 截面补到最新之后，把**逐腿的交易记录**换掉再重画。

        `update_leg_kline` 只换 K 线 —— 补了历史、重算了信号，交易记录表却还是
        打开那一刻那份，两边对不上（用户 2026-12-07：「交易记录和 K 线没有补
        历史数据到最新」）。这里按品种把新交易并进去：给了新数据的那几条腿用
        新的，没给的保持原样，组合那块「全部」也跟着重建。

        绩效页不在这里动：组合净值是 N 条腿加权的结果，逐腿换掉之后要重跑
        `combine` 才算得准，那是主线程几百毫秒的事，不在 5 秒一轮里做。
        """
        if not fresh or self.kind == "single":
            return
        keep, keys = [], set(fresh)
        for name, tr in (self.trades or []):
            # 腿名：多品种 / 截面是品种键。逐笔自己的 `Trade.symbol` 由回测端
            # 盖上（和键同源），键对不上就说明这一腿要给新数据顶掉
            sym = str(getattr(tr, "symbol", "") or "")
            if str(name) in keys or (sym and sym in keys):
                continue
            keep.append((name, tr))
        for key, rp in fresh.items():
            res = getattr(rp, "res", None)
            if res is None:
                continue
            keep.extend((str(t.symbol or key), t) for t in res.trades)
        self.trades = keep
        self._safe_draw("交易记录", self._refresh_trades)

    def _leg_key(self) -> str:
        """三页共用的「选中的那条腿」。空字符串 = 全部合计。"""
        cb = getattr(self, "cb_leg", None)
        return str(cb.currentData() or "") if cb is not None else ""

    def _leg_selector(self, lay, noun: str = "") -> None:
        """页首那条「看哪一条腿」的选择器（交易记录 / 阶段分析用）。

        绩效页自己建那个（要和纵轴并排），所以不调这里。单品种回测没有腿，
        一个框都不建 —— 建了也只有「全部」一项，纯占地方。
        """
        if self.kind == "single":
            return
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 2)
        lab = QLabel(noun or self._leg_noun or "品种")
        lab.setStyleSheet("font-size: 11px; color: #6b7280;")
        cb = QComboBox()
        cb.setMinimumWidth(200)
        cb.addItem("全部", "")
        cb.currentIndexChanged.connect(self._on_leg_changed)
        row.addWidget(lab)
        row.addWidget(cb)
        row.addStretch(1)
        lay.addLayout(row)
        self._leg_labels.append(lab)
        self._leg_combos.append(cb)

    def _perf_res(self):
        """绩效页当前该显示哪一份结果：全部组合，还是下拉框里选中的那个品种。"""
        cb = getattr(self, "cb_leg", None)
        if cb is None or self.res is None:
            return self.res
        key = cb.currentData() or ""
        if not key:
            return self.res
        return (getattr(self.res, "legs", None) or {}).get(key, self.res)

    def _perf_name(self, res) -> str:
        """图例 / 表头上的名字：选中的品种就读品种名，否则读结果自己的标签。"""
        cb = getattr(self, "cb_leg", None)
        if cb is not None and cb.currentData():
            return cb.currentText()
        return res.label

    def _leg_picked(self) -> bool:
        """下拉框是不是切到了某一条腿（而不是「全部组合」）。"""
        cb = getattr(self, "cb_leg", None)
        return bool(cb is not None and cb.currentData())

    def _on_leg_changed(self, _i: int = 0) -> None:
        """切「看哪一条腿」。三页一起刷新。

        绩效页的曲线、交易记录、阶段收益都是按腿出的 —— 只刷绩效页的话，
        在绩效页切到「AG_SHFE」，翻到交易记录还是 27 个品种混在一起。
        """
        src = self.sender()
        if isinstance(src, QComboBox):
            key = str(src.currentData() or "")
            for cb in (getattr(self, "_leg_combos", None) or []):
                if cb is src:
                    continue
                j = cb.findData(key)
                if j >= 0:
                    cb.blockSignals(True)
                    cb.setCurrentIndex(j)
                    cb.blockSignals(False)
        self._safe_draw("交易表", self._update_table)
        self._safe_draw("绩效图", self._draw_perf)
        self._safe_draw("交易记录", self._refresh_trades)
        self._safe_draw("阶段分析", self._refresh_stages)

    def _on_yscale_changed(self, _i: int = 0) -> None:
        """切纵轴口径。只重画左边那张图，指标表不受影响。"""
        cb = getattr(self, "cb_yscale", None)
        self._yscale_log = bool(cb is not None and cb.currentData() == 1)
        self._safe_draw("绩效图", self._draw_perf)

    def _set_log_available(self, ok: bool) -> None:
        """当前这条曲线画不成对数时，把「对数」那一项置灰。

        只把轴悄悄退回线性、下拉框还写着「对数」，用户会以为点了没生效。
        置灰 + tooltip 才是明说「这段数据不支持」，和图上那行小字一起看。
        """
        cb = getattr(self, "cb_yscale", None)
        if cb is None:
            return
        item = cb.model().item(1)
        if item is None:
            return
        item.setEnabled(bool(ok))
        item.setToolTip("" if ok else "净值里出现过 ≤ 0 的点，对数轴画不出来")

    # ---- 因子分析

    def _build_factor_page(self) -> QWidget:
        """左边全因子 IC/IR 一览，右边四格图。

        表格里列出**所有**因子（不只是选中的），方便横向比较；选中的几行加粗，
        一眼能看出「我用的这几个因子在池子里算什么水平」。
        """
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(8, 8, 8, 8)
        lay.setSpacing(6)

        splitter = QSplitter(Qt.Horizontal)
        splitter.setChildrenCollapsible(False)

        left = QWidget()
        ll = QVBoxLayout(left)
        ll.setContentsMargins(0, 0, 8, 0)
        ll.setSpacing(6)
        cap = QLabel("因子 IC / ICIR 一览")
        cap.setStyleSheet("font-size: 13px; font-weight: 600; color: #0f172a;")
        ll.addWidget(cap)
        self.lbl_frep = QLabel("")
        self.lbl_frep.setObjectName("Hint")
        self.lbl_frep.setWordWrap(True)
        ll.addWidget(self.lbl_frep)

        self.tbl_factor = QTableWidget(0, 7)
        self.tbl_factor.setHorizontalHeaderLabels(
            ["因子", "IC", "ICIR", "IC>0", "t(NW)", "单调", "换手"]
        )
        self.tbl_factor.verticalHeader().setVisible(False)
        self.tbl_factor.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tbl_factor.setSelectionMode(QAbstractItemView.NoSelection)
        self.tbl_factor.setShowGrid(False)
        self.tbl_factor.setSortingEnabled(False)
        hh = self.tbl_factor.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.Stretch)
        for i in range(1, 7):
            hh.setSectionResizeMode(i, QHeaderView.ResizeToContents)
        # 因子名最长能到「时段 · 非活跃时段反转 13:30-14:00」，而右边六列
        # （IC / ICIR / IC>0 / t / 单调 / 换手）默认各占 60 来像素，430px 的面板
        # 留给名字不到 40px —— 一眼全是「时段 · 非活…」。面板本身加宽到 620
        # （见下面 `setSizes`），名字列才能完整露出来；真遇到更长的，悬停看全名
        ll.addWidget(self.tbl_factor, 1)
        # 双击某一行 ⇒ 右边四格图换成**那个因子**的（滚动 IC / IC 衰减 / 分位收益
        # + 它自己的分数序列）。「◆ 总体组合」那行画综合分数。
        # 这一页没有历史净值 / 交易记录可看 —— 那是「绩效对比」「交易记录」两页的事，
        # 这里只回答「这个（组）因子本身怎么样」。
        self.tbl_factor.cellDoubleClicked.connect(self._on_factor_dbl)
        splitter.addWidget(left)

        self.canvas_f = MplCanvas(figsize=(8, 7), dpi=100)
        self.canvas_f.installEventFilter(self)
        splitter.addWidget(self.canvas_f)

        # 🆕 「因子行情对照」（2026-12-14 用户）：和四格图**并列**的第三块，
        # 从上到下三格、共用一条时间轴 ——
        #   ① 品种行情（收盘价）② 因子 raw ③ 因子标准化后
        # 为什么单独一块而不是塞进四格图：四格图回答「这个因子有没有用」
        # （IC / 衰减 / 分位 / 重要度），这三格回答「它到底长什么样、跟价格
        # 对不对得上」。塞一起会把 2×2 挤成 2×3，每格都看不清。
        right2 = QWidget()
        r2 = QVBoxLayout(right2)
        r2.setContentsMargins(8, 0, 0, 0)
        r2.setSpacing(4)
        cap2 = QLabel("因子行情对照")
        cap2.setStyleSheet("font-size: 13px; font-weight: 600; color: #0f172a;")
        cap2.setToolTip(
            "从上到下：品种行情（收盘）→ 因子 raw → 因子标准化后。\n"
            "三格共用时间轴，可以直接看「因子在价格拐点前后怎么走」。\n"
            "双击左边任意因子行，这一块和四格图一起换成那个因子。\n\n"
            "缩放：滚轮对着哪里滚就以哪里为中心放大/缩小；也可以用下面\n"
            "的「−」「+」。横向滚动条拖到哪看哪，「全览」回到整段。")
        r2.addWidget(cap2)
        self.canvas_fcmp = MplCanvas(figsize=(4.6, 7), dpi=100)
        self.canvas_fcmp.installEventFilter(self)
        r2.addWidget(self.canvas_fcmp, 1)

        # ---- 缩放 + 横向滚动（2026-12-14 用户要求） ----
        # 为什么不做成 matplotlib 自带的导航条：那一套按钮是英文图标、
        # 一按就改成「拖拽平移」模式，用户在 K 线页用惯了滚轮缩放，这里
        # 再学一套只会打架。而且导航条会再吃掉一块高度 —— 这一块本来就只有
        # 一张 4.6×7 英寸的画布。
        self._fcmp_win = 0          # 0 = 全览；>0 = 可见根数
        self._fcmp_pos = 0          # 可见段起点（根号）
        self._fcmp_n = -1           # 上一帧的总根数，用来判断「是不是换了品种」
        self._fcmp_data = None
        bar = QWidget()
        hb = QHBoxLayout(bar)
        hb.setContentsMargins(0, 0, 0, 0)
        hb.setSpacing(4)
        # 「−」比「-」好认：全局按钮字号下连字符会被挤成一小横。
        # 🔴 但**必须**把内边距改小：全局 `QPushButton` 是 `padding:7px 14px`
        # （左右各 14px），固定 26px 宽的话内容区是负的 —— 实测渲染成**两个
        # 空白框**，一个符号都看不见。同理高度也钉死，不然这两个（padding 0）
        # 会比「全览」矮一截，一行里歪着。
        _zcss = ("QPushButton{padding:0; font-size:14px; min-width:0;}"
                 "QPushButton:disabled{background:#f8fafc; color:#cbd5e1;"
                 " border:1px solid #e2e8f0;}")
        self.btn_fcmp_out = QPushButton("−")
        self.btn_fcmp_out.setObjectName("Ghost")
        self.btn_fcmp_out.setStyleSheet(_zcss)
        self.btn_fcmp_out.setFixedSize(26, 24)
        self.btn_fcmp_out.setToolTip("缩小（看更长的一段）")
        self.btn_fcmp_out.clicked.connect(lambda: self._fcmp_zoom(1.6))
        self.btn_fcmp_in = QPushButton("+")
        self.btn_fcmp_in.setObjectName("Ghost")
        self.btn_fcmp_in.setStyleSheet(_zcss)
        self.btn_fcmp_in.setFixedSize(26, 24)
        self.btn_fcmp_in.setToolTip("放大（看更短的一段，最小 40 根）")
        self.btn_fcmp_in.clicked.connect(lambda: self._fcmp_zoom(1 / 1.6))
        self.btn_fcmp_reset = QPushButton("全览")
        self.btn_fcmp_reset.setObjectName("Ghost")
        self.btn_fcmp_reset.setStyleSheet(
            "QPushButton{padding:0 6px; font-size:12px;}"
            "QPushButton:disabled{background:#f8fafc; color:#cbd5e1;"
            " border:1px solid #e2e8f0;}")
        self.btn_fcmp_reset.setFixedHeight(24)
        self.btn_fcmp_reset.setMinimumWidth(42)
        self.btn_fcmp_reset.setToolTip("回到整段区间")
        self.btn_fcmp_reset.clicked.connect(self._fcmp_reset)
        for b in (self.btn_fcmp_out, self.btn_fcmp_in, self.btn_fcmp_reset):
            b.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
            hb.addWidget(b)
        self.fcmp_scroll = QScrollBar(Qt.Horizontal)
        self.fcmp_scroll.setToolTip("横向移动：拖到哪一段就看哪一段")
        self.fcmp_scroll.valueChanged.connect(self._fcmp_scroll)
        hb.addWidget(self.fcmp_scroll, 1)
        self.lbl_fcmp_win = QLabel("全览")
        self.lbl_fcmp_win.setObjectName("Hint")
        self.lbl_fcmp_win.setStyleSheet("font-size: 11px;")
        self.lbl_fcmp_win.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        hb.addWidget(self.lbl_fcmp_win)
        r2.addWidget(bar)
        # 因子面板那边会把它从上面三栏里摘出来、挪到「绩效对比」左边（2026-12-15
        # 用户：「把因子行情对照挪到下面左边，绩效对比往右缩」）。研究页的
        # 「因子分析」页签仍按原样三栏并排，所以这里只存引用，不改变默认布局。
        self.fcmp_panel = right2
        self._factor_splitter = splitter
        splitter.addWidget(right2)

        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setStretchFactor(2, 0)
        # 左边表格（因子名要能读完）+ 四格图 + 行情对照。三块都能拖
        splitter.setSizes([520, 620, 460])

        lay.addWidget(splitter)

        self.lbl_fnote = QLabel("")
        self.lbl_fnote.setObjectName("Hint")
        self.lbl_fnote.setWordWrap(True)
        lay.addWidget(self.lbl_fnote)
        return w

    # ---- 截面因子分析

    def _build_cross_factor_page(self) -> QWidget:
        """截面策略的因子分析：左边横截面 IC 一览，右边四格图。

        和时序那页长得很像，但**口径完全不同** —— 这里问的是「同一根 bar 上，
        这个因子给这批品种排的名次，和它们下一段的相对涨跌对不对得上」。
        所以不能复用 `_build_factor_page`：那边一个品种一条时间轴，这边一张
        横截面面板。
        """
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(8, 8, 8, 8)
        lay.setSpacing(6)

        splitter = QSplitter(Qt.Horizontal)
        splitter.setChildrenCollapsible(False)

        left = QWidget()
        ll = QVBoxLayout(left)
        ll.setContentsMargins(0, 0, 8, 0)
        ll.setSpacing(6)
        cap = QLabel("横截面 IC 一览")
        cap.setStyleSheet("font-size: 13px; font-weight: 600; color: #0f172a;")
        ll.addWidget(cap)
        self.lbl_cfrep = QLabel("")
        self.lbl_cfrep.setObjectName("Hint")
        self.lbl_cfrep.setWordWrap(True)
        ll.addWidget(self.lbl_cfrep)

        # 末两列是截面特有的：覆盖（这个因子在面板上算出数的比例）和期数
        # （参与统计的 bar 数）。时序那边不用看覆盖 —— 一个品种要么有数据要么没有
        self.tbl_cfactor = QTableWidget(0, 7)
        self.tbl_cfactor.setHorizontalHeaderLabels(
            ["因子", "截面IC", "ICIR", "IC>0", "t(NW)", "覆盖", "期数"]
        )
        self.tbl_cfactor.verticalHeader().setVisible(False)
        self.tbl_cfactor.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tbl_cfactor.setSelectionMode(QAbstractItemView.NoSelection)
        self.tbl_cfactor.setShowGrid(False)
        self.tbl_cfactor.setSortingEnabled(False)
        # 双击某行 ⇒ 第 1 格 IC 曲线换成那个因子的（★ 合成分数 = 默认）
        self.tbl_cfactor.cellDoubleClicked.connect(self._on_cfactor_dbl)
        hh = self.tbl_cfactor.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.Stretch)
        for i in range(1, 7):
            hh.setSectionResizeMode(i, QHeaderView.ResizeToContents)
        ll.addWidget(self.tbl_cfactor, 1)
        splitter.addWidget(left)

        self.canvas_cf = MplCanvas(figsize=(8, 7), dpi=100)
        self.canvas_cf.installEventFilter(self)
        splitter.addWidget(self.canvas_cf)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([430, 760])

        lay.addWidget(splitter)

        self.lbl_cfnote = QLabel("")
        self.lbl_cfnote.setObjectName("Hint")
        self.lbl_cfnote.setWordWrap(True)
        lay.addWidget(self.lbl_cfnote)
        return w

    # ---- 交易记录

    def _build_trades_page(self) -> QWidget:
        """逐笔交易。绩效页说「赚了多少」，这里说「怎么赚的」。"""
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(8, 8, 8, 8)
        lay.setSpacing(6)

        # 多品种 / 多策略才有：切到某一个，只看它自己的交易
        self._leg_selector(lay)

        self.lbl_trades = QLabel("")
        self.lbl_trades.setObjectName("Hint")
        self.lbl_trades.setWordWrap(True)
        # 提示占满一行，导出按钮贴右 —— 按钮跟着表格走（不是页脚），这样窄窗口
        # 也不会被挤到看不见的地方
        row_h = QHBoxLayout()
        row_h.setSpacing(8)
        row_h.addWidget(self.lbl_trades, 1)
        self.btn_trades_csv = QPushButton("导出 CSV")
        self.btn_trades_csv.setToolTip(
            "把这张交易记录导成 CSV（Excel 双击直接打开，中文不乱码）。\n\n"
            "导的是**当前看到的那一份**：上面「看哪一条腿」选了什么，就只导那一条\n"
            "（单策略报告没有这个下拉，导全表）。\n\n"
            "数字列写成真数字（去掉千分位），Excel 里能直接求和 / 排序。")
        self.btn_trades_csv.clicked.connect(self._export_trades_csv)
        row_h.addWidget(self.btn_trades_csv, 0)
        lay.addLayout(row_h)

        # 「收益 / 成本 / 累计盈亏」三列都是**金额**。百分比说不出「这笔亏了
        # 3200 块」，成本更只有折成钱才看得见疼 —— 一笔毛赚 0.05%、成本 0.1%
        # 的交易，写成百分比是「+0.05%」（像赚的），写成钱才是「+40 / 成本 80」。
        # 毛收益率还留在备注的悬停提示里，要横向比不同品种时看它。
        #
        # 表头不写「(元)」：视图对象建一次就复用，市场从美股切到期货时表头
        # 不会重建，带单位的表头会让「按名字找列」直接抛 ValueError。单位改由
        # 上面那行提示说明，切市场时它会跟着刷新
        #
        # 🔴 倒数第二列原来叫「持仓」，装的是 `Trade.bars` —— **这笔持有了多少根
        # K 线**，不是手数。名字撞上组合页的「理论持仓」之后，用户 2026-11-23 直接
        # 拿它对账：「交易记录里头的持仓手数 rb/a/c 都和理论手数对不上」。
        # 改成「持仓K线」，谁也不会再把它读成手数。
        cols = ["#", "策略", "方向", "开仓", "开仓价", "平仓", "平仓价", "手数",
                "收益", "成本", "累计盈亏", "持仓K线", "备注"]
        if self.kind == "portfolio":
            cols[1] = "策略"
        else:
            cols.remove("策略")
        self.tbl_trades = QTableWidget(0, len(cols))
        self.tbl_trades.setHorizontalHeaderLabels(cols)
        self.tbl_trades.verticalHeader().setVisible(False)
        self.tbl_trades.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tbl_trades.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tbl_trades.setShowGrid(False)
        h = self.tbl_trades.horizontalHeader()
        for i in range(len(cols)):
            h.setSectionResizeMode(i, QHeaderView.ResizeToContents)
        # 备注列现在装着「进场：… ｜ 出场：…」，长度不定。给它 `Stretch`：
        # 其余列按内容收紧，剩下的宽度全归它 —— 窗口宽的时候刚好能读全，
        # 窄的时候截断（鼠标悬停有完整提示）。原来是固定宽度，宽屏上右边
        # 留一条空白，窄屏上又横着滚，两头不讨好
        h.setSectionResizeMode(len(cols) - 1, QHeaderView.Stretch)
        h.setStretchLastSection(True)
        lay.addWidget(self.tbl_trades, 1)
        return w

    def _dlg_parent(self):
        """弹框的父窗口：`parent()` 不一定是个 QWidget（宿主可能传 QObject），
        直接丢给 `QMessageBox` 会 TypeError。不是窗口就给 None（还能弹，只是不居中）。"""
        p = self.parent()
        return p if isinstance(p, QWidget) else None

    def _trades_csv_default(self) -> str:
        """导出对话框的默认文件名。

        带上「现在看的是哪条腿」和时间戳：一份报告里不同品种 / 策略各导一次，
        名字一样会互相覆盖（用户在同一个目录连导三次，前两次就没了）。
        """
        from ttrade.paths import user_dir

        leg = self._leg_key()
        if leg:
            base = str(leg)
        else:
            base = "组合报告" if self.kind == "portfolio" else "回测交易记录"
        # 腿名可能是「AG_SHFE」这种，也可能带 `/`（多品种标签）—— 路径分隔符和
        # Windows 的非法字符一律换掉，否则保存对话框会报「文件名无效」
        for ch in '\\/:*?"<>|':
            base = base.replace(ch, "_")
        return os.path.join(user_dir(),
                            f"{base}_交易记录_{datetime.now():%Y%m%d_%H%M}.csv")

    def _export_trades_csv(self) -> None:
        """把**当前这张**交易记录表导成 CSV（用户 2026-12-04）。

        导的是表格里看到的那一份：`_fill_trades` 按「看哪一条腿」过滤、按开仓
        时间排过序，这里直接照抄单元格 —— 另起一条「从 `self.trades` 重新筛」
        的路，两边迟早会漂（组合报告的腿是策略名、截面是品种名，判据本来就有
        两套）。数字列用 `_csv_cell()` 去掉千分位写成真数字。
        """
        tbl = getattr(self, "tbl_trades", None)
        if tbl is None:
            return
        n = tbl.rowCount()
        if n <= 0:
            QMessageBox.information(
                self._dlg_parent(), "导出交易记录",
                "现在这张表是空的（这次回测没有产生交易，或者选中的那条腿是空仓）。")
            return
        cols = tbl.columnCount()
        head = []
        for c in range(cols):
            it = tbl.horizontalHeaderItem(c)
            head.append(it.text() if it is not None else f"列{c + 1}")
        path, _ = QFileDialog.getSaveFileName(
            self._dlg_parent(), "导出交易记录",
            self._trades_csv_default(), "CSV 文件 (*.csv)")
        if not path:
            return
        if not path.lower().endswith(".csv"):
            path += ".csv"
        body = []
        for r in range(n):
            row = []
            for c in range(cols):
                it = tbl.item(r, c)
                row.append(_csv_cell(it.text() if it is not None else ""))
            body.append(row)
        try:
            # utf-8-sig：带 BOM，Excel 双击打开中文表头才不乱码（utf-8 会乱）
            with open(path, "w", encoding="utf-8-sig", newline="") as fh:
                wr = csv.writer(fh)
                wr.writerow(head)
                wr.writerows(body)
        except OSError as exc:                       # 只读目录 / 文件被占用
            QMessageBox.warning(self._dlg_parent(), "导出失败",
                                f"写不进这个文件：{exc}\n\n{path}")
            return
        QMessageBox.information(
            self._dlg_parent(), "导出交易记录",
            f"已导出 {n} 笔，共 {len(head)} 列到：\n{path}")

    # ---- 阶段分析

    def _build_stages_page(self) -> QWidget:
        """年度柱状 + 月度矩阵。

        资金曲线是连续的，看不出「哪一年在亏、哪几个月连亏」。把收益切成自然
        年月之后，这种问题一眼就能看见 —— 也才好判断策略是不是只在某一段行情
        里有效。
        """
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(8, 8, 8, 8)
        lay.setSpacing(6)

        # 多品种 / 多策略才有：切到某一个，只看它自己的年度与月度收益
        self._leg_selector(lay)

        self.canvas_s = MplCanvas(figsize=(9, 3), dpi=100)
        self.canvas_s.installEventFilter(self)
        self.canvas_s.setMinimumHeight(170)
        lay.addWidget(self.canvas_s, 1)

        self.lbl_stage = QLabel("")
        self.lbl_stage.setObjectName("Hint")
        self.lbl_stage.setWordWrap(True)
        lay.addWidget(self.lbl_stage)

        self.tbl_month = QTableWidget(0, 13)
        self.tbl_month.setHorizontalHeaderLabels(["年"] + [f"{m}月" for m in range(1, 13)])
        # 单利口径，说清楚分母是什么，不然「月度相加=年度」会被当成算错
        self.tbl_month.setToolTip(
            "单利口径：当月收益 = 当月盈亏 ÷ 本金。\n"
            "所以同一行的十二个月相加就是当年的年度收益，各年相加就是累计收益。")
        self.tbl_month.verticalHeader().setVisible(False)
        self.tbl_month.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tbl_month.setSelectionMode(QAbstractItemView.NoSelection)
        self.tbl_month.setShowGrid(True)
        hh = self.tbl_month.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        for i in range(1, 13):
            hh.setSectionResizeMode(i, QHeaderView.Stretch)
        lay.addWidget(self.tbl_month, 2)
        return w

    # ---------------------------------------------------------- 入口

    def _safe_draw(self, what: str, fn, *args, **kwargs) -> None:
        """页面绘制的统一兜底。Qt 槽里冒异常会被 PySide6 qFatal 成整进程退出。

        🔴 必须收 `**kwargs`（2026-12-02 现场）：截面腿的实时 K 线同步是
        `_safe_draw("K线绘制", self._draw_kline, keep_window=True)` —— 只收
        `*args` 时这里直接 `TypeError: got an unexpected keyword argument
        'keep_window'`，界面上就是「IC_CFFEX 实时 K 线同步失败」，而图不再跟着
        实时刷新。这种「兜底函数自己把正常调用判成失败」的坑最难查：异常被
        `except` 抓住上屏，代码看起来没坏。
        """
        try:
            fn(*args, **kwargs)
        except Exception as exc:                      # noqa: BLE001 - 上屏兜底
            traceback.print_exc()
            self.status.emit(f"{what}失败：{type(exc).__name__}: {exc}")

    def show_result(self, df, raw, res, bh, ctx: ViewCtx, trades=None,
                    keep_window: bool = False) -> None:
        """挂一份算好的结果并全部重画。

        `keep_window=True` 用于**同一条策略**的实时刷新：数据多了几根，但用户
        看的还是那一段。不保留的话每 5 秒被拽回最新，想翻历史根本翻不动。
        """
        self.df, self.raw, self.res, self.bh = df, raw, res, bh
        self.ctx = ctx
        self.bars_only = False
        self.market = ctx.market
        self.period = ctx.period
        self.label = ctx.label
        self.range_years = ctx.range_years
        self.bt_start = getattr(ctx, "bt_start", "") or ""
        self.bt_end = getattr(ctx, "bt_end", "") or ""
        self.rule_key = ctx.rule_key
        self.overlay = ctx.overlay
        self.long_only = ctx.long_only
        self.factor_cfg = ctx.factor_cfg
        self.filter_active = ctx.filter_active
        self.selected_keys = list(ctx.selected_keys or [])
        self.outcome = ctx.outcome
        self._leg_frames = dict(getattr(ctx, "leg_frames", None) or {})
        self.trades = list(trades) if trades is not None else [
            (ctx.label, t) for t in (res.trades if res is not None else [])
        ]
        # 🔴 因子评估表**不能无条件清空**：它只跟「品种 + 市场 + 窗口 + 口径」有关，
        # 跟选中哪个因子无关。原来每次 `show_result` 都把它扔掉，于是因子面板
        # 换一次因子就要给 223 个因子重算一遍 IC（1 小时线上 13~17 秒），
        # 而单因子回测本身只要 0.13 秒 —— 用户等的 99% 是重复劳动。
        self._keep_report_for(ctx.market, ctx.symbol, ctx.factor_cfg)
        # 换了结果（新品种 / 新参数）就把「双击聚焦的因子」清掉：
        # 留着的话四格图还在画上一个结果的因子，和下面那张表对不上
        self._focus_key = ""
        self._cf_rep, self._cf_key = None, ""
        self._cfocus_key = ""

        self.pages()          # 确保控件都建好
        self._sync_leg_combo(res, getattr(ctx, "leg_noun", "") or "品种")
        if self.kind == "single":
            self.lbl_legend.setText(ctx.legend)
            self._safe_draw("K线绘制", self._draw_kline, keep_window)
        else:
            self._sync_chart_sym(res)
            self._hide_chart_if_no_frames()
            first = str(self.cb_chart_sym.currentData() or "") \
                if getattr(self, "cb_chart_sym", None) is not None else ""
            if first in self._leg_frames:
                self.df = self._leg_frames[first]
                self._safe_draw("K线绘制", self._draw_kline)
        self._safe_draw("绩效图", self._draw_perf)
        self._safe_draw("指标卡", self._update_metrics)
        self._safe_draw("交易表", self._update_table)
        if self.kind == "single":
            self._safe_draw("因子页", self._refresh_factor_tab)
        else:
            self._safe_draw("截面因子页", self._refresh_cross_factor)
        self._safe_draw("交易记录", self._refresh_trades)
        self._safe_draw("阶段分析", self._refresh_stages)

    def update_kline(self, df) -> None:
        """只换 K 线数据、重画那一块。实时刷新用。

        `show_result()` 会把绩效曲线、阶段表、交易记录**全部**重建一遍 ——
        三万根的净值曲线画一次就是几百毫秒，5 秒来一次，用户只是切到别的
        页签看一眼，整页也照样卡成「未响应」。实时刷新只有 K 线在变，别付
        那份额外的钱。

        代价是绩效卡片跟着停在打开那一刻。要最新的绩效，重开一次这条策略
        就有了 —— 那个动作本来就是一秒级，不该每 5 秒自动跑。
        """
        if df is None or not len(df):
            return
        self.df = df
        if self.kind == "single":
            self._safe_draw("K线绘制", self._draw_kline, keep_window=True)

    def clear(self, msg: str) -> None:
        """没有结果时把图清空并写一句话。

        不清的话会留着上一个策略的图，配上一句「数据缺失」，看起来像是这个
        策略算出来了但结论为空 —— 比直接空白更误导。
        """
        self._focus_cache_one = None
        self.df = self.raw = self.res = self.bh = None
        self._leg_frames = {}
        self.trades = []
        self._sync_leg_combo(None)
        cb = getattr(self, "cb_chart_sym", None)
        if cb is not None:
            cb.blockSignals(True)
            cb.clear()
            cb.blockSignals(False)
        if self.kind != "single":
            self._hide_chart_if_no_frames()
        # 画布已经被换成「一句话」了，不能留着旧窗口等 `eventFilter` 补画时
        # 把上一张图又摆回来
        self._k_view = None
        self._k_total = 0
        self._k_spacing = ""
        self._k_score = None      # 上一个策略的分数不能留着，信息框会读到它
        # 缩放窗口也要清：留着旧的 `_fcmp_data`，滚动条会按上一帧的根数画画，
        # 而画布上已经是那句「暂无数据」了
        self._fcmp_data = None
        self._fcmp_n = -1
        self._fcmp_win = 0
        self._fcmp_pos = 0
        self._pending_draw.clear()
        self.pages()
        self.status.emit(msg)
        for name in ("card_cagr", "card_dd", "card_sharpe", "card_excess"):
            w = getattr(self, name, None)
            if w is not None:
                w.set_value("—", C_MUTED)
        for name in ("table", "tbl_factor", "tbl_trades", "tbl_month"):
            w = getattr(self, name, None)
            if w is not None:
                w.setRowCount(0)
        canvases = [getattr(self, n, None) for n in ("canvas_k", "canvas_p", "canvas_f",
                                                    "canvas_fcmp", "canvas_s")]
        for cv in canvases:
            if cv is None:
                continue
            try:
                fig = cv.fresh()
                ax = fig.add_subplot(111)
                ax.axis("off")
                ax.text(0.5, 0.5, msg, ha="center", va="center",
                        color=C_MUTED, fontsize=12, wrap=True)
                cv.draw()
            except Exception:  # noqa: BLE001
                pass

    def show_bars(self, df, ctx: ViewCtx, note: str) -> None:
        """**只画 K 线**：选的是具体合约 / 期权合约时走这条。

        合约有到期日，一条链往往只有几个月、几百根，曲线中间还会因为换月断掉。
        拿它跑回测，年化会被几个月的涨幅放大成天文数字，最大回撤也只在那一小段
        里量 —— 数字不算错，但没有意义，摆出来比空着更误导。

        所以这里先把绩效 / 因子 / 交易记录全部清空（`clear` 会顺手把卡片置
        「—」、表清空），再只画 K 线。切回「主连」时走正常的 `show_result`，
        三页会重新长出来。
        """
        self.clear(note)
        if df is None or not len(df):
            return
        show = df if "signal" in df.columns else df.assign(signal=0)
        self.df = show
        self.raw = df
        self.res = None
        self.bh = None
        self.ctx = ctx
        self.bars_only = True
        self.market = ctx.market
        self.period = ctx.period
        self.label = ctx.label
        self.range_years = ctx.range_years
        self.bt_start = getattr(ctx, "bt_start", "") or ""
        self.bt_end = getattr(ctx, "bt_end", "") or ""
        self.rule_key = ctx.rule_key
        self.overlay = ctx.overlay
        self.long_only = ctx.long_only
        self.factor_cfg = ctx.factor_cfg
        self.filter_active = ctx.filter_active
        self.selected_keys = list(ctx.selected_keys or [])
        self.outcome = None
        self.trades = []
        self._report, self._report_key = None, ""
        self._report_win, self._report_method = None, ""
        # 这张表是不是「全市场每个因子」（因子面板给的）。见 `adopt_report`
        self._report_all_market = False
        self._cf_rep, self._cf_key = None, ""
        self._cfocus_key = ""

        self.pages()
        if self.kind == "single":
            self.lbl_legend.setText(ctx.legend)
            self._safe_draw("K线绘制", self._draw_kline)
        self.status.emit(note)

    # ---------------------------------------------------------- K 线绘制

    def _item(self) -> dict:
        c = self.ctx
        return {"symbol": c.symbol, "name": c.name, "exchange": c.exchange}

    def _frame_spacing(self, view) -> str:
        """自检：窗口里 bar 的间隔和「声明的周期」是不是一回事。

        2026-11-20 用户报「白银的 K 线画成了一片虚线，是不是取数坏了」。查下来
        库里和回放都是干净的日线（493 根、无重复、无单日多根），也就是图上那
        一团要么是**混进了更细的周期**，要么纯粹是蜡烛太密画不开。这两种情况的
        处置完全不同，而**肉眼分不出来** —— 一根 3 像素宽的蜡烛和一根被压扁的
        蜡烛看着都是虚线。

        所以判据放在出图这一侧：一批正常的 bar，相邻间隔只会等于周期（遇到周末
        / 假期只会**变长**，绝不会变短）。窗口里出现明显短于众数的间隔，就说明
        这份 frame 里混了更细周期的 bar —— `replay.run` 不按 `cfg.period` 重采样，
        它信的是调用方给的那份，混进来就直接画。

        正常时返回空串（一个字都不显示）。只在 `_draw_kline` 里算一次：滚动 /
        缩放不动数据，没必要每帧重算。
        """
        try:
            n = len(view)
            if n < 4:
                return ""
            secs = pd.Series(view.index).diff().dropna().dt.total_seconds()
            if secs.empty:
                return ""
            base = float(secs.mode().iloc[0])
            if base <= 0:
                return ""
            dense = int(((secs > 0) & (secs < base * 0.5)).sum())
            if dense < 2 or dense / len(secs) <= 0.02:
                return ""

            def hm(v: float) -> str:
                if v < 3600:
                    return f"{v / 60:g} 分钟"
                if v < 86400:
                    return f"{v / 3600:g} 小时"
                return f"{v / 86400:g} 天"

            return (f"⚠ 有 {dense:,} 根的间隔只有 {hm(float(secs.min()))}，"
                    f"其余是 {hm(base)} —— 这份数据混进了更细的周期")
        except Exception:  # noqa: BLE001 - 自检不能反过来把出图搞挂
            return ""

    def _draw_kline(self, keep_window: bool = False) -> None:
        """切好数据、定好可视窗口，再交给 _render_kline 画。

        拆成两步是为了滚动/缩放：滚动时数据不变，只挪窗口，没必要重新切
        DataFrame、重算策略——那部分在 _render_kline 里按窗口切片完成。

        `keep_window` 见 `show_result`。
        """
        df = self.df
        if df is None or not len(df):
            return

        years = self.range_years
        view = df
        if years and len(df):
            cutoff = df.index[-1] - pd.DateOffset(years=years)
            view = view[view.index >= cutoff]
        # 自定义起止日：df 通常已经被 `replay.window_of()` 切过，这里是第二道
        # 闸（组合页的 leg_frames 等等可能没切）。终点含当日，所以取次日零点
        if self.bt_start:
            view = view[view.index >= pd.Timestamp(self.bt_start)]
        if self.bt_end:
            view = view[view.index < pd.Timestamp(self.bt_end) + pd.Timedelta(days=1)]
        if len(view) < 20:
            view = df.tail(120)

        old_total, old_start, old_win = self._k_total, self._k_start, self._k_win
        self._k_view = view
        self._k_total = len(view)
        self._k_spacing = self._frame_spacing(view)
        if keep_window and old_total > 0:
            # 实时刷新不该动用户的位置。原来贴着右端看的，就跟着新右端走；
            # 已经滚到历史里去的，原地不动 —— 否则每 5 秒被拽回最新一次
            self._k_win = max(K_WIN_MIN, min(int(old_win), self._k_total))
            if old_start + old_win >= old_total:
                self._k_start = max(0, self._k_total - self._k_win)
            else:
                self._k_start = max(0, min(self._k_total - self._k_win, old_start))
        else:
            # 换标的 / 换策略 / 换区间时回到最新一段，符合看盘习惯
            self._k_win = min(K_WIN_DEFAULT, self._k_total)
            self._k_start = max(0, self._k_total - self._k_win)
        # 换图是用户主动操作，不受滚动节流限制
        self._k_last_draw = time.monotonic()
        self._k_pending = False
        self._render_kline()

    def _render_kline(self) -> None:
        """按当前窗口 [start, start+win) 重画 K 线，窗口外的数据不进图元。

        整个重建过程在画布的 frozen() 临界区里跑，避免半成品状态被重绘。

        **画布藏起来了就一个图元都不建**。一次重建是 matplotlib 整图重来，8000 根
        要 100~230ms；而这条链路能被实时推送、滚动条回弹、节流定时器补帧好几个
        地方叫到，逐个堵必然漏。堵在总入口，谁叫都白叫，画布重新露面时
        `eventFilter` 补一帧 —— 那会儿数据早就备好了，只是没画。

        还没上过屏（离屏自检、窗口还没 show）时不拦：那种场景没有「看得见看不见」
        之分，拦下来只会让图一直是空的。
        """
        if self._defer_draw(self.canvas_k, self._render_kline):
            return
        with self.canvas_k.frozen():
            self._render_kline_impl()
        # 重建完存一份背景：同根内刷价格只走 blit（见 `_k_blit_last`）
        self._k_prepare_blit()

    # ---------------------------------------------------------- 画布总闸

    def _defer_draw(self, canvas, fn, *args) -> bool:
        """画布藏着就先把这次重画记下来，露面时补 —— 返回 True 表示已推迟。

        matplotlib 整图重建是 100ms 起步的活儿（8000 根 K 线 100~230ms，因子页
        四格图 1 秒以上），画在看不见的页签上纯属白烧主线程：一次「改个参数」
        里有一半时间在画没人看的图，表现就是「点一下要等两秒」。

        窗口本身还没显示（离屏自检、启动第一帧）时不拦 —— 那种场景没有「看得见
        看不见」之分，拦下来只会让图一直是空的。看窗口而不是看画布，是因为因子页
        这种**一开始就不是当前页签**的画布永远等不到第一次 Show。
        """
        if not canvas.window().isVisible() or canvas.isVisible():
            return False
        self._pending_draw[canvas] = (fn, args)
        return True

    def eventFilter(self, obj, ev) -> bool:
        """画布重新露面：把藏起来期间攒下的那一帧补上。

        画布可能是被外层换页藏起来的，也可能是研究页里切到了「绩效」页签 ——
        两种情况都会收到 `QEvent.Show`，所以挂在这里，而不是绑某个具体的切页
        回调（那种地方以后加一个入口就会漏一个）。

        另外接管「因子行情对照」画布上的滚轮：对着哪一段滚、就以哪一段为中心
        缩放（2026-12-14 用户要求加缩放）。**必须 return True**，否则滚轮会
        继续冒泡给外层滚动区，整页跟着上下跑。
        """
        if obj is getattr(self, "canvas_fcmp", None) and ev.type() == QEvent.Wheel:
            self._fcmp_wheel(ev)
            return True
        if ev.type() == QEvent.Show:
            pend = self._pending_draw.pop(obj, None)
            if pend is not None:
                fn, args = pend
                try:
                    fn(*args)
                except Exception as exc:      # noqa: BLE001 - 这里是 Qt 回调
                    # 🔴 PySide6 对「虚方法 / 槽里冒出去的异常」会 qFatal
                    # ⇒ 整个程序直接退出。画一页图失败不该把交易终端带走，
                    # 挡在这里、写一行状态，剩下的页面照常能看。
                    traceback.print_exc()
                    self.status.emit(f"图表绘制失败：{type(exc).__name__}: {exc}")
        return super().eventFilter(obj, ev)

    def _k_trades(self) -> list:
        """K 线页该画哪几条交易。

        组合视图里 `self.trades` 是**所有腿**的成交（交易记录页要看全体）。
        但 K 线一次只显示一条腿，把 11 个品种的开平仓三角全堆在 AG 的图上
        就成了噪声。按「K线与信号」页的品种框筛一遍；筛不到（比如多策略
        组合里按策略名标交易）就原样返回，宁可多画也不画成空仓。
        """
        trades = self.trades or []
        if self.kind != "portfolio":
            return trades
        cb = getattr(self, "cb_chart_sym", None)
        key = str(cb.currentData() or "") if cb is not None else ""
        if not key:
            return trades
        out = []
        for name, t in trades:
            sym = str(getattr(t, "symbol", "") or "")
            if key == sym or key == str(name) or (sym and sym in key):
                out.append((name, t))
        return out or trades

    def _k_pos_from_trades(self, index):
        """从**交易记录**还原每根 bar 的持仓方向、开平仓点、持仓连线。

        🔴 为什么不再从 `signal` 列推 —— 两个坑，都会让图与交易记录对不上：

        ① **只做多**时，`signal` 是按「多空双向」算出来的，图上再
           `np.maximum(sig, 0)` 把空头裁成 0。可回测里空头那段时间是**空仓**，
           本来能开多；图上却表现成「那段什么都没有」。碳酸锂 1h 实测：
           交易记录 **52 笔**，图上只剩 **24 段**，开仓点**重叠 0 个** ——
           用户看到的「图形信号和交易记录不一致」就是这。

        ② **K 线内策略是当根成交**（`entry_long` 那一根触价就进），图上却统一
           平移一根按 T+1 口径画 ⇒ 所有标记晚一根。两条路径共用一个位移，
           必然有一边是错的。

        交易记录是唯一真值（手数、成交价、进出那根都在里面）。图直接照它画，
        两边就不可能再不一致 —— 而且顺带拿到了手数，可以在标记旁标出来。

        返回 `(pos, entries, exits, lines)`：
          pos     长度 n 的 0/±1，第 i 根**收盘时**的持仓方向
          entries {下标: [(方向, 手数, 成交价)]}
          exits   {下标: [(方向, 手数, 成交价)]}
          lines   [(开仓下标, 平仓下标, 方向, 开仓价, 平仓价)]，未平仓的平仓下标取 n-1
        """
        n = len(index)
        pos = np.zeros(n, dtype=int)
        entries: dict = {}
        exits: dict = {}
        lines: list = []
        if not n:
            return pos, entries, exits, lines
        # 交易记录的日期就是 `self.df` 的索引标签，和 `_signal_notes` 用同一个键
        pos_of = {ts: i for i, ts in enumerate(index)}
        t0 = index[0]
        # 自检里会用极简 fake 只带 `trades`，这里容忍一下（老调用方同理）
        _picked = getattr(self, "_k_trades", None)
        trades = _picked() if callable(_picked) else (self.trades or [])
        for _name, t in trades:
            d = int(t.direction)
            lots = float(getattr(t, "lots", 0) or 0)
            e_ts, x_ts = pd.Timestamp(t.entry_date), pd.Timestamp(t.exit_date)
            e = pos_of.get(t.entry_date)
            real_entry = e is not None
            if not real_entry:
                # 开仓在区间之前（用户切了「近 1 年」）。只要这笔不是「进出都在
                # 区间之前」，就得从第一根起算持仓 —— 直接跳过会让整段持仓消失，
                # 图上看成空仓，比不画更误导。
                if e_ts > t0:
                    continue                    # 落在区间之后，与本图无关
                if not t.open_position and x_ts < t0:
                    continue                    # 进出都在区间之前，确实无关
                e = 0
            x = pos_of.get(t.exit_date)
            closed = (not t.open_position) and x is not None
            if not closed:
                x = n - 1
            # 平仓那根**开盘就平掉了**，所以持仓区间是 [开仓, 平仓)
            end = x if closed else n
            if end > e:
                pos[e:end] = d
            if real_entry:
                entries.setdefault(e, []).append((d, lots, float(t.entry_price)))
            if closed and x > 0:
                exits.setdefault(x, []).append((d, lots, float(t.exit_price)))
            lines.append((e, x, d, float(t.entry_price), float(t.exit_price)))
        return pos, entries, exits, lines

    def _render_kline_impl(self) -> None:
        view_all = self._k_view
        if view_all is None or not len(view_all):
            return

        total = self._k_total
        win = max(K_WIN_MIN, min(int(self._k_win), total))
        start = max(0, min(total - win, int(self._k_start)))
        self._k_win, self._k_start = win, start

        view = view_all.iloc[start:start + win]
        spec_label = self.label
        item = self._item()
        sym = item["symbol"]

        x = np.arange(len(view))
        o = view["open"].to_numpy(float)
        h = view["high"].to_numpy(float)
        l = view["low"].to_numpy(float)
        c = view["close"].to_numpy(float)
        vol = view["volume"].to_numpy(float)
        up = c >= o

        # 🔴 持仓底色 / 开平仓三角 / 持仓连线**一律从交易记录还原**，不再从
        # `signal` 列推 —— 两个坑见 `_k_pos_from_trades` 的 docstring。
        # 一句话：`signal` 在多空双向口径下算出来，只做多时裁一刀就再也对不上；
        # K 线内策略又是当根成交，统一平移一根必然有一边是错的。
        pos_all, k_ent, k_ext, k_lines = self._k_pos_from_trades(view_all.index)
        sig_view = pos_all[start:start + win]
        # 标题里的「下一根开盘要做什么」要读 signal。🔴 **截面腿的 leg_frames
        # 只有行情列、没有 signal**：目标权重由父级按调仓日算，单腿根本不存在
        # 「signal 列」。以前这里直接 `view_all["signal"]` ⇒ KeyError 从
        # `show_result` / `eventFilter` 冒出去，PySide6 把回调里未处理的异常
        # 当作 qFatal ⇒ 程序崩溃退出（用户点「K线与信号」页就中招）。
        # 没有 signal 时用交易记录还原的持仓，标题就不会多写一句假动作。
        if "signal" in view_all.columns:
            raw_sig = view_all["signal"].to_numpy(int)
            if self.long_only:
                raw_sig = np.maximum(raw_sig, 0)
        else:
            raw_sig = pos_all

        # 因子模式下多画一行分数曲线：能直接看到「分数在哪里穿过阈值、
        # 穿过去之后策略怎么走」，比只看三角标记有用得多。
        # 🔴 「这块策略到底有没有用因子」（2026-12-11 用户：LI 是纯规则策略，
        # 透明框和图上却列着一堆没用到的因子值）。
        # `selected_keys` 由调用方按配置给：规则策略没勾因子过滤时是空表。
        # 判据要**同时**看两件事：
        #   ① `selected_keys` 非空（这次真的在算因子）；
        #   ② 数据里确实有 `factor_score` 列。
        # 只看 ② 的话，回测帧里本来就带这列（历史遗留），规则策略也会多画一格。
        _has_keys = bool(getattr(self, "selected_keys", None))
        has_score = _has_keys and "factor_score" in view_all.columns
        score_full = (
            view_all["factor_score"].to_numpy(float) if has_score else None
        )

        self._k_notes = self._signal_notes()
        # 信息框要读的因子分：切一段和 `view` 等长的，索引对得上就行
        self._k_score = (score_full[start:start + win] if score_full is not None
                         else None)

        self.canvas_k.fresh()
        if has_score:
            gs = self.canvas_k.fig.add_gridspec(
                3, 1, height_ratios=[3.6, 0.85, 1.0], hspace=0.08,
                left=0.082, right=0.962, top=0.935, bottom=0.085,
            )
            axf = self.canvas_k.fig.add_subplot(gs[2], sharex=None)
        else:
            gs = self.canvas_k.fig.add_gridspec(
                2, 1, height_ratios=[4.0, 1.0], hspace=0.06,
                # left 留够：沪铜、碳酸锂这类五位数报价，0.058 会把最高位切掉
                left=0.082, right=0.962, top=0.935, bottom=0.085,
            )
            axf = None
        ax = self.canvas_k.fig.add_subplot(gs[0])
        axv = self.canvas_k.fig.add_subplot(gs[1], sharex=ax)
        if axf is not None:
            axf.sharex(ax)

        ax.set_facecolor(C_BG)
        axv.set_facecolor(C_BG)
        if axf is not None:
            axf.set_facecolor(C_BG)

        # 持仓区间底色：多头蓝、空头红。合并连续区间用 axvspan，
        # 避免逐点 fill_between 产生上千个多边形。
        # 区间来自**交易记录**（见 `_k_pos_from_trades`），所以只做多模式下
        # 不会再有「图上是空仓、记录里有一笔多单」这种错位。
        for dir_val, bg in ((1, C_HOLD_BG), (-1, C_SHORT_BG)):
            mask = (sig_view == dir_val).astype(int)
            if not mask.any():
                continue
            edges = np.diff(np.concatenate(([0], mask, [0])))
            for s0, e0 in zip(np.where(edges == 1)[0], np.where(edges == -1)[0]):
                ax.axvspan(s0 - 0.5, e0 - 0.5, color=bg, alpha=0.07,
                           lw=0, zorder=0)

        # K 线：用 Collection 一次性提交，5000 根也只产生 2 个图元
        # （此前用 vlines + bar 会产生上万个 Patch，渲染要十几秒，窗口假死）
        span = max(float(h.max() - l.min()), 1e-9)
        width = 0.62 if len(view) < 400 else (0.75 if len(view) < 1200 else 0.9)
        half = width / 2.0
        eps = span * 0.0008

        wick_seg = np.stack(
            [np.column_stack([x, l]), np.column_stack([x, h])], axis=1
        )
        self._k_wick = LineCollection(
                wick_seg,
                colors=np.where(up, C_UP, C_DOWN),
                linewidths=0.75,
                antialiaseds=False,
                zorder=3,
            )
        ax.add_collection(self._k_wick)

        bottom = np.minimum(o, c)
        top = np.maximum(o, c)
        top = np.where(top - bottom < eps, bottom + eps, top)
        left, right = x - half, x + half
        verts = np.stack(
            [
                np.column_stack([left, bottom]),
                np.column_stack([left, top]),
                np.column_stack([right, top]),
                np.column_stack([right, bottom]),
            ],
            axis=1,
        )
        face = np.where(
            up[:, None], np.array(to_rgba(C_UP)), np.array(to_rgba(C_DOWN))
        )
        self._k_body = PolyCollection(verts, facecolors=face, edgecolors="none",
                                      antialiaseds=False, zorder=3)
        ax.add_collection(self._k_body)

        # 策略指标线
        overlay_cfg = {
            "ma_cross": [("fast_ma", "快线 MA", "#f59e0b", 1.3), ("slow_ma", "慢线 MA", "#2563eb", 1.5)],
            "donchian": [("upper", "上轨", "#059669", 1.2), ("lower", "下轨", "#dc2626", 1.2)],
            "atr_channel": [("mid", "均线", "#f59e0b", 1.2), ("upper", "上轨", "#059669", 1.2),
                            ("lower", "下轨", "#dc2626", 1.2)],
            "macd": [],
            "turtle": [("upper", "上轨", "#059669", 1.2), ("lower", "下轨", "#dc2626", 1.2)],
        }
        if self.overlay:
            for col, label, color, lw in overlay_cfg.get(self.rule_key, []):
                if col in view.columns:
                    y = view[col].to_numpy(float)
                    ax.plot(x, y, color=color, lw=lw, label=label, zorder=4, alpha=0.95)

        # 持仓连线：把每笔的开仓点和平仓点用虚线连起来，颜色直接表达这笔赚没赚。
        # 盈利红、亏损绿（A 股习惯）。只在开仓点可见时才画——否则好几笔交易会
        # 全都从窗口左边缘起笔，看着像凭空冒出来的一堆线。平仓在窗口外时线画到
        # 右边缘，正好表示「还持有」。
        #
        # 🔴 **起点高度 = 开仓价，终点高度 = 平仓价**（用户 2026-12-10 明确）：
        # 「持仓的 k 线的开始高度和结束高度，应该分别对应开仓价格和平仓价格」。
        # 这是这条线的**信息价值**所在 —— 它就是这段持仓的盈亏，画在价格轴上才能
        # 和 K 线比。取三角位置（`l-off` / `h+off`）等于把盈亏抹掉，是错的。
        #
        # ⚠ 之前有一版为了「线贴住三角」改成三角坐标，那是把这段线的语义改坏了。
        # 要让线和标记连成一体，正确做法是**移动标记**（见下面 `marks` 的
        # 绘制：开/平仓三角贴在连线的端点外侧），不是移动线。
        for e_i, x_i, d, p0, p1 in k_lines:
            if e_i < start or e_i >= start + win:
                continue
            b = min(x_i, start + win - 1)
            if b <= e_i:
                continue
            # 两头都用**真实成交价**（交易记录里的），不是窗口内某根的开盘价：
            # K 线内策略是在 bar 中间触价成交的，拿开盘价画线会在跳空那几笔上
            # 画错方向，看着像盈利的其实是亏的。
            # 平仓在窗口右侧之外时，右端落到窗口最后一根的收盘价（「还持有」）
            ja, jb = e_i - start, b - start
            y1 = p1 if b == x_i else c[jb]
            gain = (y1 - p0) * d
            ax.plot(
                [ja, jb], [p0, y1],
                color=C_PROFIT if gain >= 0 else C_LOSSLINE,
                ls=(0, (4, 3)), lw=1.15, alpha=0.88, zorder=5,
            )

        # 开平仓信号：颜色=持仓方向（紫多 / 琥珀空），形状=开仓/平仓（▲开 ▼平）。
        # 直接反手（多→空 / 空→多）时，平仓和开仓落在同一根上，两个三角会完全重叠，
        # 后画的把先画的盖掉。这种情况只画开仓标记——平仓本来也由连线交代了。
        #
        # 🔴 标记也来自交易记录，并在**开仓**标记外侧写出**手数**：手数只有成交
        # 记录里才有，标出来才能一眼对上交易记录页那一行「几手」。
        n_v = len(view)
        open_l = np.zeros(n_v, dtype=bool)
        open_s = np.zeros(n_v, dtype=bool)
        shut_l = np.zeros(n_v, dtype=bool)
        shut_s = np.zeros(n_v, dtype=bool)
        lots_at: list[tuple[int, int, float]] = []      # (窗口下标, 方向, 手数)
        for i_e, items in k_ent.items():
            if not (start <= i_e < start + win):
                continue
            for d, lots, _px in items:
                open_l[i_e - start] = open_l[i_e - start] or d > 0
                open_s[i_e - start] = open_s[i_e - start] or d < 0
                if lots > 0:
                    lots_at.append((i_e - start, d, lots, float(_px)))
        for i_x, items in k_ext.items():
            if not (start <= i_x < start + win) or i_x in k_ent:
                continue
            for d, _lots, _px in items:
                shut_l[i_x - start] = shut_l[i_x - start] or d > 0
                shut_s[i_x - start] = shut_s[i_x - start] or d < 0

        # 🔴 三角标记**画在成交价上**，和持仓连线的端点重合（2026-12-11 用户：
        # 「持仓连线没有在进出场价格上面」）。
        #
        # 以前三角画在 `l - off` / `h + off`（K 线外侧），线画在成交价，
        # 两者分离 —— 图上看着「线悬在半空、三角浮在 K 线上方」，看不出这笔
        # 到底在哪进出。现在统一到成交价：线连接两端，三角贴在两端外侧一丁点
        # （`off` 只用来避免和线端重叠，不是「K 线外侧」那个偏移）。
        off = (h.max() - l.min()) * 0.012
        # 每根 bar 上该画的三角：取**该槽位记录的成交价**，同一根多笔取最后一笔
        def _px_at(items_map, i_abs):
            got = items_map.get(i_abs)
            if not got:
                return None
            return float(got[-1][2])
        marks = [
            (k_ent, "^", C_LONG_SIG, -1, "开多", 1),
            (k_ext, "v", C_LONG_SIG, +1, "平多", 1),
            (k_ent, "v", C_SHORT_SIG, +1, "开空", -1),
            (k_ext, "^", C_SHORT_SIG, -1, "平空", -1),
        ]
        for items_map, marker, color, side, label, want_dir in marks:
            xs, ys = [], []
            for i_abs in range(start, start + win):
                got = items_map.get(i_abs)
                if not got:
                    continue
                for d, _lots, px in got:
                    if int(d) != want_dir:
                        continue
                    xs.append(i_abs - start)
                    ys.append(float(px) + (off if side > 0 else -off))
                    break                       # 同一根同方向只画一个
            if not xs:
                continue
            ax.scatter(xs, ys, marker=marker, s=72, c=color,
                       edgecolors="white", linewidths=0.9, zorder=6, label=label)

        # 手数标注。只在开仓那一侧写：平仓的手数和开仓一样，写两遍只会把图糊住。
        # 窗口里开仓太密（>30 笔）时不写 —— 那样每根旁边都挤一个数字，反而读不出
        # 任何东西；这种情况下把鼠标停在那一根上，信息框里照样有手数。
        if lots_at and len(lots_at) <= 30:
            for j, d, lots, px in lots_at:
                # 贴在**成交价**三角的外侧（和三角同一个锚点，往外再让开一点）
                y = float(px) - off * 3.2 if d > 0 else float(px) + off * 3.2
                ax.annotate(
                    f"{_lots_text(lots)}手", (j, y),
                    ha="center", va="top" if d > 0 else "bottom",
                    fontsize=6.5, color=C_TEXT, zorder=7,
                    # 底衬：数字经常正落在相邻 K 线的影线上，没有白底就读不清
                    bbox=dict(boxstyle="round,pad=0.12", fc="white",
                              ec="none", alpha=0.75),
                )

        # 最新价参考线。只在窗口右端确实是最新一根时才画，而且用中性灰点线：
        # 原来用红/绿虚线画，跟「持仓盈亏连线」是同一个样式，看着像凭空多出一笔
        # 还没平的交易。滚到历史位置时这根线也没意义——那是窗口末价，不是最新价。
        at_latest = start + win >= total
        last_color = C_UP if c[-1] >= o[-1] else C_DOWN
        if at_latest:
            ax.axhline(c[-1], color="#94a3b8", lw=0.8, ls=":", alpha=0.75, zorder=2)
        chg = (c[-1] / c[0] - 1.0) * 100
        tag = "最新" if at_latest else "末价"
        ax.text(
            0.995, 0.975,
            f"{tag} {c[-1]:,.2f}　区间 {chg:+.1f}%",
            transform=ax.transAxes, ha="right", va="top",
            fontsize=9.5, color="white", fontweight="bold",
            bbox=dict(boxstyle="round,pad=0.34", fc=last_color, ec="none", alpha=0.92),
            zorder=8,
        )

        # 成交量：同样用 Collection 批量提交
        v_bottom = np.zeros_like(vol)
        v_verts = np.stack(
            [
                np.column_stack([left, v_bottom]),
                np.column_stack([left, vol]),
                np.column_stack([right, vol]),
                np.column_stack([right, v_bottom]),
            ],
            axis=1,
        )
        v_face = np.where(
            up[:, None], np.array(to_rgba(C_UP, 0.55)), np.array(to_rgba(C_DOWN, 0.55))
        )
        self._k_vol = PolyCollection(v_verts, facecolors=v_face, edgecolors="none",
                                    antialiaseds=False, zorder=2)
        axv.add_collection(self._k_vol)
        axv.set_ylabel("量", fontsize=8, color=C_MUTED, rotation=0, labelpad=12)
        axv.yaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{v/1e6:.0f}M" if v >= 1e6 else f"{v/1e3:.0f}K"))

        # ---- 因子分数面板 ----
        if axf is not None and score_full is not None:
            sc = score_full[start:start + win]
            xa = np.arange(len(sc))
            ok = np.isfinite(sc)
            if ok.any():
                axf.plot(xa[ok], sc[ok], color=C_FACTOR, lw=1.1, zorder=4)
                axf.fill_between(xa, 0.0, np.nan_to_num(sc), where=ok,
                                 color=C_FACTOR_FILL, alpha=0.16, lw=0, zorder=1)
            cfg = self.factor_cfg
            if cfg is not None and self.filter_active:
                lv, sv = cfg.long_th, cfg.short_th
                axf.axhline(lv, color=C_LONG_SIG, lw=0.9, ls="--", alpha=0.85, zorder=3)
                # 门槛文字压在分数曲线上，加个半透明白底才读得清
                box = dict(boxstyle="round,pad=0.15", fc="#ffffff", ec="none", alpha=0.72)
                if abs(sv - lv) < 1e-9:
                    # 两个门槛相等（默认都是 0）时只画一条线、一个标签：
                    # 否则两行文字会精确重叠，糊成一团黑字
                    axf.text(0.018, lv, f"门槛 {lv:+.1f}",
                             transform=axf.get_yaxis_transform(),
                             fontsize=7.5, color=C_LONG_SIG, va="bottom", ha="left",
                             zorder=6, bbox=box)
                else:
                    axf.axhline(sv, color=C_SHORT_SIG, lw=0.9, ls="--", alpha=0.85, zorder=3)
                    axf.text(0.018, lv, f"多头门槛 {lv:+.1f}",
                             transform=axf.get_yaxis_transform(),
                             fontsize=7.5, color=C_LONG_SIG, va="bottom", ha="left",
                             zorder=6, bbox=box)
                    axf.text(0.018, sv, f"空头门槛 {sv:+.1f}",
                             transform=axf.get_yaxis_transform(),
                             fontsize=7.5, color=C_SHORT_SIG, va="top", ha="left",
                             zorder=6, bbox=box)
            elif cfg is not None:
                for lv, col in ((cfg.entry_z, C_LONG_SIG), (-cfg.entry_z, C_SHORT_SIG)):
                    axf.axhline(lv, color=col, lw=0.9, ls="--", alpha=0.8, zorder=3)
                # 触发模式下离场阈值作用在**触发强度**上，不是这条分数轴 ——
                # 在这儿画一根虚线会让人以为「分数跌破它就平仓」，而实际平仓看的是
                # 突破强度有没有回落。宁可不画，也别画一根错的
                if str(getattr(cfg, "sample_mode", "") or "") != "trigger":
                    # 用 set 去重：exit_z = 0 时 ±0 是同一条线，画两遍会让
                    # 标签叠成重影
                    for lv in sorted({cfg.exit_z, -cfg.exit_z}):
                        axf.axhline(lv, color=C_MUTED, lw=0.7, ls=":", alpha=0.7, zorder=2)
                        # 离场阈值现在能取负，±1.0 两条淡点线在图上几乎分不清哪条
                        # 管出场；而且负阈值下它和进场线可能正好重合（进场 1.0 /
                        # 离场 -1.0 时就是同两条线）。标出来才看得出「这个位置
                        # 既是进场线也是离场线」
                        axf.text(0.988, lv, f"离场 {lv:+.1f}",
                                 transform=axf.get_yaxis_transform(),
                                 fontsize=7, color=C_MUTED, va="bottom",
                                 ha="right", zorder=6)
            axf.axhline(0.0, color="#cbd5e1", lw=0.7, zorder=2)
            axf.set_ylabel("因子分", fontsize=8, color=C_MUTED, rotation=0, labelpad=14)
            axf.grid(True, color=C_GRID, lw=0.5, alpha=0.7)
            axf.set_axisbelow(True)
            axf.set_xlim(-1, len(view))

        # 坐标轴
        ax.set_xlim(-1, len(view))
        # 上下留 8%：开仓三角在 low/high 外面 2.8%，它旁边的「几手」还要再往外
        # 一层，留 6% 正好把字顶到框外，看着像被裁掉了
        pad = (h.max() - l.min()) * 0.08
        ax.set_ylim(l.min() - pad, h.max() + pad)
        ax.grid(True, color=C_GRID, lw=0.6, ls="-", alpha=0.9)
        ax.set_axisbelow(True)
        axv.grid(True, color=C_GRID, lw=0.5, alpha=0.7)
        axv.set_axisbelow(True)

        all_axes = [ax, axv] + ([axf] if axf is not None else [])
        for a in all_axes:
            for spine in ("top", "right"):
                a.spines[spine].set_visible(False)
            for spine in ("left", "bottom"):
                a.spines[spine].set_color("#cbd5e1")
            a.tick_params(colors=C_MUTED, labelsize=9, length=3)
        for a in all_axes[:-1]:
            a.tick_params(labelbottom=False)

        # x 轴日期刻度放在最下面那根轴上。格式跟着可视跨度走：180 根 5 分钟
        # 只有两天半，一律写「年-月」会变成十个一模一样的标签。
        bottom_ax = all_axes[-1]
        n_ticks = min(10, max(4, len(view) // 60))
        tick_pos = np.linspace(0, len(view) - 1, n_ticks).astype(int)
        span_s = (view.index[-1] - view.index[0]).total_seconds()
        if span_s <= 2 * 86400:
            fmt = "%m-%d %H:%M"
        elif span_s <= 150 * 86400:
            fmt = "%m-%d"
        else:
            fmt = "%Y-%m"
        bottom_ax.set_xticks(tick_pos)
        bottom_ax.set_xticklabels(
            [view.index[i].strftime(fmt) for i in tick_pos],
            rotation=0, fontsize=9,
        )

        handles, labels = ax.get_legend_handles_labels()
        if handles:
            # 排成一行：开多/平多/开空/平空 四项加两条均线，两行会挡住左上角的 K 线
            ax.legend(loc="upper left", frameon=True, framealpha=0.92,
                      edgecolor="#e2e8f0", fontsize=8.5, ncol=len(handles),
                      handletextpad=0.4, columnspacing=1.1)
        ax.set_ylabel(self.ctx.price_note, fontsize=9, color=C_MUTED)

        # ---- 十字光标 ----
        # 图元建好就常驻（初始不可见），鼠标移动只改坐标不重建 —— 重建一次
        # 5000 根 K 线的图元要几百毫秒，跟着鼠标走会卡成幻灯片。
        self._k_axes = all_axes
        self._k_bars = view
        self._k_cross_v = [
            a.axvline(0, color="#64748b", lw=0.7, alpha=0.7, zorder=9, visible=False)
            for a in all_axes
        ]
        self._k_cross_h = ax.axhline(
            float(c[0]), color="#64748b", lw=0.7, alpha=0.7, zorder=9, visible=False
        )
        # 压在「最新价」那个色块下面一行：两者都在右上角，贴太近会互相盖住
        # 光标信息框的锚点。**默认贴左上角**（用户 2026-12-10：「透明框在右边，
        # 而最新 k 线通常在右边，会挡住最新 k 线的图形」）——实时看盘时人盯的
        # 就是最右边那几根，框压在右上角等于把要看的东西盖住。
        # 落到左侧还有个好处：价格轴在左，人眼从轴往右扫，框先出现、不挡读价。
        # 光标跑到左半边时再翻到右边（见 `_show_cross` 里的 `_k_tip_side`），
        # 免得「框盖住正在看的那一根」这种事换个方向又发生一遍。
        self._k_tip = ax.text(
            0.012, 0.985, "", transform=ax.transAxes, ha="left", va="top",
            fontsize=8.5, color="#e2e8f0", linespacing=1.5, zorder=10,
            bbox=dict(boxstyle="round,pad=0.42", fc="#0f172a", ec="#475569", alpha=0.78),
        )
        self._k_tip_side = "left"
        self._k_tip.set_visible(False)
        self._k_hover = -1
        if self._k_cross:
            self._show_cross(len(view) - 1, draw=False)

        # 标题信息
        name = item["name"]
        exch = item["exchange"]
        exch_cn = EXCHANGE_CN.get(exch, exch)
        head = f"{sym}  {name}" + (f"（{exch_cn}）" if exch else "")
        # 「当前状态」永远指最新一根，不是窗口最后一根——否则滚到历史位置时
        # 标题会跟着变，看着像当前真的空仓了。
        # 状态取**交易记录还原出来的持仓**（`pos_all`），和图上底色/三角同源；
        # 原来取 `signal` 平移一根的版本在 K 线内策略上会晚一根。
        state = {1: "多头持仓", -1: "空头持仓"}.get(int(pos_all[-1]), "空仓")
        # 最后一根收盘又出了新信号时，仓位还没变（要等下一根开盘），
        # 但人看着图会问「那现在到底算什么」，所以把待执行的动作写出来。
        # 只做多模式下 `raw_sig` 已经裁过，不会写出「下一根开盘开空」。
        pend = int(raw_sig[-1]) if len(raw_sig) else 0
        if pend != int(pos_all[-1]):
            state += "（下一根开盘" + {1: "开多", -1: "开空"}.get(pend, "平仓") + "）"
        period = self.period
        plabel = "" if tqdata.is_daily(period) else f" · {PERIOD_LABEL.get(period, period)}"
        tail = "" if self.bars_only else f"   ·   当前状态：{state}"
        # 日线口径的 index 是当日 00:00，把时分写出来只会让标题多出两个没意义的
        # 零；2 日 / 周线同理（它们的 index 也是收盘那天）
        span = (f"{view.index[0]:%Y-%m-%d} ~ {view.index[-1]:%Y-%m-%d}"
                if tqdata.is_daily(period) else
                f"{view.index[0]:%Y-%m-%d %H:%M} ~ {view.index[-1]:%Y-%m-%d %H:%M}")
        # 🔴 这份结果**用到哪根 bar 为止**。回测取数有三条来源（本地库 / 借会话
        # 补数 / 内存实时帧，见 `DataStore._with_live_tail`），窗口不一定停在最新
        # —— 不写出来，就又会出「实盘 09:00 已平、回测还显示持空」那种对不上，
        # 而每次都得倒查库尾才能确定（2026-12-03 玉米）。
        dlast = view_all.index[-1]
        note_to = (f"{dlast:%m-%d}" if tqdata.is_daily(period)
                   else f"{dlast:%m-%d %H:%M}")
        # 窗口没停在最新才提示，停在最新时 span 的右端已经说明了同一件事
        data_note = "" if dlast == view.index[-1] else f"   ·   数据到 {note_to}"
        ax.set_title(
            f"{head}{plabel}   ·   {spec_label}   ·   {span}{data_note}{tail}",
            fontsize=11.5, color=C_TEXT, loc="left", pad=10,
        )
        if self.bars_only:
            source = "合约原始价（不复权，只够看图）"
        elif self.market == "us":
            source = "东方财富后复权"
        elif tqdata.is_multiday(period):
            # 合成周期按底料标注：2d/1w ← Tushare 日线、2d_tq/1w_tq ← 天勤日线。
            # 写错会让用户拿它和「日线」逐根对，对不上还以为复权算错了
            base = tqdata.MULTIDAY_BASE[period]
            source = ("天勤前复权（由天勤日线合成）" if base == "1d_tq"
                      else "Tushare 换月前复权（由日线合成）")
        elif period == PERIOD_1D:
            source = "Tushare 换月前复权"
        else:
            src = tqdata.PERIODS.get(period, (period, 1))
            merged = f"（由 {src[0]} × {src[1]} 合并）" if src[1] > 1 else ""
            source = f"天勤换月前复权{merged}"
        shown = f"{start + 1:,}–{start + win:,}"
        # 间隔异常放在**最前面**：这是「图看着不对」的第一解释，藏在末尾没人读
        warn = f"{self._k_spacing} · " if self._k_spacing else ""
        self.lbl_chart_title.setText(
            f"{warn}全历史 {len(self.df):,} 根 · 当前显示第 {shown} 根"
            f"（窗口 {win:,} 根）· 滚轮缩放 / 拖下方滚动条看历史 · {source}"
        )

        self._sync_kline_scrollbar()
        # 不用再手动 draw()：退出 frozen() 临界区时会同步补画一帧，
        # 那样能保证「重建完成」和「绘制」之间不会插进别的重绘。

    # ---------------------------------------------------------- 十字光标

    def _signal_notes(self) -> dict:
        """每根 bar 上发生的开平动作，给十字光标的信息框用。

        直接读 `self.trades` 而不是重新从 signal 推：手数、成交价只有成交记录里
        才有，从 signal 只能推出方向，还得再猜一次手数。
        """
        notes: dict = {}
        with_name = self.kind == "portfolio"
        for name, t in self._k_trades():
            who = f"{name} " if with_name else ""
            side = "多" if t.direction > 0 else "空"
            lots = f" {_lots_text(t.lots)} 手" if t.lots > 0 else ""
            notes.setdefault(t.entry_date, []).append(
                f"{who}开{side} @{t.entry_price:,.2f}{lots}"
            )
            if not t.open_position:
                notes.setdefault(t.exit_date, []).append(
                    f"{who}平{side} @{t.exit_price:,.2f}{lots}"
                )
        return notes

    def _on_kline_click(self, ev) -> None:
        """双击开/关十字光标。

        🔴 兜底要**宽**（2026-12-10 用户报「双击没法显示十字线和透明框」）：
        原来只有 `ev.dblclick` 为真且 `ev.inaxes in self._k_axes` 才认，而
        `self._k_axes` 是**上一次成功渲染**时建的列表 —— 重画被 `_defer_draw`
        推迟、或渲染中途出过错，它就可能是空的/旧的，双击从此静默失效，
        而且没有任何日志可查（用户只看到"双击没反应"）。

        现在：`inaxes` 认不出时退回「画布里有这张图」这个更宽的判据；真出错
        就写一行日志，别让交互功能悄悄失效。
        """
        if not getattr(ev, "dblclick", False):
            return
        axes = ev.inaxes
        ok = axes in self._k_axes if self._k_axes else (axes is not None)
        if not ok:
            # 双击落在图外（坐标轴边距、图例）时不算 —— 那是误触
            if axes is None:
                return
            # 但在图内却认不出：说明 `_k_axes` 过期了，就地重建一次再放行，
            # 不要因此让双击整个失效
            try:
                self._k_axes = list(self.canvas_k.fig.axes)
            except Exception:                    # noqa: BLE001
                pass
            if axes not in self._k_axes:
                return
        self._k_cross = not self._k_cross
        if self._k_cross and ev.xdata is not None:
            try:
                self._show_cross(int(round(ev.xdata)))
            except Exception as exc:              # noqa: BLE001 - Qt 回调不能抛
                # PySide6 里虚方法冒异常会 qFatal 直接把程序带走；而这里只是
                # 「画一根十字线」，赔上整个交易终端不值。写一行状态让人知道。
                traceback.print_exc()
                self.status.emit(f"十字光标绘制失败：{type(exc).__name__}: {exc}")
        else:
            self._hide_cross()

    def _on_kline_move(self, ev) -> None:
        if not self._k_cross or ev.inaxes not in self._k_axes or ev.xdata is None:
            return
        self._show_cross(int(round(ev.xdata)))

    def _on_kline_leave(self, _ev) -> None:
        if self._k_cross:
            self._hide_cross()

    def _show_cross(self, i: int, draw: bool = True) -> None:
        view = self._k_bars
        if view is None or not len(view):
            return
        i = max(0, min(len(view) - 1, int(i)))
        # 🔴 短路只在「光标本来就亮着、且还是同一根」时才成立（2026-12-10）。
        # 原来只判 `i == self._k_hover`：双击时光标刚从隐藏翻成可见，而
        # `_k_hover` 可能还残留着同一个下标（鼠标划过、或 `_hide_cross` 没被
        # 调用）⇒ 这里直接 return，十字线和透明框都不出来，界面上就是
        # 「双击没反应」。鼠标横扫的节流目的是省重画，不是省「让它可见」。
        if (draw and self._k_hover == i
                and any(bool(getattr(l, "get_visible", lambda: False)())
                        for l in self._k_cross_v)):
            return              # 同一根且已经亮着，不重画
        self._k_hover = i
        for ln in self._k_cross_v:
            ln.set_xdata([i, i])
            ln.set_visible(True)
        if self._k_cross_h is not None:
            self._k_cross_h.set_ydata([float(view["close"].iloc[i])] * 2)
            self._k_cross_h.set_visible(True)
        if self._k_tip is not None:
            self._k_tip.set_text(self._bar_text(i))
            self._k_tip_side = self._place_tip(i, len(view))
            self._k_tip.set_visible(True)
        if draw:
            self.canvas_k.draw_idle()

    def _place_tip(self, i: int, n: int) -> str:
        """把信息框挪到**光标对面那一侧**，别盖住正在看的那一根。

        用户 2026-12-10：「透明框的位置在右边，而最新 k 线的位置通常在右边，
        这样会挡住最新 k 线的图形」。

        规则很简单但够用：
          · 光标落在右半边（≥60%）⇒ 框贴左     ← 日常看盘就是这个位置
          · 光标落在左半边        ⇒ 框贴右
          · 中间一段维持原状（左），避免在 50% 附近抖动得像抽筋

        阈值取 0.6 不是 0.5：实时盯盘时光标几乎总在右侧 20% 以内，用 0.5 会在
        「稍微往中间拖一点」时来回翻面。0.6 给中间留出缓冲，翻面次数少一半。

        返回实际停靠侧（"left" / "right"），调用方记下来，下次同样的侧不必重设 ——
        `set_position` 会标脏、触发一帧重排，鼠标横扫时那是每秒几十次的白活。
        """
        frac = (i / max(1, n - 1)) if n > 1 else 1.0
        want = "left" if frac >= 0.6 else "right"
        if want == getattr(self, "_k_tip_side", "left"):
            return want
        try:
            if want == "left":
                self._k_tip.set_position((0.012, 0.985))
                self._k_tip.set_horizontalalignment("left")
            else:
                self._k_tip.set_position((0.988, 0.985))
                self._k_tip.set_horizontalalignment("right")
        except Exception:                    # noqa: BLE001 - 挪不动就留在原处
            pass
        return want

    def _hide_cross(self) -> None:
        self._k_hover = -1
        for ln in self._k_cross_v:
            ln.set_visible(False)
        if self._k_cross_h is not None:
            self._k_cross_h.set_visible(False)
        if self._k_tip is not None:
            self._k_tip.set_visible(False)
        self.canvas_k.draw_idle()

    def _bar_text(self, i: int) -> str:
        """一根 K 线的读数：时间、开高低收、涨跌幅、量、因子分，外加这一根上的信号。"""
        view = self._k_bars
        row = view.iloc[i]
        ts = view.index[i]
        fmt = "%Y-%m-%d" if tqdata.is_daily(self.period) else "%Y-%m-%d %H:%M"
        o, h, l, c = (float(row[k]) for k in ("open", "high", "low", "close"))
        pct = (c / o - 1.0) * 100.0 if o else 0.0
        lines = [ts.strftime(fmt)]
        lines.append(f"开 {o:,.2f}　高 {h:,.2f}")
        lines.append(f"低 {l:,.2f}　收 {c:,.2f}　{pct:+.2f}%")
        vol = float(row.get("volume", 0) or 0)
        if vol > 0:
            lines.append(f"量 {vol / 1e4:,.1f} 万")
        # 因子分：这一根策略实际拿到的分数（单因子 = 该因子，多因子 = 合成，
        # 机器学习 = 标准化后的预测）。图上那条分数曲线看趋势，具体数值只能
        # 靠这里读 —— 想看「这根到底过没过阈值」不用再目测
        sc = self._k_score
        if sc is not None and i < len(sc):
            v = float(sc[i])
            if np.isfinite(v):
                lines.append(f"因子分 {v:+.2f}")
        # 日频宏观因子（汇率 / 美元指数 / 美债）把「取自哪一天」写在光标上。
        # 这类值日内恒定、图上是一条台阶，看不出台阶是从哪一行搬来的；
        # 「这根用的是 D 还是 D−1」只能靠日期回答（2026-11-20 用户问的就是这个）。
        # 取数口径与回测同一个函数（`factors_macro.asof_row`），不会各说一套。
        for key in (self.selected_keys or []):
            code = str(key).split("@")[0]
            if not code.startswith("macro_"):
                continue
            code = code[len("macro_"):]
            lab = factors_macro._LABEL.get(code)
            if not lab:
                continue
            try:
                # 🔴 变量名不能叫 `row`（2026-12-10 现场：双击报
                # `'Timestamp' object has no attribute 'index'`）。上面那个 `row`
                # 是 `view.iloc[i]` 的**整行 K 线**，后面 `_k_factor_lines(row, ts)`
                # 还要按列名读 `f_<因子id>`；这里一旦覆盖成 asof 的日期，
                # 整个透明框就废了 —— 而且只在「配了宏观因子」时才复现。
                #
                # 🔴 **必须传 `self.df`**（2026-12-11 现场：IC 日线 bar 是 12-02，
                # 光标却写「取自 2026-11-30」，而 12-01 才是它前一天）。不传 df
                # 就只能拿日线的 00:00 当日线基准，`avail_hour=8` 一减落到
                # **前天 16:00** ⇒ 报出来的日期比实际取数早一天。
                # 取值路径（`_make`）一直传 df，所以是"报错日期"不是"取错值"，
                # 但用户照这个日期判断对错，等于给了假证据。
                asof_day = factors_macro.asof_row(code, ts, df=self.df)
            except Exception:  # noqa: BLE001 - 光标不该因为查日期而报错
                continue
            if asof_day is not None and not pd.isna(asof_day):
                lines.append(f"{lab} 取自 {asof_day:%Y-%m-%d}")
        # 逐因子明细：分数 / 权重 / 正用还是反用（2026-12-10 用户要求）。
        # 光标上只给「综合分」看不出这一根到底是哪几个因子在推；调参时最想知道的
        # 正是「这根 mom_20 是 +1.8，权重 1.0、正用」这种明细。
        lines.extend(self._k_factor_lines(row, ts))
        for note in self._k_notes.get(ts, []) or []:
            lines.append(note)
        lines.extend(self._k_aux_debug(row, ts))
        return "\n".join(lines)

    def _k_aux_debug(self, row, ts) -> list[str]:
        """`CHANQUANT_AUXDBG=1` 时在光标框末尾打 aux 诊断（2026-12-11）。

        为什么加它：查看回测里补数段的期权/展期因子反复显示 NaN，进程内复现
        却是通的 —— 说明差异在**用户那个进程里的帧**，不在代码逻辑。与其继续
        猜，不如把「这一根上 raw 值到底有没有、`f_`/`s_` 列在不在、柱子里有没有
        aux 原始列」直接写到光标框上，一张截图就能定位。

        默认关（不加环境变量时返回空表），不影响日常。
        """
        import os as _os

        if not str(_os.environ.get("CHANQUANT_AUXDBG", "")).strip() in ("1", "true"):
            return []
        keys = [str(k) for k in (self.selected_keys or []) if str(k)]
        aux_raw = [c for c in ("pcr", "iv_near", "iv_next", "skew", "curv",
                               "c1_close", "c2_close", "roll_intra")
                   if c in getattr(row, "index", [])]
        out = [f"—— aux 诊断 {ts} ——"]
        for c in aux_raw:
            v = row.get(c)
            out.append(f"raw {c} = {'NaN' if pd.isna(v) else f'{float(v):.6g}'}")
        for k in keys:
            bits = []
            for pref in ("s_", "f_"):
                col = f"{pref}{k}"
                if col in row.index:
                    v = row.get(col)
                    bits.append(f"{col}={'NaN' if pd.isna(v) else f'{float(v):+.4f}'}")
                else:
                    bits.append(f"{col}=缺列")
            out.append(" ".join(bits))
        return out

    def _k_factor_lines(self, row, ts) -> list[str]:
        """这一根上**策略用到的每个因子**：分数 / 权重 / 正反用。

        数据从哪来：
          · 分数 —— `df` 里的 `f_<因子实例 id>` 列（`ScorePack.raw`，和合成
            综合分用的是同一份标准化值，不是另算一遍）
          · 权重 —— `factor_cfg.weight_of(key)`（自定权重才有意义，其余口径返回 1.0）
          · 正反 —— `factor_cfg.is_reversed(key)`（按实例 id 先查、退回纯键，
            和周线那一份是不是一起反了的口径完全一致）

        没有值的写 `NaN`（用户明确要求），不要留空 —— 空着看不出「没算」还是
        「这段没数据」，而这两个的处理方式完全不同。

        🔴 只列**策略真正用到的**因子：`selected_keys` 才是当前配置的因子集。
        因子分析页那 200 个候选因子不能都塞进光标框 —— 那是另一页的事。
        """
        keys = [str(k) for k in (self.selected_keys or []) if str(k)]
        if not keys:
            return []
        cfg = self.factor_cfg
        out: list[str] = []
        # 按当前配置逐条查。`row` 是这一根 bar 的 Series，缺列就写 NaN，
        # 绝不能在这里 `.get()` 出一个 0 冒充「因子值为 0」
        #
        # 🔴 读 **`s_`（按策略口径标准化后的值）不是 `f_`（原始值）**
        # （2026-12-10 用户报「所有因子分都是正数，可综合分是负的」）。
        # `f_` 存的是原始量 —— vol_20 是波动率 0.03、illq 是流动性 1.12、
        # atr_pct 是振幅 —— **天然非负**，所以光标上永远带 `+`，而综合分是
        # 标准化后加权（有正有负），两者不在一个量纲上，并排看必然矛盾。
        #
        # 🔴 `s_` 的**口径跟着策略本身走**，不是写死 z-score：`FactorConfig`
        # 允许给每个因子单独指定 `z` 或 `rank`（分位），`pack.fmat` 就是按
        # `cfg.method_for(实例id)` 算的。这里原样读那列，再按实际口径标注，
        # 让人一眼知道这个数是「几倍标准差」还是「分位百分位」。
        for key in keys:
            v = float("nan")
            used = ""
            # 🔴 列名用**字面量**，不引用 `fstrat.FCOL_STD` 那组常量（2026-12-11）：
            # 回退到 0c4bf5b 之后 `factor_strategy` 里没有那两个常量了，而这段
            # 代码是新版带过来的 —— 双击光标时抛
            # `AttributeError: module 'ttrade.factor_strategy' has no attribute
            # 'FCOL_STD'`，整条 `_show_cross` 被 except 吞掉，界面上就是
            # 「双击没反应」。
            #
            # 🔴 优先读 `s_`（**标准化后**的值 = 参与合成综合分的那个数），
            # 再退 `f_`（原始量）。2026-12-11 用户在光标框里看到
            # 「布林带宽 1 分位 / 波动率突破 1 分位 / 日内区间 4 分位」——
            # 全是极小值，因为 `f_` 存的是 `pack.raw` 原始量（0.03、1.12…），
            # 不是标准化后的 z / 分位。两者的量纲完全不同，混着看必然矛盾。
            for pref in ("s_", "f_", "f_std_", "f_raw_"):
                col = f"{pref}{key}"
                if col in row.index:
                    try:
                        v = float(row[col])
                    except (TypeError, ValueError):
                        v = float("nan")
                    used = pref
                    break
            v_txt = "NaN" if not np.isfinite(v) else f"{v:+.2f}"
            w_txt = ""
            rev_txt = ""
            if cfg is not None:
                # 权重只有在「自定权重」口径下才有意义。其余口径（等权 / 滚动 IC /
                # 因子与 / 因子或）根本没有「每个因子的权重」这回事，一律写 1.0
                # 只会让人以为「都是 1 倍权重」—— 那和等权是一回事，但 IC 加权
                # 明明在按 IC 调，写 1.0 就是假信息。所以这里按口径分开说。
                mode = str(getattr(cfg, "weight_mode", "") or "equal").lower()
                if mode == "custom":
                    try:
                        w_txt = f"  w={float(cfg.weight_of(key)):g}"
                    except Exception:       # noqa: BLE001
                        w_txt = "  w=NaN"
                elif mode == "ic":
                    w_txt = "  w=IC"
                elif mode in ("and", "or"):
                    w_txt = f"  {mode.upper()}"
                # equal：不写 —— 等权是默认，写出来只是噪音
                try:
                    rev = bool(cfg.is_reversed(key))
                    rev_txt = "  反用" if rev else "  正用"
                    # 反用的因子，进综合分时**符号要翻**。只写「+0.39 反用」
                    # 很容易读成「它贡献了 +0.39」—— 实际贡献是 −0.39。
                    # 这里把翻完之后的贡献也标出来，省得自己脑内取反。
                    if rev and np.isfinite(v):
                        rev_txt += f"（贡献 {-v:+.2f}）"
                except Exception:           # noqa: BLE001
                    rev_txt = ""
            # 口径标注：这个数是「几倍标准差」还是「分位百分位」，由策略自己
            # 决定（`FactorConfig.method_for`，每个因子可以不同）。不写出来，
            # 看到 +0.38 和 +38 会以为是同一个量纲的两种精度。
            unit_txt = ""
            if used in ("s_", "f_", "f_std_") and cfg is not None:
                try:
                    m = str(cfg.method_for(key) or "z").lower()
                    unit_txt = " σ" if m == "z" else (" 分位" if m == "rank" else "")
                except Exception:           # noqa: BLE001
                    unit_txt = ""
            out.append(f"{_short_factor(key)} {v_txt}{unit_txt}{w_txt}{rev_txt}")
        if out:
            # 和上面那几行隔开，一眼能看出这是「因子明细」而不是又一条行情读数
            out.insert(0, "— 因子（分/w/方向）—")
        return out

    # ---------------------------------------------------------- 窗口滚动 / 缩放

    def _sync_kline_scrollbar(self) -> None:
        """让滚动条的范围跟上当前数据量与窗口大小。

        数据比窗口还短时直接隐藏——一根能滚的余地都没有，留着只会让人以为坏了。
        """
        total, win = self._k_total, self._k_win
        sb = getattr(self, "sb_kline", None)
        if sb is None:
            return
        if total <= win:
            sb.setVisible(False)
            return
        sb.setVisible(True)
        sb.blockSignals(True)   # 避免 setValue 反过来触发一次重绘
        sb.setRange(0, total - win)
        sb.setPageStep(win)
        sb.setSingleStep(max(1, win // 10))
        sb.setValue(self._k_start)
        sb.blockSignals(False)

    def _on_kline_scroll(self, value: int) -> None:
        if self._k_view is None or value == self._k_start:
            return
        self._k_start = int(value)
        self._request_kline_redraw()

    def _request_kline_redraw(self) -> None:
        """节流重绘：间隔内只留一个待办，到点补画最终位置。

        拖滚动条时 valueChanged 一秒能来几十次，每次都重建图元会堆死事件队列。
        节流后每秒最多画 K_REDRAW_GAP 帧，而且松手时一定会补最后一帧——
        不能只有防抖，否则快速拖完停住，画面会停在中间某一帧上。
        """
        now = time.monotonic()
        gap = now - self._k_last_draw
        if gap >= K_REDRAW_GAP:
            self._k_pending = False
            self._k_last_draw = now
            self._render_kline()
            return
        self._k_pending = True
        self._k_redraw_timer.start(int((K_REDRAW_GAP - gap) * 1000) + 5)

    def _flush_kline_redraw(self) -> None:
        if not self._k_pending:
            return
        self._k_pending = False
        self._k_last_draw = time.monotonic()
        self._render_kline()

    def _on_kline_wheel(self, event) -> None:
        """滚轮缩放：改变窗口根数，并以鼠标所在位置为锚点保持不漂移。"""
        if self._k_view is None or self._k_total <= 0:
            return
        if event.inaxes is None:
            return
        old_win = self._k_win
        step = 0.8 if event.button == "up" else 1.25
        new_win = int(round(old_win * step))
        new_win = max(K_WIN_MIN, min(self._k_total, new_win))
        if new_win == old_win:
            return

        anchor = event.xdata if event.xdata is not None else (self._k_start + old_win / 2)
        ratio = (anchor - self._k_start) / max(old_win, 1)
        self._k_win = new_win
        self._k_start = int(round(anchor - ratio * new_win))
        self._k_start = max(0, min(self._k_total - new_win, self._k_start))
        # 滚轮频率低，直接画，保证每格都有即时反馈
        self._k_last_draw = time.monotonic()
        self._k_pending = False
        self._render_kline()

    # ---------------------------------------------------------- 绩效图

    def _draw_perf(self) -> None:
        """绩效页重建，同样走 frozen() 临界区。"""
        if self.res is None:
            return
        if self._defer_draw(self.canvas_p, self._draw_perf):
            return
        with self.canvas_p.frozen():
            self._draw_perf_impl()

    def _draw_perf_impl(self) -> None:
        res, bh = (self._perf_res() or self.res), self.bh
        fig = self.canvas_p.fresh()
        gs = fig.add_gridspec(
            2, 1, height_ratios=[3.0, 1.0], hspace=0.12,
            left=0.085, right=0.975, top=0.93, bottom=0.085,
        )
        ax = fig.add_subplot(gs[0])
        ax2 = fig.add_subplot(gs[1], sharex=ax)

        eq_s = res.equity / res.equity.iloc[0]
        if bh is not None:
            eq_b = bh.equity / bh.equity.iloc[0]
            ax.plot(eq_b.index, eq_b.values, color=C_BH, lw=1.5, label="买入持有")
        ax.plot(eq_s.index, eq_s.values, color=C_STRAT, lw=1.7,
                label=self._perf_name(res))
        ax.fill_between(eq_s.index, 1, eq_s.values,
                        where=eq_s.values >= 1, color=C_STRAT, alpha=0.06)
        ax.fill_between(eq_s.index, 1, eq_s.values,
                        where=eq_s.values < 1, color="#dc2626", alpha=0.06)
        ax.axhline(1.0, color="#cbd5e1", lw=0.8, ls="--")
        # 纵轴口径由页首那个下拉框决定，默认线性。
        # 但「选了对数」不等于「画得成对数」：权益可能被亏穿成负数（回测不再
        # 强平，见 `backtest.run_backtest`），负数在对数轴上没有位置，matplotlib
        # 会把这一段直接丢掉，曲线看着像「亏光那天就停了」—— 又变回强平的效果。
        # 所以先验一遍有没有非正值，有就退回线性，并在图上写明原因
        positive = _all_positive(eq_s) and (bh is None or _all_positive(eq_b))
        want_log = bool(getattr(self, "_yscale_log", False))
        use_log = want_log and positive
        if use_log:
            ax.set_yscale("log")
        ax.set_ylabel("净值（对数）" if use_log else "净值", fontsize=9, color=C_MUTED)
        self._set_log_available(positive)
        if want_log and not positive:
            # 摆在标题那一行的右端（坐标框上方），不和曲线抢地方 —— 曲线往下
            # 走到负数时右下角正好是它路过的地方
            ax.text(
                1.0, 1.015,
                "净值里出现过 ≤ 0 的点，对数轴画不出来 → 已按线性显示",
                transform=ax.transAxes, ha="right", va="bottom",
                fontsize=8, color="#b45309",
            )
        if bh is not None:
            title = "策略 vs 买入持有 · 资金曲线"
        elif self._leg_picked():
            # 切到某一条腿之后画的是它自己的曲线，标题还写「组合资金曲线（等权）」
            # 会让人以为整条组合换了个形状
            title = f"{self._perf_name(res)} · 资金曲线"
        else:
            title = "组合资金曲线（等权）"
        ax.set_title(title, fontsize=11.5, loc="left", color=C_TEXT, pad=8)
        ax.grid(True, color=C_GRID, lw=0.6, alpha=0.9)
        ax.set_axisbelow(True)
        ax.legend(loc="upper left", frameon=False, fontsize=9)
        # 对数轴上如果数据没跨一个数量级，可见刻度全是 minor，而 matplotlib 给
        # minor 的默认格式是「2 × 10⁰」这种科学计数法 —— 净值 1.6 被写成 1.6×10⁰，
        # 一眼看不出是多少。major 和 minor 都换成普通数字。
        plain = FuncFormatter(lambda v, _: f"{v:g}")
        ax.yaxis.set_major_formatter(plain)
        ax.yaxis.set_minor_formatter(plain)
        ax.tick_params(labelbottom=False, colors=C_MUTED, labelsize=9)

        # 回撤以**本金**为分母（和绩效表那行「最大回撤」同一口径）
        dd_s = drawdown_series(res.equity, res.metrics.get("initial_cash")) * 100
        if bh is not None:
            dd_b = drawdown_series(bh.equity, bh.metrics.get("initial_cash")) * 100
            # 基准是「一次买满、一直拿着」：持仓市值可以是本金的几十倍，回撤
            # 按本金一算就是几千个百分点，画进来会把策略那条压成平线。超出
            # 一个数量级就只在图例里报个数，不画
            if abs(float(dd_b.min())) <= max(abs(float(dd_s.min())) * 3.0, 30.0):
                ax2.fill_between(dd_b.index, dd_b.values, 0,
                                 color=C_BH, alpha=0.35, label="持有回撤")
            else:
                ax2.plot([], [], lw=6, alpha=0.35, color=C_BH,
                         label=f"持有回撤 {float(dd_b.min()):.0f}%（超出坐标范围，未入图）")
        ax2.fill_between(dd_s.index, dd_s.values, 0, color=C_STRAT, alpha=0.45, label="策略回撤")
        ax2.set_ylabel("回撤 %", fontsize=9, color=C_MUTED)
        ax2.grid(True, color=C_GRID, lw=0.5, alpha=0.7)
        ax2.set_axisbelow(True)
        ax2.legend(loc="lower left", frameon=False, fontsize=8, ncol=2)
        ax2.yaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{v:.0f}%"))
        ax2.tick_params(colors=C_MUTED, labelsize=9)

        ax.xaxis.set_major_locator(AutoDateLocator(maxticks=8))
        ax2.xaxis.set_major_formatter(DateFormatter("%Y"))
        for a in (ax, ax2):
            for spine in ("top", "right"):
                a.spines[spine].set_visible(False)
            for spine in ("left", "bottom"):
                a.spines[spine].set_color("#cbd5e1")
        for lbl in ax2.get_xticklabels():
            lbl.set_rotation(0)

    # ---------------------------------------------------------- 指标

    def _update_metrics(self) -> None:
        if self.res is None:
            return
        m = self.res.metrics
        b = self.bh.metrics if self.bh is not None else None
        card_cagr = getattr(self, "card_cagr", None)
        if card_cagr is not None:
            card_cagr.set_value(f"{m['cagr']*100:.1f}%", C_UP if m["cagr"] >= 0 else C_DOWN)
            self.card_dd.set_value(f"{m['max_dd']*100:.1f}%", "#ea580c")
            self.card_sharpe.set_value(
                # 权益亏穿过时夏普是 NaN（见 `backtest._metrics`），写「—」
                "—" if m["sharpe"] != m["sharpe"] else f"{m['sharpe']:.2f}",
                "#0f9d58" if m["sharpe"] >= 1
                else ("#1f2937" if m["sharpe"] >= 0.5 else "#ea580c"),
            )
            if b is not None:
                excess = m["cagr"] - b["cagr"]
                self.card_excess.set_value(
                    f"{excess*100:+.1f}%", "#0f9d58" if excess >= 0 else "#d92b2b"
                )
            else:
                self.card_excess.set_value("—", C_MUTED)

        dir_txt = ""
        if not self.long_only:
            dir_txt = (f" · 多头 {m['long_exposure']*100:.0f}% / 空头 {m['short_exposure']*100:.0f}%"
                       f" · 空头 {m['n_short']} 笔")
        self.status.emit(
            f"{m['n_trades']} 笔交易 · 胜率 {m['win_rate']*100:.0f}% · "
            f"仓位时间 {m['exposure']*100:.0f}% · "
            f"平均持仓 {hold_text(m['avg_bars'], self.period, self.ctx.bars_per_year)}{dir_txt}"
        )

    def _update_table(self) -> None:
        if self.res is None:
            return
        # 下拉框选中的是哪个品种，这张表就显示谁；默认「全部组合」
        res = self._perf_res() or self.res
        m = res.metrics
        b = self.bh.metrics if self.bh is not None else None
        if self.kind != "single":
            whole = res is self.res
            name = "组合" if whole else self._perf_name(res)
            self.table.setHorizontalHeaderItem(1, QTableWidgetItem(name))
            cap = getattr(self, "lbl_perf_cap", None)
            if cap is not None:
                noun = getattr(self.ctx, "leg_noun", "") or "品种"
                cap.setText("组合绩效指标" if whole
                            else f"{name} · 单{noun}绩效")

        def pct(x):
            # 亏穿过之后年化波动是 NaN（见 `backtest._metrics`）：写「—」，
            # 别让表格里出现「nan%」。老结果里没有的项（成本率）是 None，同理
            return "—" if x is None or x != x else f"{x*100:.2f}%"

        def num(x):
            return "—" if x != x else f"{x:.2f}"

        def ratio(x):
            """盈利因子 / 平均盈亏比这类「倍数」。

            一条亏损都没有时，`_metrics` 里给的是 999（哨兵值，用来表示
            「除数为 0」）。表里写 999.00 会被当成真算出来的倍数，写 ∞ 才对
            """
            if x is None or x != x:
                return "—"
            return "∞" if float(x) >= 999 else f"{float(x):.2f}"

        # 金额符号跟着市场走（美股 $ / 国内 ¥），见 `_money_unit`
        cur = _money_unit(self.market)[1]

        def money(x, dp=0):
            # 老结果 / 还没接成本口径的路径（早先存的报告）没有这一项，写「—」
            return "—" if x is None or x != x else f"{cur}{x:,.{dp}f}"

        rows = [
            # 本金摆在第一行：所有比例都是相对它的。单利框架下本金固定不变，
            # 「赚了 24 万」和「赚了 241%」说的是一件事，两个数得能对上
            ("本金", money(m.get("initial_cash")),
             money(b.get("initial_cash")) if b else "—", None),
            # 累计收益 = (期末权益 − 本金) ÷ 本金。交易记录里逐笔净额相加再除以
            # 本金，算出来是同一个数（自检里钉着这条）
            ("累计收益", pct(m["total_return"]), pct(b["total_return"]) if b else "—",
             None if b is None else m["total_return"] >= b["total_return"]),
            # 年化 = 累计收益 ÷ 年数。**单利**，没有 (1+累计)^(1/年数)−1 那一步：
            # 本金固定，赚到的钱并没有变成下一笔的仓位，按复利折年会低估
            ("年化收益（单利）", pct(m["cagr"]), pct(b["cagr"]) if b else "—",
             None if b is None else m["cagr"] >= b["cagr"]),
            # 回撤 = (权益 − 历史峰值) ÷ 本金。单利框架里本金是唯一的分母，
            # 和卡玛的分子（年化，相对本金）同一个基准；写成「相对峰值」的话，
            # 赚了一半之后同样的回落只会写出 −13%，回撤越赚越好看
            ("最大回撤（相对本金）", pct(m["max_dd"]), pct(b["max_dd"]) if b else "—",
             None if b is None else m["max_dd"] >= b["max_dd"]),
            ("夏普比率", num(m["sharpe"]), num(b["sharpe"]) if b else "—",
             None if b is None or m["sharpe"] != m["sharpe"] else m["sharpe"] >= b["sharpe"]),
            ("卡玛比率", num(m["calmar"]), num(b["calmar"]) if b else "—",
             None if b is None or m["calmar"] != m["calmar"] else m["calmar"] >= b["calmar"]),
            ("年化波动", pct(m["ann_vol"]), pct(b["ann_vol"]) if b else "—",
             None if b is None else m["ann_vol"] <= b["ann_vol"]),
            ("仓位时间占比", pct(m["exposure"]), "100.00%" if b else "—", None),
            ("　其中多头", pct(m["long_exposure"]), "100.00%" if b else "—", None),
            ("　其中空头", pct(m["short_exposure"]), "0.00%" if b else "—", None),
            # ---- 资金占用诊断（三列）----
            #
            # 「仓位时间占比」说的是**有时间**持仓，这三行说的是**有钱**压着。
            #
            # 口径：**每笔交易开仓时**的 |手数| × 开仓价 × 乘数 × 保证金率，取均值
            # —— 不是逐根 bar 的均值。逐根算会把空仓时间算进分母：日内策略一天
            # 只有两三根有仓，摊出来的「平均」只有本金的 1~2%，量的是「摊到每根
            # bar 用多少」，而不是「出手一次压多少」。用户要的是后者。
            #
            # 峰值是**逐根最大值**（持仓期间保证金跟结算价走，开仓那一刻通常不是
            # 最高点），所以和平均不是同一个口径，标签里写清楚。组合报告里峰值
            # 是各成分峰值之和 —— 那是上限，所以前面写「≤」
            ("平均开仓占用", money(m.get("avg_margin")), "—", None),
            ("峰值保证金占用（含持仓浮动）",
             ("≤" if m.get("peak_is_bound") else "") + money(m.get("peak_margin")),
             "—", None),
            ("资金利用率（平均开仓占用/本金）", pct(m.get("util")), "—", None),
            ("交易次数", f"{m['n_trades']}", "1" if b else "—", None),
            ("　多头 / 空头", f"{m['n_long']} / {m['n_short']}", "1 / 0" if b else "—", None),
            # 成本：手续费 + 滑点，已经扣在权益里了，这里单列出来回答「钱花在哪」。
            # 基准那一列也填上 —— 买入持有只开一次仓，两边的倍数关系一眼能看出
            # 换手到底吃掉了多少。
            # 「平均每笔成本」用**百分比**（成本 ÷ 成交额）而不是金额：金额随本金
            # 和手数一起变，两条不同资金的策略没法比；比例才是成本本身，也能直接
            # 对着成本档位看（3‱ 滑点 ≈ 0.03%）
            ("总成本", money(m.get("total_cost")),
             money(b.get("total_cost")) if b else "—", None),
            ("平均每笔成本（占成交额）", pct(m.get("cost_rate")),
             pct(b.get("cost_rate")) if b else "—", None),
            ("胜率", pct(m["win_rate"]), "—", None),
            # 「盈利因子」= 总盈利 ÷ 总亏损（Profit Factor）。原来这一行标的是
            # 「盈亏比」，但那不是盈亏比 —— 盈亏比（payoff）是「平均赚一笔 ÷
            # 平均亏一笔」，两者差一个胜率/败率。名字错了会让人按错的口径调参
            ("盈利因子（总盈利/总亏损）", ratio(m.get("profit_factor")), "—", None),
            # 补上平均盈亏比：盈利因子 = 胜率/(1−胜率) × 平均盈亏比，只看前一个
            # 分不清「六成胜率小赚」和「三成大赚」
            ("平均盈亏比（平均盈利/平均亏损）", ratio(m.get("payoff")), "—", None),
            ("平均每笔收益", pct(m["avg_trade"]), "—", None),
            ("平均持仓", hold_text(m["avg_bars"], self.period, self.ctx.bars_per_year), "—", None),
            ("最佳单笔", pct(m["best_trade"]), "—", None),
            ("最差单笔", pct(m["worst_trade"]), "—", None),
            ("期末资金", f"{cur}{m['final_equity']:,.0f}",
             f"{cur}{b['final_equity']:,.0f}" if b else "—",
             None if b is None else m["final_equity"] >= b["final_equity"]),
        ]

        self.table.setRowCount(len(rows))
        for i, (name, sv, bv, better) in enumerate(rows):
            it0 = QTableWidgetItem(name)
            it0.setForeground(QColor("#475569"))
            it1 = QTableWidgetItem(sv)
            it1.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            it1.setFont(QFont("Microsoft YaHei", 9, QFont.Bold))
            if better is True:
                it1.setForeground(QColor("#0f9d58"))
            elif better is False:
                it1.setForeground(QColor("#d92b2b"))
            self.table.setItem(i, 0, it0)
            self.table.setItem(i, 1, it1)
            if b is not None:
                it2 = QTableWidgetItem(bv)
                it2.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                it2.setForeground(QColor(C_MUTED))
                self.table.setItem(i, 2, it2)
            self.table.setRowHeight(i, 26)

    # ---------------------------------------------------------- 交易记录

    def _refresh_trades(self) -> None:
        """逐笔交易表。**全部列出**，不截断。

        曾经只显示最近 500 笔，理由是「再多人也不会一页页翻」。但组合报告里三条
        策略的起点差七年，890 笔里最早的 390 笔被砍掉之后，表格第一行落在 2023
        年，而资金曲线是从 2016 年开始的 —— 看起来像「早年的交易丢了」。逐笔明细
        本来就是要能对着曲线查的，少一段就等于不能查，宁可让人滚鼠标。
        """
        tbl = getattr(self, "tbl_trades", None)
        if tbl is None:
            return

        def money(x) -> str:
            """金额的写法：带符号、千分位、不写小数。

            逐笔金额从几十块到几百万都有，两位小数在窄列里只是噪音；要精确
            到分，把鼠标放到「收益」上，提示里给的是元、毛/净都有
            """
            v = float(x or 0.0)
            return "—" if v != v else f"{v:+,.0f}"

        # 按开仓时间排。单策略的 `res.trades` 是「平仓顺序」（平一笔追加一笔），
        # 组合的是 `combine_trades` 混排过的 —— 两边的行号对不上同一条时间轴，
        # 对着资金曲线查的时候很容易看串行。这里统一按开仓时间排。
        rows = sorted(self.trades, key=lambda nt: (nt[1].entry_date, nt[1].exit_date))
        with_name = self.kind == "portfolio"
        leg = self._leg_key()
        if leg:
            # 切到某一条腿就只看它自己的交易。🔴 **两条腿的口径不一样**：
            # - 多策略组合报告：下拉的 leg 是**策略名**（`_combo_legs` 用
            #   cfg.title() 做键），`self.trades` 是 combine_trades 产出的
            #   [(策略名, Trade)]，`nt[0]` 才是策略名。而 `Trade.symbol` 是
            #   回测端盖的**品种名**（截面每笔归属于某个品种），拿它去比策略名
            #   永远不相等 ⇒ 组合报告切单条策略时交易记录整表为空（2026-11-25）。
            # - 多品种 / 截面按品种切：leg 是品种名，才比 `Trade.symbol`。
            # 以前只按 symbol 过滤，所以「策略」腿全军覆没；按 leg_noun 分流，
            # 两种下拉框各自对上自己的键，不匹配仍然宁可留空不混进别人的交易。
            if self._leg_noun == "策略":
                rows = [nt for nt in rows if str(nt[0]) == leg]
            else:
                rows = [nt for nt in rows
                        if str(getattr(nt[1], "symbol", "") or "") == leg
                        or (not getattr(nt[1], "symbol", "") and str(nt[0]) == leg)]
        if with_name:
            # 第二列：截面策略 / 多品种是「哪个品种」，多策略组合是「哪条策略」。
            # 以前多品种也写「策略」，27 个品种的行全长得一样，还找不到品种名
            head = "策略" if self._leg_noun == "策略" else "品种"
            self.tbl_trades.setHorizontalHeaderItem(1, QTableWidgetItem(head))
        n_closed = sum(1 for _n, t in rows if not t.open_position)
        n_open = len(rows) - n_closed
        wins = [t.ret for _n, t in rows if not t.open_position and t.ret > 0]
        losses = [t.ret for _n, t in rows if not t.open_position and t.ret <= 0]
        avg_win = float(np.mean(wins)) if wins else 0.0
        avg_loss = float(np.mean(losses)) if losses else 0.0

        # 累计盈亏：逐笔金额累加，口径见 `cumulative_pnl`
        cums = cumulative_pnl([t for _n, t in rows])

        if not rows:
            self.lbl_trades.setText(
                f"{leg}：这次回测里它没有产生交易（信号全程空仓，或者样本太短）"
                if leg else
                "这次回测没有产生交易（信号全程为空仓，或者样本太短）")
            tbl.setRowCount(0)
            return
        cost_sum = sum(float(t.cost or 0.0) for _n, t in rows)
        unit = _money_unit(self.market)[0]
        self.lbl_trades.setText(
            (f"{leg}：" if leg else "")
            + f"共 {len(rows)} 笔（已平 {n_closed} 笔，持仓中 {n_open} 笔）"
            f" · 盈利 {len(wins)} 笔 / 亏损 {len(losses)} 笔"
            f" · 平均盈利 {avg_win*100:+.2f}% / 平均亏损 {avg_loss*100:+.2f}%"
            f" · 累计盈亏 {cums[-1]:+,.0f} {unit}"
            f" · 成本合计 {cost_sum:,.0f} {unit}（双边计，含持仓中那笔的浮动）"
            + ("　（组合：按策略分别平仓，不合并对冲）"
               if with_name and not getattr(self.ctx, "cross", None) else
               "　（截面：一笔 = 某品种一段连续同向持仓，权重变化不算新的一笔；"
               "手数 = 本金 × 开仓那根的权重 ÷ (开仓价 × 合约乘数)）"
               if with_name else "")
        )

        # 列位置按表头名字找。原来靠 len(vals)-3 这种倒数去数，每加一列就要
        # 重数一遍，数错了颜色会跑到别的列上
        head = [tbl.horizontalHeaderItem(j).text() if tbl.horizontalHeaderItem(j) else ""
                for j in range(tbl.columnCount())]
        c_ret = head.index("收益")
        c_cost = head.index("成本")
        c_cum = head.index("累计盈亏")
        c_note = head.index("备注")
        c_lots = head.index("手数")
        c_bars = head.index("持仓K线")

        shown = rows
        tbl.setRowCount(len(shown))
        for i, (name, t) in enumerate(shown):
            d = "多" if t.direction > 0 else "空"
            note = []
            if t.entry_note:
                note.append(f"进场：{t.entry_note}")
            if t.exit_note:
                note.append(f"出场：{t.exit_note}")
            if t.open_position and not t.exit_note:
                note.append("持仓中")
            vals = [str(i + 1)]
            if with_name:
                # 品种名优先：多品种回测里 `name` 往往就是策略名（27 行一样），
                # `Trade.symbol` 才是「这一笔属于哪个品种」
                vals.append(str(getattr(t, "symbol", "") or name))
            vals += [
                d,
                # 日线截面配了固定调仓时刻后，成交时刻来自那根 5m（21:05 / 09:05
                # 等），不能再按「日线=00:00」把时间藏掉（2026-12-01 用户要求）
                f"{t.entry_date:%Y-%m-%d %H:%M}",
                f"{t.entry_price:,.2f}",
                f"{t.exit_date:%Y-%m-%d %H:%M}",
                f"{t.exit_price:,.2f}",
                _lots_text(t.lots),
                money(t.pnl),
                money(t.cost),
                money(cums[i]),
                f"{t.bars}",
                " ｜ ".join(note),
            ]
            for j, v in enumerate(vals):
                it = QTableWidgetItem(v)
                if j >= 3 and j != c_note:
                    it.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                if j == c_ret:
                    it.setForeground(QColor(C_UP if t.pnl >= 0 else C_DOWN))
                    it.setFont(QFont("Microsoft YaHei", 9, QFont.Bold))
                    # 百分比没删，只是让位给钱：悬停能看见毛盈亏拆成「赚了多少
                    # / 花了多少」，横向比不同品种的时候还是得看百分比。
                    # `ret` 是按**成交价**（含滑点）算的，所以它介于毛和净之间
                    it.setToolTip(
                        f"毛盈亏 {t.gross:+,.0f} {unit} ｜ 成本 {t.cost:,.0f} {unit}"
                        f" ｜ 净 {t.pnl:+,.0f} {unit}\n收益率（按成交价）{t.ret*100:+.2f}%")
                elif j == c_cost:
                    it.setForeground(QColor("#b45309"))
                elif j == c_lots:
                    # 手数为什么和工作区的「理论」列不一样：那是两根不同的 K 线
                    if getattr(self.ctx, "cross", None):
                        # 截面按权重持仓，手数是「名义额 ÷ 一手的名义额」折出来的，
                        # 和止损距离没关系 —— 沿用单品种那套说法会把人带偏
                        it.setToolTip(
                            "截面按**权重**持仓，手数由开仓那一根的名字额折出来：\n"
                            "　　名义额 = 本金 × 该品种权重\n"
                            "　　手数 = 名义额 ÷ (开仓价 × 合约乘数)\n"
                            "权重每次调仓都会变，所以这里取的是**开仓那根**的权重；\n"
                            "同一个品种后面再被调仓，那是另一笔的起点，不改这一笔。\n"
                            "出现小数是因为权重折算本来就不是整手 —— 实盘下单才取整。")
                    else:
                        it.setToolTip(
                            "这一笔**开仓那一根**算出来的手数：\n"
                            "　　手数 = 每笔止损金额 ÷ (当根止损距离 × 合约乘数)\n"
                            "止损距离是当根的 ATR × 倍数，所以同一策略在不同时点、\n"
                            "不同波动下手数本来就不一样。工作区「理论」列给的是\n"
                            "**当前那根**的手数 —— 拿两边比通常对不上，那不是算错，\n"
                            "是两根不同的 K 线。要比就比同一天的回测与实盘。")
                elif j == c_bars:
                    it.setToolTip(
                        f"这一笔持有了 {t.bars} 根 K 线（周期 {self.period}）"
                        " —— **不是手数**，手数看左边「手数」那一列。")
                elif j == c_cum:
                    it.setForeground(QColor(C_UP if cums[i] >= 0 else C_DOWN))
                    it.setFont(QFont("Microsoft YaHei", 9, QFont.Bold))
                if t.open_position:
                    it.setForeground(QColor(C_MUTED))
                if j == c_note:
                    it.setToolTip(v)
                tbl.setItem(i, j, it)
            tbl.setRowHeight(i, 22)

    # ---------------------------------------------------------- 阶段分析

    def _refresh_stages(self) -> None:
        """阶段分析。跟着「看哪一条腿」走：切到 AG_SHFE 就只看它的年月收益。

        以前固定读 `self.res`（整条组合），多品种 / 多策略的组合里「哪个月在亏」
        分不清是谁亏的 —— 27 个品种的盈亏互相抵消，月度表看着挺平。
        """
        res = self._perf_res()
        if res is None or not len(res.equity):
            return
        leg = self._leg_key()
        eq = res.equity.dropna()
        # 本金当分母（单利口径，见 `backtest.stage_table`）。取不到就用期初权益
        base = float(res.metrics.get("initial_cash") or eq.iloc[0])
        yrs = stage_table(eq, "YE", base=base)
        months = month_matrix(eq, base=base)

        self._draw_stage_chart(yrs)
        if yrs.empty:
            self.lbl_stage.setText(
                (f"{leg}：" if leg else "") + "样本不足一年，没有阶段数据")
            self.tbl_month.setRowCount(0)
            return

        pos = int((yrs["ret"] > 0).sum())
        best = yrs.loc[yrs["ret"].idxmax()]
        worst = yrs.loc[yrs["ret"].idxmin()]
        self.lbl_stage.setText(
            (f"{leg}：" if leg else "")
            + f"{len(yrs)} 个自然年 · 盈利 {pos} 年 / 亏损 {len(yrs)-pos} 年"
            f" · 最好 {best['period']:%Y} 年 {best['ret']*100:+.1f}%"
            f" · 最差 {worst['period']:%Y} 年 {worst['ret']*100:+.1f}%"
        )

        self.tbl_month.setRowCount(len(months))
        for i, year in enumerate(months.index):
            it = QTableWidgetItem(f"{year}")
            it.setTextAlignment(Qt.AlignCenter)
            it.setFont(QFont("Microsoft YaHei", 9, QFont.Bold))
            self.tbl_month.setItem(i, 0, it)
            for mth in range(1, 13):
                v = months.loc[year, mth] if mth in months.columns else np.nan
                if pd.isna(v):
                    cell = QTableWidgetItem("")
                else:
                    cell = QTableWidgetItem(f"{v*100:+.1f}")
                    cell.setForeground(QColor(C_UP if v >= 0 else C_DOWN))
                    cell.setBackground(QColor("#fef2f2" if v >= 0 else "#f0fdf4"))
                cell.setTextAlignment(Qt.AlignCenter)
                self.tbl_month.setItem(i, mth, cell)
            self.tbl_month.setRowHeight(i, 24)

    def _draw_stage_chart(self, yrs: pd.DataFrame) -> None:
        canvas = getattr(self, "canvas_s", None)
        if canvas is None:
            return
        if self._defer_draw(canvas, self._draw_stage_chart, yrs):
            return
        with canvas.frozen():
            fig = canvas.fresh()
            ax = fig.add_subplot(111)
            fig.subplots_adjust(left=0.07, right=0.98, top=0.88, bottom=0.16)
            ax.set_facecolor(C_BG)
            if yrs is None or yrs.empty:
                ax.axis("off")
                ax.text(0.5, 0.5, "样本不足一年", ha="center", va="center",
                        color=C_MUTED, fontsize=11)
                return
            xs = np.arange(len(yrs))
            vals = yrs["ret"].to_numpy(float) * 100
            ax.bar(xs, vals, width=0.62, alpha=0.9,
                   color=[C_UP if v >= 0 else C_DOWN for v in vals])
            ax.axhline(0, color="#94a3b8", lw=0.8)
            ax.set_xticks(xs)
            ax.set_xticklabels([f"{p:%Y}" for p in yrs["period"]], fontsize=8.5)
            ax.set_ylabel("年度收益 %", fontsize=9, color=C_MUTED)
            ax.set_title("年度收益", fontsize=11, loc="left", color=C_TEXT)
            ax.grid(True, axis="y", color=C_GRID, lw=0.5, alpha=0.8)
            ax.set_axisbelow(True)
            for spine in ("top", "right"):
                ax.spines[spine].set_visible(False)
            for spine in ("left", "bottom"):
                ax.spines[spine].set_color("#cbd5e1")
            ax.tick_params(colors=C_MUTED, labelsize=8.5)
            ax.yaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{v:.0f}%"))
            for x, v in zip(xs, vals):
                ax.text(x, v, f"{v:+.0f}", ha="center",
                        va="bottom" if v >= 0 else "top",
                        fontsize=7.5, color=C_MUTED)

    # ---------------------------------------------------------- 因子分析页

    def _ensure_report(self) -> pd.DataFrame:
        """当前标的的因子评估表 —— **只算这条策略用到的因子**。

        按「市场+标的+因子集合+窗口+口径」缓存，切参数不用重算。

        为什么按市场过滤：这张表原来列的是**全库**因子，期货标的上会跟着列出
        「盈利收益率 E/P」「所属概念数」这些 A 股专属因子，整列「无数据」。
        它们在这条标的上永远算不出来，列着只是噪音，还容易被当成 bug 反复查。

        🔴 为什么还要按「策略用了哪几个」过滤（用户 2026-12-07）：原来无条件把
        本市场**全部** 223 个因子各算一遍 IC / ICIR / 分位收益，进这一页要等
        十几秒；而多因子组合通常只用 3~20 个，剩下的两百个纯属白算。实测
        1 小时线 223 个因子 14.4 秒，只算策略用到的 3 个 0.2 秒。
        """
        key = f"{self.market}:{self.ctx.symbol}"
        _w = getattr(self.factor_cfg, "window", None)
        _m = str(getattr(self.factor_cfg, "method", "") or "")
        # 🔴 因子面板那一页是「看全市场所有因子」，不是「看某条策略用了哪几个」。
        # 它交来的表已经带了全市场，直接用它；再按策略因子重算会把 223 行砍成 1 行
        # （2026-12-07 用户报「只列出一个因子」就是这么来的）。
        if (getattr(self, "_report_all_market", False)
                and self._report is not None
                and self._report_key == key
                and getattr(self, "_report_win", _w) == _w
                and getattr(self, "_report_method", _m) == _m):
            return self._report
        keys = self._report_keys()
        _k = ",".join(keys)
        same = (self._report is not None and self._report_key == key
                # 窗口 / 口径变了，宿主管过来的那张表就不是这套参数的结论
                and getattr(self, "_report_win", _w) == _w
                and getattr(self, "_report_method", _m) == _m
                # 换了因子集合（多因子组合改了勾选）也要重算
                and getattr(self, "_report_keyset", "") == _k)
        if same:
            return self._report
        df = self.raw
        if df is None or df.empty or self.factor_cfg is None:
            return pd.DataFrame()
        cfg = self.factor_cfg
        out = self.outcome
        rep = pd.DataFrame()
        # ① 有 `outcome` 就走 `outcome_report`：它直接拿 `pack.fmat` 里**已经算好
        #    的那几列**算 IC，连因子都不用重算 —— 这是最省的一条路，也正是
        #    「只算策略用到的因子」最彻底的实现。
        try:
            if out is not None and getattr(out, "pack", None) is not None:
                rep = fstrat.outcome_report(df, out.pack, cfg)
        except Exception:                        # noqa: BLE001
            rep = pd.DataFrame()
        # ② 没有 outcome（老结果 / 刚点开）就按因子键只算那几个
        if rep is None or rep.empty:
            try:
                # 窗口口径和 ① 一致：`factor_report` 收的是**根数**，
                # 配置里存的是「交易日 / 根」，先折一次再喂进去
                _cfg = fstrat.bind_window(cfg, df.index)
                rep = factor_metrics.factor_report(
                    df, keys, horizon=_cfg.horizon,
                    window=int(_cfg.window), method=_cfg.method,
                )
            except Exception:  # noqa: BLE001
                rep = pd.DataFrame()
        self._report = rep
        self._report_key = key
        self._report_win, self._report_method = _w, _m
        self._report_keyset = _k
        # 这一份是**按策略因子**现算的，不再是「全市场」那一份
        self._report_all_market = False
        return rep

    def _report_keys(self) -> list:
        """这条策略**实际用到**的因子键（顺序按选中的先后，去重）。

        三档来源，越靠前越准：
          ① `outcome.pack.fmat.columns` —— 真正进了打分的因子（`filter_available`
             剔掉没数据的之后剩下的），这才是策略在用的那一份；
          ② `self.selected_keys` —— 宿主（因子面板 / 研究页）显式告诉我们的勾选；
          ③ 兜底：本市场全部（老结果没有 outcome 时的行为，保持原样）。
        """
        out = self.outcome
        got = []
        try:
            if out is not None and getattr(out, "pack", None) is not None:
                got = [str(c) for c in (out.pack.fmat.columns or [])]
        except Exception:                        # noqa: BLE001
            got = []
        if not got:
            got = [str(k) for k in (self.selected_keys or [])]
        # 只留本市场认得、且因子库里真有的：别让一个拼错的键把整表搞空
        pool = [k for k in (got or []) if k in factors.FACTORS]
        if not pool:
            return list(factors.filter_by_market(self.market))
        seen, out_keys = set(), []
        for k in pool:
            if k not in seen:
                seen.add(k)
                out_keys.append(k)
        return out_keys

    def _keep_report_for(self, market: str, symbol: str, cfg) -> None:
        """换结果时决定旧的那张因子评估表还留不留。

        **判定只有一处**（这里），`_ensure_report` 只负责按同一把尺子比对：
        市场、标的、标准化窗口、口径 —— 四样全同，表就还是那张表，留着直接用；
        任何一样变了才作废。选中哪个因子**不在**这四样里，换因子不该触发重算。
        """
        if self._report is None or getattr(self._report, "empty", True):
            self._report, self._report_key = None, ""
            self._report_win, self._report_method = None, ""
            self._report_all_market = False
            return
        w = getattr(cfg, "window", None)
        m = str(getattr(cfg, "method", "") or "")
        if (f"{(market or '')}:{symbol or ''}" != self._report_key
                or w != self._report_win or m != self._report_method):
            self._report, self._report_key = None, ""
            self._report_win, self._report_method = None, ""
            self._report_all_market = False

    def adopt_report(self, rep, market: str, symbol: str,
                     window=None, method: str = "",
                     all_market: bool = False) -> None:
        """接管宿主**已经算好**的因子评估表。

        🔴 少了这一步，因子面板每双击一次因子就要重算一遍全库 IC（223 个因子，
        1 小时线上实测 14~17 秒），而用户只是换个因子看一眼 —— 单因子回测本身
        只要 0.13 秒，99% 的时间花在这张早就有的表上。

        缓存键必须和 `_ensure_report` 完全一致（`市场:标的`），并且把**口径**
        （窗口 / 标准化方法）一并记下来：宿主那张表是它自己的参数算的，
        窗口或口径一变就得作废，否则页面上留着别的参数算出来的 IC。

        `all_market=True` 表示这张表是**全市场每个因子**（因子面板给的）：
        那一页的用途是「一眼看遍所有因子、发掘特性」，不是看某条策略用了哪些。
        标记要跟着缓存一起存，否则 `_ensure_report` 会按「策略用到的那几个」
        判它不一致、又重算出只剩一行（2026-12-07 用户报的就是这个）。
        """
        self._report = rep
        self._report_key = f"{market}:{symbol}" if rep is not None else ""
        # 口径一并钉住：`_ensure_report` 只在键相等时直接返回，窗口 / 方法变了
        # 键却不变的话，会拿旧口径的表冒充新结果
        self._report_win = window
        self._report_method = str(method or "")
        self._report_all_market = bool(all_market)
        # 因子集合也要记：宿主交来的表是按它自己那几个因子算的，
        # 不记的话 `_ensure_report` 一比 keyset 就判「不一样」⇒ 又重算一遍
        try:
            self._report_keyset = ",".join(str(k) for k in rep["key"].tolist())
        except Exception:                        # noqa: BLE001
            self._report_keyset = ""


    def _on_factor_dbl(self, row: int, _col: int = 0) -> None:
        """双击因子表一行 → 右边四格图换成那个因子的（用户 2026-12-07）。

        和「因子面板」双击同一个交互，但这里**不回测**：本页只讲「这个因子本身
        有没有用」，历史净值 / 交易记录在「绩效对比」「交易记录」两页。
        """
        tbl = getattr(self, "tbl_factor", None)
        if tbl is None:
            return
        it = tbl.item(int(row), 0)
        key = str(it.data(Qt.UserRole) or "") if it is not None else ""
        if not key:
            return
        # 同一行再双击一次 = 取消聚焦，回到默认（第一个选中的因子）
        self._focus_key = "" if getattr(self, "_focus_key", "") == key else key
        # 表格本身不给选中态（NoSelection），双击后没有任何视觉反馈 ——
        # 用户的唯一线索就是右边四格图的标题，所以这里必须**立刻重画**
        self._redraw_factor_charts()

    def _redraw_factor_charts(self) -> None:
        """按当前 `_focus_key` 重画四格图（不重算表、不重跑回测）。"""
        df = self.raw
        cfg = self.factor_cfg
        if df is None or df.empty or cfg is None:
            return
        rep = self._report if self._report is not None else pd.DataFrame()
        try:
            # 绕过 defer：用户刚双击，就是要现在看
            with self.canvas_f.frozen():
                self._plot_factor_charts_impl(df, cfg, rep, self.outcome)
            # 「因子行情对照」跟着换（2026-12-14）：用户点的是这个因子，
            # 三格里的 raw / 标准化就得是这个因子的
            self._plot_factor_compare(df, cfg, self.outcome)
        except Exception:                        # noqa: BLE001
            pass

    def _add_combo_row(self, cell) -> None:
        """往因子表第 0 行写「总体组合」那一行（`fstrat.combo_ic`）。

        `cell` 是调用方的闭包工厂，复用同一套格式（对齐 / 加粗 / 颜色）。
        算不出来（没有 outcome、分数全空）就**不插这一行** —— 插一行「—」
        会让人以为「总体 IC 是 0」，那比没有更误导。
        """
        out = self.outcome
        cfg = self.factor_cfg
        df = self.raw
        if out is None or cfg is None or df is None or df.empty:
            return
        # 因子面板那一页列的是「全市场每个因子」，没有「这条策略用了哪几个、
        # 怎么加权」这回事 —— 硬塞一行「总体组合」会让人以为那 223 个因子是
        # 一起参与合成的
        if getattr(self, "_report_all_market", False):
            return
        try:
            st = fstrat.combo_ic(df, out.pack, cfg)
        except Exception:                        # noqa: BLE001
            return
        if not st or "ic" not in st or pd.isna(st.get("ic")):
            return
        i = self.tbl_factor.rowCount()
        self.tbl_factor.insertRow(i)

        ic = float(st["ic"])
        it0 = cell("◆ " + str(st.get("label") or "总体组合"), False, True, "#0f172a")
        # 双击要能定位到「画综合分数」而不是某个真因子 ⇒ 存 COMBO_KEY
        it0.setData(Qt.UserRole, COMBO_KEY)
        it0.setToolTip(
            "这条策略**合起来**的 IC：拿综合分数（按策略的因子权重 / 定向 /"
            " 合成方式算出的那一列）当唯一因子，前向收益与逐因子表完全相同。\n\n"
            "和下面各行不是一个东西：下面每行是「那个因子单独用」的成绩，"
            "这一行是「它们在本策略里合起来」的成绩。\n"
            "多因子互相抵消时会出现「单个都不错、总体却不行」，反过来也有可能。")
        self.tbl_factor.setItem(i, 0, it0)
        self.tbl_factor.setItem(i, 1, cell(f"{ic:+.4f}", True, True,
                                           "#1d4ed8" if ic > 0 else "#b91c1c"))
        for j, col in enumerate(("ir", "ic_pos", "t", "mono", "turnover"), start=2):
            v = st.get(col)
            if v is None or (isinstance(v, float) and pd.isna(v)):
                txt = ""
            elif col == "ic_pos":
                txt = f"{float(v):.0%}"
            elif col == "t":
                txt = f"{float(v):+.2f}"
            else:
                txt = f"{float(v):+.3f}" if col in ("ir", "mono") else f"{float(v):.3f}"
            self.tbl_factor.setItem(i, j, cell(txt, True, True))
        self.tbl_factor.setRowHeight(i, 24)

    def _refresh_factor_tab(self) -> None:
        """刷新因子分析页：表格 + 四格图。没有因子在用时也列出全市场因子一览。"""
        df = self.raw
        if df is None or df.empty:
            return
        cfg = self.factor_cfg
        if cfg is None:
            return
        # 整个页签（连算带画）一起推迟：`_ensure_report()` 要给 68 个因子各算一遍
        # IC / ICIR，实测 1.3 秒 —— 没人看这一页的时候算它纯属白等
        if self._defer_draw(self.canvas_f, self._refresh_factor_tab):
            return
        rep = self._ensure_report()
        if rep.empty:
            self.lbl_frep.setText("因子评估失败")
            return

        out = self.outcome
        selected = list(out.pack.fmat.columns) if out is not None else self.selected_keys
        sel_set = set(selected)

        self.tbl_factor.setRowCount(0)

        def cell(text, align_right=True, bold=False, color=None):
            it = QTableWidgetItem(str(text))
            if align_right:
                it.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            if bold:
                f = it.font()
                f.setBold(True)
                it.setFont(f)
            if color:
                it.setForeground(QColor(color))
            return it

        # ---- 第 0 行：**这条策略总体**的 IC / ICIR（用户 2026-12-07）----
        #
        # 逐因子那几行回答「每个因子单独有没有用」；这一行回答「按策略的权重 /
        # 定向 / 合成方式合起来之后，整体有没有用」。多因子组合里单因子 IC 都
        # 很平淡、合起来却不错（或反过来互相抵消）时，只有这一行看得出来。
        # 放第一行并加粗：它跟下面那些因子**不是同一类东西**，混在中间会被当成
        # 「又一个因子」。
        self._add_combo_row(cell)

        for _, r in rep.iterrows():
            i = self.tbl_factor.rowCount()
            self.tbl_factor.insertRow(i)
            on = r["key"] in sel_set

            name = ("● " if on else "　") + str(r["label"])
            it_name = cell(name, False, on, "#1d4ed8" if on else None)
            # 列宽再宽也挡不住更长的名字 —— 悬停给全名和因子说明
            spec = factors.FACTORS.get(str(r.get("key") or ""))
            it_name.setToolTip(
                f"{r['label']}" + (f"\n\n{spec.desc}" if spec is not None else ""))
            # 存下因子键：双击那一行要能**精确定位**是哪个因子。
            # 靠显示文字反查会被「● 」前缀、重名标签、跨周期实例名坑到。
            it_name.setData(Qt.UserRole, str(r.get("key") or ""))
            self.tbl_factor.setItem(i, 0, it_name)

            ic = r.get("ic")
            if pd.notna(ic):
                ic_color = "#1d4ed8" if ic > 0 else "#b91c1c"
                self.tbl_factor.setItem(i, 1, cell(f"{ic:+.4f}", True, on, ic_color))
            elif r.get("key") in factors.AUX_KEYS:
                # 展期 / 期权 / 基本面 / 宏观这几片因子要额外数据，缺了就整列空。
                # 留白会让人以为「算出来是 0」，写清楚是没数据 —— 而且要说清是
                # **哪一类**没数据：以前一律写「没有真实合约 / 期权数据」，
                # 基本面因子缺 EDB 覆盖时也这么写，查起来完全跑偏。
                it = cell("无数据", True, False, "#94a3b8")
                it.setToolTip(_aux_missing_tip(str(r.get("key") or ""),
                                               str(r.get("category") or ""),
                                               self.market))
                self.tbl_factor.setItem(i, 1, it)
            else:
                self.tbl_factor.setItem(i, 1, cell("", True, on))

            for j, col in enumerate(("ir", "ic_pos", "t", "mono", "turnover"), start=2):
                v = r.get(col)
                if pd.isna(v) if isinstance(v, float) else v is None:
                    txt = ""
                elif col == "ic_pos":
                    txt = f"{v:.0%}"
                elif col == "t":
                    txt = f"{v:+.2f}"
                else:
                    txt = f"{v:+.3f}" if col in ("ir", "mono") else f"{v:.3f}"
                self.tbl_factor.setItem(i, j, cell(txt, True, on))
            self.tbl_factor.setRowHeight(i, 23)

        n_ok = int(rep["t"].notna().sum()) if "t" in rep else 0
        n_sig = int((rep["t"].abs() > 2).sum()) if "t" in rep else 0
        # 窗口写**根数**：配置里存的是「交易日 / 根」两档，这里直接写「根」
        # 会让「252 交易日」在 1 小时线上显示成 252 根，看着像只回看了 10 天
        try:
            _wb = int(fstrat.bind_window(cfg, df.index).window)
        except Exception:                        # noqa: BLE001
            _wb = int(getattr(cfg, "window", 0) or 0)
        # 说清楚这一页列的是「全市场」还是「这条策略用到的」—— 两页的用途不同，
        # 同一个数字（1 个 / 223 个）在两边都是对的，不写清楚就会被当成 bug
        if getattr(self, "_report_all_market", False):
            _scope = f"全市场 {len(rep)} 个因子（逐个看特性，不跟随策略）"
        elif self.outcome is not None:
            _scope = f"只算这条策略用到的 {len(rep)} 个因子"
        else:
            _scope = f"{len(rep)} 个因子"
        self.lbl_frep.setText(
            f"{_scope} · 前向 {cfg.horizon} 根 · 标准化窗口 {_wb} 根\n"
            f"|t|>2 的因子 {n_sig} 个（Newey-West 调整后），有效评估 {n_ok} 个"
            + ("；首行「◆ 总体组合」是这些因子按本策略权重合成后的 IC"
               if self.outcome is not None
               and not getattr(self, "_report_all_market", False) else "")
        )

        self._plot_factor_charts(df, cfg, rep, out)

    def _plot_factor_charts(self, df, cfg, rep, out) -> None:
        """四格图：IC 时序 / IC 衰减 / 分位收益 / 特征重要度（或分数与收益）。"""
        if self._defer_draw(self.canvas_f, self._plot_factor_charts, df, cfg, rep, out):
            return
        with self.canvas_f.frozen():
            self._plot_factor_charts_impl(df, cfg, rep, out)
        # 右边那块「因子行情对照」跟四格图同一份数据、同一个聚焦因子（2026-12-14）
        self._plot_factor_compare(df, cfg, out)

    #: 「因子行情对照」缩放的最小窗口（根）。再少就只剩噪声，看不出形态。
    #: 40 根：1h 周期约一周、日线约两个月，都还是「能看出形态」的粒度。
    FCMP_MIN_BARS = 40
    #: 默认缩放窗口（根）。全览把几千根压进 4.6 英寸的画布里，价格和因子
    #: 都只剩一条细线，看不清具体形态；默认看最近这一段，需要整体时点「全览」。
    FCMP_DEFAULT_BARS = 235

    def _fcmp_default_window(self, n: int) -> tuple[int, int]:
        """默认缩放状态 `(窗口根数, 起点)`：看最近 235 根，不够一屏则全览。"""
        if n > self.FCMP_DEFAULT_BARS:
            return self.FCMP_DEFAULT_BARS, n - self.FCMP_DEFAULT_BARS
        return 0, 0

    def _plot_factor_compare(self, df, cfg, out=None) -> None:
        """「因子行情对照」：先把数据算一遍，再按当前缩放窗口画。

        用户 2026-12-14：「这个区域增加一块新的显示功能『因子行情对照』，和原先
        的显示块并列，从上到下显示品种行情、因子 raw、因子标准化」。

        **计算和绘制拆开**是加缩放的前提（同日用户要求「增加一个缩放和横向滚动
        轴」）：滚轮每滚一格都重算 `factors.raw` 的话，几千上万根 bar 上单次要
        几十毫秒，拖着滚轮就是一顿一顿的；而缩放改变的只是「看哪一段」，数据
        一个字都不用重算。所以 `_fcmp_collect()` 只跑一次，
        `_fcmp_draw()` 只做切片 + 画。

        风格和四格图完全一致（同一套配色 / 去上右边框 / 弱网格），但在**另一张
        画布**上：这一块是「辅助对照」，画失败不能把四格图和整页带下去，所以
        自己吞异常。
        """
        canv = getattr(self, "canvas_fcmp", None)
        if canv is None or df is None or getattr(df, "empty", True):
            return
        try:
            data = self._fcmp_collect(df, cfg)
        except Exception:                        # noqa: BLE001
            return
        n = len(data["close"])
        if getattr(self, "_fcmp_n", -1) != n:
            # 换了品种 / 周期：根数变了，旧的缩放窗口对应的已经是另一段时间，
            # 不重置就会出现「滚到 2024 年，切到另一个品种却还停在那儿」的错位。
            # 首次 / 换品种默认落在最近 235 根的缩放态（不是全览，见常量说明）。
            self._fcmp_win, self._fcmp_pos = self._fcmp_default_window(n)
            self._fcmp_n = n
        self._fcmp_data = data
        self._fcmp_draw()

    def _fcmp_collect(self, df, cfg) -> dict:
        """把三格要画的东西一次算齐：收盘价 / 因子 raw / 标准化后的因子。

        只算不画 —— 返回值里全是**整段**序列，切片留给 `_fcmp_draw_impl`。
        特别注意标准化必须在**整段**上算：先切窗口再 `standardize`，rank 的
        分母会跟着窗口变，同一根 bar 在不同缩放下 z 值不一样，看着像因子在变。
        """
        out = self.outcome
        close = None
        for col in ("close", "Close", "last", "price"):
            if col in getattr(df, "columns", []):
                close = pd.to_numeric(df[col], errors="coerce")
                break
        if close is None:
            close = pd.Series(np.nan, index=df.index, dtype=float)

        # 窗口在这里折成根数，理由同四格图（252 交易日 ≠ 252 根 1 小时 bar）
        try:
            cfg = fstrat.bind_window(cfg, df.index)
        except Exception:                        # noqa: BLE001
            pass

        name = ""
        try:
            name = str(getattr(self.ctx, "name", "") or
                       getattr(self.ctx, "symbol", "") or "")
        except Exception:                        # noqa: BLE001
            name = ""

        # 因子：和四格图取同一个「聚焦因子」
        keys = list(out.pack.fmat.columns) if out is not None else list(self.selected_keys or [])
        primary = keys[0] if keys else None
        if getattr(self, "_focus_key", ""):
            primary = self._focus_key
        ser, tag = (None, "")
        if primary:
            try:
                ser, tag = self._focus_series(df, primary)
            except Exception:                    # noqa: BLE001
                ser, tag = None, ""

        raw = z = None
        if ser is not None:
            try:
                raw = pd.to_numeric(ser, errors="coerce")
            except Exception:                    # noqa: BLE001
                raw = None
        if raw is not None and len(raw.dropna()):
            try:
                z = factors.standardize(raw, window=cfg.window, method=cfg.method)
            except Exception:                    # noqa: BLE001
                z = None
        else:
            raw = None

        try:
            label = factors.spec_label(primary) if primary else ""
        except Exception:                        # noqa: BLE001
            label = str(primary or "")
        if primary == COMBO_KEY:
            label = "总体组合"

        return {"df": df, "cfg": cfg, "close": close, "name": name,
                "raw": raw, "z": z, "label": label, "tag": tag, "primary": primary}

    def _fcmp_window(self) -> tuple[int, int]:
        """当前可见的 `[起, 止)` 根号；`_fcmp_win <= 0` 表示全览。"""
        d = getattr(self, "_fcmp_data", None)
        if not d:
            return 0, 0
        n = len(d["close"])
        win = int(getattr(self, "_fcmp_win", 0) or 0)
        if win <= 0 or win > n:
            win = n
        pos = int(getattr(self, "_fcmp_pos", 0) or 0)
        pos = max(0, min(pos, max(0, n - win)))
        return pos, pos + win

    def _fcmp_wheel(self, ev) -> None:
        """滚轮缩放，锚点是鼠标的横向位置。

        只看 `angleDelta()` 的**正负**、不按格数累加：不同鼠标一格是 120 还是
        15 不等，按格算会出现「有的鼠标滚一格就到 40 根」。一格一次缩放
        （1/1.25）足够，滚快了自然会连发几个事件。
        """
        d = getattr(self, "_fcmp_data", None)
        if not d:
            return
        dy = ev.angleDelta().y()
        if not dy:
            return
        try:
            x = float(ev.position().x())
            w = float(self.canvas_fcmp.width()) or 1.0
        except Exception:                        # noqa: BLE001
            x, w = 0.0, 1.0
        # 画布左边有 13.5% 是 y 轴刻度、右边 2.5% 留白，锚点要落回「数据区」
        frac = (x / w - 0.135) / 0.84
        self._fcmp_zoom(1 / 1.25 if dy > 0 else 1.25, min(1.0, max(0.0, frac)))

    def _fcmp_zoom(self, factor: float, anchor: float = 0.5) -> None:
        """缩放。`factor < 1` = 放大（窗口变短）。

        `anchor` 是「窗口里的哪个比例点保持不动」（0=左边缘，1=右边缘，
        0.5=中心）。滚轮缩放时传鼠标的横向位置，这样对着哪里滚、哪里就不跑；
        按钮缩放传 0.5，按中心缩放。
        """
        d = getattr(self, "_fcmp_data", None)
        if not d:
            return
        n = len(d["close"])
        if n <= 1:
            return
        i0, i1 = self._fcmp_window()
        cur = i1 - i0
        new = int(round(cur * float(factor)))
        new = max(self.FCMP_MIN_BARS, min(n, new))
        if new == cur:
            return
        anchor = min(1.0, max(0.0, float(anchor)))
        keep = i0 + cur * anchor
        pos = int(round(keep - new * anchor))
        pos = max(0, min(pos, n - new))
        self._fcmp_win = 0 if new >= n else new
        self._fcmp_pos = 0 if new >= n else pos
        self._fcmp_draw()

    def _fcmp_scroll(self, pos: int) -> None:
        """横向滚动条的滑块动了。"""
        d = getattr(self, "_fcmp_data", None)
        if not d:
            return
        n = len(d["close"])
        i0, i1 = self._fcmp_window()
        win = i1 - i0
        self._fcmp_pos = max(0, min(int(pos), max(0, n - win)))
        self._fcmp_draw()

    def _fcmp_reset(self) -> None:
        """回到全览。"""
        self._fcmp_win = 0
        self._fcmp_pos = 0
        self._fcmp_draw()

    def _fcmp_sync_bar(self) -> None:
        """把窗口状态写回滚动条和右上角那个「320/4910」。

        `blockSignals` 不能省：`setValue()` 会触发 `valueChanged`，那里又回头
        调 `_fcmp_scroll` → `_fcmp_draw`，画一次图能递归重画好几次。
        """
        sb = getattr(self, "fcmp_scroll", None)
        lab = getattr(self, "lbl_fcmp_win", None)
        d = getattr(self, "_fcmp_data", None)
        if sb is None or not d:
            return
        n = len(d["close"])
        i0, i1 = self._fcmp_window()
        win = i1 - i0
        sb.blockSignals(True)
        try:
            sb.setRange(0, max(0, n - win))
            sb.setPageStep(max(1, win))
            sb.setSingleStep(max(1, win // 20))
            sb.setValue(i0)
            sb.setEnabled(n > win)
        finally:
            sb.blockSignals(False)
        btn = getattr(self, "btn_fcmp_reset", None)
        if btn is not None:
            btn.setEnabled(bool(n) and win < n)
        if lab is not None:
            lab.setText(f"{win}/{n}" if win < n else "全览")
            lab.setToolTip(
                f"当前显示 {win} / {n} 根，第 {i0 + 1}~{i1} 根"
                if n else "")

    def _fcmp_draw(self) -> None:
        canv = getattr(self, "canvas_fcmp", None)
        d = getattr(self, "_fcmp_data", None)
        if canv is None or not d:
            return
        try:
            i0, i1 = self._fcmp_window()
            with canv.frozen():
                self._fcmp_draw_impl(canv, d, i0, i1)
        except Exception:                        # noqa: BLE001
            pass
        # 画完之后才同步滚动条：`_fcmp_window()` 里做了夹取，先同步会把
        # 「越界的旧位置」写成合法位置，再画又越界一次
        self._fcmp_sync_bar()

    def _fcmp_draw_impl(self, canv, d, i0: int, i1: int) -> None:
        fig = canv.fresh()
        axes = fig.subplots(3, 1, sharex=True)
        # 左边界要给足：价格是两万多的四位数，`20,000` 这种刻度在 4.6 英寸宽的
        # 画布上会把「2」切掉（第一次出图就是这样，刻度只剩 000.00）
        fig.subplots_adjust(left=0.135, right=0.975, top=0.945, bottom=0.075,
                            hspace=0.13)
        a_px, a_raw, a_z = axes
        for a in axes:
            a.set_facecolor(C_BG)
            a.grid(True, color=C_GRID, lw=0.5, alpha=0.75)
            a.set_axisbelow(True)
            for spine in ("top", "right"):
                a.spines[spine].set_visible(False)
            for spine in ("left", "bottom"):
                a.spines[spine].set_color("#cbd5e1")
            a.tick_params(colors=C_MUTED, labelsize=8.5, length=3)

        close = d["close"]
        raw = d["raw"]
        z = d["z"]
        cfg = d["cfg"]
        name = d["name"]

        # 切片只切**画**，不切计算（见 `_fcmp_collect` 的说明）
        def _sl(s):
            return None if s is None else s.iloc[i0:i1]

        c = _sl(close)
        # ---- ① 品种行情（收盘价；没有收盘列就明确写出来，别留白板）
        if c is not None and int(pd.Series(c).notna().sum()) > 1:
            a_px.plot(c.index, pd.to_numeric(c, errors="coerce").to_numpy(dtype=float),
                      color="#334155", lw=0.85)
            a_px.set_title(f"品种行情 · {name} 收盘" if name else "品种行情 · 收盘",
                           fontsize=9.5, color=C_TEXT, loc="left")
        else:
            a_px.set_title("品种行情（这一帧没有收盘价列）", fontsize=9.5,
                           color=C_MUTED, loc="left")
        a_px.yaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{v:,.0f}"))

        # ---- ② 因子 raw ③ 因子标准化
        if raw is None or z is None:
            a_raw.set_title("因子 raw（未选因子）", fontsize=9.5, color=C_MUTED, loc="left")
            a_z.set_title("因子标准化（未选因子）", fontsize=9.5, color=C_MUTED, loc="left")
        else:
            r = _sl(raw)
            a_raw.plot(r.index, r.to_numpy(dtype=float), color=C_FACTOR, lw=0.85)
            a_raw.axhline(0, color="#94a3b8", lw=0.8)
            a_raw.set_title(f"因子 raw · {d['label']}{d['tag']}",
                            fontsize=9.5, color=C_TEXT, loc="left")
            a_raw.yaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{v:,.3f}"))

            zz = _sl(z)
            a_z.plot(zz.index, zz.to_numpy(dtype=float), color=C_IC, lw=0.85)
            a_z.axhline(0, color="#94a3b8", lw=0.8)
            # 开平仓阈值：和四格图第 4 格、策略实际下单用的是同一组数。
            # 缩放之后 y 轴按可见段自动缩放，这两条线可能落到视野外 ——
            # 那是对的：看的就是「这一段有没有顶到 ±1」
            for lv, col in ((cfg.entry_z, C_LONG_SIG), (-cfg.entry_z, C_SHORT_SIG)):
                a_z.axhline(lv, color=col, lw=0.8, ls="--", alpha=0.75)
            a_z.set_title(
                f"因子标准化 · {str(getattr(cfg, 'method', '') or '')}，窗口 "
                f"{int(getattr(cfg, 'window', 0) or 0)} 根，"
                f"±{float(getattr(cfg, 'entry_z', 0) or 0):.2f} 开仓",
                fontsize=9.5, color=C_TEXT, loc="left")
            a_z.yaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{v:+.1f}"))

        # 只有最下面一格带日期刻度：三格共用时间轴，每格都标会糊成一片。
        # 缩到一个月以内时 `%Y-%m` 会连出同一个月，改成日期
        span_days = 0
        if i1 > i0:
            try:
                span_days = (close.index[i1 - 1] - close.index[i0]).days
            except Exception:                    # noqa: BLE001
                span_days = 0
        if 0 < span_days <= 120:
            a_z.xaxis.set_major_locator(AutoDateLocator(maxticks=4))
            a_z.xaxis.set_major_formatter(DateFormatter("%m-%d"))
        else:
            a_z.xaxis.set_major_locator(AutoDateLocator(maxticks=6))
            a_z.xaxis.set_major_formatter(DateFormatter("%Y-%m"))
        a_z.tick_params(axis="x", labelsize=8)
        for a in (a_px, a_raw):
            a.tick_params(axis="x", labelbottom=False)

    def _focus_series(self, df, key: str):
        """双击某个因子行时要画的那个序列 + 标题后缀。

        `key == COMBO_KEY` 表示「◆ 总体组合」那一行：画的是**综合分数**
        （`pack.score`，已经按策略的权重 / 定向合成好），不是某个单因子。
        其余情况用 `pack.fmat` 里那一列（实例列名，带周期后缀的也认），
        拿不到才退回 `factors.raw()` 重算。

        🔴 2026-12-15 缓存「最近一次 (df 对象, key, outcome)」的结果：
        四格图和右边「因子行情对照」画的是**同一个**聚焦因子，各自调一次会
        把 `factors.raw()` 算两遍 —— 实测 `macro_us_real10_lag1` 一次 0.8 秒、
        `sector_mom_10` 一次 1.4 秒，叠上去就是换一次因子白等一秒多（用户报
        「加了行情对照之后慢了很多」的直接原因）。只缓存最近一份：df 换了
        （换品种/周期/区间）或 outcome 换了就自动失效，不攒旧行情占内存。
        """
        out = self.outcome
        cached = getattr(self, "_focus_cache_one", None)
        if (cached is not None and cached[0] is df and cached[1] == key
                and cached[2] is out):
            return cached[3], cached[4]
        if key == COMBO_KEY and out is not None:
            sc = getattr(out.pack, "score", None)
            # `focus_tag` 只写「综合」两字：标题里已经带了「总体组合」，
            # 再拼「综合因子分数」会读成「总体组合综合因子分数」
            res = ((sc.astype(float) if sc is not None else None), "（综合）")
        elif (out is not None
              and getattr(out.pack, "fmat", None) is not None
              and key in out.pack.fmat.columns):
            res = (out.pack.fmat[key].astype(float), "")
        else:
            try:
                base, _p = factors.split_spec(key)
                res = (factors.raw(df, base), "")
            except Exception:                    # noqa: BLE001
                res = (None, "")
        self._focus_cache_one = (df, str(key), out, res[0], res[1])
        return res

    def _plot_factor_charts_impl(self, df, cfg, rep, out) -> None:
        # 🔴 窗口在这里折成**根数**：`cfg.window` 存的是「交易日 / 根」两档，
        # 直接喂给 `standardize` / `ic_series` 等于把 252 交易日当 252 根，
        # 1 小时线上只回看 10 天 —— 四格图和上面那张表的 IC 会对不上
        try:
            cfg = fstrat.bind_window(cfg, df.index)
        except Exception:                        # noqa: BLE001
            pass
        fig = self.canvas_f.fresh()
        axes = fig.subplots(2, 2)
        fig.subplots_adjust(left=0.075, right=0.975, top=0.93, bottom=0.09,
                            hspace=0.34, wspace=0.22)
        a_ic, a_decay, a_q, a_last = axes.flat

        for a in axes.flat:
            a.set_facecolor(C_BG)
            a.grid(True, color=C_GRID, lw=0.5, alpha=0.75)
            a.set_axisbelow(True)
            for spine in ("top", "right"):
                a.spines[spine].set_visible(False)
            for spine in ("left", "bottom"):
                a.spines[spine].set_color("#cbd5e1")
            a.tick_params(colors=C_MUTED, labelsize=8.5, length=3)

        keys = list(out.pack.fmat.columns) if out is not None else self.selected_keys
        primary = keys[0] if keys else None
        # 🔴 双击因子表某一行之后，四格图跟着画**那一个**（用户 2026-12-07）。
        # `self._focus_key` 为空 = 老行为（画第一个选中的因子）。
        # 「◆ 总体组合」那行走 `COMBO_KEY`，画综合分数。
        if getattr(self, "_focus_key", ""):
            primary = self._focus_key
        focus_ser, focus_tag = (None, "")
        if primary:
            try:
                focus_ser, focus_tag = self._focus_series(df, primary)
            except Exception:                    # noqa: BLE001
                focus_ser, focus_tag = None, ""

        def _label_of(k: str) -> str:
            """因子键 → 显示名。「总体组合」不是真因子，得单独给名字。"""
            if k == COMBO_KEY:
                return "总体组合"
            try:
                return factors.spec_label(k)
            except Exception:                    # noqa: BLE001
                return str(k)

        # ---- 1. IC 时序
        if primary:
            if focus_ser is not None and len(focus_ser):
                f = factors.standardize(focus_ser, window=cfg.window, method=cfg.method)
            else:
                f = factors.standardize(factors.raw(df, primary), window=cfg.window,
                                        method=cfg.method)
            fwd = factor_metrics.forward_return(df, cfg.horizon)
            ser = factor_metrics.ic_series(f, fwd, cfg.window).dropna()
            if len(ser) > 10:
                a_ic.plot(ser.index, ser.to_numpy(), color=C_IC, lw=0.9)
                a_ic.axhline(0, color="#94a3b8", lw=0.8)
                mu = float(ser.mean())
                a_ic.axhline(mu, color=C_IC_NEG, lw=0.9, ls="--", alpha=0.85)
                a_ic.set_title(
                    f"滚动 IC · {_label_of(primary)}{focus_tag}（均值 {mu:+.3f}）",
                    fontsize=9.5, color=C_TEXT, loc="left",
                )
            else:
                a_ic.set_title("滚动 IC（样本不足）", fontsize=9.5, color=C_TEXT, loc="left")
        else:
            a_ic.set_title("滚动 IC（未选因子）", fontsize=9.5, color=C_TEXT, loc="left")
        a_ic.yaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{v:.2f}"))
        # 20 年日频，默认定位器会塞十几个年份标签，在这么小的子图里会连成一片。
        # 限到 5 个刻度并只留年份，够看趋势又不糊。
        a_ic.xaxis.set_major_locator(AutoDateLocator(maxticks=5))
        a_ic.xaxis.set_major_formatter(DateFormatter("%Y"))
        a_ic.tick_params(axis="x", labelsize=8)

        # ---- 2. IC 衰减
        if primary:
            if focus_ser is not None and len(focus_ser):
                # 自己算衰减：`ic_decay()` 只收因子**键**，收不了现成的序列
                decay = _ic_decay_series(focus_ser, df, cfg)
            else:
                decay = factor_metrics.ic_decay(df, primary, window=cfg.window,
                                                method=cfg.method)
            xs = np.arange(len(decay))
            vals = decay.to_numpy(dtype=float)
            a_decay.bar(xs, vals, color=[C_IC if v >= 0 else C_IC_NEG for v in vals],
                        width=0.62, alpha=0.85)
            a_decay.axhline(0, color="#94a3b8", lw=0.8)
            a_decay.set_xticks(xs)
            a_decay.set_xticklabels([str(h) for h in decay.index])
            a_decay.set_xlabel("持有期（交易日）", fontsize=8.5, color=C_MUTED)
            a_decay.set_title("IC 衰减", fontsize=9.5, color=C_TEXT, loc="left")
        a_decay.yaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{v:.2f}"))

        # ---- 3. 分位收益
        if primary:
            if focus_ser is not None and len(focus_ser):
                _fs = factors.standardize(focus_ser, window=cfg.window, method=cfg.method)
            else:
                _fs = factors.standardize(factors.raw(df, primary), window=cfg.window,
                                          method=cfg.method)
            q = factor_metrics.quantile_returns(
                _fs, factor_metrics.forward_return(df, cfg.horizon), 5, cfg.window
            )
            if len(q):
                xs = np.arange(len(q))
                vals = q.to_numpy(dtype=float) * 100
                a_q.bar(xs, vals, color=[C_IC if v >= 0 else C_IC_NEG for v in vals],
                        width=0.6, alpha=0.85)
                a_q.axhline(0, color="#94a3b8", lw=0.8)
                a_q.set_xticks(xs)
                a_q.set_xticklabels([f"Q{i+1}" for i in range(len(q))])
                mono = factor_metrics.monotonicity(q)
                ttl = "分位收益" + ("" if pd.isna(mono) else f"（单调性 {mono:+.2f}）")
                a_q.set_title(ttl, fontsize=9.5, color=C_TEXT, loc="left")
                a_q.set_ylabel("%", fontsize=8.5, color=C_MUTED)
        a_q.yaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{v:.2f}"))

        # ---- 4. 特征重要度 / 综合分数
        imp = out.pack.importance if out is not None else None
        # 双击了某个因子 ⇒ 第 4 格显示**它的分数序列**（比「综合分数」更贴题：
        # 用户点的是这个因子，就该看到这个因子怎么走的）。
        # 双击「◆ 总体组合」⇒ 还是综合分数，和默认一致。
        focus_pick = getattr(self, "_focus_key", "")
        if focus_pick and focus_pick != COMBO_KEY and focus_ser is not None \
                and len(focus_ser):
            _sc = focus_ser.dropna()
            if len(_sc) > 30:
                a_last.plot(_sc.index, _sc.to_numpy(), color=C_FACTOR, lw=0.8)
                a_last.axhline(0, color="#94a3b8", lw=0.8)
                for lv, col in ((cfg.entry_z, C_LONG_SIG), (-cfg.entry_z, C_SHORT_SIG)):
                    a_last.axhline(lv, color=col, lw=0.8, ls="--", alpha=0.75)
                a_last.set_title(f"因子分数 · {_label_of(focus_pick)}",
                                 fontsize=9.5, color=C_TEXT, loc="left")
                a_last.xaxis.set_major_locator(AutoDateLocator(maxticks=5))
                a_last.xaxis.set_major_formatter(DateFormatter("%Y"))
                a_last.tick_params(axis="x", labelsize=8)
            else:
                a_last.set_title("因子分数（样本不足）", fontsize=9.5,
                                 color=C_MUTED, loc="left")
        elif imp is not None and len(imp):
            top = imp.head(10)[::-1]
            names = [factors.spec_label(k) for k in top.index]
            a_last.barh(np.arange(len(top)), top.to_numpy(), color=C_FACTOR, alpha=0.85)
            a_last.set_yticks(np.arange(len(top)))
            a_last.set_yticklabels(names, fontsize=8)
            a_last.set_title(
                f"因子重要度 · {mlmodels.MODELS.get(cfg.model, {}).get('label', cfg.model)}",
                fontsize=9.5, color=C_TEXT, loc="left",
            )
        elif out is not None:
            sc = out.pack.score.dropna()
            if len(sc) > 30:
                a_last.plot(sc.index, sc.to_numpy(), color=C_FACTOR, lw=0.8)
                a_last.axhline(0, color="#94a3b8", lw=0.8)
                for lv, col in ((cfg.entry_z, C_LONG_SIG), (-cfg.entry_z, C_SHORT_SIG)):
                    a_last.axhline(lv, color=col, lw=0.8, ls="--", alpha=0.75)
                a_last.set_title("综合因子分数", fontsize=9.5, color=C_TEXT, loc="left")
                a_last.xaxis.set_major_locator(AutoDateLocator(maxticks=5))
                a_last.xaxis.set_major_formatter(DateFormatter("%Y"))
                a_last.tick_params(axis="x", labelsize=8)
        else:
            a_last.set_title("特征重要度（机器学习模式可用）", fontsize=9.5,
                             color=C_MUTED, loc="left")

        for a in axes.flat:
            a.title.set_fontsize(9.5)

        notes = []
        if out is not None:
            notes.extend(out.notes)
        notes.append(
            "口径：IC 为秩相关；ICIR=滚动IC均值/标准差；t 值经 Newey-West 调整"
            "（滚动窗口重叠会严重高估显著性）；分位与方向均按 PIT 滚动计算"
        )
        notes = [n for n in notes if n]
        # 「已剔除 N 个…：a、b、c…」这类说明能写到几百字，原样铺在四格图下面
        # 会把它挤矮。正文只留前一段，逐条原文进 tooltip（一条一行）。
        self.lbl_fnote.setText(" · ".join(brief_note(n) for n in notes))
        self.lbl_fnote.setToolTip("\n".join(str(n) for n in notes))

    # ---------------------------------------------------------- 截面因子分析

    def _ensure_cross_report(self, frames, ccfg, score):
        """算一遍横截面 IC，缓存起来。

        这个比时序那页便宜（因子数少），但也要遍历「因子 × 品种」，切页签时
        重算没有意义。缓存键带上分数面板的 id —— 同一条策略重跑会换一个新
        DataFrame，id 变了自然就重算。
        """
        keys = list(getattr(ccfg, "factor_keys", None) or [])
        key = f"{id(score)}|{getattr(ccfg, 'factor_mode', '')}|{','.join(keys)}"
        if self._cf_rep is not None and self._cf_key == key:
            return self._cf_rep
        try:
            rep = cross_engine.factor_report(
                frames, keys, score,
                fcfg=getattr(ccfg, "factor_cfg", None),
                reverse=getattr(ccfg, "factor_reverse", None),
            )
        except Exception as exc:  # noqa: BLE001
            rep = cross_engine.CrossReport(
                pd.DataFrame(), pd.Series(dtype=float),
                pd.Series(dtype=float), pd.Series(dtype=float),
                error=f"截面因子评估失败：{exc}",
            )
        self._cf_rep, self._cf_key = rep, key
        return rep

    def _on_cfactor_dbl(self, row: int, _col: int = 0) -> None:
        """双击截面因子表一行 → 第 1 格换成那个因子的逐期截面 IC（用户 2026-12-07）。

        `__score__`（★ 合成分数）就是默认那一条，双击它等于取消聚焦。
        截面这一页没有「分位收益 / 多空价差」的逐因子版本 —— 那是按合成分数
        分桶算的，换一个因子就得重算一遍整个截面，而且看它自己的 IC 曲线
        已经说明问题，所以只切第 1 格。
        """
        tbl = getattr(self, "tbl_cfactor", None)
        if tbl is None:
            return
        it = tbl.item(int(row), 0)
        key = str(it.data(Qt.UserRole) or "") if it is not None else ""
        if not key:
            return
        self._cfocus_key = "" if key == "__score__" else (
            "" if getattr(self, "_cfocus_key", "") == key else key)
        ctx_cross = getattr(self.ctx, "cross", None)
        if not ctx_cross:
            return
        frames, ccfg, score = ctx_cross
        rep = self._ensure_cross_report(frames, ccfg, score)
        if rep is None or not rep.ok:
            return
        try:
            with self.canvas_cf.frozen():
                self._plot_cross_factor_charts_impl(frames, ccfg, rep)
        except Exception:                        # noqa: BLE001
            pass

    def _refresh_cross_factor(self) -> None:
        """刷新截面因子分析页：表格 + 四格图。

        没有截面上下文（「多品种等权」组合）时不能装作有 —— 那个组合是每个
        品种各跑一遍时序策略再平均，根本没有「同一根 bar 上给品种排名」这回事。
        """
        tbl = getattr(self, "tbl_cfactor", None)
        if tbl is None:
            return
        ctx_cross = getattr(self.ctx, "cross", None)
        if not ctx_cross:
            self._cross_factor_placeholder()
            return
        # 算 + 画一起推迟：没人看这一页的时候算它纯属白等
        if self._defer_draw(self.canvas_cf, self._refresh_cross_factor):
            return

        frames, ccfg, score = ctx_cross
        rep = self._ensure_cross_report(frames, ccfg, score)
        if rep is None or not rep.ok:
            msg = (getattr(rep, "error", "") if rep is not None else "") \
                or "截面因子评估失败"
            self.lbl_cfrep.setText(msg)
            tbl.setRowCount(0)
            return

        def cell(text, align_right=True, bold=False, color=None):
            it = QTableWidgetItem(str(text))
            if align_right:
                it.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            if bold:
                f = it.font()
                f.setBold(True)
                it.setFont(f)
            if color:
                it.setForeground(QColor(color))
            return it

        tbl.setRowCount(0)
        for key, r in rep.table.iterrows():
            i = tbl.rowCount()
            tbl.insertRow(i)
            # 合成分数单独一行：它是真正拿去排序的东西，得一眼能找出来
            main = key == "__score__"
            name = ("★ " if main else "　") + str(r["label"])
            it_name = cell(name, False, main, C_FACTOR if main else None)
            # 双击要能定位到是哪一行：存因子键（合成分数存 `__score__`）
            it_name.setData(Qt.UserRole, str(key))
            tbl.setItem(i, 0, it_name)

            ic = r.get("ic")
            if pd.notna(ic):
                ic_color = C_IC if ic > 0 else C_IC_NEG
                tbl.setItem(i, 1, cell(f"{ic:+.4f}", True, main, ic_color))
            else:
                tbl.setItem(i, 1, cell("", True, main))

            for j, col in enumerate(("ir", "ic_pos", "t", "cover", "n"), start=2):
                v = r.get(col)
                if v is None or (isinstance(v, float) and pd.isna(v)):
                    txt = ""
                elif col == "ic_pos":
                    txt = f"{v:.0%}"
                elif col == "cover":
                    txt = f"{v:.0%}"
                elif col == "n":
                    txt = f"{int(v)}"
                elif col == "t":
                    txt = f"{v:+.2f}"
                else:
                    txt = f"{v:+.3f}"
                tbl.setItem(i, j, cell(txt, True, main))
            tbl.setRowHeight(i, 23)

        n_sig = int((rep.table["t"].abs() > 2).sum())
        self.lbl_cfrep.setText(
            f"{len(rep.table) - 1} 个因子 · 前向 {rep.horizon} 根 · "
            f"{rep.n_bars} 根 bar · {len(frames)} 个品种\n"
            f"|t|>2 的因子 {n_sig} 个（Newey-West 调整后）"
        )
        self._plot_cross_factor_charts(frames, ccfg, rep)

    def _cross_factor_placeholder(self) -> None:
        """非截面策略：把这一页说明白，而不是画一张空图。"""
        self.lbl_cfrep.setText("这一页只对截面策略有效")
        self.lbl_cfnote.setText(
            "多品种等权组合不是截面策略 —— 它是每个品种各跑一遍时序策略再把"
            "资金曲线平均，不存在「同一根 bar 上给品种排名」这回事，也就没有"
            "横截面 IC 可算。想看横截面 IC，请在「策略研究」里把策略族切到"
            "「截面对冲」或「截面选品种」。"
        )
        self.tbl_cfactor.setRowCount(0)
        with self.canvas_cf.frozen():
            fig = self.canvas_cf.fresh()
            a = fig.add_subplot(111)
            a.set_facecolor(C_BG)
            a.set_xticks([])
            a.set_yticks([])
            for spine in a.spines.values():
                spine.set_visible(False)
            a.text(0.5, 0.52, "非截面策略", ha="center", va="center",
                   fontsize=15, color=C_TEXT, transform=a.transAxes)
            a.text(0.5, 0.44, "没有横截面因子分析", ha="center", va="center",
                   fontsize=10.5, color=C_MUTED, transform=a.transAxes)

    def _plot_cross_factor_charts(self, frames, ccfg, rep) -> None:
        """四格图：截面 IC 时序 / 分位收益 / 多空价差 / 各因子 IC 条形。"""
        if self._defer_draw(self.canvas_cf, self._plot_cross_factor_charts,
                            frames, ccfg, rep):
            return
        with self.canvas_cf.frozen():
            self._plot_cross_factor_charts_impl(frames, ccfg, rep)

    def _plot_cross_factor_charts_impl(self, frames, ccfg, rep) -> None:
        fig = self.canvas_cf.fresh()
        axes = fig.subplots(2, 2)
        fig.subplots_adjust(left=0.085, right=0.975, top=0.93, bottom=0.10,
                            hspace=0.36, wspace=0.26)
        a_ic, a_q, a_sp, a_bar = axes.flat

        for a in axes.flat:
            a.set_facecolor(C_BG)
            a.grid(True, color=C_GRID, lw=0.5, alpha=0.75)
            a.set_axisbelow(True)
            for spine in ("top", "right"):
                a.spines[spine].set_visible(False)
            for spine in ("left", "bottom"):
                a.spines[spine].set_color("#cbd5e1")
            a.tick_params(colors=C_MUTED, labelsize=8.5, length=3)

        ic = rep.ic.dropna() if rep.ic is not None else pd.Series(dtype=float)
        span_days = 0.0
        if len(ic) > 1:
            try:
                span_days = (ic.index[-1] - ic.index[0]) / pd.Timedelta(days=1)
            except TypeError:
                span_days = float(len(ic))

        def date_axis(a):
            # `maxticks=5` 在 2~3 年的区间上会让 AutoDateLocator 挑不出合适的
            # 刻度间隔（它会打一条 "unable to pick an appropriate interval"
            # 的警告，然后退回一个很怪的默认值）。截面策略的回测窗口常常正好
            # 是这种长度，所以这里给一个 3~7 的区间
            a.xaxis.set_major_locator(AutoDateLocator(minticks=3, maxticks=7))
            # 只写年份时，一年里的几个刻度会全变成同一个「2023」，看着像重影。
            # 跨度越短，标签就写得越细
            if span_days <= 400:
                fmt = "%m-%d"
            elif span_days <= 2000:
                fmt = "%y/%m"
            else:
                fmt = "%Y"
            a.xaxis.set_major_formatter(DateFormatter(fmt))
            a.tick_params(axis="x", labelsize=8)

        # ---- 1. 逐期截面 IC：默认画合成分数，双击某因子行就画它自己的
        _fk = getattr(self, "_cfocus_key", "")
        _ics = dict(getattr(rep, "ic_series", None) or {})
        if _fk and _fk in _ics:
            ic = pd.Series(_ics[_fk]).dropna()
            _who = str(rep.table.loc[_fk, "label"]) if _fk in rep.table.index else _fk
        else:
            _fk = ""
            _who = "合成分数"
        if len(ic) > 10:
            win = max(5, min(60, len(ic) // 8))
            a_ic.plot(ic.index, ic.to_numpy(), color=C_IC, lw=0.7, alpha=0.45)
            smooth = ic.rolling(win, min_periods=max(2, win // 2)).mean()
            a_ic.plot(smooth.index, smooth.to_numpy(), color=C_IC, lw=1.4)
            a_ic.axhline(0, color="#94a3b8", lw=0.8)
            mu = float(ic.mean())
            a_ic.axhline(mu, color=C_IC_NEG, lw=0.9, ls="--", alpha=0.85)
            a_ic.set_title(
                f"{_who} · 逐期截面 IC（均值 {mu:+.3f}，{win} 期平滑）",
                fontsize=9.5, color=C_TEXT, loc="left",
            )
            date_axis(a_ic)
        else:
            a_ic.set_title(f"{_who} · 逐期截面 IC（样本不足）",
                           fontsize=9.5, color=C_MUTED, loc="left")
        a_ic.yaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{v:.2f}"))

        # ---- 2. 分位收益：Q1 最弱、Qq 最强，柱子该一级级抬高
        q = rep.quantile.dropna() if rep.quantile is not None else pd.Series(dtype=float)
        if len(q):
            xs = np.arange(len(q))
            vals = q.to_numpy(dtype=float) * 100
            a_q.bar(xs, vals, color=[C_IC if v >= 0 else C_IC_NEG for v in vals],
                    width=0.62, alpha=0.85)
            a_q.axhline(0, color="#94a3b8", lw=0.8)
            a_q.set_xticks(xs)
            a_q.set_xticklabels([f"Q{int(b)}" for b in q.index])
            mono = factor_metrics.monotonicity(q)
            ttl = "分位平均相对收益"
            if not pd.isna(mono):
                ttl += f"（单调性 {mono:+.2f}）"
            a_q.set_title(ttl, fontsize=9.5, color=C_TEXT, loc="left")
            a_q.set_ylabel("%", fontsize=8.5, color=C_MUTED)
        else:
            a_q.set_title("分位平均相对收益（样本不足）",
                          fontsize=9.5, color=C_MUTED, loc="left")
        a_q.yaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{v:.2f}"))

        # ---- 3. 多空价差累计净值：只做「最强一组减最弱一组」，不含择时
        sp = rep.spread.dropna() if rep.spread is not None else pd.Series(dtype=float)
        if len(sp) > 2:
            nav = sp.to_numpy(dtype=float)
            a_sp.plot(sp.index, nav, color=C_FACTOR, lw=1.2)
            a_sp.fill_between(sp.index, 1.0, nav, color=C_FACTOR, alpha=0.12)
            a_sp.axhline(1.0, color="#94a3b8", lw=0.8, ls="--")
            tot = float(nav[-1] - 1.0)
            a_sp.set_title(
                f"多空价差 · 最强一组减最弱一组（累计 {tot*100:+.1f}%）",
                fontsize=9.5, color=C_TEXT, loc="left",
            )
            date_axis(a_sp)
        else:
            a_sp.set_title("多空价差（样本不足）", fontsize=9.5,
                           color=C_MUTED, loc="left")
        a_sp.yaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{v:.2f}"))

        # ---- 4. 各因子横截面 IC：横向条形，一眼看出谁在拖后腿
        tab = rep.table.dropna(subset=["ic"]) if rep.table is not None else pd.DataFrame()
        tab = tab[tab["ic"].notna()]
        if len(tab):
            tab = tab.sort_values("ic")
            names = [("★ " if k == "__score__" else "") + str(r["label"])
                     for k, r in tab.iterrows()]
            vals = tab["ic"].to_numpy(dtype=float)
            # 双击选中的那一条加深（合成分数本来就是 `C_FACTOR`）
            colors = [(C_FACTOR if k == "__score__" or k == _fk
                       else (C_IC if v >= 0 else C_IC_NEG))
                      for k, v in zip(tab.index, vals)]
            ys = np.arange(len(tab))
            a_bar.barh(ys, vals, color=colors, alpha=0.88)
            a_bar.axvline(0, color="#94a3b8", lw=0.8)
            a_bar.set_yticks(ys)
            a_bar.set_yticklabels(names, fontsize=8)
            a_bar.set_title("各因子截面 IC", fontsize=9.5, color=C_TEXT, loc="left")
            a_bar.xaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{v:.2f}"))
            if len(tab) > 9:
                a_bar.tick_params(axis="y", labelsize=7)
        else:
            a_bar.set_title("各因子截面 IC（样本不足）", fontsize=9.5,
                            color=C_MUTED, loc="left")

        for a in axes.flat:
            a.title.set_fontsize(9.5)

        notes = [
            "口径：每根 bar 上先给这批品种的因子值和下一段相对收益各排一次名次，"
            "再算两者的秩相关；相对收益 = 该品种前向收益 − 当期截面均值"
        ]
        wname = {"risk": "风险平价", "equal": "等权", "score": "按分数"}.get(
            getattr(ccfg, "weight", "risk"), "")
        if wname:
            notes.append(f"实际下单的资金分配是「{wname}」，这张图只看因子排序能力，不含权重")
        notes.append("多空价差按「最强一组减最弱一组」等权合成，不含调仓成本和滑点")
        self.lbl_cfnote.setText(" · ".join(n for n in notes if n))

    # ---------------------------------------------------------- 实时

    def patch_last_bar(self, merged: pd.DataFrame) -> None:
        """实时推送：把还没走完的那根 bar 的最新价刷到图上，不重算策略。

        只有用户正停在最新一段时才动 —— 滚到历史位置时窗口最后一根是历史 bar，
        改它等于篡改历史。
        """
        view = self._k_view
        if self.df is None or view is None or not len(view):
            return
        ts = merged.index[-1]
        if view.index[-1] != ts:
            return
        cols = [c for c in ("open", "high", "low", "close", "volume") if c in merged.columns]
        for c in cols:
            if c in self.df.columns:
                self.df.loc[ts, c] = merged.loc[ts, c]
            view.loc[ts, c] = merged.loc[ts, c]
        # 🔴 同根内**不再整图重建**：`_render_kline_impl()` 开头就
        # `canvas.fresh()`，一次 500~900ms，实时刷价格时主线程一半以上时间
        # 在重画只差几毛钱的图（这就是「实时中卡壳」）。blit 路径只改最后一根
        # 的 wick / body / 量柱三个集合的顶点，再把存好的背景贴回来，10ms 量级。
        # 出界（价格超出当前 y 范围）/ 根数变了 / 没有背景 ⇒ 自动回落整图重建。
        if self._k_blit_last():
            return
        self._render_kline()

    def _blit_miss(self, why: str) -> None:
        """记一次 blit 回落（排障用）。

        blit 失败就等于整图重建（实测 168ms），3 次/秒就吃掉一半主线程 ——
        用户看到的就是「切到研究页就卡」。这里按原因计数，累计 20 次打一行，
        既能看到「压根没成功过」，也不会每帧刷屏。
        """
        try:
            st = getattr(self, "_blit_stat", None)
            if st is None:
                st = self._blit_stat = {}
            st[why] = st.get(why, 0) + 1
            total = sum(st.values())
            if total % 20 == 0:
                top = sorted(st.items(), key=lambda kv: -kv[1])[:3]
                print(f"[BLIT] 累计回落 {total} 次："
                      + "、".join(f"{k}×{v}" for k, v in top), flush=True)
        except Exception:                    # noqa: BLE001
            pass

    def _k_prepare_blit(self) -> None:
        """整图重建之后存背景 + 记下最后一根的坐标范围，供同根内 blit。"""
        self._k_bg = None
        self._k_live = None
        try:
            cv = self.canvas_k
            cv.draw()
            fig = getattr(cv, "fig", None) or cv.figure   # 画布包装类叫 fig，Agg 叫 figure
            self._k_bg = cv.copy_from_bbox(fig.bbox)
            ax, axv = self._k_axes[0], self._k_axes[1]
            self._k_live = {
                "n": int(len(self._k_bars)),
                "ylim": ax.get_ylim(),
                "vylim": axv.get_ylim(),
                "arts": [a for a in (getattr(self, "_k_wick", None),
                                     getattr(self, "_k_body", None),
                                     getattr(self, "_k_vol", None)) if a is not None],
            }
        except Exception as exc:                        # noqa: BLE001
            # 拿不到背景就老老实实走整图重建 —— 只是慢，不会错
            logging.getLogger("ttrade.result_view").debug("blit 背景没存上：%r", exc)
            self._k_bg = None
            self._k_live = None

    def _k_blit_last(self) -> bool:
        """只重画**最后一根**（背景贴回 + 三个集合改顶点）。成功返回 True。

        顶点改动一律「原地写」：`PolyCollection` 的路径对象被复用，
        `set_paths` 会重建整批路径（几千根），那就又回到几百毫秒了。
        """
        st = self._k_live
        if not st or self._k_bg is None:
            self._blit_miss("no-bg")
            return False
        view = self._k_bars
        if view is None or len(view) != st["n"] or not len(view):
            self._blit_miss(f"n-changed {len(view) if view is not None else 'None'}"
                            f"!={st.get('n')}")
            return False
        i = len(view) - 1
        try:
            o = float(view["open"].iloc[i])
            h = float(view["high"].iloc[i])
            l = float(view["low"].iloc[i])
            c = float(view["close"].iloc[i])
            v = float(view["volume"].iloc[i])
        except Exception:                              # noqa: BLE001
            return False
        lo, hi = st["ylim"]
        if not (lo <= l and h <= hi):
            self._blit_miss(f"out-of-range l={l:.1f} h={h:.1f} ylim=({lo:.1f},{hi:.1f})")
            return False           # 出界要重算 y 轴，只能整图重建
        half = 0.31 if len(view) < 400 else (0.375 if len(view) < 1200 else 0.45)
        span = max(float(hi - lo), 1e-9)
        eps = span * 0.0008
        top = c if c >= o else o
        bottom = o if c >= o else c
        if top - bottom < eps:
            top = bottom + eps
        try:
            # 影线：最后一个线段
            segs = self._k_wick.get_segments()
            segs[-1] = [[i, l], [i, h]]
            self._k_wick.set_segments(segs)
            # 实体：最后一个 4 顶点路径
            x0, x1 = i - half, i + half
            # 🔴 顶点必须**原地按原形状写**：PolyCollection 的路径是「闭合」的，
            # 4 个角的矩形在 Path 里实际是 5 个点（末点重复首点）+ CLOSEPOLY。
            # 直接赋 4 个点会 `ValueError: Invalid codes array`（2026-12-03 实测），
            # blit 就悄悄回落成整图重建了 —— 看着「没变快」但没有任何报错。
            _set_last_quad(self._k_body, x0, bottom, x1, top)
            vtop = max(v, float(st["vylim"][1]) * 1e-6 or 1e-9)
            _set_last_quad(self._k_vol, x0, 0.0, x1, vtop)
            cv = self.canvas_k
            cv.restore_region(self._k_bg)
            for a in st["arts"]:
                a.axes.draw_artist(a)
            fig = getattr(cv, "fig", None) or cv.figure
            cv.blit(fig.bbox)
            return True
        except Exception as exc:                       # noqa: BLE001
            # 正常回落是设计，不刷屏；但要能统计到 —— 「怎么没变快」的排查
            # 全靠这个计数（2026-12-11「切到研究页就卡」）。
            logging.getLogger("ttrade.result_view").debug("blit 回落：%r", exc)
            self._blit_miss(f"exc {type(exc).__name__}")
            return False
