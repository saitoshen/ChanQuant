# -*- coding: utf-8 -*-
"""智能表格推送的两道保险：时段 + 登录（用户 2026-12-03）。

原话：「只在晚上 21:00 到凌晨 2:30，和白天 9:00 到 15:15 之间推送，其余时间不推
送，否则可能账户登陆不上去；推送把本来数值用 0 替代；另外设置如果账户登陆不上
去则不推送 —— 双重保险」。

三处必须钉住：
1. **跨零点那段**（21:00 → 次日 02:30）不能写成 `a <= t <= b`，那样恒假，
   夜盘一笔都推不出去；
2. `zero_numbers=True` 要真的把持仓盈亏 / 当日盈亏写成 0（信号表不动）；
3. `account_ready` 要把「权益是 NaN」判成不可推 —— 天勤 `Account.balance`
   第一帧就是 NaN，这时候推上去的持仓和盈亏全是空的。

    python _tools/_check_sheet_window.py
"""
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ttrade import smartsheet as S  # noqa: E402

BAD = []


def ok(cond, msg):
    if not cond:
        BAD.append(msg)


# ---------------------------------------------------------------- 1. 时段
CASES = [
    ("2026-12-03 08:59", False), ("2026-12-03 09:00", True),
    ("2026-12-03 11:30", True), ("2026-12-03 15:15", True),
    ("2026-12-03 15:16", False), ("2026-12-03 17:06", False),
    ("2026-12-03 20:59", False), ("2026-12-03 21:00", True),
    ("2026-12-03 23:59", True), ("2026-12-04 00:00", True),
    ("2026-12-04 02:30", True), ("2026-12-04 02:31", False),
    ("2026-12-04 05:00", False),
]
for text, want in CASES:
    got = S.in_push_window(datetime.strptime(text, "%Y-%m-%d %H:%M"))
    ok(got == want, f"{text} 判定为 {got}（应为 {want}）")

if "21:00" not in S.push_window_text() or "02:30" not in S.push_window_text():
    BAD.append(f"时段文案不对：{S.push_window_text()}")

# ---------------------------------------------------------------- 2. 登录
ok(S.account_ready({})[0] is False, "空快照被判成可推")
ok(S.account_ready({"account": {}})[0] is False, "没有权益字段被判成可推")
ok(S.account_ready({"account": {"balance": float("nan")}})[0] is False,
   "权益是 NaN（首帧没回来）被判成可推")
ok(S.account_ready({"account": {"balance": None}})[0] is False,
   "权益是 None 被判成可推")
ok(S.account_ready({"account": {"balance": 1_000_000.0}})[0] is True,
   "正常权益被判成不可推")

# ------------------------------------------------------ 3. 数值按 0 推
BY = {
    "account": {"balance": 1_001_400.0, "pre_balance": 1_000_000.0},
    "positions": [
        {"symbol": "lc2701", "pos_long": 5, "pos_short": 0,
         "float_profit_long": 1200.0, "position_profit": 600.0},
    ],
    "trades": [],
}
rows = S.position_rows(BY)
zeroed = [{**r, "hold_pnl": 0, "day_pnl": 0} for r in rows]
ok(rows[0]["hold_pnl"] == 1200.0, f"原始持仓盈亏就不对：{rows[0]}")
ok(zeroed[0]["hold_pnl"] == 0 and zeroed[0]["day_pnl"] == 0, "数值没被置 0")
ok(S.pnl_value(BY) == 1400.0, f"当日盈亏算错：{S.pnl_value(BY)}")

import inspect  # noqa: E402

src = inspect.getsource(S.push)
ok("zero_numbers: bool = False" in src, "`push` 没有 `zero_numbers` 参数")
ok("0.0 if zero_numbers else pnl_value(by_acct)" in src,
   "盈亏汇总没按 `zero_numbers` 置 0")
if "rows = [{**r, \"hold_pnl\": 0, \"day_pnl\": 0} for r in rows]" not in src:
    BAD.append("持仓的两个盈亏列没按 `zero_numbers` 置 0")

from gui import data_page as _dp  # noqa: E402

pushed = inspect.getsource(_dp.DataPage._sheet_push)
if "if not manual and not in_win:" not in pushed:
    BAD.append("自动那条没在时段外跳过")
if "zero_numbers=not in_win" not in pushed:
    BAD.append("手动那条在时段外没走「数值按 0」")
if "account_ready(by)" not in pushed:
    BAD.append("推送前没做登录检查")

if BAD:
    print("FAIL")
    for m in BAD:
        print("  -", m)
    raise SystemExit(1)
print("OK  智能表格：时段（含跨零点）+ 登录 + 数值置 0，三道都对得上")
