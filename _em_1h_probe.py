"""探测东财能不能给 dxy / usdcnh 的 1h 线（以及 5m/15m/30m）。"""
import json

import requests

HEAD = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/120 Safari/537.36"),
    "Referer": "https://data.eastmoney.com/",
}
URL = "https://push2his.eastmoney.com/api/qt/stock/kline/get"

CASES = [("usdcnh", "133.USDCNH"), ("dxy", "100.UDI"),
         ("spx", "100.SPX"), ("hsi", "100.HSI")]
KLT = [("1h", "60"), ("30m", "30"), ("15m", "15"), ("5m", "5"), ("1m", "1")]

for name, secid in CASES:
    print(f"\n===== {name}  ({secid})")
    for lab, klt in KLT:
        q = {"secid": secid, "fields1": "f1,f2,f3", "fields2": "f51,f52,f53,f54,f55,f56,f57",
             "klt": klt, "fqt": "1", "beg": "0", "end": "20500101", "lmt": "1000000"}
        try:
            r = requests.get(URL, params=q, headers=HEAD, timeout=20)
            j = r.json() or {}
        except Exception as e:
            print(f"  {lab:3s} 请求失败 {type(e).__name__}: {e}")
            continue
        data = j.get("data") or {}
        rows = data.get("klines") or []
        if not rows:
            print(f"  {lab:3s} 空（rc={j.get('rc')} msg={j.get('message') or data.get('name')})")
            continue
        print(f"  {lab:3s} {len(rows):6d} 根  {rows[0].split(',')[0]} → {rows[-1].split(',')[0]}"
              f"   末根 {rows[-1]}")
