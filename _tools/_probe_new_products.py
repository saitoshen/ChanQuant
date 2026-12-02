"""查天勤：每个期货品种「最早交割月」→ 判断是不是新上市。

用法：python _tools/_probe_new_products.py [months]
默认 6 个月。只打印，不写任何文件。
"""
from __future__ import annotations

import glob
import os
import sys
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ttrade import tqfetch, tqsdk_symbols as TS

CHUNK = 400


def main() -> int:
    months = int(sys.argv[1]) if len(sys.argv) > 1 else 6
    cutoff = date.today() - timedelta(days=30 * months)
    api = tqfetch.make_api()
    try:
        prods: dict[tuple[str, str], list[str]] = {}
        for ex in TS.TQ_EXCHANGE:
            for expired in (False, True):
                try:
                    ins = api.query_quotes(ins_class="FUTURE", exchange_id=ex,
                                           expired=expired)
                except Exception as exc:                  # noqa: BLE001
                    print(f"[{ex}] expired={expired} 失败：{exc}")
                    continue
                for one in ins or []:
                    iid = str(one)
                    if iid.startswith("KQ.") or "." not in iid:
                        continue
                    prod = "".join(ch for ch in iid.split(".", 1)[1]
                                   if not ch.isdigit())
                    if prod:
                        prods.setdefault((ex, prod), []).append(iid)
            print(f"[{ex}] 累计品种 {len({p for e, p in prods if e == ex})} 个",
                  flush=True)

        first: dict[tuple[str, str], tuple[int, int]] = {}
        for (ex, prod), vals in prods.items():
            for i in range(0, len(vals), CHUNK):
                try:
                    info = api.query_symbol_info(vals[i:i + CHUNK])
                except Exception:                         # noqa: BLE001
                    continue
                for iid, row in info.iterrows():
                    try:
                        y = int(row.get("delivery_year") or 0)
                        m = int(row.get("delivery_month") or 0)
                    except Exception:                     # noqa: BLE001
                        continue
                    if y < 2000 or not (1 <= m <= 12):
                        continue
                    key = (ex, prod)
                    cur = first.get(key)
                    if cur is None or (y, m) < cur:
                        first[key] = (y, m)

        rows = []
        for (ex, prod), (y, m) in first.items():
            rows.append((f"{y:04d}-{m:02d}", ex, prod, len(prods[(ex, prod)])))
        rows.sort()

        here = os.path.join(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))), "data_futures")
        local = set()
        for fp in glob.glob(os.path.join(here, "*.csv")):
            stem = os.path.basename(fp)[:-4]
            if "_" in stem:
                local.add(stem.rsplit("_", 1)[0].upper())

        print(f"\n最早交割月  交易所  品种   合约总数  本地有")
        for ym, ex, prod, n in rows:
            have = "有" if prod.upper() in local else "**无**"
            print(f"{ym:10}  {ex:6}  {prod:6}  {n:6}    {have}")

        cm = (cutoff.year, cutoff.month)
        print(f"\ncutoff = {cutoff}（最早交割月 >= {cm[0]}-{cm[1]:02d} 视为新上市）")
        print("近 %d 个月新上市（按最早交割月）：" % months)
        for ym, ex, prod, n in rows:
            y, m = int(ym[:4]), int(ym[5:7])
            if (y, m) >= cm:
                have = "已有" if prod.upper() in local else "缺"
                print(f"   {ym}  {ex:6}  {prod:6}  {have}")
        print("\n本地没有的品种：")
        for ym, ex, prod, n in rows:
            if prod.upper() not in local:
                print(f"   {ym}  {ex:6}  {prod:6}  合约 {n}")
    finally:
        try:
            api.close()
        except Exception:                                 # noqa: BLE001
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
