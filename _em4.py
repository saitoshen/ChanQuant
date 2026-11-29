import sys, os, json, urllib.request as u
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pandas as pd, numpy as np
from ttrade import macro as M

UA = {"User-Agent": "Mozilla/5.0", "Referer": "https://quote.eastmoney.com/"}
def em(secid, beg="20060101"):
    url = ("https://push2his.eastmoney.com/api/qt/stock/kline/get?"
           f"secid={secid}&fields1=f1,f2,f3&fields2=f51,f53&klt=101&fqt=1"
           f"&beg={beg}&end=20500101")
    js = json.loads(u.urlopen(u.Request(url, headers=UA), timeout=15).read())
    d = js.get("data") or {}
    rows = [k.split(",") for k in (d.get("klines") or [])]
    if not rows: return None, d.get("name")
    s = pd.Series([pd.to_numeric(r[1], errors="coerce") for r in rows],
                  index=pd.to_datetime([r[0] for r in rows])).dropna()
    return s.sort_index(), d.get("name")

CAND = {"spx": ("100.SPX",), "ixic": ("100.NDX", "100.IXIC"),
        "hsi": ("100.HSI",), "n225": ("100.NKY", "100.N225", "100.NIKKEI")}

def best_k(a, b, lo, hi, ks=(-1, 0, 1)):
    ra, rb = a.pct_change(), b.pct_change()
    ra, rb = ra.loc[lo:hi].dropna(), rb.loc[lo:hi].dropna()
    out = {}
    for k in ks:
        sh = rb.copy(); sh.index = sh.index - pd.Timedelta(days=k)
        j = pd.concat([ra.rename("a"), sh.rename("b")], axis=1, sort=True).dropna()
        if len(j) >= 60:
            out[k] = (round(float(j["a"].corr(j["b"])), 3), len(j))
    return out

for code, cands in CAND.items():
    got = None
    for secid in cands:
        s, name = em(secid)
        if s is not None and len(s) > 500:
            got = (secid, s, name); break
    if got is None:
        print(f"[{code}] 东财取不到（试过 {cands}）"); continue
    secid, s, name = got
    s = s[s.index < pd.Timestamp.today().normalize()]      # 只留收完的
    s.to_csv(f"data_macro_ref/{code}_em_daily.csv", encoding="utf-8-sig")
    t = M.series(code)
    print(f"[{code}] 东财 {secid} name={name} {len(s)} 行 {s.index[0]:%Y-%m-%d}~{s.index[-1]:%Y-%m-%d}"
          f" | Tushare {len(t)} 行 {t.index[0]:%Y-%m-%d}~{t.index[-1]:%Y-%m-%d}")
    for tag, lo, hi in (("2021-2023","2021-01-01","2023-12-31"),
                        ("2024-2026","2024-01-01","2026-12-31")):
        r = best_k(t, s, pd.Timestamp(lo), pd.Timestamp(hi))
        if r:
            b = max(r.items(), key=lambda kv: abs(kv[1][0]))
            print(f"    {tag} vs 东财 {r} → k={b[0]:+d}")
    # 按最近段最佳偏移摊开
    r = best_k(t, s, pd.Timestamp("2024-01-01"), pd.Timestamp("2026-12-31"))
    if r:
        k = max(r.items(), key=lambda kv: abs(kv[1][0]))[0]
        sh = s.copy(); sh.index = sh.index - pd.Timedelta(days=k)
        j = pd.concat([t.rename("tushare"), sh.rename("em")], axis=1, sort=True).dropna()
        print(f"    k={k:+d} 最后 3 行:", {d.strftime('%m-%d'): (round(float(a),3), round(float(b),3))
              for d, a, b in zip(j.index[-3:], j["tushare"].tail(3), j["em"].tail(3))})
