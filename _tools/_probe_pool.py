import json
import sys
import numpy as np
import pandas as pd
sys.path.insert(0, r"D:/ChanQuant-Dev")
from ttrade import cross as CX
from ttrade import cross_live as XL
from ttrade import replay
from ttrade import strategy_store as S
from ttrade import tqdata

PORT = r"C:/Users/Administrator/AppData/Local/ChanQuant/portfolio.json"
raw = json.load(open(PORT, encoding="utf-8"))
cfg = S.StrategyConfig.from_dict(next(c for c in raw if c.get("sid") == "95e7f36c7902"))
bt = replay.make_bt(replay.market_of(cfg), replay.resolve_allow_short(cfg), cfg)
ccfg = replay.cross_config(cfg, bt, period=cfg.period)
print("pool:", ccfg.pool_mode, ccfg.pool_keys, ccfg.pool_top_pct, ccfg.pool_min,
      ccfg.pool_reb, ccfg.pool_reb_unit)
print("factor:", ccfg.factor_mode, len(ccfg.factor_keys), ccfg.factor_keys[:5])

frames = {}
for key in cfg.symbols:
    sym, ex = replay.split_key(key, replay.market_of(cfg))
    try:
        df = tqdata.load_main(sym, ex, cfg.period, adjust="qfq")
    except Exception:
        continue
    if df is None or df.empty:
        continue
    try:
        from ttrade.auxdata import attach_for_period
        df = attach_for_period(df, sym, ex, cfg.period)
    except Exception:
        pass
    frames[key] = replay.window(df, cfg.range_years)
print("frames", len(frames))

fcfg = CX._factor_cfg(ccfg)
score_src = CX.score_panel(frames, list(ccfg.factor_keys), ccfg.factor_reverse,
                           mode=ccfg.factor_mode, fcfg=fcfg,
                           label_mode=ccfg.label_mode, base_period=cfg.period)
pool_src = CX.score_panel(frames, list(ccfg.pool_keys), ccfg.pool_reverse,
                          mode=ccfg.pool_mode, fcfg=fcfg,
                          label_mode=ccfg.label_mode)
print("score", score_src.shape, "valid", int(score_src.notna().sum().sum()),
      "last row", int(score_src.iloc[-1].notna().sum()))
print("pool ", pool_src.shape, "valid", int(pool_src.notna().sum().sum()),
      "last row", int(pool_src.iloc[-1].notna().sum()))
want = CX._apply_pool(score_src, pool_src, ccfg.pool_top_pct, ccfg.pool_min,
                      reb=ccfg.pool_reb, reb_unit=ccfg.pool_reb_unit)
print("回测 _apply_pool: valid", int(want.notna().sum().sum()),
      "last", int(want.iloc[-1].notna().sum()))

x = XL.CrossLive(cfg, bt)
got = x._pool_apply(score_src, pool_src, ccfg)
print("实盘 _pool_apply: valid", int(got.notna().sum().sum()),
      "last", int(got.iloc[-1].notna().sum()),
      "pool_keep", sum(x.pool_keep.values()) if x.pool_keep else None,
      "/", len(x.pool_keep or {}))
d = (want - got).abs()
both = want.isna() & got.isna()
diff = (~both) & (want.isna() | got.isna() | (d > 1e-9))
print("行数不同?", want.shape, got.shape, "不一致格数", int(diff.to_numpy().sum()))
if diff.to_numpy().any():
    ii, jj = np.nonzero(diff.to_numpy())
    for k in range(min(5, len(ii))):
        i, j = ii[k], jj[k]
        print("  ", want.index[i], want.columns[j], "回测", want.iloc[i, j], "实盘", got.iloc[i, j])

# ---- 合成数据的暂存差异
print("\n--- 合成")
idx = pd.date_range("2025-01-01", periods=120, freq="D")
cols = [f"S{i}" for i in range(8)]
rng = np.random.default_rng(7)
pool = pd.DataFrame(rng.normal(size=(120, 8)), index=idx, columns=cols)
score = pd.DataFrame(rng.normal(size=(120, 8)), index=idx, columns=cols)
cfg2 = CX.CrossConfig(pool_mode="multi", pool_keys=["x"], pool_top_pct=50,
                      pool_reb=3, pool_reb_unit="day")
w2 = CX._apply_pool(score, pool, 50.0, 0, reb=3, reb_unit="day")
x2 = XL.CrossLive(S.StrategyConfig(), None)
g2 = pd.DataFrame([x2._pool_apply(score.iloc[:i+1], pool.iloc[:i+1], cfg2).iloc[-1]
                   for i in range(120)], index=idx, columns=cols)
d2 = (w2 - g2).abs()
bad = (~(w2.isna() & g2.isna())) & (w2.isna() | g2.isna() | (d2 > 1e-9))
print("不一致格数", int(bad.to_numpy().sum()))
for k in np.argwhere(bad.to_numpy())[:8]:
    i, j = k
    print(" ", idx[i], cols[j], "want", w2.iloc[i, j], "got", g2.iloc[i, j],
          "tick行", i % 3 == 0)
