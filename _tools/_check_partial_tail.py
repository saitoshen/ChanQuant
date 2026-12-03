# -*- coding: utf-8 -*-
"""「库尾那根半根照写 + 打标记 + 读取端切掉」这条链是否对得上。

2026-12-03 用户要求：手动补数和定时补数都要补到 **T 时刻**，历史里出现半根是
正常的，靠 upsert（有就 update、没有就 insert）保证最终完整。

于是 `tqfetch.write_main_many` 不再丢尾根，改成「照写 + `tqstore.mark_partial`
记一笔 + `tqdata.load_main` 切掉」。这条链有三个必须钉住的点，任何一个错了都
是静默脏数据：

1. **清标记必须真的清掉**（`None` → `""` → 读回 `None`）。否则尾根走完之后，
   上一轮的标记还在，每读一次就白切一根**完整** bar；
2. **只能精确相等才切**。陈旧标记不许误伤后面那根完整 bar —— 那是真正的数据
   损失，比多一根半根严重得多；
3. **`drop_partial=False` 原样返回**（画图看盘要看当下这根）。

    python _tools/_check_partial_tail.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import duckdb  # noqa: E402
import pandas as pd  # noqa: E402

from ttrade import tqdata as TD  # noqa: E402
from ttrade import tqstore as TS  # noqa: E402

BAD = []


def ok(cond, msg):
    if not cond:
        BAD.append(msg)


def _con():
    """和真库同构：`meta(k VARCHAR PRIMARY KEY, v VARCHAR)`。"""
    c = duckdb.connect(":memory:")
    c.execute("CREATE TABLE meta (k VARCHAR PRIMARY KEY, v VARCHAR)")
    return c


# ---------------------------------------------------------------- 1. 标记往返
con = _con()
TS.mark_partial(con, "RB", "SHFE", "5m", "2026-12-03 14:05:00")
got = TS.read_partial("RB", "SHFE", "5m", con=con)
ok(got is not None and str(got) == "2026-12-03 14:05:00",
   f"标记写进去读回来不一致：{got!r}")

TS.mark_partial(con, "RB", "SHFE", "5m", None)
ok(TS.read_partial("RB", "SHFE", "5m", con=con) is None,
   "`mark_partial(None)` 之后还能读到标记 —— 完整 bar 会被白切一根")

TS.mark_partial(con, "RB", "SHFE", "5m", "")
ok(TS.read_partial("RB", "SHFE", "5m", con=con) is None,
   "`mark_partial("")` 之后还能读到标记 —— 空串必须等价于「没有标记」")

# 老库 / 表都不存在时不能抛
ok(TS.read_partial("RB", "SHFE", "5m", con=duckdb.connect(":memory:")) is None,
   "meta 表不存在时 `read_partial` 应该返回 None，而不是抛异常")

# 没有主键的老库：`INSERT OR REPLACE` 会 BinderException，必须退成删+插而不是抛
_c2 = duckdb.connect(":memory:")
_c2.execute("CREATE TABLE meta (k VARCHAR, v VARCHAR)")
TS.mark_partial(_c2, "RB", "SHFE", "5m", "2026-12-03 14:05:00")
ok(TS.read_partial("RB", "SHFE", "5m", con=_c2) is not None,
   "meta 没有主键时标记写不进去 —— 这一步在下载循环里，抛出去会打断整批")

# ---------------------------------------------------------------- 2. 切尾根
IDX = pd.to_datetime(["2026-12-03 13:55", "2026-12-03 14:00", "2026-12-03 14:05"])
DF = pd.DataFrame({"open": [1.0, 1.0, 1.0], "high": [1.0, 1.0, 1.0],
                   "low": [1.0, 1.0, 1.0], "close": [1.0, 1.0, 2.0],
                   "volume": [10, 10, 5]}, index=IDX)


def _with_marker(at):
    _orig = TS.read_partial
    TS.read_partial = lambda *a, **k: (pd.Timestamp(at) if at else None)
    return _orig


_orig = _with_marker("2026-12-03 14:05")
try:
    d = TD._cut_partial(DF.copy(), "RB", "SHFE", "5m", True)
    ok(len(d) == 2, f"标记 = 尾根时应该切掉那根（剩 2 根），实际 {len(d)}")
    ok(str(d.attrs.get("partial_tail")) == "2026-12-03 14:05:00",
       "切掉之后 `partial_tail` 没留在 attrs 里，调用方无从提示")

    d = TD._cut_partial(DF.copy(), "RB", "SHFE", "5m", False)
    ok(len(d) == 3, f"`drop=False` 应该原样保留 3 根，实际 {len(d)}")
    ok("partial_tail" in d.attrs, "`drop=False` 时也该挂 `partial_tail` 供画图标注")

    # 陈旧标记：记的是 14:00，而库里已经写到 14:05（完整 bar）
    _with_marker("2026-12-03 14:00")
    d = TD._cut_partial(DF.copy(), "RB", "SHFE", "5m", True)
    ok(len(d) == 3,
       f"陈旧标记误切了完整 bar（剩 {len(d)} 根）—— 只能精确相等才切")

    _with_marker(None)
    d = TD._cut_partial(DF.copy(), "RB", "SHFE", "5m", True)
    ok(len(d) == 3 and "partial_tail" not in d.attrs,
       "没有标记时不该切、也不该挂 attrs")
finally:
    TS.read_partial = _orig

# ---------------------------------------------------------- 3. 源码层面的口径
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


FETCH = _read("ttrade/tqfetch.py")
DATA = _read("ttrade/tqdata.py")
UPD = _read("ttrade/updater.py")

ok("S.mark_partial(con, sym, ex, period, partial_at)" in FETCH,
   "`write_main_many` 没写半根标记 —— 读取端就认不出那根是半根")
ok("while cut > 0 and barclock.is_unfinished" not in FETCH,
   "`write_main_many` 里还在按 `is_unfinished` 丢弃尾根（库尾就到不了 T）")
ok("fresh = last is not None and last.date() >= end - timedelta(days=3)" in FETCH,
   "`write_contracts` 没有「最近 3 天必下」的窗口，半根要等 5 天才自愈")
ok("not fresh and last.date() >= end - timedelta(days=5)" in FETCH,
   "`write_contracts` 的 5 天跳过窗口被改坏了")
ok("df = _cut_partial(df, symbol, exchange, src, drop_partial)" in DATA,
   "`load_main` 没有调用 `_cut_partial` —— 半根会流进信号和回测")
ok("drop_partial: bool = True" in DATA,
   "`load_main` 的 `drop_partial` 默认值不是 True（默认必须切，画图才传 False）")
ok("库尾停在" in UPD,
   "`update_futures` 没在库尾落后时留说明 —— 又会变成「补过了就是没有」")

# --------------------------------------------------------------- 4. 收尾
if BAD:
    print("FAIL")
    for m in BAD:
        print("  -", m)
    raise SystemExit(1)
print("OK  半根浮 bar：写入 → 标记 → 读取切尾根，三段一致")
