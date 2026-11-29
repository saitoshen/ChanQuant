"""本地 dukascopy 5m 汇率的范围 + 重采样成 1h 的结果（对比东财那 103 根）。"""
import sys
sys.path.insert(0, r"D:/ChanQuant-Dev")

import pandas as pd

for fn in ("USDCNH_5m.parquet", "DOLLARIDX_5m.parquet"):
    b = pd.read_parquet(r"D:/ChanQuant-Dev/data_duka/" + fn)
    print(f"\n== {fn}  {len(b):,} 根  {b.index[0]} → {b.index[-1]}  cols={list(b.columns)}")
    # 1h 重采样：左边闭右开，落盘标签取「开始时刻」（和天勤一致）
    h = b.resample("1h", label="left", closed="left").agg(
        {"open": "first", "high": "max", "low": "min", "close": "last",
         "volume": "sum"}).dropna(subset=["close"])
    print(f"   1h 重采样 {len(h):,} 根  {h.index[0]} → {h.index[-1]}")
    print(h.tail(3).to_string())
    # 最近 5 天里 1h 的根数（估算东财那 103 根覆盖多少）
    last5 = h[h.index >= h.index[-1] - pd.Timedelta(days=5)]
    print(f"   最近 5 天 1h 有 {len(last5)} 根")
