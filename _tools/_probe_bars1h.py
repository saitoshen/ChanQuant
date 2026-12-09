import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import pandas as pd
from ttrade import tqdata, symbols_info
df = tqdata.load_main("SA", "CZCE", "1h", adjust="qfq")
d = df[(df.index >= "2026-12-04") & (df.index <= "2026-12-09 23:59")]
print("SA 1h 12-04~12-09 共", len(d), "根")
for t in d.index:
    print("  ", t)
print("时段:", symbols_info.session_ranges("SA", "CZCE"))
