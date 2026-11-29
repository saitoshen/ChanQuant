"""验收「截面策略实盘」：拿真实配置逐位比对回测权重 vs 实盘决策。

判据：**在回测最后一个调仓日那一行**，`CrossLive.decide()` 给出的权重必须和
`cross.run().weights` 那一行逐位相同（含杠杆、含 legs/pooled 口径）。
"""
import json
import sys
import time

import numpy as np
import pandas as pd

sys.path.insert(0, r"D:/ChanQuant-Dev")

from ttrade import cross as CX
from ttrade import cross_live as XL
from ttrade import replay
from ttrade import strategy_store as S
from ttrade import tqdata

PORT = r"C:/Users/Administrator/AppData/Local/ChanQuant/portfolio.json"


def load_cfgs():
    raw = json.load(open(PORT, encoding="utf-8"))
    return [S.StrategyConfig.from_dict(c) for c in raw
            if isinstance(c, dict) and c.get("family") == "cross"]


def frames_for(cfg):
    out = {}
    miss = []
    mk = replay.market_of(cfg)
    for key in cfg.symbols:
        sym, ex = replay.split_key(key, mk)
        try:
            df = tqdata.load_main(sym, ex, cfg.period, adjust="qfq")
        except Exception as exc:
            miss.append(f"{key}:{type(exc).__name__}")
            continue
        if df is None or df.empty:
            miss.append(key)
            continue
        try:
            from ttrade.auxdata import attach_for_period

            df = attach_for_period(df, sym, ex, cfg.period)
        except Exception:
            pass
        df = replay.window(df, getattr(cfg, "range_years", 0) or 0)
        if df is not None and not df.empty:
            out[key] = df
    return out, miss


