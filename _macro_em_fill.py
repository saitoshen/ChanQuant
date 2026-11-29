"""把东财两条独立因子落进 edb.duckdb，并核对入库后的行数/区间。"""
import sys
sys.path.insert(0, r"D:/ChanQuant-Dev")

import pandas as pd
from ttrade import macro as M

CODES = ["usdcnh_em", "dxy_em"]

st = M.update(codes=CODES, incremental=False,
              progress=lambda a, b, m: print(f"  {a}/{b} {m}"))
print("\nstats:", {k: v for k, v in st.items() if k != "detail"})
print("detail:", st["detail"])

for code in CODES:
    s = M.series(code)
    print(f"\n== {code}  库内 rows={len(s)}  {s.index[0].date()} → {s.index[-1].date()}")
    print(s.tail(4).to_string())
