"""东财两条因子的取数时刻：+8 到底有没有生效、有没有白退一天。"""
import sys
sys.path.insert(0, r"D:/ChanQuant-Dev")

import pandas as pd
from ttrade import factors_macro as FM

print("_avail_hour: usdcnh=%d  usdcnh_em=%d  dxy=%d  dxy_em=%d  spx=%d  hsi=%d"
      % (FM._avail_hour("usdcnh"), FM._avail_hour("usdcnh_em"),
         FM._avail_hour("dxy"), FM._avail_hour("dxy_em"),
         FM._avail_hour("spx"), FM._avail_hour("hsi")))
print("_lag_days  : usdcnh=%d  usdcnh_em=%d  dxy=%d  dxy_em=%d"
      % (FM._lag_days("usdcnh"), FM._lag_days("usdcnh_em"),
         FM._lag_days("dxy"), FM._lag_days("dxy_em")))

print("\n每根 bar 实际取到哪一行（东财行 D = 纽约日 D 收盘，北京 D+1 06:00 成立）")
print(f"{'bar':22s} {'Tushare':>12s} {'东财':>12s}   东方那行此刻可用吗")
for ts in ("2026-11-19 02:00", "2026-11-19 09:00", "2026-11-19 09:30",
           "2026-11-19 21:00", "2026-11-20 02:00", "2026-11-20 09:00",
           "2026-11-20 09:30", "2026-11-20 21:00"):
    t = pd.Timestamp(ts)
    ra = FM.asof_row("usdcnh", t)
    rb = FM.asof_row("usdcnh_em", t)
    avail_at = rb + pd.Timedelta(days=1, hours=6)
    ok = "可用" if avail_at <= t else "**还没收**"
    print(f"{str(t):22s} {str(ra.date()):>12s} {str(rb.date()):>12s}   "
          f"{avail_at:%m-%d %H:%M} {ok}")

# 边界：08:00 前后各一分钟
print("\n+8 这条边界到底切在哪（东财口径）")
s = pd.Series([1.0, 2.0, 3.0],
              index=pd.DatetimeIndex(["2026-11-17", "2026-11-18", "2026-11-19"]))
for hh, mm in ((7, 59), (8, 0), (9, 0)):
    t = pd.Timestamp("2026-11-20") + pd.Timedelta(hours=hh, minutes=mm)
    got = float(FM._asof(s, pd.DatetimeIndex([t]),
                         lag_days=FM._lag_days("usdcnh_em"),
                         avail_hour=FM._avail_hour("usdcnh_em")).iloc[0])
    print(f"  {t:%Y-%m-%d %H:%M} 取到 {got:.0f}（行 "
          f"{['11-17','11-18','11-19'][int(got) - 1]}）")