def run_one(cfg, name):
    print(f"\n=== {name} | {cfg.sid} | {len(cfg.symbols)} 品种 | "
          f"{cfg.period} | {cfg.factor_mode} | {cfg.cross_weight}/{cfg.cross_weight_scope}")
    t0 = time.time()
    frames, miss = frames_for(cfg)
    print(f"  帧: {len(frames)}/{len(cfg.symbols)} 缺 {len(miss)} {miss[:3]}"
          f"  ({time.time()-t0:.1f}s)")
    if len(frames) < CX.MIN_CROSS:
        print("  SKIP: 帧不够"); return None

    bt = replay.make_bt(replay.market_of(cfg),
                        replay.resolve_allow_short(cfg), cfg)
    ccfg = replay.cross_config(cfg, bt, period=cfg.period)
    t1 = time.time()
    result = CX.run(frames, ccfg, bt)
    if not result.ok:
        print("  回测失败:", result.error); return None
    print(f"  回测 {time.time()-t1:.2f}s, {len(result.weights)} 行, "
          f"step={result.step}, bpd={result.bars_per_day:.2f}")

    # 最后一个「调仓日」= 下标 0, step, 2step … 中最大的那个
    step = result.step
    L = len(result.weights)
    last_reb = ((L - 1) // step) * step
    bar = result.weights.index[last_reb]
    want = result.weights.iloc[last_reb]
    cut = slice(None, bar)
    f2 = {k: v.loc[cut] for k, v in frames.items() if len(v.loc[cut])}

    x = XL.CrossLive(cfg, bt)
    # x.due() 第一次必为真；decide() 用截断后的帧算，判据应该落在同一个 bar
    due, note = x.due(f2)
    w2, note2 = x.decide(f2)
    if w2 is None:
        print(f"  ❌ 实盘没出权重：{note2}（due={due} {note}）"); return None
    a = want.reindex(w2.index).fillna(0.0).to_numpy(dtype=float)
    b = w2.to_numpy(dtype=float)
    d = np.abs(a - b)
    ix = int(np.argmax(d))
    ok = bool(d.max() < 1e-9)
    print(f"  末调仓行 {bar} (i={last_reb}/{L}) Σ|w|={np.abs(a).sum():.4f}")
    print(f"  {'✅ 逐位一致' if ok else '❌ 不一致'}：maxΔ={d.max():.3g} @ "
          f"{w2.index[ix]} (回测 {a[ix]:+.6f} / 实盘 {b[ix]:+.6f})")
    if not ok:
        bad = [(str(w2.index[i]), round(float(a[i]), 6), round(float(b[i]), 6))
               for i in np.argsort(-d)[:5] if d[i] > 1e-9]
        print("  前 5 个差异:", bad)
    return ok


def test_pool_stage():
    print("\n=== 筛池暂存（_apply_pool vs 带状态的 _pool_apply）")
    idx = pd.date_range("2025-01-01", periods=120, freq="D")
    cols = [f"S{i}" for i in range(8)]
    rng = np.random.default_rng(7)
    pool = pd.DataFrame(rng.normal(size=(120, 8)), index=idx, columns=cols)
    score = pd.DataFrame(rng.normal(size=(120, 8)), index=idx, columns=cols)
    ccfg = CX.CrossConfig(pool_mode="multi", pool_keys=["x"], pool_top_pct=50,
                          pool_reb=3, pool_reb_unit="day")
    want = CX._apply_pool(score, pool, 50.0, 0, reb=3, reb_unit="day")
    x = XL.CrossLive(S.StrategyConfig(), None)
    got_rows = []
    for i in range(120):
        p = pool.iloc[:i + 1]
        s = score.iloc[:i + 1]
        got_rows.append(x._pool_apply(s, p, ccfg).iloc[-1])
    got = pd.DataFrame(got_rows, index=idx, columns=cols)
    # 开头那几根回测用整段 rank(pct)，实盘只有一行 —— rank 的 pct 在逐行时
    # 和整段逐行 rank 一致，所以前 2 根（未满 MIN_CROSS）除外应全等
    d = (want - got).abs()
    both_na = want.isna() & got.isna()          # 两边都空 = 一致
    one_na = want.isna() ^ got.isna()           # 一边空一边有值 = 真差异
    diff = (~both_na) & (one_na | (d > 1e-9))
    n = int(diff.to_numpy().sum())
    print(f"  不一致格数 = {n} / {want.size}（逐日增量喂入，最末数据与整段 ffill 比）")
    print("  ✅" if n == 0 else "  ❌")


def test_round():
    print("\n=== 手数取整 / 四舍五入")
    cases = [(0.49, 0, 0), (0.5, 0, 1), (2.5, 0, 3), (-1.5, 0, -2),
             (0.45, 2, 0), (0.45, 1, 0), (-0.3, -3, 0), (float("nan"), 2, 2)]
    for raw, prev, exp in cases:
        got = XL.round_lots(raw, prev)
        print(f"  raw={raw!s:>5} prev={prev:+d} → {got:+d} "
              f"{'✅' if got == exp else '❌ 期望 '+str(exp)}")
    w = pd.Series({"A": 0.2, "B": -0.1, "C": 0.01})
    out = XL.targets_from_weights(
        w, [("A", 0), ("B", 0), ("C", 5), ("D", 2)], 1_000_000,
        lambda k: {"A": 3000, "B": 4000}.get(k, 0),   # C 故意没价
        lambda k: 10.0)
    print("  权重折手数:", out, "(C 没价 → 保持 +5；D 没权重 → 0)")


def main():
    print("=" * 70)
    print("截面实盘 · 决策口径验收")
    print("=" * 70)
    test_round()
    test_pool_stage()
    cfgs = load_cfgs()
    print(f"\n库中截面策略 {len(cfgs)} 条")
    for c in cfgs:
        try:
            XL.check_support(c)
            flag = "✅ 可跑"
        except XL.CrossRefused as exc:
            flag = "⛔ " + str(exc)[:70]
        print(f"  {c.sid} {c.name}: {flag}")
    got = []
    for c in cfgs:
        try:
            XL.check_support(c)
        except XL.CrossRefused:
            continue
        r = run_one(c, c.name)
        if r is not None:
            got.append(r)
    print(f"\n总计 {len(got)} 条参与比对，通过 {sum(got)} 条")
    return 0 if got and all(got) else 1


if __name__ == "__main__":
    sys.exit(main())
