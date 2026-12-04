# -*- coding: utf-8 -*-
"""复现：油脂截面对冲（截面 ML）查看回测选短区间报「样本太短」。

验证修复后：短样本能用已训练 pkl 直接打分回测。
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ttrade import cross as CX
from ttrade import cross_ml as XML
from ttrade import replay
from ttrade import strategy_store as SS
from ttrade import tqdata

path = os.path.join(os.environ["LOCALAPPDATA"], "ChanQuant", "portfolio.json")
all_cfg = json.load(open(path, encoding="utf-8"))
raw = next(x for x in all_cfg if "油脂" in x.get("name", "") and "截面" in x.get("name", ""))
cfg = SS.StrategyConfig.from_dict(raw)
print("CFG", cfg.name, "sid", cfg.sid, "family", cfg.family,
      "weight", cfg.cross_weight, "mode", cfg.factor_mode,
      "keys", len(cfg.factor_keys), "symbols", len(cfg.symbols))
art_path = XML.artifact_path(cfg.sid)
print("ART", art_path, os.path.exists(art_path))

why = XML.check_artifact(cfg)
print("CHECK", why or "OK")
if why:
    sys.exit(0)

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

bt = replay.make_bt(mk, replay.resolve_allow_short(cfg), cfg)
ccfg = replay.cross_config(cfg, bt, period=cfg.period)
print("ML_SID", repr(ccfg.ml_artifact_sid))

# 短样本：只留最后 120 根（滚动训练肯定跑不了）
short = {k: v.iloc[-120:] for k, v in frames.items()}
out = CX.run(short, ccfg, bt, label="artifact-short")
print("SHORT OK", out.ok, out.error)
if out.ok:
    print("  score", out.score.shape, "weights", out.weights.shape)
