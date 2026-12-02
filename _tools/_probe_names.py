"""列出天勤所有期货品种的名称 / 乘数 / 最小变动，并标出本地没有的。

用法：python _tools/_probe_names.py
"""
from __future__ import annotations

import glob
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ttrade import tqfetch, tqsdk_symbols as TS

CHUNK = 400


def main() -> int:
    api = tqfetch.make_api()
    try:
        prods: dict[tuple[str, str], list[str]] = {}
        for ex in TS.TQ_EXCHANGE:
            ins = api.query_quotes(ins_class="FUTURE", exchange_id=ex,
                                   expired=False)
            for one in ins or []:
                iid = str(one)
                if iid.startswith("KQ.") or "." not in iid:
                    continue
                prod = "".join(ch for ch in iid.split(".", 1)[1]
                               if not ch.isdigit())
                if prod:
                    prods.setdefault((ex, prod), []).append(iid)
            print(f"[{ex}] {len({p for e, p in prods if e == ex})} 个", flush=True)

        here = os.path.join(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))), "data_futures")
        local = set()
        for fp in glob.glob(os.path.join(here, "*.csv")):
            stem = os.path.basename(fp)[:-4]
            if "_" in stem:
                local.add(stem.rsplit("_", 1)[0].upper())

        out = []
        for (ex, prod), vals in sorted(prods.items()):
            if prod.upper() in local:
                continue
            name = mult = tick = ""
            for i in range(0, len(vals), CHUNK):
                info = api.query_symbol_info(vals[i:i + CHUNK])
                if len(info):
                    r = info.iloc[0]
                    name = str(r.get("instrument_name") or "")
                    mult = r.get("volume_multiple")
                    tick = r.get("price_tick")
                    break
            out.append((ex, prod, name, mult, tick, len(vals)))
        print("\n本地没有的品种：")
        for ex, prod, name, mult, tick, n in out:
            print(f"   {ex:6} {prod:6} {name:12} 乘数={mult} tick={tick} 合约{n}")
    finally:
        try:
            api.close()
        except Exception:                                 # noqa: BLE001
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
