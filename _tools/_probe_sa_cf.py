import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import pandas as pd
from ttrade import tqdata, tqstore
for sym in ("SA_CZCE", "CF_CZCE"):
    s, ex = sym.split("_")
    for per in ("1h", "5m"):
        try:
            df = tqdata.load_main(s, ex, per, adjust="qfq")
        except Exception as e:
            print(sym, per, "load失败", type(e).__name__, e); continue
        if df is None or df.empty:
            print(sym, per, "空"); continue
        d9 = df[df.index >= "2026-12-09"]
        print(f"{sym} {per}: 总{len(df)} 根, 末根={df.index[-1]}, 12-09 共 {len(d9)} 根")
        print("   12-09:", [str(t)[5:16] for t in d9.index][:20])
        print("   最后5根:", [str(t) for t in df.index[-5:]])
