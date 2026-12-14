"""回测记录：把一次回测的**产物**存下来，之后直接重放画图、不重跑。

## 要解决什么

「策略研究」页和「策略交易和组合」页的「查看回测」，现在的做法都是**当场
跑一遍** `replay.run` / `run_multi` / `run_cross`：

  - 规则策略还好（几十毫秒~1 秒）；
  - 因子策略要重算几十上百个因子（十几秒~几十秒）；
  - 截面 / 机器学习更贵（一篮子 × 全历史，几十秒到几分钟）；
  - 而且**每次打开都从现在这份数据重算**，用户连续调三次窗口、来回切两次页，
    同一段历史就被算了五遍，结果每次都一模一样。

用户 2026-12-10 的要求：「这些状态主要包括历史的开仓平仓信息，其实就是交易
记录里头的信息。这样在策略研究页和查看回测里头也不需要重复回测计算了，已经
有信号记录可以在图形上面显示，这些地方也只是需要计算最新的信号即可。」

## 怎么判「能不能直接复用」

关键是**帧指纹** `stamp`：这份记录当初是拿哪一帧行情算出来的。

    stamp = (帧尾时间戳, 行数, 首行时间戳, 品种集合, 配置指纹)

只要这一帧没变，回测结果就**必然**一模一样（回测是纯函数：同一份 df + 同一份
配置 ⇒ 同一份 trades / equity / metrics）。帧变了（多了一根新 bar、补过数、
换了区间、改了参数）才需要真跑。

🔴 为什么不按 `sid` 直接缓存「上一次的结果」：那样用户改了手数 / 因子 /
区间之后，页面上还是旧结果，看着像「改了没反应」—— 和 `StrategyConfig.clone()`
置空 sid 是同一类坑。**判据必须是「这份数据 + 这份配置」**，不是「这条策略」。

## 为什么不落盘

用户 2026-11-29 定过：「不要用 json 这种持久化设计」。回测记录同理 —— 它是
纯内存缓存，进程重启就没了，重启后第一次打开老老实实重算一遍。留一份过期的
落盘结果比没缓存更糟（数据已经补过、配置已经改过，旧结果看着还挺像真的）。

## 存哪

挂在**策略的状态表**里（`SlotState.state["bt"]`，多品种 / 截面策略在
`GroupState.state["bt"]`），和规则 / 因子 / 截面 / ML 那几类同一个容器、同一个
`_state_of()`。这样「一条策略最近一次回测长什么样」是**系统级**的一份，
研究页、组合页、以后的对账读的是同一个东西，不会各算各的。
"""

from __future__ import annotations

import os

import copy
from dataclasses import dataclass, field

import pandas as pd

from ttrade import backtest as BT

#: 一条策略最多留几份历史记录。只留最近一份就够画图，但用户常常在两个窗口 /
#: 两套参数之间来回切（「刚才那个 3 年的呢」），留几份能省掉重跑。
#: 每份记录的量级：equity + position 各 N 个 float（26 万根 5m ≈ 4MB），
#: trades 一般几百条。留 4 份大概几十 MB 上限，可以接受。
MAX_RECORDS = 4


#: 行情库文件的 mtime（秒）。**每次取都重新 stat**，不缓存：补数据是几分钟一次的
#: 动作，stat 一次的代价（微秒级）远小于「缓存一个过期的 mtime 导致回测结果永远
#: 是旧的」这个后果。
def _db_mtime() -> float:
    """`tq.duckdb` 的 mtime；拿不到返回 0（不用来判失效）。"""
    try:
        from ttrade import tqstore

        return float(os.path.getmtime(tqstore.db_path()))
    except Exception:                          # noqa: BLE001
        return 0.0


