# -*- coding: utf-8 -*-
"""强制重下天勤真实合约，补齐 2018–2020 历史缺口。

用法：
    python _tools/_redownload_tq_contracts.py 1d
    python _tools/_redownload_tq_contracts.py 1h --symbols RB_SHFE,MA_CZCE

默认 78 品种全跑，years=11（起点约 2015-11），force=True 让已到期但只下
了一部分的合约也从起点重下。落库 INSERT OR REPLACE，不会丢已有 key。
"""
import argparse
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from ttrade import tqfetch, tqstore  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("period", choices=["1d", "1h", "5m"])
    ap.add_argument("--years", type=int, default=11)
    ap.add_argument("--symbols", default="", help="逗号分隔的 品种_交易所，默认全部")
    args = ap.parse_args()

    cm = tqstore.connect(read_only=True)
    con = cm.__enter__()
    pairs = [tuple(r) for r in con.execute(
        "SELECT DISTINCT symbol, exchange FROM contract_bars"
        " ORDER BY symbol, exchange").fetchall()]
    cm.__exit__(None, None, None)
    if args.symbols:
        want = {s.strip() for s in args.symbols.split(",") if s.strip()}
        pairs = [(s, e) for s, e in pairs if f"{s}_{e}" in want]

    print(f"强制重下 {args.period}：{len(pairs)} 个品种，起点 years={args.years}",
          flush=True)
    api = tqfetch.make_api()
    t0 = time.time()
    total = 0
    failed = []
    try:
        for i, (sym, ex) in enumerate(pairs, 1):
            key = f"{sym}_{ex}"
            try:
                r = tqfetch.write_contracts(api, sym, ex, args.period,
                                            args.years, force=True)
            except Exception as exc:  # noqa: BLE001
                print(f"  [{i}/{len(pairs)}] {key} 异常 {type(exc).__name__}: {exc}",
                      flush=True)
                failed.append(key)
                try:
                    api.close()
                except Exception:
                    pass
                api = tqfetch.make_api()
                continue
            total += int(r.get("rows") or 0)
            if i % 5 == 0 or r.get("failed") or r.get("status", "").startswith("查合约失败"):
                print(f"  [{i}/{len(pairs)}] {key}: +{r.get('rows', 0)} 行 "
                      f"合约{r.get('contracts', 0)} 跳过{r.get('skipped', 0)} "
                      f"失败{r.get('failed', 0)} {r.get('status', '')} "
                      f"累计 +{total} 行 / {time.time() - t0:.0f}s", flush=True)
            if r.get("failed"):
                failed.append(key)
                try:
                    api.close()
                except Exception:
                    pass
                api = tqfetch.make_api()
    finally:
        try:
            api.close()
        except Exception:
            pass
    print(f"\n完成：{args.period} 共 +{total} 行，耗时 {time.time() - t0:.0f} 秒，"
          f"失败品种 {len(failed)} 个：{failed[:20]}", flush=True)


if __name__ == "__main__":
    main()
