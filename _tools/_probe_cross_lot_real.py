# -*- coding: utf-8 -*-
"""真实配置：同一调仓行、末尾多几根 bar，验证 risk 权重不再漂移。"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ttrade import cross_live as XL
from ttrade import replay
from ttrade import strategy_store as SS
from ttrade import tqdata

path = os.path.join(os.environ["LOCALAPPDATA"], "ChanQuant", "portfolio.json")
all_cfg = json.load(open(path, encoding="utf-8"))
raw = next(x for x in all_cfg if "截面" in x.get("name", "") and "对冲" in x.get("name", ""))
cfg = SS.StrategyConfig.from_dict(raw)
print("CFG", cfg.name, "period", cfg.period, "symbols", len(cfg.symbols),
      "weight", cfg.cross_weight, "mode", cfg.cross_mode)
bt = replay.make_bt(replay.market_of(cfg), replay.resolve_allow_short(cfg), cfg)

mk = replay.market_of(cfg)
frames_all = {}
for key in cfg.symbols:
    sym, ex = replay.split_key(key, mk)
    try:
        df = tqdata.load_main(sym, ex, cfg.period, adjust="qfq")
    except Exception:
        continue
    if df is not None and not df.empty:
        frames_all[key] = replay.window_of(df, cfg, live=True)
if not frames_all:
    print("NO FRAMES")
    sys.exit(1)
L = min(len(v) for v in frames_all.values())
print("FRAMES", len(frames_all), "minlen", L)

# 截到同一调仓行的两个长度：用 CrossLive.due 找 row，然后前后各取N根
idx = XL.union_index(frames_all)
x0 = XL.CrossLive(cfg, bt)
due, why = x0.due(frames_all)
print("full due", due, why, "bpd", x0.bpd, "step", x0.step)
step = x0.step
row_now = max(0, (len(idx) - 1) // step) * step
print("idx len", len(idx), "row_now", row_now, "step", step)

# 用 row_now 往前 3 根 / 往后 2 根，保证 row 相同
base = row_now + 1  # 让 row_now 成为最后调仓行
for extra in (0, 3):
    cut = {}
    for k, df in frames_all.items():
        # 按 idx 位置裁，保留到 row_now + extra
        end_pos = min(len(idx) - 1, row_now + extra)
        end_ts = idx[end_pos]
        c = df.loc[:end_ts]
        if len(c) > 1:
            cut[k] = c
    x = XL.CrossLive(cfg, bt)
    w, note = x.decide(cut)
    if w is None:
        print(f"extra={extra} NO WEIGHT {note}")
        continue
    print(f"extra={extra} row={x.at_row} nonzero={int((w.abs()>1e-9).sum())}")
    print("   ", {k: round(float(v), 4) for k, v in w[w.abs() > 1e-9].items()})
