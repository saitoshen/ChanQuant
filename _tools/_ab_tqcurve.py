"""真实链路 A/B：tqcurve.build() 用新/旧 build_curve，比输出与耗时。"""
from __future__ import annotations

import importlib
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import ttrade.tqcurve as T

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load_old():
    src = subprocess.check_output(
        ["git", "show", "HEAD:ttrade/contracts.py"], cwd=ROOT, text=True,
        encoding="utf-8")
    p = os.path.join(ROOT, "ttrade", "_contracts_old.py")
    with open(p, "w", encoding="utf-8") as f:
        f.write(src)
    return importlib.import_module("ttrade._contracts_old"), p


def main() -> int:
    old, path = _load_old()
    new = T.C
    try:
        for sym, ex in (("CU", "SHFE"), ("RB", "SHFE"), ("M", "DCE"),
                        ("SR", "CZCE"), ("AG", "SHFE")):
            try:
                T.C = new
                t0 = time.perf_counter()
                a, ma = T.build(sym, ex)
                t1 = time.perf_counter()
                T.C = old
                t2 = time.perf_counter()
                b, mb = T.build(sym, ex)
                t3 = time.perf_counter()
            except Exception as exc:                     # noqa: BLE001
                print(f"{sym}_{ex} 跳过：{type(exc).__name__}: {exc}")
                T.C = new
                continue
            a = a.reset_index(drop=True)
            b = b.reset_index(drop=True)
            print(f"{sym}_{ex:6s} 行 {len(a)}/{len(b)}  "
                  f"新 {1000*(t1-t0):7.0f}ms  旧 {1000*(t3-t2):7.0f}ms  "
                  f"加速 {((t3-t2)/(t1-t0) if t1 > t0 else 0):.2f}x  "
                  f"一致 {a.equals(b)}")
            if not a.equals(b):
                print("   ", ma, "|", mb)
                for c in a.columns:
                    if not a[c].equals(b[c]):
                        print("   差异列", c)
                        break
        T.C = new
    finally:
        try:
            os.remove(path)
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
