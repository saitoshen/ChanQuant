# -*- coding: utf-8 -*-
"""因子面板：单品种、单周期、**逐个因子**看效用，和「策略研究」页共用同一套算法。

## 为什么单独开一页

「策略研究」页是**组合**视角：选几个因子 → 合成一个分数 → 回测一条净值。想回答
「这个品种上，仓单因子和动量因子谁更有用」时，组合回测给不出答案 —— 只能一个
一个删掉再跑，跑十次还不一定能分清是哪个因子在起作用。

这一页反过来：点一次「分析」，把**因子库里所有因子**在该品种该周期上的 IC / ICIR /
t 值算一遍排进左边的表；再在「单因子」下拉里换，右边就换那个因子的 IC 时序、
衰减、分位收益和一条「这个因子单独当策略」的绩效对比。

## 口径（和策略研究页一致，不许另开一套）

- 行情：`DataStore.get()` —— 期货日线走 Tushare CSV、分钟走天勤 DuckDB（qfq），
  和回测/实盘同一份；衍生列（展期/期权）也在里面，所以那些因子算得出来。
- 统计：`factor_metrics.factor_report()` —— 就是「策略研究」页那张 IC 表的来源。
- 单因子回测：`fstrat.run_factor_strategy(df, "single", [key], cfg)` → 走
  `run_backtest()` + `buy_and_hold()`，和组合页的对照口径一致（同杠杆、不爆仓停）。
- 画图：直接复用 `ResultView` 的「因子分析」和「绩效」两页，四格图和绩效曲线
  一处实现两处挂载，不会出现「这边改好了那边还是老图」。
"""

from __future__ import annotations

import json
import os
import traceback

import pandas as pd

from PySide6.QtCore import QObject, Qt, QThread, Signal
from PySide6.QtWidgets import (QAbstractItemView, QComboBox, QDoubleSpinBox,
                               QFormLayout, QFrame,
                               QHBoxLayout, QLabel, QPushButton, QSpinBox,
                               QSplitter, QVBoxLayout, QWidget)

from ttrade import factor_metrics, factors as F, replay, specs
from ttrade import factor_strategy as fstrat
from ttrade import paths, tqdata
from ttrade.backtest import buy_and_hold, run_backtest

from .range_picker import RangePicker
from .result_view import ResultView, ViewCtx

C_TEXT = "#0f172a"
C_MUTED = "#64748b"

#: 左栏能选的周期。用 `tqdata.PERIODS` 里的**源周期**键（合成周期在上面做，
#: 因子窗口按交易日折算，所以这里不需要列出 2d/1w 那种多日线）
PERIOD_CHOICES = ("1d_tq", "1h", "30m", "15m", "5m")

#: 本金 / 资金比例：和「策略研究」页的默认值一致，只为了让绩效对比有同一把尺子
PRINCIPAL = 1_000_000.0
CAPITAL_PCT = 20.0


def _settings_path() -> str:
    return os.path.join(paths.user_dir(), "factor_panel.json")


