# -*- coding: utf-8 -*-
"""复现「有色截面对冲 → 查看回测 → K线与信号/阶段分析」的崩溃。"""
import json
import os
import sys
import traceback

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.pop("QT_QPA_PLATFORM", None)

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QApplication, QTabWidget, QVBoxLayout, QWidget

from gui.app import STYLE_SHEET
from gui.result_view import ResultView, ViewCtx
from ttrade import replay, strategy_store as SS, tqdata

app = QApplication.instance() or QApplication([])
app.setStyleSheet(STYLE_SHEET)
app.setFont(QFont("Microsoft YaHei", 9))

path = os.path.join(os.environ["LOCALAPPDATA"], "ChanQuant", "portfolio.json")
d = json.load(open(path, encoding="utf-8"))
raw = next(x for x in d if x.get("name") == "有色截面对冲")
cfg = SS.StrategyConfig.from_dict(raw)
print("CFG", cfg.name, cfg.family, cfg.period, cfg.range_years,
      cfg.bt_start, cfg.bt_end, len(cfg.symbols))

mk = replay.market_of(cfg)
frames = {}
for key in cfg.symbols:
    sym, ex = replay.split_key(key, mk)
    try:
        df = tqdata.load_main(sym, ex, cfg.period, adjust="qfq")
    except Exception as exc:
        print("LOAD FAIL", key, exc)
        continue
    if df is not None and not df.empty:
        frames[key] = df
print("FRAMES", len(frames), [len(v) for v in list(frames.values())[:3]])

rp = replay.run_cross(cfg, frames)
print("REPLAY", rp.ok, rp.error, "trades", len(rp.res.trades) if rp.ok else "",
      "leg_frames", len(rp.leg_frames))
if not rp.ok:
    sys.exit(1)
for k, v in list(rp.leg_frames.items())[:3]:
    print("LEG", k, list(v.columns), len(v))

ctx = ViewCtx(
    symbol=cfg.symbol, name=cfg.name, exchange=cfg.exchange,
    period=cfg.period, market=mk, label=rp.label,
    range_years=cfg.range_years or None,
    bt_start=cfg.bt_start or "", bt_end=cfg.bt_end or "",
    long_only=rp.long_only, bars_per_year=rp.bars_per_year,
    overlay=False, selected_keys=[], leg_frames=rp.leg_frames,
    cross=getattr(rp, "cross", None),
)

host = QWidget()
host.setAttribute(Qt.WA_DontShowOnScreen, True)
lay = QVBoxLayout(host)
tabs = QTabWidget()
lay.addWidget(tabs)
host.show()
app.processEvents()

view = ResultView("portfolio", host)
for name, page in view.pages():
    tabs.addTab(page, name)
app.processEvents()
try:
    view.show_result(None, None, rp.res, None, ctx,
                     trades=[(t.symbol or rp.label, t) for t in rp.res.trades])
    print("SHOW RESULT OK")
except Exception:
    print("SHOW RESULT FAIL")
    traceback.print_exc()

for what, fn in (("KLINE", view._draw_kline), ("STAGES", view._refresh_stages)):
    try:
        fn()
        print(what, "OK")
    except Exception:
        print(what, "FAIL")
        traceback.print_exc()

# 按用户截图里的操作：切到一个具体的腿，再切 K 线 / 阶段页
for cb in (view.cb_chart_sym, *(getattr(view, "_leg_combos", None) or [])):
    if cb is None:
        continue
    i = cb.findData("AG_SHFE")
    if i >= 0:
        cb.setCurrentIndex(i)
app.processEvents()
try:
    view._on_chart_sym_changed()
    view._on_leg_changed()
    print("LEG SELECT OK", view._leg_key(), len(view._k_trades()))
except Exception:
    traceback.print_exc()
for name, page in view.pages():
    if name in ("K线与信号", "阶段分析"):
        tabs.setCurrentWidget(page)       # 真切过去，触发 Show → 补画
        app.processEvents()
        # 离屏窗口收不到子控件 Show，显式再画一次（真窗口由 eventFilter 补）
        if name == "K线与信号":
            view._draw_kline()
        else:
            view._refresh_stages()
        app.processEvents()
        page.grab().save(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                      f"_shot_cross_{'kline' if name == 'K线与信号' else 'stages'}.png"))
        print("SHOT", name, "pending", len(view._pending_draw))

print("DONE")
