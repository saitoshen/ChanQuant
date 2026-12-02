"""把 SO（葵花籽油）/ LI（氢氧化锂）落成正式的品种：日线 CSV + 清单 + 品种信息。

用法：python _tools/_seed_new_products.py
前提：`_tools/_add_new_products.py` 已经把天勤 1d/1h/5m 下进 DuckDB。
"""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pandas as pd

from ttrade import symbols_info, tqdata

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "data_futures")

# 品种, 交易所, 天勤 ts 后缀, 名称, 乘数
NEW = [
    ("SO", "CZCE", "ZCE", "葵花籽油", 20.0),
    ("LI", "GFEX", "GFE", "氢氧化锂", 1.0),
]

EX_CN = {"CZCE": "郑商所", "GFEX": "广期所"}


def main() -> int:
    mpath = os.path.join(OUT, "_manifest.json")
    with open(mpath, encoding="utf-8") as fh:
        manifest = json.load(fh)
    have = {x["ts_code"]: x for x in manifest}

    for sym, ex, ts_sfx, name, mult in NEW:
        raw = tqdata.tqstore.load_bars(sym, ex, "1d")
        if raw is None or not len(raw):
            print(f"  [!] {sym}_{ex} 库里没有日线，先跑 _add_new_products.py")
            continue
        d = raw.copy()
        v = pd.to_numeric(d["volume"], errors="coerce").fillna(0.0).to_numpy(float)
        c = pd.to_numeric(d["close"], errors="coerce").fillna(0.0).to_numpy(float)
        d["amount"] = v * c * mult / 1e4          # 万元，与 Tushare 口径一致
        d["date"] = pd.DatetimeIndex(d.index).strftime("%Y-%m-%d")
        out = pd.DataFrame({
            "ts_code": f"{sym}.{ts_sfx}",
            "name": name,
            "date": d["date"].to_numpy(),
            "open": d["open"].to_numpy(),
            "high": d["high"].to_numpy(),
            "low": d["low"].to_numpy(),
            "close": d["close"].to_numpy(),
            "volume": d["volume"].to_numpy(),
            "amount": d["amount"].to_numpy(),
            "open_interest": d["open_oi"].to_numpy(),
            "adj_factor": d["adj_factor"].to_numpy(),
        })
        fp = os.path.join(OUT, f"{sym}_{ex}.csv")
        out.to_csv(fp, index=False, encoding="utf-8-sig")
        print(f"  写出 {os.path.basename(fp)}：{len(out)} 行 "
              f"{out['date'].iloc[0]} ~ {out['date'].iloc[-1]}")

        rec = {
            "ts_code": f"{sym}.{ts_sfx}", "symbol": sym, "name": name,
            "exchange": ex, "exchange_cn": EX_CN.get(ex, ex),
            "rows": int(len(out)),
            "start": str(out["date"].iloc[0]), "end": str(out["date"].iloc[-1]),
            "med_amount": float(pd.to_numeric(out["amount"]).median()),
            "adj_factor_end": float(out["adj_factor"].iloc[-1]),
            "adj_factor_span": float(out["adj_factor"].max()
                                     / max(out["adj_factor"].min(), 1e-9)),
            "adjusted": True, "file": f"{sym}_{ex}.csv",
        }
        have[rec["ts_code"]] = rec
        # 乘数：CSV 的 amount 就是按这个乘数算的，反推是循环 —— 直接落覆盖表
        symbols_info.set_override(sym, ex, manual=True, mult=mult,
                                  tick=1.0 if sym == "SO" else 20.0)
        print(f"  品种信息：{sym} 乘数 {mult} 已写入覆盖表")

    items = sorted(have.values(), key=lambda x: (x["exchange"], x["symbol"]))
    with open(mpath, "w", encoding="utf-8") as fh:
        json.dump(items, fh, ensure_ascii=False, indent=1)
    print(f"清单已更新：{len(items)} 个品种")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
