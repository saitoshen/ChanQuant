"""看几个待确认品种的详情：名称 / 乘数 / 最小变动 / 首个交易日。

用法：python _tools/_probe_new_detail.py CZCE.SO GFEX.li DCE.lF
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ttrade import tqfetch


def main() -> int:
    syms = sys.argv[1:] or ["CZCE.SO", "GFEX.li", "DCE.lF", "DCE.ppF", "DCE.vF"]
    api = tqfetch.make_api()
    try:
        for sym in syms:
            ex, prod = sym.split(".", 1)
            ins = [str(x) for x in api.query_quotes(
                ins_class="FUTURE", exchange_id=ex, product_id=prod,
                expired=False) or []]
            print(f"\n===== {sym}  现存合约 {len(ins)} 个")
            print("  ", ins[:8])
            if ins:
                info = api.query_symbol_info(ins)
                row = info.iloc[0]
                for k in ("instrument_id", "instrument_name", "price_tick",
                          "volume_multiple", "exchange_id", "product_id",
                          "delivery_year", "delivery_month"):
                    print(f"   {k:16} {row.get(k)}")
            # 主连日线的第一根 = 上市首日
            kl = api.get_kline_serial(f"KQ.m@{sym}", 86400, 4000)
            api.wait_update()
            if len(kl):
                import pandas as pd
                d0 = pd.Timestamp(int(kl["datetime"].iloc[0])) + pd.Timedelta(hours=8)
                d1 = pd.Timestamp(int(kl["datetime"].iloc[-1])) + pd.Timedelta(hours=8)
                print(f"   主连日线 {len(kl)} 根：{str(d0)[:10]} → {str(d1)[:10]}")
            else:
                print("   主连日线：拿不到")
    finally:
        try:
            api.close()
        except Exception:                                 # noqa: BLE001
            pass
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except BaseException:
        import traceback
        traceback.print_exc()
        raise SystemExit(2)
