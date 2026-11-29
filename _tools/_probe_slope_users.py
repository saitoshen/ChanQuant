# -*- coding: utf-8 -*-
"""哪些策略用了 slope_20 / slope_60，它们的因子模式是什么（决定要不要重训模型）。"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ttrade import strategy_store as SS


def main():
    lib = SS.load_library()
    print(f"策略总数 {len(lib)}")
    n = 0
    for c in lib:
        keys = list(getattr(c, "factor_keys", None) or [])
        tkeys = list(getattr(c, "timing_factor_keys", None) or [])
        pkeys = list(getattr(c, "cross_pool_keys", None) or [])
        cfg = getattr(c, "factor_cfg", None) or {}
        w = (cfg.get("weights") or {}) if isinstance(cfg, dict) else {}
        used = [k for k in ("slope_20", "slope_60")
                if k in keys or k in tkeys or k in pkeys or k in w]
        if not used:
            continue
        n += 1
        print(f"\n[{n}] {c.title()}")
        print(f"    family={c.family} period={c.period} "
              f"factor_mode={getattr(c, 'factor_mode', '')}")
        print(f"    调仓 {getattr(c, 'cross_rebalance', '')}"
              f"{getattr(c, 'cross_rebalance_unit', '')}"
              f"｜筛池重排 {getattr(c, 'cross_pool_reb', '')}"
              f"{getattr(c, 'cross_pool_reb_unit', '')}")
        print(f"    用到: {used}")
        print(f"    factor_keys({len(keys)}): {keys}")
        if used and any(k in w for k in used):
            print(f"    weights 里也有: "
                  f"{ {k: w[k] for k in used if k in w} }")
    print(f"\n合共 {n} 条")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
