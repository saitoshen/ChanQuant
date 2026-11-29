# -*- coding: utf-8 -*-
"""对比 Tushare 日线与天勤日线的 volume / OI / 成交额口径。"""
import os
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ttrade import paths, tqdata

GROUPS = {
    "黑色": [("RB", "SHFE"), ("HC", "SHFE"), ("I", "DCE"),
             ("J", "DCE"), ("JM", "DCE")],
    "化工": [("MA", "CZCE"), ("PP", "DCE"), ("L", "DCE"),
             ("TA", "CZCE"), ("SA", "CZCE")],
    "对照": [("AU", "SHFE"), ("IF", "CFFEX")],
}


def ts_load(sym, ex):
    p = os.path.join(paths.data_dir("cn"), f"{sym}_{ex}.csv")
    d = pd.read_csv(p, encoding="utf-8-sig")
    d["date"] = pd.to_datetime(d["date"])
    return d.set_index("date").sort_index()


def tq_load(sym, ex, adjust="none"):
    return tqdata.load_main(sym, ex, "1d_tq", adjust=adjust)


def stats(x):
    x = pd.Series(x).replace([np.inf, -np.inf], np.nan).dropna()
    if x.empty:
        return "n/a"
    return (f"中位 {x.median():.3f} "
            f"[p10 {x.quantile(.1):.3f}, p90 {x.quantile(.9):.3f}]")


def corr(a, b):
    m = pd.concat([a, b], axis=1).replace([np.inf, -np.inf], np.nan).dropna()
    if len(m) < 30:
        return float("nan")
    return float(m.iloc[:, 0].corr(m.iloc[:, 1], method="spearman"))


print("=" * 118)
print("一、逐品种量 / 持仓口径（重叠交易日，天勤 / Tushare 比值）")
print("=" * 118)
rows = []
for group, pairs in GROUPS.items():
    for sym, ex in pairs:
        try:
            ts, tq = ts_load(sym, ex), tq_load(sym, ex)
        except Exception as exc:
            print(f"{sym}_{ex}: 读取失败 {exc}")
            continue
        idx = ts.index.intersection(tq.index)
        t, q = ts.loc[idx], tq.loc[idx]
        vr = q["volume"] / t["volume"].replace(0, np.nan)
        oir = q["close_oi"] / t["open_interest"].replace(0, np.nan)
        oior = q["open_oi"] / t["open_interest"].replace(0, np.nan)
        eq = float((q["volume"] == t["volume"]).mean())
        px = (q["close"] / t["close"]).replace([np.inf, -np.inf], np.nan).dropna()
        imp = (t["amount"] / (t["volume"] * t["close"])).replace(
            [np.inf, -np.inf], np.nan).dropna()
        rows.append({
            "组": group, "品种": f"{sym}_{ex}", "重叠日": len(idx),
            "量比(天勤/TS)": stats(vr), "量完全相同%": f"{eq * 100:.1f}",
            "持仓比(天勤close_oi/TS)": stats(oir),
            "持仓比(天勤open_oi/TS)": stats(oior),
            "收盘价比": stats(px),
            "TS隐含乘数=额/(量*价)": stats(imp),
            "量 log差相关": f"{corr(np.log(q['volume'] + 1), np.log(t['volume'] + 1)):.3f}",
        })
for r in rows:
    print(f"{r['组']} {r['品种']:<10} 重叠 {r['重叠日']:>5}  "
          f"量比 {r['量比(天勤/TS)']:<44} 完全相同 {r['量完全相同%']:>5}%  "
          f"量log相关 {r['量 log差相关']}")
    print(f"    持仓 close_oi/TS {r['持仓比(天勤close_oi/TS)']:<44} "
          f"open_oi/TS {r['持仓比(天勤open_oi/TS)']:<44}")
    print(f"    收盘价比 {r['收盘价比']:<44} "
          f"TS隐含乘数 {r['TS隐含乘数=额/(量*价)']}")

print()
print("=" * 118)
print("二、log_amount_20 因子：两源横截面排序一致性 + 对 5 日收益的 IC")
print("=" * 118)


