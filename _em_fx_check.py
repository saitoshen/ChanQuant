"""实测东财两条独立因子：能不能取到、标签对不对、有没有把「今天」那根未收盘的收进来。"""
import sys
sys.path.insert(0, r"D:/ChanQuant-Dev")

import pandas as pd
from ttrade import macro as M

print("今天 =", pd.Timestamp.today())
for code in ("usdcnh_em", "dxy_em"):
    s = M.fetch(code)
    print(f"\n== {code}  rows={0 if s is None else len(s)}")
    if s is None or not len(s):
        continue
    print("  区间", s.index[0].date(), "→", s.index[-1].date())
    print("  末 6 行:")
    print(s.tail(6).to_string())
    last = s.index[-1]
    print("  末行是否 < 今天:", last < pd.Timestamp.today().normalize())
    # 周末行 / 周五行结构
    w = pd.Series(s.index.dayofweek).value_counts().sort_index()
    names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    print("  星期结构:", {names[k]: int(v) for k, v in w.items()})
    # 年行数
    yc = s.groupby(s.index.year).size()
    print("  每年行数(近 6 年):", {int(k): int(v) for k, v in yc.tail(6).items()})
