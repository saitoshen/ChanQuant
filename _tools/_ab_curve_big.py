"""大样本 A/B：4800 个交易日 × 每品种 20 张合约，比新旧 build_curve。"""
from __future__ import annotations

import importlib
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np
import pandas as pd

import ttrade.contracts as new_mod

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load_old():
    src = subprocess.check_output(
        ["git", "show", "HEAD:ttrade/contracts.py"], cwd=ROOT, text=True,
        encoding="utf-8")
    p = os.path.join(ROOT, "ttrade", "_contracts_old.py")
    with open(p, "w", encoding="utf-8") as f:
        f.write(src)
    return importlib.import_module("ttrade._contracts_old"), p


def make_data(n_days: int = 4800, n_con: int = 20):
    rng = np.random.default_rng(7)
    days = pd.bdate_range("2007-01-04", periods=n_days)
    rows = []
    for i, day in enumerate(days):
        for k in range(n_con):
            dte = 20 + k * 45
            rows.append((
                day,
                f"CU{i % 100:02d}{i:05d}{k:02d}.SHF",
                float(50000 + 100 * k + rng.normal(0, 300)),
                float(rng.integers(0, 200000)),
                day + pd.Timedelta(days=dte),
            ))
    day_df = pd.DataFrame(rows, columns=["date", "ts_code", "close",
                                         "open_interest", "delist"])
    codes = day_df["ts_code"].unique()
    b2 = (day_df.drop_duplicates("ts_code").set_index("ts_code")
          .loc[codes, ["delist"]].reset_index())
    b2["fut_code"] = "CU"
    b2["exchange"] = "SHFE"
    basic = b2[["ts_code", "fut_code", "exchange", "delist"]].reset_index(drop=True)
    day_df = day_df.drop(columns=["delist"])
    return day_df, basic


def main() -> int:
    old_mod, old_path = _load_old()
    try:
        day_df, basic = make_data()
        print(f"样本：{len(day_df)} 行 / {day_df['date'].nunique()} 天")
        t0 = time.perf_counter()
        a = old_mod.build_curve(day_df, basic).reset_index(drop=True)
        t1 = time.perf_counter()
        b = new_mod.build_curve(day_df, basic).reset_index(drop=True)
        t2 = time.perf_counter()
        print(f"旧 {1000*(t1-t0):.0f}ms   新 {1000*(t2-t1):.0f}ms   "
              f"加速 {(t1-t0)/(t2-t1):.2f}x   行 {len(a)}/{len(b)}")
        print("列一致：", list(a.columns) == list(b.columns))
        print("逐位一致：", a.equals(b))
        if not a.equals(b):
            for c in a.columns:
                if not a[c].equals(b[c]):
                    print("  差异列", c)
                    break
    finally:
        try:
            os.remove(old_path)
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
