# -*- coding: utf-8 -*-
"""`slope_20` / `slope_60` 前视泄漏的**实际代价**：真实日线上算横截面 IC。

做法：
- 面板 = `data_futures/*.csv` 日线（本地已有，不连库）
- 因子：新（修复后，窗口结束于 t）vs 旧（`out[a:b]`，窗口始于 t，偷 19/59 根未来）
  旧版不是重新手写一套，而是用恒等式复现：
      old[i] = new[i + (n-1)] × close[i+(n-1)] / close[i]
  这样两边除了「用哪段数据」以外完全一致，差异纯粹来自前视。
- 标签：下一根收盘 / 本根收盘 − 1（1 bar 前瞻，与 HL point 口径一致）
- IC：每个交易日做一次横截面 Spearman，再对时间求均值 / t
"""
import glob
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np
import pandas as pd

from ttrade import factors as F
from ttrade import factors_hl as FH          # noqa: F401  注册副作用（slope_20/60）

DATA = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                    "data_futures")


def load_panel(max_files: int = 60):
    frames = {}
    for path in sorted(glob.glob(os.path.join(DATA, "*.csv")))[:max_files]:
        code = os.path.basename(path).replace(".csv", "")
        try:
            df = pd.read_csv(path, usecols=["date", "open", "high", "low",
                                            "close", "volume", "open_interest"])
        except Exception:
            continue
        if len(df) < 400:
            continue
        df["date"] = pd.to_datetime(df["date"])
        df = df.dropna(subset=["close"]).set_index("date").sort_index()
        df.attrs["symbol"] = code
        frames[code] = df
    return frames


def old_of_new(new: pd.Series, close: pd.Series, n: int) -> pd.Series:
    """由修复后的斜率反推修复前那条（就是整体往前挪 n−1 根）。"""
    sl = new * close                      # 还原成「每根价格变化」
    back = sl.shift(-(n - 1))             # 旧版：窗口从 t 开始
    return back / close


def xs_ic(panel: dict, key: str, n: int):
    rows = []
    for code, df in panel.items():
        s = F.raw(df, key)
        if s is None or s.notna().sum() < 100:
            continue
        c = df["close"]
        o = old_of_new(s, c, n)
        fwd = c.shift(-1) / c - 1.0
        rows.append(pd.DataFrame({"date": df.index, "sym": code,
                                  "new": s.to_numpy(), "old": o.to_numpy(),
                                  "fwd": fwd.to_numpy()}))
    if not rows:
        return None
    p = pd.concat(rows, ignore_index=True).dropna()
    out = {}
    for tag in ("old", "new"):
        ic = (p.groupby("date")
               .apply(lambda g: g[tag].corr(g["fwd"], method="spearman")
                      if len(g) >= 8 else np.nan)
               .dropna())
        # 相邻交易日高度重叠（前瞻只有 1 根），t 值按 n_eff = n/3 打折
        n_eff = max(1.0, len(ic) / 3.0)
        out[tag] = (float(ic.mean()), float(ic.mean() / (ic.std() / np.sqrt(n_eff)))
                    if ic.std() else np.nan, len(ic), len(p))
    return out


def main():
    panel = load_panel()
    print(f"面板：{len(panel)} 个品种，"
          f"{sum(len(d) for d in panel.values())} 根日线\n")
    print(f"{'因子':10s} {'口径':6s} {'均值IC':>9s} {'t(n_eff)':>9s} {'截面数':>7s}")
    for key, n in (("slope_20", 20), ("slope_60", 60)):
        r = xs_ic(panel, key, n)
        if r is None:
            print(f"{key}: 数据不足")
            continue
        for tag, label in (("old", "修复前"), ("new", "修复后")):
            ic, t, nsec, nobs = r[tag]
            print(f"{key:10s} {label:6s} {ic:>9.4f} {t:>9.2f} {nsec:>7d}")
        d = r["old"][0] - r["new"][0]
        print(f"{'':10s} {'虚高':6s} {d:>9.4f}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
