"""验证「帧内部缺 bar」的判据（2026-12-09 SBBox 现场）。

    python _tools/_verify_missing_bars.py

用真实库里的 1h 数据造四种帧：
① 完整 —— 不许报缺
② 抠掉最后一天（12-08）的 10:00 / 11:00（现场形态：库一段 + 补数段一段）—— 必须报
③ 抠掉更早一天（12-07）的 10:00 / 11:00 —— 同样要报（最近 3 天都查）
④ 半天市形态（当天只有上午三根，最后一根之后本来就没有）—— 不许报
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pandas as pd                                  # noqa: E402

from ttrade import tqdata                            # noqa: E402

ok, bad = [], []


def check(cond: bool, msg: str) -> None:
    (ok if cond else bad).append(msg)
    print(("  [ OK ] " if cond else "  [FAIL] ") + msg, flush=True)


def main() -> int:
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:                                # noqa: BLE001
        pass

    from ttrade.strategy_runner import PortfolioRunner

    r = PortfolioRunner.__new__(PortfolioRunner)     # 只借这一个纯函数
    df = tqdata.load_main("SA", "CZCE", "1h", adjust="qfq")
    if df is None or df.empty:
        print("没有 SA 1h 数据，跳过")
        return 0
    df = df[df.index >= "2026-11-20"]["close"].to_frame()
    last_day = df.index[-1].normalize()
    prev_day = sorted(df.index.normalize().unique())[-2]
    print(f"样本 {len(df)} 根，{df.index[0]:%m-%d} ~ {df.index[-1]:%m-%d}，"
          f"最后一天 {last_day:%m-%d}，前一天 {pd.Timestamp(prev_day):%m-%d}")

    exp = df.index[-1]                               # 模拟「此刻该到最后一根」
    miss = r._missing_today(df, exp)
    check(not miss, f"完整帧不报缺（实际 {len(miss)} 根）")

    # ② 抠掉最后一天的 10:00 / 11:00 —— 现场形态
    drop = [t for t in df.index
            if t.normalize() == last_day and t.hour in (10, 11)]
    check(bool(drop), "样本里最后一天有 10:00 / 11:00 可抠")
    if drop:
        miss2 = r._missing_today(df.drop(index=drop), exp)
        want = {f"{t:%m-%d %H:%M}" for t in drop}
        got = {f"{t:%m-%d %H:%M}" for t in miss2}
        check(got == want, f"抠掉最后一天 10:00/11:00 ⇒ 报这 2 根（实际 {sorted(got)}）")

    # ③ 抠掉前一天的两根：最近 3 天都要查
    drop3 = [t for t in df.index
             if t.normalize() == pd.Timestamp(prev_day) and t.hour in (10, 11)]
    if drop3:
        miss3 = r._missing_today(df.drop(index=drop3), exp)
        want = {f"{t:%m-%d %H:%M}" for t in drop3}
        got = {f"{t:%m-%d %H:%M}" for t in miss3}
        check(got == want, f"抠掉前一天 10:00/11:00 ⇒ 也报（实际 {sorted(got)}）")

    # ④ 半天市：当天只留上午几根，最后一根之后本来就没有 ⇒ 不许报缺
    day_bar = [t for t in df.index if t.normalize() == last_day]
    morning = [t for t in day_bar if t.hour <= 11]
    if morning:
        half = df[~((df.index.normalize() == last_day)
                    & (~df.index.isin(morning)))]
        miss4 = r._missing_today(half, morning[-1])
        check(not miss4,
              f"半天市（只到 {morning[-1]:%H:%M}）不报缺（实际 {len(miss4)} 根）")

    print(f"\n{len(ok)} OK / {len(bad)} FAIL", flush=True)
    return 0 if not bad else 1


if __name__ == "__main__":
    raise SystemExit(main())
