"""截面腿一致性校验：日线截面在「没有实时 bar」时，各腿末根是否对齐。

用户现场：截面对冲策略大面积仓位不一致。
用户补充：「截面策略本身就是不需要每个时刻计算的，只在调仓的时刻计算」。

所以关键只有一条：**调仓那一刻，一篮子里每条腿的帧末根必须是同一根**，
否则横截面排序就是假的。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pandas as pd

from ttrade import frame_build as FB
from ttrade import tqdata

# 模拟调仓时刻「实时段还没回填」：给一个全占位的天勤序列
def placeholder_serial(period):
    now = pd.Timestamp.now()
    return pd.DataFrame({
        "datetime": [int(now.value)],
        "open": [float("nan")], "high": [float("nan")], "low": [float("nan")],
        "close": [float("nan")], "volume": [0.0],
        "open_oi": [0.0], "close_oi": [0.0],
    })


# 一篮子腿（股指截面 + 有色截面各取几个）
BASKETS = {
    "股指期货截面对冲2": [("IC", "CFFEX"), ("IF", "CFFEX"), ("IM", "CFFEX")],
    "有色截面对冲": [("CU", "SHFE"), ("AL", "SHFE"), ("ZN", "SHFE"),
                     ("NI", "SHFE"), ("SN", "SHFE")],
}

print(f"{'篮子':22s}{'腿':10s}{'帧尾':22s}{'根数':>8s}  状态")
bad = 0
for bname, legs in BASKETS.items():
    ends = []
    for sym, ex in legs:
        f = FB.build_frame(FB.FrameReq(symbol=sym, exchange=ex,
                                       period="1d_tq", live=None,
                                       live_mode=True, need_feed=False))
        end = f.df.index[-1] if len(f.df) else None
        ends.append(end)
        print(f"{bname[:21]:22s}{sym:10s}{str(end):22s}{len(f.df):>8d}  {f.status}")
    # 关键：所有腿的末根必须相同
    uniq = {e for e in ends if e is not None}
    if len(uniq) > 1:
        print(f"  ⚠ 末根不一致：{sorted(str(x) for x in uniq)}")
        bad += 1
    elif not uniq:
        print("  ⚠ 全部无数据")
        bad += 1
    else:
        print(f"  ✅ 末根对齐：{next(iter(uniq))}")
    print()

# 旧实现（空 live）会返回空表 ⇒ 各腿都 0 根，看起来"对齐"其实一个都没算
print("对比旧实现：传 live=空序列时 return live（空表），调用方跳过本腿 ——")
print("  若一篮子里有腿能拿到 live、有腿拿不到，末根就岔开了。")
print()
print("结论:", "✅ 新实现各腿口径一致" if not bad else f"❌ {bad} 个篮子末根不齐")
os._exit(0 if not bad else 1)