def build_factor(sym, ex, source):
    if source == "ts":
        d = ts_load(sym, ex)
        amt = pd.to_numeric(d["amount"], errors="coerce")
    else:
        d = tq_load(sym, ex)
        # factors_ext.f_log_amount_20 的兜底口径：volume * close
        amt = d["volume"] * d["close"]
    return np.log1p(amt.rolling(20, min_periods=20).sum()), d["close"]


def roll_factor(sym, ex, source):
    from ttrade import auxdata
    aux = auxdata._default_dir()
    c = auxdata.load_curve(aux, sym, ex, source)
    if "roll_main" not in c.columns:
        return pd.Series(dtype=float)
    x = pd.to_numeric(c["roll_main"], errors="coerce")
    x.index = pd.to_datetime(x.index)
    return x


def ic_of(fmat, fwd, method="spearman"):
    vals = []
    for dt, row in fmat.iterrows():
        if dt not in fwd.index:
            continue
        y = fwd.loc[dt]
        m = pd.concat([row, y], axis=1).dropna()
        if len(m) < 3:
            continue
        vals.append(m.iloc[:, 0].corr(m.iloc[:, 1], method=method))
    s = pd.Series(vals).dropna()
    if s.empty:
        return float("nan"), 0
    return float(s.mean()), int(s.count())


for group, pairs in GROUPS.items():
    fa_ts, fa_tq, fr_ts, fr_tq, fwd = {}, {}, {}, {}, {}
    for sym, ex in pairs:
        try:
            x, c = build_factor(sym, ex, "ts")
            y, _ = build_factor(sym, ex, "tq")
            fa_ts[f"{sym}_{ex}"], fa_tq[f"{sym}_{ex}"] = x, y
            fr_ts[f"{sym}_{ex}"] = roll_factor(sym, ex, "tushare")
            fr_tq[f"{sym}_{ex}"] = roll_factor(sym, ex, "tq")
            fwd[f"{sym}_{ex}"] = np.log(c).shift(-5) - np.log(c)
        except Exception as exc:
            print(f"{sym}_{ex} 因子失败 {exc}")
    A, B, C, D, Y = (pd.DataFrame(z).sort_index() for z in
                     (fa_ts, fa_tq, fr_ts, fr_tq, fwd))
    fwd5 = Y.shift(5) * -1  # t 时刻看 t+5 收益，shift 后对齐
    # 上面 c 已是未来收益，构造时要把它再往后挪 5 根才不偷看？这里直接重算：
    fwd5 = pd.DataFrame({k: (np.log(ts_load(k.split('_')[0], k.split('_')[1])["close"])
                             .shift(-5) - np.log(ts_load(k.split('_')[0], k.split('_')[1])["close"]))
                         for k in A.columns}).sort_index()
    cross = []
    for dt in A.index.intersection(B.index):
        m = pd.concat([A.loc[dt], B.loc[dt]], axis=1).dropna()
        if len(m) >= 3:
            cross.append(m.iloc[:, 0].corr(m.iloc[:, 1], method="spearman"))
    ic_ts, n_ts = ic_of(A, fwd5)
    ic_tq, n_tq = ic_of(B, fwd5)
    cross_roll = []
    for dt in C.index.intersection(D.index):
        m = pd.concat([C.loc[dt], D.loc[dt]], axis=1).dropna()
        if len(m) >= 3:
            cross_roll.append(m.iloc[:, 0].corr(m.iloc[:, 1], method="spearman"))
    print(f"{group}: log_amount_20 两源横截面秩相关 "
          f"中位 {np.nanmedian(cross):.3f} / 均值 {np.nanmean(cross):.3f} "
          f"({len(cross)} 天)；IC(TS) {ic_ts:+.4f} ({n_ts} 天) "
          f"IC(天勤) {ic_tq:+.4f} ({n_tq} 天)")
    if cross_roll:
        print(f"       roll_main 两源横截面秩相关 中位 "
              f"{np.nanmedian(cross_roll):.3f} / 均值 {np.nanmean(cross_roll):.3f} "
              f"({len(cross_roll)} 天)")