def frame_stamp(df, extra=()) -> tuple:
    """这一帧行情的指纹。

    🔴 **必须带库文件 mtime**（2026-12-10 用户：「缓存机制导致错误不断重复，
    不干净了」）。原来只有 `(行数, 首末时间)`，判据是「中间某一根被改过抓不到，
    那种情况下 df 对象会被替换、上层另有判据」—— 那个假设**不成立**：

      · `查看回测` 的 payload 每次用 `load_main()` 重新读出来，是**新对象**，
        没有哪一层能认出「内容变过」；
      · 补数修一根中间 bar，行数和首末时间**都可能不变**（改的是中间的值），
        指纹完全相同 ⇒ `Book.get()` 命中 ⇒ 直接重放**第一次那份错的结果**；
      · 更糟的是第一次本身就是错的（数据缺），它会被永久固化 —— 之后无论怎么
        修数据、怎么重新点，看到的都是那一份。

    加 mtime 之后：只要库被写过一次（补数、修值、重下），指纹就变，记录自然失效。
    代价是「补完数据第一次点会重跑一遍」，这正是我们想要的。

    仍然保留 `(行数, 首末时间)`：mtime 拿不到时（旧库 / 路径变了）还有个兜底。

    🔴 **还要带尾部内容指纹**（2026-12-11，期权因子在补数段一直 NaN 的根因）：
    补数段是从天勤实时拉进来、**只拼在内存里不写库**的（`DataStore._fetch_tail`），
    所以「补数段没挂上衍生列 ⇒ 期权因子 NaN」这个状态修好之后，
    `(行数, 首末时间, 库 mtime)` **三个都没变** ⇒ 指纹相同 ⇒ `Book.get()` 命中
    ⇒ 一直重放修复前那份 NaN 的结果，用户看到的就是「bug 没解决」。
    尾部 240 根的「收盘价和 + 非空格数」能把这种内存段的变化抓出来：
    只要补数段的 IV 列从空变成有值，非空格数就变，指纹立刻失效。
    """
    if df is None or len(df) == 0:
        return ("empty",) + tuple(extra)
    try:
        a = int(pd.Timestamp(df.index[0]).value)
        b = int(pd.Timestamp(df.index[-1]).value)
    except Exception:                          # noqa: BLE001 - 索引不是时间
        a = b = 0
    try:
        tail = df.tail(240)
        close = tail["close"] if "close" in tail.columns else None
        close_sum = float(pd.to_numeric(close, errors="coerce").sum())
        filled = int(tail.notna().to_numpy().sum())
        tail_sig = (round(close_sum, 6), filled)
    except Exception:                          # noqa: BLE001 - 缺列就退回旧指纹
        tail_sig = (0.0, 0)
    return (len(df), a, b, _db_mtime(), tail_sig) + tuple(extra)


@dataclass
class Record:
    """一次回测的产物 + 它对应哪一帧数据。

    🔴 存到哪一层决定了能省多少（2026-12-10 实测）：
    `run_backtest()` 本身只有**毫秒级**，真正贵的是它前面那两步 ——
    `run_strategy()`（规则策略，几十~几百毫秒）和因子计算 / 机器学习
    （十几秒~几分钟）。所以记录里必须带上**已算好的信号帧** `df_sig`，
    而不是只带 `res`（净值曲线）。只带 res 的话，省下的就是零。

    这就是用户说的「已经有信号记录可以在图形上面显示」：图上那根 K 线和
    那些箭头，正是 `df_sig` 里的 `signal` 列，不是 `res` 现推出来的。
    """

    stamp: tuple = ()
    label: str = ""
    kind: str = "single"          # single / multi / cross
    #: 回测出来的 `backtest.Result`（含 equity / position / trades / metrics / legs）。
    #: 直接持有引用：它是回测的产物，之后**只读不写**，没必要再拆一份。
    res: object = None
    #: 买入持有基准（只有单策略有）。绩效页那条虚线读它
    bh: object = None
    #: **含 signal 的行情**（画 K 线 + 交易标记 + 因子四格图）。这是重放的主体：
    #: 有了它，图上的一切都能原样画回来，不必再跑 `run_strategy` / 因子计算
    df: pd.DataFrame | None = None
    #: 回测用的**原始行情**（`df_raw`）。因子评估表要它算 IC；不留的话重放之后
    #: 切到「因子分析」页会算不出来。开销是一份 DataFrame 的引用，不复制
    raw: pd.DataFrame | None = None
    #: 逐品种的含 signal 行情（多品种 / 截面）。「K线与信号」页按品种切换读它
    leg_frames: dict = field(default_factory=dict)
    #: 因子 / 机器学习的产物（`fstrat.FactorOutcome`）——「因子分析」页要它。
    #: 单策略规则回测是 None
    outcome: object = None
    #: 画图上下文 `ViewCtx` 的必要快照。重放时不能直接复用调用方当场的 ctx：
    #: 用户可能已经切了品种 / 区间，而这份记录对应的是**当初那个**上下文
    ctx_info: dict = field(default_factory=dict)
    at: object = None             # 算出来的挂钟时间，只用于日志 / 显示

    def matches(self, stamp: tuple) -> bool:
        return bool(self.stamp) and tuple(self.stamp) == tuple(stamp)


