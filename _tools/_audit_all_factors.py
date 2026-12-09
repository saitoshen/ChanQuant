"""穷举核对：**全部 248 个因子**的增量结果必须与全量逐位相同。

这是这次改动最关键的护栏 —— 用户担心「好不容易调好的信号被搞坏」。
不看「回看长度够不够」这种推理，直接拿每一个因子跑对拍。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np

from ttrade import factor_cache as FC
from ttrade import factors as F
from ttrade import tqdata

KEYS = list(F.FACTORS)


def same(a, b, tol=1e-9):
    x, y = a.to_numpy(float), b.to_numpy(float)
    if x.shape != y.shape:
        return False, "长度不同"
    nx, ny = np.isnan(x), np.isnan(y)
    if not np.array_equal(nx, ny):
        bad = int((nx != ny).sum())
        return False, f"NaN 位置不同 {bad} 处"
    m = ~nx
    if not m.any():
        return True, ""
    d = np.abs(x[m] - y[m])
    lim = tol * np.maximum(1.0, np.abs(y[m]))
    hit = d > lim
    if hit.any():
        return False, f"{int(hit.sum())} 根超差，最大 {float(d.max()):.2e}"
    return True, ""


def check(df, tag):
    """首轮全量 + 增量滚 3 根，全部与全量对拍。返回问题列表。"""
    problems = []
    cache = FC.FactorCache()
    # 首轮
    got = cache.raw(df, KEYS)
    for k in KEYS:
        ok, why = same(got[k], F.raw(df, k))
        if not ok:
            problems.append((tag, "首轮", k, why))
    # 增量滚
    for cut in range(1, 4):
        sub = df.iloc[: len(df) - 4 + cut]
        g = cache.raw(sub, KEYS)
        for k in KEYS:
            ok, why = same(g[k], F.raw(sub, k))
            if not ok:
                problems.append((tag, f"滚{cut}", k, why))
    return problems


df = tqdata.load_main("RB", "SHFE", "1h", adjust="qfq")
print(f"RB 1h {len(df)} 根，因子 {len(KEYS)} 个")
allp = check(df, "RB1h")

# 换一个品种 + 换周期再验一遍（不同品种的因子可用性不同）
for sym, ex, per in (("AG", "SHFE", "1d_tq"), ("I", "DCE", "5m")):
    d2 = tqdata.load_main(sym, ex, per, adjust="qfq")
    if d2 is not None and len(d2) > 500:
        print(f"{sym} {per} {len(d2)} 根 …")
        allp += check(d2, f"{sym}{per}")

print()
if allp:
    print(f"❌ {len(allp)} 处不一致：")
    for p in allp[:20]:
        print("   ", p)
else:
    print("✅ 全部因子、全部轮次：增量与全量逐位相同")
os._exit(0 if not allp else 1)
