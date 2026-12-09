"""端到端对拍：实盘 `_signal()` 带缓存 vs 不带缓存，信号逐位相同。"""
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np

from ttrade import factor_cache as FC
from ttrade import factors as F
from ttrade import replay, strategy_runner as SR, tqdata
from ttrade.strategy_store import StrategyConfig


def make_runner():
    r = SR.PortfolioRunner.__new__(SR.PortfolioRunner)
    r._qfq_base = {}
    r._gap_note = {}
    r._frame_retry = {}
    r._diag = None
    r._diagw = lambda *a, **k: None
    r._base_note = lambda *a, **k: None
    r._log = lambda *a, **k: None
    r._feed_is_tq = True
    r.feed = None
    r._switch_seen = {}
    r._qfq_base_stamp = 0.0
    r._notes = {}
    r._aux_warned = set()
    r._aux_fresh_at = {}
    r._watch = {}
    r._aux_cache = {}
    r._period_frames = {}
    return r


df = tqdata.load_main("RB", "SHFE", "1h", adjust="qfq")
keys = list(F.FACTORS)[:72]

base = dict(sid="__t", name="t", symbol="RB", exchange="SHFE", period="1h",
            family="factor", factor_mode="single", factor_keys=keys,
            account="")
try:
    cfg = StrategyConfig(**base)
except TypeError:
    base.pop("factor_keys")
    cfg = StrategyConfig(**base)
    cfg.factor_keys = keys

def signal_at(sub, cache):
    st = types.SimpleNamespace(cfg=cfg, title=lambda: "t", fac_cache=cache,
                               theo_lots=0, based=False, based_target=0,
                               target=0, signal=0, last_action="", frame_ok=True,
                               frame_note="", last_bar=None, sid="__t")
    return SR.PortfolioRunner._signal(make_runner(), st, sub)

# ① 全量
st_bad = []
cache = FC.FactorCache()
for cut in range(1, 4):
    sub = df.iloc[: len(df) - 4 + cut]
    a = signal_at(sub, None)          # 全量
    b = signal_at(sub, cache)         # 增量（第 1 次全量暖，之后增量）
    print(f"第 {cut} 根: 全量={a} 增量={b}")
    if a != b:
        st_bad.append(cut)
print()
print("信号对拍:", "全部一致" if not st_bad else f"不一致 {st_bad}")
print("cache:", cache.stats)
os._exit(0 if not st_bad else 1)
