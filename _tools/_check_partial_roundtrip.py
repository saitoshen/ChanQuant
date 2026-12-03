# -*- coding: utf-8 -*-
"""库尾半根的**端到端**闭环：写 → 标 → 读切 → 再写完整 → 标记自动清。

单元层面 `_check_partial_tail.py` 已经钉住了三段各自的行为，这里补的是「串起来
还成不成立」—— 而它只有在**真的 DuckDB**（带主键、带 meta 表）上才看得出来：

    upsert_bars 写半根 ⇒ mark_partial 记 dt
      ⇒ load_main 默认切掉（信号/回测看不到）
      ⇒ load_main(drop_partial=False) 保留（画图看得到）
      ⇒ 下一轮重下、写入完整值、mark_partial(None) 清标记
      ⇒ load_main 把那一根**还回来**（不能少一根）

最后一步是最容易错的：标记不清或清不掉，都会让一根**完整** bar 被永久切掉。
用 `TRENDDESK_TQ_DB` 指到临时库，绝不碰用户那份 data_tq/tq.duckdb。

    python _tools/_check_partial_roundtrip.py
"""
import os
import sys
import tempfile

_TMP = tempfile.mkdtemp(prefix="tq_partial_")
os.environ["TRENDDESK_TQ_DB"] = os.path.join(_TMP, "tq_test.duckdb")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pandas as pd  # noqa: E402

from ttrade import tqdata as TD  # noqa: E402
from ttrade import tqstore as TS  # noqa: E402

BAD = []


def ok(cond, msg):
    if not cond:
        BAD.append(msg)


DT = pd.to_datetime(["2026-12-03 14:00", "2026-12-03 14:05", "2026-12-03 14:10"])


def frame(closes, vols):
    return pd.DataFrame({
        "dt": DT, "open": [1.0, 1.0, 1.0], "high": [1.0, 1.0, 1.0],
        "low": [1.0, 1.0, 1.0], "close": closes, "volume": vols,
        "open_oi": [10, 10, 10], "close_oi": [10, 10, 10], "adj_factor": 1.0,
    })


def write(df, partial):
    with TS.connect() as con:
        TS.upsert_bars(con, "RB", "SHFE", "5m", df)
        TS.mark_partial(con, "RB", "SHFE", "5m", partial)


# ---- 1. 第一轮：最后一根还在走（量只有一半） ----
write(frame([100.0, 100.0, 101.0], [10, 10, 5]), "2026-12-03 14:10")

ok(str(TS.last_dt("RB", "SHFE", "5m")) == "2026-12-03 14:10:00",
   "库尾没到 T 时刻（半根没写进去）—— 盘中补完就看着像没更新")

d = TD.load_main("RB", "SHFE", "5m")
ok(len(d) == 2, f"默认没切掉半根（剩 {len(d)} 根，应为 2）")
ok(str(d.attrs.get("partial_tail")) == "2026-12-03 14:10:00",
   "切掉了但没留 `partial_tail`，调用方无从提示")

d = TD.load_main("RB", "SHFE", "5m", drop_partial=False)
ok(len(d) == 3, f"画图那条没保留尾根（剩 {len(d)} 根，应为 3）")

# ---- 2. 第二轮：那根走完了，重下成完整值 ----
write(frame([100.0, 100.0, 102.5], [10, 10, 13]), None)

d = TD.load_main("RB", "SHFE", "5m")
ok(len(d) == 3, f"完整值写回后仍被切掉（剩 {len(d)} 根）—— 标记没清或清不掉")
ok(abs(float(d["close"].iloc[-1]) - 102.5) < 1e-9,
   f"尾根不是重下的完整值：{d['close'].iloc[-1]}")
ok("partial_tail" not in d.attrs, "标记清了但 attrs 还挂着")

if BAD:
    print("FAIL")
    for m in BAD:
        print("  -", m)
    raise SystemExit(1)
print("OK  端到端：半根入库→读取切→画图留→下轮覆盖→标记清→完整值回来")
