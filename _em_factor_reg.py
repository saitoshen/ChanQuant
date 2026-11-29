"""确认两条东财因子已注册、能算、在界面上不会因为「没数据」被剔掉。"""
import sys
sys.path.insert(0, r"D:/ChanQuant-Dev")

import pandas as pd
from ttrade import factors as F
from ttrade import factors_macro as FM
from ttrade import tqdata as TQ

print("FACTORS 总数:", len(F.FACTORS), " 宏观:", F._MACRO_FACTORS)
for k in ("macro_usdcnh", "macro_usdcnh_em", "macro_dxy", "macro_dxy_em"):
    spec = F.FACTORS.get(k)
    print(f"  {k:20s} {'有' if spec else '缺'}  {spec.label if spec else ''}")

df = TQ.load_main("IM", "CFFEX", "5m", "qfq", start="2026-06-01")
keys = ["macro_usdcnh", "macro_usdcnh_em", "macro_dxy", "macro_dxy_em"]
keep = F.filter_available(df, keys)
print("\n5m 帧上可用:", keep)
for k in keys:
    s = F.raw(df, k)
    print(f"  {k:20s} 非空 {s.notna().sum():5d} / {len(s):5d}   末值 {s.iloc[-1]:.4f}")

print("\n最近 6 个交易日（09:30 那根）两个口径的值：")
d = df.index.normalize().unique()[-6:]
for day in d:
    ts = df.index[(df.index.normalize() == day)]
    t = ts[ts.hour >= 9][0] if (ts.hour >= 9).any() else ts[0]
    a = F.raw(df.loc[[t]], "macro_usdcnh").iloc[0]
    b = F.raw(df.loc[[t]], "macro_usdcnh_em").iloc[0]
    print(f"  {pd.Timestamp(t)}   Tushare {a:.4f}   东财 {b:.4f}   差 {b - a:+.4f}")
