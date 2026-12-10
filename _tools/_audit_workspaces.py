"""用**真实工作区里的全部策略**校验：因子增量 vs 全量，值和信号是否有差别。

用户要求：「对目前系统的 5 个工作区加载的所有策略来校验比较下因子增量计算和
全量计算是否有值的差别和信号的差别」。

做法：读 `workspaces.json` → 取每个工作区的 members（sid）→ 从策略库取配置
→ 对每条**因子类**策略，在同一份行情上分别用「全量」和「增量」跑
`run_factor_strategy`，比：

  ① 因子原始值（f_* 列）：NaN 位置 + 数值
  ② 因子分数（factor_score）
  ③ **信号（signal）** —— 用户最关心的那个
  ④ 以及「最后 5 根」的信号（实盘真正会用到的那几根）
"""
import json
import os
import sys
import traceback

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np

from ttrade import factor_cache as FC
from ttrade import factor_strategy as FS
from ttrade import replay, strategy_store as SStore, tqdata
from ttrade.paths import user_dir


def load_ws():
    path = os.path.join(user_dir(), "workspaces.json")
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def cmp_series(a, b, tol=1e-9):
    """返回 (问题描述, 最大绝对差)。None 表示一致。"""
    x, y = a.to_numpy(float), b.to_numpy(float)
    if x.shape != y.shape:
        return f"长度不同 {x.shape} vs {y.shape}", None
    nx, ny = np.isnan(x), np.isnan(y)
    if not np.array_equal(nx, ny):
        return f"NaN 位置差 {int((nx != ny).sum())} 处", None
    m = ~nx
    if not m.any():
        return None, 0.0
    d = np.abs(x[m] - y[m])
    worst = float(d.max())
    if worst > tol * np.maximum(1.0, np.abs(y[m])).max():
        return f"{int((d > tol).sum())} 根超差", worst
    return None, worst


