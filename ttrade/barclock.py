"""bar 时钟：一根 K 线到几点算走完。

这个模块只有一件事，但它是「实盘信号和回测对不上」这一类问题的共同根：

- 补库（`topup.save`）要把**没走完的最后一根**丢掉，否则半根被永久写进历史；
- 合并（`tqlive.merge_live`）要知道哪根还能被实时值覆盖；
- 算信号（`strategy_runner._refresh_signal`）要知道最后一根是活 bar 还是
  已经收盘 —— 切错了就少算一根，`signal` 和回测差一根，账户就多一手。

三处必须用**同一条口径**，各写各的一定会漂：`topup` 原来按
`index[-1] > now` 判断（天勤的时间戳是 bar 的**开始**时间，几乎永远 <= now，
于是半根从不被丢）；`_refresh_signal` 一律 `iloc[:-1]`（收盘后最后一根已经
走完了，还白切一根，日线策略永远少一天）。

## 判定规则

| 周期 | 一根的结束时刻 |
|---|---|
| 分钟级（1m~1h） | 起点 + 周期长度 |
| 2h / 4h | 起点 + 周期长度（由 1h 合成，边界对齐） |
| 日线 | 当日最后一个**不跨零点**交易时段的收盘（cu 15:00、IF 15:00） |

「跨零点的夜盘段」不能算进日线的结束时刻：它属于**下一个交易日**的行情，
把它算进来会让 11-19 那根日线一直「没走完」到第二天凌晨。
"""

from __future__ import annotations

import json
import os

import pandas as pd

from ttrade import symbols_info
from ttrade.tqfetch import PERIOD_SEC

#: 实时订阅能直接给的周期 → 秒。`PERIOD_SEC` 是下载口径（只有 5m/1h/1d），
#: 天勤的 `get_kline_serial` 还支持 15m/30m/2h/4h。
RT_SEC = {**PERIOD_SEC, "15m": 900, "30m": 1800, "2h": 7200, "4h": 14400}

# ---------------------------------------------------------------------------
# 实时段要订多少根（2026-12-02 用户）
# ---------------------------------------------------------------------------
#
# 原来实盘引擎固定订 `KLINE_LEN = 3000` 根：5m 的 3000 根是**40 多个交易日**，
# 天勤首次订阅要 0.5~2.3 秒/个，一个账户 30 多个「品种@周期」就是几十秒的
# 下载量 —— 而这一整段**根本用不上**：实盘帧是「本地库几千根 + 实时段几百根」
# 拼出来的（`merge_live`），实时段只负责把**库尾 → 此刻**这段补齐。
#
# 用户问「能不能改成补几天，比如 10 天」。这里就按**天**算：
#   每交易日根数 = ceil(该品种一天的真实交易分钟 ÷ 源周期分钟)
#   要的根数    = 每交易日根数 × 天数，夹在 [LIVE_LEN_MIN, LIVE_LEN_CAP]
#
# 下限 400 不是随手写的：`MIN_BARS=30` 是「少于这么多根不算信号」，
# `FACTOR_MIN_BARS=300` 是因子策略的硬门槛，再加上 `WARMUP_BARS` 的预热，
# 400 是「本地库完全没有这个品种时」还能算出信号的最小值。
# 日线因此落在 400 根（约 1.6 年），不是 10 根 —— 而分钟线按 10 天换算：
#   5m  → 345 分钟/天 ⇒ 69 根/天 ⇒ 690 根
#   1h  → 6 根/天      ⇒ 60 根   ⇒ 被下限抬到 400
LIVE_DAYS = 10
LIVE_DAYS_CHOICES = (3, 5, 10, 15, 20, 30)
LIVE_LEN_MIN = 400
LIVE_LEN_CAP = 10000          # 天勤 `get_kline_serial` 单次上限

_LIVE_FILE = "live.json"
_live_days_cache: int | None = None


def _live_path() -> str:
    from ttrade.paths import user_dir    # 局部导入，避免模块级循环
    return os.path.join(user_dir(), _LIVE_FILE)


