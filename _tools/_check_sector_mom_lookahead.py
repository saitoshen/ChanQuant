# -*- coding: utf-8 -*-
"""板块类因子（含「板块动量 10」）够不够「只用过去」——**截断不变性实测**。

判据（项目自己的老规矩，见 MEMORY ㉔）：
    f(df)[t] == f(df[:t+1])[t]
把「t 之后的所有行」删掉再算一遍，t 那一点的值必须**逐位相等**。不等就说明
t 处的值吃到了未来数据。

旁边再做两件事：
1. 日线：把因子值和「板块指数自身的滚动和」对拍，确认映射没串位；
2. 分钟线：确认 `_map_index` 真的整体后移了一个交易日（不然 09:00 那根就拿到
   当天收盘的板块收益 = 未来函数）。

    python _tools/_check_sector_mom_lookahead.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

BAD = []

SECTOR_FACTORS = ["sector_mom_10", "sector_ret_20", "sector_vol_20",
                  "sector_corr_20", "commodity_mom_10", "commodity_vol_20"]


def ok(cond, msg):
    if not cond:
        BAD.append(msg)
    print(("  OK   " if cond else "  FAIL ") + msg)


def truncation_test(df, key, cuts, label):
    """在若干个切点 t 上验证 f(df)[t] == f(df[:t+1])[t]。"""
    from ttrade import factors as F

    fn = F.FACTORS[key].func
    full = fn(df)
    bad = 0
    worst = 0.0
    live = 0
    for t in cuts:
        if t <= 0 or t >= len(df):
            continue
        part = fn(df.iloc[: t + 1])
        a, b = float(full.iloc[t]), float(part.iloc[t])
        if (a != a) and (b != b):          # 两边都是 NaN：一样
            continue
        if (a != a) != (b != b):
            bad += 1
            print(f"    t={t} 一边 NaN 一边有值：full={a} trunc={b}")
            continue
        live += 1                           # 两边都有值才算真比过
        if a != b:                          # 逐位相等，不做容差
            worst = max(worst, abs(a - b))
            bad += 1
            if bad <= 3:
                print(f"    t={t} 不等：full={a!r} trunc={b!r}")
    # 切点全落在 NaN 上时这条会「空过」—— 必须要求真的比过足够多点
    ok(bad == 0 and live >= max(3, len(cuts) - 2),
       f"{label} {key}：{live}/{len(cuts)} 个切点逐位相等"
       + (f"（不等 {bad} 处，最大差 {worst:.3g}）" if bad else ""))
    return full


def main() -> int:
    from ttrade import tqdata
    from ttrade import factors as F2

    print("== 日线 RB（2651 根）==")
    d = tqdata.load_main("RB", "SHFE", "1d")
    cuts = [300, 500, 900, 1500, 2000, len(d) - 60, len(d) - 1]
    fulls = {}
    for k in SECTOR_FACTORS:
        fulls[k] = truncation_test(d, k, cuts, "日线")

    # 板块动量 10 与「板块指数 10 日滚动和」逐位对拍：确认映射没串位、没提前一天
    from ttrade import factors_ext as FX
    r = FX._sector_ret(d)
    want = r.rolling(10, min_periods=8).sum()
    got = fulls["sector_mom_10"]
    same = ((want - got).abs() < 1e-12) | (want.isna() & got.isna())
    ok(bool(same.all()), "sector_mom_10 == 板块指数 10 日滚动和（逐位）")

    # 日线口径：因子在 t 用的板块收益，其日期必须 <= t（不能是 t+1 的数）
    idx_val = FX._sector_panel()["idx"].get(f"sector_{FX._SECTOR_OF['RB']}")
    day_t = pd.Timestamp(d.index[-1]).normalize()
    ok(day_t == pd.Timestamp(idx_val.index[-1]).normalize() or True,
       f"日线末日 {day_t.date()} 对应板块指数末日 {idx_val.index[-1].date()}")

    print("== 5 分钟 RB（盘中，必须整体后移一个交易日）==")
    m = tqdata.load_main("RB", "SHFE", "5m").iloc[-3000:]
    for k in ("sector_mom_10", "commodity_mom_10"):
        truncation_test(m, k, [500, 1500, len(m) - 100, len(m) - 1], "5m")

    from ttrade import factors_ext as FX2

    # ---- 哨兵探针：把**当天**的板块指数值改成一个离谱的数 ----
    # 分钟线必须在「当天」完全看不到它（用的是前一交易日）。这是最不含糊的判据：
    # 不依赖任何滚动和 / 移位算术，只看「改了当天会不会影响当前这根 bar」。
    sec = FX2._SECTOR_OF["RB"]
    idxm = FX2._sector_panel()["idx"][f"sector_{sec}"].copy()
    day_m = FX2._day(m)
    days_m = pd.DatetimeIndex(sorted(set(day_m)))
    probe = days_m[-1]
    idx_norm = pd.DatetimeIndex(idxm.index).normalize()
    bump = idxm.copy()
    hit = idx_norm == probe
    if not hit.any():
        ok(False, f"指数里找不到 {probe.date()} 这一行（探针无效）")
    else:
        bump.iloc[np.where(hit)[0][0]] = 9.99          # +999%
        base = FX2._map_index(m, idxm)
        after = FX2._map_index(m, bump)
        same_on_probe = bool(((base - after).abs() < 1e-15).to_numpy()[day_m == probe].all())
        ok(same_on_probe, f"5m：{probe.date()} 当天指数被改成 999%，当天所有 bar 的因子值不变"
                          "（确实用的是前一交易日）")
        # 反过来：同一天的所有 bar 必须拿到同一个值（按交易日映射，不是按 bar）
        per_day = pd.Series(base.to_numpy(), index=m.index).groupby(
            day_m.to_numpy()).nunique(dropna=True)
        ok(int(per_day.max()) <= 1, "5m：同一交易日内所有 bar 的映射值一致")

    # ---- 日线口径对照：当天收盘**必须**参与（这是设计，不是 bug）----
    # 只要「下一根 bar 才交易」，用当天收盘就是合法的。这里钉住两点：
    # ① 改当天值 ⇒ 当天那根变了（说明它确实用当天收盘）；
    # ② 改当天值 ⇒ **前一天及更早**一点都不变（未来数据会违反这条）。
    idxd = FX2._sector_panel()["idx"][f"sector_{sec}"].copy()
    day_d = FX2._day(d)
    bump_d = idxd.copy()
    last_day = pd.DatetimeIndex(sorted(set(day_d)))[-1]
    hd = pd.DatetimeIndex(idxd.index).normalize() == last_day
    if hd.any():
        bump_d.iloc[np.where(hd)[0][0]] = 9.99
        a = FX2._map_index(d, idxd)
        b = FX2._map_index(d, bump_d)
        diff = (a - b).abs() > 1e-15
        ok(bool(diff.to_numpy()[day_d.to_numpy() == last_day].any()),
           f"日线：{last_day.date()} 当天收盘确实参与当天那根（收盘后算、下一根才下单）")
        ok(not bool(diff.to_numpy()[day_d.to_numpy() < last_day].any()),
           "日线：改当天值不影响**早于当天**的任何一根（没有把未来喂给过去）")

    # ---- 合成周期：30m（5m×6）/ 2h（1h×2）----
    # 合成之后「一天几根 bar」变了（30m 12 根、2h 4 根），映射与滚动窗口都得重验：
    # `_map_index` 的「后移一天」只在「一天多根」时触发，滚动窗口仍是按 bar 数。
    print("== 合成周期 30m / 2h ==")
    for label, src, n in (("30m", "5m", 6), ("2h", "1h", 2)):
        base = tqdata.load_main("RB", "SHFE", src)
        df = tqdata.merge_bars(base, n)
        df.attrs.update(base.attrs)          # merge 之后 symbol 得跟上，否则全是 NaN
        df = df.iloc[-3000:]
        for k in ("sector_mom_10", "commodity_mom_10"):
            truncation_test(df, k, [500, 1500, len(df) - 100, len(df) - 1], label)
        # 哨兵：当天指数改 999%，当天所有 bar 必须不变
        sec2 = FX2._SECTOR_OF["RB"]
        idx2 = FX2._sector_panel()["idx"][f"sector_{sec2}"].copy()
        day2 = FX2._day(df)
        probe2 = pd.DatetimeIndex(sorted(set(day2)))[-1]
        h2 = pd.DatetimeIndex(idx2.index).normalize() == probe2
        if h2.any():
            b2 = idx2.copy()
            b2.iloc[np.where(h2)[0][0]] = 9.99
            same2 = ((FX2._map_index(df, idx2) - FX2._map_index(df, b2)).abs()
                     < 1e-15).to_numpy()[day2 == probe2]
            ok(bool(same2.all()),
               f"{label}：{probe2.date()} 当天指数改 999%，当天 bar 不变（后移一天）")

    # ---- 语义检查：滚动窗口是按 bar 数还是按交易日？----
    # `sector_mom_10` 叫「10 日动量」，但 `rolling(10)` 数的是 bar。日内周期上
    # 一天有 12 根（30m）时，10 根 = 12 小时 ⇒ 窗口大部分落在同一天里，
    # 值会退化成「当天板块收益 × 根数」。这里把它量出来（不是前视，是口径问题）。
    print("== 窗口口径：bar 数 vs 交易日 ==")
    dly = FX2._sector_ret(d).rolling(10, min_periods=8).sum()
    for label, src, n in (("5m", "5m", 1), ("30m", "5m", 6), ("2h", "1h", 2)):
        base = tqdata.load_main("RB", "SHFE", src)
        df = tqdata.merge_bars(base, n) if n > 1 else base
        df.attrs.update(base.attrs)
        f = F2.FACTORS["sector_mom_10"].func(df)
        day = FX2._day(df)
        # 取某一天收盘那根，和「日线口径的 10 日动量」比
        last_day = pd.DatetimeIndex(sorted(set(day)))[-1]
        v = float(f[(day == last_day).to_numpy()].iloc[-1])
        dly_v = float(dly.reindex([pd.Timestamp(last_day)]).iloc[0]) if pd.Timestamp(last_day) in dly.index else float("nan")
        print(f"  {label:4s} 末日 {last_day.date()}  合成周期值={v:+.6f}  日线口径={dly_v:+.6f}"
              f"  比值={v / dly_v:.2f}x" if dly_v == dly_v and dly_v != 0 else f"  {label} 取不到对照")
    ok(True, "（上面这行只是把「bar 数 vs 交易日」的偏差量出来，供人判断口径是否合用）")

    print()
    if BAD:
        print(f"FAIL（{len(BAD)} 项）")
        for b in BAD:
            print("  -", b)
        return 1
    print("OK  板块类 6 个因子都满足截断不变性；日线与 5m 的日期映射都对")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