def main():
    d = load_ws()
    # 🔴 组合页**实际在跑**的是 `portfolio.json`（组合页的策略表），不是
    # `strategy_lib.json`（研究页的模板库）。两者 sid 完全不相交 —— 拿错库
    # 会得到「0 条策略」，看着像"全都通过"，其实一个都没比。
    pfile = os.path.join(user_dir(), "portfolio.json")
    with open(pfile, encoding="utf-8") as fh:
        raw = json.load(fh)
    by_sid = {}
    for it in (raw if isinstance(raw, list) else raw.values()):
        if not isinstance(it, dict):
            continue
        try:
            by_sid[it["sid"]] = SStore.StrategyConfig(**it)
        except Exception:          # noqa: BLE001 - 老字段缺失就跳过
            continue
    print(f"策略库共 {len(by_sid)} 条配置\n")

    tot_strat = 0
    tot_factor = 0
    rows = []
    df_cache = {}

    for w in d.get("items") or []:
        name = w.get("name") or "?"
        members = w.get("members") or []
        w_strat = w_factor = w_bad = w_skip = 0
        for m in members:
            sid = m.get("sid") if isinstance(m, dict) else str(m)
            cfg = by_sid.get(sid)
            if cfg is None:
                continue
            tot_strat += 1
            w_strat += 1
            fam = getattr(cfg, "family", "") or ""
            mode = getattr(cfg, "factor_mode", "") or ""
            keys = list(getattr(cfg, "factor_keys", None) or [])
            # 只有真会算因子的才比（纯规则策略不碰 factor_cache）
            if not keys or fam not in ("factor", "rule"):
                continue
            if fam == "rule" and not mode:
                continue
            sym, ex, per = cfg.symbol, cfg.exchange, cfg.period
            ck = (sym, ex, per)
            if ck not in df_cache:
                try:
                    df_cache[ck] = tqdata.load_main(sym, ex, per, adjust="qfq")
                except Exception:      # noqa: BLE001
                    df_cache[ck] = None
            df = df_cache[ck]
            if df is None or len(df) < 200:
                continue
            tot_factor += 1
            w_factor += 1
            try:
                fc = replay.factor_config(getattr(cfg, "factor_cfg", None) or {})
                # 全量
                try:
                    a = FS.run_factor_strategy(df, mode or "single", keys, fc,
                                               base_period=per)
                except Exception as exc0:      # noqa: BLE001
                    # 全量都跑不出来（数据不足 / 跨周期缺行情）—— 和增量无关，
                    # 单独记一类，不能算成「增量造成的差异」
                    rows.append((name, cfg.name or sid, sym, per, len(keys),
                                 0.0, 0.0, -2,
                                 [f"全量本身跑不出：{str(exc0)[:50]}"]))
                    w_skip += 1
                    continue
                # 增量（新建缓存，首轮全量、之后增量；这里同帧调用两次以走增量）
                cache = FC.FactorCache()
                FS.run_factor_strategy(df, mode or "single", keys, fc,
                                       base_period=per, raw_cache=cache)
                b = FS.run_factor_strategy(df, mode or "single", keys, fc,
                                           base_period=per, raw_cache=cache)
                issues = []
                # ① 因子原始值
                worst_val = 0.0
                for c in a.df.columns:
                    if not str(c).startswith("f_"):
                        continue
                    if c not in b.df.columns:
                        issues.append(f"缺列 {c}")
                        continue
                    p, wd = cmp_series(a.df[c], b.df[c])
                    if p:
                        issues.append(f"{c}: {p}")
                    elif wd:
                        worst_val = max(worst_val, wd)
                # ② 分数
                p, worst_score = cmp_series(a.df["factor_score"],
                                            b.df["factor_score"])
                if p:
                    issues.append(f"factor_score: {p}")
                # ③ 信号
                sa = a.df["signal"].to_numpy(int)
                sb = b.df["signal"].to_numpy(int)
                diff_n = int((sa != sb).sum())
                last5_diff = int((sa[-5:] != sb[-5:]).sum())
                if diff_n:
                    issues.append(f"signal 差 {diff_n} 根（末5根 {last5_diff}）")
                rows.append((name, cfg.name or sid, sym, per, len(keys),
                             worst_val or 0.0, worst_score or 0.0,
                             diff_n, issues))
                if issues:
                    w_bad += 1
            except Exception as exc:   # noqa: BLE001
                rows.append((name, cfg.name or sid, sym, per, len(keys),
                             0.0, 0.0, -1,
                             [f"跑失败 {type(exc).__name__}: {str(exc)[:60]}"]))
                w_bad += 1
        print(f"[{name}] 策略 {w_strat} 条，其中因子类 {w_factor} 条，"
              f"有问题 {w_bad} 条，数据不足跳过 {w_skip} 条")

    print()
    print("=" * 96)
    hdr = f"{'工作区':<14}{'策略':<22}{'品种':<10}{'周期':<8}{'因子':>4}{'值差':>11}{'分数差':>11}{'信号差':>7}  结论"
    print(hdr)
    print("-" * 96)
    bad = skip = 0
    for (wn, sn, sym, per, nk, wv, ws, dn, issues) in rows:
        if dn == -2:
            flag = "— " + issues[0][:40]
            skip += 1
        elif issues:
            flag = "⚠ " + issues[0][:36]
            bad += 1
        else:
            flag = "OK"
        print(f"{wn[:13]:<14}{sn[:21]:<22}{sym:<10}{per:<8}{nk:>4}"
              f"{wv:>11.2e}{ws:>11.2e}{dn:>7}  {flag}")
    print("-" * 96)
    print(f"合计：策略 {tot_strat} 条，因子类 {tot_factor} 条，"
          f"**增量与全量有差异 {bad} 条**，数据不足（两边都跑不出）{skip} 条")
    # 汇总最大差
    if rows:
        mv = max((r[5] or 0) for r in rows)
        ms = max((r[6] or 0) for r in rows)
        print(f"全库最大因子值差 {mv:.3e}，最大分数差 {ms:.3e}")
    os._exit(0 if not bad else 1)


main()
