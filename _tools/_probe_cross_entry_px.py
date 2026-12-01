# -*- coding: utf-8 -*-
"""真实配置：截面冷启动的「回测末笔 + 建仓价 / 建仓日」抽出来看一遍。

用户 2026-12-01：「截面策略的当日盈亏和持仓盈亏，也要按照其余策略的当日盈亏
和持仓盈亏计算方式来显示」。要能按两档基准算，冷启动就必须带出**回测那一笔
的真实建仓价和建仓日**，不能拿冷启动那一刻的现价 + 今天顶上去。

    python _tools/_probe_cross_entry_px.py 化工
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ttrade import cross_live as XL
from ttrade import daylimit
from ttrade import replay
from ttrade import strategy_store as SS
from ttrade import tqdata

want = sys.argv[1] if len(sys.argv) > 1 else "化工"
path = os.path.join(os.environ["LOCALAPPDATA"], "ChanQuant", "portfolio.json")
all_cfg = json.load(open(path, encoding="utf-8"))
raw = next(x for x in all_cfg
           if want in x.get("name", "") and "截面" in x.get("name", "")
           and "对冲" in x.get("name", ""))
cfg = SS.StrategyConfig.from_dict(raw)
print("CFG", cfg.name, "period", cfg.period, "symbols", len(cfg.symbols),
      "weight", cfg.cross_weight, "mode", cfg.cross_mode)
bt = replay.make_bt(replay.market_of(cfg), replay.resolve_allow_short(cfg), cfg)

mk = replay.market_of(cfg)
frames = {}
for key in cfg.symbols:
    sym, ex = replay.split_key(key, mk)
    try:
        df = tqdata.load_main(sym, ex, cfg.period, adjust="qfq")
    except Exception as exc:  # noqa: BLE001
        print("  skip", key, exc)
        continue
    if df is not None and not df.empty:
        frames[key] = replay.window_of(df, cfg, live=True)
print("FRAMES", len(frames))

pos = XL.backtest_terminal_positions(cfg, bt, frames)
if pos is None:
    print("POS = None（播种会退回老路径）")
    sys.exit(1)
today = daylimit.trading_day()
print("today_td", today)
for key, info in sorted(pos.items()):
    lots = int(info.get("lots", 0) or 0)
    if not lots:
        continue
    epx = float(info.get("entry_px", 0) or 0)
    eday = str(info.get("entry_day", "") or "")
    df = frames.get(key)
    last = float(df["close"].iloc[-1]) if df is not None and len(df) else 0.0
    mult = 1.0
    try:
        from ttrade import symbols_info
        sym, ex = replay.split_key(key, mk)
        mult = float(symbols_info.info(sym, ex).get("mult") or 1.0)
    except Exception:  # noqa: BLE001
        pass
    pos_pnl = (last - epx) * lots * mult
    print(f"{key:14s} {lots:+5d} 手  建仓 {eday} @ {epx:.2f}  末根收盘 {last:.2f}  "
          f"持仓盈亏 {pos_pnl:+,.0f}  {'隔夜仓' if eday and eday < today else '今仓'}")
