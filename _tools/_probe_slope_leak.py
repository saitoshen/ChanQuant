# -*- coding: utf-8 -*-
"""`slope_20` / `slope_60` 前视数据探针。

判据（唯一站得住的）：**截断不变性**。因子在 t 处的值只许用 ≤t 的数据，
所以「全样本算一遍」和「只喂前 t+1 根算一遍」在 t 处的值必须逐位相同。
任何差异都说明多吃了未来的 bar。
"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np
import pandas as pd

from ttrade import factors_hl as FH
from ttrade import factors as FF


def make_df(n=400, seed=7):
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


def ref_slope(close: np.ndarray, n: int, t: int) -> float:
    """参考实现：**结束于 t** 的那 n 根做 OLS。"""
    if t < n - 1:
        return np.nan
    y = close[t - n + 1:t + 1]
    x = np.arange(n, dtype=float)
    return float(np.polyfit(x, y, 1)[0])


def main():
    df = make_df()
    close = df["close"].to_numpy()
    print(f"样本 {len(df)} 根\n")

    bad = 0
    for name, n in (("slope_20", 20), ("slope_60", 60)):
        fn = getattr(FH, f"f_{name}")
        full = fn(df)
        # ① 截断不变性
        worst = 0.0
        worst_t = -1
        for t in (n - 1, n, 60, 150, 220, 330, len(df) - 1):
            part = fn(df.iloc[:t + 1])
            a, b = full.iloc[t], part.iloc[t]
            # 🔴 「一边有值一边 NaN」必须算失败：修复前 `full[t]` 有值而
            # `part[t]` 是 NaN，直接用 `abs(a-b)` 比较会得到 nan，而
            # `nan > worst` 恒 False ⇒ 探针静默放行（第一版就栽在这里）
            if pd.isna(a) != pd.isna(b):
                worst, worst_t = float("inf"), t
                continue
            if pd.isna(a):
                continue
            d = abs(float(a) - float(b))
            if d > worst:
                worst, worst_t = d, t
        # ② 与「结束于 t」的参考 OLS 比
        ref_err = []
        for t in (n, 100, 200, 300, len(df) - 2):
            got = full.iloc[t]
            want = ref_slope(close, n, t) / close[t]
            if pd.notna(got):
                ref_err.append(abs(float(got) - want))
        # ③ NaN 应该出现在**头部**（n−1 个），不是尾部
        nn = full.isna()
        head_nan = int(nn.iloc[:n].sum())
        tail_nan = int(nn.iloc[-n:].sum())
        print(f"{name}:")
        print(f"  ① 截断不变性   最大差 {worst:.6g} @ t={worst_t}"
              f"  {'❌ 有前视' if worst > 1e-12 else '✅ 无前视'}")
        if ref_err:
            _v = float(full.iloc[300])
            _r = ref_slope(close, n, 300) / close[300]
            print(f"  ② vs 参考 OLS 最大差 {max(ref_err):.6g}"
                  f"（t=300: 因子 {_v:.6f} vs 参考 {_r:.6f}）")
        print(f"  ③ NaN 头部 {head_nan} / 尾部 {tail_nan}"
              f"（应为 {n-1} / 0）")
        if worst > 1e-12:
            bad += 1
        print()

    # ④ 换个角度：只把最后一根改成暴涨，看 t 更早处的值会不会动
    print("④ 「末端加一根暴涨」扰动测试（越早的位置越不该动）：")
    df2 = df.copy()
    df2.iloc[-1, df2.columns.get_loc("close")] *= 1.5
    for name in ("slope_20", "slope_60"):
        fn = getattr(FH, f"f_{name}")
        a, b = fn(df), fn(df2)
        moved = (a - b).abs() > 1e-12
        # 最后一个非 NaN 之前，除了最后 n-1 根都该纹丝不动
        idx = np.where(moved.fillna(False).to_numpy())[0]
        print(f"  {name}: 受影响的 bar 数 {len(idx)}，"
              f"最早一根在 -{len(df) - idx.min() if len(idx) else '-'} 位")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
