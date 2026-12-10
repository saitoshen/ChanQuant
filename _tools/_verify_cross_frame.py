"""截面腿的帧校验：没有实时 bar 时，新旧实现交出的帧是否一致。

用户现场：截面对冲策略大面积仓位不一致。怀疑是 `build_frame` 在
`live_mode=True` 且无实时 bar 时返回 GAP（新）vs 返回历史/空（旧），
导致截面腿退到 `_cross_history_only`，各腿末根不齐 → 排序错位。
"""
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pandas as pd

from ttrade import frame_build as FB
from ttrade import tqdata

exec(open("_tools/_diff_frame.py", encoding="utf-8").read().split("CASES =")[0])


def empty_serial(period, n=1):
    """造一个「订阅了但还没回填」的天勤序列：全占位行。"""
    now = pd.Timestamp.now()
    return pd.DataFrame({
        "datetime": [int(now.value)] * n,
        "open": [float("nan")] * n, "high": [float("nan")] * n,
        "low": [float("nan")] * n, "close": [float("nan")] * n,
        "volume": [0.0] * n, "open_oi": [0.0] * n, "close_oi": [0.0] * n,
    })


CASES = [("IC", "CFFEX", "1d_tq"), ("RB", "SHFE", "1d_tq"),
         ("AG", "SHFE", "1d_tq"), ("IC", "CFFEX", "1h"),
         ("RB", "SHFE", "5m")]

print(f"{'品种':6s}{'周期':8s}{'旧实现':>10s}{'新实现':>10s}  状态")
bad = 0
for sym, ex, per in CASES:
    st_old = make_st(sym, ex, per)
    old = make_runner()._signal_frame_legacy(st_old, empty_serial(per))
    f = FB.build_frame(FB.FrameReq(symbol=sym, exchange=ex, period=per,
                                   live=None, live_mode=True, need_feed=False))
    new = f.df
    o, n = (0 if old is None else len(old)), (0 if new is None else len(new))
    # 旧实现这里返回空表（调用方跳过），新实现应同样「不算信号」而不是给别的东西
    flag = "OK"
    if o == 0 and n == 0:
        flag = "两边都空（一致）"
    elif o > 0 and n > 0 and old.index.equals(new.index):
        flag = "两边同帧"
    else:
        flag = "⚠ 不一致"
        bad += 1
    print(f"{sym:6s}{per:8s}{o:>10d}{n:>10d}  {flag}  {f.status}")

print()
print("结论:", "✅ 截面腿不会因为「无实时 bar」被区别对待" if not bad else f"❌ {bad} 处不一致")
os._exit(0 if not bad else 1)
