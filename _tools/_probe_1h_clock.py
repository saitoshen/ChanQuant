"""查 1h 的 bar 起点集合：库里到底有没有 11:00 这根，和天勤序列口径比一比。

背景（2026-12-09 SBBox）：天勤源的 1h 策略在 12:58 帧尾停在 10:00，而柜台源
（拼天勤影子）的同一品种 1h 帧尾是 11:00 —— 两个口径对不上。要么天勤把
11:00-11:30 这半根并进 10:00，要么柜台那条自己造了一根。先看库。
"""
import sys, os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import pandas as pd
from ttrade import tqdata, symbols_info

for sym, ex in (("CF", "CZCE"), ("SA", "CZCE")):
    df = tqdata.load_main(sym, ex, "1h", adjust="qfq")
    print(f"\n===== {sym}_{ex} 1h  共 {len(df)} 根  库尾 {df.index[-1]} =====")
    d = df[df.index >= "2026-12-07"]
    for t in d.index:
        print("   ", t)
    # 按「时刻」统计最近 20 天里出现过哪些 bar 起点
    times = sorted({t.strftime("%H:%M") for t in df.index[-200:]})
    print("  最近 200 根的起点时刻集合:", times)
    print("  时段:", symbols_info.session_ranges(sym, ex))
