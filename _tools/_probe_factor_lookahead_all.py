# -*- coding: utf-8 -*-
"""把**整个因子库**过一遍截断不变性：谁在吃未来数据。

判据：`f(df)[t]` 必须等于 `f(df.iloc[:t+1])[t]`。
合成一份 360 根日线（带 open/high/low/close/volume/open_interest），
逐因子在 t = 120/200/280/359 处对照。全 NaN 的因子跳过（合成数据没那个列）。
"""
import os
import sys
import traceback

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np
import pandas as pd

from ttrade import factors as F
from ttrade import factors_ext      # noqa: F401  注册副作用
from ttrade import factors_hl       # noqa: F401
from ttrade import factors_hlpoint  # noqa: F401

TS = (120, 200, 280)
TOL = 1e-12


def make_df(n=360, seed=5):
    rng = np.random.RandomState(seed)
    c = 3000 * np.exp(np.cumsum(rng.normal(0, 0.01, n)))
    o = c * (1 + rng.normal(0, 0.002, n))
    df = pd.DataFrame(
        {"open": o,
         "high": np.maximum(o, c) * 1.004,
         "low": np.minimum(o, c) * 0.996,
         "close": c,
         "volume": np.abs(rng.normal(1e5, 2e4, n)),
         "open_interest": np.abs(rng.normal(5e5, 5e4, n))},
        index=pd.date_range("2021-01-04", periods=n, freq="B"))
    df.attrs["symbol"] = "RB"
    return df


def make_intraday(days=40, seed=9):
    """5 分钟线：日内时段 09:00~11:30 + 13:30~15:00（48 根/天）。

    专门给 `first_hour` / `intraday_mom` / `close_drive` / `vwap_gap` 这类
    「要看得见几点钟」的因子用 —— 它们在日线上算不出来，也就测不到前视。
    """
    rng = np.random.RandomState(seed)
    stamps = []
    for d in pd.bdate_range("2021-01-04", periods=days):
        for hm in (("09", "00"), ("09", "05"), ("09", "10"), ("09", "15"),
                   ("09", "20"), ("09", "25"), ("09", "30"), ("09", "35"),
                   ("09", "40"), ("09", "45"), ("09", "50"), ("09", "55")):
            stamps.append(pd.Timestamp(f"{d.date()} {hm[0]}:{hm[1]}"))
        for m in range(0, 120, 5):          # 10:00~11:55
            stamps.append(pd.Timestamp(f"{d.date()} 10:{m:02d}")
                          if m < 60 else pd.Timestamp(f"{d.date()} 11:{m - 60:02d}"))
        for m in range(0, 90, 5):           # 13:30~14:55
            stamps.append(pd.Timestamp(f"{d.date()} 13:{30 + m:02d}")
                          if 30 + m < 60 else pd.Timestamp(f"{d.date()} 14:{30 + m - 60:02d}"))
    idx = pd.DatetimeIndex(stamps)
    n = len(idx)
    c = 3000 * np.exp(np.cumsum(rng.normal(0, 0.0015, n)))
    o = c * (1 + rng.normal(0, 0.0004, n))
    df = pd.DataFrame(
        {"open": o,
         "high": np.maximum(o, c) * 1.001,
         "low": np.minimum(o, c) * 0.999,
         "close": c,
         "volume": np.abs(rng.normal(2e3, 5e2, n)),
         "open_interest": np.abs(rng.normal(5e5, 5e3, n))},
        index=idx)
    df.attrs["symbol"] = "RB"
    return df


def probe(df, ts):
    """在给定样本上跑截断不变性。返回 (ok, hit, why)。"""
    full = F.raw(df, CUR)
    if full is None or full.notna().sum() < 50:
        return None
    for t in ts:
        a = full.iloc[t]
        b = F.raw(df.iloc[:t + 1], CUR).iloc[t]
        if pd.isna(a) != pd.isna(b):
            return (t, f"全样本={a!r} 截断={b!r}")
        if pd.isna(a):
            continue
        d = abs(float(a) - float(b))
        if d > TOL:
            return (t, f"{float(a):.6g} ≠ {float(b):.6g}（差 {d:.3g}）")
    return "ok"


def main():
    global CUR
    daily = make_df()
    intra = make_intraday()
    keys = sorted(F.FACTORS)
    print(f"因子库 {len(keys)} 个｜日线 {len(daily)} 根｜5 分钟 {len(intra)} 根\n")
    leak, skip, err, ok = [], [], [], []
    for k in keys:
        CUR = k
        done = False
        for tag, df, ts in (("日线", daily, (120, 200, 280)),
                            ("5m", intra, (400, 800, 1300))):
            try:
                r = probe(df, ts)
            except Exception as exc:                   # noqa: BLE001
                err.append((k, tag, f"{type(exc).__name__}: {exc}"))
                done = True
                break
            if r is None:
                continue                                # 这份数据上算不出来，换一份
            done = True
            if r != "ok":
                leak.append((k, tag, r[0], r[1]))
            else:
                ok.append((k, tag))
            break
        if not done:
            skip.append(k)

    print(f"✅ 通过 {len(ok)}｜❌ 前视 {len(leak)}｜跳过 {len(skip)}｜"
          f"异常 {len(err)}\n")
    by_tag = {}
    for k, tag in ok:
        by_tag[tag] = by_tag.get(tag, 0) + 1
    print("通过分布：" + "、".join(f"{t} {c}" for t, c in by_tag.items()) + "\n")
    if leak:
        print("=== 疑似前视 ===")
        for k, tag, t, why in leak:
            print(f"  {k:22s} [{tag}] t={t:<5d} {why}")
        print()
    if err:
        print("=== 抛异常 ===")
        for k, tag, why in err[:10]:
            print(f"  {k:22s} [{tag}] {why}")
        print()
    if skip:
        print(f"=== 两份数据都算不出来，跳过 {len(skip)} 个 ===")
        print("  " + "、".join(skip))
    return 1 if leak else 0


if __name__ == "__main__":
    raise SystemExit(main())


if __name__ == "__main__":
    raise SystemExit(main())
