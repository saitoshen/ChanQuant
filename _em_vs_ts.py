"""等价性核对：东财口径 vs Tushare 口径，铺到 IM 5m 上逐根比。

这条不是「新因子能不能用」，而是「修正后的 Tushare 口径对不对」——
两套独立数据在同一个 bar 上应该给出几乎一样的分位。差得远就说明
`_LABEL_LAG` 又错了（这正是这次修的那个前视）。
"""
import sys
sys.path.insert(0, r"D:/ChanQuant-Dev")

import numpy as np
import pandas as pd
from ttrade import factors_macro as FM
from ttrade import tqdata as TQ

df = TQ.load_main("IM", "CFFEX", "5m", "qfq", start="2024-01-01")
idx = pd.DatetimeIndex(df.index)
print(f"IM 5m  {idx[0]} → {idx[-1]}  {len(idx)} 根")

pairs = [("usdcnh", "usdcnh_em"), ("dxy", "dxy_em")]
for a, b in pairs:
    fa = FM._make(a)(pd.DataFrame(index=idx)).to_numpy(float)
    fb = FM._make(b)(pd.DataFrame(index=idx)).to_numpy(float)
    m = ~(np.isnan(fa) | np.isnan(fb))
    if m.sum() < 100:
        print(f"{a}: 可比样本只有 {m.sum()}，跳过")
        continue
    r = float(np.corrcoef(fa[m], fb[m])[0, 1])
    d = np.abs(fa[m] - fb[m])
    print(f"\n{a:8s} vs {b:12s}  n={m.sum()}  corr={r:.5f}  "
          f"均值差={np.mean(fb[m] - fa[m]):+.4f}  绝对差中位={np.median(d):.4f} "
          f"95%分位={np.percentile(d, 95):.4f}  最大={d.max():.4f}")
    # 逐段
    for lo, hi in (("2024-01-01", "2024-12-31"), ("2025-01-01", "2025-12-31"),
                   ("2026-01-01", "2026-12-31")):
        sel = m & (idx >= pd.Timestamp(lo)) & (idx <= pd.Timestamp(hi))
        if sel.sum() < 100:
            continue
        rr = float(np.corrcoef(fa[sel], fb[sel])[0, 1])
        print(f"    {lo[:4]}  n={sel.sum():6d}  corr={rr:+.5f}  "
              f"绝对差中位={np.median(np.abs(fa[sel] - fb[sel])):.4f}")

# 逐 bar 的取数日：证明东财比 Tushare 新鲜一天、且都不碰未来
print("\n取数日对照（光标要显示的那个）")
for ts in ("2026-11-19 09:30", "2026-11-19 21:00", "2026-11-20 02:00", "2026-11-20 09:30"):
    t = pd.Timestamp(ts)
    ra = FM.asof_row("usdcnh", t)
    rb = FM.asof_row("usdcnh_em", t)
    print(f"  bar {t}  Tushare 取自 {ra.date() if ra is not None else '—'}"
          f"   东财 取自 {rb.date() if rb is not None else '—'}")