class Book:
    """一条策略的回测记录本（挂在 `state["bt"]`）。

    为什么是个小类而不是裸 list：调用点要的永远是「按指纹取一份」，
    让 `Book` 自己管淘汰和去重，比每处都写一遍 `for r in recs: if ...` 干净。
    """

    def __init__(self, limit: int = MAX_RECORDS) -> None:
        self.limit = max(1, int(limit))
        self.items: list[Record] = []

    def __len__(self) -> int:
        return len(self.items)

    def get(self, stamp: tuple) -> Record | None:
        """按指纹取。取不到返回 None —— 调用方据此决定要不要真跑一遍。"""
        for r in self.items:
            if r.matches(stamp):
                return r
        return None

    def put(self, rec: Record) -> Record:
        """存一份（同指纹的旧记录被替换），并把最老的挤出去。"""
        self.items = [r for r in self.items if not r.matches(rec.stamp)]
        self.items.insert(0, rec)              # 最近用的排前面
        if len(self.items) > self.limit:
            del self.items[self.limit:]
        return rec

    def clear(self) -> None:
        self.items = []

    def best(self) -> Record | None:
        """最近一份（拿不到指纹时的兜底显示用，比如界面刚打开还没算过）。"""
        return self.items[0] if self.items else None


def make_record(res, df=None, bh=None, *, stamp=(), label="", kind="single",
                leg_frames=None, raw=None, outcome=None, ctx_info=None,
                at=None) -> Record:
    """打一份记录。`res` 为空（回测失败）时返回 None。"""
    if res is None:
        return None
    return Record(stamp=tuple(stamp or ()), label=str(label or ""), kind=str(kind),
                  res=res, bh=bh, df=df, raw=raw,
                  leg_frames=dict(leg_frames or {}), outcome=outcome,
                  ctx_info=dict(ctx_info or {}), at=at or pd.Timestamp.now())


def rebuild(rec: Record):
    """从一个记录重建出视图层要的 `(df, raw, res, bh, leg_frames)`。

    和 `ResultView.show_result()` 的入参一一对应 —— 那边只读这几个东西：
    `df` 画 K 线、`raw` 算因子评估、`res` 画绩效 / 交易表、`bh` 画基准虚线、
    `leg_frames` 供多品种切换。

    `res` 直接返回本体而不是深拷贝：视图层只读它（`_draw_*` 全部走 numpy
    数组副本），拷贝反而会让 `res.legs` 里那层嵌套的 Result 失去引用关系。
    """
    if rec is None:
        return None, None, None, None, {}
    return (rec.df, rec.raw, rec.res, rec.bh, dict(rec.leg_frames or {}))


def describe(rec: Record | None) -> str:
    """一行人话，写进日志 / 界面提示：「直接重放，不重跑」。"""
    if rec is None:
        return "没有可重放的回测记录，需要跑一遍"
    m = getattr(rec.res, "metrics", None) or {}
    n = len(getattr(rec.res, "trades", None) or [])
    when = ""
    try:
        when = pd.Timestamp(rec.at).strftime("%H:%M:%S")
    except Exception:                          # noqa: BLE001
        pass
    return (f"直接重放（{when} 算过，{n} 笔交易，"
            f"累计 {float(m.get('total_return', 0.0)) * 100:+.2f}%），不重跑回测")


def clone_result(res):
    """浅拷贝一份 `Result`，供「想在原结果上改 label 再存」这种场合用。

    `Item` 级的深拷贝很贵（trades 上千条、equity 26 万个点），这里只复制
    dataclass 这一层 —— `legs` 里的子 Result 仍是共享引用，改子 Result 的
    字段会串。真需要隔离时调用方自己 `copy.deepcopy`。
    """
    if res is None:
        return None
    return copy.copy(res)