def load_settings() -> dict:
    """读参数存档。文件不存在 / 坏了都返回空 dict，不抛。

    用户 2026-12-05：面板上调好的参数不能「切走再回来又变回默认」。
    """
    try:
        with open(_settings_path(), encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def save_settings(data: dict) -> None:
    """原子替换写盘（写到一半断电不会留下半个 JSON）。"""
    path = _settings_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except OSError:
        pass


def clip_range(df, rng, warm: int = 0):
    """按 `RangePicker.value()` 裁一段，返回 `(这一段, 起点 Timestamp|None)`。

    `warm` 是「起点前多留几根」：因子是滚动标准化的，直接从起点切会让前
    `window` 根全是 NaN —— 图上白一大段、绩效也少一段。所以裁的时候往前多留
    `warm` 根给因子预热，返回值里带着真正的起点，调用方据此把预热段从**净值/
    交易**里去掉（预热只算因子，不进净值）。
    """
    if df is None or df.empty:
        return df, None
    years, start, end = rng or (0, "", "")
    cut = None
    if start:
        try:
            cut = pd.Timestamp(start)
        except Exception:                    # noqa: BLE001
            cut = None
    elif years:
        cut = df.index[-1] - pd.DateOffset(years=int(years))
    if cut is not None:
        pos = int(df.index.searchsorted(cut))
        if pos >= len(df) - 2:
            return df, None                   # 区间里没数据（起点比库尾还晚）
        head = max(0, pos - max(0, int(warm)))
        df = df.iloc[head:]
    if end:
        try:
            df = df[df.index <= pd.Timestamp(end)]
        except Exception:                    # noqa: BLE001
            pass
    return df, cut


def bt_for(market: str, key: str):
    """成本 / 乘数 / 保证金：按品种查，和回测页同一个入口。"""
    sym, _, ex = key.rpartition("_")
    # 🔴 **多空都做**（用户 2026-12-05）：这一页是「这个因子有没有效」的体检，
    # 因子本来就按滚动 IC 定向（能翻空），只做多等于把一半信号砍掉，
    # 出来的绩效既不是因子的真实贡献、也没法和做空侧对比。
    bt = replay.make_bt(market, True)
    bt.sizing = "capital"
    bt.capital = PRINCIPAL * CAPITAL_PCT / 100.0
    bt.initial_cash = PRINCIPAL
    try:
        bt.multiplier = specs.multiplier(sym)
    except Exception:                            # noqa: BLE001
        pass
    try:
        bt.margin_rate = specs.margin_rate(sym)
    except Exception:                            # noqa: BLE001
        pass
    if market == "cn":
        try:
            from ttrade import costs

            costs.apply(bt, sym, ex, None, market="cn")
        except Exception:                        # noqa: BLE001
            pass
    return bt


def run_single(raw_all, market: str, key: str, factor_key: str, window: int,
               entry_z: float, exit_z: float, rng=(0, "", ""),
               method: str = "z", orient: str = "auto") -> dict:
    """跑一个因子：裁区间 → 算信号 → 回测 → 买入持有基准。

    **后台「分析」和界面里换因子/换区间走的是同一个函数** —— 两处各写一遍，
    换因子看到的曲线和首次分析出来的必然会有细微差别，而且没人会去比。
    """
    cfg = fstrat.FactorConfig(
        window=int(window), method=str(method or "z"), entry_z=float(entry_z),
        exit_z=float(exit_z), horizon=5, orient=str(orient or "auto"))
    run_df, cut = clip_range(raw_all, rng, warm=int(window))
    if run_df is None or len(run_df) < 60:
        raise RuntimeError("回测区间里没有足够的数据（换一个区间或补一次行情）")
    out = fstrat.run_factor_strategy(run_df, "single", [factor_key], cfg)
    bt = bt_for(market, key)
    # 🔴 预热段（区间起点之前那 `window` 根）**只用来算因子**，不许开仓：
    # 不清零的话信号会从预热段就开始动，净值和交易笔数都比区间多一截，
    # 用户按「近两年」看到的其实是「两年 + 一年预热」。
    bt_df = out.df
    if cut is not None and "signal" in getattr(bt_df, "columns", []):
        bt_df = bt_df.copy()
        bt_df.loc[bt_df.index < cut, "signal"] = 0
    res = run_backtest(bt_df, bt, label=out.label or factor_key)
    # 买入持有也是「区间起点买入」：拿预热段建仓会平白多出一段超额
    hold_df = run_df.loc[run_df.index >= cut] if cut is not None else run_df
    bh = buy_and_hold(hold_df if len(hold_df) > 2 else run_df, bt)
    return {"df": out.df, "raw": run_df, "res": res, "bh": bh, "cfg": cfg,
            "label": out.label, "cut": cut, "rng": rng}


class _Worker(QObject):
    """后台算：全因子统计（第一次）+ 选中因子的单因子回测。"""

    done = Signal(object)
    failed = Signal(str)

    def __init__(self, store, key: str, period: str, market: str,
                 factor_key: str, window: int, entry_z: float,
                 exit_z: float, rng=(0, "", ""), method: str = "z",
                 orient: str = "auto") -> None:
        super().__init__()
        self.store = store
        self.key = key
        self.period = period
        self.market = market
        self.factor_key = factor_key
        self.window = window
        self.entry_z = entry_z
        self.exit_z = exit_z
        #: `RangePicker.value()` 的 `(years, start, end)`
        self.rng = rng or (0, "", "")
        self.method = method
        self.orient = orient

    def run(self) -> None:
        try:
            df = self.store.get(self.key, self.period)
            if df is None or len(df) < 300:
                raise RuntimeError(
                    f"{self.key} 的{tqdata.PERIOD_LABEL.get(self.period, self.period)}"
                    "只有 %d 根，算不出因子（至少 300 根）"
                    % (0 if df is None else len(df)))
            raw = df.copy()
            cfg = fstrat.FactorConfig(
                window=int(self.window), method="z",
                entry_z=float(self.entry_z), exit_z=float(self.exit_z),
                horizon=5)
            # ① 全因子一览：这一张表**不随选中因子变**（用户明确要求）
            keys = F.filter_by_market(self.market)
            rep = factor_metrics.factor_report(
                raw, keys, horizon=cfg.horizon, window=cfg.window,
                method=cfg.method)
            # ② 选中因子单独当策略跑一遍 → 绩效对比曲线（和界面里换因子同一段代码）
            got = run_single(raw, self.market, self.key, self.factor_key,
                             self.window, self.entry_z, self.exit_z, self.rng,
                             method=self.method, orient=self.orient)
            got["rep"] = rep
            got["raw_all"] = raw
            self.done.emit(got)
        except Exception:                        # noqa: BLE001
            self.failed.emit(traceback.format_exc(limit=3))

    def _bt(self):
        return bt_for(self.market, self.key)


class FactorPanel(QWidget):
    """因子面板：左边参数 + 分析，右边因子分析（上）与绩效对比（下）。"""

    def __init__(self, stores: dict, parent=None) -> None:
        super().__init__(parent)
        self.stores = stores or {}
        self.market = "cn"
        self._thread = None
        self._worker = None
        self._busy = False

        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(12)
        root.addWidget(self._build_sidebar())

        self.view = ResultView("single", self)
        pages = dict(self.view.pages())
        # 🔴 single 视图里绩效那页叫「绩效对比」（组合视图才叫「绩效」）。取名取
        # 不到就会静默退回一个空 QWidget —— 界面上是一块白板，看不出是取错了。
        perf = pages.get("绩效对比") or pages.get("绩效")
        if perf is None:                         # 真取不到就报出来，别留白板
            raise RuntimeError(f"ResultView 页签里没有绩效页：{list(pages)}")
        split = QSplitter(Qt.Vertical)
        split.setChildrenCollapsible(False)
        split.addWidget(pages["因子分析"])
        split.addWidget(perf)
        split.setSizes([520, 420])
        root.addWidget(split, 1)
        # 双击因子表某一行 ⇒ 切到那个因子（用户 2026-12-05）：右上四格图和右下
        # 绩效换成它的，左边「单因子」下拉跟着变。
        # 表格默认 `NoSelection`，这里放开成「整行单选」—— 双击要有落点，用户
        # 也得看见自己点的是哪一行。
        tbl = getattr(self.view, "tbl_factor", None)
        if tbl is not None:
            tbl.setSelectionBehavior(QAbstractItemView.SelectRows)
            tbl.setSelectionMode(QAbstractItemView.SingleSelection)
            tbl.cellDoubleClicked.connect(self._on_factor_row)
        # 构造完就把「市场 → 品种 → 因子」填上：不填的话下拉是空的，用户点
        # 「分析」只会得到一句「先选品种和因子」，看着像页面坏了
        self._fill_symbols()
        self._restore()          # 再把上次调好的参数盖回来（重启也保留）

    # ---- 左栏 ----

    def _build_sidebar(self) -> QWidget:
        card = QFrame()
        card.setObjectName("Card")
        card.setFixedWidth(300)
        lay = QVBoxLayout(card)
        lay.setContentsMargins(12, 12, 12, 12)
        lay.setSpacing(8)

        cap = QLabel("因子面板")
        cap.setStyleSheet(f"font-size: 14px; font-weight: 600; color: {C_TEXT};")
        lay.addWidget(cap)
        hint = QLabel("单个品种上，逐个因子看效用。点「分析」先把全库因子算一遍。")
        hint.setObjectName("Hint")
        hint.setWordWrap(True)
        lay.addWidget(hint)

        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        form.setHorizontalSpacing(8)
        form.setVerticalSpacing(6)

        self.cb_market = QComboBox()
        for mk, label in (("cn", "国内期货"), ("cn_stock", "A 股"), ("us", "美股")):
            self.cb_market.addItem(label, mk)
        self.cb_market.currentIndexChanged.connect(self._on_market)
        form.addRow("市场", self.cb_market)

        self.cb_symbol = QComboBox()
        self.cb_symbol.setMinimumWidth(160)
        self.cb_symbol.currentIndexChanged.connect(self._on_ui)
        form.addRow("品种", self.cb_symbol)

        self.cb_period = QComboBox()
        for p in PERIOD_CHOICES:
            self.cb_period.addItem(tqdata.PERIOD_LABEL.get(p, p), p)
        self.cb_period.currentIndexChanged.connect(self._on_ui)
        form.addRow("周期", self.cb_period)

        self.cb_factor = QComboBox()
        self.cb_factor.setMinimumWidth(160)
        self.cb_factor.currentIndexChanged.connect(self._on_factor)
        form.addRow("单因子", self.cb_factor)

        self.sp_window = QSpinBox()
        self.sp_window.setRange(20, 1000)
        self.sp_window.setValue(252)
        self.sp_window.setToolTip("因子标准化窗口，也是 IC 的统计窗口（交易日）")
        self.sp_window.valueChanged.connect(self._on_ui)
        form.addRow("因子窗口", self.sp_window)

        self.sp_entry = QDoubleSpinBox()
        self.sp_entry.setRange(0.1, 3.0)
        self.sp_entry.setSingleStep(0.1)
        self.sp_entry.setValue(1.0)
        self.sp_entry.setToolTip("分数超过它就开仓（单因子模式下就是因子 z 值）")
        self.sp_entry.valueChanged.connect(self._on_ui)
        form.addRow("进场阈值", self.sp_entry)

        self.sp_exit = QDoubleSpinBox()
        self.sp_exit.setRange(-2.0, 2.0)
        self.sp_exit.setSingleStep(0.1)
        self.sp_exit.setValue(0.3)
        self.sp_exit.setToolTip("分数回落到它就平仓；负值表示「反向到足够强才平」")
        self.sp_exit.valueChanged.connect(self._on_ui)
        form.addRow("出场阈值", self.sp_exit)

        # 因子参数：标准化口径 + 定向。和研究页那两组是同一批取值
        # （`FactorConfig.method` / `FactorConfig.orient`）——
        # 口径不同会让同一个因子「在这页有用、在策略里没用」，所以必须能显式选。
        self.cb_method = QComboBox()
        self.cb_method.addItem("z-score（±4 截断）", "z")
        self.cb_method.addItem("分位（rank）", "rank")
        self.cb_method.setToolTip(
            "z-score：滚动标准化并截断到 ±4，保留幅度信息；\n"
            "分位：滚动分位，阈值不敏感、对毛刺免疫，但丢幅度")
        self.cb_method.currentIndexChanged.connect(self._on_param)
        form.addRow("标准化", self.cb_method)

        self.cb_orient = QComboBox()
        self.cb_orient.addItem("自动（滚动 IC 定向）", "auto")
        self.cb_orient.addItem("固定：因子高做多", "long_high")
        self.cb_orient.addItem("固定：因子低做多", "long_low")
        self.cb_orient.setToolTip(
            "自动：按滚动 IC 的符号定多空方向（PIT，不看未来）；\n"
            "固定：因子值高（或低）就做多，方向不随行情翻转")
        self.cb_orient.currentIndexChanged.connect(self._on_param)
        form.addRow("因子方向", self.cb_orient)

        # 回测区间：和研究页同一个控件（`RangePicker`），默认「全部历史」。
        # 🔴 它只影响**绩效对比那一段**和图上区间；IC/ICIR 那张表是全库全量算的，
        # 换区间不会重算 —— 否则换一下就转几秒，用户只是想换段时间看曲线。
        self.cb_range = RangePicker()
        self.cb_range.changed.connect(self._on_range)
        form.addRow("回测区间", self.cb_range)
        lay.addLayout(form)

        self.btn_analyze = QPushButton("分析")
        self.btn_analyze.clicked.connect(lambda: self.analyze())
        lay.addWidget(self.btn_analyze)

        self.lbl_state = QLabel("")
        self.lbl_state.setObjectName("Hint")
        self.lbl_state.setWordWrap(True)
        lay.addWidget(self.lbl_state)
        lay.addStretch(1)
        return card

    # ---- 联动 ----

    def set_market(self, market: str) -> None:
        """外部（主窗口切市场）同步过来。

        🔴 **同一个市场就什么都不做**（2026-12-05 用户：切走再回来参数被重置了）。
        以前这里 `else: self._fill_symbols()` —— 每次切回本页都把下拉重建一遍，
        用户挑好的品种/因子就回到第一项。
        """
        idx = self.cb_market.findData(market)
        if idx >= 0 and idx != self.cb_market.currentIndex():
            self.cb_market.setCurrentIndex(idx)

    def _on_market(self) -> None:
        self._fill_symbols()
        self._save()

    def _on_factor(self) -> None:
        """换单因子：**不重算**，直接拿缓存里的行情重跑这一个因子画图。

        用户 2026-12-04：换单因子不该「重新算一遍」。IC/ICIR 那张表是全库一次算
        好的，跟选中哪个因子无关；换因子只有「四格图 + 绩效曲线」要换，单因子
        回测是几百毫秒的量级，同步跑完就行，不必再起线程转圈。
        """
        self._save()
        if self._busy or not self.cb_factor.count():
            return
        if getattr(self, "_raw_all", None) is not None:
            self._run_cached()

    def _on_param(self) -> None:
        """换标准化口径 / 定向：同样只重跑当前因子。"""
        self._save()
        if self._busy or getattr(self, "_raw_all", None) is None:
            return
        self._run_cached()

    def _on_range(self) -> None:
        """换回测区间：同样只重跑当前这一个因子。"""
        self._save()
        if self._busy or getattr(self, "_raw_all", None) is None:
            return
        self._run_cached()

    def _snapshot(self) -> dict:
        """当前左栏的全部参数（存档用）。"""
        rng = self.cb_range.value()
        return {
            "market": self.cb_market.currentData() or "cn",
            "symbol": self.cb_symbol.currentData() or "",
            "period": self.cb_period.currentData() or "1d_tq",
            "factor": self.cb_factor.currentData() or "",
            "window": int(self.sp_window.value()),
            "entry": float(self.sp_entry.value()),
            "exit": float(self.sp_exit.value()),
            "method": self.cb_method.currentData() or "z",
            "orient": self.cb_orient.currentData() or "auto",
            "range_years": int(rng[0] or 0),
            "bt_start": str(rng[1] or ""),
            "bt_end": str(rng[2] or ""),
        }

    def _save(self) -> None:
        if getattr(self, "_restoring", False):
            return
        save_settings(self._snapshot())

    def _on_ui(self) -> None:
        """纯粹因为「用户动了控件」—— 存盘即可，不自动重算。

        自动重算看着贴心，实际很烦：改一个数字就转圈，而且他可能还想接着改
        第二个。真要算的时候点「分析」（或者换因子/区间那两个会顺带重跑）。
        """
        self._save()

    def _restore(self) -> None:
        """把上次的参数盖回来。找不到的键就当默认值，不报错。"""
        cfg = load_settings()
        if not cfg:
            return
        self._restoring = True
        try:
            mk = str(cfg.get("market") or "cn")
            i = self.cb_market.findData(mk)
            if i >= 0:
                self.cb_market.setCurrentIndex(i)
            self._fill_symbols()
            for cb, key in ((self.cb_symbol, "symbol"), (self.cb_period, "period"),
                            (self.cb_factor, "factor"), (self.cb_method, "method"),
                            (self.cb_orient, "orient")):
                v = cfg.get(key)
                if not v:
                    continue
                j = cb.findData(str(v))
                if j >= 0:
                    cb.setCurrentIndex(j)
            for sp, key in ((self.sp_window, "window"), (self.sp_entry, "entry"),
                            (self.sp_exit, "exit")):
                v = cfg.get(key)
                if isinstance(v, (int, float)):
                    sp.setValue(type(sp.value())(v))
            years = int(cfg.get("range_years") or 0)
            start = str(cfg.get("bt_start") or "")
            end = str(cfg.get("bt_end") or "")
            if years or start or end:
                self.cb_range.set_value(years, start, end)
        except Exception:                        # noqa: BLE001 - 坏存档按默认跑
            pass
        finally:
            self._restoring = False

    def _on_factor_row(self, row: int, _col: int) -> None:
        """双击因子表一行 → 把「单因子」下拉切过去（后续走同一套缓存重算）。"""
        tbl = getattr(self.view, "tbl_factor", None)
        if tbl is None:
            return
        it = tbl.item(int(row), 0)
        key = str(it.data(Qt.UserRole) or "") if it is not None else ""
        if not key:
            return
        idx = self.cb_factor.findData(key)
        if idx < 0:
            # 这一行是别的市场的因子（表里只列本市场的，理论上不会走到）；
            # 真走到了就明说，别让用户以为双击没反应
            self.lbl_state.setText(f"「{key}」不在当前品种的因子列表里")
            return
        tbl.selectRow(int(row))
        if idx == self.cb_factor.currentIndex():
            # 已经选中它了：`currentIndexChanged` 不会发，手动重画一次
            self._save()
            if getattr(self, "_raw_all", None) is not None:
                self._run_cached()
            return
        self.cb_factor.setCurrentIndex(idx)      # 触发 `_on_factor` → 缓存重跑

    def _run_cached(self) -> None:
        """用首次「分析」缓存下来的行情，重跑当前因子（+ 当前区间）。"""
        fkey = self.cb_factor.currentData()
        if not fkey:
            return
        try:
            got = run_single(self._raw_all, self.market,
                             self.cb_symbol.currentData() or "", fkey,
                             self.sp_window.value(), self.sp_entry.value(),
                             self.sp_exit.value(), self.cb_range.value(),
                             method=self.cb_method.currentData(),
                             orient=self.cb_orient.currentData())
        except Exception as exc:                 # noqa: BLE001
            self.lbl_state.setText(f"这个因子算不出来：{type(exc).__name__}: {exc}")
            return
        self._show(got)

    def _fill_symbols(self) -> None:
        """重建品种下拉。**保留当前选择**（按 key 找回），切市场/切页不会重置。"""
        keep = self.cb_symbol.currentData()
        self.market = self.cb_market.currentData() or "cn"
        store = self.stores.get(self.market)
        keys = list(getattr(store, "symbols", []) or []) if store else []
        self.cb_symbol.blockSignals(True)
        self.cb_symbol.clear()
        for k in keys:
            self.cb_symbol.addItem(k, k)
        idx = self.cb_symbol.findData(keep) if keep else -1
        if idx > 0:
            self.cb_symbol.setCurrentIndex(idx)
        self.cb_symbol.blockSignals(False)
        self._fill_factors()

    def _fill_factors(self) -> None:
        keep = self.cb_factor.currentData()
        keys = F.filter_by_market(self.market)
        self.cb_factor.blockSignals(True)
        self.cb_factor.clear()
        for k in keys:
            spec = F.FACTORS.get(k)
            self.cb_factor.addItem(getattr(spec, "label", k) or k, k)
        idx = self.cb_factor.findData(keep) if keep else -1
        if idx > 0:
            self.cb_factor.setCurrentIndex(idx)
        self.cb_factor.blockSignals(False)

    # ---- 分析 ----

    def analyze(self, report_reuse: bool = False) -> None:
        """跑一次分析。`report_reuse=True` 表示「只换单因子」，IC 表沿用上次的结果。"""
        if self._busy:
            self.lbl_state.setText("正在算，等这一轮结束…")
            return
        key = self.cb_symbol.currentData()
        fkey = self.cb_factor.currentData()
        if not key or not fkey:
            self.lbl_state.setText("先选品种和因子")
            return
        store = self.stores.get(self.market)
        if store is None:
            self.lbl_state.setText("这个市场还没有本地数据")
            return
        self._busy = True
        self.btn_analyze.setEnabled(False)
        self.lbl_state.setText("计算中…（全库因子一遍约几秒）")
        self._thread = QThread(self)
        self._worker = _Worker(store, key, self.cb_period.currentData(),
                               self.market, fkey, self.sp_window.value(),
                               self.sp_entry.value(), self.sp_exit.value(),
                               self.cb_range.value(),
                               method=self.cb_method.currentData(),
                               orient=self.cb_orient.currentData())
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.run)
        self._worker.done.connect(self._on_done)
        self._worker.failed.connect(self._on_failed)
        self._worker.done.connect(self._thread.quit)
        self._worker.failed.connect(self._thread.quit)
        self._thread.finished.connect(self._on_finished)
        self._thread.start()

    def _on_done(self, got: dict) -> None:
        # 缓存下来给「换因子 / 换区间」复用：行情只读一次、IC 表只算一次
        self._raw_all = got.pop("raw_all", None)
        self._rep = got.get("rep")
        self._show(got)

    def _show(self, got: dict) -> None:
        cfg = got["cfg"]
        ctx = ViewCtx(
            symbol=self.cb_symbol.currentData() or "",
            name=self.cb_symbol.currentText(),
            exchange=(self.cb_symbol.currentData() or "").rpartition("_")[2],
            period=self.cb_period.currentData(),
            market=self.market,
            label=got.get("label") or self.cb_factor.currentText(),
            # 区间：`range_years` 决定标题写「近 N 年」，`bt_start` 决定图从哪天起
            range_years=(got.get("rng") or (0, "", ""))[0] or None,
            bt_start=str(got.get("cut").date()) if got.get("cut") is not None else "",
            factor_cfg=cfg,
            selected_keys=[self.cb_factor.currentData()],
        )
        self.view.show_result(got["df"], got["raw"], got["res"], got["bh"], ctx)
        self._rep_done = True
        rep = got.get("rep") if got.get("rep") is not None else getattr(self, "_rep", None)
        self.lbl_state.setText(self._summary(rep, self.cb_factor.currentData()))

    @staticmethod
    def _summary(rep, fkey: str) -> str:
        if rep is None or getattr(rep, "empty", True):
            return "因子评估失败（换个周期或补一次数据）"
        try:
            row = rep[rep["key"] == fkey]
            if row.empty:
                return f"共 {len(rep)} 个因子；选中的 {fkey} 不在本市场因子库里"
            r = row.iloc[0]
            return (f"共 {len(rep)} 个因子（按 |IC| 排序）。{r['label']}："
                    f"IC {float(r['ic_mean']):.3f}，ICIR {float(r['ir']):.2f}，"
                    f"t {float(r['t']):.2f}，单调 {float(r['mono']):.2f}")
        except Exception:                        # noqa: BLE001
            return f"共 {len(rep)} 个因子"

    def _on_failed(self, msg: str) -> None:
        tail = (msg or "").strip().splitlines()[-1] if msg else "未知错误"
        self.lbl_state.setText(f"分析失败：{tail}")

    def _on_finished(self) -> None:
        self._busy = False
        self.btn_analyze.setEnabled(True)
        for attr in ("_thread", "_worker"):
            obj = getattr(self, attr, None)
            if obj is not None:
                obj.deleteLater()
            setattr(self, attr, None)

    # ---- 主窗口切市场时同步 ----

    def reload(self) -> None:
        self._fill_symbols()
