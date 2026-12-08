"""A/B：新 build_curve（_put_wide）vs 旧 build_curve（逐组迭代）。

用法：python _tools/_ab_curve.py
"""
from __future__ import annotations

import importlib
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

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
    mod = importlib.import_module("ttrade._contracts_old")
    return mod, p


def main() -> int:
    old_mod, old_path = _load_old()
    try:
        d = os.path.join(ROOT, "data_contracts")
        basic = pd.read_csv(os.path.join(d, "_basic.csv"))
        basic["delist"] = pd.to_datetime(basic["delist"], errors="coerce")
        files = sorted(f for f in os.listdir(d)
                       if f.endswith(".csv") and not f.startswith("_"))
        # 取三个不同交易所的品种，覆盖 CZCE（日期列可能不同）/ SHFE / DCE
        picks = [f for f in files if f.split("_")[0] in ("CU", "M", "SR", "RB", "AG")]
        if not picks:
            picks = files[:3]
        print(f"对比品种：{picks}")

        for fn in picks:
            raw = pd.read_csv(os.path.join(d, fn))
            raw["date"] = pd.to_datetime(raw["date"], errors="coerce")
            raw["delist"] = pd.to_datetime(raw.get("delist"), errors="coerce") \
                if "delist" in raw.columns else pd.NaT
            # 真实入库用的是原始 10 列，多出来的列 drop 掉
            cols = [c for c in new_mod.RAW_COLS if c in raw.columns]
            day = raw[cols].dropna(subset=["date"])
            if day.empty:
                continue

            t0 = time.perf_counter()
            a = old_mod.build_curve(day, basic)
            t1 = time.perf_counter()
            b = new_mod.build_curve(day, basic)
            t2 = time.perf_counter()

            a = a.reset_index(drop=True)
            b = b.reset_index(drop=True)
            # 列序对齐
            same_cols = list(a.columns) == list(b.columns)
            if not same_cols:
                print(f"  ! 列不一致 {fn}\n    旧={list(a.columns)}\n    新={list(b.columns)}")
                continue
            na = len(a)
            nb = len(b)
            print(f"{fn:16s} 行 旧{na:6d} / 新{nb:6d}  "
                  f"旧 {1000*(t1-t0):7.0f}ms  新 {1000*(t2-t1):7.0f}ms  "
                  f"加速 {((t1-t0)/(t2-t1) if t2>t1 else 0):.1f}x  "
                  f"列 {len(a.columns)}")
            if na != nb:
                print("  ! 行数不同")
                continue
            eq = a.equals(b)
            print(f"  逐位一致：{eq}")
            if not eq:
                for c in a.columns:
                    if not a[c].equals(b[c]):
                        col = c
                        break
                else:
                    col = a.columns[0]
                bad = (a[col].astype(str) != b[col].astype(str)) | \
                      (a[col].isna() != b[col].isna())
                print(f"   首个不一致列 {col}，差异 {int(bad.sum())} 行")
                idx = bad.nonzero()[0][:5]
                for i in idx:
                    print(f"     row{i}: 旧={a[col].iloc[i]!r} 新={b[col].iloc[i]!r}")
    finally:
        try:
            os.remove(old_path)
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