def live_days() -> int:
    """用户配的「实时段补几天」。没配过 / 配置坏了都回 `LIVE_DAYS`。

    读一次缓存在进程里。坏配置**不许**变成 0（那会让 `live_len` 退到下限、
    30 天变 10 天，人还查不出原因），一律回默认值。
    """
    global _live_days_cache
    if _live_days_cache is not None:
        return _live_days_cache
    _live_days_cache = LIVE_DAYS
    try:
        with open(_live_path(), encoding="utf-8") as fh:
            v = int((json.load(fh) or {}).get("days") or 0)
        if 1 <= v <= 365:
            _live_days_cache = v
    except Exception:                        # noqa: BLE001 - 没配过就是默认
        pass
    return _live_days_cache


def set_live_days(days: int) -> bool:
    """写入「实时段补几天」。**下次启动生效** —— 已经订好的序列不会重订。"""
    global _live_days_cache
    try:
        v = int(days)
    except (TypeError, ValueError):
        return False
    if not (1 <= v <= 365):
        return False
    try:
        path = _live_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"days": v}, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except Exception:                        # noqa: BLE001
        return False
    _live_days_cache = v
    return True


def live_len(symbol: str, exchange: str, period: str,
             days: int | None = None) -> int:
    """实时段（订阅 / 补数）要订多少根。见上面 `LIVE_DAYS` 那段说明。"""
    d = live_days() if days is None else int(days)
    sec = rt_sec(period)
    if sec <= 0 or d <= 0:
        return LIVE_LEN_MIN
    mins = 0
    try:
        for a, b in symbols_info.session_ranges(symbol, exchange):
            mins += max(0, int(b) - int(a))
    except Exception:                        # noqa: BLE001 - 解析不出就用常见日盘
        mins = 0
    if mins <= 0:
        mins = 345                           # 09:00-10:15 + 10:30-11:30 + 13:30-15:00
    per_day = max(1, int(-(-mins * 60 // sec)))     # 向上取整，别用浮点
    return max(LIVE_LEN_MIN, min(LIVE_LEN_CAP, per_day * d))


def rt_sec(period: str) -> int:
    """这个周期一根多少秒（实时口径）。**认不出来返回 0**。

    🔴 表里只有**源周期**（5m / 1h / 1d）。天勤日线的键是 `1d_tq` —— 它和 `1d`
    是同一根 bar，只是数据源不同（见 `tqdata.PERIODS`）。以前这里直接
    `RT_SEC.get(period)`：`1d_tq` 查不到 ⇒ 返回 0 ⇒ `is_unfinished` 一律
    `False` ⇒ **日线策略从来不会切掉「今天这根没走完的日线」**。

    后果不是「慢一天」而是「拿半根算信号」：2026-11-20 14:09 白银那根日线还没
    收盘（当天 AG 从 10805 砸到 10026），分数被这半根从 +0.28 拉到 −0.56，
    空头信号从 0 翻回 −1，于是「图上空单已经出场、实盘还挂着 −2 手并且又去开空」。
    回测是「收盘定信号、下一根开盘成交」，实盘拿盘中价成交 —— 两边根本对不上。

    别名必须折到源周期（`tqdata.PERIODS` 是唯一的那张表，别在这里再抄一份）。
    `2d` / `1w` 是**由日线合成**的，故意不在 `PERIODS` 里：认不出来就返回 0，
    实时门禁自动挡住，不会退化成「按一天一根跑」。
    """
    p = str(period or "").strip()
    if not p:
        return 0
    hit = RT_SEC.get(p)
    if hit:
        return int(hit)
    try:
        from ttrade import tqdata          # 局部导入：barclock 被 topup/tqfetch 早期就拉起来
        src = (tqdata.PERIODS.get(p) or ("", 0))[0]
    except Exception:                      # noqa: BLE001
        src = ""
    return int(RT_SEC.get(src, 0) or 0) if src else 0


def _now(ts=None) -> pd.Timestamp:
    return pd.Timestamp(ts) if ts is not None else pd.Timestamp.now()


def _sessions(symbol: str, exchange: str):
    """交易时段 `[(开始分钟, 结束分钟), …]`，解析不出来返回空。"""
    try:
        return symbols_info.session_ranges(symbol, exchange)
    except Exception:                    # noqa: BLE001
        return []


def _hour_has_session(m: int, segs) -> bool:
    """`[m, m+60)` 这一小时里有没有交易 —— `m` 是相对基准日 0 点的分钟数。

    1h bar 按钟表整点切，起点**可以落在休市里**（上期所 13:00 那根只含
    13:30-14:00 的数据），所以判据是「这一小时与某个时段有交集」，不是
    「起点在时段内」。跨零点的夜盘（`b < a`）把结束时刻补到第二天。

    🔴 凌晨那几小时要**折到 +1440 再比一次**（2026-12-09）：夜盘 21:00→01:00
    在时段表里是 `(1260, 60)`，`m=0` 直接比 `1260 < 60` 为假，会把「00:00
    这根存在」判成不存在。
    """
    for a, b in segs:
        end = b if b > a else b + 1440
        for mm in (m, m + 1440):
            if a < mm + 60 and mm < end:
                return True
    return False


def _in_segment(m: int, segs) -> bool:
    """`m`（相对基准日 0 点的分钟数）**是否落在**某个交易时段内（左闭右开）。

    跨零点的夜盘（`b < a`）把结束时刻补到第二天；凌晨那几小时折到 +1440 再比。
    """
    for a, b in segs:
        end = b if b > a else b + 1440
        for mm in (m, m + 1440, m - 1440):
            if a <= mm < end:
                return True
    return False


def _session_pieces(segs):
    """把「交易时段」按 1h 拆成连续段，每段是一串**1h 起点的分钟数**。

    只给 2h/4h 用（见 `_big_bar_hours`）。口径必须和 `tqdata.session_runs`
    一致：**相邻时间差正好 1 小时 = 同一段**，否则（午休、15:00→21:00、隔夜）
    另起一段。`session_runs` 是拿真实时间戳算的，这里没有时间戳，只能从时段表
    推 —— 所以下面用「这一小时与时段有交集」生成 1h 候选，再按连续性分段。

    🔴 **夜盘必须跨零点接起来**（2026-12-11 AG 现场）：AG 夜盘到 02:30，
    它的 1h 是 `21 22 23 0 1 2`，`session_runs` 认为这 6 根是**连续的一段**
    （21:00→22:00→…→02:00 每跳都是 1 小时）。如果按 `0..23` 的顺序扫，
    `23 → 0` 会被当成断口，夜盘被劈成 `[21,22,23]` 和 `[0,1,2]` 两段，
    4h 就会推出 `23:00` 和 `02:00` 两根 —— 而真实数据是 `00:00` 和 `02:00`。
    所以这里从**最早的那个小时**起算、按 24 小时环形展开（用 `m+1440` 表示
    「次日同一时刻」），最后再 `% 1440` 折回去。

    返回 `[[m1, m2, …], …]`，`m` 是相对 0 点的分钟数（0~1380）。
    """
    hours = [m for m in range(0, 1440, 60) if _hour_has_session(m, segs)]
    if not hours:
        return []
    # 找断口：某个小时在，它后一个小时不在 ⇒ 下一段从这里起
    present = set(hours)
    starts = [h for h in hours if ((h - 60) % 1440) not in present]
    if not starts:
        # 全天连续（几乎不可能），当作一段
        return [sorted(hours)]
    pieces: list[list[int]] = []
    for st in starts:
        cur: list[int] = []
        # 从起点沿环走，直到下一个小时不在或回到起点
        for k in range(len(hours)):
            m = (st + k * 60) % 1440
            if m not in present:
                break
            cur.append(m)
        if cur and cur not in pieces:
            pieces.append(cur)
    return pieces


def _big_bar_hours(n: int, segs) -> set:
    """2h / 4h 这些**计数合成**周期，一天里真实会产生哪些 bar 起点（分钟数）。

    🔴 为什么不能沿用「这一小时与时段有交集」（2026-12-11 现场）：
    MA 4h 的 1h 源是 `09:00 10:00 11:00 13:00 14:00 21:00 22:00`，
    `session` 档按「连续段」切，合成出来的 4h 时刻是 **11:00 / 14:00 / 22:00**。
    而 `_hour_has_session(10:00)` 为真（10:00-11:00 和 10:30-11:30 有交集），
    于是 `_missing_today()` 把 `10:00` 当「该有却没有」⇒ 界面挂
    「最近一个交易日缺 8 根（12-11 10:00、12-11 14:00…）」，实际上一天都没缺。

    **10:00 永远不会是 4h bar 的时刻**：它是第一段的中间根，时间戳取的是段尾。

    规则：每个「连续 1h 段」按 n 根一组，**每组的最后一根**才是目标周期的时刻；
    不足 n 根的尾巴也单独成一根（`merge_bars` 就是这么留的）。
    """
    out: set = set()
    if n <= 1:
        return out
    for piece in _session_pieces(segs):
        for i in range(0, len(piece), n):
            group = piece[i:i + n]
            if group:
                out.add(group[-1] % 1440)
    return out


def has_session(t, symbol: str, exchange: str, period: str | None = None) -> bool:
    """`t` 这根 bar 该不该存在（按这个品种的时段表）。

    🔴 **必须按周期分开判**（2026-12-11 用户：「10点15到10点25本来就是商品停市
    时间，这个在品种信息表里面有」）：

      · **1h** ⇒ 判「这一小时与时段**有交集**」。
        上期所 13:00 那根 1h 只含 13:30-14:00 的数据，起点落在休市里也必须算存在。

      · **2h / 4h（计数合成）** ⇒ 判「**是不是某个合成组的最后一根**」。
        它们由 1h 按 `merge_bars(mode="session")` 合成，时间戳取每组最后一根：
        MA 4h 只有 `11:00 / 14:00 / 22:00`，**不是** `10:00 / 14:00 / 22:00`。
        沿用「有交集」会把 `10:00` 判成缺失（12-11 现场：「缺 8 根」，其实一根不缺）。

      · **自然切分的分钟周期**（5m / 15m / 30m）⇒ 判「**起点落在时段内**」。
        纸浆 09:00-10:15、10:30-11:30，5m 的 10:20 / 10:25 两根**根本不存在**；
        用「有交集」判会把它们当成「缺了 3 根」（现场 12-11 10:15/10:20/10:25），
        于是冷启动那条策略永远卡在「先补历史再算信号」，一颗信号都不出。

    `period=None` 时按老口径（有交集）—— 兼容只在 1h 语境下调用它的老代码。
    """
    try:
        ts = pd.Timestamp(t)
    except (TypeError, ValueError):
        return False
    segs = _sessions(symbol, exchange)
    m = ts.hour * 60 + ts.minute
    if period is not None:
        sec = rt_sec(period)
        # 2h / 4h：按合成组的最后一根判（见 `_big_bar_hours`）
        if sec in (7200, 14400):
            return m in _big_bar_hours(sec // 3600, segs)
        if sec >= 3600:                    # 1h（以及将来可能的其它整点周期）
            return _hour_has_session(m, segs)
        return _in_segment(m, segs)        # 分钟周期
    return _hour_has_session(m, segs)


def _is_clock_aligned(period: str) -> bool:
    """这个周期是不是按「钟表整点」切的（1h 及以上）。

    分钟周期从 09:00 起算、按 5/15/30 分钟自然切，每根 bar 的区间都在
    `[t, t+周期)` 之内，起点不在时段里就说明这根不存在。
    1h 及以上的起点可能落在休市里而内容仍跨到开盘后（13:00 那根）。
    """
    sec = rt_sec(period)
    return sec >= 3600 or sec <= 0


def night_dead(t) -> bool:
    """凌晨那根所在的夜盘，**前一晚**到底开不开市。

    🔴 2026-12-09：判断「某个时刻该不该有 bar」时，最常见的错就是拿「周五凌晨
    有 00:00」去要求周一也有。锡的实测：12-05 周六 00:00 有（周五晚上有夜盘），
    12-07 周一 00:00 没有（周日晚上不开市），12-08 周二才又有。
    不判法定节假日 —— 那几天交易所本来就不推行情。
    """
    try:
        ts = pd.Timestamp(t)
    except (TypeError, ValueError):
        return True
    if ts.hour >= 6:
        return False
    return (ts - pd.Timedelta(days=1)).weekday() >= 5


def expected_last_bar(symbol: str, exchange: str, period: str, ts=None):
    """按交易时段算「此刻本该已经走完的最后一根 bar」的**起点**时间。

    为什么需要它：`hole_days` 只看帧**内部**有没有断口。帧**尾部**整体落后 ——
    本地库几天没更新、实时序列又还没回补完 —— 是查不出来的：合并后的最后一根
    和实时段的最后一根是同一根，索引看着完全连续。2026-11-19 的现场就是这样：
    cu 的 5m 库停在 11-17 14:50，天勤序列刚从 11-17 往回补（3001 根里只有 1 根
    比库新），合并出 220900 根、末根 11-17 14:55，在一份**两天前**的数据上算出
    signal=-1 给账户挂了 -1 手；而回测（库补齐后）末信号是 0。

    返回 `None` 表示「这条规则不适用」：日线及以上（一根就跨一天，按分钟判没
    意义）或交易时段解析不出来。调用方拿到 `None` 就不判 —— 宁可不判，不要误判。

    🔴 **只在交易日上摆时间**（2026-11-29 修）。以前这里拿「今天」和「昨天」
    两个自然日去套交易时段，周末就会算出根本不存在的时刻：周日上午 10:39 得到
    「11-29 09:30 该到那根」，而帧尾停在 11-27 22:55（周五夜盘）——
    `_signal_frame` 末尾那道闸据此判「本地库没补上」⇒ 整帧降级 ⇒
    `target` 一次都不写 ⇒ 界面「理论」列永远是 +0，账户里周五开的仓却还在
    （用户报的「NR 三条理论仓位全是 0」，日线策略不受影响，因为周期 ≥ 4 小时
    直接返回 `None`）。工作日 09:00 之前也是同一个病。

    现在从今天开始往前找**最近一个工作日**：周末（和长假空档）不可能有 bar，
    直接跳过，所以「最近的尾巴」永远是上一个真实交易日的最后一根。
    不判法定节假日 —— 那几天交易所本来就不推行情，挡不挡结果一样，硬判反而要
    接一份交易日历。

    🔴 时段表是**按品种**给的，不是按交易所：`NR` / `LU` 收 23:00，`CU` / `AL`
    才收 01:00。表错一格，这里就会「多算一根」，把正常的帧判成落后 —— 同一个
    周日故障的另一半原因就在 `symbols_info._NIGHT01` 里（已修正）。

    `ts` 可注入，便于自测；缺省取当前时刻。
    """
    sec = rt_sec(period)
    if sec <= 0 or sec >= 4 * 3600:      # 日线 / 2h 以上：不按分钟判
        return None
    segs = _sessions(symbol, exchange)
    if not segs:
        return None                      # 非期货 / 没配时段 ⇒ 不限制
    now = _now(ts)
    step = pd.Timedelta(seconds=sec)
    midnight = now.normalize()
    # 往前最多找 11 个自然日：够跨过「周末 + 春节/国庆长假」，又不会无限退
    for off in range(0, 11):
        base = midnight - pd.Timedelta(days=off)
        if base.weekday() >= 5:
            continue                     # 周六 / 周日：交易所不开市，这一天没有 bar
        # 🔴 1 小时线按**钟表整点**切，不从时段起点递推（2026-12-09）。
        #
        # 上期所下午 13:30 开盘，下面那段「从 start 起每 step 一根」会算出
        # 13:30 / 14:30；而天勤和本地库存的是 13:00 / 14:00（每根只含该小时里
        # 那半小时，13:00 那根跨了午休）。两个口径差整半小时 ⇒ 帧尾闸拿 13:00
        # 的帧去比 13:30 的 exp，判「落后一根」⇒ 1h 策略每天 13:30~14:00、
        # 14:30~15:00 这两段被冻住不算信号。
        #
        # 1h 的合法起点 = 「这一小时里确实有交易」的每个整点。
        if sec == 3600:
            best = None
            h = 0
            while h < 48:                # 走到次日凌晨，覆盖跨零点的夜盘
                start = base + pd.Timedelta(minutes=h * 60)
                if start + step > now:
                    break                # 这根还没走完
                if _hour_has_session(h * 60, segs):
                    best = start
                h += 1
            if best is not None:
                return best
            continue
        best = None
        for a, b in segs:
            # 跨零点的夜盘（21:00→02:30）结束时刻补到第二天
            end_min = b if b > a else b + 1440
            start = base + pd.Timedelta(minutes=a)
            end = base + pd.Timedelta(minutes=end_min)
            if now < start:
                continue                 # 这一段还没开
            # 段内**已经走完**的根数：现在落在段中时，正在走的那根不算
            n = int((min(now, end) - start) / step)
            if n <= 0:
                continue
            last = start + (n - 1) * step
            if best is None or last > best:
                best = last
        if best is not None:
            return best                  # 最近这个交易日已经走完过根，再往前不必看
    return None


def day_close(symbol: str, exchange: str, day) -> pd.Timestamp:
    """某个交易日的**收盘时刻**（日线那根的结束）。

    只取**日盘**时段（开始分钟 < 18:00）：夜盘 21:00→02:30 属于下一个交易日，
    算进今天会让今天的日线一直「没走完」到明天凌晨，日线策略就永远用不上今天。

    🔴 这里原来写的是「不跨零点的时段」（`b > a`），漏掉了**收在 23:00 的夜盘**
    （DCE / CZCE / GFEX：21:00→23:00 不跨零点）—— 于是棕榈油那根日线要等到
    23:00 才算走完：15:00 收盘不切、21:00 夜盘开盘还在用昨天的信号、等切过来
    已经 23:00 收盘了，委托只能压到第二天上午。**等于日线策略永远晚一天进场**，
    而回测是「收盘定信号、下一根开盘成交」。判据统一成「夜盘一律归次日」，
    与 `trading_days()` 的分组口径一致。
    """
    d = pd.Timestamp(day).normalize()
    segs = _sessions(symbol, exchange)
    # 1080 分钟 = 18:00：晚于它的时段一律算夜盘（归下一个交易日）
    ends = [b for a, b in segs if b > a and a < 1080]
    if not ends:
        return d + pd.Timedelta(days=1)
    return d + pd.Timedelta(minutes=max(ends))


def is_unfinished(start, symbol: str, exchange: str, period: str, ts=None) -> bool:
    """`start` 开头的那根 bar，此刻是不是**还在走**（OHLC 还会变）。

    这是「半根 bar」的唯一判据。半根写进历史后不会被任何一次增量更新修好
    （增量只追加更晚的），只能靠全量重下 —— 所以入口必须挡住。

    判不出来时返回 `False`（「不知道」不能当成「没走完」，那会把正常数据一直
    丢掉）。
    """
    sec = rt_sec(period)
    if sec <= 0:
        return False
    now = _now(ts)
    try:
        s = pd.Timestamp(start)
    except (TypeError, ValueError):
        return False
    if sec >= 86400:                     # 日线：收盘时刻由交易时段决定
        return now < day_close(symbol, exchange, s)
    return now < s + pd.Timedelta(seconds=sec)


def drop_unfinished(df: pd.DataFrame, symbol: str, exchange: str, period: str,
                    ts=None) -> pd.DataFrame:
    """丢掉尾部（可能连续多根）还没走完的 bar。

    只从**尾部**丢：中间那些「时间戳有、但内容可疑」的 bar 不动 —— 那是数据
    本身的另一类问题，拿时间判不了，硬丢会造出新的断口。
    """
    if df is None or len(df) == 0:
        return df
    n = len(df)
    cut = n
    while cut > 0 and is_unfinished(df.index[cut - 1], symbol, exchange, period, ts):
        cut -= 1
    return df.iloc[:cut] if cut < n else df


def tail_is_live(last, symbol: str, exchange: str, period: str, ts=None) -> bool:
    """序列最后那根是不是活 bar。`_refresh_signal` 用它决定要不要 `iloc[:-1]`。"""
    return is_unfinished(last, symbol, exchange, period, ts)
