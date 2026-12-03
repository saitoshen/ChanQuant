"""新排期的纯逻辑校验（不建 QApplication、不连数据库，替代自检里那几条）。

1. `DataPage._auto_jobs()`：三条日程、盘后那条挂 `chain=["tq"]` + `wait_today`；
2. `DataPage._checked_periods()`：三个勾 → 固定顺序、空勾返回空；
3. `updater.update_futures_wait_today()`：停在 T-1 时退避重试、补到今天后停手、
   预算用完要留 note（不许静默）。
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class CB:
    def __init__(self, v: bool) -> None:
        self.v = v

    def isChecked(self) -> bool:
        return self.v


def main() -> int:
    bad: list[str] = []

    # ---- 1. 日程结构 ----
    from types import SimpleNamespace

    from gui.data_page import DataPage

    fake = SimpleNamespace(
        chk_auto="A", time_auto="t1", cb_auto_range="r1",
        chk_daily="D", time_daily="t2", cb_daily_range="r2",
        chk_macro_auto="M", time_macro_auto="t3", time_macro_auto2="t4",
    )
    jobs = DataPage._auto_jobs(fake)
    keys = [j["key"] for j in jobs]
    if keys != ["aux", "daily", "macro"]:
        bad.append(f"日程键是 {keys}")
    aux = next(j for j in jobs if j["key"] == "aux")
    day = next(j for j in jobs if j["key"] == "daily")
    # 16:49 口径：15:30 只补天勤；Tushare 日线 + 衍生归 17:00
    if (aux.get("chain") or []) != ["tq"]:
        bad.append(f"15:30 链是 {aux.get('chain')}（应只有 tq）")
    if aux.get("markets"):
        bad.append(f"15:30 不该排 Tushare 市场：{aux.get('markets')}")
    if aux.get("aux"):
        bad.append("15:30 不该跑 Tushare 衍生")
    if not day.get("aux"):
        bad.append("17:00 没跑期货衍生")
    if not day.get("wait_today"):
        bad.append("17:00 没开 wait_today")
    # 17:45 口径：Tushare 只补期货，美股走东方财富
    if (day.get("markets") or []) != ["cn"]:
        bad.append(f"17:00 的市场是 {day.get('markets')}（应只有 cn）")
    if "us_em" not in (day.get("chain") or []):
        bad.append(f"17:00 的链是 {day.get('chain')}（缺 us_em）")
    if (day.get("sources") or {}).get("us") != "eastmoney":
        bad.append(f"美股源不是东财：{day.get('sources')}")

    # ---- 2. 链推进（天勤 → Tushare）----
    class FakePage:
        _auto_chain = ["tq", "cn"]
        _auto_queue: list = []
        _markets = {"cn": {}, "us": {}}
        _auto_key = "aux"
        _auto_run = True

        def __init__(self):
            self.started: list = []

        def _start_tq(self, auto=False, keep_key=False):
            self.started.append(("tq", auto, keep_key))
            return True

        def _start_edb(self, auto=False, keep_key=False):
            self.started.append(("edb", auto, keep_key))
            return True

        def _start_auto_next(self):
            self.started.append(("mk", tuple(self._auto_queue)))

    fp = FakePage()
    if DataPage._auto_advance(fp) is not True:
        bad.append("链第一步没起来")
    if fp.started != [("tq", True, True)]:
        bad.append(f"第一步起了 {fp.started}")
    if fp._auto_key != "aux":
        bad.append(f"链上把日程键改成了 {fp._auto_key}")
    if DataPage._auto_advance(fp) is not True:
        bad.append("链第二步没起来")
    if fp.started[-1] != ("mk", ("cn",)):
        bad.append(f"第二步起了 {fp.started[-1]}")
    if DataPage._auto_advance(fp) is not False:
        bad.append("链走完了还返回 True")

    # 链上的 `us_em`：只把 us 排进队列，并把源配成东方财富
    fp2 = FakePage()
    fp2._auto_chain = ["us_em"]
    fp2._auto_queue = []
    fp2._auto_src = {}
    if DataPage._auto_advance(fp2) is not True:
        bad.append("us_em 这一步没起来")
    if fp2.started[-1] != ("mk", ("us",)):
        bad.append(f"us_em 排的队是 {fp2.started[-1]}")
    if fp2._auto_src.get("us") != "eastmoney":
        bad.append(f"us_em 没把美股源配成东财：{fp2._auto_src}")

    # ---- 3. 周期勾选 ----
    def page(flags):
        return SimpleNamespace(chk_periods={
            "1d": CB(flags[0]), "1h": CB(flags[1]), "5m": CB(flags[2])})

    got = DataPage._checked_periods(page((True, True, True)))
    if got != ["1d", "1h", "5m"]:
        bad.append(f"全勾 → {got}")
    got = DataPage._checked_periods(page((False, True, True)))
    if got != ["1h", "5m"]:
        bad.append(f"只勾分钟 → {got}（顺序/过滤不对）")
    got = DataPage._checked_periods(page((True, False, False)))
    if got != ["1d"]:
        bad.append(f"只勾日线 → {got}")
    got = DataPage._checked_periods(page((False, False, False)))
    if got != []:
        bad.append(f"全不勾 → {got}（应为空，由 _start_tq 拒绝启动）")

    # ---- 3. 盘后等当日日线 ----
    from ttrade import updater as U

    today = U.date.today().isoformat()
    calls: list[tuple] = []
    lag_rounds = {"n": 0}

    class FakeRes:
        def __init__(self, last, added=0):
            self.last_date = last
            self.added = added
            self.ok = 1
            self.failed = 0
            self.errors = []
            self.notes = []
            self.cancelled = False
            self.elapsed = 0.0

    def fake_update(data_dir=None, range_key="1m", progress=None, cancel=None,
                    symbols=None, **_kw):
        calls.append((symbols,))
        if symbols:
            lag_rounds["n"] += 1
            return FakeRes(today if lag_rounds["n"] >= 2 else "2026-12-02", 3)
        return FakeRes("2026-12-02", 10)

    def fake_lag(root, day):
        # 第 1、2 次问「谁落后」都还有人落后，第 3 次全齐
        return ["RB_SHFE"] if lag_rounds["n"] < 2 else []

    old = (U.update_futures, U._lagging_symbols, U._WAIT_STEPS)
    U.update_futures = fake_update
    U._lagging_symbols = fake_lag
    U._WAIT_STEPS = (0.01,)
    try:
        res = U.update_futures_wait_today("X:/none", "1d", wait_sec=5)
    finally:
        U.update_futures, U._lagging_symbols, U._WAIT_STEPS = old
    if res.last_date != today:
        bad.append(f"重试后没到今天：{res.last_date}")
    if len(calls) < 3:
        bad.append(f"只跑了 {len(calls)} 轮（应 ≥3：首次 + 2 次重试）")
    if res.added != 16:
        bad.append(f"added 没累加：{res.added}")

    # 预算用完要留 note，不许静默
    def never_today(data_dir=None, range_key="1m", progress=None, cancel=None,
                    symbols=None, **_kw):
        return FakeRes("2026-12-02", 0)

    U.update_futures = never_today
    U._lagging_symbols = lambda root, day: ["RB_SHFE"]
    U._WAIT_STEPS = (0.01,)
    try:
        res2 = U.update_futures_wait_today("X:/none", "1d", wait_sec=0.3)
    finally:
        U.update_futures, U._lagging_symbols, U._WAIT_STEPS = old
    if not any("还没发布" in n for n in res2.notes):
        bad.append(f"预算用完没留说明：{res2.notes}")

    for b in bad:
        print("[FAIL]", b)
    print("OK" if not bad else f"{len(bad)} 处不一致")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
