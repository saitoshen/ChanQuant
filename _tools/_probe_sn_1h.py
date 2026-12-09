"""查 sn（锡，SHFE）1h 的 bar 起点：确认「12-07 00:00」这条缺口是真缺还是判据误报。

提示原文：`sn多因子策略 1h：最近一个交易日缺 1 根（12-07 00:00）`
2026-12-07 是**周一**，之前是周日 —— 周日夜里没有夜盘，周一凌晨本来就不该有
00:00 那根。如果模板把「周四/周五凌晨」（前一晚有夜盘）的时刻套到周一头上，
就会永久判缺。
"""
import sys, os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import pandas as pd
from ttrade import tqdata, symbols_info, barclock

for ex in ("SHFE",):
    print(f"SN_{ex} 时段(分钟) =", symbols_info.session_ranges("SN", ex))
    df = tqdata.load_main("SN", ex, "1h", adjust="qfq")
    print(f"共 {len(df)} 根，库尾 {df.index[-1]}")
    d = df[df.index >= "2026-12-03"]
    for t in d.index:
        wd = "一二三四五六日"[t.weekday()]
        print(f"   {t}  周{wd}")
    print("近 6 个自然日各有哪些时刻：")
    for day, g in df.groupby(df.index.normalize()):
        if day < pd.Timestamp("2026-12-03"):
            continue
        print(f"   {day.date()} 周{'一二三四五六日'[day.weekday()]}:",
              sorted(t.strftime("%H:%M") for t in g.index))
    print("trading_day 归属：")
    try:
        tds = pd.to_datetime(tqdata.trading_days(d.index))
        for t, td in zip(d.index, tds):
            print(f"   {t}  ->  {td.date() if pd.notna(td) else 'NaT'}")
    except Exception as exc:                   # noqa: BLE001
        print("   算不出来：", type(exc).__name__, exc)
    print("当前 1h 该到的最后一根 =", barclock.expected_last_bar("SN", ex, "1h"))
