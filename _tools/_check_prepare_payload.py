# -*- coding: utf-8 -*-
"""组合页取数三元组的**拆包**校验：`run_replay_job` 必须把它们分别递到
`replay.run_cross` 的对应形参上。真跑一遍引擎太慢，这里把 `run_cross` 换成探针。
"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from ttrade import replay
import gui.portfolio_page as PP

seen = {}


def probe(cfg, frames, **kw):
    seen["cfg"] = cfg
    seen["frames"] = frames
    seen.update(kw)
    return "OK"


orig = replay.run_cross
replay.run_cross = probe
try:
    cfg = object()
    frames = {"A_SHFE": 1}
    extra = {"A_SHFE": {"1h": 2}}
    s1 = {"A_SHFE": 3}
    s2 = None
    out = PP.run_replay_job(cfg, "cross", (frames, extra, (s1, s2)))
    assert out == "OK", out
    assert seen["frames"] is frames, "行情没传对"
    assert seen["timing_extra"] is extra and seen["factor_extra"] is extra, \
        f"跨周期行情没传对：{sorted(seen)}"
    assert seen["step1_frames"] is s1, "第一步周期的行情没传下去"
    assert seen["step2_frames"] is s2, "第二步周期的行情没传下去"
    # 老的两元组还得能用（单品种 / 多品种那条路）
    seen.clear()
    PP.run_replay_job(cfg, "cross", (frames, extra))
    assert seen["step1_frames"] is None and seen["step2_frames"] is None
    print("[PASS] 三元组拆包正确，两元组向后兼容")
finally:
    replay.run_cross = orig
