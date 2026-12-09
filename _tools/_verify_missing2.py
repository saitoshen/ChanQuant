"""真数据验：新的 `_missing_today` 不再误报「周一凌晨缺 00:00」。

现场原文：`sn多因子策略 1h：最近一个交易日缺 1 根（12-07 00:00）`
（12-07 是周一，前一周日是休市日，凌晨本来就不该有 bar）
"""
import sys, os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import pandas as pd
from types import SimpleNamespace
from ttrade import tqdata, barclock
from ttrade.strategy_runner import PortfolioRunner

r = PortfolioRunner.__new__(PortfolioRunner)
ok = bad = 0


def chk(name, cond, extra=""):
    global ok, bad
    if cond:
        ok += 1
        print(f"  OK   {name}")
    else:
        bad += 1
        print(f"  FAIL {name} {extra}")


# ① sn 1h 真库整帧 ⇒ 不许报缺（旧判据在这里报「12-07 00:00」）
st = SimpleNamespace(cfg=SimpleNamespace(symbol="SN", exchange="SHFE", period="1h"))
df = tqdata.load_main("SN", "SHFE", "1h", adjust="qfq")
got = r._missing_today(st, df, df.index[-1])
chk("sn 1h 整帧无缺", not got, f"报了 {[str(t)[5:16] for t in got]}")

# ② 人为挖掉 12-08 的 10:00 / 11:00 ⇒ 必须抓到
cut = df.drop(index=[pd.Timestamp("2026-12-08 10:00"),
                     pd.Timestamp("2026-12-08 11:00")])
got = {f"{t:%m-%d %H:%M}" for t in r._missing_today(st, cut, df.index[-1])}
chk("sn 1h 挖掉 10:00/11:00 能抓到",
    got == {"12-08 10:00", "12-08 11:00"}, f"实得 {sorted(got)}")

# ③ CF 1h 现场形态：库止于 12-08 09:00，补数段从 12-08 13:00 起（中间空 10/11）
cf = tqdata.load_main("CF", "CZCE", "1h", adjust="qfq")
base = cf[cf.index <= pd.Timestamp("2026-12-08 09:00")]
stc = SimpleNamespace(cfg=SimpleNamespace(symbol="CF", exchange="CZCE", period="1h"))
# 用库里的历史段模拟「补数段」：12-08 10:00 之后（真数据里本来就有）
seg = cf[cf.index >= pd.Timestamp("2026-12-08 10:00")]
hole = base[base.index <= pd.Timestamp("2026-12-07 14:00")]      # 再看前一天
# 直接拼：库尾 12-08 09:00 + 从 13:00 起的段 ⇒ 10:00 / 11:00 空
tail = cf[cf.index >= pd.Timestamp("2026-12-08 13:00")]
merged = pd.concat([base, tail])
got = {f"{t:%m-%d %H:%M}" for t in r._missing_today(stc, merged, merged.index[-1])}
chk("CF 1h 库尾+补数段中间空一段能抓到",
    got == {"12-08 10:00", "12-08 11:00"}, f"实得 {sorted(got)}")

# ④ 未播种门栓：源码里必须有 based 判断
import inspect
sig = inspect.getsource(PortfolioRunner._signal_frame)
chk("_signal_frame 有「未播种才判」的门", 'getattr(st, "based", False)' in sig)
chk("命中后不再 retry（不空转重算）", "retry=False" in sig)

# ⑤ expected_last_bar 的 1h 口径要和库内起点一致（整点，不是时段起点 13:30）
for sym, ex in (("SN", "SHFE"), ("CF", "CZCE"), ("SA", "CZCE")):
    e = barclock.expected_last_bar(sym, ex, "1h", "2026-12-09 14:57")
    chk(f"{sym} 1h exp 是整点（14:57 口径）", e is not None and e.minute == 0, str(e))

print(f"\n{ok} OK / {bad} FAIL")
sys.exit(1 if bad else 0)
