import json, urllib.request as u
UA = {"User-Agent": "Mozilla/5.0", "Referer": "https://quote.eastmoney.com/"}
for secid in ("100.SPX", "100.NDX", "100.IXIC", "100.HSI", "100.NKY", "100.DJIA", "100.UDI"):
    url = ("https://push2his.eastmoney.com/api/qt/stock/kline/get?"
           f"secid={secid}&fields1=f1,f2,f3&fields2=f51,f53&klt=101&fqt=1"
           "&beg=20200101&end=20500101")
    try:
        js = json.loads(u.urlopen(u.Request(url, headers=UA), timeout=12).read())
        d = js.get("data") or {}
        ks = d.get("klines") or []
        print(f"{secid:10s} name={d.get('name')} code={d.get('code')} rows={len(ks)} "
              f"last={ks[-1] if ks else None}")
    except Exception as e:
        print(f"{secid:10s} FAIL {type(e).__name__} {str(e)[:60]}")
