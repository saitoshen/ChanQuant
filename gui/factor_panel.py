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

import traceback

from PySide6.QtCore import QObject, Qt, QThread, Signal
from PySide6.QtWidgets import (QComboBox, QDoubleSpinBox, QFormLayout, QFrame,
                               QHBoxLayout, QLabel, QPushButton, QSpinBox,
                               QSplitter, QVBoxLayout, QWidget)

from ttrade import factor_metrics, factors as F, replay, specs
from ttrade import factor_strategy as fstrat
from ttrade import tqdata
from ttrade.backtest import buy_and_hold, run_backtest

from .result_view import ResultView, ViewCtx

C_TEXT = "#0f172a"
C_MUTED = "#64748b"

#: 左栏能选的周期。用 `tqdata.PERIODS` 里的**源周期**键（合成周期在上面做，
#: 因子窗口按交易日折算，所以这里不需要列出 2d/1w 那种多日线）
PERIOD_CHOICES = ("1d_tq", "1h", "30m", "15m", "5m")

#: 本金 / 资金比例：和「策略研究」页的默认值一致，只为了让绩效对比有同一把尺子
PRINCIPAL = 1_000_000.0
CAPITAL_PCT = 20.0


class _Worker(QObject):
    """后台算：全因子统计（第一次）+ 选中因子的单因子回测。"""

    done = Signal(object)
    failed = Signal(str)

    def __init__(self, store, key: str, period: str, market: str,
                 factor_key: str, window: int, entry_z: float,
                 exit_z: float) -> None:
        super().__init__()
        self.store = store
        self.key = key
        self.period = period
        self.market = market
        self.factor_key = factor_key
        self.window = window
        self.entry_z = entry_z
        self.exit_z = exit_z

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
            # ② 选中因子单独当策略跑一遍 → 绩效对比曲线
            out = fstrat.run_factor_strategy(raw, "single", [self.factor_key], cfg)
            bt = self._bt()
            res = run_backtest(out.df, bt, label=out.label or self.factor_key)
            bh = buy_and_hold(raw, bt)
            self.done.emit({"df": out.df, "raw": raw, "res": res, "bh": bh,
                            "cfg": cfg, "rep": rep, "label": out.label})
        except Exception:                        # noqa: BLE001
            self.failed.emit(traceback.format_exc(limit=3))

    def _bt(self):
        """成本 / 乘数 / 保证金：按品种查，和回测页同一个入口。"""
        sym, _, ex = self.key.rpartition("_")
        bt = replay.make_bt(self.market, False)
        bt.sizing = "capital"
        bt.capital = PRINCIPAL * CAPITAL_PCT / 100.0
        bt.initial_cash = PRINCIPAL
        try:
            bt.multiplier = specs.multiplier(sym)
        except Exception:                        # noqa: BLE001
            pass
        try:
            bt.margin_rate = specs.margin_rate(sym)
        except Exception:                        # noqa: BLE001
            pass
        if self.market == "cn":
            try:
                from ttrade import costs

                costs.apply(bt, sym, ex, None, market="cn")
            except Exception:                    # noqa: BLE001
                pass
        return bt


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
        # 构造完就把「市场 → 品种 → 因子」填上：不填的话下拉是空的，用户点
        # 「分析」只会得到一句「先选品种和因子」，看着像页面坏了
        self._fill_symbols()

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
        form.addRow("品种", self.cb_symbol)

        self.cb_period = QComboBox()
        for p in PERIOD_CHOICES:
            self.cb_period.addItem(tqdata.PERIOD_LABEL.get(p, p), p)
        form.addRow("周期", self.cb_period)

        self.cb_factor = QComboBox()
        self.cb_factor.setMinimumWidth(160)
        self.cb_factor.currentIndexChanged.connect(self._on_factor)
        form.addRow("单因子", self.cb_factor)

        self.sp_window = QSpinBox()
        self.sp_window.setRange(20, 1000)
        self.sp_window.setValue(252)
        self.sp_window.setToolTip("因子标准化窗口，也是 IC 的统计窗口（交易日）")
        form.addRow("因子窗口", self.sp_window)

        self.sp_entry = QDoubleSpinBox()
        self.sp_entry.setRange(0.1, 3.0)
        self.sp_entry.setSingleStep(0.1)
        self.sp_entry.setValue(1.0)
        self.sp_entry.setToolTip("分数超过它就开仓（单因子模式下就是因子 z 值）")
        form.addRow("进场阈值", self.sp_entry)

        self.sp_exit = QDoubleSpinBox()
        self.sp_exit.setRange(-2.0, 2.0)
        self.sp_exit.setSingleStep(0.1)
        self.sp_exit.setValue(0.3)
        self.sp_exit.setToolTip("分数回落到它就平仓；负值表示「反向到足够强才平」")
        form.addRow("出场阈值", self.sp_exit)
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
        """外部（主窗口切市场）同步过来。"""
        idx = self.cb_market.findData(market)
        if idx >= 0 and idx != self.cb_market.currentIndex():
            self.cb_market.setCurrentIndex(idx)
        else:
            self._fill_symbols()

    def _on_market(self) -> None:
        self._fill_symbols()

    def _on_factor(self) -> None:
        """换单因子：只重跑这一个因子（不重算 IC 表），右边换成它的图。"""
        if self._busy or not self.cb_factor.count():
            return
        if getattr(self, "_rep_done", False):
            self.analyze(report_reuse=True)

    def _fill_symbols(self) -> None:
        self.market = self.cb_market.currentData() or "cn"
        store = self.stores.get(self.market)
        keys = list(getattr(store, "symbols", []) or []) if store else []
        self.cb_symbol.blockSignals(True)
        self.cb_symbol.clear()
        for k in keys:
            self.cb_symbol.addItem(k, k)
        self.cb_symbol.blockSignals(False)
        self._fill_factors()

    def _fill_factors(self) -> None:
        keys = F.filter_by_market(self.market)
        self.cb_factor.blockSignals(True)
        self.cb_factor.clear()
        for k in keys:
            spec = F.FACTORS.get(k)
            self.cb_factor.addItem(getattr(spec, "label", k) or k, k)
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
                               self.sp_entry.value(), self.sp_exit.value())
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.run)
        self._worker.done.connect(self._on_done)
        self._worker.failed.connect(self._on_failed)
        self._worker.done.connect(self._thread.quit)
        self._worker.failed.connect(self._thread.quit)
        self._thread.finished.connect(self._on_finished)
        self._thread.start()

    def _on_done(self, got: dict) -> None:
        cfg = got["cfg"]
        ctx = ViewCtx(
            symbol=self.cb_symbol.currentData() or "",
            name=self.cb_symbol.currentText(),
            exchange=(self.cb_symbol.currentData() or "").rpartition("_")[2],
            period=self.cb_period.currentData(),
            market=self.market,
            label=got.get("label") or self.cb_factor.currentText(),
            factor_cfg=cfg,
            selected_keys=[self.cb_factor.currentData()],
        )
        self.view.show_result(got["df"], got["raw"], got["res"], got["bh"], ctx)
        self._rep_done = True
        rep = got.get("rep")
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
