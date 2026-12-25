"""多策略自动交易引擎。

一个 `TqApi` 管一组策略：每个策略订阅自己的主连 K 线，新 bar 一到就用**刚收盘
的那根**重算信号，目标净仓变了就按新 bar 的开盘价下单。和 `gui/app.py` 里那个
「单策略 + 手动绿灯」是两套东西 —— 那边是研究用，这边是组合运行。

## 成交时点：T 根收盘出信号，T+1 根开盘进场

回测引擎里是 `target = np.roll(sig, 1)`，即第 T 根收盘的信号在第 T+1 根开盘
成交。实时这边必须同口径，否则「回测赚钱、实盘亏钱」永远说不清是谁的问题。

天勤的 K 线序列最后一根是**正在走的活 bar**，它的 `datetime` 在新 bar 出现时
就变了，但 OHLC 要到收盘才定。拿它算信号有两个毛病：

- 开盘那一瞬 `close == open`，突破 / 偏离类条件会在开盘就成立、收盘又消失，
  实盘比回测早一根进场，进的还是「开盘时的假信号」；
- ATR 这类用 `high - low` 的量在开盘等于 0，止损线被算得极窄。

所以 `_refresh_signal` 只喂**已收盘**的 bar（`df.iloc[:-1]`）：此刻正是新 bar
刚开盘，用上一根收盘的信号在这一刻下单，就是回测里的 T+1 开盘成交。

## 为什么按账户分组，而不是一个 Runner 管所有

天勤的 `TqApi` 在构造时绑定账户，一个 api 只能对应一个资金账号；同一账号再开
第二个连接还会把第一个踢下线。所以「每个策略绑不同账户」只能靠**多个 Runner**，
每个 Runner 一个 api。`PortfolioRunner` 就是「一个账户 + 一组策略」。

## 为什么不用 TargetPosTask

`TargetPosTask` 适合「按目标净仓调仓」，反手时自己拆平/开、自己处理平今平仓，
但它按固定节奏重报，遇到流动性差的合约经常挂一整天，而且不给上层「等几秒、
追几次」的把手。这里改成自己 `insert_order` + 追单状态机，代价是要自己判断
平今/平仓 —— 逻辑见 `_offset_for()`。

## 追单为什么要有 cancelling 这一态

撤单和重报之间必须等旧委托真的死掉。直接「撤完立刻重报」会在旧单还有效的窗口里
重复成交，一次信号变两倍仓位。所以状态机是 `live → cancelling → 重报`。

## 🔴 状态从哪来：只依赖「加载的数据」

用户 2026-12-11 定的架构原则：**引擎只依赖加载的数据，不碰任何写入磁盘的中间
数据**。运行时状态一律**从帧现算**（signal 变化、`_day_td`）或放**本进程内存**
（`real_legs` / `theo_*` / `based_target`）；不新增落盘中间态去「记住」运行时结论
（那样会与重算分叉，重启/回补后无法判断哪份是真理）。要「重启后还在」的 ⇒ 重算。

允许依赖的「加载项」白名单：
1. 行情 / 回测数据（duckdb、`data_futures*`、历史帧）
2. **机器学习模型 `.pkl`**（`ml_artifact` / `cross_ml`，离线训练的产物＝模型输入，
   见 `ml_artifact.py` 顶部「这个 `.pkl` 算不算落盘中间态」）
3. 用户配置（策略参数、`feed.json`、`ctp.json`）

**事实记录（`orderbook` / `positionbook`）是另一条通道，只写不读入决策**：
用户 2026-12-11：「这个可以记录，用于复盘对账、查找实盘发单的 bug，但是不能作为
实盘引擎实时交易的决策依据。」理由：它**不可重现**（可能发错单、可能延迟），
一旦喂给策略的决策/显示/标记，就和「理论上应该怎样」混成一锅，再也分不清是谁的问题。
- 允许：写盘留证；**离线复盘 / 对账 / 排查发单 bug**；委托列表显示「这笔是谁发的」；
  撤掉本程序上次遗留的挂单（执行层保护，不改目标仓）。
- 禁止：参与 signal / target / 手数 / 策略列表颜色 / 理论持仓盈亏 / 理论建仓价。
- `real_legs`（本进程理论成交流水）只服务「当日盈亏」与日志，**不再参与颜色**
  （2026-12-11 已删掉那层覆盖：拒单/延迟/追单会改颜色，颜色就不能用来判断策略）。

反例（已删，别再走）：`orderbook.mark_trade` / `last_trade_of` / `_bt_last_trade_kind`
那种「把今天开平标记记到盘上」的写法。
"""

from __future__ import annotations

import copy
import math
import os
import queue
import threading
import time
from dataclasses import dataclass, field

import pandas as pd
import numpy as np

from ttrade import cross_live
from ttrade import cross_ml
from ttrade import factor_strategy as fstrat
from ttrade import ml_artifact, live_profile, roll_cache, live_compute
from ttrade import replay
from ttrade import (barclock, daylimit, hubreg, live_data, orderbook,
                    positionbook, topup, tqdata, tqstore)
from ttrade import strategy_filter as sfilter
from ttrade import strategy_store as SStore
from ttrade import specs, symbols_info
from ttrade import uitrace
from ttrade.market_feed import MarketFeed
from ttrade.backtest import size_lots_intrabar, size_plan
from ttrade.strategies import STRATEGIES, next_levels, run_strategy
from ttrade.tqfetch import PERIOD_SEC
from ttrade.tqlive import (BACKEND_LABELS, AccountSpec, bars_from_serial,
                           merge_live)
from ttrade.tqsdk_symbols import is_stock, trade_symbol

#: 实时段（订阅 / 补数）订多少根 —— 按**天**算，见 `barclock.live_len()`。
#: 这个常量以前是 3000 根（5m 就是 40 多个交易日），现在由 `live_len` 换算。
MIN_BARS = 30             # 少于这么多根不算信号
# 因子策略要多得多的历史：窗口 252 加上 z 分数，少于这个数算出来的分数全是 NaN
FACTOR_MIN_BARS = 300

# 多品种策略在引擎里被拆成「一个品种一个槽位」，槽位 id 用 `父 id#品种键`。
# 界面上仍然是一条策略一行 —— 用户管的是「这条策略」，不是 19 个各自为政的
# 槽位；拆开只是为了每个品种有自己的订阅、自己的仓位账本、自己的手数。
GROUP_SEP = "#"


def require_live_account(spec: AccountSpec) -> None:
    """启动前的账户体检：**在最前面**（补数据、连柜台之前）把配错的挡掉。

    `_ensure_aux()` 会先补期货日线和展期/期权快照（几分钟），用户等完才看到一句
    「缺少天勤账户或密码」，既不知道错在哪，也不知道该改什么。所以缺参数、柜台
    不支持这类**一眼就能判的**问题都挪到这里。

    三种后端都能跑：

    - `tq`：天勤 TqApi，历史 + 实时 + 下单全走天勤；
    - `ctp` / `rohon`：历史走本地天勤数据（柜台没有历史行情），实时行情和下单
      走柜台（见 `ttrade/broker_api.py`）。

    唯一跑不了的是「柜台 + A 股」：CTP / 融航 只做期货，没有股票代码可报。
    """
    be = getattr(spec, "backend", "tq")
    who = str(getattr(spec, "name", "") or "")
    if not str(getattr(spec, "user", "") or "") or not str(getattr(spec, "password", "") or ""):
        label = "天勤账户" if be == "tq" else "柜台账号"
        raise ValueError(f"账户「{who}」缺少{label}或密码")
    if be == "tq":
        return
    if getattr(spec, "is_stock", False):
        label = BACKEND_LABELS.get(be, str(be))
        raise ValueError(
            f"账户「{who}」是{label}账户。{label}只做期货，没有 A 股可报 —— "
            "股票策略请用天勤账户跑。"
        )


# 「没有训练产物」这件事多久之内不再重试 / 不再刷日志。产物是用户手动训的，
# 训完之后要么重启、要么下一次重试就会加载上 —— 每次 tick 都去试一遍 + 刷一行
# 日志，日志会被冲爆。
ML_PRED_RETRY = 60.0

# 实时订阅能直接用的周期。`PERIOD_SEC` 是下载链路的口径，只有 5m/1h/1d；
# 天勤的 `get_kline_serial` 本身支持 15m / 30m / 2h / 4h，实时段不用像本地历史
# 那样由 5m/1h 合并出来。
RT_SEC = barclock.RT_SEC          # 与 `barclock` 共用一份，免得两处漂

# 分平今 / 平昨的交易所：上期所、能源中心。其余（大商所 / 郑商所 / 中金所）
# 一律用 CLOSE，给它们发 CLOSETODAY 会被交易所整单打回。
SPLIT_OFFSET_EX = ("SHFE", "INE")

# 被交易所打回之后的冷却。`tick()` 跟着行情推送跑，一秒能来十几次；没有冷却
# 的话，一笔注定失败的委托一秒能重报十几遍 —— 日志刷屏，主线程直接卡死。
REJECT_COOL = 5.0
MAX_REJECTS = 3

# 非交易时段挂起时写在策略行上的那句话。判据见 `_open_now()`。
# 非交易时段的那句话。**只暂停下单，信号与理论仓位照算** —— 用户 2026-11-17：
# 「不能不显示，只是停止信号与下单，不是停止显示信号和理论持仓数量」
CLOSED_NOTE = "非交易时段：暂停下单（理论仓位照算）"
#: 没接账户时的占位说明。和 `CLOSED_NOTE` 分开：一个是「现在不能下单」，一个是
#: 「没有账户可下单」—— 前者等开盘会自己消失，后者要人去接账户
NO_ACCOUNT_NOTE = "未接账户：只算信号、不下单"
#: 没接账户时台账 / 委托账本用的键。**只此一处**：和界面那个
#: `gui.portfolio_page.NO_ACCOUNT_KEY` 不是一个东西（那边带括号，是分组名）
BOOK_NO_ACCOUNT = "未接账户"

#: 补衍生数据（展期 / 期权）的全局闸。DuckDB 单写者，几个 runner 一起补会互卡
_AUX_LOCK = threading.Lock()

#: 一次 `tick()` 里真正重算信号的**时间预算**（秒）。重启 / 换源之后所有槽位
#: 都在等第一根 bar，一次性算完实测要 15 秒以上，工作线程被占住 —— 界面上的
#: 表格和曲线整段时间不动，就是用户说的「卡住」。
#:
#: 🔴 2026-11-27 从「每轮 2 条」改成时间预算：条数配额对慢策略完全失效 ——
#: 截面算权重一次 2.4 秒、sbbox 逐腿回放一次几秒，「2 条」可能就是 8 秒；
#: 反过来一堆秒回的快策略每轮只放行 2 条，又白白排队。时间预算让快策略一轮
#: 多跑几条，慢策略跑一条就停，每轮占住界面的时间才是可控的。
#: 注意它**切不断单条**：一条自己就要 5 秒，这一轮还是 5 秒；这类慢策略靠
#: 下面的 `SLOW_SIGNAL_SEC` 埋点暴露出来，别指望调度把它变快。
SIG_BUDGET_SEC = 0.5
#: 条数硬上限，防时间预算在「每条都秒回」时一轮扫完上百条、快照又整表重画。
#: 只在上限先到时才截断；正常情况下由 `SIG_BUDGET_SEC` 说了算。
SIG_BUDGET_MAX = 32
#: 截面算权重不受 `SIG_BUDGET_SEC` 管（它跑在逐槽位循环之前），现场十几条
#: 截面一次 tick 全算，单条最长 9.68 秒 ⇒ 一轮卡住几分钟，LC/T/PK 的 10:40
#: bar 到 10:48 才发出去（2026-11-30）。这里给它单独一道时间预算 + 轮转：
#: 新 bar 的先算，同样新的按上次处理时间轮，算过预算就留给下一 tick。
CROSS_BUDGET_SEC = 0.5
#: 一轮最多几条补库尝试。`topup.save()` 每次都开 DuckDB 连接，几十个失败的
#: 槽位每 2 秒重试一次会把 worker 线程钉在 IO 上（同样的调度饿死）。
TOPUP_PER_TICK = 6
#: 日线截面腿的订阅/维护轮询间隔。日线只在调仓日换一次 bar，中间几十次 tick
#: 重订行情、刷衍生数据纯属浪费（2026-11-30 用户明确要求）。30 秒足够让
#: 新 bar 被发现，又不会把 worker 线程耗在 IO 上
DAILY_CROSS_POLL_SEC = 30.0
#: 单条重算超过这个秒数就在 live.log 打一行 `SIG`。阈值别设太低 —— 114 条
#: 策略每轮都打就成刷屏了，只记录真正拖慢首屏的那几条。
SLOW_SIGNAL_SEC = 1.0

# 「一键对齐」两次点击之间至少隔这么久。连点两下不该下发两轮。
ALIGN_GAP = 5.0

# 对齐单最多挂多久。超时就撤掉、清空在途列表，让策略恢复调仓 ——
# 否则一个挂在盘口外的限价单能让整个账户永远停在「对齐执行中」。
ALIGN_TIMEOUT = 30.0

# 报单发出去之后，柜台多久没给**任何**委托回报就该说话了。
#
# CTP 的 `OnRtnOrder` 是毫秒级回的，8 秒没有就是异常。为什么要单独一条：
# 账本里那行委托是**下单瞬间按「乐观」写的**（`status="ALIVE"` 是我们填的，
# 不是柜台说的），8 秒没被回报覆盖，就说明柜台根本没有这笔单 —— 而界面上
# 它长得跟「挂着等成交」一模一样。2026-11-23 融航就是：四笔 TL2612 发出去、
# 每笔挂满 30 秒「ALIVE」被撤，委托框里一笔都没有，用户只能问「到底发了没」。
#
# 🔴 这个值**必须比 `ALIGN_TIMEOUT` 小**，否则「柜台没回报」的判词还没写出来，
# 对齐那边已经先撤单并打印「ALIVE」了（30 秒撞 30 秒，实测永远看不到真相）。
ORD_ACK_SEC = 8.0

# 撤单请求发出去之后，多久算「一直没确认」—— `_chase` 的 `cancelling` 相靠它出圈。
#
# 🔴 2026-11-30 的现场：四笔委托翻成 `cancelling` 之后**永远出不来**。撤单失败
# （柜台回「找不到委托 5021…：柜台没有这笔单的任何回包」）也照样翻相，而
# `cancelling` 唯一的出口是等到 `status == "DEAD"` —— 这笔单柜台根本没有，
# `DEAD` 永远不会来。于是 `st.pending` 永久非空 ⇒ `align()` 里那条「这个合约上
# 还有策略自己的委托在途」把这几个合约一直判成 busy（fu/ni/sn/sp 卡了 30 分钟，
# 期间点了五次对齐，一笔都没发出去），`_rebalance` 也跟着全体让路。
#
# 两处补救：
#   ① 柜台**从没回过**这笔单（查不到 / `optimistic` 还挂着）⇒ 到点直接判幽灵单
#      摘掉，写清原因，别再让它挡住对齐；
#   ② 柜台**确实有**这笔单、只是撤单确认慢 ⇒ 隔一会儿重撤一次，别干等。
#
# 为什么不干脆一直等：等下去什么都不会变 —— 幽灵单没有「下一轮会好」的可能，
# 而每多挂一秒，用户就多一次「点了按钮没反应」的机会。
CANCEL_GHOST_SEC = 30.0     # 撤单后多久还查不到这笔单 ⇒ 判幽灵单
CANCEL_RETRY_SEC = 10.0     # 重撤的最小间隔（撤单也占每所 500 次的额度）
CANCEL_MAX_TRIES = 3        # 同一笔单最多撤几次，之后只留痕、不再打扰柜台

# 补历史没成功（刚订阅、序列还没填充）时隔多久再试。`tick()` 跟着行情推送跑，
# 一秒十几次；每次都把 3000 行转一遍 DataFrame 纯属白烧。
TOP_RETRY = 2.0

# 「只用历史兜底」算出来的当日已落袋底数，多久自己重算一次。
#
# 🔴 这种底数缺当天那根（`real_base_td == ""`）：当时手上那份数据只到上一个已
# 收盘交易日，「今天有没有平仓」根本看不见，所以那一轮的数字只是暂定值。
# 之后要等两件事之一发生才知道准数：①订阅回填、实时帧长到当天（`live_ok` 一变真
# 就重算）；②后台补数把当天那根补进库（**没有任何事件会通知我们**）。第②种
# 只能靠时间戳轮询，否则「补完了界面还是 0」会挂一整天。
# 60 秒：一条策略重跑一遍回测在秒级，27 条策略也不会顶住主循环。
BASE_RECHECK = 60.0

# 仓位比对多久重算一次。比对要把所有策略的理论净仓和整个账户的持仓对一遍，
# 账户里合约一多就是几百次属性读取；而快照是 0.4 秒推一次的 —— 每推一次都
# 重算，等于为了一个「秒级才变一次」的数字空转。5 秒一次够看，也够用户点
# 对齐时拿到的新鲜度（`align()` 会强制重算，见 `mismatch(fresh=True)`）。
MISMATCH_GAP = 5.0

# 持仓 / 委托引用多久重挂一次。见 `PortfolioRunner._reanchor()`：账户接口承诺
# 返回「活引用」，实盘里真的断过一次，而断了不报错。
POS_ANCHOR_SEC = 2.0

# 同一合约上刚发过单（或别的策略还有单在途）时，要让后来的策略等多久才许动仓。
#
# 🔴 2026-12-16 eb2701 现场（`eb·多因子·1h` 与 `1h 2` 同一秒翻空）：
#   两条策略的 `_legs()` 都读到同一份**旧的**账户多头 21 手，于是都发
#   `SELL CLOSE 21 + OPEN x`；第一条的 CLOSE 21 成交后，第二条的 CLOSE 21
#   被柜台打回 `[30] 平仓量超过持仓量`，只剩 OPEN 10 成交 —— 这条策略该开的
#   31 手实际只开了 10 手（F 方案下发单即落定基线，被拒的那 21 手不会再补）。
#   根因不是 delta 算错，是「账户反向仓」在同一瞬间被两个策略各平了一次。
#   处置：同合约的调仓串行化 —— 别的策略在这合约上还有在途单，或刚发过单且
#   持仓快照还没变化时，后来者让路（下一 tick 再算一遍，那时快照已更新）。
#   5 秒只是兜底：正常持仓快照更新（柜台每秒一个查询、报单后还会让一拍）就释放。
SYM_SETTLE_SEC = 5.0

# 同一条不一致连续存在多久才往 `live.log` 写一行 `[MM]`。界面每 5 秒算一次，
# 写进去的必须是「查了三分钟还没动」的那种，否则日志全是噪音。
MM_LOG_SEC = 120.0

# 账户挂着、可持仓一直没读回来，多久抱怨一次 `[POS]`。见 `_pos_note()`：
# 这时候界面所有「一致」都是假的，必须把柜台的原始情况写进日志才查得动。
POS_LOG_SEC = 30.0


def default_margin_rate(symbol: str) -> float:
    """品种的默认保证金率。杠杆 = 1 / 保证金率。

    只在「数据管理 → 品种信息」里那一格是空/0 时兜底 —— 正常路径一律读表
    （见 `_terms`）。**同一个实现放在 `specs.margin_rate`**，回测也用它，
    两边兜底率必须一样，否则表里漏填一个数就又是两套手数。
    """
    return specs.margin_rate(symbol)


def drop_entry(st) -> None:
    """把「这一笔仓」整个清空。自检里的精简桩没有 `entry` 对象 —— 兼容一下。"""
    fn = getattr(st, "drop_entry", None)
    if callable(fn):
        fn()
        return
    for key, val in (("theo_px", 0.0), ("theo_day", ""), ("theo_sig", 0),
                     ("theo_src", ""), ("theo_sym", ""), ("theo_lots", 0),
                     ("theo_lots_sig", 0), ("theo_lots_src", "")):
        setattr(st, key, val)


def bt_cfg(cfg):
    """实盘策略配置 → **回测那一份** `BacktestConfig`（手数的唯一入口）。

    `replay.make_bt()` 已经把这八件事映射好了：`sizing` / `capital`（←本金×比例）
    / `risk_amount` / `stop_mult` / `stop_atr_n` / `volume` / 本金 / 合约乘数与
    保证金率（读「品种信息」表，和 `_terms` 同一张）。实盘再自己写一遍就是第二
    个口径 —— 2026-11-19 那次「回测 4 手、实盘 1 手」就是这么来的。

    `market` 用 `replay.market_of()` 而不是 `cfg.market`：前者只看 `exchange`
    （空则看品种池），自检里拿 `SimpleNamespace` 造配置时也能判对；后者是
    `StrategyConfig` 上的属性，替身对象没有。

    每次现造，不缓存：`make_bt` 只是一串字典取值 + 一次 `symbols_info.info`
    （覆盖表进程内已缓存），比 `_terms` 原来那次查询不多什么。
    """
    return replay.make_bt(replay.market_of(cfg),
                          replay.resolve_allow_short(cfg), cfg)


def atr(df: pd.DataFrame, n: int = 14) -> float:
    """真实波幅均值（最后一根）。给「按止损金额定仓」反推手数用。

    和 `sbbox_mini` 里的算法一致：`max(h-l, |h-c[-1]|, |l-c[-1]|)` 的 N 根均值。
    """
    n = max(1, int(n or 14))
    if df is None or len(df) < 2:
        return 0.0
    h, l, c = df["high"], df["low"], df["close"]
    prev = c.shift(1)
    tr = pd.concat([h - l, (h - prev).abs(), (l - prev).abs()], axis=1).max(axis=1)
    v = tr.rolling(n, min_periods=n).mean()
    val = float(v.iloc[-1]) if len(v) else 0.0
    return val if math.isfinite(val) and val > 0 else 0.0


# ------------------------------------------------------------------ 状态

#: 理论建仓价的四个来源，值越大越可信（见 `SlotState.theo_src`）。
#: `order` —— 策略实际下发的限价（对手价，已含滑点）；
#: `ib`    —— K 线内触发价（`ib_entry_long/short`）；
#: `sig`   —— 没有委托可查时按信号序列倒推的「下一根开盘 + 成本」；
#: `bt`    —— 截面腿冷启动：回测最后一笔仍持仓那一笔的建仓价 / 建仓日。
#:           和 `sig` 同档（都是「推断值」），但同向不许被 `sig` 覆盖 ——
#:           截面腿每拍都会跑一次 `_sync_theo_entry`，档位一样高才能挡住它把
#:           建仓价刷成「此刻的现价」。真发出委托照样升到 `order`。
THEO_SIG, THEO_IB, THEO_ORDER, THEO_BT = "sig", "ib", "order", "bt"
_THEO_RANK = {THEO_SIG: 1, THEO_BT: 1, THEO_IB: 2, THEO_ORDER: 3}


def _contract_code(v) -> str:
    """合约名归一化：`DCE.jm2701` / `dce.JM2701` / `jm2701` → `jm2701`。"""
    s = str(v or "").strip().lower()
    if not s:
        return ""
    return s.rsplit(".", 1)[-1]


def _contract_year_code(v, ref_day=None) -> str:
    """**带完整年份**的合约键（`sr705` + 参考日 2026-12 ⇒ `sr2705`）。

    🔴 郑商所合约是 3 位「YMM」编码（SR705 = 2027-05），10 年一轮回 ——
    2016 年的 `SR705`（2017-05 交割）与 2026 年的 `SR705`（2027-05 交割）
    字符串完全一样。`_contract_factors` 若按 3 位代码做字典键，2016 那条记录
    会把 2027 年合约的因子覆盖成 0.8198 ⇒ `_roll_scale_rec(SR701→SR705)`
    算出 1.2198（真实应 1.0），昨收 5174 被放大成 6311，白糖当日盈亏
    +81,495 里有 6 万多全是这个假价差（2026-12-16 用户现场）。

    这里按参考日推断交割年份（取「离参考日最近」的同尾数年），把 3 位码补成
    4 位；大商所 / 上期所本来就是 4 位（jm2705）原样返回。
    """
    s = _contract_code(v)
    if not s:
        return ""
    i = 0
    while i < len(s) and s[i].isalpha():
        i += 1
    alpha, dig = s[:i], s[i:]
    if not alpha or not dig.isdigit() or len(dig) < 3:
        return s
    try:
        ref = (pd.Timestamp(ref_day) if ref_day is not None
               else pd.Timestamp.today()).normalize()
    except Exception:                        # noqa: BLE001
        ref = pd.Timestamp.today().normalize()
    if len(dig) >= 4:
        yy, mm = int(dig[:2]), int(dig[2:4])
        return f"{alpha}{yy:02d}{mm:02d}"
    yd, mm = int(dig[0]), int(dig[1:3])
    if not (1 <= mm <= 12):
        return s
    best = None
    for yy in range(ref.year - 3, ref.year + 3):
        if yy % 10 != yd:
            continue
        try:
            dd = pd.Timestamp(year=yy, month=mm, day=1)
        except ValueError:
            continue
        d = abs((dd - ref).days)
        if best is None or d < best[0]:
            best = (d, yy)
    if best is None:
        return s
    return f"{alpha}{best[1] % 100:02d}{mm:02d}"


def _contract_on_day(rec, day) -> str:
    """`day` 当天生效的主力合约（含当天换月后的新合约）。

    换月发生在交易日开始时（夜盘 21:00 归下一交易日），所以「当天那根 bar」
    已经属于新合约。`rec` 为空 / 日期认不出来返回空串。
    """
    d = str(day or "")[:10]
    if not d or rec is None or getattr(rec, "empty", True):
        return ""
    try:
        ds = pd.to_datetime(rec["switch_date"]).dt.strftime("%Y-%m-%d").tolist()
    except Exception:                       # noqa: BLE001
        return ""
    hit = -1
    for i, x in enumerate(ds):
        if x <= d and (hit < 0 or x >= ds[hit]):
            hit = i
    if hit >= 0:
        return str(rec["new_tq"].iloc[hit] or "")
    return str(rec["old_tq"].iloc[0] or "") if len(ds) else ""


def _contract_before_day(rec, day) -> str:
    """`day` **之前**（不含当天换月）生效的主力合约。

    主连原始序列里「昨收」那根 bar 属于换月前的合约 —— 换月日是 `D` 时，
    前一交易日收盘仍是老合约的价。用它才不会被换月跳空当成当日盈亏。
    """
    d = str(day or "")[:10]
    if not d or rec is None or getattr(rec, "empty", True):
        return ""
    try:
        ds = pd.to_datetime(rec["switch_date"]).dt.strftime("%Y-%m-%d").tolist()
    except Exception:                       # noqa: BLE001
        return ""
    # `_contract_on_day` 的查找从后往前找 `switch_date < d` 的最后一条；
    # 这里直接找 `switch_date >= d` 的第一条，它的 old_tq 就是「之前的主力」。
    ordered = sorted(range(len(ds)), key=lambda i: ds[i])
    for i in ordered:
        if ds[i] >= d:
            return str(rec["old_tq"].iloc[i] or "")
    return str(rec["new_tq"].iloc[ordered[-1]] or "")


def _td_vec(index) -> pd.DatetimeIndex:
    """K 线时间戳 → 交易日（夜盘 20:00 后归下一个工作日，周末顺延）。

    和 `daylimit.trading_day()` 同一套规则，只是批量算给整帧用：换月表的
    `switch_date` 是交易日，判断「这根 bar 属于哪个主力合约」必须按交易日，
    不能按自然日（12-15 21:00 的夜盘 bar 已经属于 12-16 新合约）。
    """
    s = pd.DatetimeIndex(pd.to_datetime(index))
    d = s.normalize()
    night = np.asarray(s.hour >= 20, dtype=bool)
    if night.any():
        d = d + pd.to_timedelta(night.astype(int), unit="D")
    wd = np.asarray(pd.DatetimeIndex(d).weekday)
    add = np.where(wd == 5, 2, np.where(wd == 6, 1, 0))
    if add.any():
        d = d + pd.to_timedelta(add, unit="D")
    return pd.DatetimeIndex(d)


def _adj_series_of(rec):
    """由主力切换表算出的**现成复权因子序列**（`tqfetch.adj_factor_series`）。

    后复权口径、最新一段 = 1：某天的因子就是「那天的原始价 → 最新主力合约价」
    的累计比例。换月拼接 / 昨收折算一律复用它，不再自己造第二套 ratio 连乘。
    """
    if rec is None or getattr(rec, "empty", True):
        return None
    try:
        from ttrade import tqfetch

        r = (rec.sort_values("switch_date")
             if "switch_date" in getattr(rec, "columns", ()) else rec)
        ser = tqfetch.adj_factor_series(r)
        return ser if ser is not None and len(ser) else None
    except Exception:                       # noqa: BLE001
        return None


def _contract_factors(rec) -> dict:
    """合约代码 → 该合约在复权因子序列里的累计因子（最新主力 = 1.0）。

    表是链式的：第 k 条记录 `old_tq → new_tq` 的 `ratio` 就是老合约因子 / 新合约
    因子。直接用 `adj_factor_series` 的因子值取值，不另写一遍连乘。

    键用 `_contract_year_code`（带交割年份，如 `sr2705`），不能用 3 位郑商所
    代码：`SR705` 十年一轮会撞上 2016 年的老合约（见该函数注释）。
    """
    ser = _adj_series_of(rec)
    if ser is None:
        return {}
    try:
        r = rec.sort_values("switch_date")
        vals = ser.to_numpy(dtype=float)
        n = len(r)
        if len(vals) != n + 1:
            return {}
        d0 = r["switch_date"].iloc[0]
        out = {_contract_year_code(r["old_tq"].iloc[0], d0): float(vals[0])}
        for k in range(n):
            dk = r["switch_date"].iloc[k]
            ck = _contract_year_code(r["new_tq"].iloc[k], dk)
            if ck:
                out[ck] = float(vals[k + 1])
        return out
    except Exception:                       # noqa: BLE001
        return {}


def _roll_scale_rec(rec, src, dst, ref_day=None, factors=None) -> float:
    """`src` 合约价格空间 → `dst` 合约空间的比例（乘数）。

    直接取 `adj_factor_series` 的累计因子作比：`factor(src) / factor(dst)`。
    老合约 → 新合约 = `ratio`（如 jm2701 → jm2705 = 0.907785）；反向取倒数。
    找不到 / 无表返回 1.0（不折，不炸显示）。

    🔴 `src` / `dst` 必须按 `ref_day`（默认今天）解析成带年份的合约键：
    库里库尾之后刚换到的新主力（如 SR2705 / 天勤 `CZCE.SR705`）可能还没进
    切换表 —— 它是**最新一段**，因子就是 1.0，不能拿 2016 年同名老合约的
    因子 0.8198 去顶 ⇒ 那样 SR701→SR705 会给出 1.2198 的假价差。
    """
    if rec is None or getattr(rec, "empty", True):
        return 1.0
    try:
        ref = (ref_day if ref_day is not None
               else pd.Timestamp.today().strftime("%Y-%m-%d"))
    except Exception:                       # noqa: BLE001
        ref = None
    s, t = _contract_year_code(src, ref), _contract_year_code(dst, ref)
    if not s or not t or s == t:
        return 1.0
    m = _contract_factors(rec) if factors is None else factors
    a, b = m.get(s), m.get(t)
    if a is None:
        return 1.0
    if b is None:
        # 目标合约不在切换表里 ⇒ 它是当前最新主力（最新一段因子 = 1.0）。
        # 例：SR 表止于 2026-08-13 的 SR701，实盘已在 SR2705 上，两段同价空间。
        b = 1.0
    if not (a > 0 and b > 0 and math.isfinite(a) and math.isfinite(b)):
        return 1.0
    return a / b


def _as_float_seq(v, n: int):
    """把一列（Series / ndarray / None）统一成 `n` 个 float 的 list。

    长度对不上就返回 `None` —— **绝不按位置硬塞**：差一根就会把止损距离错配到
    另一根 K 线上，手数看着「有值」其实全是错的，比直接不给还糟。
    """
    if v is None:
        return [math.nan] * n
    try:
        s = pd.to_numeric(pd.Series(v), errors="coerce")
        a = s.to_numpy(dtype=float)
    except (TypeError, ValueError):
        return None
    if len(a) != n:
        return None
    return [float(x) for x in a]


def ib_open_trade(df: pd.DataFrame, bt, e_long=None, e_short=None,
                  x_long=None, x_short=None, stop_d=None):
    """K 线内那一族：**照回测那台状态机**走一遍，返回最近一笔还没平的开仓。

    返回 `(开仓那根的下标, 不含滑点的成交基准价, 手数)`；走完整段还空仓 ⇒ `None`。

    🔴 **手数带符号**（多头正、空头负，2026-12-02）：方向必须由状态机给，
    不能让调用方拿 `signal` 列去猜 —— `sbbox_ib` 的 `signal` 列不是持仓状态，
    只做多时还会被 `max(0, …)` 裁一刀。碳酸锂 2026-12-02 就是这么错的：状态机
    说「09:00 开多 1 手」，`signal` 列是 −1、被裁成 0 ⇒ 冷启动种成 0 ⇒ 理论 +0。

    🔴 为什么必须是「同一台状态机」而不是「从信号段起点倒推」：K 线内那一族的
    `signal` 列**不是持仓状态**。实测（7 品种 / 1h / 真实配置）——

    | 品种 | `signal` 段起点 | 回测真正开仓 |
    |---|---|---|
    | AG | 09-24 00:00 | **09-23 21:00**（比段起点还早） |
    | RB | 10-22 09:00 | **09-09 22:00**（早六周）|
    | C  | 11-10 14:00 | **11-10 09:00** |

    用户 2026-11-23 的原话：「signal 段起点如果是 10-22，那确实会很多错误的」。
    段起点只说明「从这根起连着一串同向信号」，和「哪根真正碰到触发价成交」
    没有关系 —— 中间可能止损过、可能离场过、可能反手过。

    🔴 「和回测一致」的另一半是**起点一致**：这份 `df` 必须就是回测喂进去的
    那一份（同样经过 `replay.window_of()`）。调用方 `_signal_frame()` 已经保证
    了这一点，`replay.window()` 也改成按整日锚定起点，免得回测末根 15:00、
    实盘末根盘中而错开一根。

    这里刻意**不建 Trade / 不算净值**：只要状态和手数。实测 2.6 万根 1h 约
    二三十毫秒，配合调用方的「新 bar 才算」缓存，一小时一次，可以忽略。
    """
    n = len(df)
    if n < 2:
        return None
    try:
        o = [float(x) for x in df["open"].to_numpy(dtype=float)]
        hi = [float(x) for x in (df["high"] if "high" in df.columns
                                 else df["open"]).to_numpy(dtype=float)]
        lo = [float(x) for x in (df["low"] if "low" in df.columns
                                 else df["open"]).to_numpy(dtype=float)]
        scale = ([float(x) for x in pd.to_numeric(df["price_scale"], errors="coerce")
                  .fillna(1.0).to_numpy(dtype=float)]
                 if "price_scale" in df.columns else None)
    except (KeyError, TypeError, ValueError):
        return None
    up = _as_float_seq(e_long, n)
    dn = _as_float_seq(e_short, n)
    xl = _as_float_seq(x_long, n)
    xs = _as_float_seq(x_short, n)
    sd = _as_float_seq(stop_d, n)
    if up is None or dn is None or xl is None or xs is None or sd is None:
        return None
    # 「只做多 / 只做空」的方向裁剪和 `run_intrabar_backtest` 同一处、同一写法
    if getattr(bt, "long_only", False):
        dn = [math.nan] * n
    if getattr(bt, "short_only", False):
        up = [math.nan] * n

    mult = float(getattr(bt, "multiplier", 0) or 1.0)
    cash = float(getattr(bt, "initial_cash", 0) or 0.0)
    reentry = bool(getattr(bt, "intrabar_reentry_samebar", False))
    pos = 0
    lots = 0.0
    entry_px = 0.0
    entry_raw = 0.0
    entry_bar = -1
    stop_px = math.nan
    closed_i = -1

    def _slip(px: float, i: int) -> float:
        try:
            return float(bt.slip_amount(px, scale[i] if scale is not None else 1.0))
        except Exception:                # noqa: BLE001 - 成本算不出就当 0
            return 0.0

    def _fee(q: float, px: float) -> float:
        try:
            return float(bt.fee_amount(abs(q), mult, px))
        except Exception:                # noqa: BLE001
            return 0.0

    for i in range(n):
        oi, hii, loi = o[i], hi[i], lo[i]
        # 进场当根不出场（和引擎同一个 `i > entry_bar` 守卫，见
        # `BacktestConfig.intrabar_samebar_stop` 上面那段）
        live = pos != 0 and i > entry_bar
        # ① 上一根收盘给的出场：本根开盘执行
        if live and i > 0:
            want = (xl[i - 1] > 0.5) if pos == 1 else (xs[i - 1] > 0.5)
            if want:
                sp = _slip(oi, i)
                fill = oi - sp if pos == 1 else oi + sp
                cash += lots * mult * (fill - entry_px) - _fee(lots, fill)
                pos, lots, entry_px = 0, 0.0, 0.0
                stop_px, closed_i = math.nan, i
        # ② 已有仓位的止损（开盘已穿过就按开盘价，更差）
        if live and math.isfinite(stop_px):
            if pos == 1 and loi <= stop_px:
                raw = min(oi, stop_px)
                sp = _slip(raw, i)
                fill = raw - sp
                cash += lots * mult * (fill - entry_px) - _fee(lots, fill)
                pos, lots, entry_px = 0, 0.0, 0.0
                stop_px, closed_i = math.nan, i
            elif pos == -1 and hii >= stop_px:
                raw = max(oi, stop_px)
                sp = _slip(raw, i)
                fill = raw + sp
                cash += lots * mult * (fill - entry_px) - _fee(lots, fill)
                pos, lots, entry_px = 0, 0.0, 0.0
                stop_px, closed_i = math.nan, i
        # ③ 空仓才看本根有没有触发入场；本根刚平过仓就不再开新仓
        if pos == 0 and (reentry or closed_i != i):
            ready = math.isfinite(sd[i]) and sd[i] > 0
            long_ok = ready and math.isfinite(up[i]) and hii >= up[i]
            short_ok = ready and math.isfinite(dn[i]) and loi <= dn[i]
            if long_ok and short_ok:
                long_ok = short_ok = False     # 两头都打穿，分不出先后
            if long_ok or short_ok:
                d = 1 if long_ok else -1
                raw = max(oi, up[i]) if d > 0 else min(oi, dn[i])
                sp = _slip(raw, i)
                fill = raw + sp if d > 0 else raw - sp
                q = float(size_lots_intrabar(bt, fill, cash, sd[i], mult))
                if q > 0:
                    cash -= _fee(q, fill)
                    lots = q if d > 0 else -q
                    pos = d
                    entry_px = float(fill)
                    entry_raw = float(raw)
                    entry_bar = i
                    # 止损绑**实际成交价**，和引擎一致
                    stop_px = fill - sd[i] if d > 0 else fill + sd[i]

    if pos == 0 or entry_bar < 0:
        return None
    # 🔴 手数**带符号**返回（2026-12-02）：方向是「最近一笔未平开仓」的一半信息，
    # 原来只回 `abs(lots)`，调用方只能拿 `signal` 列去猜方向 —— 而 `sbbox_ib`
    # 那一列本来就不是持仓状态（见上面那段），猜错就把只做多的腿种成空头/0。
    return (int(entry_bar), float(entry_raw), int(round(lots)))



@dataclass
class PendingOrder:
    """一笔正在追的委托。"""

    order_id: str
    symbol: str
    direction: str
    offset: str
    volume: int
    price: float
    ts: float
    retries: int = 0
    phase: str = "live"        # live / cancelling
    #: `phase == "cancelling"` 时**最近一次**撤单请求的时刻。撤单确认一直不回来
    #: 时靠它算「等了多久」—— 到 `CANCEL_RETRY_SEC` 重撤、到 `CANCEL_GHOST_SEC`
    #: 判幽灵单。没有它就只能拿 `ts`（下单时刻）凑，等久了会误判。
    cancel_ts: float = 0.0
    #: 已经撤过几次。撤单也占每所 500 次的额度，见 `CANCEL_MAX_TRIES`。
    cancel_tries: int = 0
    # 平今平昨被柜台打回后，是否已经换过一次（CLOSE ↔ CLOSETODAY）。
    # 只翻一次：两个都说没仓，就是真的没仓，交给计数 + 停机，别来回弹。
    flipped: bool = False


@dataclass
class Entry:
    """策略口径的那**一笔仓**：方向 / 手数 / 建仓价 / 建仓交易日 / 来源。

    2026-12-02 用户拍板「回到极简」：以前是六个字段（`theo_sig` / `theo_lots` /
    `theo_lots_sig` / `theo_lots_src` / `theo_px` / `theo_src` / `theo_day`）各自
    被不同路径改 —— 手数一个入口、价格三个入口、来源还分四档（order > ib >
    sig > bt）。任何一个入口漏写一格，界面上就是「理论 0 / 建仓价是上一个交易
    日的」，而代码看着完全正常（今天一天里 #259 / #261 / #262 全是这一类）。

    现在只保留**一个对象**，语义是一句话：**这一笔仓是什么**。写它的人要么
    整体替换（`st.entry = Entry(...)`），要么通过 `SlotState` 上那七个同名
    property 改一格（老调用点一处不用改）。
    """

    sig: int = 0            # 方向 +1 / -1，0 = 没有这笔仓
    lots: int = 0           # 开仓那一根定的手数（正数）
    px: float = 0.0         # 建仓价（原始价口径，已折回复权）
    day: str = ""           # 建仓交易日（夜盘归次日）
    src: str = ""           # 建仓价来源：order / ib / sig / bt
    #: `px` 所在的**合约价格空间**（如 `DCE.jm2701`）。换月后按切换表 ratio
    #: 折到当前主力；空串 = 老状态 / 自检桩，不做折算（老口径）。
    sym: str = ""
    lots_sig: int = 0       # 这个手数是给哪个方向算的，方向一变就作废
    lots_src: str = ""      # 手数来源：sig / ib

    def empty(self) -> bool:
        return not self.sig and not self.lots


@dataclass
class SlotState:
    """一个策略槽位的运行状态。界面只读这个，不碰天勤对象。"""

    cfg: SStore.StrategyConfig
    running: bool = False
    signal: int = 0
    lots: int = 1              # 一次满仓对应几手（按资金 / 止损金额算出来）
    #: **策略口径的理论持仓**（手，带符号）—— 2026-11-28 用户定稿：
    #: 「只用 target 来做为理论持仓，不需要 held 这个概念」。
    #: 普通策略 = signal × 开仓手数（`_theo_lots_qty`）；K 线内那一族由状态机 /
    #: 触发价改（盘中触发 → ±手数，反向突破 / 止损 → 0）。
    #: 界面「理论」列、两个盈亏列、一键对齐全部读它 —— 不再有第二份持仓口径。
    target: int = 0
    #: **已经按哪个 target 发过单**（= 策略口径的当前持仓，手，带符号）。
    #: `delta = target − based_target` 就是「要不要发单」的唯一判据：
    #:   相等 ⇒ 一手不发；不等 ⇒ 按差额发，发单成功立刻前移到新 target。
    #: 加载首轮按回测末态播种（H）⇒ 重启不会补开仓、也不会漏平仓。
    #: 纯内存：不落盘、不等成交回报（F）、不受一键对齐影响（G）。
    #:
    #: 🔴 原来的 `held`（按成交累计的账本）已删除：它和 based_target 是同一件
    #: 事的两份拷贝，一起前移必然不同步。2026-11-28 的现场就是 —— 加载时
    #: target=0 而回测末态 -8，拿 target 当基线把 K 线内的离场单整个吞掉。
    based_target: int = 0
    #: 历史遗留：账本均价。去台账后引擎既不读也不写；留着字段只是为了不牵动
    #: 自检里「改均价不许影响两列盈亏」那条护栏（它正是当年跟错账的证据）。
    cost: dict = field(default_factory=dict)
    #: 本交易日**已经落袋**的平仓盈亏（元）。当日盈亏 = 这个 + 持仓盈亏。
    #: 🔴 2026-11-29 用户定稿口径（三轮）：
    #:   「当日平仓盈亏不是应该就看实时和历史数据拼接的回测记录就好了吗？」
    #:   「策略实盘加载后实时的当日开仓平仓要记录下来，以供显示当日盈亏？」
    #:   「不要用 json 这种持久化设计 …… 每次重启加载都会读取到正确的理论流水」
    #: ⇒ **纯内存**两份东西相加，磁盘上不留任何一份会过期的数：
    #:   · `real_base`：加载时（以及每换一个交易日）从**拼接帧回测**取一次的底数
    #:     —— 就是「历史 + 补历史 + 实时」那份帧重跑一遍的当日已平仓；
    #:   · `real_legs`：本进程新发出去的平仓（`_note_order_close` 用**发单价**记），
    #:     只在「帧还看不见这一笔」时才有用 —— 帧一旦长出那根 bar，回测就按
    #:     那根的开盘价把同一笔结掉了，再加一条腿就是两遍（见 `real_base_td`）。
    #: 重启 ⇒ `real_base` 当场按同一份帧重算，`real_legs` 清空 ⇒ 拿到的永远是
    #: 「这份帧对应的理论流水」，不会有一份旧 json 挂着。
    #: 口径：平仓那半按 **(平仓价 − 昨收)**，和持仓浮动的隔夜基准同源。
    real_day: float = 0.0
    real_day_of: str = ""
    #: 当日已落袋的**回测底数**（`real_day_of` 那一天，加载 / 换日时算一次）。
    real_base: float = 0.0
    #: `real_base` 用的那份数据**长到了哪一天**（df 末根的交易日）。
    #:
    #: 🔴 这是「底数 + 内存腿」不重复计数的唯一判据，别删：底数一旦是照「数据已经
    #: 长到这一天」的那份算的，那这一天的平仓回测**自己就算进去了**（回测按当天那根
    #: bar 的开盘价结仓，而它的开盘价正是我们这一刻的成交价）。此时再记一条内存腿，
    #: 同一笔就有了两份 —— 白糖 2026-11-27 的 `(5221−5217)×7×10 = 280` 会变成 560。
    #: 处置：`_note_order_close` 发现这一天已被覆盖就**作废底数、改记腿**。
    #: 反过来，数据还停在上一交易日时算出的底数看不见这一笔，内存腿才是必需的。
    #:
    #: 🔴 判据是「数据到哪天」，**不是「有没有实时帧」**（用户 2026-11-29：「天勤
    #: 能补历史也可以补充到最新状态 …… 数据就已经比较完整了，应该算」）。天勤把库
    #: 补到当天时，这份底数和实时帧那份等价，照常写这里、照常缓存。空串只表示
    #: 「这份数据缺当天那根」，`BASE_RECHECK` 之后会重算。
    real_base_td: str = ""
    #: `real_base` 是什么时候算的（`time.time()`）。
    #:
    #: 🔴 只给「缺当天那根」的底数用（`real_base_td == ""`，即手上数据只到上一个
    #: 已收盘交易日那份）。那种底数看不见今天有没有平仓，而且**不一定会等到帧**
    #: （柜台账户根本没中金所行情），所以必须按时间自己重算一遍：后台补数补完了、
    #: 库里长出新 bar 了，靠这一条才刷得到界面上。
    #: 数据已经到当天时（`real_base_td` 非空）不用它 —— 那个判据比时间准。
    real_base_at: float = 0.0
    #: 本进程记下的当日理论成交流水（内存，不落盘）：
    #: `{"t": 交易日, "kind": open|close, "px": 价, "pre": 昨结算,
    #:   "lots": 手数, "dir": 方向}`。
    real_legs: list = field(default_factory=list)
    #: 回测帧里「**今天这个交易日**最后一笔是开还是平」（`"open"` / `"close"` / `""`）。
    #: 由 `_note_frame_trade()` 用**策略自己算出的 signal 序列**（不是行情帧 ——
    #: 行情帧没有 `signal` 列，曾经因此恒空、整页无色）当场切出来。
    #: **实盘流水的优先级高于它**（用户 2026-12-11：「先取回测末态，实盘交易时候
    #: 用 real_legs」）—— 它是重启后的底，`real_legs` 是实盘更权威的覆盖。
    frame_trade: str = ""
    #: `frame_trade` 是按**哪个交易日**切出来的。跨日就作废（否则昨天绿着今天还绿）。
    frame_trade_td: str = ""
    #: 本进程内「**理论仓 `target` 今天最后一次变化**」的方向（`"open"` / `"close"`）。
    #: 和 `frame_trade` 一样是纯理论（target 由加载数据算出），但它能覆盖
    #: `signal` 列看不出来的那些动作：K 线内止损/离场、换月平老合约、手数变化。
    #: 用户 2026-12-11：「今天只发过平仓单，不是应该记录为橙色吗？」—— 平仓这件事
    #: 理论上 target 一定变了，所以从这个口子记，而不是去读发单流水。
    tgt_trade: str = ""
    tgt_trade_td: str = ""
    #: 最近一笔**理论平仓真的成交**的交易日（夜盘归下一个工作日）。
    #:
    #: 🔴 和 `real_day_of`（「已落袋这份缓存是哪天的」）是两件事，别合。
    #: `_day_td` 就是拿它把「当日」抬到平仓成交那天。为什么要抬：日线帧里虽然
    #: 有「正在走的那根」（夜盘 21:00 一开就长出来了），但 `_slot_pnl` 判「当日」
    #: 读的是**策略当前那一根**，而发单往往发生在下一根刚开、策略还没算到它的时候
    #: —— 这一笔属于新的交易日，不抬就会整笔记到昨天去（2026-11-29 白糖，
    #: `(5221 − 5217) × 7 × 10 = 280` 显示成 0）。
    #: 比末根旧就自动不起作用（`_day_td` 取两者较晚），所以不用手工清。
    day_extra: str = ""
    #: 理论建仓价 —— 「持仓盈亏 / 当日盈亏」两列**只读这三个数 + 行情**，
    #: 既不读台账（`cost`/`real_day`），也不读账户成交。
    #: 用户 2026-11-20 明确：这两列是「策略理论上」的数，跟实际下单无关。
    #: `theo_sig` 是这两格对应的信号方向，方向变了就重算。
    #:
    #: 🔴 `theo_px` **由策略自己写**（用户 2026-11-20 第二次纠正：
    #: 「理论开仓价格，应该是从实盘策略中直接获取，不然如果 k 线中开仓，又算不对了」）。
    #: 显示层不许另立一套「下一根开盘 + 成本」的规则去猜 K 线内那一族的价格 ——
    #: 触发价是盘中算出来的，推出不来。谁写、按什么优先级覆盖，看 `theo_src`：
    #:
    #: | `theo_src` | 谁写的 | 含义 | 含成本吗 |
    #: |---|---|---|---|
    #: | `order` | `_send()` | 这一笔**实际下发**的限价（对手价）| 已含滑点，不再叠 |
    #: | `ib`    | `_intrabar_tick()` | K 线内**触发价**（`ib_entry_long/short`）| 叠一层每边成本 |
    #: | `sig`   | `_note_theo_entry()` | 没有委托可查时的**推断**（下一根开盘 + 成本）| 叠一层每边成本 |
    #:
    #: 优先级 `order` > `ib` > `sig`，同级不覆盖（同向加仓不许改建仓价）。
    #:
    #: **不落盘**：重启后内存里是空的，`_note_theo_entry` 会按同一套信号倒推
    #: 重新算出来（`sig` 档）。故意不落盘 —— 落盘的错值（比如库被锁时按降级帧
    #: 算出来的那个）会一直挂着自愈不了，这正是 2026-11-20 那次的教训。
    #: 这一笔仓 = `entry`（方向 / 手数 / 建仓价 / 建仓交易日 / 来源，见 `Entry`）。
    #: 下面那七个 `theo_*` 只是它的**视图**，老调用点一处不用改 —— 但**写入只有
    #: 一个语义**：要么整体换一笔，要么改其中一格。
    entry: Entry = field(default_factory=Entry)

    def _e(self) -> "Entry":
        """取「这一笔仓」。自检里常用 `object.__new__(SlotState)` 造精简桩，
        `entry` 可能不存在 —— 这里补一个空的，别让属性访问炸掉。"""
        e = getattr(self, "entry", None)
        if e is None:
            e = self.entry = Entry()
        return e

    @property
    def theo_px(self) -> float:
        return self._e().px

    @theo_px.setter
    def theo_px(self, v) -> None:
        self._e().px = float(v or 0.0)

    @property
    def theo_day(self) -> str:
        return self._e().day

    @theo_day.setter
    def theo_day(self, v) -> None:
        self._e().day = str(v or "")

    @property
    def theo_sig(self) -> int:
        return self._e().sig

    @theo_sig.setter
    def theo_sig(self, v) -> None:
        self._e().sig = int(v or 0)

    @property
    def theo_src(self) -> str:
        return self._e().src

    @theo_src.setter
    def theo_src(self, v) -> None:
        self._e().src = str(v or "")

    @property
    def theo_sym(self) -> str:
        return self._e().sym

    @theo_sym.setter
    def theo_sym(self, v) -> None:
        self._e().sym = str(v or "")

    @property
    def theo_lots(self) -> int:
        return self._e().lots

    @theo_lots.setter
    def theo_lots(self, v) -> None:
        self._e().lots = int(v or 0)

    @property
    def theo_lots_sig(self) -> int:
        return self._e().lots_sig

    @theo_lots_sig.setter
    def theo_lots_sig(self, v) -> None:
        self._e().lots_sig = int(v or 0)

    @property
    def theo_lots_src(self) -> str:
        return self._e().lots_src

    @theo_lots_src.setter
    def theo_lots_src(self, v) -> None:
        self._e().lots_src = str(v or "")

    def drop_entry(self) -> None:
        """把「这一笔仓」整个清掉。**一个动作**，不再分六处清。"""
        self.entry = Entry()

    #: 这一笔的**开仓手数**（正数，方向看 `signal`）—— 与 `theo_px` 配对的另一半。
    #:
    #: 🔴 2026-11-23 用户：「理论列需要按照**开仓的手数**来算，不能根据当前 K 线
    #: 来算，实际上应该就从开仓那边获取，而不是自己擅自计算」。
    #:
    #: 以前 `_theo_qty` 用的是 `st.lots`，而 `st.lots` **每根 bar 都按当根 ATR
    #: 重算**。risk 口径下 `手数 = 止损额 ÷ (ATR × 倍数 × 乘数)`，ATR 从 12 掉到
    #: 4.7，同一笔仓的手数就从 39 手漂到 106 手 —— 界面上「理论」列每根都在变，
    #: 用户拿它和回测交易记录里那一笔（39 手）对账，永远对不上。
    #:
    #: 回测口径是：**开仓那一根算一次，之后固定到平仓**（`size_lots(cfg, 开盘价,
    #: 现金, 开仓那根的 ATR)`）。这里的 `theo_lots` 就是那个数，由
    #: `_note_theo_entry()` 交给 `ib_open_trade()` / `_entry_lots_at()` 算出来，
    #: 一波之内不再重算；方向翻了 / 配置改了才重算。
    #:
    #: 🔴 K 线内那一族（`sbbox_ib` / `im_orb`）**不能拿 `signal` 段起点推**：
    #: 那一列不是持仓状态，段起点和真正的开仓那根毫无关系（RB 1h 实测差六周）。
    #: 现在整段交给 `ib_open_trade()` —— 照 `run_intrabar_backtest` 那台状态机
    #: 走一遍，取「最近一笔还没平」的开仓。
    #:
    #: 0 = 还没算出来（历史不够、机器学习那族在等信号），此时退回 `lots` 兜一下。
    #: `theo_lots` 是给哪个方向算的（+1/-1）。方向一变就作废重算。
    #: `theo_lots` 的来源：`sig` = 按信号波段起点那根 K 线推的；`ib` = K 线内
    #: 真的触发了、用**那一刻实际下单的手数**刷新的（更可信，同级不覆盖）。
    # 本进程是否已经完成**加载时的首轮同步**。加载（启动 / 重新启用）后的第一轮
    # 只把 `based_target` 对齐到 `target`，**一手都不发** —— 用户 2026-11-17：
    # 「加一个策略加载的时候不要自动去根据台账去做交易」；2026-11-28 进一步定稿：
    # 加载时回测已有仓一律不开，只有新实时数据改变理论仓（target）才交易。
    # 之后 `delta = target − based_target`；换月是独立的实时事件。
    based: bool = False
    # 本进程里**真的用数据算出过一轮信号**（`frame_ok` 且走到了写 target 那一步）。
    # `target` 的初始值 0 只代表「还不知道」，不代表「策略认为该空仓」—— 两者
    # 在界面上长得一模一样，所以加载首轮播种基线时必须分得清（见 `_seed_theo`，
    # 2026-11-29 周日 NR 那次的病根）。
    sig_ok: bool = False
    underlying: str = ""       # 当前真实主力合约
    last_bar: object = None
    # 新 bar 到齐但还没轮到重算的等待时间（monotonic）。调度按它排序，
    # 防止列表尾部那几条策略被前面一堆 2~6 秒的慢策略饿到几分钟（2026-11-30）
    due_since: float = 0.0
    last_proc: float = 0.0
    # 这一轮算信号用的是哪份行情：「本地 N 根 + 实时 M 根」/「退回实时原始价」/
    # 「K 线缺 N 个交易日」。目标仓一变就带着它落进 live.log —— 用户问
    # 「实盘开了仓、回测却是空仓，是不是信号在闪」时，光有 target 一条数字
    # 什么都证明不了，必须知道**当时喂进去的是什么**（2026-11-19）。
    frame_note: str = ""
    #: 这一轮的行情帧**是不是可信**（`_signal_frame()` 给）。
    #: `False` = 降级帧（没有本地前复权历史，拿实时原始价顶的；或者库没补上）。
    #: 那种帧上的建仓价 / 手数和回测是两码事 —— 2026-11-23 白银基本面分位组合
    #: 就这么把「回测 11-18 已平仓、应该是 0」显示成 −2。所以降级帧只用来**算
    #: 信号是否照常跑**，**不许写理论值**（`_note_theo_entry` 开头就挡掉）。
    frame_ok: bool = True
    error: str = ""
    last_action: str = ""
    #: 「这次重算是**改参数**引出来的」标记（2026-12-04）。
    #:
    #: 改资金 / 止损百分比之后，回测立刻按新参数算出新手数，界面「理论」却不跟：
    #: `_update_one` 只清了锁存的 `theo_lots`，没让 `_refresh_signal` 重跑（同一根
    #: bar 会直接早退），日线策略就等于要等到第二天收盘 —— 用户看到「回测 1 手、
    #: 理论还是 2 手」。
    #:
    #: 让它重算很简单（清 `last_bar`），难的是**不许因此发单**：target 一变，
    #: `_rebalance` 下一轮就按 `target − based_target` 报单，等于「改个参数把仓
    #: 平掉一手」。所以重算完必须把 `based_target` 一起摆成新 target（delta 0），
    #: 这正是冷启动和 K 线内那族 `_seed_theo` 的做法。
    reseed_cfg: bool = False
    pending: list = field(default_factory=list)
    retired: list = field(default_factory=list)   # 换月后要清仓的老合约
    rejects: int = 0           # 连续被交易所打回的次数
    reject_ts: float = 0.0     # 最近一次被打回的时间，用于冷却
    reject_msg: str = ""       # 最近一次被打回的原因
    # 机器学习实盘：信号在后台算，算出来之前**不许动仓**（见 `_MlSignals`）。
    # 这里为 False 时 `tick()` 跳过调仓 —— 拿「还没算出来」当信号 0 会立刻把
    # 上次留下的仓平掉，重启一次就白交一遍手续费
    ml_ready: bool = True
    ml_age: float = 0.0        # 手上这份信号是多久以前算出来的（秒）
    # 机器学习为什么还没出信号。三种状态必须分开，界面上长得一样、
    # 等待时间差 10 倍：
    #   ""      —— 还在算（快路径，几秒）
    #   "retrain" —— 没有可用产物，退回后台重训（几十秒到十几分钟）
    #   其他文本 —— 算不出来的**真实原因**（永远等不到）
    ml_why: str = ""
    # 这次提交走的是快路径（有训练产物、只预测）还是慢路径（后台重训）。
    # 慢路径没出结果时说「重训中」，快路径说「计算中」—— 两者等待时间差 10 倍
    ml_fast: bool = False
    # 截面腿这一轮分到的权重（占**整份本金**的比例，带符号；Σ|w| = 杠杆）。
    # 父级 `CrossLive` 算完一篮子才写进来，腿自己不算 —— 界面展开逐品种持仓时
    # 要显示「这条腿为什么是这几手」，光给手数说不清（2026-11-24）。
    cross_w: float = 0.0

    # ---- K 线内进出场（`StrategySpec.intrabar` 的规则策略用） ----
    # 这根 bar 的触发价算好没有。**每根 bar 只算一次**：算一次要把整个
    # `_signal_frame` 跑一遍策略，几百毫秒，放在每个 tick 里做就是自残
    ib_armed: bool = False
    # 这根 bar 已经按触发价进过一次场。防止「成交回报没到 → 又开始比价 →
    # 再发一遍」这种重复下单；新的 bar 会把它清掉
    ib_fired: bool = False
    ib_entry_long: float = float("nan")    # 本根做多触发价
    ib_entry_short: float = float("nan")   # 本根做空触发价
    ib_stop_dist: float = float("nan")     # 止损距离（价格单位，= 倍数 × ATR）
    # 本根 bar 的开盘价（触发时算手数用：回测 `fill = max(开, 触发价)`）
    ib_bar_open: float = 0.0
    # 这一笔**实际挂的**止损价：绑在成交时的触发价上，不跟着 bar 走。
    # 重启会丢，`_ib_arm` 会按标记价补挂一条并写日志
    ib_stop: float = float("nan")
    # 已经决定平仓、但平仓单还在路上。下一根 bar 的 `_ib_arm` 看到
    # `based_target` 还是老仓时**不能**把它重新捡回来：那等于把刚下的平仓
    # 单撤掉，止损白打了。平仓单发出去（`based_target` 归零）之后自动清掉
    ib_exit_pending: bool = False
    factor_signal_cache: fstrat.FactorSignalCache | None = field(default=None, repr=False)
    ib_rule_cache: object = field(default=None, repr=False)
    # 🔴 `theo_live_qty` 已删除（2026-11-28）：它和 `target` 在 K 线内那族上
    # 永远同时被写成同一个数（入场 ±手数、出场 0），留两份只会再一次分叉。
    # 「盘中触发后理论仓立刻变成对应方向/手数」这条口径现在直接由 target 承担。

    def title(self) -> str:
        return self.cfg.title()


# ------------------------------------------------------------------ 引擎


def hole_days(df: pd.DataFrame) -> list:
    """这段 K 线里**缺掉的交易日**（拿全库日历比）。

    为什么必须有这条：本地库落后几天时，`merge_live` 会把实时段直接贴在旧的
    最后一根后面 —— 中间那几天凭空消失，索引看着还是连的。指标跨着这个断口算
    （60 根动量、上一交易日波幅、ATR），出来的信号和回测**不一样**，而且完全
    没有痕迹。2026-11-17 的现场就是它：IF 的 5m 库停在 11-10，柜台账户的历史
    也只有从库里种进去的 300 根（同样停在 11-10），实时从当天接上；同一个策略
    在两个账户上一个多 1 手、一个 0 手，而回测按完整数据算出来是持仓的。

    不能按自然日判：春节、国庆一周不开市，按自然日会把长假当成缺口天天误报。
    日历取 `tqstore.calendar()`（全库日线出现过的交易日）。

    返回缺掉的交易日（空表 = 这段是完整的）。日历读不到时也返回空表 ——
    「不知道」不能当成「缺了」，那会把所有策略一起停掉。
    🔴 判空只能用 `len(df)`：`DataFrame.empty` 在**没有列**时也是 True（pandas 的
    规定是「任一轴长度为 0」），拿它判空会把只有索引的帧当成没数据，缺口静默漏掉。
    """
    if df is None or len(df) == 0:
        return []
    from ttrade import tqstore

    cal = tqstore.calendar()
    if not cal:
        return []
    have = {pd.Timestamp(x).date() for x in tqdata.trading_days(df.index)}
    if not have:
        return []
    # 上限卡到日历最后一根：当天的日线还没落库，别把「今天」当成缺口
    hi = min(max(have), max(cal))
    lo = min(have)
    return sorted(d for d in cal if lo <= d <= hi and d not in have)


# `expected_last_bar` 的实现在 `ttrade/barclock.py`：补库、合并、算信号三处
# 必须用同一条「这根 bar 到几点算走完」的口径，各写各的一定会漂。这里只做
# 转发，保持 `strategy_runner.expected_last_bar` 这个老入口还能用。
expected_last_bar = barclock.expected_last_bar


class LiveLog:
    """实盘诊断日志，落盘到 `logs/live.log`。

    **为什么要有这个：** 界面上只显示一行「训练中」，出问题时用户没法判断
    到底是「还在算」、「产物没找到」、「配置对不上退回重训」还是「模型废了」。
    这些原因在 GUI 的日志控件里（内存，关窗就没了），而且用户不会去看。

    落盘的日志能回答三个问题：
    - 走的是快路径（只预测）还是慢路径（后台重训）？慢路径 19 个品种要十几分钟，
      界面上看和「卡住」一模一样；
    - 产物为什么用不了（配置对不上？文件不在？）；
    - 信号算不出来时，后台线程记下的**真实原因**是什么。

    写文件必须**不抛异常** —— 日志失败绝不能把实盘带崩。
    """

    def __init__(self, path: str | None = None) -> None:
        self._lock = threading.Lock()
        self._path = path
        if self._path is None:
            try:
                from ttrade import paths

                self._path = os.path.join(paths.log_dir(), "live.log")
            except Exception:  # noqa: BLE001
                self._path = None

    def write(self, tag: str, msg: str) -> None:
        if not self._path:
            return
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} [{tag}] {msg}\n"
        try:
            with self._lock:
                # 只留最近 512KB —— 实盘一天几万行，不能把硬盘写满
                if os.path.exists(self._path) and os.path.getsize(self._path) > 512 * 1024:
                    try:
                        with open(self._path, "r", encoding="utf-8") as fh:
                            lines = fh.readlines()[-2000:]
                        with open(self._path, "w", encoding="utf-8") as fh:
                            fh.writelines(lines)
                    except Exception:  # noqa: BLE001
                        pass
                with open(self._path, "a", encoding="utf-8") as fh:
                    fh.write(line)
        except Exception:  # noqa: BLE001
            pass


class MlSignals:
    """机器学习实盘的信号缓存：后台算，tick 只读。

    为什么不能像规则策略那样在 tick 里算：机器学习每根 bar 都要把整段历史重走
    一遍（65 个因子 × 十几万根，实测一个品种 30~40 秒）。放进 tick 循环等于把
    整条连接卡住 —— 一个账户的策略共享同一个 api，卡住就是全部停摆。

    所以挪到一条单独的线程：

    - `submit()` 只更新「这个品种最新该算哪份行情」，同一品种排队里最多一份，
      新的直接覆盖旧的（算到一半又来了新 bar，算旧那份没有意义）；
    - `signal()` 给 tick 线程读，还没算出来时返回 None，调用方**不许动仓**；
    - `info()` 报出这份信号有多旧，界面上要能看出来「它其实落后了几根」。

    算的是**和回测同一个函数**（`run_factor_strategy`）、同一段历史（`_signal_frame`
    已经按 `replay.window_of(..., live=True)` 切过）。同源同参是硬要求：两边各写
    一份，「回测赚钱、实盘亏钱」就永远说不清是谁的问题。代价是慢，所以用「算不
    过来就用上一份」兜底，而不是换个近似算法。
    """

    def __init__(self, log=None, diag=None) -> None:
        self._log = log
        self._diag = diag            # LiveLog（落盘诊断日志），可为 None
        self._lock = threading.Lock()
        self._jobs: dict[str, dict] = {}     # key -> {df, keys, cfg, predictor}
        self._out: dict[str, dict] = {}      # key -> {signal, ts, bars, cost}
        self._err: dict[str, str] = {}       # key -> 最近一次失败的原因
        self._q: queue.Queue = queue.Queue()
        self._queued: set[str] = set()
        self._stop = False
        self._t = threading.Thread(target=self._loop, daemon=True, name="ml-live")
        self._t.start()

    # ---- 给 tick 线程 ----

    def submit(self, key: str, df, cfg, keys: list, predictor=None,
               extra: dict | None = None) -> None:
        """提交一次信号计算。

        `predictor` 是 `ml_artifact.LivePredictor` —— 有它就走「只预测」快路径
        （加载好的模型 + 续算状态，**不训练**）；没有就退回「后台重训」慢路径
        （每根 bar 把整段历史重走一遍 walk-forward）。

        两条路径算的是**同一个函数**的两条路，信号口径一致（见 `ml_artifact`）。
        """
        if df is None or len(df) < FACTOR_MIN_BARS:
            return
        with self._lock:
            self._jobs[key] = {"df": df, "cfg": cfg, "keys": list(keys),
                               "predictor": predictor, "extra": dict(extra or {})}
            if key in self._queued:
                return            # 已经在排队，直接换掉内容就行
            self._queued.add(key)
        self._q.put(key)

    def signal(self, key: str):
        """(信号, 年龄秒)。还没算出来时返回 (None, 0)。"""
        with self._lock:
            hit = self._out.get(key)
        if not hit:
            return None, 0.0
        return int(hit["signal"]), max(0.0, time.time() - hit["ts"])

    def info(self, key: str) -> dict:
        with self._lock:
            return dict(self._out.get(key) or {})

    def error(self, key: str) -> str:
        """最近一次「算不出信号」的原因。

        界面上不能一直显示「机器学习训练中」—— 那是在说「还在算」，但实际
        可能是**永远算不出来**（模型训废了、历史预测不够、因子全缺）。
        两种情况长得一样，用户只能干等。
        """
        with self._lock:
            return str(self._err.get(key) or "")

    def pending(self) -> int:
        return self._q.qsize()

    def stop(self) -> None:
        self._stop = True
        try:
            self._q.put_nowait("")          # 叫醒阻塞在 get() 上的线程
        except Exception:  # noqa: BLE001
            pass

    # ---- 后台线程 ----

    def _loop(self) -> None:
        while not self._stop:
            key = self._q.get()
            if self._stop:
                break
            if not key:
                continue
            with self._lock:
                self._queued.discard(key)
                job = self._jobs.get(key)
            if job is None:
                continue
            t0 = time.time()
            try:
                predictor = job.get("predictor")
                if predictor is not None:
                    # ---- 快路径：加载好的模型，只预测，不训练 ----
                    r = predictor.predict(job["df"])
                    if not r.get("ok"):
                        # 算不出来**不是**信号 0：不写缓存，调用方继续用上一份
                        # 信号（或者保持不动仓）。拿「算不出来」当 0 会把上次
                        # 留下的仓平掉，重启一次就白交一遍手续费
                        why = str(r.get("error") or "算不出信号")
                        with self._lock:
                            self._err[key] = why
                        if self._log is not None:
                            self._log(f"机器学习信号暂不可用（{key}）：{why}")
                        if self._diag is not None:
                            self._diagw("ML", f"{key} 快路径算不出来：{why}")
                        continue
                    sig = int(r["signal"])
                    if self._diag is not None:
                        self._diagw(
                            "ML", f"{key} 快路径 ok signal={sig} "
                                  f"score={r.get('score'):.4f} "
                                  f"耗时={time.time() - t0:.2f}s bar={len(job['df'])}")
                else:
                    # ---- 慢路径：后台重训（没有训练产物时的兜底）----
                    if self._diag is not None:
                        self._diagw("ML", f"{key} 走慢路径（后台重训），"
                                              f"bar={len(job['df'])} —— 这条要几十秒")
                    _fc = replay.factor_config(job["cfg"].factor_cfg or {})
                    out = fstrat.run_factor_strategy(
                        job["df"], "ml", job["keys"], _fc,
                        extra=job.get("extra") or {},
                        base_period=getattr(job["cfg"], "period", "") or "",
                    )
                    sig = out.df["signal"].iloc[-1]
                    sig = 0 if pd.isna(sig) else int(sig)
                    if self._diag is not None:
                        self._diagw("ML", f"{key} 慢路径完成 signal={sig} "
                                              f"耗时={time.time() - t0:.1f}s")
            except Exception as exc:  # noqa: BLE001
                why = f"{type(exc).__name__}: {exc}"
                with self._lock:
                    self._err[key] = why
                if self._log is not None:
                    self._log(f"机器学习实时信号计算失败（{key}）：{why}")
                if self._diag is not None:
                    self._diagw("ML", f"{key} 抛异常：{why}")
                continue
            with self._lock:
                self._err.pop(key, None)
                self._out[key] = {"signal": sig, "ts": time.time(),
                                  "bars": int(len(job["df"])),
                                  "cost": time.time() - t0,
                                  "fast": predictor is not None}


def _subscribe_slot(runner, st: "SlotState") -> None:
    """订阅一个槽位。日线截面腿带节流；桩对象没有新接口时退回老签名。"""
    poll = 0.0
    fn = getattr(runner, "_cross_poll", None)
    if callable(fn):
        try:
            poll = float(fn(st))
        except Exception:  # noqa: BLE001
            poll = 0.0
    if poll > 0.0:
        runner._subscribe(st, poll)
    else:
        runner._subscribe(st)


def market_day(slots, now=None) -> str:
    """**整个市场最新交易日** = 这批槽位里最晚的那个 as-of 交易日。

    用户 2026-12-02 定的口径：「组合页的当日盈亏要看整个市场的最新交易日」，
    不是每条策略自己最后一根 K 线那天。所以先得有一个「市场走到哪一天」的数。

    🔴 **不用 `daylimit.trading_day()`**（= 此刻属于哪个交易日）。它按小时推：
    20:00 就跳次日、周末顺延到周一 —— 20:00~21:00 夜盘还没开、周六周日根本没
    交易，它却已经把「今天」算成下一个交易日，于是整页当日盈亏会一起变成 0
    整整一个晚上。也不能靠节假日表（法定节假日它压根不处理）。

    这里用**观测**代替日历：市场走到哪一天，就看我们订的行情里最晚的那根 K 线
    属于哪个交易日。它天然满足两件事 —— 没有行情的日子不会被算进来（周末、
    20:00~21:00 夜盘前、节假日），而夜盘一开（21:00 那根进帧）就立刻前进到
    次日。代价是「整个市场」只能是我们**自己的品种**所能看到的市场，这是
    有意的：我们本来就只能证明自己订到的那些合约走到了哪天。

    🔴 取 `asof_td`（**策略最后一根 K 线**所属交易日），不是 `day_td`。两者的差别
    只在「平仓成交日」那一条（`_day_td` 会把它算进去）：20:42 翻平、21:00 夜盘
    开盘才成交时，那一笔属于**次日**，可次日的 K 线一根都还没有。拿它当「市场
    走到哪天」会把整页提前归零十几分钟 —— 那正是我们想消灭的假 0。
    槽位里没有 `asof_td`（老快照 / 自检桩）时退回 `day_td`。

    🔴 **21:00 之后补一条：拿 `trading_day()` 兜底往前推**（2026-12-11 用户）。

    纯观测有个洞：**整个工作区只有无夜盘品种**（用户现场：一页 4 条全是 IC / IM）
    时，21:00 夜盘早开了、市场已经走到下一交易日，可这些品种的最后一根 K 线还停在
    今天 15:00 ⇒ 观测值停在今天 ⇒ `day_on_market()` 判 `td >= mtd` 直接放行，
    于是「今天还没开盘」的 IC 显示的是**今天一整天的盈亏**（截图里 -21,280）。

    用户原话：「还没有开盘，最新的全市场交易日概念下，这个品种还没有开盘，就显示
    当日盈亏为 0」。

    所以**只在 21:00 之后**（夜盘确实开了）才信 `trading_day()`，取它和观测值的
    较大者：
      · 20:00~21:00 夜盘没开 ⇒ 仍只看观测（老规则，不误归零）；
      · 周末 / 节假日 ⇒ 观测值本来就停在最后一个交易日，`trading_day()` 顺延到
        周一也不会比它早，`max()` 结果不变（周一之前没有行情可归零）；
      · 21:00 之后 ⇒ 市场确实进了新交易日，无夜盘品种该判「还没开盘」。
    """
    best = ""
    for one in (slots or []):
        if not isinstance(one, dict):
            continue
        td = str(one.get("asof_td") or one.get("day_td") or "")
        if td > best:
            best = td
    # 21:00 之后才把日历也算进来（见上面那段）
    try:
        import datetime as _dt

        t = _dt.datetime.fromisoformat(str(now)) if now else _dt.datetime.now()
        if t.hour >= 21:
            from ttrade import daylimit as _dl

            cal = str(_dl.trading_day(t) or "")
            if cal > best:
                return cal
    except Exception:                      # noqa: BLE001 - 日历推不出来就只信观测
        pass
    return best


def day_on_market(slot: dict, mtd: str) -> dict:
    """把一行的「当日盈亏」摆到**整个市场最新交易日**上（用户 2026-12-02）。

    原来那一格是「这条策略最后一根 K 线所属交易日」的盈亏。混在一张表里就出现
    两种口径：夜盘 21:00 已开、有夜盘品种的末根属于**次日**，而股指那类没有
    夜盘的还停在**当天**；09:30 前金融期货没开盘时同理。于是两张不同日子的
    钱被并排放在一起，用户看到的是「别人的今天 + 它的昨天」。

    新口径：**这一行只看市场最新交易日那一天**。

    - as-of 交易日 **等于** 市场最新交易日 ⇒ 原样返回；
    - as-of **早于** 它 ⇒ 这个品种还没有那一天的行情 ⇒ 当日盈亏写 **0**
      （0 是「它今天还没开盘，不赚不亏」这个事实，不是「—」那种「不知道」）；
      原来的 as-of 记进 `day_gap`，tooltip 拿它说人话；
    - `day_pnl` 本来是 `None`（缺价 / 缺乘数，算不出来）⇒ **保持 None**，
      继续显示「—」。不能因为「那天没行情」就把一个真算不出来的数写成 0。

    持仓盈亏不动：它没有「哪一天」这回事（相对建仓价，跨多少天都一样）。

    🔴 多品种父行 / 多账户合并行直接套这个函数就够：`_group_slots` 和
    `_merge_pnl` 内部已经**按自己那批槽位的最晚一天**筛过一次（更早的腿本来
    就没计进那个和）。所以「自己那批的最晚一天 == 市场最新交易日」时，它们
    的和就等于「各腿裁剪后相加」；小于时整行归 0，正是要的结果。
    """
    if not mtd or not isinstance(slot, dict):
        return slot
    td = str(slot.get("day_td") or "")
    if not td or td >= mtd:
        return slot
    out = dict(slot)
    out["day_gap"] = td
    out["day_td"] = mtd
    if out.get("day_pnl") is not None:
        out["day_pnl"] = 0.0
    return out


def _fill_trading_day(df: pd.DataFrame) -> pd.DataFrame:
    """把帧里 `trading_day` 的空值补上（按 bar 时间的交易日）。

    🔴 为什么需要（2026-12-02 碳酸锂 sbbox）：`trading_day` 有三个来源 —— 本地库
    那一列、`merge_live()` 给新增段算的、`tqdata.merge_bars()` 合成时取的。只要
    有一条路径漏了这一列（实时段 / 补数段 / 天勤补数段），这些行就是 NaN，而
    「按交易日取当日开盘 / 昨日振幅」的策略（`sbbox` 这一族）拿到 NaN 之后
    `up` 也是 NaN ⇒ **当天一根都不入场**，界面上就是「早上明明开了仓，下午信号
    没了」。`strategies._trading_days()` 那边也加了一道兜底，这里是让整帧自洽
    （因子层、`_asof_td` 之外的调用方都读这一列）。
    """
    if df is None or not len(df) or "trading_day" not in df.columns:
        return df
    try:
        miss = pd.isna(df["trading_day"]).to_numpy()
    except (TypeError, ValueError):
        return df
    if not miss.any():
        return df
    out = df.copy()
    try:
        # 🔴 `.to_numpy()` 出来的是**只读视图**，直接赋值会 ValueError；
        # 必须 `.copy()`（2026-12-02 踩过一次，静默退化成「补不上」）。
        td = pd.to_datetime(out["trading_day"], errors="coerce").to_numpy().copy()
        # 兜底规则和 `strategies._trading_days()` 的**逐字一致**（整体 +6h 取日期）。
        # 不用 `tqdata.trading_days()`：它靠「帧里观察到的日盘」决定夜盘归属，
        # 帧尾那一截（次日日盘还没来）会退回当日历日，和 +6h 又差一天 —— 两个
        # 兜底各说各话，同一根 bar 在两处会被分到不同交易日。
        guess = (pd.DatetimeIndex(out.index)
                 + pd.Timedelta(hours=6)).normalize().to_numpy()
        td[miss] = guess[miss]
        out["trading_day"] = td
    except Exception:                        # noqa: BLE001 - 补不上就留给下游兜底
        return df
    return out


class PortfolioRunner:
    """行情 + 一组策略（+ 一个**可选**的账户）。

    纯 Python，不依赖 Qt —— 界面层用 QThread 包一层（见 `gui/portfolio_page.py`）。

    **行情和账户是两件事**（2026-11-20 重构）。行情走全局共享的
    `MarketFeed`（天勤 / CTP / 融航 三选一），账户只负责下单和查持仓：

    - 没接账户也能跑：信号照算、理论仓位照显示、台账照记，**一笔不发**。
      实盘账户日终要登出，策略不能跟着断 —— 7×24 靠的就是这一条。
    - 账户中途登录 / 登出不重启策略：走 `attach_account()` / `detach_account()`，
      槽位、K 线缓存、台账全保留。
    - 以前 `self.api` 一个对象兼着行情和交易，柜台账户（`simnow_7x24`）拿不到
      中金所行情时，策略「算不出信号」和「真的看空」在界面上长得一样。
    """

    def __init__(self, spec: AccountSpec | None = None,
                 chase: SStore.ChaseConfig | None = None,
                 monitor: SStore.MonitorConfig | None = None) -> None:
        # 账户可以为空：`spec` 表达的是「绑定了哪个户」，`api` 表达的是「现在
        # 连没连上」。两者分开之后，账户登出不会把策略一起带走。
        self.spec = spec
        self.chase = chase or SStore.load_chase()
        #: 监控器（一键对齐）多久重读一次账户。走 property，**改完立刻生效**
        self._monitor = monitor or SStore.load_monitor()
        # 监控器（一键对齐）多久重读一次账户。见 `MonitorConfig` / `wait()`
        self._acct_sec = max(1.0, min(60.0, float(
            getattr(self._monitor, "refresh_sec", 5) or 5)))
        # 上一次真的重读账户的时刻（单调钟）。0 = 还没读过，第一次立刻读
        self._acct_at = 0.0
        #: 交易连接（账户）。None = 没绑定 / 已登出 —— **策略照跑**。
        self.api = None
        #: 行情连接（全局共享，跨账户跨策略一份）。`start()` 里**先起它**。
        self.feed = None
        #: 上次用的行情源编号。切源后缓存的 serial 全失效，靠它发现并清缓存
        self._feed_gen = -1
        self.last_error = ""
        self._slots: dict[str, SlotState] = {}
        # 多品种：父 sid -> 子 sid 列表，子 sid -> 父 sid（反查），父 sid -> 父配置。
        # 一条 19 品种的策略在这里是 19 个槽位 + 1 条映射，界面上仍然是一行
        self._groups: dict[str, list[str]] = {}
        self._child_of: dict[str, str] = {}
        self._parents: dict[str, SStore.StrategyConfig] = {}
        # 截面策略的实盘状态机：父 sid -> CrossLive。它一篮子算一次权重，再把
        # 目标手数分给各条腿槽位；腿自己只管订阅、下单、追单（见 `_cross_refresh`）
        self._cross: dict[str, cross_live.CrossLive] = {}
        # 截面第一步 / 第二步的专用周期行情，按「自然日」缓存 —— 日线级的行情
        # 一天只变一次，没必要每根 bar 都把几十个品种的文件重读一遍
        self._xperiod: dict[tuple[str, str], tuple[object, dict]] = {}
        # 跨周期因子实例的行情（{品种: {周期: df}}），同样按自然日缓存
        self._xextra: dict[str, tuple[object, dict]] = {}
        # 机器学习实盘的信号缓存（后台线程，见 `MlSignals`）
        self._diag = LiveLog()
        self._profile_enabled = live_profile.enabled()
        self._jobs = {}
        self._signal_ready = threading.Event()
        self._history = {}
        self._history_tried = set()
        self._parallel = False
        self._ml = MlSignals(log=self._log, diag=self._diag)
        # 机器学习「只预测」快路径的预测器缓存：槽位键 -> ("ok", 预测器) 或
        # ("miss", None, 试过的时刻)。见 `_predictor_for`
        self._ml_pred: dict[str, tuple] = {}
        self._ml_miss: dict[str, str] = {}
        # 上面那张缓存是**跨线程**读的（信号在 worker 线程算，快路径缓存也可能
        # 在别处被填），要加锁。用 RLock 而不是 Lock：`_predictor_for` 里
        # 可能间接调到别处也拿这把锁的地方，普通 Lock 会死锁。
        self._lock = threading.RLock()
        self._klines: dict[str, object] = {}
        self._quotes: dict[str, object] = {}
        self._pos = None
        self._orders = None
        self._log_fn = None
        # 交易所对日内报单 / 撤单次数有硬上限，超了会限制交易。按账户按交易日数，
        # 落盘 —— 重启程序不清零，见 ttrade/daylimit.py
        self.limit = daylimit.DayLimit(
            self.spec.label() if self.spec is not None else BOOK_NO_ACCOUNT)
        self._halted = ""
        # 用户**主动**在界面上登出了账户（≠ 没接上 / 接入失败）。界面「刷新」
        # 会把「没接上」的账户接回来，但绝不能把用户明确登出的又偷偷登回去 ——
        # 靠这个标记分开。见 `detach_account()` / `snapshot()["user_detached"]`
        self._detached_by_user = False
        # 「一键对齐」发出的单放在这个槽位里。它只当在途单的容器，不参与信号：
        # 对齐是**一次性动作**，发完就交给追单，成交 / 撤完就结束。没有它的话，
        # 对齐的单没人记，`_rebalance` 下一 tick 看到仓位还没变又发一遍 ——
        # 一秒十几次 tick，一笔对齐能变成十几笔委托。
        self._align_slot = SlotState(cfg=SStore.StrategyConfig(
            sid="__align__", name="一键对齐", period="1d"))
        self._align_ts = 0.0
        # 已经为哪几笔委托写过「柜台没回委托回报」。每单只写一次，见 `_ack_note()`
        self._ack_warned: set[str] = set()
        # 上一次算出来的比对结果和它的时间戳。见 `MISMATCH_GAP`。
        self._mm_cache: list[dict] = []
        self._mm_ts = 0.0
        # 每个不一致合约「第一次看到它不一致」的时刻，以及已经抱怨过没有。
        # 只用来写 `[MM]` 诊断行，见 `MM_LOG_SEC`
        self._mm_since: dict[str, float] = {}
        self._mm_logged: set[str] = set()
        # 「账户持仓一直没读回来」这件事开始于什么时候，以及上次抱怨的时刻。
        # 见 `_pos_note()`
        self._pos_blind_at = 0.0
        self._pos_warned = 0.0
        # 上一次重挂持仓引用的时刻。见 `POS_ANCHOR_SEC` / `_reanchor()`
        self._pos_ts = 0.0
        # 同合约调仓串行化闸门：合约 -> (发单前的(多,空), 最近一次发单/追单活动时刻)。
        # 见 `SYM_SETTLE_SEC` / `_sym_busy()` / `_arm_sym_gate()`
        self._sym_gate: dict[str, tuple[tuple[int, int], float]] = {}
        # 界面想看的实时 K 线。放这里而不是让界面直接读 `_klines`：那是天勤的
        # 活引用，只有 worker 线程能动，跨线程读会撞上它正在被写的时刻。
        self._want: list[str] = []
        # 已经补过历史的 (品种, 交易所, 源周期)。一台机器开着几十条策略时，
        # 同一个品种会被好几条共享，补一次就够了 —— 每补一次都要写一次库
        self._topped: set[tuple[str, str, str]] = set()
        # (品种, 交易所, 源周期) -> 上次尝试的时刻。见 `TOP_RETRY`
        self._top_try: dict[tuple[str, str, str], float] = {}
        # 每轮 tick 允许多少次补库 IO，见 `TOPUP_PER_TICK`
        self._topup_left = TOPUP_PER_TICK
        #: 当前行情源是不是天勤。柜台源（CTP / 融航）要额外挂基础行情（天勤）补历史，
        #: 这个标记在 `_subscribe()` 里维护，`_base_segment()` 靠它分流。
        self._feed_is_tq = True
        # (品种_交易所@周期) -> 上次真去订阅/维护的时刻。日线截面腿按
        # `DAILY_CROSS_POLL_SEC` 节流，中间 tick 只读活引用，不重复 IO
        self._sub_at: dict[str, float] = {}
        # 截面策略上次真正跑过 `_cross_step` 的时刻，用于轮转（见 `_cross_refresh`）
        self._cross_last: dict[str, float] = {}
        # 上次失败的原因。同样的原因只打一条日志，不然每 2 秒刷一行
        self._top_err: dict[tuple[str, str, str], str] = {}
        # 算信号用的前复权基准，(品种_交易所@周期) -> qfq 历史。实盘必须和回测
        # 同一份复权口径（见 `_signal_frame`）。主连换月时失效重载。
        self._qfq_base: dict[str, pd.DataFrame] = {}
        self._live_frame_prefix = {}
        # 读 `_qfq_base` 那一刻库文件的 mtime。**库变了就整份重读** —— 用户
        # 「数据管理」补完历史，实盘不该还要重启一次才用上新数据；而补库往往
        # 只是覆盖了库尾的几根（行数不变），靠「库尾比手上这份新」是判不出来的
        self._qfq_stamp: float = 0.0
        self._qfq_stamp_at: float = 0.0
        # K 线缺交易日的提示（键同 `_qfq_base`），同样的原因只记一次
        self._gap_note: dict[str, str] = {}
        self._aux_warned: set[str] = set()
        # 实盘数据就绪检查：每个品种用到的衍生源、上次检查结果、日内现算器。
        # 检查每小时一次就够（联网补数是分钟级），不跟着 0.4 秒的 tick 跑。
        self._data_need: dict[str, dict[str, bool]] = {}
        self._data_checked: dict[str, float] = {}
        self._live_aux: dict[str, live_data.LiveAux] = {}
        # 因子被剔除只提示一次（按 sid 去重），理由见 `_note_dropped`
        self._factor_warned: set[str] = set()
        # 已经落过盘的槽位错误：(sid, 错误原文)。见 `snapshot`
        self._err_logged: set[tuple] = set()
        # 每槽位「上一次记过的状态说明」。同一条说明只记一次 —— 每 tick 都刷会把
        # 日志淹掉，而这类说明（行情没就绪 / 历史不够）恰恰要让人一眼看到
        self._notes: dict[str, str] = {}

    # ---- 生命周期 ----

    def on_log(self, fn) -> None:
        self._log_fn = fn

    def _log(self, msg: str) -> None:
        if self._log_fn is not None:
            try:
                self._log_fn(msg)
            except Exception:  # noqa: BLE001
                pass

    def _diagw(self, tag: str, msg: str) -> None:
        """落盘诊断日志，**带账户标签**。

        🔴 为什么必须带（2026-11-23 那次）：一个组合可以同时连好几个账户，
        每个账户一个 `PortfolioRunner`、各写各的 —— 但落的是**同一个**
        `live.log`，两个线程的行会交错。那天排查「一键对齐只发了几笔」，日志里
        `ALIGN` 行和 `ORD` 行错开一位，同一个合约还出现两遍（两个账户各一遍），
        完全分不清哪条属于谁，白猜了半小时。带上账户名之后一眼就能按账户切开。
        """
        diag = getattr(self, "_diag", None)
        if diag is None:
            return
        lab = ""
        try:
            lab = self.spec.label() if self.spec is not None else ""
        except Exception:  # noqa: BLE001 - 标签取不到就别带，日志不能因此丢
            lab = ""
        diag.write(tag, f"[{lab}] {msg}" if lab else msg)

    def _note_once(self, st: SlotState, msg: str) -> None:
        """同一条状态说明只记一次，并挂到 `st.last_action` 上让界面看得到。

        2026-11-20 那次「盘中出了信号、重载后消失」里，`_refresh_signal` 和
        `_signal` 各有一处**静默 return** —— 行情订不上 / 历史不够时界面显示的是
        上一次算出的目标，和「策略真的看空」长得一模一样，日志里一条线索都没有。
        """
        if self._notes.get(st.cfg.sid) == msg:
            return
        self._notes[st.cfg.sid] = msg
        st.last_action = msg
        self._log(f"{st.title()}：{msg}")

    # 用到这几类因子的策略，启动前要把衍生快照补到最新
    _AUX_PREFIXES = ("roll_", "iv_", "near_oi", "pcr")

    def _aux_keys(self, st: SlotState) -> list[str]:
        """这条策略自己以及它引用的参考策略，一共用到哪些因子键。"""
        keys = list(st.cfg.factor_keys or [])
        if getattr(st.cfg, "strategy_filter_sid", ""):
            try:
                ref = sfilter.resolve_ref(st.cfg, st.cfg.key(), st.cfg.period)
                if ref is not None:
                    keys.extend(list(getattr(ref, "factor_keys", None) or []))
            except Exception:                       # noqa: BLE001 - 启动时缺库不拦
                pass
        return keys

    def _uses_aux(self) -> bool:
        for st in self._slots.values():
            # 「规则 + 因子过滤」的因子同样要衍生列，不能只看 factor 族
            # 截面策略的排名因子同样可能是 roll_* / iv_* / pcr（库里那几条
            # 「有色 / 化工截面对冲」就是），漏掉它会在衍生快照落后时照样
            # 开仓，而回测吃的是补到最新的那份
            uses = st.cfg.family in ("factor", "cross") or (
                st.cfg.family == "rule" and bool(
                    st.cfg.factor_mode or ""
                    or getattr(st.cfg, "strategy_filter_sid", "")))
            if uses:
                for k in self._aux_keys(st):
                    if k.startswith(self._AUX_PREFIXES):
                        return True
        return False

    def _aux_recent(self) -> bool:
        """快照都够新吗？只要有一个品种落后就返回 False。

        没有这道检查的话，每天第一次启动都要跑一遍 `update_futures` ——
        94 个品种逐个请求，实测 125 秒，哪怕一根新数据都没有。判据用自然日差
        而不是交易日历：差 <= 3 天覆盖周末，节假日会多跑一次（无害）。
        """
        try:
            from datetime import date

            from ttrade.auxdata import _default_dir, load_curve

            aux_dir = _default_dir()
            for st in self._slots.values():
                c = load_curve(aux_dir, st.cfg.symbol, st.cfg.exchange)
                if c.empty:
                    continue
                gap = (date.today() - pd.Timestamp(c.index[-1]).date()).days
                if gap > 3:
                    return False
            return True
        except Exception:  # noqa: BLE001
            return False                # 判不了就按「落后」处理，宁可多补一次

    def _ensure_aux(self) -> None:
        """启动前把展期 / IV 的日频快照补到最新。

        这两个因子在分钟线上只能用「上一个交易日」的收盘快照 —— 回测和实盘
        同一个口径，盘中实时算反而是另一种量。但快照本身得有人去下：用户几天
        没开程序，它就停在几天前，实盘拿着上周的期限结构算信号，有值但是死的。

        **只在用到这些因子时才补**：没勾展期的策略不该为它白等几十秒。
        补失败不拦启动 —— Tushare 挂了也得能交易，退回本地快照就是。
        """
        if not self._uses_aux():
            return
        if self._aux_recent():
            return                      # 已经是最新的，别每天白跑两分钟
        # 补数本身要几分钟（日线 94 个品种 + 展期 / 期权逐日横截面），在后台
        # 线程做。`live_data.SupplementThread` 按品种去重、10 分钟内不重复跑，
        # 所以这里的启动检查和 `_ensure_live_data` 的运行时检查不会打起来。
        worker = live_data.SupplementThread.get()
        for st in self._slots.values():
            uses = st.cfg.family in ("factor", "cross") or (
                st.cfg.family == "rule" and bool(
                    st.cfg.factor_mode or ""
                    or getattr(st.cfg, "strategy_filter_sid", "")))
            if not uses:
                continue
            need = live_data.needed_aux(st.cfg.period, self._aux_keys(st))
            need["price"] = True
            worker.submit(st.cfg.symbol, st.cfg.exchange, need, log=self._log)
        self._log("日线 / 展期 / 期权数据落后，已转后台补齐"
                  "（补好自动生效，不用重启）")

    # ---- 监控设置（一键对齐的刷新周期） ----

    @property
    def monitor(self) -> "SStore.MonitorConfig":
        """界面「监控设置」里的那份配置（`refresh_sec` = 账户重读周期）。"""
        return self._monitor

    @monitor.setter
    def monitor(self, cfg) -> None:
        """改完**立刻生效**，不用重启策略。

        界面那边是 `setattr(runner, "monitor", cfg)`（见 `PortfolioController.
        set_chase` 的同一套写法），所以节流用的 `_acct_sec` 必须在这里一起换 ——
        只换 `_monitor` 的话用户改完看不到任何变化，会以为按钮坏了。
        """
        self._monitor = cfg
        try:
            self._acct_sec = max(1.0, min(60.0, float(
                getattr(cfg, "refresh_sec", 5) or 5)))
        except (TypeError, ValueError):
            self._acct_sec = 5.0

    def start(self) -> None:
        """起行情 → 起账户（可选）。**行情失败不该挡住策略**。

        顺序不能反：以前先连账户再补数据、再算信号，账户连不上整个 runner 就
        没有 `api`，`wait()` / `tick()` 直接 return —— 策略变成账户的附属品。
        """
        # 行情是全局共享的那一条，程序打开就连上（`MarketFeed.get()` 首次即连）
        if self.feed is None:
            self.feed = MarketFeed.get()
            self._feed_gen = self.feed.generation
            if not self.feed.ready:
                self._log(f"行情源未连上（{self.feed.error or '原因不明'}）："
                          "先按最后一根已完成的 bar 算信号，不进新仓")
        # 由 tick 非阻塞投递订阅、分批读库，首屏与账户不等整组预热。
        self._parallel = live_compute.SIGNALS is not None
        if not self._parallel:
            self._prefetch_all()
        # 衍生数据（展期 / 期权）是**策略的输入**，跟有没有账户无关：不接账户
        # 也要算因子。但补齐很慢 —— 2026-11-20 实测 `_ensure_aux()` **15.1 秒**，
        # 放在 `start()` 里同步跑，「启动全部」时界面会僵在那儿。
        # 改后台：策略先用本地快照算信号，补齐了下一根 bar 自然用新值。
        threading.Thread(target=self._aux_bg, daemon=True,
                         name="aux-warm").start()
        # 策略加载阶段绝不创建账户连接。这里只借用账户页 / 交易页已经显式
        # 登录并登记的会话；没有现成会话就只运行信号，等待 attach_account。
        if self.spec is not None:
            try:
                if not self._connect_account(existing_only=True):
                    note = (f"账户未连接：{self.spec.label()}；策略只算信号，"
                            "请在账户透视或交易页登录后刷新/接入")
                    self._log(note)
                    self._diagw("ACC", note)
            except Exception as exc:  # noqa: BLE001
                self.last_error = f"{type(exc).__name__}: {exc}"
                self._log(f"账户未接入：{self.last_error}（策略继续运行，不下单）")
                self._diagw("ACC", f"账户未接入：{self.last_error}"
                            "（策略继续运行，不下单；界面点「刷新」会再试一次）")
        else:
            self._log("未绑定账户：只算信号、不报单（可在交易页随时接入）")
            self._diagw("ACC", "未绑定账户：只算信号、不报单")

    def _aux_bg(self) -> None:
        """后台补衍生数据。多个 runner 同时起时只让一个去补，其余直接跳过。

        `_ensure_aux()` 实测 15.1 秒（要读 9 个品种的展期 / 期权快照并补缺失
        交易日）。几个账户一起启动就并发写同一个库，DuckDB 是单写者，会互相
        卡住 —— 所以用一把**非阻塞**的锁，抢到就补，抢不到说明别人正在补。
        """
        if not _AUX_LOCK.acquire(blocking=False):
            return
        try:
            self._ensure_aux()
        except Exception as exc:  # noqa: BLE001
            self._log(f"衍生数据检查失败（{type(exc).__name__}: {exc}），先用本地快照")
        finally:
            _AUX_LOCK.release()

    def _connect_account(self, *, existing_only: bool = False) -> bool:
        """绑定已登录账户；策略启动只复用，显式接入可按页面操作连接。"""
        # 先体检账户：配错的（缺账号密码、柜台+A股）到下面连的时候才炸，而那时候
        # `_ensure_aux()` 已经补了几分钟数据。理由见 `require_live_account()`
        require_live_account(self.spec)
        backend = getattr(self.spec, "backend", "tq")

        if existing_only:
            hub = hubreg.peek(backend, self.spec)
            if hub is None or not hubreg.is_reusable(hub):
                return False
        else:
            hub = None

        if backend == "tq":
            from ttrade.tqlive import LiveHub

            # 🔴 **借交易页已经连上的那条天勤会话**（`ttrade/hubreg.py`，
            # 2026-11-24 用户要求）。以前这里自己 `TqApi(TqAccount(...))` 登一条：
            # 同一个天勤账户在系统里挂了两条会话，而天勤是**按会话推送**持仓 /
            # 委托 / 成交的 ⇒ 交易页下的单在组合页那条会话里根本不出现，
            # 用户看到的就是「一键对齐发了一堆委托，监控器上的差额一次都没变」。
            #
            # `LiveHub` 现在自带一条泵线程（独占 `wait_update`），并且实现
            # `get_position` / `get_order` / `insert_order` / `cancel_order`
            # 这几个 `TqApi` 同名方法，所以下面的代码一行都不用改。
            # `start()` 是幂等的：借到别人已经登好的会话时立刻返回，不会二次登录。
            if hub is None:
                hub = hubreg.acquire("tq", [self.spec], lambda: LiveHub([self.spec]))
            try:
                hub.start()
            except Exception:
                # 借到手却没连上：把引用还回去，否则注册表里留一条 refs 卡住的
                # 僵尸，交易页那条会话再也关不掉
                if hubreg.release(hub):
                    hub.close()
                raise
            self.api = hub
            self._shared_tq = hubreg.refs(hub) > 1
        else:
            if hub is None:
                self.api = self._broker_api(backend)
            else:
                from ttrade.broker_api import BrokerApi
                hubreg.retain(hub)
                try:
                    self.api = BrokerApi(self.spec, feed=backend, log=self._log, hub=hub)
                    self.api.start()
                except Exception:
                    if hubreg.release(hub):
                        hub.close()
                    raise
        self._pos = self.api.get_position()
        self._orders = self.api.get_order()
        if backend == "tq":
            self._log(f"账户已连接：{self.spec.label()}"
                      + ("（复用交易页已连的天勤会话，持仓/委托是同一份）"
                         if getattr(self, "_shared_tq", False) else ""))
        else:
            self._log(f"账户已连接：{self.spec.label()}"
                      f"（行情走 {self._feed_label()}，历史行情读本地天勤数据）")
        # 🔴 账户接上 / 断开是**最该留痕**的一件事，但 `_log()` 只进界面那块
        # 文本框，关窗就没了 —— 2026-11-23 用户报「登出再登录后监控器还说未登录」，
        # live.log 里一条接/脱记录都没有，只能靠猜。所以这里同时落一行 `[ACC]`。
        self._diagw("ACC", "账户已连接："
                    + (self.spec.label() if self.spec is not None else "（未命名）"))
        self._detached_by_user = False
        self._sweep_orders()
        return True

    def _warm_qfq(self) -> None:
        """Pump bounded history reads. Workers never write a runner cache."""
        self._refresh_db_stamp()
        for key, (future, stamp) in list(self._history.items()):
            if not future.done():
                continue
            del self._history[key]
            if stamp != self._qfq_stamp:
                continue
            self._history_tried.add(key)
            try:
                df = future.result()
                if df is not None and not df.empty:
                    self._qfq_base.setdefault(key, df)
            except Exception as exc:
                self._log(f"{key} 预读失败，按原路径重试：{exc}")
        # Prefer symbols with a live bar; other symbols may warm in spare capacity.
        for st in sorted(self._slots.values(),
                         key=lambda s: (not s.based,
                                        self._klines.get(self._skey(s.cfg)) is None)):
            if len(self._history) >= live_compute.HISTORY.size:
                break
            if not st.running or (st.based and not st.due_since):
                continue
            cfg = st.cfg
            key = self._skey(cfg)
            if key in self._qfq_base or key in self._history or key in self._history_tried:
                continue
            future = live_compute.HISTORY.submit(live_compute.read_history,
                                                  cfg.symbol, cfg.exchange, cfg.period)
            if future is None:
                break
            self._history[key] = future, self._qfq_stamp

    def _warming(self, st):
        key = self._skey(st.cfg)
        return key not in self._qfq_base and key not in self._history_tried

    def _discard_job(self, sid, reason):
        job = getattr(self, "_jobs", {}).pop(sid, None)
        if job is not None:
            if job.future is not None:
                job.future.cancel()
            if self._profile_enabled:
                live_profile.emit("discard", runner=id(self), sid=sid, reason=reason)

    def _prefetch_all(self) -> None:
        """把本 runner 下所有槽位的 (合约, 周期) 一次性预订阅。失败静默 —— 只是慢。"""
        try:
            from ttrade import tqsdk_symbols as TS
            from ttrade.tqfetch import PERIOD_SEC

            jobs = []
            for st in list(getattr(self, "_slots", {}).values()):
                cfg = getattr(st, "cfg", None)
                if cfg is None:
                    continue
                dur = PERIOD_SEC.get(str(getattr(cfg, "period", "") or ""))
                if not dur:
                    continue            # 2h/4h 这类合成周期不预订阅
                sym = str(getattr(cfg, "symbol", "") or "")
                ex = str(getattr(cfg, "exchange", "") or "")
                if not sym or not ex:
                    continue
                jobs.append((TS.main_symbol(sym, ex), int(dur), 3000))
            if not jobs or not hasattr(self.feed, "prefetch"):
                return
            ok = self.feed.prefetch(jobs, timeout=25.0)
            n = sum(1 for v in ok.values() if v)
            self._log(f"行情预订阅：{n}/{len(ok)} 个品种已就绪")
        except Exception as exc:                     # noqa: BLE001
            self._log(f"行情预订阅失败（不影响运行）：{type(exc).__name__}: {exc}")

    def _feed_label(self) -> str:
        try:
            return BACKEND_LABELS.get(self.feed.source, self.feed.source)
        except Exception:  # noqa: BLE001
            return "行情源"

    # ---- 账户的接 / 脱（策略不中断） ----

    @property
    def account_ready(self) -> bool:
        return self.api is not None and self._pos is not None

    def attach_account(self, spec) -> bool:
        """接入 / 切换账户。**策略不停、K 线缓存不清、台账不动。**

        返回是否连上；连不上时策略继续跑（只是不发单），界面上账户状态显示未连。
        """
        if self.api is not None:
            self.detach_account()
        old = self.spec
        self.spec = spec
        self.limit = daylimit.DayLimit(spec.label() if spec is not None
                                       else "未接账户")
        try:
            if not self._connect_account(existing_only=True):
                raise RuntimeError("账户尚未在账户透视和交易页登录；策略保持只算信号")
            return True
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"{type(exc).__name__}: {exc}"
            self._log(f"接入账户失败：{self.last_error}（策略继续运行，不下单）")
            self._diagw("ACC", f"接入账户失败：{self.last_error}（策略继续运行，不下单）")
            self.api = None
            self._pos = self._orders = None
            if old is not None:
                self.spec = old
            return False

    def detach_account(self) -> None:
        """登出账户。**策略继续运行**，信号 / 理论仓位 / 台账全部保留。

        在途单先撤：账户登出之后撤单接口就没了，那几笔会一直挂在交易所。
        """
        api, self.api = self.api, None
        # 用户主动登出 ≠ 没接上。界面「刷新」会自动把**没接上**的账户接回来，
        # 但绝不能把用户明确登出的账户又偷偷登回去 —— 所以这个标记必须有
        self._detached_by_user = True
        self._pos = self._orders = None
        for st in list(self._slots.values()) + [self._align_slot]:
            try:
                self._cancel_all(st)
            except Exception:  # noqa: BLE001
                st.pending.clear()
        if api is not None:
            try:
                api.close()
            except Exception:  # noqa: BLE001
                pass
            self._log("账户已登出：策略继续运行（只算信号，不下单）")
            self._diagw("ACC", "账户已登出（用户主动）：策略继续运行，只算信号")

    def _broker_api(self, backend: str):
        """柜台账户的执行层：实时行情 + 下单走柜台，历史走本地天勤数据。"""
        from ttrade.broker_api import BrokerApi

        api = BrokerApi(self.spec, feed=backend, log=self._log)
        api.start()
        return api

    def _sweep_orders(self) -> None:
        """撤掉上一次运行留下、还挂着的委托。

        程序被强杀（或直接关机）时 `close()` 跑不到，限价单会一直挂在交易所。
        下次打开账户，用户什么都没点，委托却在成交 —— 那其实是上一次留下的，
        看着就像「不点按钮它自己在下单」。

        只撤**本程序自己下过**的单（order_id 记在 `live_orders.json`），
        快期客户端里手点的委托不在名单里，不会被误伤。
        """
        ids = orderbook.load(self._book_key)
        if not ids:
            return
        if getattr(self.spec, "backend", "tq") != "tq":
            # 柜台的历史委托是**登录后异步补查**的（`CtpHub._query_hist()`，
            # 每秒一拍、和资金/持仓轮着来），跑到这里时往往还没查回来 ——
            # 下面那圈会一笔都撤不到。这不是「柜台不支持」，是「还没轮到」，
            # 提示要照着实际情况写，别让用户以为只能手工撤。
            self._log(
                "柜台的当日委托正在补查（登录后约几秒）。上一次运行遗留的挂单"
                "若仍然挂着，稍后在「账户透视和交易」页对着委托列表撤掉，"
                "或者重启一次让程序自己撤")
        n = 0
        for oid in ids:
            o = self._orders.get(oid) if self._orders is not None else None
            if o is None or getattr(o, "status", "") != "ALIVE":
                continue
            try:
                self.api.cancel_order(o)
                n += 1
            except Exception:  # noqa: BLE001
                pass
        orderbook.clear(self._book_key)
        if n:
            self._log(f"撤掉上次遗留的 {n} 笔委托（程序上次没有正常退出）")

    def close(self) -> None:
        for sid in list(getattr(self, "_jobs", {})):
            self._discard_job(sid, "close")
        for future, _ in getattr(self, "_history", {}).values():
            future.cancel()
        getattr(self, "_history", {}).clear()
        # 退之前把在途单撤掉。程序都退出了还留着限价单，等于「没人管的仓位」：
        # 下次打开账户，用户没点任何按钮，委托却照样成交 —— 那其实就是上一次
        # 留下的单。强杀时这一段跑不到，靠下次启动的 `_sweep_orders()` 兜底。
        if self.api is not None:
            for st in list(self._slots.values()) + [self._align_slot]:
                try:
                    self._cancel_all(st)
                except Exception:  # noqa: BLE001
                    st.pending.clear()
        api, self.api = self.api, None
        self._klines.clear()
        self._quotes.clear()
        self._pos = self._orders = None
        # **行情源不关**：它是全局共享的一条连接（`MarketFeed` 单例），关掉
        # 正在跑的另一组策略 / 账户透视页会一起断
        for st in self._slots.values():
            st.running = False
            st.pending.clear()
            st.retired.clear()
        self._align_slot.pending.clear()
        # 机器学习那条后台线程也要收掉，否则关掉账户之后它还在算，白烧一个核
        try:
            self._ml.stop()
        except Exception:  # noqa: BLE001
            pass
        if api is not None:
            try:
                api.close()
            except Exception:  # noqa: BLE001
                pass

    @property
    def alive(self) -> bool:
        """runner 在不在跑。判据是**行情**，不是账户 —— 账户登出策略仍在运行。"""
        return self.feed is not None

    # ---- 槽位管理 ----

    def children_of(self, cfg: SStore.StrategyConfig) -> list:
        """把一条多品种配置拆成「一个品种一份」。

        两种拆法，**目标从哪来完全不同**：

        - 规则 / 因子族：每条腿自己算自己的信号，本金按品种数均分。
        - 截面族：腿**不算信号**，目标手数由父级 `CrossLive` 按一篮子权重统一下发
          （`_cross_refresh`）。所以本金**不折** —— 权重本身就是「占这份本金的
          比例」（Σ|w| = 资金比例 ÷ 保证金率 = 杠杆），折成 1/N 再乘就是
          把杠杆又除回来。拆成腿只是为了复用那套已经验过的单合约下单 / 追单 /
          账本 / 换月状态机，不是为了各算各的。
        """
        keys = [k for k in (getattr(cfg, "symbols", None) or []) if k]
        if len(keys) < 2:
            return []
        is_cross = getattr(cfg, "family", "") == "cross"
        n = len(keys)
        out = []
        for k in keys:
            sym, ex = replay.split_key(k, cfg.market)
            one = cfg.clone(symbol=sym, exchange=ex,
                            multi_symbols=[], cross_symbols=[])
            one.sid = f"{cfg.sid}{GROUP_SEP}{k}"
            if is_cross:
                # 截面：权重已经按整份本金归一过了，腿上必须拿到完整本金
                one.principal = float(cfg.principal or 0)
                out.append(one)
                continue
            # 资金按品种数均分。组合回测里每个品种各占一份账户、再把净值等权
            # 平均，换算到一个真实账户上就是「每个品种只分到 1/N 的钱」。
            # 不拆的话 19 个品种各按 30% 满仓，实际敞口是配置的 19 倍
            # 口径收在 `per_symbol_principal()` 里，回测那边读同一个函数，
            # 免得实盘除以 N、回测不除，同一份配置两边差 N 倍
            one.principal = cfg.per_symbol_principal(n)
            out.append(one)
        return out

    @uitrace.timed(name="_note_frame_trade")
    def _note_frame_trade(self, st, sig=None) -> None:
        """从**策略自己算出的 signal 序列**切出「今天这个交易日最后一笔是开还是平」。

        为什么要有这个（2026-12-11 用户：「real_legs 是记录实时的，重启后去取回测
        末态的」）：`real_legs` 只记本进程发出去的单，一重启就空；而策略列表的
        颜色要表达「今天这条动过没有」，重启后同样要准。signal 序列每根 bar 都由
        `_signal()` 用**全帧**算出来（规则 `run_strategy` / 因子
        `run_factor_strategy` / 规则+过滤 `run_rule_with_filter`），所以它天生
        就是「回测末态」，一启动第一根就有值，不额外算一遍、也不落盘。

        🔴 2026-12-11 真凶：早先这一版收的是**行情帧** `df`，读 `df["signal"]` ——
        行情帧只有 OHLCV + 衍生列，`signal` 列根本不存在 ⇒ 每次都在第一道闸门
        返回空 ⇒ **整页策略名一个颜色都没有**（用户现场：32 条策略全白）。
        应改成由 `_signal()` 把 signal 序列**递进来**。

        判据（和 `_rebalance` 的语义一致）：`signal` 从上一根**变了**就是一次
        调仓。
          · 变成 0        → 平仓（close）
          · 由 0 变非 0   → 开仓（open）
          · 由负变正/由正变负 → 反手，先平后开，**算开仓**（open）

        **只看今天这个交易日**（`_day_td`，与当日盈亏同一口径）：昨天的信号变化
        不算 —— 用户明确「有昨日持仓的都不算」。但**今天第一根要跟上一天末根比**
        （T 根收盘出信号、T+1 开盘成交），否则「今天开盘那一笔平仓」会被漏掉。

        `sig=None`（机器学习没有序列，只有末根预测值 / 本轮没算信号）⇒ 不乱猜，
        保留上一份；跨交易日则作废。
        """
        try:
            td = str(self._day_td(st) or "")
            if not td:
                st.frame_trade = ""
                st.frame_trade_td = ""
                return
            if sig is None or not len(sig) or not hasattr(sig, "index"):
                if st.frame_trade_td and st.frame_trade_td != td:
                    st.frame_trade = ""      # 换交易日：昨天的不算
                    st.frame_trade_td = ""
                return
            idx = pd.DatetimeIndex(sig.index)
            # 🔴 颜色只跟「信号变了」有关（2026-12-14 用户定调）：
            # 「标注颜色的动作应该只在信号改变时候动作，没有必要每个刷新都去判断」。
            #
            # 同一根 bar 上 `_signal()` 会被反复调用（引擎 tick 0.8 秒一拍，一个
            # 交易日就上百拍），而 signal 序列一个数都没变 ⇒ 颜色必然不变。
            # 指纹取 (根数, 末根时间, 末值, 交易日)，四项全等就**整段跳过**，
            # 连切片都不做。
            #
            # 末值也算进指纹：同一根 bar 内 signal 若被修正（活 bar 还没切掉的那种
            # 情况），末值变了指纹就变，照样重算 —— 不会因为「bar 没换」而把颜色
            # 停在旧值上。
            try:
                _last = sig.iloc[-1] if hasattr(sig, "iloc") else sig[-1]
                _last = None if pd.isna(_last) else float(_last)
                _key = (len(idx), int(idx[-1].value), _last, td)
            except Exception:                        # noqa: BLE001 - 取不到就不缓存
                _key = None
            if _key is not None:
                if _key == getattr(st, "_ft_key", None):
                    return
                st._ft_key = _key
            if len(idx) and int(idx[-1].year) < 1990:
                # 索引不是时间（纳秒/秒级整数被当成了 1970）⇒ 宁可不涂色，
                # 也不要按错误的日子给名字上色
                st.frame_trade = ""
                st.frame_trade_td = td
                return
            # 只看尾巴：今天最多几百根（1m 一天 345 根），26 万根全量 normalize
            # 没必要 —— 这个函数在新 bar 上每条策略都要跑一次
            k = min(len(idx), 1200)
            idx = idx[-k:]
            # 🔴 两处都是 2026-12-14 实测出来的热锅（用户「启动工作区卡顿」）：
            #   ① `pd.Series(sig)` 会把**整条** signal（26 万根）复制一遍，
            #      再看尾巴。序列本身就在内存里，切片是视图，别复制整份。
            #   ② `[j for j in ... if idx[j].normalize() == want]` 是 Python 循环里
            #      逐根 normalize()，1200 次要 20~30ms。`DatetimeIndex.normalize()`
            #      一次算完整列（C 层）。
            # 这两条合起来是每条策略 34ms、84 条策略**每拍 2.8 秒**，全花在给策略名
            # 上色上（`uitrace` 日志实测：`_note_frame_trade` 84 次 / 累计 2837ms）。
            raw = sig.iloc[-k:] if hasattr(sig, "iloc") else sig[-k:]
            vals = pd.to_numeric(pd.Series(raw), errors="coerce").to_numpy()
            want = pd.Timestamp(td).normalize()
            days = idx.normalize()               # 整列一次算完
            sel = (days == want).nonzero()[0].tolist()
            if not sel:
                # 自然日对不上只有一种**合法**情形：夜盘。21:00 那根的自然日
                # 还是今天，交易日已经是次日 ⇒ 只取末根自然日里 18:00 之后的段。
                #
                # 🔴 别退回「末根整天」（2026-12-11）：日线策略的 kl 末根是
                # 今天那根**还在走的**活 bar，而 `_signal` 的 df 已切掉它 ⇒
                # signal 序列只到昨天。那时如果按「末根自然日」切，就会把
                # **昨天**的开/平算到今天头上 —— 正是用户说的
                # 「有昨日持仓的都不算」。
                if idx[-1].hour >= 18:
                    last = idx[-1].normalize()
                    mask = (days == last) & (idx.hour >= 18)
                    sel = mask.nonzero()[0].tolist()
                else:
                    # 今天还没有可用 bar（活 bar 被切掉 / 断流）⇒ 今天没交易
                    st.frame_trade = ""
                    st.frame_trade_td = td
                    return
            if not sel:
                st.frame_trade = ""
                st.frame_trade_td = td
                return
            # 起点取「今天第一根的前一根」：那根收盘的信号在今天第一根开盘成交，
            # 漏掉它就看不到「今天开盘平/开」这一笔
            j0 = sel[0]
            start = j0 - 1 if j0 > 0 else j0
            kind = ""
            prev = vals[start]
            for j in range(start + 1, len(idx)):
                cur = vals[j]
                if pd.isna(cur):
                    continue
                if not pd.isna(prev) and cur != prev:
                    kind = "close" if cur == 0 else "open"
                prev = cur
            st.frame_trade = kind
            st.frame_trade_td = td
        except Exception:                            # noqa: BLE001
            st.frame_trade = ""
            st.frame_trade_td = ""

    def _note_target_trade(self, st, old: int) -> None:
        """`target`（**理论仓**）今天变过就记一笔开/平，给策略列表的颜色用。

        为什么要它（2026-12-11 用户）：「今天只发过平仓单，不是应该记录为橙色吗？」
        —— 对，但要按**理论**记、不能读发单流水（发单不可重现）。`target` 正好是
        纯理论：`_refresh_signal` 由加载的行情 + 策略自己算出来的。它比 signal 列
        多覆盖三种动作：

        - **K 线内止损/离场**（`_ib_on` 那一族）：signal 列不变，只有 `target` 归零；
        - **换月平老合约**：`_rebalance` 对 `retired` 发 `-have`，理论仓同时归零；
        - **手数变化**（ATR / 资金变了）：target 数量变，也算一次调仓。

        判据（和 `_note_order_close` 同口径）：
          · 归零或同向减仓 ⇒ `close`
          · 加仓 / 反向（先平后开）⇒ `open`

        **加载首轮不记**（调用方用 `st.based` 把闸门关上）：那一下 target 是从 0
        摆成「回测末态」，不是今天的交易，记了就是满屏绿色。
        """
        try:
            new = int(getattr(st, "target", 0) or 0)
            old = int(old or 0)
            if new == old:
                return
            td = str(self._day_td(st) or "")
            if not td:
                return
            if str(getattr(st, "tgt_trade_td", "") or "") != td:
                st.tgt_trade_td = td
                st.tgt_trade = ""
            closing = (new == 0) or (old != 0 and (new > 0) == (old > 0)
                                     and abs(new) < abs(old))
            st.tgt_trade = "close" if closing else "open"
        except Exception:                            # noqa: BLE001
            pass

    @uitrace.timed(name="_today_trade_from_frame")
    def _today_trade_from_frame(self, st) -> str:
        """今天这个交易日，这条策略最后一笔是开还是平；今天没交易返回 `""`
        （界面保持原名颜色）。

        🔴 **纯理论口径**（2026-12-11 用户第二次定调）：
        「本程序发单事实记录 …… 可以记录，用于复盘对账、查找实盘发单 bug，
        但是不能作为实盘引擎实时交易的决策依据。」

        颜色是「策略今天理论上开/平过」，两个来源都是纯理论：
        ① `st.tgt_trade`：本进程内 `target`（理论仓）今天最后一次变化 —— 能覆盖
           K 线内止损、换月平老合约（用户：「只发过平仓单不是该橙色吗」，平仓
           在理论上一定伴随 target 变化）；
        ② `st.frame_trade`：策略 signal 序列切出来的今天最后一笔 —— 重启后仍有值
           （`_seed_theo` 会把 target 摆成末态，但那一摆不算交易，所以 ① 会空）。
        ① 优先，② 兜底。

        **绝不读发单流水**（`real_legs` / 委托 / 成交）：拒单、延迟、追单多一发都会
        改颜色，事实一污染，颜色就不能用来判断策略本身对不对了。

        只认**当前交易日**：用户明确「有昨日持仓的都不算」。
        """
        try:
            td = str(self._day_td(st) or "")
            if not td:
                return ""
            if str(getattr(st, "tgt_trade_td", "") or "") == td:
                k = str(getattr(st, "tgt_trade", "") or "")
                if k in ("open", "close"):
                    return k
            if str(getattr(st, "frame_trade_td", "") or "") == td:
                k = str(getattr(st, "frame_trade", "") or "")
                if k in ("open", "close"):
                    return k
            return ""
        except Exception:                            # noqa: BLE001
            return ""

    def _order_account_key(self) -> str:
        """委托账本（`orderbook`）里用的账户键 = 账户名，和委托表 `account` 一致。"""
        try:
            return str(getattr(self.spec, "name", "") or self._book_key)
        except Exception:                            # noqa: BLE001
            return self._book_key

    def _book_key(self) -> str:
        """台账 / 委托账本的键。

        **没接账户也要有台账**：目标仓和小节流都记在这份账本里，不写的话策略
        一停就忘了自己算到哪，界面上的「理论仓位」也会跟着变 0。
        """
        return self.spec.label() if self.spec is not None else BOOK_NO_ACCOUNT

    def _add_one(self, cfg: SStore.StrategyConfig) -> SlotState:
        st = SlotState(cfg=cfg)
        # 首算耗时打点（2026-12-03，用户「每 5~10 秒才多一个品种」）。
        # `_warm_t0` 在建槽那一刻记下，`_seed_theo` 里 `based` 一立起来就报一次；
        # 只记第一个就绪时刻，之后重算不再报。
        try:
            st._warm_t0 = time.monotonic()
            st._warm_logged = False
        except Exception:                            # noqa: BLE001
            pass
        # 🔴 2026-11-28 定稿：策略只有两个内存数 —— `target`（理论持仓）和
        # `based_target`（已按哪个理论仓发过单）。**没有台账、不落盘**。
        #   · 这里 `_add_one()` 只建空槽，磁盘上一个字也没有；
        #   · 播种在信号算完的那一拍就做（`tick()`，`_rebalance` 首轮兜底）：
        #     `_seed_theo()` 把 K 线内那族的 target 按回测末态补上，然后
        #     `based_target = target` —— 加载这一刻 delta=0，一手不发；
        #   · 之后 target 变了才按差额发单，发单成功 based_target 前移；
        #   · 成交回报不回写（F）、一键对齐不动策略（G）、重启重新播（H）。
        self._slots[cfg.sid] = st
        return st

    def add(self, cfg: SStore.StrategyConfig) -> SlotState:
        kids = self.children_of(cfg)
        if not kids:
            return self._add_one(cfg)
        self._groups[cfg.sid] = [k.sid for k in kids]
        self._parents[cfg.sid] = cfg
        if getattr(cfg, "family", "") == "cross":
            self._cross[cfg.sid] = cross_live.CrossLive(cfg, bt_cfg(cfg))
        first = None
        for k in kids:
            self._child_of[k.sid] = cfg.sid
            st = self._add_one(k)
            first = first or st
        self._log(f"{cfg.title()}：{len(kids)} 个品种各自建一个槽位"
                  f"（每个分到 {kids[0].principal / 10000:g} 万）")
        return first

    def add_or_update(self, cfg: SStore.StrategyConfig) -> None:
        """引擎已经认识这条就只更新配置，不认识才新建槽位。

        「界面新加了一条策略，让正在跑的连接把它接上」只能走这里 —— 另外两个
        方法在这个场景下都是错的：

        - `add()` 无条件重建 `SlotState`（`_add_one` 里直接 `self._slots[sid] = st`），
          对已经在跑的槽位等于把 running / 挂单 / 目标仓全抹掉；
        - `update()` 反过来，槽位不存在时直接 return，什么都不做。

        2026-11-11 用户报的「新加的策略点启动/停止没反应」就是后者：从「策略研究」
        页勾「加入策略交易」或组合页「导入策略」加进来的只写了磁盘，没有推给引擎，
        于是 `enable()` 一路走到 `self._slots.get(sid) is None` 然后**静默 return**，
        界面既不报错也没变化。
        """
        if cfg.sid in self._slots or cfg.sid in self._groups:
            self.update(cfg)
            return
        self.add(cfg)

    def _remove_one(self, sid: str) -> None:
        if getattr(self, "_jobs", None):
            self._discard_job(sid, "remove")
        st = self._slots.pop(sid, None)
        if st is not None:
            self._cancel_all(st)
            # 策略删了，账本也别留着 —— 同 id 再建一条会拿到别人的仓位
            positionbook.forget(self._book_key, sid)

    def remove(self, sid: str) -> None:
        for k in self._groups.pop(sid, []) or []:
            self._child_of.pop(k, None)
            self._remove_one(k)
        self._parents.pop(sid, None)
        self._cross.pop(sid, None)
        self._remove_one(sid)

    def _save_book(self, st: SlotState) -> None:
        """保留空壳：去台账架构后**什么都不落盘**。

        held 由 H 播种 / F 发单落定，real_day 由「回测底数 + 内存里的当日流水」给
        —— 全是纯内存状态，磁盘上不留（用户 2026-11-29：「不要用 json 这种持久化
        设计」）。旧版本写在 `positionbook` 里的账本不再被读，也不再被更新；
        这里留个空壳只是为了不牵动还在调它的旧代码路径。
        """
        return

    def get(self, sid: str) -> SlotState | None:
        return self._slots.get(sid)

    def slots(self) -> list[SlotState]:
        return list(self._slots.values())

    def group_of(self, sid: str) -> str:
        """子槽位属于哪条多品种策略。单品种返回空串。"""
        return self._child_of.get(sid, "")

    def _update_one(self, cfg: SStore.StrategyConfig) -> None:
        st = self._slots.get(cfg.sid)
        if st is None:
            return
        if getattr(self, "_jobs", None):
            self._discard_job(cfg.sid, "config")
        old = st.cfg
        st.cfg = cfg
        # 🔴 **只有「定手数的输入」变了才重算这一笔的手数**。改个名字、改个快线
        # 参数也会走到这里；跟着清锁存的话，`_theo_qty` 会退回「当前这根」的
        # `st.lots`（可能已经漂到另一头），`target` 一变 `_rebalance` 就真发单
        # —— 改个名字把仓平掉一半，比原来的 bug 更糟。
        def _size_key(c):
            g = lambda n, d=0: getattr(c, n, d) or d       # noqa: E731
            return (str(g("sizing", "capital")).lower(),
                    float(g("capital_pct")), float(g("risk_pct")),
                    float(g("principal")), int(g("volume")),
                    float(g("stop_mult")), int(g("stop_atr_n")))

        sizing_changed = _size_key(old) != _size_key(cfg)
        # 手数变了目标仓位跟着变，立刻重算 —— 不然要等下一根 bar 才调整。
        # 停着的时候也算：`_rebalance` 只对 running 的槽位生效，重新启动时
        # 若刚好没出新 bar（`_refresh_signal` 会早退），靠的就是这个值。
        # `lots` 是上一根 bar 按价格算出来的手数；改分配资金后要等下一次
        # `_refresh_signal` 才会重算，所以下面还要清 last_bar。
        # 固定手数模式例外：手数就写在配置里，立刻生效，不用等行情。
        if (cfg.sizing or "capital").lower() == "fixed":
            st.lots = max(1, int(cfg.volume or 1))
            # 固定手数写在配置里，用户改完就该立刻生效 —— 顺手把锁存的开仓手数
            # 换成新值，不然要等下一次「方向变了」才轮到它
            if sizing_changed and int(getattr(st, "signal", 0) or 0):
                st.theo_lots = int(st.lots)
                st.theo_lots_sig = 1 if int(st.signal) > 0 else -1
                st.theo_lots_src = THEO_SIG
        elif sizing_changed:
            # 资金 / 止损额 / 分仓口径改了 ⇒ 这一笔的手数要按新配置重算一次
            # （用户预期的「改完资金仓位跟着变」）。只清「算过」的标记，**不动
            # `st.target`** —— 清了目标仓，`_rebalance` 会在下一根 `_refresh_signal`
            # 之前把它当成「该平仓」，一笔冤枉单就出去了。
            st.theo_lots = 0
            # 🔴 K 线内那一族还要**重新播种**（2026-12-02）：它的 `target` 只由
            # 状态机 / `_seed_theo` 给，`theo_lots` 变了 target 不会跟 —— 用户把
            # 止损比例 1.6%×5% 后回测手数 17→20，界面「理论」却一直是 +17。
            # `_seed_theo` 会把 target 和 based_target **一起**摆成新的回测末态
            # ⇒ delta 0、**这一笔不发单**（改参数的这一刻绝不碰仓），只是「理论」
            # 跟着变成该持的手数；要不要把账户调过去由用户点「一键对齐」决定。
            if self._ib_on(st):
                st.based = False
                # 🔴 还要让它**真的重算一次**：`_refresh_signal()` 在「同一根 bar」上
                # 直接早退（`last == st.last_bar`），收盘之后根本等不到下一根 ——
                # 用户把止损比例改回 1.6%、理论却还是 5% 那套手数（13/4/54），
                # 就是因为 `theo_lots` 被清零了却没人去重算（2026-12-02）。
                # 只对 K 线内那族清：它们的 `_seed_theo()` 会把 target 和
                # `based_target` 一起摆平（delta 0、**不发单**）。普通策略走
                # 下面那个 `else`，靠 `reseed_cfg` 在 `_refresh_signal` 里摆平基线。
                st.last_bar = None
            else:
                # 🔴 普通策略也要跟着更新（2026-12-04）：只清 `theo_lots` 而没人重算
                # 时，`_theo_lots_qty()` 会退回**旧的** `st.lots`，界面「理论」冻在
                # 老手数上 —— 用户改完资金参数，回测交易记录已经是 1 手，理论还是
                # 2 手，要等下一根 bar（日线策略 = 第二天收盘）才变。
                # 所以也清 `last_bar` 让它立刻重算一次，但打上 `reseed_cfg`：
                # `_refresh_signal` 算完会把 `based_target` 一起摆成新 target，
                # delta 0 ⇒ **账面对上、一单不发**（要不要真的调仓由「一键对齐」决定）。
                st.last_bar = None
                st.reseed_cfg = True
        # 🔴 P1 去台账：**刷新配置一律不重算 target、不推进状态**。
        # 旧代码这里 `st.target = self._theo_lots_qty(st)` —— 用户改个名字 / 改个
        # 资金参数就当场重算目标，`_rebalance` 下一轮 `target − held` 立刻发单。
        # 这就是「策略刷新触发交易」的根源。新架构里 target 只有唯一来源：
        # `_refresh_signal()` 在新 bar 上算 f(数据)。改了参数等下一根 bar 生效，
        # 刷新这一刻只是改配置，绝不碰仓。
        # 连 `st.last_bar = None` 也去掉：那会让下一轮 tick 认为「这根没算过」
        # 而重算一次 —— 同样是刷新推进状态。参数变更的生效交给自然的新 bar。
        # K 线内那一族同理，target 只由 `_ib_arm` / `_intrabar_tick` 给。

    def update(self, cfg: SStore.StrategyConfig) -> None:
        """换掉一条策略的配置。

        界面改了手数 / 名称之后必须走这里：`SlotState.cfg` 是启动时那一份的引用，
        组合文件里改完不会自动同步过来，否则「改完手数没反应」得等重启才生效。
        """
        if getattr(cfg, "family", "") == "cross" and cfg.sid in self._groups:
            # 截面参数（因子 / 调仓间隔 / 权重口径 / 本金）全在这台状态机里，换配置
            # 必须连它一起换 —— 只改腿上的 cfg 会拿新因子 + 旧杠杆继续下单
            self._cross[cfg.sid] = cross_live.CrossLive(cfg, bt_cfg(cfg))
        kids = self._groups.get(cfg.sid)
        if not kids:
            self._update_one(cfg)
            return
        # 品种清单整个换过：槽位对不上，只能重建。重建期间要保持「原来在跑」，
        # 否则用户在设置里加一个品种，整条策略就悄悄停了
        want = [f"{cfg.sid}{GROUP_SEP}{k}" for k in (cfg.symbols or [])]
        if want != kids:
            running = any(self._slots[k].running for k in kids if k in self._slots)
            for k in kids:
                self._child_of.pop(k, None)
                self._remove_one(k)
            self._groups.pop(cfg.sid, None)
            self.add(cfg)
            if running:
                self.enable(cfg.sid, True)
            return
        self._parents[cfg.sid] = cfg
        for child in self.children_of(cfg):
            self._update_one(child)

    def enable(self, sid: str, on: bool) -> None:
        kids = self._groups.get(sid)
        if kids:
            # 一条多品种策略 = 全部子槽位一起启停。单个品种起不来（没数据、
            # 报单到顶）不该拖住其它品种 —— 所以逐个开，失败的原因留在各自
            # 槽位上，父那一行会汇总显示
            for k in kids:
                self.enable(k, on)
            return
        st = self._slots.get(sid)
        if st is None:
            return
        if on and st.cfg.family == "cross":
            # 截面也跑实盘，但走的是**另一条路**：父级一台 CrossLive 一篮子算权重，
            # 各腿槽位只负责自己的下单 / 追单（见 `_cross_refresh`）。这里只做
            # 「能不能一比一复现」的体检 —— 跑不了的口径宁可拦住说清楚，也不能
            # 看着在跑、实际是另一条策略
            pid = self._child_of.get(sid, "")
            x = self._cross.get(pid)
            if x is None:
                # 品种不够时 `children_of()` 根本没拆腿，这时 st.cfg 就是父配置
                try:
                    cross_live.check_support(st.cfg)
                except cross_live.CrossRefused as exc:
                    st.error = str(exc)
                else:
                    st.error = "截面策略没有建好一篮子状态机，请停止后重新启动"
                return
            try:
                cross_live.check_support(x.cfg)
            except cross_live.CrossRefused as exc:
                st.error = str(exc)
                self._log(f"{st.title()}：{st.error}")
                return
        if on and not st.cfg.rule_key and st.cfg.family == "rule":
            st.error = "这条策略没有选规则"
            return
        # 「规则 + 因子过滤」：过滤条件是策略的一半，缺了它跑出来的就是另一条策略
        if (on and st.cfg.family == "rule" and (st.cfg.factor_mode or "")
                and not st.cfg.factor_keys):
            st.error = "这条策略开了因子过滤，但一个过滤因子都没选"
            return
        # 机器学习过滤要走 walk-forward 重训，每来一根新 bar 就得重算一遍
        # （分钟级上是几十秒），实盘来不及。宁可拦下来，也不能默默按**不过滤**
        # 的规则信号下单 —— 那等于换了一条策略在跑
        if (on and st.cfg.family == "rule"
                and (st.cfg.factor_mode or "") == "ml"):
            st.error = ("「机器学习」过滤暂不支持实盘：每根 bar 都要重训，"
                        "来不及下单。把过滤方式换成单因子 / 多因子组合再开")
            return
        # 「规则 + 按策略过滤」：策略库里必须有同品种、周期 >= 的参考策略，
        # 否则绝不能默默按「不过滤」的规则信号下单
        if on and st.cfg.family == "rule" \
                and getattr(st.cfg, "strategy_filter_sid", ""):
            try:
                sfilter.resolve_ref(st.cfg, st.cfg.key(), st.cfg.period)
            except ValueError as exc:
                st.error = str(exc)
                self._log(f"{st.title()}：{st.error}")
                return
        if on and st.cfg.family == "factor" and not st.cfg.factor_keys:
            st.error = "这条因子策略没有选中因子"
            return
        # 2 日 / 周线由日线合成，不进实时。周线按自然周分组本来是稳的，但盘中
        # 那根周线还没收；2 日线更硬伤 —— 它按「连续两根日线成对」合成，每来
        # 一根新日线，配对就整体错位一格，实时段和历史段算出来的不是同一根 K 线。
        if on and tqdata.is_multiday(st.cfg.period):
            st.error = (f"「{tqdata.PERIOD_LABEL.get(st.cfg.period, st.cfg.period)}」"
                        "由日线合成，不支持实盘；要实盘请把周期切到「日线」")
            return
        # 门禁按**源周期**判断。`1d_tq`（天勤日线）在 `RT_SEC` 里没有这个键 ——
        # 它的源周期是 `1d`，`_subscribe()` 也是这么映射的。按原键判断会让日线
        # 策略一启动就报「实时不支持 1d_tq」，永远起不来。
        src = tqdata.PERIODS.get(st.cfg.period, (st.cfg.period, 1))[0]
        if on and src not in RT_SEC:
            ok = [p for p in tqdata.PERIOD_ORDER
                  if tqdata.PERIODS.get(p, (p, 1))[0] in RT_SEC]
            st.error = f"实时不支持 {st.cfg.period} 周期（可用：{'/'.join(ok)}）"
            return
        if on:
            # 额度是**按交易所**算的：只挡这个合约所在的交易所，别的交易所照常
            _ex = self._ex_of(getattr(st, "underlying", "") or st.cfg.symbol)
            if _ex and self.limit.order_left(_ex) <= 0:
                st.error = (f"「{_ex}」今日报单已达 {daylimit.order_limit()} 次上限，"
                            "再发会被交易所限制交易，明天再开")
                st.running = False
                self._log(f"{st.title()}：{st.error}")
                return
            if not _ex and self.limit.exhausted():
                st.error = ("今日报单或撤单额度已用尽（交易所有硬上限），明天再开")
                st.running = False
                self._log(f"{st.title()}：{st.error}")
                return
        if getattr(self, "_jobs", None):
            self._discard_job(sid, "enable")
        was = bool(st.running)
        st.running = bool(on)
        if on and not was:
            # 「启动」等于**重新加载一条策略**：目标基准作废，下一轮重新记。
            # 不这么做的话，停机前那个目标还在，重启后第一轮就按老目标调仓了
            st.based = False
        st.error = ""
        st.rejects = 0
        st.reject_msg = ""
        st.last_action = "启动" if on else "停止"
        if on and self._is_ml(st.cfg):
            # 机器学习要先把模型训出来才有信号。这之前**不许动仓** —— 拿
            # 「还没算出来」当信号 0，会把上次留下的仓平掉，重启一次白交一遍手续费
            st.ml_ready = False
            st.last_action = "启动（机器学习训练中）"
        if not on:
            self._cancel_all(st)
        self._log(f"{st.title()}：{'启动' if on else '停止'}")

    # ---- 推进 ----

    def wait(self, timeout: float = 0.8) -> bool:
        """驱动一次：行情推一步，**账户按周期也推一步**。

        行情走全局 `MarketFeed`（跨账户跨策略一份），账户走 `self.api` ——
        两者是两件事，缺一条就少一半。🔴 2026-11-23 用户报「一键对齐发了单、
        监控器还是不动」，真根因就在这：这里以前只推行情，柜台的
        `BrokerApi.wait_update()` 除了 `start()` 里那一次再没被调过，持仓 / 委托
        / 资金全冻在「连上账户那一刻」（`[MM]` 那句「已经不一致 122 秒」＝连接
        至今），对齐单的柜台回报其实早到了，只是没人去读 `snapshot()`。

        账户这一步按 `_acct_sec`（默认 5 秒，「监控设置」可改）节流，不是每轮都推：
        柜台「每秒一个查询」和报单共用同一个名额，推太密只会和报单抢。
        """
        if self.feed is None:
            return False
        # 切了行情源：手里那些 serial 全是上一条连接的活引用，已经不会再更新了。
        # 不清掉的话策略会一直读一份冻住的 K 线，看着「没信号」而不报任何错。
        if (getattr(self, "_jobs", None) or getattr(self, "_history", None)
                or (getattr(self, "_parallel", False) and
                    any(st.running and st.due_since for st in self._slots.values()))):
            timeout = min(timeout, 0.05)
        gen = self.feed.generation
        if gen != self._feed_gen:
            self._feed_gen = gen
            self._klines.clear()
            self._quotes.clear()
            # 补库的节流 / 已完成名单也跟着作废：切换前那套是按旧源的实时序列
            # 记的，不清掉会让新源的头几根永远走不到补库分支
            self._top_try.clear()
            self._topped.clear()
            self._sub_at.clear()      # 旧源的活引用已废，必须立刻重订
            self._log(f"行情源已切换：{self._feed_label()}")
        # 账户：只对柜台（`BrokerApi`）推。天勤那条 `TqApi` 自己有后台线程在
        # 收数据，`get_position()` 就是活引用，不需要（也不能）在这里再
        # `wait_update()` —— 那会把同一个 TqApi 从两个线程驱动。
        #
        # 🔴 按 `_acct_sec` 节流（默认 5 秒，界面「监控设置」可改）。为什么不是
        # 每个循环都推：柜台限制「同一会话每秒一个查询，和报单共用」，
        # 太快只会和报单抢名额；而监控比对用几秒前的持仓完全够。
        # 点「刷新」走 `refresh_now()`，不受这里限制。
        refresh = getattr(self.api, "refresh_account", None)
        if refresh is not None:
            sec = float(getattr(self, "_acct_sec", 0.0) or 0.0)
            now = time.monotonic()
            if now - getattr(self, "_acct_at", 0.0) >= sec:
                self._acct_at = now
                try:
                    refresh()
                except Exception as exc:  # noqa: BLE001 - 查询失败不能拖累调仓
                    self.last_error = f"{type(exc).__name__}: {exc}"
        try:
            event = getattr(self, "_signal_ready", None)
            if event is not None and self._jobs:
                # MarketFeed runs independently. Poll its generation on every wake.
                if event.wait(min(timeout, 0.02)):
                    return True
                timeout = 0.
            return bool(self.feed.wait(timeout))
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"{type(exc).__name__}: {exc}"
            raise

    def _due_order(self) -> list:
        """按「新 bar 等了多久」排槽位，等得越久越先算（2026-11-30）。

        现场 10:40 的 bar，LC 到 10:48 才发单：槽位按加入顺序处理，前面一堆
        2~6 秒的慢策略把每轮 0.5 秒预算吃光，预算又切不断单条，尾部永远饿着。
        这里只排队、不改状态（除了刷新 `due_since`），自检可以直接验。
        """
        now = time.monotonic()
        order: list = []
        for st in self._slots.values():
            if st.running:
                kl = self._klines.get(self._skey(st.cfg))
                if kl is not None and len(kl):
                    last = int(kl["datetime"].iloc[-1])
                    if last == st.last_bar:
                        st.due_since = 0.0
                    elif not st.due_since:
                        st.due_since = now
                else:
                    st.due_since = 0.0
            else:
                st.due_since = 0.0
            order.append(st)
        jobs = getattr(self, "_jobs", {})
        def priority(s):
            job = jobs.get(s.cfg.sid)
            ready = job and job.future and job.future.done()
            # Monotonic timestamps increase: the smallest positive timestamp is oldest.
            return (not s.based, not ready, s.due_since or float("inf"), s.last_proc)
        order.sort(key=priority)
        return order

    def tick(self) -> None:
        """每轮 wait_update 之后调一次：刷信号、调仓、追单。"""
        if self.feed is None:
            return
        # 同一轮里，同品种/周期的多条策略共享相同的行情帧构建结果。
        # 缓存仅活过这一轮，避免改变数据更新与复权失效语义。
        self._tick_frame_cache = {}
        self._tick_aux_cache = {}
        self._tick_filter_cache = {}
        parallel = getattr(self, "_parallel", False)
        collect = False
        if parallel:
            scan = time.monotonic()
            gap = scan - getattr(self, "_last_tick_exit", scan)
            if getattr(self, "_profile_enabled", False) and gap > 2:
                live_profile.emit("tick_gap", runner=id(self), elapsed_ms=round(gap*1000, 1))
            if not hasattr(self, "_signal_ready"):
                self._signal_ready = threading.Event()
            self._signal_ready.clear()
            completed = {sid for sid, j in self._jobs.items()
                         if j.future is not None and j.future.done()}
            backlog = any(s.running and s.due_since and s.cfg.sid not in self._jobs
                          for s in self._slots.values())
            collect = bool(completed and not backlog and scan - getattr(self, "_last_scan", 0.) < .15)
            if collect:
                self._refresh_db_stamp()
            else:
                self._last_scan = scan
                self._warm_qfq()
            for st in self._slots.values():
                if collect and st.cfg.sid not in completed:
                    continue
                if not st.running:
                    self._discard_job(st.cfg.sid, "disabled")
                    continue
                try:
                    _subscribe_slot(self, st)
                except Exception as exc:
                    self._discard_job(st.cfg.sid, "subscription")
                    st.running = False
                    st.error = f"{type(exc).__name__}: {exc}"
                    self._log(f"{st.title()} 订阅出错停机：{st.error}")
            scan_ms = (time.monotonic() - scan) * 1000
            if getattr(self, "_profile_enabled", False) and scan_ms > 100:
                live_profile.emit("scan", runner=id(self), elapsed_ms=round(scan_ms, 1),
                                  collect=collect, slots=len(self._slots))
        profile_on = getattr(self, "_profile_enabled", False)
        if profile_on:
            if not getattr(self, "_profile_started", False):
                self._profile_started = True
                live_profile.emit("session", runner=id(self), pid=os.getpid())
            now = time.monotonic()
            if now - getattr(self, "_profile_status_at", 0.0) >= 15:
                self._profile_status_at = now
                slots = [s for s in self._slots.values() if s.running]
                feeds = [self._klines.get(self._skey(s.cfg)) for s in slots]
                live_profile.emit("status", runner=id(self), running=len(slots),
                                  inflight=len(getattr(self, "_jobs", {})),
                                  history=len(getattr(self, "_history", {})),
                                  workers=live_compute.WORKERS if parallel else 0,
                                  live_waiting=sum(bool(s.due_since and s.based) for s in slots),
                                  based=sum(bool(s.based) for s in slots),
                                  waiting=sum(bool(s.due_since) for s in slots),
                                  no_feed=sum(k is None or len(k) == 0 for k in feeds))
        # 每轮重置补库额度：几十个槽位同时重试 DuckDB 会拖住整个 worker，
        # 而补库本身只是「锦上添花」，不该抢下单的时间（2026-11-30）
        self._topup_left = TOPUP_PER_TICK
        # 截面先算：一篮子同时出权重、把目标手数分给各腿，然后下面的逐槽位循环
        # 只做它本来就擅长的那件事（下单 / 追单 / 记账）。顺序不能反 —— 腿先跑
        # 的话这一轮用的还是上一根 bar 的目标，永远慢一拍
        if parallel:
            order = ([st for st in self._slots.values() if st.cfg.sid in completed]
                     if collect else self._due_order())
        if self._cross and not collect:
            cross_begin = time.monotonic()
            self._cross_refresh()
            cross_ms = (time.monotonic()-cross_begin)*1000
            if profile_on and cross_ms > 100:
                live_profile.emit("cross_refresh", runner=id(self), elapsed_ms=round(cross_ms, 1))
        # 没接账户：信号、理论仓位、台账全照常算，只是**一笔不发**。以前这里
        # 直接 return，策略跟着账户一起停 —— 实盘日终登出就等于策略断线
        can_trade = self.api is not None
        if can_trade:
            # 每 2 秒把持仓 / 委托的引用重挂一次。**不影响 `can_trade`**：
            # 重挂拿不到东西时（账户刚断）沿用上一次那份，别把策略一起停了
            self._reanchor()
        spent = 0.0                     # 本轮真正重算花掉的时间（秒）
        done = 0                        # 本轮真正重算的条数（条数硬上限用）
        # 🔴 按「新 bar 已经等了多久」排队，而不是按槽位加入顺序（2026-11-30）：
        # 现场 10:40 的 bar，LC 到 10:48:09 才发单 —— 不是行情慢，是它排在
        # 一堆 2~6 秒的慢策略后面，一条条重算把这一轮吃掉几分钟。预算 0.5 秒
        # 只在条与条之间生效，切不断单条，所以尾部永远被饿死。等得越久越先算，
        # 同样久的按上次处理时间轮转，至少让滞留时间均摊到所有策略。
        _due = getattr(self, "_due_order", None)
        if not parallel:
            order = _due() if callable(_due) else list(self._slots.values())
        seeded = False
        for st in order:
            if not st.running:
                # 🔴 2026-12-01 起停机策略也**不再**顺手补库：`topup.save()` 会和
                # tick 抢 DuckDB 写锁，几十条策略轮着来的时候写锁冲突不断，日志
                # 里那条「库被别的连接锁着」一整天在重试。库的保鲜交给数据管理
                # 页的盘后定时补数；盘中要「补到 T」由 `_base_segment()` 在内存
                # 里做（不写库）。换月那种必须重刷全历史因子的，走
                # `_maybe_switch_topup()`，一天一次。
                continue
            ready = None
            dispatch = False
            t0 = time.monotonic()
            try:
                exhausted = done >= SIG_BUDGET_MAX or spent >= SIG_BUDGET_SEC
                if parallel:
                    sid = st.cfg.sid
                    job = self._jobs.get(sid)
                    cross = self._child_of.get(sid) in self._cross
                    if job is not None:
                        if not self._job_valid(st, job):
                            self._discard_job(sid, "version")
                            continue
                        if not job.submit():
                            if can_trade and st.pending and self._open_now(st.cfg):
                                self._chase(st)
                            continue
                        ready = self._jobs.pop(sid)
                        work = ready.inputs
                        if isinstance(work, _FrameWork):
                            result, _ = ready.future.result()
                            if result is None:
                                # Bad frame or too few bars: preserve owner retry/log semantics.
                                st.factor_signal_cache = work.slot.factor_signal_cache
                                ready = None
                            else:
                                ready.frame_ms += work.frame_ms
                                ready.prepare_ms = work.prepare_ms
                    elif cross:
                        if self._cross[self._child_of[sid]].sig is None:
                            continue
                    else:
                        cold = not st.based
                        if ((cold and seeded) or ((cold or st.due_since) and self._warming(st))):
                            if can_trade and st.pending and self._open_now(st.cfg):
                                self._chase(st)
                            continue
                        if cold or st.due_since:
                            pending = self._jobs.values()
                            if (exhausted or len(self._jobs) >= live_compute.WORKERS
                                    or any(j.future is None and j.seed == cold for j in pending)
                                    or (cold and sum(j.seed for j in pending)
                                        >= max(1, live_compute.WORKERS // 2))):
                                if can_trade and st.pending and self._open_now(st.cfg):
                                    self._chase(st)
                                continue
                            dispatch = (st.cfg.family in ("factor", "rule")
                                        and not self._is_ml(st.cfg) and not self._ib_on(st))
                            if cold and st.due_since:
                                seeded = True
                elif exhausted:
                    try:
                        _subscribe_slot(self, st)
                    except Exception:  # noqa: BLE001
                        pass
                    continue
                before = st.last_bar
                _diag_on = profile_on
                _was_based = st.based
                st._profile_details = {}
                _queued_at = getattr(st, "due_since", 0.0)
                _queue_ms = (max(0.0, time.monotonic() - _queued_at) * 1000.0
                             if _diag_on and _queued_at else 0.0)
                # 订阅**不受**时段限制（在 `_refresh_signal` 里先订再判）：
                # 策略可能是在午休、收盘之后启动的，那一刻也得把 K 线订上，
                # 否则开盘时手上没有底料
                t0 = time.monotonic()
                # 轮转用的「上次真正轮到它」时间。放在调用前写：慢策略自己
                # 卡住时，其余等着的策略下一次会排在它前面
                st.last_proc = t0
                # 记下算之前那个「理论仓」，算完比一次 ⇒ 今天开/平过没有
                # （纯理论：target 只由加载数据算出来，不读任何发单流水）
                _prev_tgt = int(getattr(st, "target", 0) or 0)
                st._profile_frame_ms = 0.0
                st._profile_signal_ms = 0.0
                st._profile_post_ms = 0.0
                _frame_t0 = time.monotonic()
                if dispatch or ready is not None:
                    if self._refresh_signal(st, dispatch=dispatch, ready=ready) is False:
                        spent += time.monotonic() - t0
                        done += 1
                        continue
                else:
                    self._refresh_signal(st)
                _refresh_ms = (time.monotonic() - _frame_t0) * 1000.0
                if ready is not None:
                    _queue_ms = ready.queue_ms
                    _refresh_ms += (_frame_t0 - ready.started) * 1000
                if st.based:
                    # `st.based` 为假的加载首轮跳过：那一下 target 是从 0 摆成
                    # 「回测末态」，不是今天的交易
                    self._note_target_trade(st, _prev_tgt)
                # 🔴 信号一算完就按回测末态播种，不必等账户连上 / 开盘 /
                # 走到 `_rebalance`。没接账户时界面和两个盈亏列也要立刻显示
                # 回测末态，而不是先空一格再等第一笔 tick。
                # 一次性（`_seed_theo` 自己把 based 立起来），后面不会再补种。
                if not st.based:
                    self._seed_theo(st)
                owner_cost = time.monotonic() - t0
                cost = time.monotonic() - ready.started if ready is not None else owner_cost
                new_bar = st.last_bar != before
                if _diag_on and (new_bar or cost >= 0.25 or st.error):
                    _kl = self._klines.get(self._skey(st.cfg))
                    _bar_dt = (int(_kl["datetime"].iloc[-1])
                               if _kl is not None and len(_kl) else 0)
                    fc = getattr(st, "factor_signal_cache", None)
                    from ttrade.factor_incremental import cache_stats
                    live_profile.emit(
                        "run", runner=id(self), sid=st.cfg.sid, strategy=st.title(),
                        symbol=st.cfg.key(), period=st.cfg.period, bar=_bar_dt,
                        phase="update" if _was_based else "seed",
                        queue_ms=round(_queue_ms, 1),
                        frame_ms=round(st._profile_frame_ms, 1),
                        strategy_ms=round(st._profile_signal_ms, 1),
                        refresh_other_ms=round(max(0., _refresh_ms - st._profile_frame_ms
                                                   - st._profile_signal_ms), 1),
                        total_ms=round(cost * 1000, 1), bars=len(_kl) if _kl is not None else 0,
                        based=bool(st.based), frame_ok=bool(st.frame_ok),
                        signal=st.signal, target=st.target, error=st.error,
                        reused=getattr(fc, "reused", 0),
                        held_bars=getattr(fc, "held_bars", 0),
                        factor_cache=cache_stats(getattr(fc, "raw_cache", None)),
                        details=getattr(st, "_profile_details", {}))
                if new_bar:
                    # 只有真换了 bar 才算「重算」：同 bar 的快检只是看一眼行情，
                    # 不该让它占掉慢策略的预算（否则一堆没来行情的策略就能把
                    # 名额耗光，真正要算的那条反而排到下一轮）
                    done += 1
                    spent += owner_cost
                    # 这根 bar 已经算完了，等待计时归零；下一根来了会重新起算
                    st.due_since = 0.0
                diag = getattr(self, "_diagw", None)
                if diag is not None and cost >= SLOW_SIGNAL_SEC:
                    diag("SIG", f"{st.title()} 信号重算 {cost:.2f} 秒"
                                f"（{'新 bar' if new_bar else '同 bar 快检'}）")
                if ready is not None:
                    # A bar may advance during owner-side trade attribution. Never
                    # submit this result once its source has changed.
                    if can_trade:
                        _subscribe_slot(self, st)
                    if not self._current_bar(st, ready.version):
                        st.last_bar = None
                        continue
                if not can_trade:
                    # 没接账户：目标已经算好、台账已经记了，只是**不下单也不追单**。
                    # 在途单直接丢掉 —— 账户都登出了，那些单不可能在本地落地
                    st.pending.clear()
                    if not st.last_action:
                        st.last_action = NO_ACCOUNT_NOTE
                    continue
                if not self._open_now(st.cfg):
                    # 非交易时段：**只跳过下单链路**（K 线内不触发、不调仓、
                    # 不追单 —— 收盘后重报只会被柜台打回，攒够 MAX_REJECTS
                    # 策略就自己停机）。信号与理论仓位已经在 `_refresh_signal`
                    # 里算好了，所以这里**不许盖掉它写的那句话**。
                    if not st.last_action:
                        st.last_action = CLOSED_NOTE
                    continue
                if not st.ml_ready:
                    # 机器学习还在算第一批信号：仓位保持原样，只把在途单追完
                    self._chase(st)
                    continue
                # K 线内触发：只用最新价跟「这一根的触发价」比，不需要新 bar。
                # 突破策略的真实成交就发生在这一刻，等收盘再看等于白送一段行情
                self._intrabar_tick(st)
                self._rebalance(st)
                self._chase(st)
            except Exception as exc:  # noqa: BLE001
                if parallel:
                    self._discard_job(st.cfg.sid, "error")
                st.error = f"{type(exc).__name__}: {exc}"
                st.running = False
                if profile_on:
                    live_profile.emit("error", runner=id(self), sid=st.cfg.sid,
                                      strategy=st.title(), error=st.error,
                                      elapsed_ms=round((time.monotonic() - t0) * 1000, 1))
                self._log(f"{st.title()} 出错停机：{st.error}")

        # 对齐发出的单也要追、也要撤。它不属于任何策略，单独走一遍。
        if parallel:
            self._last_tick_exit = time.monotonic()
            if profile_on and self._last_tick_exit - scan > 1:
                live_profile.emit("slow_tick", runner=id(self),
                                  elapsed_ms=round((self._last_tick_exit-scan)*1000, 1),
                                  scan_ms=round(scan_ms, 1), done=done, inflight=len(self._jobs))
        if self._align_slot.pending:
            oldest = min(o.ts for o in self._align_slot.pending)
            timeout = self._align_timeout()
            if time.time() - oldest > timeout:
                # 挂太久了。不撤的话在途列表永远不清空，`_rebalance` 就永远让路，
                # 整个账户看着像卡死。撤掉、放开，让策略接着跑。
                # 撤之前先把每笔的状态打出来：事后想知道「是压根没成交、还是
                # 成交了一部分」只能靠这一行（界面上的委托表只显示最近几十条）。
                self._diagw("ALIGN", f"对齐超时撤单（{timeout:.0f} 秒），在途明细："
                            + "、".join(self._pending_detail(self._align_slot)))
                self._cancel_all(self._align_slot)
                # 🔴 G 方案：对齐是账户层面的操作，**没有任何策略状态要跟着回摆**
                # （`_resync_books` 已删）。策略的 `based_target` 只由自己的发单
                # 前移，对齐超时与否都不碰它 —— 撤单只是账户那笔单没成。
                self._log(f"对齐委托 {timeout:.0f} 秒未成交，已撤单，策略照常调仓")
            else:
                try:
                    self._chase(self._align_slot)
                except Exception as exc:  # noqa: BLE001
                    self._log(f"对齐追单出错：{type(exc).__name__}: {exc}")

    # ---- 信号 ----

    @staticmethod
    def _skey(cfg) -> str:
        """订阅槽的键。**必须带周期**。

        `cfg.key()` 只是「品种_交易所」，同一个品种的 5m 和 1h 是**两条不同的
        序列**，共用一槽会让后订阅的策略直接拿到前一条 —— 1h 策略实际按 5m
        信号下单，补库还会把 5m 的 bar 写进 1h 表（图上最后一截变成五分钟一根）。
        """
        return f"{cfg.key()}@{cfg.period}"

    def _predictor_for(self, st: SlotState):
        """这个槽位能不能用「只预测」快路径。

        有**训练产物**（`.pkl`）就用它：加载一次，之后每根新 bar 只是
        「重算因子 + predict + 状态机续算」，实测 2.94 秒/品种（65 因子 ×
        26 万根 5m），而不是重训的 34 秒。

        没有产物就返回 None —— 调用方退回「后台重训」慢路径（`MlSignals`）。
        慢路径慢，但**信号口径一致**，不会因为「有没有产物」给出两种策略。

        产物和当前配置对不上（改了因子 / 阈值 / 模型类型）也退回慢路径，
        并在日志里说明差在哪 —— 拿着旧模型跑新配置，出来的信号没有意义。
        """
        if not self._is_ml(st.cfg):
            return None
        # 缓存键用 **sid**，不是 `_skey()`（品种_交易所@周期）。
        # `_skey` 是**订阅**的键 —— 同一个品种同一周期本来就能被多条策略共用
        # 一份 K 线。但**训练产物是按 sid 存的**：两条策略跑同一个品种同一
        # 周期，因子集 / 参数不同，sid 不同，产物也不同。共用 `_skey` 的话，
        # 先来的那条把「没有产物」缓存下来，后来的那条 60 秒内直接被判死
        # —— 明明产物在，引擎却说没有。
        key = st.cfg.sid
        with self._lock:
            hit = self._ml_pred.get(key)
            if hit is not None:
                if hit[0] == "ok":
                    return hit[1]
                if hit[0] == "miss" and time.time() - hit[2] < ML_PRED_RETRY:
                    return None       # 刚试过，别反复刷日志
        try:
            cfg = replay.factor_config(st.cfg.factor_cfg or {})
            keys = list(st.cfg.factor_keys or [])
            pred, why = ml_artifact.load_for_live(st.cfg.sid, cfg, keys, log=self._log)
        except Exception as exc:  # noqa: BLE001
            pred, why = None, f"{type(exc).__name__}: {exc}"
        if pred is None:
            with self._lock:
                self._ml_pred[key] = ("miss", None, time.time())
            if why and why not in self._ml_miss.get(key, ""):
                self._ml_miss[key] = why
                self._log(f"{st.title()}：没有可用的训练产物，"
                          f"退回后台重训（{why}）")
            if self._diag is not None:
                self._diagw("ML", f"{st.title()}（sid={key}）退回后台重训："
                                       f"{why or '（原因不明）'}")
            return None
        with self._lock:
            self._ml_pred[key] = ("ok", pred, time.time())
        self._log(f"{st.title()}：用训练产物算信号（只预测，不重训）")
        if self._diag is not None:
            self._diagw("ML", f"{st.title()}（sid={key}）用训练产物，"
                                   f"走快路径（只预测）")
        return pred

    def _subscribe(self, st: SlotState, poll: float = 0.0) -> None:
        key = self._skey(st.cfg)
        # 日线截面腿：同一 trading day 里 K 线引用是活对象，行情线程会自己
        # 更新它，没必要每轮 tick 重订 + 刷衍生数据。没有缓存过时强制首订。
        if poll > 0.0 and self._klines.get(key) is not None:
            now = time.monotonic()
            if now - self._sub_at.get(key, 0.0) < poll:
                return
            self._sub_at[key] = now
        tq = trade_symbol(st.cfg.symbol, st.cfg.exchange)
        # 订**源周期**再本地合并（15m/30m 走 5m，2h/4h 走 1h），和本地历史的
        # 合并口径一致；直接订原生 15m 时间边界对不上，拼起来就是碎的
        src, n = tqdata.PERIODS.get(st.cfg.period, (st.cfg.period, 1))
        # 行情走全局源（`self.feed`），不走账户 —— 账户只负责下单。
        # 柜台账户（`simnow_7x24`）没有中金所行情，以前从这里订下去就是一条
        # 永远不更新的空序列，策略「算不出信号」和「真的看空」长得一模一样
        if self.feed is None:
            return
        # 🔴 实时段只要「库尾 → 此刻」那么长（2026-12-02 用户：原来固定 3000 根，
        # 5m 那是 40 多个交易日，订阅慢、启动卡）。现在按**天**算（默认 10 天，
        # 日线/因子类有 400 根下限），换算规则见 `barclock.live_len()`。
        # 帧是「本地库几千根 + 实时段」拼的，实时段短了不影响指标历史。
        length = barclock.live_len(st.cfg.symbol, st.cfg.exchange, src)
        # 🔴 **投递后立刻返回，不等回填**。天勤首次订阅一个品种要把 3000~4500 根
        # 历史下回来，实测 **0.5~2.3 秒/个**；一个账户 27 个「品种@周期」串着等
        # 就是 30~60 秒，那段时间引擎卡在第一次 tick 里、界面不刷新 ——
        # 2026-11-20 用户报的「启动 / 普通界面都卡住」就是这个。
        # 回填由行情线程自己完成，这里下一 tick 再取，期间显示「行情未就绪」。
        dur = RT_SEC[src]
        # 🔴 **取的时候必须带上同一个周期秒数**：行情源的 K 线缓存按
        # `(合约, 周期)` 建键（同一品种的日线和 1h 是两条序列，见
        # `market_feed.__init__`）。这里原来只传合约，等于去取「0 秒」那一档 ——
        # 2026-11-23 棕榈油就是这样拿到别人订的 1h 序列、日线策略按小时线算信号。
        self.feed.request_kline(tq, dur, length)
        self.feed.request_quote(tq)
        # 🔴 柜台源额外订一条**基础行情（天勤）**序列（2026-12-01 用户）：CTP / 融航只能
        # 订 tick，bar 是 `_BarBuilder` 从订阅那一刻才开始攒的，所以 T 那根缺了
        # 启动之前那一段 —— 5m 缺几分钟，日线直接缺掉整段夜盘、`open` 变成
        # 启动价。天勤能订 5m / 1h / 1d 且末根是服务端从 bar 起点攒的，用它播种。
        # 纯行情通道、只要 `TqAuth`，不占资金账户，也不写库。
        self._feed_is_tq = (str(getattr(self.feed, "source", "tq") or "tq") == "tq")
        if not self._feed_is_tq:
            self.feed.request_base_kline(tq, dur, length)
        kl = self.feed.peek_kline(tq, dur)
        if kl is not None:
            # 只缓存拿得到的：没回填时 `_klines` 不写空值，否则上面那句
            # `if key in self._klines` 会以为「已经订好了」，再也不重试
            self._klines[key] = kl
            self._seed_live_tail(st, tq, dur, kl)
        q = self.feed.peek_quote(tq)
        if q is not None:
            self._quotes[key] = q
        # 🔴 `_top_up()` 2026-12-01 起**不再每轮调**（用户定）：补历史交给
        # ① 内存：`_base_segment()` 用基础行情（天勤）把库尾补到 T，不写库；
        # ② 保鲜库：数据管理页那个盘后定时补数；
        # ③ 换月：`_maybe_switch_topup()` 当天一次，写库 + 重读。
        # `topup.save()` 会和 tick 抢 DuckDB 写锁，写锁冲突时那条
        # 「库被别的连接锁着」会一整天反复重试。
        if not getattr(self, "_parallel", False) or st.based:
            self._ensure_live_data(st)

    def _seed_live_tail(self, st: SlotState, tq: str, dur: int, kl) -> None:
        """柜台源：用基础行情（天勤）末根给当前这根 bar 播种（同一根 bar 只播一次）。

        🔴 只在柜台源做。天勤源的 `get_kline_serial` 末根本来就是服务端从 bar
        起点攒的，再覆盖一遍纯属多余，还会把天勤那份更高的精度打掉。

        节流两层：
        - **成功**：按「序列末根的纳秒」记，同一根 bar 只播一次（`seed_bar`
          自己也有 `_seeded` 兜底，这里少取一次 `base_tail`）；
        - **失败**：30 秒再试。基础行情通道要后台登录（3~4 秒），刚切源那几轮
          必然拿不到，不能每个 tick 都白问一遍。
        """
        if getattr(self, "_feed_is_tq", True):
            return
        key = self._skey(st.cfg)
        rec = getattr(self, "_tail_seed", None)
        if rec is None:
            rec = self._tail_seed = {}
        try:
            cur_ns = int(kl["datetime"].iloc[-1])
        except Exception:                        # noqa: BLE001
            return
        if not cur_ns:
            return
        now = time.time()
        done_ns, done_at = rec.get(key, (0, 0.0))
        if done_ns == cur_ns:
            return                               # 这根 bar 已经播过
        if done_ns == 0 and now - done_at < 30.0:
            return                               # 上次没播成，等基础行情就绪
        try:
            ok = bool(self.feed.seed_live_tail(tq, dur))
        except Exception as exc:                 # noqa: BLE001
            ok = False
            self._log(f"{st.title()}：T 半根播种失败（{type(exc).__name__}: {exc}）")
        rec[key] = (cur_ns if ok else 0, now)
        notes = getattr(self, "_tail_note", None)
        if notes is None:
            notes = self._tail_note = {}
        if ok:
            if notes.pop(key, None):
                self._log(f"{st.title()}：基础行情（天勤）恢复，T 半根已补齐")
            return
        msg = (f"行情源是{self._feed_label()}且基础行情（天勤）行情未就绪 —— "
               f"T 那根 {st.cfg.period} bar 只有订阅之后的 tick"
               "（日线会缺掉整段夜盘）。天勤通道恢复后自动补齐")
        if notes.get(key) != msg:
            notes[key] = msg
            self._log(f"{st.title()}：{msg}")

    def _ensure_live_data(self, st: SlotState) -> None:
        """启动时检查这条策略用到的行情 / 因子数据够不够新。

        - 日线主连 + 日频展期 / IV：缺到昨日就丢后台补（真实合约 → 重算展期、
          期权库 → 重算 IV）。补数很慢，绝不堵主循环；
        - 比日线更细的展期 / IV：订阅真实合约 / 期权报价，盘中现算（`LiveAux`）。

        一小时查一次就够。检查只读本地文件，联网补数失败也只写一行日志 ——
        数据旧了该降的是「可交易」的判断，不是把策略直接停掉。
        """
        cfg = st.cfg
        key = self._skey(cfg)
        checked = getattr(self, "_data_checked", None)
        if checked is None:
            checked = self._data_checked = {}
        now = time.monotonic()
        if now - checked.get(key, 0.0) < 3600:
            return
        checked[key] = now
        fc = replay.factor_config(cfg.factor_cfg or {})
        keys = list(cfg.factor_keys or []) + list(
            getattr(fc, "trigger_keys", None) or [])
        need = live_data.needed_aux(cfg.period, keys)
        need["price"] = True
        if not hasattr(self, "_data_need"):
            self._data_need = {}
        self._data_need[key] = need
        if any(need.values()):
            # 实盘历史一律天勤库 ⇒ 检查天勤源的末日，不能拿 Tushare 的冒充
            fr = live_data.freshness(cfg.symbol, cfg.exchange, need,
                                     source="tq")
            if fr["stale"]:
                want = "/".join(fr["stale"])
                self._log(
                    f"{st.title()}：数据只到 行情{fr['price_1d']} / "
                    f"展期{fr['curve']} / 期权{fr['opt']}（要 {fr['want']}），"
                    f"缺 {want} —— 后台补数中，补好前因子按旧值算")
                todo = {
                    "price": "price_1d" in fr["stale"],
                    "curve": "curve" in fr["stale"],
                    "opt": "opt" in fr["stale"],
                }
                live_data.SupplementThread.get().submit(
                    cfg.symbol, cfg.exchange, todo, log=self._log)
        if (live_data.is_intraday(cfg.period)
                and (need.get("curve") or need.get("opt"))
                and self.feed is not None):
            # 🔴 展期族里只有 `roll_intraday`（日内价差漂移）真的需要盘中真实
            # 合约报价；其余 22 个展期因子读的是**日频快照**（D-1 已经有了）。
            # 以前只要因子名以 `roll_` 开头就订阅真实合约 —— 大部分策略都用
            # 展期因子，等于每个策略都在订不必要的合约，白烧订阅名额和 CPU
            # （2026-12-11 用户：「这个要区分下，因为大部分策略会用到展期因子，
            # 每个策略都去订阅不必要的真实合约就降低了……性能」）。
            #
            # 昨天那根缺了怎么办：**下载真实合约重算**，不是订阅
            # （用户同日：「如果展期因子缺少昨日的值，也是应该去下载真实合约值
            # 然后计算昨日的值，这样才是节约资源的方式」）—— 那条走上面的
            # `SupplementThread.submit`，判据是 `freshness()` 的 `curve` 末日。
            want_curve = live_data.need_live_curve(
                cfg.period, cfg.factor_keys or [],
                getattr(fc, "trigger_keys", None) or [])
            # 期权同理（2026-12-11 用户）：只有「不粗于 1h（含 1h）+ 1h 档没断更」才订；
            # 日线级别 / 1h 档停更退到日频 ⇒ 只下载重算（上面的 SupplementThread）。
            want_opt = bool(need.get("opt")) and live_data.need_live_opt_tier(
                cfg.period, cfg.symbol, cfg.factor_keys or [],
                getattr(fc, "trigger_keys", None) or [])
            if not (want_curve or want_opt):
                return
            sub = {"curve": want_curve, "opt": want_opt}
            watch = live_data.watch_symbols(cfg.symbol, cfg.exchange, sub,
                                            cfg.period)
            syms = list(watch["opt"]) + (list(watch["curve"]) if want_curve else [])
            if not syms:
                return
            if not hasattr(self, "_live_aux"):
                self._live_aux = {}
            aux = self._live_aux.setdefault(
                f"{cfg.symbol}_{cfg.exchange}", live_data.LiveAux())
            # 展期取价只认真实合约那两位，别让期权合约混进(curve_syms 的用途)
            aux.set_watch(syms, watch["curve"] if want_curve else [])
            for s in syms:
                try:
                    self.feed.request_quote(s)
                except Exception:                       # noqa: BLE001
                    pass

    def _top_up(self, st: SlotState) -> None:
        """把引擎手上这份实时 K 线写回本地库，库里就不再停在几天前。

        🔴 **生产代码里没有任何调用点**（2026-12-03 用户问「实盘加载怎么还有
        写的动作」，就是看见了它）。2026-12-01 起就不每轮调，之后彻底没人用；
        现在只有自检 `补历史只认天勤` 拿它当口径判据。留着是**反面教材**：
        告诉后来的人「别再加回来」。真要补库走三条：内存补数段（不写库）、
        数据管理页盘后补数、换月当天一次（`_maybe_switch_topup`）。

        落的是**源周期**（5m / 1h）：15m / 30m / 2h / 4h 在库里本来就是由它们
        合并出来的，单独存一份读的时候根本对不上。`_subscribe` 现在一律订源
        周期，所以这里直接复用那份序列，不再为补库多订一条。

        失败不抛：补数据是锦上添花，不该把正在跑的策略打死。刚订阅时序列还
        没填充是常态（`ok=False`），下一 tick 再来。
        """
        if self.feed is None:
            return
        if is_stock(st.cfg.symbol, st.cfg.exchange):
            # 补库那条路写的是 `data_futures/*.csv`（期货 CSV 目录），A 股在
            # `stock.duckdb` 里，写错地方会凭空造出一堆假 CSV。股票的本地历史
            # 由 `download_stock_tq.py` / `download_stock_ts.py` 负责
            return
        src = topup.source_of(st.cfg.period)
        if src not in topup.SOURCE_PERIODS:
            return
        slot = (st.cfg.symbol, st.cfg.exchange, src)
        if slot in self._topped:
            return
        # 每轮总额度：几十条策略共享同一个品种时，失败重试不能把 worker 卡在
        # DuckDB 上。下一 tick 自然再试，补库慢几秒没关系，发单慢几分钟不行
        if getattr(self, "_topup_left", TOPUP_PER_TICK) <= 0:
            return
        now = time.time()

        # 🔴 补历史只认天勤（2026-11-30 用户）：行情源选了 CTP / 融航时，
        # `self._klines` 里的 bar 是柜台的，价格口径、合约代码都和主连库不是
        # 一回事。写进 data_tq 就是拿另一家的行情污染历史，将来回测和实盘
        # 对不上还查不出原因。柜台只负责**实时帧**，历史一律交给天勤的下载
        # 会话（`live_data` 的 `price_tq` 通道，后台线程、和当前行情源无关）。
        feed_src = str(getattr(self.feed, "source", "tq") or "tq")
        if feed_src != "tq":
            # 天勤下载要开会话，不能每根 bar 叫一次。10 分钟一轮；失败也只在
            # 日志里留一行，下一轮再试（这一点和 SupplementThread 自己的节流
            # 对齐，两级节流用同一个数，不会出现「上层催了、下层没动」）
            if now - self._top_try.get(slot, 0.0) < 600.0:
                return
            self._top_try[slot] = now
            if hasattr(self, "_topup_left"):
                self._topup_left -= 1
            live_data.SupplementThread.get().submit(
                st.cfg.symbol, st.cfg.exchange,
                {"price_tq": True, "price_period": src}, log=self._log)
            self._log(
                f"{st.title()}：行情源是 {self._feed_label()}，实时帧走柜台；"
                f"本地历史仍由天勤后台补（{src}）")
            return
        if now - self._top_try.get(slot, 0.0) < TOP_RETRY:
            return
        self._top_try[slot] = now
        if hasattr(self, "_topup_left"):
            self._topup_left -= 1
        serial = self._klines.get(self._skey(st.cfg))
        if serial is None or not len(serial):
            return
        r = topup.save(serial, st.cfg.symbol, st.cfg.exchange, src)
        if r.get("gap"):
            # 接缝有洞：库缺了几天，而手上这份序列也没有那几天（柜台账户的序列
            # 只有 300 根，就是从库里种进去的）。追加帮不上忙，得靠全量下载补。
            msg = (f"本地历史与实时段之间缺一截（{r['gap']}），"
                   "补库补不上，请在「数据管理」补该品种历史")
            if self._top_err.get(slot) != msg:
                self._top_err[slot] = msg
                self._log(f"{st.title()}：{msg}")
        if not r["ok"]:
            # 序列还没填充，或者库被别的连接锁着（下载器在跑、主线程正在读）。
            # 两种都值得过 2 秒再试 —— 一次写库失败就把这个品种永久放弃，
            # 会变成「启动那一刻刚好在读数据，之后就再也不补了」。
            why = r["error"] or "序列还没填充"
            if self._top_err.get(slot) != why:
                self._top_err[slot] = why
                self._log(f"{st.title()}：本地历史稍后再补（{why}）")
            return
        self._topped.add(slot)
        self._top_err.pop(slot, None)
        # 这次是我们自己写的库：把 stamp 记成「已读」，别让
        # `_refresh_db_stamp` 把 27 个品种的前复权历史全部重读一遍 ——
        # 自身写库写的是实时段，`merge_live` 合并时本来就会覆盖重叠那几根
        self._note_own_write()
        if r["added"]:
            self._log(f"{st.title()}：本地历史补到最新 +{r['added']} 根"
                      f"（{src}，到 {r['last']:%Y-%m-%d %H:%M}）")

    def _sync_underlying(self, st: SlotState, key: str) -> None:
        """把主连映射到真实合约。普通策略和截面腿共用这一处。

        换月留下的老合约必须记进 `retired`：`_rebalance` 靠它先平老仓、再开新仓，
        两条路径各写一份的话总有一条会漏。
        """
        q = self._quotes.get(key)
        und = getattr(q, "underlying_symbol", "") if q is not None else ""
        if und and und != st.underlying:
            if st.underlying and st.underlying not in st.retired:
                st.retired.append(st.underlying)
                self._log(f"{st.title()}：换月 {st.underlying} → {und}，老合约待清仓")
            if st.underlying:
                self._qfq_base.pop(key, None)
                getattr(self, "_history_tried", set()).discard(key)
                pending = getattr(self, "_history", {}).pop(key, None)
                if pending:
                    pending[0].cancel()
            st.underlying = und

    # ------------------------------------------------------------ 截面实盘
    #
    # 一条截面策略 = 一个`父状态机` + N 个`腿槽位`：
    #   父：整篮子算一次权重（cross_live.CrossLive）
    #   腿：拿父下发的手数，走引擎原来那套单合约下单 / 追单 / 账本 / 换月
    # 拆腿只为了复用那套状态机，**不是**让每个品种各算各的信号 —— 那会把横
    # 截面排序整个丢掉，是「看着在跑、实际另一条策略」的典型。

    def _cross_poll(self, st: SlotState) -> float:
        """日线截面腿的订阅轮询秒数；非日线截面 / 普通策略返回 0（不节流）。"""
        x = self._cross.get(self._child_of.get(st.cfg.sid, ""))
        if x is None:
            return 0.0
        try:
            sec = float(barclock.rt_sec(str(getattr(x.cfg, "period", "") or "")))
        except Exception:  # noqa: BLE001 - 周期不认识就别节流，按老行为走
            return 0.0
        return DAILY_CROSS_POLL_SEC if sec >= 86400 else 0.0

    def _cross_leg_state(self, st: SlotState, df: pd.DataFrame) -> None:
        """截面腿的显示 / 理论口径。目标手数已经由父写好，这里不碰它。

        普通策略走 `_theo_lots_qty()` 是为了把「开仓那一根的手数」锁住；截面没有
        「开仓那一根」，权重每 N 天才变一次，所以 `theo_lots` 留 0，让
        `_theo_lots_qty()` 退回 `st.lots` —— 我们正是按 |target| 写的它。
        """
        tgt = int(st.target or 0)
        sig = 1 if tgt > 0 else (-1 if tgt < 0 else 0)
        st.signal = sig
        # 🔴 **不在这里**放行 `_seed_theo`（2026-11-30）。以前这里写
        # `st.sig_ok = True`，理由是「腿的 target 是父级写进来的真值」——
        # 但父级只在**调仓日**才算权重（`_cross_step` 里 `due()` 不过就直接
        # return），加载后第一次 `_refresh_signal` 跑进来时 `target` 还是
        # dataclass 的初始 0。基线就被落成 0，等父级过几十分钟算出 +39，
        # `delta = 39 − 0` 被当成**新开仓**，账户从 39 变 78。
        # 现场就是 09:00 开 39 手 @3915、10:30 又开 39 手 @3965。
        # 放行改成父级真的写下 target 那一刻（`_cross_step` 末尾）。
        # 剩下两行照写：界面「理论 / 盈亏」列要靠 signal 和 lots 显示。
        st.lots = abs(tgt)
        st.theo_lots, st.theo_lots_sig, st.theo_lots_src = 0, 0, ""
        # 方向变了才记建仓价；同向不加价（`_put_theo` 的同级不覆盖规则）。
        # 父那一轮算失败时 df 可能是 None —— 此时仍能拿合约最新价记一笔
        #
        # 🔴 冷启动播种过的腿（`theo_src == "bt"`）在这里**不会被盖掉**：`bt`
        # 和 `sig` 同档，`_put_theo` 的「同档不覆盖」正好挡住这一句，建仓价
        # 保持回测那一笔的真实值。真翻向（sig 变了）才允许用现价重记 —— 那确实
        # 是新开的一仓。2026-12-01 之前这里没有档位保护，每拍都把建仓价刷成
        # 现价、建仓日刷成今天，`_slot_pnl` 的两档基准就永远退化成一档。
        px = (self._mark_price(st, df) if df is not None and len(df)
              else self._last_px(st.underlying))
        self._sync_theo_entry(st, px)

    def _cross_refresh(self) -> None:
        """每轮 tick 开头调一次：给每条在跑的截面策略算权重、下目标。

        🔴 必须预算 + 轮转（2026-11-30）：这一句在逐槽位循环**之前**，原先
        一轮把十几条截面全算完，单条最长 9.68 秒 ⇒ 一次 tick 就能卡住几分钟，
        LC / T / PK 的 10:40 bar 到 10:48 才发出去。现在：有新 bar 的先算，
        同样新的按上次处理时间轮转；预算用完留给下一 tick。
        跳过的篮子下一轮还在，目标不变 ⇒ 腿那一层不会误下单。
        """
        now = time.monotonic()
        jobs: list = []
        for pid, x in list(self._cross.items()):
            kids = self._groups.get(pid) or []
            sts = [self._slots[s] for s in kids if s in self._slots]
            if not sts or not any(s.running for s in sts):
                continue
            # 「有新 bar」= 至少一条腿的缓存 bar_id 落后于实时序列。
            # 日线篮子一整天都不换 bar ⇒ 这里直接不排队，连 `_cross_frames`
            # 和订阅都不碰（用户 2026-11-30：日线截面只在调仓日算）。
            pending = 0
            missing = 0
            for s in sts:
                kl = self._klines.get(self._skey(s.cfg))
                if kl is None or not len(kl):
                    missing += 1
                    continue
                got = x.frames.get(s.cfg.key())
                if got is None or int(kl["datetime"].iloc[-1]) != int(got[0]):
                    pending += 1
            if not (pending or missing or x.sig is None):
                continue
            cold = x.sig is None
            if cold and getattr(self, "_parallel", False):
                if any(s.running and self._warming(s) for s in sts):
                    continue
                if any(s.running and s.based and s.due_since
                       and self._child_of.get(s.cfg.sid) not in self._cross
                       for s in self._slots.values()):
                    continue
            jobs.append(((cold, not pending),
                         -(now - self._cross_last.get(pid, 0.0)),
                         pid, x, sts))
        jobs.sort(key=lambda j: (j[0], j[1]))
        spent = 0.0
        for _pending, _age, pid, x, sts in jobs:
            t0 = time.monotonic()
            try:
                self._cross_step(pid, x, sts)
            except Exception as exc:                  # noqa: BLE001
                why = f"截面计算失败：{type(exc).__name__}: {exc}"
                for s in sts:
                    if s.running and not s.error:
                        s.error = why
                self._diagw("XSEC", f"{x.cfg.title()}：{why}")
            finally:
                self._cross_last[pid] = time.monotonic()
                spent += time.monotonic() - t0
            if spent >= CROSS_BUDGET_SEC:
                break

    def _cross_frames(self, x, sts: list) -> tuple[dict, str]:
        """整篮子的行情，**按 (腿, bar_id) 缓存**。

        截面排序用的是同一时刻的一行横截面 —— 一条腿已经换到新 bar、另一条还停在
        上一根时算出来的强弱是假的，所以这里在算之前先把所有腿的帧对齐到各自最新
        的那根，再交给 `CrossLive`。
        """
        out: dict = {}
        for st in sts:
            _subscribe_slot(self, st)
            key = self._skey(st.cfg)
            kl = self._klines.get(key)
            if kl is None or not len(kl):
                return {}, (f"{st.cfg.symbol} 行情未就绪（{self._feed_label()}）："
                            "截面要等齐一篮子才算")
            last = int(kl["datetime"].iloc[-1])
            k = st.cfg.key()
            got = x.frames.get(k)
            if got is None or got[0] != last:
                self._sync_underlying(st, key)
                df = self._signal_frame_cached(st, kl)
                if df is None or df.empty or not st.frame_ok:
                    # 🔴 **换月不许整篮停**（2026-12-04 用户：截面策略里一个品种换月，
                    # 整条截面就不算了）。截面是一篮子同时刻的横截面，缺一条腿本来
                    # 就没法排序；但「那条腿只是最后几根 bar 的复权因子待重刷」和
                    # 「那条腿根本没数据」是两回事 —— 前者用「库尾为止」的前复权历史
                    # 就能继续（价格链连续，不会拿 `adj_factor=1.0` 造出假跳空），
                    # 后者才该等。
                    # 因子重刷走 `_maybe_switch_topup()`（叫天勤写库 + 按新切换表重刷），
                    # 完成之后 `_refresh_db_stamp()` 会让 `_qfq_base` 作废、自动恢复全量。
                    df = self._cross_history_only(st)
                    if df is None or df.empty:
                        return {}, (f"{st.cfg.symbol}：{st.frame_note or '行情帧不可用'}，"
                                    "截面本轮不算（保持上一组权重）")
                    note = (f"{st.cfg.symbol}：{st.frame_note or '行情帧降级'}"
                            " → 该腿改按「库尾为止」的前复权历史参与，不整篮停")
                    if getattr(st, "_cross_fb_note", "") != note:
                        st._cross_fb_note = note
                        self._diagw("XSEC", f"{x.cfg.title()}：{note}")
                if len(df) > 1 and barclock.tail_is_live(
                        df.index[-1], st.cfg.symbol, st.cfg.exchange, st.cfg.period):
                    # 和 `_refresh_signal` 同一条规矩：最后一根还在走，不算它
                    df = df.iloc[:-1]
                # 价格空间合约要跟着帧穿过 trim / 挂衍生列（`attach_for_period`
                # 会返回新表、把 attrs 丢光）——截面冷启动播种靠它写 `theo_sym`
                roll_space = str(getattr(df, "attrs", {}).get("roll_space", "") or "")
                df = self._with_aux(st, df)
                if roll_space:
                    df.attrs["roll_space"] = roll_space
                x.put(k, last, df)
                st.last_bar = last
            out[k] = x.get(k)
        return out, ""

    def _cross_history_only(self, st: SlotState) -> pd.DataFrame | None:
        """该腿拿不到可用帧时，退回「库尾为止」的前复权历史。

        只用在截面里（`_cross_frames`）。单品种的 `_refresh_signal` 仍然宁可不算
        也不拿半截数据 —— 那里一个品种就是一条策略，宁可不交易也不能瞎算；而截面
        是一篮子排序，缺一条腿的代价是**整篮停摆**，比这一条腿少几根新 bar 糟得多。
        """
        base = self._qfq_base.get(self._skey(st.cfg))
        if base is None or base.empty:
            return None
        df = base.copy()
        if len(df) > 1 and barclock.tail_is_live(
                df.index[-1], st.cfg.symbol, st.cfg.exchange, st.cfg.period):
            df = df.iloc[:-1]
        if len(df) < 2:
            return None
        # 这份是 `_qfq_base`（`load_main(qfq)` 的缓存），价格空间锚在库尾那根的
        # 交易日主力上 —— 记下来，截面播种时 `theo_sym` 才不会再折一次。
        space = ""
        try:
            rec_sp = self._roll_table(st)
            d_sp = _td_vec([df.index[-1]])[0]
            space = _contract_on_day(rec_sp, f"{d_sp:%Y-%m-%d}")
        except Exception:                        # noqa: BLE001 - 没表就老口径
            space = ""
        try:
            df = self._with_aux(st, df)
        except Exception:                        # noqa: BLE001 - 衍生列拿不到也要能算
            pass
        df = _fill_trading_day(df)
        if space:
            df.attrs["roll_space"] = space
        return df

    def _cross_load_period(self, cfg, period: str) -> dict:
        """截面第一步 / 第二步专用周期的**全品种**行情（前复权 + 衍生列 + 同区间）。

        和研究页 `_frames_for()` / 组合页 `loader` 同一套口径：前复权、用
        `replay.window_of()` 裁同一刀。少一步，5 分钟策略用日线筛池就会拿到另一
        条曲线。
        """
        mk = replay.market_of(cfg)
        out: dict = {}
        for key in (getattr(cfg, "symbols", None) or []):
            sym, ex = replay.split_key(key, mk)
            try:
                df = self._aux_frame(
                    tqdata.load_main(sym, ex, period, adjust="qfq"), sym, ex, period)
            except Exception:                         # noqa: BLE001 - 缺一个品种不拦整组
                continue
            if df is None or df.empty:
                continue
            # 实盘侧：`bt_end` 必须忽略，否则区间设在过去会让筛池帧是空的
            df = replay.window_of(df, cfg, live=True)
            if df is not None and not df.empty:
                out[key] = df
        return out

    def _cross_other_frames(self, cfg, idx):
        """第一步 / 第二步专用周期 + 跨周期因子实例的行情。按**自然日**缓存。

        这些帧是日线级的，一天只变一次；每根 bar 重读几十个 CSV 是纯浪费。缓存
        的键带上 bar 那一天，跨日自动失效 —— 不引入「永远不更新」的陈旧数据。
        """
        base = str(getattr(cfg, "period", "") or "1d")
        day = pd.Timestamp(idx[-1]).normalize()
        out: list[dict | None] = []
        for name in ("cross_step1_period", "cross_step2_period"):
            p = str(getattr(cfg, name, "") or "")
            if not p or p == base:
                out.append(None)
                continue
            ck = (str(getattr(cfg, "sid", "") or ""), p)
            got = self._xperiod.get(ck)
            if got is None or got[0] != day:
                got = (day, self._cross_load_period(cfg, p))
                self._xperiod[ck] = got
            frames2 = got[1]
            # 和 `cross.run()` 同一条判据：配了周期却没取够行情 ⇒ 退回策略周期
            out.append(frames2 if len(frames2) >= cross_live.CX.MIN_CROSS else None)

        fc = replay.factor_config(getattr(cfg, "factor_cfg", {}) or {})
        keys = (list(getattr(cfg, "factor_keys", []) or [])
                + list(getattr(cfg, "timing_factor_keys", []) or []))
        sid = str(getattr(cfg, "sid", "") or "")
        got = self._xextra.get(sid)
        if got is None or got[0] != day:
            mk = replay.market_of(cfg)
            ex: dict = {}
            for key in (getattr(cfg, "symbols", None) or []):
                sym, exn = replay.split_key(key, mk)
                per = fstrat.period_frames(
                    fc, keys, base,
                    lambda p, _s=sym, _e=exn: self._aux_frame(
                        tqdata.load_main(_s, _e, p, adjust="qfq"), _s, _e, p),
                    extra_keys=list(getattr(fc, "trigger_keys", None) or []))
                if per:
                    ex[key] = per
            got = (day, ex)
            self._xextra[sid] = got
        return out[0], out[1], got[1]

    def _cross_step(self, pid: str, x, sts: list) -> None:
        """一条截面策略的一次推进：齐帧 → 判调仓 → 权重折手数 → 写各腿 target。"""
        # 🔴 日线篮子只在**固定调仓时刻**预测（2026-11-30 用户）：全夜盘 21:05，
        # 含无夜盘商品 09:05，含金融期货 09:35。其余 tick 连行情都不去整理，
        # 一整天无数次空转正是 10:40 bar 拖到 10:48 发单的一部分原因。
        daily = False
        sched_td = ""
        try:
            daily = float(barclock.rt_sec(
                str(getattr(x.cfg, "period", "") or ""))) >= 86400
        except Exception:  # noqa: BLE001
            pass
        if daily:
            if not getattr(x, "sched_hm", (0, 0)) or x.sched_hm == (0, 0):
                x.sched_hm = cross_live.scheduled_clock(x.cfg)
            now = pd.Timestamp.now()
            try:
                # 🔴 单根夜盘时间戳不能喂 tqdata.trading_days()——那套映射依赖
                # 同批输入里的日盘时间戳，只有 21:05 一根时 day_session 为空，
                # 会落回当天（11-30 夜盘被写成 11-30，本该是 12-01）。统一走
                # cross_live.scheduled_trading_day()（daylimit 口径）。
                td = cross_live.scheduled_trading_day(now)
            except Exception:  # noqa: BLE001
                td = now.strftime("%Y-%m-%d")
            hm = tuple(x.sched_hm)
            want = hm[0] * 60 + hm[1]
            at = now.hour * 60 + now.minute
            allowed = False
            sched_td = ""
            if x.sig is None:
                allowed = True          # 冷启动：先按回测末态播种理论仓
                # 冷启动发生在调仓时刻**之后**时也要记下今天已算过，否则下一 tick
                # 会被当成「今天还没调仓」重新现算，把刚播种的回测末笔覆盖掉。
                if at >= want:
                    sched_td = td
            elif x.sched_day != td:
                if at >= want:
                    allowed = True
                    sched_td = td
                elif (hm == (21, 5) and at >= 9 * 60 + 5
                      and x.last_calc_at is not None
                      and (now - pd.Timestamp(x.last_calc_at)).total_seconds()
                      > 16 * 3600):
                    # 21:05 属于上一日历日的夜盘。节前那晚没夜盘就顺延到
                    # 今天 09:05；昨晚刚算过则不重复
                    allowed = True
                    sched_td = td
            if not allowed:
                return
        # 截面 ML：离线产物只挂一次。没产物 / 配置对不上时**不许动仓** ——
        # `ml_ready=False` 会让 tick 里的调仓整段跳过，界面显示真实原因；
        # 「先拿空信号把仓平了再说」在实盘上就是白交手续费。
        if str(getattr(x.cfg, "factor_mode", "") or "") == "ml" and x.ml is None:
            pred, why_ml = cross_ml.load_for_live(x.cfg)
            if pred is None:
                for s in sts:
                    s.ml_ready = False
                    s.ml_age = 0.0
                    s.ml_why = why_ml
                self._diagw("XML", f"{x.cfg.title()}：{why_ml}")
                return
            x.ml = pred
            for s in sts:
                s.ml_ready = True
                s.ml_why = ""
            if why_ml:
                self._diagw("XML", f"{x.cfg.title()}：{why_ml}")
        if x.ml is not None:
            age = float(getattr(x.ml, "age_days", 0.0) or 0.0)
            for s in sts:
                s.ml_age = age
        frames, why = self._cross_frames(x, sts)
        if not frames:
            for s in sts:
                if s.running:
                    self._note_once(s, why)
            return
        # 🔴 冷启动理论仓 = 回测末笔手数（用户 2026-12-01 定稿）。
        # 以前这里直接用 `targets_from_weights(w, ..., _mark_price(...))` 现算，
        # 而现价 / 杠杆 / 调仓行在盘中都会飘：化工 SA 回测末笔 112 手，界面按
        # w=-0.609 + 当前价折出 123 手，用户看到的就是「理论仓不对」。
        # 只在 CrossLive 建好后播种一次；播完把 at_row 钉在当前行，下一 tick
        # 不会因 frame_sig 变化又重算；真到下一个调仓行才允许改 target。
        if x.bt_targets is None:
            s1, s2, extra = self._cross_other_frames(
                x.cfg, cross_live.union_index(frames))
            seed = cross_live.backtest_terminal_positions(
                x.cfg, x.bt, frames,
                step1_frames=s1, step2_frames=s2,
                factor_extra=extra, timing_extra=extra)
            if seed is not None:
                x.bt_targets = {str(k): int((v or {}).get("lots", 0) or 0)
                                for k, v in seed.items()}
                x.bt_at = pd.Timestamp.now()
                applied = 0
                overnight = 0
                today_td = daylimit.trading_day()
                for s in sts:
                    key = s.cfg.key()
                    if key not in seed:
                        continue
                    info = seed.get(key) or {}
                    want = int(info.get("lots", 0) or 0)
                    prev = int(s.target or 0)
                    s.target = want
                    # 用户 2026-12-01 定稿的最小闭环：回测末笔直接落成发单基线。
                    # 理论仓取这个已播种值；下一次真调仓发 target−based_target，
                    # 发单成功后由 `_rebalance` 把 target 赋回 based_target。
                    s.based_target = want
                    s.based = True
                    s.theo_lots = abs(want)
                    s.theo_lots_sig = 1 if want > 0 else (-1 if want < 0 else 0)
                    s.theo_lots_src = THEO_BT
                    s.sig_ok = True
                    # 🔴 建仓价 / 建仓日也一并落成**回测那一笔的真实值**（用户
                    # 2026-12-01：「当日盈亏和持仓盈亏要按其余策略的方式显示」）。
                    # 以前这里什么都不写，留给 `_sync_theo_entry` 用「此刻的现价 +
                    # 今天的交易日」补 —— 于是 `_slot_pnl` 里「这笔仓是不是今天
                    # 建的」恒判「是」，两档基准退化成一档，两个数字一模一样。
                    px0 = float(info.get("entry_px", 0.0) or 0.0)
                    day0 = str(info.get("entry_day", "") or "")
                    if want and px0 > 0:
                        s.theo_px = px0
                        s.theo_day = day0
                        s.theo_sig = 1 if want > 0 else -1
                        s.theo_src = THEO_BT
                        # 建仓价 `entry_px` 是那份帧的前复权价 ⇒ 属于**帧价格空间
                        # 所锚的合约**（`_roll_merge` 已把它折到实时段末根的合约上，
                        # 与「帧最后一根是哪天」无关 —— 最后一根常被 iloc[:-1] 切掉，
                        # 换月日切掉后就停在老合约的交易日上）。照最后一根日期取
                        # 会写错成 jm2701，`_slot_pnl` 再乘一次 0.907785 ⇒ 建仓价
                        # 二次折算（JM 2026-12-16 +57 万里多算 34 万）。
                        try:
                            fr = frames.get(key)
                            rec = self._roll_table(s)
                            space = str(getattr(fr, "attrs", {}).get("roll_space", "")
                                        or "") if fr is not None else ""
                            if not space:
                                d_last = (_td_vec([fr.index[-1]])[0]
                                          if fr is not None and len(fr) else None)
                                space = (_contract_on_day(rec, f"{d_last:%Y-%m-%d}")
                                         if d_last is not None else "")
                            s.theo_sym = space
                        except Exception:            # noqa: BLE001 - 没表就老口径
                            s.theo_sym = ""
                        # 建仓日不是今天 ⇒ 这一腿算隔夜仓，当日盈亏按昨收盯市
                        if day0 and day0 < today_td:
                            overnight += 1
                    else:
                        # 这一腿回测末态是空仓：理论仓 0，建仓价一起清掉
                        s.theo_px, s.theo_day, s.theo_sig, s.theo_src = \
                            0.0, "", 0, ""
                        s.theo_sym = ""
                    if want != prev:
                        applied += 1
                if sched_td:
                    x.sched_day = sched_td
                x.due(frames)          # 只为拿到 x.row，随后钉住当前调仓行
                if x.row is not None:
                    x.at_row = x.row
                x.sig = x.frame_sig()
                x.last_calc_at = pd.Timestamp.now()
                self._diagw("XSEC", f"{x.cfg.title()}：按回测末笔播种理论仓 "
                                    f"{applied} 条腿（不再按现价折算）；"
                                    f"{overnight} 条是隔夜仓（当日盈亏按昨收）")
                return
        sig = x.frame_sig()
        if sig == x.sig:
            return                              # 一篮子一根 bar 只算一次
        x.sig = sig
        due, why = x.due(frames)
        if not due:
            if x.n_calc:
                self._diagw("XSEC", f"{x.cfg.title()}：{why}")
            return

        s1, s2, extra = self._cross_other_frames(x.cfg, cross_live.union_index(frames))
        w, note = x.decide(frames, step1_frames=s1, step2_frames=s2,
                           factor_extra=extra, timing_extra=extra)
        if w is None:
            self._diagw("XSEC", f"{x.cfg.title()}：{note}")
            return

        # 权重 → 手数：特征是「占本金的百分比」（Σ|w| 已经是杠杆倍数），所以
        # 名义额 = 本金 × w，手数 = 名义额 ÷ (真实价 × 合约乘数)
        by_key = {s.cfg.key(): s for s in sts}
        principal = float(getattr(x.cfg, "principal", 0) or 0)
        mults = cross_live.CX.mult_vector(frames)
        legs = [(s.cfg.key(), int(s.target or 0)) for s in sts]

        def _price(key):
            # 🔴 **必须用调仓那一根（权重行）的收盘价，不能用当前最新价，也不
            # 能用帧末价**：
            #   · `_mark_price` 取的是实时报价，每个 tick 都在变 —— 手数每 tick
            #     都在漂，重新加载后又是一个数；
            #   · 帧末也不稳：`decide()` 只在调仓行变化时才重算，而 step>1 时
            #     最近调仓行往往早于帧末好几根（日线截面按固定时刻算更明显），
            #     同一组权重拿帧末 close 折手数，等于用了调仓日之后的行情，
            #     多来一根 bar / 重启一次手数就变。
            # 回测 `trades_from_weights` 是 `|w| × f0 / (p0 × mt)`，`p0` 就是
            # 权重行那根的 close（前复权），`f0` 是同行的 `price_scale`；
            # 所以这里锁 `x.at`（`_weights_once` 写下的权重行时间戳）那一根，
            # `close / price_scale` 还原成原始价，和回测同一个数。
            fr = frames.get(key)
            if fr is not None and len(fr):
                try:
                    j = len(fr) - 1
                    try:
                        at = getattr(x, "at", None)
                        if at is not None:
                            ts = pd.Timestamp(at)
                            pos = int(fr.index.get_indexer([ts])[0])
                            if pos < 0:
                                pos = int(fr.index.searchsorted(ts, side="right")) - 1
                            if 0 <= pos < len(fr):
                                j = pos
                    except Exception:            # noqa: BLE001 - 定位失败退帧末
                        j = len(fr) - 1
                    px = float(fr["close"].iloc[j])
                    try:
                        sc = float(fr["price_scale"].iloc[j])
                    except Exception:            # noqa: BLE001
                        sc = 1.0
                    if sc > 0 and math.isfinite(sc):
                        px = px / sc
                    if px > 0 and math.isfinite(px):
                        return px
                except Exception:                # noqa: BLE001 - 退回旧口径
                    pass
            s = by_key.get(key)
            return self._mark_price(s, frames[key]) if s is not None else 0.0

        def _mult(key):
            s = by_key.get(key)
            v = float(mults.get(key, 0) or 0)
            if v <= 0 and s is not None:
                v = self._volume_multiple(s)
            return v

        target = cross_live.targets_from_weights(w, legs, principal, _price, _mult)
        changed = 0
        for s in sts:
            key = s.cfg.key()
            # 权重先写，界面展开子行时才有「这条腿为什么是这几手」的根据。
            # 只在权重真的算出来时写；`w` 里没这个键（数据缺）保持上一次值。
            if key in w.index:
                s.cross_w = float(w.get(key, 0.0) or 0.0)
            prev = int(s.target or 0)
            new = int(target.get(key, prev))
            if new != prev:
                s.target = new
                # 回测末笔播种只管冷启动那一次；后面真调仓了就不再是 bt 档
                if str(getattr(s, "theo_lots_src", "") or "") == THEO_BT:
                    s.theo_lots_src = ""
                changed += 1
                prog = getattr(x.cfg, "note", "") or ""
                self._diagw("XTG", f"{x.cfg.title()}{prog}：{key} "
                                   f"{prev:+d} → {new:+d} 手（w={float(w.get(key, 0)):+.3f}）")
        self._diagw("XSEC", f"{x.cfg.title()}：{note}；"
                            f"{changed} 条腿目标变化；算权重 {x.cost:.2f} 秒")
        # 真算出来了才记「今天按点算过」：行情没齐 / 算失败时下一 tick 还能重试
        if sched_td:
            x.sched_day = sched_td
        # 🔴 到这里才算「这一篮子的目标仓真的算出来了」⇒ 放行 `_seed_theo`
        # （2026-11-30）。_cross_leg_state 不再提前放行：它跑的时候 target 还
        # 可能是初始 0，基线落成 0 之后父级第一次算出 +39 会被当成新开仓，
        # 账户直接变成两倍。**必须放在写完之后**，同一拍里 `_rebalance` 就会
        # 拿这个 target 播种 `based_target`，delta=0，一手不发。
        for s in sts:
            s.sig_ok = True
        x.last_calc_at = pd.Timestamp.now()

    def _signal_version(self, st, kl):
        """Compare the live bar boundary and most recent closed input, not live ticks."""
        key = self._skey(st.cfg)
        if kl is None or not len(kl):
            return None
        tail = tuple(str(kl[c].iloc[-2]) for c in ("datetime", "open", "high", "low",
                     "close", "volume", "open_oi", "close_oi") if c in kl) if len(kl) > 1 else ()
        quote = self._quotes.get(key)
        return (id(st), key, int(kl["datetime"].iloc[-1]), tail,
                self.feed.generation, self._qfq_stamp, st.underlying,
                getattr(quote, "underlying_symbol", ""), id(self.api),
                self._open_now(st.cfg))

    def _current_bar(self, st, version):
        kl = self._klines.get(self._skey(st.cfg))
        return (st.running and self._slots.get(st.cfg.sid) is st
                and version == self._signal_version(st, kl))

    def _job_valid(self, st, job):
        return (st.based != job.seed and st.cfg == job.inputs.cfg
                and self._current_bar(st, job.version))

    def _refresh_signal(self, st: SlotState, *, dispatch=False, ready=None):
        if not getattr(self, "_parallel", False):
            _subscribe_slot(self, st)
        pid = self._child_of.get(st.cfg.sid, "")
        if pid in self._cross:
            # 截面腿**不算自己的信号**：它的 target 是父级按一篮子权重算好后直接
            # 写进来的。在这里走普通 _signal() 会用「这条腿自己的规则 / 因子」
            # 算出一个毫无关系的数，把父级的目标盖掉 —— 那就是「看着在跑、
            # 实际是另一条策略」。这里只补齐显示 / 理论列要用的几个字段
            self._cross_leg_state(st, self._cross[pid].get(st.cfg.key()))
            return
        # 🔴 非交易时段**照常算信号，只是不下单**。老写法在这里直接 return，
        # 结果面板上的理论仓位一直是 0，用户以为「策略没仓 / 台账没了」
        # （2026-11-17 两次误判都是它）。收盘后模拟账户还在长的那根 bar 会被
        # 下面 `iloc[:-1]` 切掉，算的是最后一根真 bar；下单链路在 `tick()` 里
        # 整段跳过，`_send` 还有最后一道闸 —— 一笔也发不出去。
        open_now = self._open_now(st.cfg)
        key = self._skey(st.cfg)
        kl = self._klines.get(key)
        if kl is None or not len(kl):
            # 行情没订上（行情源没连、或者还没回填）。以前这里直接 return，
            # 界面继续显示上一次算出的目标 —— 「信号消失」在现场就是这么发生的
            src = self._feed_label()
            self._note_once(
                st, f"行情未就绪（{src}）：算不出信号，理论仓位保持上次值"
                    f"{'，原因：' + self.feed.error if self.feed is not None and self.feed.error else ''}")
            return
        if getattr(self, "_parallel", False) and not st.based and ready is None:
            checked_at = time.monotonic()
            self._ensure_live_data(st)
            check_ms = (time.monotonic()-checked_at)*1000
            if self._profile_enabled and check_ms >= 100:
                live_profile.emit("freshness", runner=id(self), sid=st.cfg.sid,
                                  elapsed_ms=round(check_ms, 1))
        self._sync_underlying(st, key)
        # 必须 `.iloc[-1]`：天勤的 kline 是 DataFrame，`kl["datetime"]` 是带
        # RangeIndex 的 Series，`series[-1]` 走的是**按标签**取值，直接抛
        # `KeyError: -1`。这一行曾经让每条策略在第一个 tick 就停机。
        last = int(kl["datetime"].iloc[-1])
        if last == st.last_bar:
            # 同一根 bar 里不重算行情。**但机器学习的信号是后台线程算的** ——
            # 算完那一刻往往还没来新 bar（收盘之后更是永远等不到下一根），
            # 如果这里直接返回，缓存里算好的信号就没人来读，界面会一直停在
            # 「计算中」，直到下一个交易时段。所以同一根 bar 里也留一条缝：
            # 只读缓存，不重算行情、不重新提交。
            if self._is_ml(st.cfg) and not st.ml_ready:
                self._pick_ml_signal(st)
            return
        if (getattr(self, "_parallel", False) and not st.due_since and ready is None):
            # A bar arrived after the scheduling snapshot. Defer to the next turn
            # rather than bypassing the budget through the same-bar fast path.
            st.due_since = time.monotonic()
            return False
        if ready is not None:
            # All state changes, including theoretical position and logging, stay
            # on the account thread. Do not rebuild a different frame on resume.
            if not self._job_valid(st, ready):
                return False
            result, finished = ready.future.result()
            if isinstance(ready.inputs, _FrameWork):
                work = ready.inputs
                # Corrections may land further back than the latest closed bar.
                if (self._qfq_base.get(key) is not work._qfq_base.get(key)
                        or not work.kl.iloc[:-1].equals(kl.iloc[:-1])):
                    if self._profile_enabled:
                        live_profile.emit("discard", runner=id(self), sid=st.cfg.sid,
                                          reason="history_revision")
                    return False
                work.commit(self, st)
                st._profile_details.update(frame_worker=True,
                                           snapshot_ms=round(ready.frame_ms-ready.inputs.frame_ms, 1))
            df = full = ready.inputs.frame
            st.last_bar = last
            st._profile_frame_ms = ready.frame_ms
            begin = time.monotonic()
            st.signal = self._apply_signal(st, ready.inputs, result)
            st._profile_signal_ms = ready.prepare_ms + result[-1] + (time.monotonic()-begin)*1000
            st._profile_details.update(parallel=True, prepare_ms=round(ready.prepare_ms, 1),
                                       worker_wait_ms=round(max(0., (finished-ready.started)*1000
                                           - ready.frame_ms - ready.prepare_ms - result[-1]), 1),
                                       collect_ms=round((begin-finished)*1000, 1))
        else:
            previous = st.last_bar
            version = self._signal_version(st, kl) if dispatch else None
            if (dispatch and type(self)._signal_frame_cached is PortfolioRunner._signal_frame_cached
                    and self._qfq_base.get(key) is not None):
                work = _FrameWork(self, st, kl, key, open_now)
                if not self._current_bar(st, version) or self._signal_version(st, work.kl) != version:
                    return False
                st.factor_signal_cache = None
                job = live_compute.Pending(
                    work, None, version, st.last_proc,
                    max(0., st.last_proc-st.due_since)*1000 if st.due_since else 0.,
                    (time.monotonic()-st.last_proc)*1000, 0., not st.based, self._signal_ready)
                job.submit()
                self._jobs[st.cfg.sid] = job
                return False
            st.last_bar = last
            _prof_t0 = time.monotonic()
            df = self._signal_frame_cached(st, kl)
            st._profile_frame_ms = (time.monotonic() - _prof_t0) * 1000.0
            if not st.frame_ok:
                # 🔴 降级帧（没有本地前复权历史 / 库没补上 / 库里有断口）：**这一轮
                # 不算信号、不动目标仓、不写理论值**，等下一轮重读成功再恢复。
                #
                # 为什么不再「将就用原始价」：用户 2026-11-23 报「白银基本面分位组合
                # 回测最后一笔 11-18 就平了、持仓应该是 0，界面理论还显示 −2」——
                # 那条策略当时跑的就是「没有本地历史，用实时原始价 2643 根」。原始价
                # 带着换月跳空，算出来的 signal 和回测压根不是两回事。同一类事故
                # 2026-11-20 也发生过（铅按 15,740 记建仓，回测是 15,545）。
                #
                # `target` 保持上一次的值是**故意**的：写成 0 会让 `_rebalance` 把仓
                # 全平掉，一次读库失败就清仓比不交易糟糕得多。
                self._note_once(
                    st, f"{st.frame_note} ⇒ 本轮暂停算信号（理论列与下单都不动，"
                        "等本地历史读回来）")
                return
            # 最后一根是正在走的活 bar，**K 线内策略要用它**（「当日开盘价」在一天
            # 的第一根上就是它自己）。下面那行 `iloc[:-1]` 只是给「收盘定信号」的
            # 老策略用的副本，`full` 留给 `_ib_arm`
            full = df
            # 🔴 只有**还在走**的最后一根才切。原来无条件 `iloc[:-1]`，收盘之后那条
            # 已经走完了还照样切掉 —— 日线策略最惨：11-19 收盘后实时序列里已经有
            # 11-19 那根，切掉就还在用 11-18 的信号，而回测用的是 11-19（2026-11-19
            # 17:53 的 live.log 实测：末根=2026-11-18 00:00，当天是 11-19）。这就是
            # 「盘中出信号、更新数据/重载之后又没了」的一条直接来源。
            #
            # 🔴 **非交易时段也要切**（2026-12-02 用户）：最后一根刚收盘，它的信号
            # 要到**下一根开盘**才执行 —— 理论仓必须和发单同一时刻才变。
            # 现场（棕榈油日线）：12-01 15:07 收盘后账户重连，重载那一刻拿已经收盘
            # 的 12-01 那根算出「+0 → −2」，理论仓提前变了；`_seed_theo()` 又把发单
            # 基线（`based_target`）一起落成 −2 ⇒ 21:00 夜盘开盘 `delta = −2 −(−2) = 0`，
            # **一单没发**，账户一直是 0，界面却写着理论 −2（live.log 20:42 那条
            # `[MM] 目标 −2 账户 净+0`）。
            #
            # 切掉之后：收盘后 `target` = 决定「当前持仓」的那根（signal(t−1)），
            # 下一根开盘 `live_tail` 变真、只切一根 ⇒ 拿到 signal(t) ⇒ target 才变、
            # 才发单。顺带把重启基线也修正了（种下的是真持仓，不是明天的仓）。
            #
            # ⚠ 盘中尾根**不是** live（断流 / 补数滞后，11-19 那种）时仍按老规矩不切：
            # 那时手里最后一根是「上一根」，它就是当前持仓的依据，多切一根等于倒退两根。
            live_tail = bool(len(df)) and barclock.tail_is_live(
                df.index[-1], st.cfg.symbol, st.cfg.exchange, st.cfg.period)
            if len(df) > 1 and (live_tail or not open_now):
                df = df.iloc[:-1]
            if len(df) < MIN_BARS:
                # 静默 return 是最糟的一种：界面上只看到「理论 0 手」，谁也想不到
                # 是因为手上只有几根 bar。柜台账户尤其容易撞上 —— 它没有回填历史的
                # 能力，序列全靠本地库种进去的 300 根。
                if len(df):
                    note = f"K 线只有 {len(df)} 根（要 {MIN_BARS} 根），先不算信号"
                    if st.last_action != note:
                        st.last_action = note
                        self._log(f"{st.title()}：{note}")
                return
            if self._is_ml(st.cfg):
                # 机器学习：整段历史重走一遍要几十秒，交给后台线程，这一 tick 只读缓存
                # 有训练产物时走「只预测」快路径（几秒），没有才退回后台重训（几十秒）
                #
                # 手数先在这里算好：它和信号无关，只跟价格 / ATR 有关；而信号从后台
                # 回来时**往往没有新 bar**（收盘之后更是永远等不到），那一刻现算手数
                # 既没有 df 也没有意义
                # 基准手数用**已收盘帧的末根收盘价**，不用实时盘口最新价
                # （后者每 tick 都变，重载/刷新一次手数就变一个数）
                try:
                    _px0 = float(df["close"].iloc[-1])
                except Exception:                # noqa: BLE001
                    _px0 = self._mark_price(st, df)
                st.lots = self._lots(st, _px0,
                                     atr(df, st.cfg.stop_atr_n))
                pred = self._predictor_for(st)
                st.ml_fast = pred is not None
                _fc = replay.factor_config(st.cfg.factor_cfg or {})
                self._ml.submit(self._skey(st.cfg), self._with_aux(st, df), st.cfg,
                                list(st.cfg.factor_keys or []), predictor=pred,
                                extra=self._period_extra(st, _fc))
                if not self._pick_ml_signal(st):
                    return
            else:
                _prof_t0 = time.monotonic()
                if dispatch:
                    inputs = self._signal_inputs(st, df, snapshot=True)
                    if inputs is not None:
                        # The worker owns this cache until commit. A discarded job can
                        # never mutate a later computation or its account state.
                        st.last_bar = previous
                        st.factor_signal_cache = None
                        job = live_compute.Pending(
                            inputs, None, version, st.last_proc,
                            max(0., st.last_proc - st.due_since) * 1000 if st.due_since else 0.,
                            st._profile_frame_ms, (time.monotonic() - _prof_t0) * 1000,
                            not st.based, self._signal_ready)
                        job.submit()
                        self._jobs[st.cfg.sid] = job
                        return False
                st._filter_frame_token = (id(full), len(df))
                try:
                    st.signal = self._signal(st, df)
                finally:
                    st._filter_frame_token = None
                st._profile_signal_ms = (time.monotonic() - _prof_t0) * 1000.0
        if st.cfg.note != "short":
            st.signal = max(0, st.signal)     # 不允许做空时把空头信号裁掉
        elif getattr(st.cfg, "short_only", False):
            st.signal = min(0, st.signal)     # 禁止做多：+1 砍成空仓，只留空头
        # 🔴 「今天这根 bar 上有没有开/平」（策略列表颜色）**不在这里记**：
        # 这里的 `df` 是行情帧，压根没有 `signal` 列（2026-12-11 因此整页无色）。
        # 正解在 `_signal()` 里 —— 它手上有策略刚算出的**完整 signal 序列**，
        # 顺手 `_note_frame_trade(st, 序列)` 切出今天最后一笔，零额外开销。
        try:
            _px0 = float(df["close"].iloc[-1])
        except Exception:                    # noqa: BLE001
            _px0 = self._mark_price(st, df)
        st.lots = self._lots(st, _px0, atr(df, st.cfg.stop_atr_n))
        if self._ib_on(st):
            # 🔴 方向以**状态机**为准（`theo_sig` 由 `_note_theo_entry` 从
            # `ib_open_trade` 写进来）。`signal` 列对 `sbbox_ib` 不是持仓状态，
            # 只做多时还被上面那行 `max(0, …)` 裁成 0 —— 碳酸锂 2026-12-02 就是
            # 这样把「09:00 已开多」显示成「理论 +0」。见 `_ib_signal()`。
            st.signal = self._ib_signal(st)
            # K 线内那一族**不用 signal 定下单目标** —— 入场 / 止损由盘中触发价
            # 决定（见 `_intrabar_tick`）。这根 bar 在这里只做三件事：
            # ① 算「理论持仓」；② 重算本根的触发价；③ 执行上一根收盘留下的
            #    「反向突破离场」。
            #
            # 🔴 ① 是 2026-11-23 补的，之前这里是 `st.signal = 0`。
            # `signal` 被清 0 之后，「理论」列和两个盈亏列（都按 `signal × lots`
            # 或 `target` 算）对 K 线内策略**永远是 +0**：用户看到「sbbox 多品种
            # 波段1h 的 34 个品种理论持仓全是 0」，可回测里明明有 29 个品种持仓。
            # 那 29 个正好等于 `run_strategy("sbbox_ib")` 最后一根上非零信号的
            # 品种数 —— 状态机说得清清楚楚，是这一行把它擦了。
            #
            # 理论仓和下单目标是**两件事**：理论仓是「策略口径该持多少」（回测
            # 同一个数，与有没有触发、账户有没有成交无关，见 `_theo_qty`）；
            # 下单目标只能由触发价给（`_ib_arm`），拿 signal 直接下单就等于
            # 用「这根已经收盘的 bar」去追一个已经过去的价位。
            st.signal = self._signal(st, df)
            if st.cfg.note != "short":
                st.signal = max(0, st.signal)
            elif getattr(st.cfg, "short_only", False):
                st.signal = min(0, st.signal)
            # 这一轮信号是**真数据算出来的** ⇒ 允许 `_seed_theo` 按它落定基线
            st.sig_ok = True
            if not open_now:
                # K 线内那一族的触发价要盘中价格才算得出来，收盘后重算只会
                # 把最后一根的价位当成「现在」。保留上一轮的目标就行
                # （理论仓已经算好了，界面看得到）。
                return
            self._ib_arm(st, full)
            return
        prev = int(st.target)
        # 🔴 用 `_theo_qty()` 而不是 `signal × st.lots`：`st.lots` 是**这一根**按
        # 现在的 ATR 算的（每根都变），拿它当目标仓，同一笔持仓会被 ATR 的漂移
        # 一路加仓 / 减仓（`_rebalance` 只比 `target − based_target`，会当成信号变了）。
        # 回测里手数是开仓那一根定死的，实盘必须一样。
        st.target = self._theo_lots_qty(st)
        # 走到这里 ⇒ 这一轮信号确实由数据算出，`target` 是策略的真实口径
        st.sig_ok = True
        if getattr(st, "reseed_cfg", False):
            # 这一轮是**改参数**引出来的重算（见 `SlotState.reseed_cfg`）：新手数
            # 已经按新配置算进 `target` 了，但 `based_target` 还停在旧值上 ——
            # 不摆平就等于「改个资金参数，程序自己把仓平掉一手」。摆平后 delta 0，
            # 一单不发；账户里的实际仓要不要跟过去，由用户点「一键对齐」决定。
            st.reseed_cfg = False
            st.based_target = int(st.target or 0)
            self._log(
                f"{st.title()}：手数参数改了，理论仓按新参数重算为 "
                f"{int(st.target):+d} 手（基线一起摆平，**这一笔不发单**；"
                f"账户实际仓要跟过去请点「一键对齐」）")
        self._sync_theo_entry(st, self._mark_price(st, df))
        if int(st.target) != prev:
            # 目标一变就**落一次盘**（不只是写进界面那份内存日志）。
            # 用户问「实盘开了仓、回测却空仓，是不是信号在闪」时，磁盘上必须
            # 能回答：哪一根 bar、signal 几、手数几、当时喂进去的是哪份行情。
            # 这三样缺一样，就只能靠猜（2026-11-19 就卡在这儿）。
            bar = df.index[-1] if len(df) else ""
            self._note_target(st, prev, bar)
        if not open_now:
            # 让状态栏说清楚「不是没算，是收盘了不下单」。**0 也要写出来** ——
            # 空着或者只写「暂停下单」时，用户分不清「算了但是空仓」和
            # 「压根没算」（2026-11-17 就为这个反复排查了三轮）。
            #
            # 🔴 从这里起「理论」是**当前持仓**，不是「下一根会持有的仓」
            # （2026-12-02 用户）：已经收盘的那根算出的信号要等下一根开盘才执行，
            # 理论仓也到那一刻才变。下一根真来了，这里会被正常的下单提示盖掉。
            st.last_action = (f"非交易时段：暂停下单，当前理论 {st.target:+d} 手"
                              "（最新已收盘那根的信号等下一根开盘才执行）")

    def _pick_ml_signal(self, st: SlotState) -> bool:
        """从后台缓存取一次机器学习信号；取到就落信号 / 手数，返回 True。

        为什么单独抽出来：信号在后台线程算，**算完的时刻和新 bar 到达的时刻
        无关**。只在「来了新 bar」时读缓存的话，收盘前最后一次计算就永远读不到，
        界面会一直停在「计算中」，用户以为程序卡住了。

        「还在算」和「永远算不出来」必须分开说 —— 以前一律显示「训练中」，
        用户会一直等一个永远不会来的信号。
        """
        key = self._skey(st.cfg)
        sig, age = self._ml.signal(key)
        st.ml_age = age
        if sig is None:
            why = self._ml.error(key)
            if why:
                st.ml_why = why
                st.last_action = f"机器学习信号算不出来：{why}"
            elif not st.ml_fast:
                # 没有可用产物 → 走的是**后台重训**慢路径。这个比快路径
                # 慢一个数量级（19 个品种要十几分钟），界面必须说清楚，
                # 否则用户以为程序卡死了。
                st.ml_why = "retrain"
                st.last_action = ("机器学习训练中（没有可用的训练产物，"
                                  "后台重新训练，较慢），暂不动仓")
            else:
                st.ml_why = ""
                st.last_action = "机器学习信号计算中，暂不动仓"
            st.ml_ready = False
            return False
        st.ml_ready = True
        st.ml_why = ""
        st.signal = int(sig)
        if st.cfg.note != "short":
            st.signal = max(0, st.signal)
        prev = int(st.target)
        # 机器学习那一族没有信号序列可倒推，手数只能按「方向刚变的那一刻」锁存
        # （见 `_latch_theo_lots`），之后整波持有期间不再重算 —— 和其余口径一致
        self._latch_theo_lots(st)
        st.target = self._theo_lots_qty(st)
        # 机器学习那条路没有信号序列，理论建仓价只能按「目标刚变的那一刻」记
        self._sync_theo_entry(st)
        if int(st.target) != prev:
            # 机器学习信号是后台算的，这里手上没有 df —— 末根留空，
            # 但要留下 ml_age，能反推「这份信号是多久以前出的」
            self._note_target(st, prev, f"ML {st.ml_age:.0f}s 前算出")
        return True

    # ---- K 线内进出场（`StrategySpec.intrabar`） ----

    @staticmethod
    def _ib_on(st: SlotState) -> bool:
        """这条策略走不走「K 线内触发」。

        只认**规则策略**：因子 / 机器学习那两族的信号是整段历史打分出来的
        一个数，没有「触发价」这个概念，硬套只会给它们加一层假精确。
        """
        if st.cfg.family != "rule" or not st.cfg.rule_key:
            return False
        # 「规则 + 因子过滤」/「规则 + 按策略过滤」走的是收盘定信号那条路
        # （`run_rule_with_filter` / `run_rule_with_strategy_filter` 已经把
        # K 线内那几列扔了）。这里也必须退回去，否则会出现「回测按过滤后的
        # 信号、实盘按触发价」两套口径
        if getattr(st.cfg, "factor_mode", "") \
                or getattr(st.cfg, "strategy_filter_sid", ""):
            return False
        spec = STRATEGIES.get(st.cfg.rule_key)
        return bool(spec is not None and getattr(spec, "intrabar", False))

    def _ib_arm(self, st: SlotState, full: pd.DataFrame) -> None:
        """新 bar 到点：算出**这一根**的触发价，并执行上一根留下的出场。

        和回测（`run_intrabar_backtest`）同一条规则、同一个策略函数，唯一
        差别是这里没有「未来这根 K 线的收盘」，所以触发价必须靠 `shift(1)` /
        「上一根 ATR」这些**已经定型**的量算出来（由 `next_levels` 保证）。
        """
        try:
            if st.ib_rule_cache is None:
                from ttrade.rule_incremental import RuleCache
                st.ib_rule_cache = RuleCache()
            lv = next_levels(full, st.cfg.rule_key, st.cfg.rule_params,
                             reverse=bool(getattr(st.cfg, "rule_reverse", False)),
                             cache=st.ib_rule_cache)
        except Exception as exc:  # noqa: BLE001
            st.ib_armed = False
            st.last_action = f"算不出 K 线内触发价：{type(exc).__name__}: {exc}"
            self._log(f"{st.title()}：{st.last_action}")
            return
        if not lv:
            # 算不出触发价（历史不够 / 策略没给这几列）：**保持原仓**。
            # 这时候 target 留在 0 就会被 `_rebalance` 当成「该平仓」，
            # 一次缺数就把用户的仓平掉，比不交易糟糕得多
            st.ib_armed = False
            st.target = int(st.based_target or 0)
            return

        st.ib_entry_long = lv["entry_long"]
        st.ib_entry_short = lv["entry_short"]
        st.ib_stop_dist = lv["stop_dist"]
        try:
            st.ib_bar_open = float(full["open"].iloc[-1])
        except Exception:                    # noqa: BLE001
            st.ib_bar_open = 0.0
        # 手数用**这一根开盘之前就定型**的量算：`lv["stop_dist"]` 由
        # `next_levels()` 取策略里 shift(1) / 上一根 ATR 那列，加上本根开盘价
        # （已知），绝不拿正在走的这根 K 线的 high/low/close 算 ATR —— 那是前视。
        # 回测同一处：`size_lots_intrabar(cfg, fill, cash, stop_d[i], mult)`。
        if (st.cfg.sizing or "").lower() != "fixed":
            d = float(lv["stop_dist"])
            m = self._volume_multiple(st)
            if d == d and d > 0 and m > 0:
                n = int(size_lots_intrabar(bt_cfg(st.cfg),
                                           float(st.ib_bar_open or 0.0),
                                           0.0, d, m))
                if n > 0:
                    st.lots = n
        st.ib_fired = False
        st.ib_armed = True

        # 策略口径的当前持仓 = 已按哪个 target 发过单（唯一一份，不再有 held）
        held = int(st.based_target or 0)
        if held == 0:
            st.ib_exit_pending = False     # 平掉了，欠的那笔账清掉

        # ① 反向突破离场：上一根**收盘**决定，这一根**开盘**执行
        if held and ((held > 0 and lv["exit_long"]) or (held < 0 and lv["exit_short"])):
            # 理论仓直接改 target：target 0 vs based_target ±手数 ⇒ `_rebalance`
            # 下一轮就按差额发平仓单。signal 下一根可能还是 ±1，但 target 已经
            # 是 0，不会有第二条路径把它「显示」回来。
            st.target = 0
            st.ib_armed = False          # 这根不再看入场，等下一根重来
            st.ib_exit_pending = True
            st.ib_stop = float("nan")
            st.last_action = "反向突破离场（本根开盘）"
            self._log(f"{st.title()}：{st.underlying} 反向突破离场，本根开盘平")
            return

        # ② 有仓：继续拿着，等盘中的止损
        if held:
            if st.ib_exit_pending:
                # 上一根已经决定平了，平仓单还在路上。这时候把 `target` 写回
                # `held`，`_rebalance` 会认为目标仓没变 ⇒ 平仓单不会被撤，但
                # 下一轮又按「持有」算 —— 只要中间哪次重算把 target 改回去，
                # 这笔平仓就丢了。索性一直按平仓走到底
                st.target = 0
                st.ib_armed = False
                return
            st.target = held
            if not (st.ib_stop == st.ib_stop and st.ib_stop > 0):
                # 没有止损价 = 程序重启过（`ib_stop` 只存在内存里）。按当前
                # 标记价补挂一条，宁可比原来宽松，也不能裸奔到下一根
                d = st.ib_stop_dist
                mark = self._mark_price(st, full)
                if d == d and d > 0 and mark > 0:
                    st.ib_stop = mark - d if held > 0 else mark + d
                    self._log(f"{st.title()}：{st.underlying} 持仓没有止损价"
                              f"（多半是刚重启），按标记价 {mark:.3f} 补挂 "
                              f"{st.ib_stop:.3f}")
            return

        # ③ 空仓：目标就是空，等盘中触发价
        st.target = 0

    def _latch_to_order(self, st: SlotState, direction: int) -> None:
        """K 线内真的触发了：理论手数刷新成**那一刻实际下单的那一份**。

        这是最可信的来源（`theo_lots_src = "ib"`），和 `theo_px` 的 `order` 档
        同一个道理 —— 用户 2026-11-23：「实际上应该就从开仓那边获取」。触发价
        是盘中算的，那一刻的止损距离和收盘那根不一样，手数也就不一样；拿收盘
        那根的推断值顶着，就会又出现「理论 6 手、实盘开了 7 手」。
        """
        n = int(getattr(st, "lots", 0) or 0)
        if n <= 0:
            return
        st.theo_lots = n
        st.theo_lots_sig = int(direction)
        st.theo_lots_src = THEO_IB

    def _ib_trigger_lots(self, st: SlotState, ref: float) -> int:
        """触发那一刻按**触发基准价**重算手数（和回测 `do_open` 同一套输入）。

        回测 `fill = max(开, 触发价)`（做空 `min`），`size_lots_intrabar(cfg, fill,
        cash, stop_d[i], mult)`；这里用本根开盘价与触发价合成同一个 ref。
        `risk` 口径分子分母都不含价格，结果与 `_ib_arm` 一致；`capital` /
        `budget` / `unit` 才需要这个价，避免拿「当根最新价 / 盘口价」去折。
        """
        try:
            d = float(st.ib_stop_dist)
            m = self._volume_multiple(st)
            if d == d and d > 0 and m > 0 and ref > 0 and math.isfinite(ref):
                n = int(size_lots_intrabar(bt_cfg(st.cfg), float(ref),
                                           0.0, d, m))
                if n > 0:
                    return n
        except Exception:                    # noqa: BLE001 - 算不出按原值
            pass
        return int(getattr(st, "lots", 0) or 0)

    def _intrabar_tick(self, st: SlotState) -> None:
        """每个 tick 拿最新价比一次触发价 / 止损价，越价就把目标仓改掉。

        **只改 `st.target`，不发单**：真正的下单、追单、在途管理还是走
        `_rebalance` / `_chase` 那一套。这样「盘中触发」和「收盘调仓」共用
        同一条下单链路，不会出现两套互不知情的委托在互相打。
        """
        if not st.ib_armed or not st.underlying:
            return
        q = self._contract_quote(st.underlying)
        price = float(getattr(q, "last_price", 0) or 0) if q is not None else 0.0
        if not (price > 0 and math.isfinite(price)):
            return                    # 没行情（收盘 / 断流）：这一轮什么也不做

        held = int(st.based_target or 0)

        if held:
            sp = st.ib_stop
            if sp == sp and sp > 0:
                hit = price <= sp if held > 0 else price >= sp
                if hit:
                    # 理论仓直接归 0：target 0 vs based_target ±手数 ⇒ 下一轮
                    # `_rebalance` 按差额发平仓单。signal 下一根可能还是 -1，
                    # 但 target 已经是 0，不会有第二条路径把它「显示」回来
                    st.target = 0
                    st.ib_armed = False      # 这根 bar 不再入场
                    st.ib_exit_pending = True
                    st.ib_stop = float("nan")
                    st.last_action = f"K 线内止损：现价 {price:.3f} 越过 {sp:.3f}"
                    self._log(f"{st.title()}：K 线内止损 {st.underlying} "
                              f"现价 {price:.3f}，止损 {sp:.3f}")
            return

        if st.ib_fired or st.lots <= 0:
            return

        d = st.ib_stop_dist
        el, es = st.ib_entry_long, st.ib_entry_short
        bo = float(getattr(st, "ib_bar_open", 0.0) or 0.0)
        if el == el and price >= el and not getattr(st.cfg, "short_only", False):
            # 禁止做多时多头触发价作废：价格冲上去了也不开多
            ref = max(bo, float(el)) if (bo > 0 and math.isfinite(bo)) else float(el)
            st.lots = self._ib_trigger_lots(st, ref)
            st.target = st.lots
            st.ib_fired = True
            st.ib_exit_pending = False     # 重新持仓了，上一笔的平仓账已清
            # 理论手数跟着「这一笔实际下的手数」走，见 `_latch_to_order`
            self._latch_to_order(st, 1)
            # 止损绑**触发价**（那一刻的下单价），不是此刻的最新价 ——
            # 最新价可能已经冲过去一段，用它会悄悄把止损挪得更松
            st.ib_stop = el - d if (d == d and d > 0) else float("nan")
            # 理论建仓价：**策略自己的触发价**（`ib` 档）。紧接着的 `_send()`
            # 会用真实对手价把它升成 `order` 档 —— 显示层不许自己编一个价
            self._note_ib_entry(st, float(el), 1)
            st.last_action = f"K 线内入场：现价 {price:.3f} 越过 {el:.3f}"
            self._log(f"{st.title()}：K 线内做多 {st.underlying} 触发价 {el:.3f}"
                      f"，现价 {price:.3f}，止损 {st.ib_stop:.3f}")
        elif (es == es and price <= es
              and replay.resolve_allow_short(st.cfg)):
            # 不允许做空时忽略空头触发价。判据走 `replay.resolve_allow_short()`，
            # 不要看 `note`：`note` 只是备注（曾被当批次标签写），照它判会让
            # 回测能双向、实盘只做多（#145）
            n = self._ib_trigger_lots(
                st, min(bo, float(es)) if (bo > 0 and math.isfinite(bo)) else float(es))
            st.lots = n
            st.target = -n
            st.ib_fired = True
            st.ib_exit_pending = False
            self._latch_to_order(st, -1)
            st.ib_stop = es + d if (d == d and d > 0) else float("nan")
            self._note_ib_entry(st, float(es), -1)
            st.last_action = f"K 线内入场：现价 {price:.3f} 跌破 {es:.3f}"
            self._log(f"{st.title()}：K 线内做空 {st.underlying} 触发价 {es:.3f}"
                      f"，现价 {price:.3f}，止损 {st.ib_stop:.3f}")

    def _hole_days(self, df: pd.DataFrame) -> list:
        """这段 K 线里缺掉的交易日。判据见模块级 `hole_days()`。"""
        return hole_days(df)

    def _missing_today(self, st: SlotState, df: pd.DataFrame, exp) -> list:
        """最近几根里，**交易时段内**该有却没有的 bar 起点。

        🔴 这个判据 2026-12-09 被用户点了两次，两次都对：

        ① **不该每根 bar 都判**。补数一旦成功，那段数据就常驻在策略的内存帧里，
           之后不会自己变残。原来这里每根 bar 都跑，命中就丢 `last_bar` 重试，
           于是一个历史老洞能把一条策略**永久**钉在降级帧上（sn 1h 整天挂着
           「先补历史再算信号」，理论仓一次都不写）。现在只在**冷启动、还没播种**
           时判 —— 那才是「帧残了就会播错理论仓」的那一刻（SBBox 12-09 现场）。

        ② **判据本身错了**。原来是「拿最近 6 个自然日的时刻并集当模板」，而某个
           自然日有没有 `00:00` 取决于**前一晚开不开夜盘**：周四/周五凌晨有（前一晚
           有夜盘），周日和周一凌晨**没有**（周末晚上不开市）。模板里只要有
           `00:00`，周一就永远被判「缺 1 根」。
           锡的实测（`_tools/_probe_sn_1h.py`）：12-07 周一只有 09/10/11/13/14，
           而当时界面挂的正是「sn多因子策略 1h：最近一个交易日缺 1 根（12-07 00:00）」。

        现在按**交易时段**判：只看相邻两根之间空出来的那些「整周期时刻」，落在
        这个品种的交易时段内才算缺口。三条过滤把「本来就没有」挡在外面：
        - 周末自然日不算（交易所不开市）；
        - 凌晨那几根看前一晚（`barclock.night_dead`）；
        - 空档超过 48 个周期不判 —— 那是长假 / 停牌，不是补数漏了一段。
        """
        sec = barclock.rt_sec(st.cfg.period)
        if sec <= 0 or df is None or len(df) < 3:
            return []
        try:
            segs = symbols_info.session_ranges(st.cfg.symbol, st.cfg.exchange)
        except Exception:                    # noqa: BLE001
            return []
        if not segs:
            return []
        idx = df.index if exp is None else df.index[df.index <= exp]
        if len(idx) < 3:
            return []
        step = pd.Timedelta(seconds=sec)
        out: list = []
        for t1, t2 in zip(idx[-25:-1], idx[-24:]):
            gap = t2 - t1
            if gap <= step * 1.5 or gap > step * 48:
                continue
            t = t1 + step
            while t < t2:
                # 🔴 必须带 `period`：5m 的 10:15/10:20/10:25 本来就该没有
                # （纸浆 09:00-10:15、10:30-11:30），用「1h 有交集」那套判会
                # 把它们当成缺失 ⇒ 策略永久卡在「先补历史再算信号」（12-11 现场）。
                if (t.weekday() < 5
                        and barclock.has_session(t, st.cfg.symbol,
                                                 st.cfg.exchange, st.cfg.period)
                        and not barclock.night_dead(t)):
                    out.append(t)
                t += step
        return out

    def _note_own_write(self) -> None:
        """记下「库刚刚被我写过」，避免把自己写的那一次当成「用户补了数据」。

        两个后果都要避免：① 白白重读 27 个品种的前复权历史（几十秒卡顿）；
        ② 日志里冒出一句「本地行情库有更新」，用户会去查是谁补的。
        """
        try:
            from ttrade import tqstore

            self._qfq_stamp = os.path.getmtime(tqstore.db_path())
            self._qfq_stamp_at = time.time()
        except Exception:                # noqa: BLE001
            pass

    def _refresh_db_stamp(self) -> None:
        """库文件变了就把整份前复权缓存作废。

        每 2 秒最多 stat 一次：`_signal_frame` 只在**出现新 bar** 时调用（一根
        5m 一次），但 19 个品种加起来仍会反复问；stat 本身很便宜，攒一下更稳。
        """
        now = time.time()
        if now - self._qfq_stamp_at < 2.0:
            return
        self._qfq_stamp_at = now
        try:
            from ttrade import tqstore

            stamp = os.path.getmtime(tqstore.db_path())
        except Exception:                # noqa: BLE001
            return
        if stamp == self._qfq_stamp:
            return
        first = self._qfq_stamp == 0.0
        self._qfq_stamp = stamp
        getattr(self, "_history_tried", set()).clear()
        if first:
            return                       # 第一次：缓存本来就是空的
        if self._qfq_base:
            self._qfq_base.clear()
            getattr(self, "_live_frame_prefix", {}).clear()
            self._log("本地行情库有更新，已重读前复权历史（不用重启程序）")

    #: 基础行情补数段与库尾的价格容差（相对差）。超了就当「口径对不上」，不补。
    SHADOW_PX_TOL = 0.02

    def _base_note(self, st: SlotState, msg: str) -> None:
        """同一个原因只说一次（换成别的原因才再说）。"""
        key = self._skey(st.cfg)
        rec = getattr(self, "_base_notes", None)
        if rec is None:
            rec = self._base_notes = {}
        if rec.get(key, "") == msg:
            return
        rec[key] = msg
        if msg:
            self._log(f"{st.title()}：{msg}")

    def _roll_table(self, st):
        """这个品种的**主力切换表**（按策略周期对齐，短缓存）。

        换月信息是策略理论盈亏的唯一价格空间依据：`theo_px` 记的是哪个合约的价、
        昨收基准属于哪个合约，都靠它折到当前主力。

        🔴 **必须用按周期对齐的切换表，不能用库里的原始映射日期**：天勤主连
        K 线会先于官方映射表换月 —— JM 2026-12 主连日线/小时线 12-15 就跳到
        jm2705，库表却记 12-16。若拿原表算昨收，12-16 那天的昨收 1357.5 已经在
        jm2705 价空间，还要再乘一次 0.907785 → 1232.3，当日盈亏凭空多出 38 万
        （48 手 × 60 × 152 点）。库内 `adj_factor` / `_roll_merge()` / GUI 四个
        入口都按对齐日期算，这里必须同一套口径。

        同进程共享缓存，按库文件版本失效并定期重读。缓存键带周期，
        日线和小时线的对齐日期可能不同。
        """
        cfg = getattr(st, "cfg", None)
        sym = str(getattr(cfg, "symbol", "") or "")
        ex = str(getattr(cfg, "exchange", "") or "")
        period = str(getattr(cfg, "period", "") or "")
        if not sym or not ex:
            return pd.DataFrame()
        key = ("aligned", sym, ex, period)
        def load():
            rec = pd.DataFrame()
            try:
                from ttrade import tqfetch

                rec = tqfetch.aligned_switch_table(sym, ex, period)
            except Exception:                # noqa: BLE001
                pass
            if rec is None or getattr(rec, "empty", True):
                try:
                    rec = tqstore.load_switch(sym, ex)
                except Exception:            # noqa: BLE001
                    rec = pd.DataFrame()
            return rec if rec is not None else pd.DataFrame()

        return roll_cache.table(key, load)

    def _roll_scale(self, st, src_contract: str, dst_contract: str,
                    day=None) -> float:
        """`src_contract` 价格空间 → `dst_contract` 的乘数（无换月/无表 = 1.0）。

        `day` 只用来把 3 位郑商所代码解析到正确年份（见 `_contract_year_code`）。
        """
        if not src_contract or not dst_contract or src_contract == dst_contract:
            return 1.0
        try:
            rec = self._roll_table(st)
            return _roll_scale_rec(rec, src_contract, dst_contract, ref_day=day,
                                   factors=roll_cache.factors(rec, _contract_factors))
        except Exception:                    # noqa: BLE001 - 显示层兜底
            return 1.0

    def _theo_price_now(self, st) -> float:
        """`st.theo_px` 折到**当前主力合约**的价格空间。

        理论置仓价可能在老合约的价空间里（换月前记的下单价 / 回测冷启动播种），
        直接拿新合约现价比就是一条换月价差当成盈亏（JM 2026-12-16 因此凭空
        −38 万）。有 `theo_sym` 时才折 —— 老状态/自检桩没这个字段，保持原值。
        """
        entry = float(getattr(st, "theo_px", 0.0) or 0.0)
        if not (entry > 0):
            return entry
        src = str(getattr(st, "theo_sym", "") or "")
        dst = str(getattr(st, "underlying", "") or "")
        if not src or not dst:
            return entry
        day = ""
        try:
            day = self._asof_td(st)
        except Exception:                    # noqa: BLE001
            day = ""
        f = self._roll_scale(st, src, dst, day=day or None)
        if f > 0 and math.isfinite(f):
            return entry * f
        return entry

    def _switch_between(self, sym: str, ex: str, after) -> bool:
        """`after` 之后（不含）有没有发生过主力换月。"""
        try:
            sw = roll_cache.table(("raw", sym, ex),
                                  lambda: tqstore.load_switch(sym, ex))
        except Exception:                        # noqa: BLE001 - 读不到表就不拦
            return False
        if sw is None or not len(sw) or "switch_date" not in sw.columns:
            return False
        try:
            ds = pd.to_datetime(sw["switch_date"], errors="coerce").dropna()
            if ds.empty:
                return False
            return bool((ds > pd.Timestamp(after)).any())
        except Exception:                        # noqa: BLE001
            return False

    def _maybe_switch_topup(self, st: SlotState) -> bool:
        """换月那一下只能写库 + 重读：`adj_factor` 要对**整段历史**重刷。

        一天一个品种最多催一次。补完之后 `_refresh_db_stamp()` 靠库 mtime 让
        `_qfq_base` 作废，下一次 `_signal_frame` 自然读到新的因子链。
        """
        if is_stock(st.cfg.symbol, st.cfg.exchange):
            return False
        key = f"{st.cfg.symbol}_{st.cfg.exchange}"
        rec = getattr(self, "_switch_topup", None)
        if rec is None:
            rec = self._switch_topup = {}
        today = daylimit.trading_day()
        if rec.get(key) == today:
            return False
        rec[key] = today
        src = topup.source_of(st.cfg.period)
        if src not in topup.SOURCE_PERIODS:
            return False
        live_data.SupplementThread.get().submit(
            st.cfg.symbol, st.cfg.exchange,
            {"price_tq": True, "price_period": src}, log=self._log)
        self._log(f"{st.title()}：库尾之后有换月 —— 叫天勤写库并按新切换表重刷"
                  "复权因子（这一轮走写库 + 重读，之后恢复内存补数）")
        return True

    def _base_segment(self, st: SlotState, base: pd.DataFrame) -> pd.DataFrame:
        """柜台源：基础行情（天勤）里「库尾及之后」那一段，给 `merge_live` 当历史基底。

        🔴 为什么要它（2026-12-01 用户）：柜台只能订 tick，`BrokerApi._seed()`
        灌进序列的历史是**启动那一刻**从库里读的。库要是没到 T−1（前一天盘后
        补数没跑 / 失败了 / 写锁被占），这段缺口以前只能靠 `topup.save()` 写库
        再整份重读来补 —— 那要抢 DuckDB 写锁，写锁冲突时 `_top_err` 会一整天
        反复重试「库被别的连接锁着」。

        而基础行情（天勤）序列本来就连着「到 T−1 的历史 + T 半根」，从内存里切一段
        接上就行：**不写库、不重读、不碰锁**。

        **三条守卫**（任一不过就返回空表，退回老行为并写一行日志）：

        ① 基础行情没连上 / 没订上这个合约 ⇒ 空；
        ② 库尾之后发生过**换月** ⇒ 空。换月要把整段历史的 `adj_factor` 按切换表
           重算，只在内存补一段会在接缝处造一次假跳空，这种躲不掉，只能写库；
        ③ 补数段和库尾的重叠处价格对不上（相对差 > `SHADOW_PX_TOL`）⇒ 空。这一条
           兜「切换表还没刷到新换月」：表里没记，但价已经跳了。

        返回**原始价**（没有 `adj_factor` 列）：下游 `merge_live` 会把重叠段乘上
        base 的因子、新增段记 1.0，和天勤源那条路完全同口径。
        """
        if base is None or base.empty:
            return pd.DataFrame()
        if getattr(self, "_feed_is_tq", True):
            return pd.DataFrame()          # 天勤源的 live 本来就带历史
        feed = self.feed
        if feed is None:
            return pd.DataFrame()
        try:
            ready = feed.base_ready()
        except Exception:                        # noqa: BLE001
            return pd.DataFrame()
        if not ready:
            self._base_note(st, "行情源是柜台且基础行情（天勤）未就绪 —— 历史只能用到"
                                  "本地库为止（补到 T−1 要等基础行情连上）")
            return pd.DataFrame()
        tq = trade_symbol(st.cfg.symbol, st.cfg.exchange)
        src, _n = tqdata.PERIODS.get(st.cfg.period, (st.cfg.period, 1))
        dur = RT_SEC[src]
        try:
            ser = feed.peek_base_kline(tq, dur)
        except Exception:                        # noqa: BLE001
            ser = None
        if ser is None or not len(ser):
            self._base_note(st, "基础行情（天勤）还没回填这个合约的 K 线 —— 本根只用本地库")
            return pd.DataFrame()
        seg = bars_from_serial(ser, st.cfg.period)
        if seg.empty:
            return pd.DataFrame()
        # 🔴 **这里绝不 resample**（2026-12-01 用户现场：融航源 NR 30m 少最后两根
        # K 线、理论仓与天勤源不一致）。15m/30m/2h/4h 是 `merge_bars()` 按
        # 「交易日内 `cumcount() // n`」切的，**切点必须落在交易日第一根**。
        # 柜台源的 5m 是从**订阅那一刻**开始攒的，先合成再切「库尾之后」，
        # 段首就落在半根 30m 的中间 ⇒ 整段错位（09:00-09:30 那根变成 10:05-10:30），
        # 和库里那份的边界一根都对不上，于是最后几根被当成「新 bar」重复追加、
        # 或者干脆缺失。统一由 `_signal_frame()` 在「补数段 + 柜台 tick 段」
        # 合完之后**合成一次**。
        #
        # 同理，切点也不能是「库尾那根」—— 要从**库尾所属交易日的第一根**开始，
        # 这样 cumcount 才和库里那份同口径。
        if "trading_day" in base.columns:
            try:
                td0 = pd.Timestamp(base["trading_day"].iloc[-1])
                # 🔴 必须 `.to_numpy()`：`trading_days()` 回的是 RangeIndex 的 Series，
                # 拿它直接当布尔索引用会按 DatetimeIndex 重新对齐 ⇒ 几乎全是 False
                td = pd.to_datetime(tqdata.trading_days(seg.index)).to_numpy()
                seg = seg[td >= td0.to_datetime64()]
            except Exception:                    # noqa: BLE001 - 算不出就退回按时刻切
                seg = seg[seg.index >= base.index[-1]]
        else:
            seg = seg[seg.index >= base.index[-1]]
        if seg.empty:
            self._base_note(st, "基础行情（天勤）比本地库还旧，补不上")
            return pd.DataFrame()

        # ③ 重叠处价格校验：切换表可能还没刷到这次换月，但价已经跳了。
        #    拿基础行情在「库尾那一刻」的价和库尾比 —— 同一时刻才可比（目标周期下
        #    库尾那根 = 该组最后一根源周期 bar，close 天然相等）。
        try:
            ref_ts = base.index[-1]
            if ref_ts in seg.index:
                ref = float(base["close"].iloc[-1])
                got = float(seg.loc[ref_ts, "close"])
                if ref > 0 and abs(got - ref) / ref > self.SHADOW_PX_TOL:
                    self._base_note(
                        st, f"基础行情与库尾价差 {got - ref:+.2f}（{ref:.2f} → "
                            f"{got:.2f}），口径对不上 —— 本根只用本地库，"
                            "等切换表刷新")
                    self._maybe_switch_topup(st)
                    return pd.DataFrame()
        except Exception:                        # noqa: BLE001
            pass

        # ④ 段尾必须够着「此刻该走完的最后一根」（2026-12-09 SBBox）。
        #
        # 🔴 现场：12:52 重启、12:59 首算播种。CF 库里止于 12-08 09:00，天勤段
        # 本该给 12-08 10:00 → 12-09 11:00 共 9 根，实际切出来只有尾巴几根
        # —— 序列还在异步回填，`peek()` 拿到的是半截。`merge_live()` 照单全收，
        # 拼出来的帧**头尾都够着**（`hole_days` 按交易日判，两天各有一根就报不了
        # 缺），中间那截是空的。回测在一条带洞的 bar 链上算波段突破，结论就是
        # 「空仓」⇒ target 播成 0；等 13:31 数据补齐、回测算出「11:00 该开 −44」，
        # 账户里已经空着 44 手，按 0 的基线去"补开"就变成 88 手（实盘 12-09）。
        #
        # 判据用 `expected_last_bar()`（和帧尾闸同一个函数），**不许减一根**：
        # 段尾比它旧 ⇔ 天勤序列没回填完 / length 不够。
        # 处理：① 加倍 length 重订一次 —— `request_base_kline` 幂等（#285），
        #       重订只是把这条序列要得更长，不会把已回填的丢掉；
        #       ② 本轮返回空 ⇒ 上层降级、**不播种**，等序列长齐了下一轮再算。
        # 只降级不写库：用户定的方案就是「补到内存里拼接」，写库那条路只在换月走。
        try:
            exp = expected_last_bar(st.cfg.symbol, st.cfg.exchange, st.cfg.period)
        except Exception:                        # noqa: BLE001
            exp = None
        if exp is not None and seg.index[-1] < exp:
            want = 0
            try:
                src2, _n2 = tqdata.PERIODS.get(st.cfg.period, (st.cfg.period, 1))
                want = int(barclock.live_len(st.cfg.symbol, st.cfg.exchange,
                                             src2) or 0) * 2
            except Exception:                    # noqa: BLE001
                want = 0
            if want:
                try:
                    self.feed.request_base_kline(tq, dur, want)
                except Exception:                # noqa: BLE001
                    pass
            self._base_note(
                st, f"基础行情（天勤）只补到 {seg.index[-1]:%m-%d %H:%M}，"
                    f"按交易时段该到 {exp:%m-%d %H:%M}"
                    f"（本地库止于 {base.index[-1]:%m-%d %H:%M}）—— 序列还没"
                    f"回填完（{len(seg)} 根），已加倍重订，本根不算信号")
            return pd.DataFrame()
        self._base_note(st, "")
        return seg

    def _switch_guard(self, st: SlotState, base: pd.DataFrame,
                      live: pd.DataFrame) -> bool:
        """库尾之后有新增段时，检查这一段有没有**跨换月**。跨了就返回 False。

        🔴 为什么三个源都要管（2026-12-01）：`merge_live()` 给新增段一律赋
        `adj_factor = 1.0` —— 这是拿「库尾那根」当复权基准（`load_main` 的
        `adj_factor[-1]` 恒为 1.0）。库尾之后要是换了月，新合约的价和旧基准
        不在一个尺度上，1.0 就等于不折算 ⇒ 接缝处一根假跳空，60 根动量被推到
        `entry_z` 另一侧，信号直接翻向。

        原来这条靠 `_top_up()` 写库把因子整段重算解决；C 方案把盘中补数改成
        内存之后，写库只剩「换月」这一条路，所以判据要显式提出来 —— 否则
        天勤源（它也没有盘中写库了）在「库落后 + 换月」时会算错，而且
        `_hole_days` 查不出来（live 段把缺口感填上了）。

        缓存按 `(品种, 库尾时刻)` 建键：库尾一变就重查（补库完成后立刻放行），
        同一个库尾 5 分钟内不重复查表。
        """
        if base is None or base.empty or live is None or live.empty:
            return True
        try:
            if live.index[-1] <= base.index[-1]:
                return True             # 没有新增段，因子不需要外推
            tail = base.index[-1]
        except Exception:                        # noqa: BLE001
            return True
        key = f"{st.cfg.symbol}_{st.cfg.exchange}"
        cache = getattr(self, "_switch_seen", None)
        if cache is None:
            cache = self._switch_seen = {}
        ck = (key, tail, roll_cache.version())
        now = time.time()
        hit = cache.get(ck)
        if hit is not None and now - hit[0] < 300.0:
            crossed = hit[1]
        else:
            crossed = self._switch_between(st.cfg.symbol, st.cfg.exchange, tail)
            cache[ck] = (now, crossed)
            # 键里带库尾，老键留着只会越堆越多
            if len(cache) > 400:
                cache.clear()
                cache[ck] = (now, crossed)
        if not crossed:
            return True
        self._base_note(st, "库尾之后有换月 —— 本根按切换表复权因子修正拼接"
                              "（后台同时催天勤补库重刷整段因子）")
        self._maybe_switch_topup(st)
        return False

    def _roll_merge(self, st: SlotState, base: pd.DataFrame,
                    live: pd.DataFrame):
        """库尾之后跨换月：**按切换表的复权因子直接重新拼接**历史 + 实时。

        用户 2026-12-16：「最主要需要把行情按照换月价差做修正拼接，不然信号
        会不准确了」「已经有复权函数，直接使用就可以了吧」。所以这里不再自己
        写 ratio 连乘，直接复用 `tqfetch.adj_factor_series()` + `factor_at()`：

        - 实时段每根按自己的交易日取累计因子（新主力那根 = 1）；
        - 历史段是 `load_main(adjust="qfq")` 给的（已除以库尾那根因子），逐根
          校正到同一个锚（实时段末根所在合约）：`raw × factor / factor(锚)`；
        - 新追加的实时段价格乘各自因子，`adj_factor` / `price_scale` 一并写对。

        这样接缝处是「前复权连续链」，不会出现旧合约价 + 新合约价拼出来的假
        跳空；返回 None 表示没有切换表 / 无需折算，调用方退回 `merge_live`。
        """
        try:
            if base is None or base.empty or live is None or live.empty:
                return None
            if getattr(live, "attrs", {}).get("live_is_adjusted"):
                return None
            rec = self._roll_table(st)
            # 🔴 用**本周期**对齐过的切换日：JM 日线 12-15 就切了主力，而
            # 1h/5m 到 12-16 才切。`load_main(qfq)` 的库内因子已按日线对齐，
            # 这里若再按全局表（12-16）折实时段，12-15 会被乘两次 ratio。
            ser = _adj_series_of(rec)
            if ser is None:
                return None
            from ttrade import tqfetch

            # 天勤实时主连可能比切换表早一根就换月（CS 日线 12-14 实时已是
            # CS2703，表记 12-15）：实时段若已按新合约走，因子也要按实时段
            # 自己识别出的换月日取，否则新合约价被再乘一次旧 ratio。
            ser_live = ser
            rec_live = None
            try:
                from ttrade import frame_build as _fb

                rec_live = _fb._live_roll_table(
                    rec, live, st.cfg.symbol, st.cfg.exchange, st.cfg.period)
                if rec_live is not None and len(rec_live):
                    _sl = _adj_series_of(rec_live)
                    if _sl is not None and len(_sl):
                        ser_live = _sl
                    else:
                        rec_live = None
            except Exception:                # noqa: BLE001 - 识别不了沿用 ser
                rec_live = None
            fa_live = np.asarray(
                tqfetch.factor_at(ser_live, _td_vec(live.index)), dtype=float)
            if not len(fa_live):
                return None
            f_anchor = float(fa_live[-1])
            if not (f_anchor > 0 and math.isfinite(f_anchor)):
                return None
            f_live = fa_live / f_anchor
            # 历史段与实时段同一份 ser_live（只差最后一条换月记录时也必须一致）
            f_base = np.asarray(
                tqfetch.factor_at(ser_live, _td_vec(base.index)), dtype=float) / f_anchor

            base_use = base.copy()
            if "adj_factor" in base.columns:
                db_f = pd.to_numeric(base["adj_factor"], errors="coerce").to_numpy(dtype=float)
            else:
                db_f = np.full(len(base), np.nan)
            ok = np.isfinite(db_f) & (db_f > 0)
            db_safe = np.where(ok, db_f, 1.0)
            f_db_last = float(db_safe[-1]) if len(db_safe) else 1.0
            if not (f_db_last > 0 and math.isfinite(f_db_last)):
                f_db_last = 1.0
            # 历史价 = raw × db_f / db_f_last；目标 = raw × factor / anchor
            corr = (f_base * (f_db_last / db_safe) if ok.any()
                    else f_base / max(float(f_base[-1]), 1e-12))
            for col in ("open", "high", "low", "close"):
                if col in base_use.columns:
                    base_use[col] = (
                        pd.to_numeric(base_use[col], errors="coerce")
                        .to_numpy(dtype=float) * corr)
            base_use["adj_factor"] = f_base
            base_use["price_scale"] = f_base

            merged = merge_live(base_use, live)
            # 与 `frame_build.roll_merge` 同一处修正：重叠段（含库尾那根）若
            # 实时段已提前换月，要用实时段自己的因子落价，不能再乘 base 的旧因子。
            try:
                ov = merged.index[(merged.index <= base.index[-1])
                                  & merged.index.isin(live.index)]
                if len(ov):
                    fl = (pd.Series(f_live, index=live.index)
                          .reindex(ov).to_numpy(dtype=float))
                    fl = np.where(np.isfinite(fl) & (fl > 0), fl, 1.0)
                    for col in ("open", "high", "low", "close"):
                        if col in merged.columns and col in live.columns:
                            merged.loc[ov, col] = (
                                pd.to_numeric(live.loc[ov, col], errors="coerce")
                                .to_numpy(dtype=float) * fl)
                    for col in ("adj_factor", "price_scale"):
                        if col in merged.columns:
                            merged.loc[ov, col] = fl
            except Exception:                # noqa: BLE001 - 失败沿用旧结果
                pass
            tail = np.asarray(merged.index > base.index[-1], dtype=bool)
            if tail.any():
                ft = (pd.Series(f_live, index=live.index)
                      .reindex(merged.index[tail]).to_numpy(dtype=float))
                ft = np.where(np.isfinite(ft) & (ft > 0), ft, 1.0)
                for col in ("open", "high", "low", "close"):
                    if col in merged.columns:
                        arr = pd.to_numeric(merged.loc[tail, col],
                                            errors="coerce").to_numpy(dtype=float)
                        merged.loc[tail, col] = arr * ft
                merged.loc[tail, "adj_factor"] = ft
                merged.loc[tail, "price_scale"] = ft
            # 🔴 这份合并帧的价格空间锚在**实时段末根所在合约**上（历史段已乘
            # factor/f_anchor）。后面 `_cross_step` 冷启动播种 / `_note_theo_entry`
            # 要拿它决定 `theo_sym`：如果照「最后一根（可能已被 iloc[:-1] 切掉）
            # 的交易日」取合约，会把新合约空间里的建仓价再折一次（JM 2026-12-16
            # 1307.46 折成 1186.90，48 手持仓盈亏凭空多出 34 万）。记在 attrs 上
            # 跟着帧走，切尾 / 挂衍生列都不会丢（调用方显式保留）。
            try:
                d_anchor = _td_vec([live.index[-1]])[0]
                anchor = _contract_on_day(
                    rec_live if rec_live is not None else rec,
                    f"{d_anchor:%Y-%m-%d}")
                if anchor:
                    merged.attrs["roll_space"] = anchor
            except Exception:                # noqa: BLE001 - 只影响理论价显示口径
                pass
            return merged
        except Exception:                    # noqa: BLE001 - 折算失败退回老路
            return None

    def _attach_base(self, st: SlotState, base: pd.DataFrame,
                       live: pd.DataFrame) -> pd.DataFrame:
        """把基础行情补数段接在柜台 tick 段**前面**（tick 覆盖重叠那几根）。"""
        seg = self._base_segment(st, base)
        if seg is None or seg.empty:
            return live
        if live is None or live.empty:
            return seg
        # 🔴 柜台序列的历史段带 `live_is_adjusted`（`_seed` 灌的是 qfq），基础行情是
        # 原始价 —— 合并出来的表必须**不带**这个标记，否则下一次 `merge_live(base,
        # ...)` 就不会乘 base 的复权因子，换月跳空会被当真实跌幅算进因子。
        out = merge_live(seg, live)
        out.attrs.pop("live_is_adjusted", None)
        return out

    def _signal_frame_cached(self, st: SlotState, kl) -> pd.DataFrame:
        """每轮共享同一行情快照的帧构建结果，避免同品种策略重复合并历史。"""
        cache = getattr(self, "_tick_frame_cache", None)
        if cache is None:
            cache = self._tick_frame_cache = {}
        cfg = st.cfg
        try:
            last = int(kl["datetime"].iloc[-1]) if kl is not None and len(kl) else 0
        except Exception:  # noqa: BLE001
            last = 0
        key = (self._skey(cfg), id(kl), last, replay.warmup_spec(cfg),
               float(getattr(cfg, "range_years", 0) or 0),
               str(getattr(cfg, "bt_start", "") or ""),
               str(getattr(cfg, "bt_end", "") or ""))
        hit = cache.get(key)
        if hit is not None:
            frame, ok, note = hit
            st.frame_ok, st.frame_note = ok, note
            return frame
        frame = self._signal_frame(st, kl)
        cache[key] = (frame, bool(st.frame_ok), str(st.frame_note or ""))
        return frame

    def _signal_frame(self, st: SlotState, kl) -> pd.DataFrame:
        """算信号用的行情：**本地前复权历史 + 实时 bar**。

        回测（详情页）走 `tqdata.load_main(adjust="qfq")`，实盘必须同一份口径 ——
        直接拿天勤原始价算，换月那一下的复权差会把 60 根动量推到 `entry_z` 两侧：
        回测空仓、实盘反向持仓，两边永远对不上。

        `merge_live` 只接**严格晚于**本地最后一根的实时 bar，重叠的那几根用实时
        OHLC 覆盖（半根自愈，见那个函数的注释）。换月时调用方会清掉缓存，让新的
        换月跳空也按前复权抹平。

        库文件变了（用户补完历史 / 定时补库跑过）就**整份重读**：`_qfq_base` 是
        启动时读的一份快照，不重读的话补了数据也白补 —— 用户看到的是「补完了
        信号还是老样子，得重启程序」。判断用 mtime 而不是「库尾更新」，因为补库
        经常只是**覆盖**库尾几根，行数和最后一根的时间都没变。
        """
        self._refresh_db_stamp()
        live = bars_from_serial(kl, st.cfg.period)
        # 目标周期倍数。🔴 **合成放到 `_attach_base()` 之后**（2026-12-01 用户
        # 现场：融航源 NR 30m 比天勤源少最后两根 K 线、理论仓对不上）：
        # 15m/30m/2h/4h 走 `merge_bars()`，按「交易日内 `cumcount() // n`」切，
        # 切点必须落在交易日第一根。柜台源的源周期序列是从**订阅那一刻**开始攒
        # 的，先合成再补数 ⇒ 整段错位、和库里那份边界一根都对不上。
        n = tqdata.PERIODS.get(st.cfg.period, (st.cfg.period, 1))[1]
        if live.empty:
            return live
        key = self._skey(st.cfg)

        def _degrade(note: str, out=None, *, retry: bool = True):
            """降级帧：打上标记，并按节流丢掉 `last_bar` 让下一轮重读。

            🔴 为什么必须丢 `last_bar`：`_refresh_signal()` 是**先**把
            `st.last_bar = last` 写掉、**再**调这里的。只要这一次拿到的是降级帧
            （库被锁 / 补库没跟上 / 刚启动还没读回来），「同一根 bar 不重算」那道
            闸门就会把这条策略**永久**钉在降级帧上 —— 2026-11-23 19:14 的白银
            基本面分位组合就是这样：库里明明有 2445 根日线，它却一直用「实时原始
            价 2643 根」算信号，理论列显示 −2，而回测最后一笔 11-18 就平了（该 0）。

            节流 5 秒：真·没有历史时不能每个 tick 都去读一遍几十万行。
            """
            st.frame_ok = False
            st.frame_note = note
            if retry:
                now = time.time()
                seen = getattr(self, "_frame_retry", None)
                if seen is None:
                    seen = self._frame_retry = {}
                if now - seen.get(key, 0.0) > 5.0:
                    seen[key] = now
                    st.last_bar = None       # 逼下一轮重读，别把坏帧钉死
            return live if out is None else out

        base = self._qfq_base.get(key)
        if base is not None and len(base) > 1:
            # 🔴 兜底：缓存里那一份的**周期**必须和这条策略对得上。
            #
            # 2026-12-07 现场：`_qfq_base` 的写入键原先不带周期，`JD_DCE` 上
            # 15m / 1h / 2h 三条策略互相覆盖，1h 那条拿到了 15m 的帧 —— 索引
            # 间隔是 15 分钟，信号在 10:00~13:00 恒 −1，理论仓一直是 −6，
            # 而回测（`load_main` 拿真 1h）12-04 14:00 就该收 0。
            #
            # 写入侧已经改成带周期了；这里再判一次是因为**缓存是进程级**的，
            # 老进程、热重载、别的调用点写进来的都有可能。判据只看「中位间隔」：
            # 分钟级周期的间隔是 15/60/120 分钟，差一个数量级，不会误伤。
            try:
                step = pd.Series(base.index).diff().dropna().median()
                want = pd.Timedelta(seconds=barclock.rt_sec(st.cfg.period))
                # 容差 0.5 倍：夜盘 / 午休会让个别间隔变大，但中位数是准的
                if step.total_seconds() > 0 and step < want * 0.5:
                    self._log(
                        f"{st.title()}：缓存里的前复权历史是别的周期的"
                        f"（{step} 一根，这条策略是 {want}）—— 丢掉重读，"
                        "否则信号和回测对不上")
                    self._qfq_base.pop(key, None)
                    base = None
            except Exception:                    # noqa: BLE001
                pass
        if base is None:
            try:
                base = tqdata.load_main(
                    st.cfg.symbol, st.cfg.exchange, st.cfg.period, adjust="qfq"
                )
            except Exception as exc:  # noqa: BLE001
                # 读不到前复权历史也别把策略打死：退回实时原始价，至少还出得了信号
                self._log(
                    f"{st.title()}：读前复权历史失败，暂用实时原始价"
                    f"（{type(exc).__name__}: {exc}）"
                )
                base = pd.DataFrame()
            if base is not None and not base.empty:
                self._qfq_base[key] = base
            # 🔴 读失败**不能**把一张空表写进缓存：写进去以后 `_refresh_db_stamp`
            # 只在库文件 mtime 变化时才清，于是「锁一解除 / 库一修好」也不会重试
            # —— 这条策略会一直跑在「实时原始价」降级帧上，而原始价带着换月跳空，
            # 算出来的建仓价、信号全是另一个东西（2026-11-20 16:49 铅就是这么被
            # 记成 11-13 建仓的）。空表只当「这次没读到」，下一次 tick 再读。
        if base is None or base.empty:
            return _degrade(f"没有本地历史，用实时原始价 {len(live)} 根")
        # 🔴 柜台源：先用**基础行情（天勤）**把「库尾 → T」补上，全程在内存里做。
        # 不走「topup.save() 写库 + _qfq_base 整份重读」那一套 —— 那样要抢
        # DuckDB 写锁（冲突了 `_top_err` 会一直重试「库被别的连接锁着」），
        # 而且 17 万根表每次重读都是秒级。2026-12-01 用户定的解耦方案。
        live = self._attach_base(st, base, live)
        if live is None or live.empty:
            return _degrade("基础行情（天勤）补数后实时段仍为空")
        # 源周期层面合完补数段之后，才合成到目标周期（见上面 `n` 那段注释）
        keep_adj = bool(getattr(live, "attrs", {}).get("live_is_adjusted", False))
        if n > 1:
            live = tqdata.resample(live, n)
            if keep_adj:
                # `resample` 会丢 attrs；柜台序列自带前复权标记的要补回去，
                # 否则 `merge_live()` 的重叠段会再乘一次本地因子
                live.attrs["live_is_adjusted"] = True
        if live is None or live.empty:
            return _degrade("合成目标周期后行情帧为空")
        # 🔴 库尾之后跨了换月：不再停算/降级，直接**按切换表的复权因子重新拼接**
        # （用户 2026-12-16：「最主要需要把行情按照换月价差做修正拼接，不然信号
        # 会不准确了」）。`merge_live()` 给新增段一律赋 `adj_factor = 1.0`
        # （拿库尾当基准），跨换月时那个 1.0 是错的 ⇒ 接缝一根假跳空；这里改成走
        # `_roll_merge()` 用现成 `adj_factor_series/factor_at` 把两边折到同一锚。
        # `_switch_guard` 仍调用：它负责触发一次后台写库 + 重刷因子（DB 侧收盘后
        # 自愈），但**不拦这一根信号**。
        rolled = not self._switch_guard(st, base, live)
        if not rolled and len(live) and live.index[-1] == base.index[-1]:
            # 尾巴相等时 `_switch_guard` 放行（没有新增段）；但库尾那根可能
            # 还是旧合约（下载的日线），天勤实时主连同一根已按新合约走
            # （提前一根换月）—— 这种情况必须按实时段自己的因子折一遍，
            # 否则 `merge_live` 会把新合约价乘上旧因子（2404×0.986054）。
            try:
                from ttrade import frame_build as _fb

                _rec = self._roll_table(st)
                if _rec is not None and not getattr(_rec, "empty", True):
                    _rl = _fb._live_roll_table(
                        _rec, live, st.cfg.symbol, st.cfg.exchange,
                        st.cfg.period)
                    if (_rl is not None and len(_rl)
                            and pd.Timestamp(_rl["switch_date"].iloc[-1])
                            < pd.Timestamp(_rec["switch_date"].iloc[-1])):
                        rolled = True
            except Exception:                # noqa: BLE001 - 认不出来按老路
                pass
        if live.index[0] > base.index[-1] and not rolled:
            # 本地历史太旧，和实时段接不上（中间断了一截）。硬拼会在断口造一次
            # 假跳空，比用原始价更糟 —— 退回实时原始价，并记一条日志
            # （跨换月那一下走 `_roll_merge`；真缺交易日仍由下面 `_hole_days` 拦）
            self._log(f"{st.title()}：本地历史与实时段接不上，暂用实时原始价")
            return _degrade(f"本地历史与实时段接不上（本地止于 "
                            f"{base.index[-1]:%m-%d %H:%M}），用实时原始价 "
                            f"{len(live)} 根")
        # **和回测同源同长**：`replay.run` 先按 `range_years` 切一刀（还多留
        # `WARMUP_BARS` 根预热），这里切同一刀。详情页画多少根、从哪根开始算，
        # 实盘就用同样那些根 —— 所见即所得。
        prefix_cache = None
        if rolled:
            merged = self._roll_merge(st, base, live)
            if merged is None or merged.empty:
                merged = merge_live(base, live)
        else:
            from ttrade.tqlive import LiveFramePrefix

            prefixes = getattr(self, "_live_frame_prefix", None)
            if prefixes is None:
                prefixes = self._live_frame_prefix = {}
            if key not in prefixes:
                if len(prefixes) >= 256:
                    prefixes.pop(next(iter(prefixes)))
                prefixes[key] = LiveFramePrefix()
            prefix_cache = prefixes[key]
            local = prefix_cache.for_window(base, st.cfg, self._hole_days)
            merged = prefix_cache.merge(local, live)
            if hasattr(st, "_profile_details"):
                st._profile_details.update(history_rows=len(base), merge_rows=len(local))
        # 🔴 实时补数段只有 OHLCV、没有 amount（2026-12-22 用户现场）：合并后
        # 那几行是 NaN，`f_log_amount_20` 的 rolling(20) 整窗被带崩，实盘因子
        # 跟着变 NaN。只填空、不覆盖本地真实成交额，口径同 tqdata.load_bars。
        try:
            from ttrade import frame_build as _fb

            if prefix_cache is not None:
                merged = prefix_cache.fill_amount(merged, st.cfg.symbol, st.cfg.exchange)
            else:
                merged = _fb.fill_amount(merged, st.cfg.symbol, st.cfg.exchange)
        except Exception:                          # noqa: BLE001 - 补不上不影响老流程
            pass
        # 价格空间所属合约（给截面播种 / 理论建仓价用）：`_roll_merge` 折过的帧
        # 锚在实时段末根那个合约上；没折过的帧锚在帧末交易日的主力上。
        try:
            if not getattr(merged, "attrs", {}).get("roll_space"):
                rec_sp = self._roll_table(st)
                d_sp = _td_vec([merged.index[-1]])[0]
                sp = _contract_on_day(rec_sp, f"{d_sp:%Y-%m-%d}")
                if sp:
                    merged.attrs["roll_space"] = sp
        except Exception:                    # noqa: BLE001 - 没表就老口径
            pass
        miss = self._hole_days(merged)
        if miss:
            # 🔴 先用库里的最新进度自愈一次，再决定要不要报缺：`_qfq_base` 是
            # **进程启动时**读的那一份副本，库补好了它也不会自己变 —— 2026-11-17
            # 用户上午补完 5m 历史，界面上的「理论」还全是 0，就是因为这里一直
            # 拿着 11-10 的旧 base 判缺、每 tick 直接 return（连信号都不算）。
            # 判据用「库里最后一根」：只有它比手上这份新才重读，不会每 tick 重读。
            try:
                db_last = tqstore.last_dt(st.cfg.symbol, st.cfg.exchange, st.cfg.period)
            except Exception:  # noqa: BLE001
                db_last = None
            if db_last is not None and db_last > base.index[-1]:
                self._qfq_base.pop(key, None)
                self._log(f"{st.title()}：本地库已补到 {db_last:%m-%d %H:%M}，"
                          "重读前复权历史（不用重启）")
                # 🔴 这里原来只 `return pd.DataFrame()`，`st.last_bar` 早在调用前
                # 就写好了 ⇒ 下一轮「同一根不重算」直接返回 ⇒ 这句「不用重启」
                # 其实永远不会生效（2026-11-23 与白银那条一起查出来的）。
                st.last_bar = None
                return pd.DataFrame()
            # 🔴 缺交易日就**不算信号**：跨着断口算出来的指标是错的，拿它下单就是
            # 「回测持仓、实盘空仓」这种对不上账。保持原仓，把原因写出来。
            note = (f"K 线缺 {len(miss)} 个交易日（{miss[0]:%m-%d}~{miss[-1]:%m-%d}），"
                    "实时段直接接在旧数据后面 —— 先补历史再算信号")
            if self._gap_note.get(key) != note:
                self._gap_note[key] = note
                st.last_action = note
                self._log(f"{st.title()}：{note}")
            return _degrade(note, pd.DataFrame())
        self._gap_note.pop(key, None)
        # 🔴 帧尾整体落后：`hole_days` 查不出来（内部没断口，实时段最后一根就是
        # 合并后最后一根），但这一帧比「此刻本该到的 bar」旧了 —— 说明本地库没补上、
        # 实时序列也还没回补完。在这上面算出的 signal 和回测是两码事，不能拿去下单。
        exp = expected_last_bar(st.cfg.symbol, st.cfg.exchange, st.cfg.period)
        step = pd.Timedelta(seconds=barclock.rt_sec(st.cfg.period))
        # 🔴 判据是「帧尾必须 >= exp」，**不许再减一根**（2026-12-09 SBBox 现场）。
        # `expected_last_bar` 回的是「已经走完的最后一根的起点」，帧尾比它旧就是
        # 落后。原来写成 `< exp - step`，等于放行「只差一根」—— 中午重启那天
        # 帧尾停在 10:00、exp 是 11:00，`10:00 < 11:00 - 1h` 为假，残帧照样算信号，
        # 冷启动把 target 播成 0；等 13:31 真信号上来，按 0 的基线去"补开"，
        # SA 就开了两遍 44 手（账户 -88、理论 -44）。
        if exp is not None and merged.index[-1] < exp:
            note = (f"行情帧停在 {merged.index[-1]:%m-%d %H:%M}，"
                    f"按交易时段此刻该到 {exp:%m-%d %H:%M}（本地库没补上/实时未回补完），"
                    "本根不算信号")
            if self._gap_note.get(key) != note:
                self._gap_note[key] = note
                st.last_action = note
                self._log(f"{st.title()}：{note}")
            return _degrade(note, pd.DataFrame())
        # 🔴 同一天内部的缺口：`hole_days()` 按交易日判，抓不到这种「库里一段 +
        # 补数段一段、中间空几根」的缝。残帧上算出来的 signal 和回测（库补齐后）
        # 不是一回事，拿它播种理论仓就是「重启一次盘面全错」（2026-12-09）。
        #
        # 🔴 **只在冷启动、还没播种时判**（同日用户第二次指出：「补数据一次之后，
        # 数据就在实盘的策略数据内存里头了，不需要再补了」）。补数成功后那段就
        # 常驻在策略的帧里，不会自己变残；每根 bar 再判一遍纯粹是拿一个历史老洞
        # 把策略永久钉死（sn 1h 的现场：理论仓一次都没写过）。播种之后
        # 「数据到齐没」由上面那道帧尾闸（`< exp`）继续管，两道闸分工不重叠。
        miss_today = ([] if getattr(st, "based", False)
                      else self._missing_today(st, merged, exp))
        if miss_today:
            note = ("最近一个交易日缺 " + str(len(miss_today)) + " 根（"
                    + "、".join(f"{t:%m-%d %H:%M}" for t in miss_today[:4])
                    + ("…" if len(miss_today) > 4 else "")
                    + "），本地库与补数段中间空了一段 —— 先补历史再算信号")
            if self._gap_note.get(key) != note:
                self._gap_note[key] = note
                st.last_action = note
                self._log(f"{st.title()}：{note}")
            # `retry=False`：数据不会因为「再读一遍库」就变好（要等补库落盘或下一
            # 根新 bar），别每 5 秒丢一次 `last_bar` 空转重算
            return _degrade(note, pd.DataFrame(), retry=False)
        # 🔴 `live=True`：实盘只认「从哪开始」，不认 `bt_end`（区间设在过去
        # 不等于实盘该空仓）。这一句和回测那句必须是同一个函数，否则两边窗口
        # 不一样，实盘算出手数和回测对不上
        merged = replay.window_of(merged, st.cfg, live=True)
        if merged is None or len(merged) < 2:
            return _degrade(f"本地历史切片后不足 2 根，用实时原始价 {len(live)} 根")
        # 帧尾（实时 / 补数）可能缺 `trading_day`：补上再交出去，
        # 否则「按交易日算当日开盘」的策略当天会整段不触发（见 `_fill_trading_day`）
        merged = _fill_trading_day(merged)
        st.frame_ok = True
        # 柜台源下 `live` 里已经掺了基础行情（天勤）补的那一段（见 `_attach_base`），
        # 所以这里不再写「实时 N 根」，写成「实时/补数」才和实际对得上
        st.frame_note = (f"前复权本地 {len(base)} 根 + 实时/补数 {len(live)} 根"
                         f"（合并后 {len(merged)} 根，起点 "
                         f"{merged.index[0]:%Y-%m-%d %H:%M}）")
        return merged

    def _note_target(self, st: SlotState, prev: int, bar) -> None:
        """目标仓一变就写一行 `[TGT]` 到 `live.log`。

        只进界面日志是不够的：那份在内存里，关窗就没了。而「实盘这根 bar 为什么
        开仓」恰恰是事后才问的 —— 到时候账户、持仓、委托全变了，只剩日志能说明
        当时 signal / lots / 行情来源各是什么。
        """
        msg = (f"{st.title()}：目标 {prev:+d} → {int(st.target):+d} 手"
               f"（signal={st.signal:+d} lots={st.lots} 末根={bar}"
               + (f"；{st.frame_note}" if st.frame_note else "") + "）")
        if self._diag is not None:
            self._diagw("TGT", msg)

    @staticmethod
    def _is_ml(cfg) -> bool:
        """这条策略是不是机器学习。ML 实盘的信号走后台线程（见 `MlSignals`）。"""
        return (getattr(cfg, "family", "") == "factor"
                and (getattr(cfg, "factor_mode", "") or "single") == "ml")

    def _signal(self, st: SlotState, df: pd.DataFrame) -> int:
        """按当前配置算出最后一根 bar 上的目标仓位（-1 / 0 / 1）。

        规则策略和因子策略走两条不同的路。因子策略用的是和研究页同一套
        `run_factor_strategy`：同一个因子、同一组阈值，回测里是几手、实盘就是
        几手 —— 两边各写一份的话，「回测赚钱、实盘亏钱」永远说不清是策略不行
        还是实现不一致。

        **「规则 + 因子过滤」走 `run_rule_with_filter`**：以前这里只跑规则、
        完全不看 `factor_mode`，于是回测里被否决掉的那些开仓，实盘照开 ——
        账户里真会多出那些仓位，而且两条曲线从第一天起就不是同一条。

        **机器学习不走这里**（实盘）：`_refresh_signal` 会把 ML 交给后台线程，
        这里只留一条同步的慢路径给离线测试 / 脚本用。

        `orient="auto"` 在实时段有个天然缺陷：方向是按全样本 IC 的符号定的，
        样本一变就可能翻。用户要是没显式指定方向，日志里会看到它翻。
        """
        inputs = self._signal_inputs(st, df)
        if inputs is None:
            return 0
        return self._apply_signal(st, inputs, inputs.compute())

    def _signal_inputs(self, st, df, *, snapshot=False):
        mode = st.cfg.factor_mode or ""
        # 要算因子的三种情况：因子策略本身、规则 + 因子过滤。衍生列（展期 /
        # 期权）得先挂上，不然那几个因子整列 NaN，过滤会把所有信号都否掉
        needs_factor = st.cfg.family == "factor" or (
            st.cfg.family == "rule" and bool(mode))
        if needs_factor:
            if len(df) < FACTOR_MIN_BARS:
                # 不许静默返回 0：面板上的「理论 0 手」会被读成「策略看空」，
                # 而真相是「历史还不够，没算出来」
                self._note_once(
                    st, f"数据不足 {len(df)}/{FACTOR_MIN_BARS} 根："
                        "因子全是 NaN，暂按空仓处理（等历史补齐）")
                return None
            df = self._with_aux(st, df)
            df = fstrat.with_period(df, st.cfg.period, st.cfg.symbol, st.cfg.exchange)

        cfg = copy.deepcopy(st.cfg) if snapshot else st.cfg
        fc, extra = None, {}
        if needs_factor and (cfg.family == "factor" or not getattr(cfg, "strategy_filter_sid", "")):
            fc = replay.factor_config(cfg.factor_cfg or {})
            extra = self._period_extra(st, fc)
        cache = getattr(st, "factor_signal_cache", None)
        if cache is None:
            cache = fstrat.FactorSignalCache()
        if snapshot:
            df = df.copy(deep=True)
            extra = {k: v.copy(deep=True) for k, v in extra.items()} if extra else {}
        return live_compute.Inputs(df, cfg, fc, extra, cache)

    def _apply_signal(self, st, inputs, result):
        """Only the owner thread may commit caches, theoretical entries and trade notes."""
        rule, out, rule_ms, compute_ms = result
        st.factor_signal_cache = inputs.cache
        df = inputs.frame
        details = getattr(st, "_profile_details", None)
        if details is not None:
            details["compute_ms"] = round(compute_ms, 1)
            if rule_ms is not None:
                details["rule_ms"] = rule_ms
        if out is not None:
            self._note_dropped(st, list(st.cfg.factor_keys or []), out)
            self._note_theo_entry(st, df, out.df["signal"])
            self._note_frame_trade(st, out.df["signal"])
            sig = out.df["signal"].iloc[-1]
            return 0 if pd.isna(sig) else int(sig)
        if getattr(st.cfg, "strategy_filter_sid", ""):
            aux_df = self._with_aux(st, df)

            def _sf_loader(p: str):
                if p == st.cfg.period:
                    return aux_df
                raw = tqdata.load_main(st.cfg.symbol, st.cfg.exchange, p,
                                       adjust="qfq")
                return self._aux_frame(raw, st.cfg.symbol, st.cfg.exchange, p)

            try:
                token = getattr(st, "_filter_frame_token", None)
                cache = getattr(self, "_tick_filter_cache", None) if token else None
                ck = (token, st.cfg.key(), st.cfg.period, st.cfg.strategy_filter_sid,
                      tuple(st.cfg.factor_keys or ()))
                hit = cache.get(ck) if cache is not None else None
                t0 = time.monotonic()
                if hit is None:
                    sf = sfilter.prepare(
                        st.cfg, st.cfg.key(), st.cfg.period, base_df=aux_df,
                        frame_loader=_sf_loader)
                    t1 = time.monotonic()
                    ref_sig = sfilter.compute_signal_series(
                        sf["ref_cfg"], sf["ref_df"], base_period=sf["ref_period"],
                        extra=sf["extra"],
                        signal_cache=sfilter.reference_cache(st.factor_signal_cache))
                    t2 = time.monotonic()
                    if cache is not None:
                        cache[ck] = (sf, ref_sig)
                else:
                    sf, ref_sig = hit
                    t1 = t2 = time.monotonic()
                if details is not None:
                    details.update(filter_cache_hit=hit is not None,
                                   filter_prepare_ms=round((t1-t0)*1000, 1),
                                   ref_signal_ms=round((t2-t1)*1000, 1))
                t3 = time.monotonic()
                out = sfilter.run_rule_with_strategy_filter(
                    aux_df, rule["signal"].to_numpy(int), ref_signal=ref_sig,
                    signal_cache=st.factor_signal_cache, **sf)
                if details is not None:
                    details["filter_apply_ms"] = round((time.monotonic()-t3)*1000, 1)
            except Exception as exc:  # noqa: BLE001
                self._note_once(st, f"按策略过滤暂不可用：{exc}（暂按空仓处理）")
                return 0
            self._note_theo_entry(st, aux_df, out.df["signal"])
            self._note_frame_trade(st, out.df["signal"])
            sig = out.df["signal"].iloc[-1]
            return 0 if pd.isna(sig) else int(sig)

        self._note_theo_entry(
            st, df, rule["signal"],
            rule["stop_dist"] if "stop_dist" in rule.columns else None,
            rule["entry_long"] if "entry_long" in rule.columns else None,
            rule["entry_short"] if "entry_short" in rule.columns else None,
            rule["exit_long"] if "exit_long" in rule.columns else None,
            rule["exit_short"] if "exit_short" in rule.columns else None)
        self._note_frame_trade(st, rule["signal"])
        sig = rule["signal"].iloc[-1]
        return 0 if pd.isna(sig) else int(sig)

    def _period_extra(self, st: SlotState, fc) -> dict:
        """跨周期因子要用的别的周期行情：`{周期: DataFrame}`。

        和回测同一套取数（`tqdata.load_main`，前复权）—— 实盘的日线因子和
        回测的日线因子必须是同一份数，否则「回测赚钱、实盘亏钱」又要从头查。
        没配跨周期因子时返回空 dict，一次多余的读都不做。
        """
        # 闸门不能是 `fc.factor_periods`：周期编在因子实例 id 里
        # （`mom_60@1d_tq`），新配置下那个映射是空的
        keys = list(st.cfg.factor_keys or [])
        sym, ex = st.cfg.symbol, st.cfg.exchange
        return fstrat.period_frames(
            fc, keys, st.cfg.period,
            lambda p: self._aux_frame(
                tqdata.load_main(sym, ex, p, adjust="qfq"), sym, ex, p),
            extra_keys=list(getattr(fc, "trigger_keys", None) or []),
        )

    #: 衍生列缓存上限（键 = 品种/交易所/周期/末根/根数）。
    #: 一帧 1h×47 列约 5.9MB（15,764 根），48 条上限 ≈ 280MB —— 35 个品种同时
    #: 跑时够用，又不会把内存吃爆（这台机器上还要跑回测 / GUI）。
    AUX_CACHE_MAX = 48

    def _aux_frame(self, df: pd.DataFrame, sym: str, ex: str,
                   period: str = "") -> pd.DataFrame:
        """给跨周期帧补上衍生列（展期 / 期权 / 基本面）。

        `tqdata.load_main()` 只给 OHLCV + 持仓量。研究页那边 `DataStore.get()`
        加载时会走 `auxdata.attach_for_period` 把期限结构和期权列
        并进来；实盘这条链路自己拼 df，漏了这一步 —— `roll_main_oi`、`iv_*`、
        `pcr` 这些因子在跨周期帧上整列 NaN，`factor_matrix` 把它们**静默剔除**，
        于是实盘跑的是「少几个因子」的另一条策略，界面上一个字都不提示。
        实测 IM 上 `roll_main_oi@1d_tq`：研究页 78% 有值，实盘 0%。

        日线用 `attach`（那根 K 线的收盘和期限结构是同一天同一时刻算的，谁都
        不领先谁）；分钟用 `attach_intraday`（同一天上午的 bar 不可能知道收盘后
        才有的近远月价差，只能用上一交易日的快照）。
        """
        if df is None or df.empty:
            return df
        # 🔴 **必须缓存**（2026-12-03 实测）：`attach_for_period` 一次 1.45 秒
        # （要读展期 / 期权 IV 那几张横截面表），而 `_period_extra`（跨周期因子）
        # 和 `_cross_load_period`（截面逐品种）都是**每根 bar 重新调**的 ——
        # 不缓存等于每个 tick 付 N × 1.45 秒，tick 循环被它吃满，表现就是
        # 「每 5~10 秒才多一个品种就绪」。
        #
        # 键取 (品种, 交易所, 周期, 末根, 根数)：衍生列是按**交易日**对齐的
        # （日线同日 / 分钟隔一日），同一根 bar 内容变（盘中 close 在动）不影响
        # 对齐结果；换 bar / 补库后根数变了自然失效。
        key = None
        try:
            key = (sym, ex, period, df.index[-1], len(df))
            cache = getattr(self, "_aux_cache", None)
            if cache is None:
                cache = self._aux_cache = {}
            hit = cache.get(key)
            if hit is not None:
                return hit.copy()      # 调用方可能会就地改列，给副本
        except Exception:                              # noqa: BLE001
            key = None
        try:
            # 口径只有一份：`attach_for_period`（日线同日 / 分钟隔一日）。
            # 以前这里是第三份实现（按 `bar_period(df)` 猜），`_with_aux` 又是
            # 第四份（不分周期一律隔一日）—— 同一个「日线该用哪天的期限结构」
            # 有四种说法，漂掉是必然的。没传周期时退回按帧形态判。
            from ttrade.auxdata import attach_for_period, bar_period

            # 🔴 实盘历史一律来自天勤库（load_main），展期也必须纯天勤 —— 不能
            # 因为策略配了 1d/2d/1w 就误挂 Tushare 展期，两套源不能混（2026-11-25）。
            out = attach_for_period(df, sym, ex, period or bar_period(df),
                                    curve_source="tq")
            if key is not None:
                try:
                    cache = getattr(self, "_aux_cache", None)
                    if cache is None:
                        cache = self._aux_cache = {}
                    cache[key] = out
                    if len(cache) > self.AUX_CACHE_MAX:
                        cache.clear()
                        cache[key] = out
                except Exception:                      # noqa: BLE001
                    pass
            return out
        except Exception:      # noqa: BLE001 - 衍生数据缺了不该让策略停摆
            return df

    def _note_dropped(self, st: SlotState, keys: list, out) -> None:
        """有因子被剔除时说一次 —— 静默剔除是最难查的一类问题。

        `factor_matrix` 把「这个标的、这条链路上算不出值」的因子剔掉是合理的
        （美股没有持仓量），但**实盘这条链路缺列**也会走到同一条路径：策略照
        跑、仓照开，只是过滤条件比回测少几票，曲线上看不出异常，等到实盘和
        回测对不上才发现（本次就是 `roll_main_oi@1d_tq` 在跨周期帧上整列 NaN）。
        """
        fmat = getattr(getattr(out, "pack", None), "fmat", None)
        if fmat is None:
            return
        kept = set(getattr(fmat, "columns", []))
        gone = [str(k) for k in keys if str(k) not in kept]
        sid = str(getattr(st.cfg, "sid", "") or "")
        # 名字只是给人看的，**不许在这条路上抛异常**：日志函数一炸，整轮信号都
        # 没了。自检里借的是个没有 `title()` 的壳，实盘配置也可能没有 sid
        try:
            name = str(st.title() or "")
        except Exception:                    # noqa: BLE001
            name = ""
        name = name or sid or str(getattr(st, "symbol", "") or "槽位")
        # 自检里只借 `_signal` 一条路，不会走完整 __init__
        warned = getattr(self, "_factor_warned", None)
        if warned is None:
            warned = self._factor_warned = set()
        # 🔴 **「实际参与合成几个」这条一定要记**（哪怕一个都没被剔除）：
        # 回测和实盘对不上时，第一个要问的就是「两边喂进去的列一样吗」。
        # 只记「谁被剔了」不够 —— 情况反过来（实盘比回测**多**几票）时它是
        # 一条线索都没有的，2026-11-23 集运欧线就是这么查了半天：回测空仓、
        # 实盘 +1 手，而日志里既没有剔除也没有报错。
        key = sid or name
        if key not in warned:
            warned.add(key)
            self._log(f"{name}：{len(kept)}/{len(keys)} 个因子参与合成"
                      + (f"，缺 {'、'.join(gone[:4])}" if gone else "")
                      + "（回测若与这里不同，就是两条链路喂进去的列不一样）")

    def _with_aux(self, st: SlotState, df: pd.DataFrame) -> pd.DataFrame:
        """给实时序列挂上期限结构 / 期权列。

        天勤的 K 线只有 OHLC 和持仓量，展期、期权那十几个因子读的 `c1_close`、
        `iv_near` 之类全在衍生表里。研究页是 `DataStore` 加载时挂的，实时这条
        链路自己拼 df，不挂就是整列 NaN —— 因子分数算不出来，策略永远空仓。

        🔴 **口径必须跟研究页一模一样，所以只能走 `attach_for_period`**：
        日线同日、分钟隔一个交易日。这里原来是不分周期一律 `attach_intraday`，
        于是 `1d_tq` 策略回测吃当天的期限结构、实盘吃昨天的，展期因子差一天，
        分数就分叉 —— 2026-11-20 棕榈油「回测空仓、实盘还持 2 手空单」就是它
        （score −1.2259 vs −1.3808，正好跨过 `exit_z`）。

        🔴 **失败不许静默**（2026-11-23 补）：原来 `except Exception: return df`
        一个字都不写，于是「挂不上衍生列」和「这个品种本来就没有衍生数据」在看
        日志时长得一模一样。实测代价：集运欧线多因子日内 15 个因子里 7 个读衍生
        列，挂不上只剩 8 个参与合成 ⇒ 末根 signal `+1`；挂上 12 个 ⇒ `0`。
        回测（`DataStore` 挂过）显示空仓、实盘显示 +1 手，而日志里没有任何线索。
        现在失败会写一行原因（每槽位每周期只报一次），下次一眼能看到。
        """
        cache = getattr(self, "_tick_aux_cache", None)
        if cache is None:
            cache = self._tick_aux_cache = {}
        kcache = (id(df), self._skey(st.cfg),
                  tuple(str(x) for x in (st.cfg.factor_keys or [])))
        hit = cache.get(kcache)
        if hit is not None:
            return hit
        try:
            from ttrade.auxdata import attach_for_period

            out = attach_for_period(df, st.cfg.symbol, st.cfg.exchange,
                                    st.cfg.period, curve_source="tq")
        except Exception as exc:  # noqa: BLE001 - 挂不上也要能算信号（只是因子少几票）
            self._note_once(
                st, f"衍生列挂不上（{type(exc).__name__}: {exc}）⇒ 展期 / 期权那几个"
                    "因子本轮没有值，信号会比回测少几票 —— 回测是挂过衍生列的")
            cache[kcache] = df
            return df
        if len(out.columns) <= len(df.columns):
            # 不报错但也没挂上：品种没有衍生文件，或文件里没有重叠的交易日。
            # 前者正常（纯价格因子照样能跑），后者是数据没更新 —— 说清楚是哪种
            self._note_once(
                st, "衍生列没挂上任何一列（没有该品种的期限结构 / 期权文件，"
                    "或文件与行情没有重叠日期）—— 展期、期权类因子本轮无值")
        self._check_aux_fresh(st, out)
        self._overlay_live_aux(st, out)
        cache[kcache] = out
        return out

    def _overlay_live_aux(self, st: SlotState, df: pd.DataFrame) -> pd.DataFrame:
        """日内因子：用订阅到的真实合约 / 期权报价现算，只覆盖最后那根活 bar。

        历史那一段仍是 `attach_for_period` 给的上一交易日快照，不许回写 —— 那会
        把「盘中才知道的价差」写进过去，回测和实盘立刻分叉。
        """
        cfg = st.cfg
        if not live_data.is_intraday(cfg.period) or self.feed is None:
            return df
        aux = getattr(self, "_live_aux", {}).get(f"{cfg.symbol}_{cfg.exchange}")
        if aux is None or not aux.quote_syms:
            return df
        need = getattr(self, "_data_need", {}).get(self._skey(cfg)) \
            or live_data.needed_aux(cfg.period, cfg.factor_keys or [])
        # 🔴 没有 `roll_intraday` 时不要覆盖 `roll_intra`：日频快照里的值就是
        # 昨天收盘算好的，硬用当前 tick 重算会把「昨天整天」换成「今天半天」，
        # 反而错。只有真的要日内漂移才 overlay 它。
        if not live_data.need_live_curve(cfg.period, cfg.factor_keys or []):
            need = dict(need)
            need["curve"] = False
        # 期权同理：退档到日频 / 1h 档停更时，盘中那根用日频快照就够，
        # 不许用当前 tick 现算的 IV 覆盖它（否则「昨天的日频 IV」被换成一个
        # 只有几笔成交反解出来的数，精度反而更差）。
        if not live_data.need_live_opt_tier(cfg.period, cfg.symbol,
                                            cfg.factor_keys or []):
            need = dict(need)
            need["opt"] = False
        if not (need.get("curve") or need.get("opt")):
            return df
        quotes: dict = {}
        for s in aux.quote_syms:
            try:
                q = self.feed.peek_quote(s)
            except Exception:                           # noqa: BLE001
                q = None
            if q is not None:
                quotes[s] = q
        if not quotes:
            return df
        # 标的现价 = 主连最后一根收盘价（IV 反解的 F，不能用期权权利金）
        spot = 0.0
        try:
            if len(df) and "close" in df.columns:
                spot = float(pd.to_numeric(df["close"], errors="coerce").iloc[-1])
        except Exception:                                # noqa: BLE001
            spot = 0.0
        aux.snapshot(quotes, cfg.symbol, cfg.exchange, need, spot=spot)
        return aux.overlay(df, cfg.period, need)

    def _check_aux_fresh(self, st: SlotState, df: pd.DataFrame) -> None:
        """衍生快照落后太多就提示一次。

        展期 / 期权在分钟线上只能用「上一个交易日」的收盘快照，实盘也一样 ——
        这是 PIT 的要求，不是缺陷（盘中不可能知道今天收盘后的期限结构）。
        但如果用户几天没更新衍生数据，快照就停在几天前：因子有值、但那个值是
        上周的期限结构，看着正常其实是死的。

        **要看快照文件本身的末日，不能看 df 里最后一个非空值**：
        `attach_intraday` 用的是 `ffill`，缺的交易日会沿用最后一条快照，
        df 里永远「有值到今天」，判据就永远不会触发。

        正常滞后 1 个交易日（今天用昨天的），>= 2 才算缺。
        """
        key = self._skey(st.cfg)
        if key in self._aux_warned:
            return
        try:
            from ttrade.auxdata import _default_dir, load_curve, load_opt

            aux_dir = _default_dir()
            last = None
            for part in (load_curve(aux_dir, st.cfg.symbol, st.cfg.exchange, "tq"),
                         load_opt(aux_dir, st.cfg.symbol, st.cfg.exchange,
                                  source="tq")):
                if not part.empty:
                    d = pd.Timestamp(part.index[-1])
                    last = d if last is None or d < last else last
            if last is None:
                return                      # 没有衍生数据，因子本来就是空的
            td = (pd.to_datetime(df["trading_day"]) if "trading_day" in df.columns
                  else pd.Series(pd.DatetimeIndex(df.index).normalize(), index=df.index))
            days = pd.DatetimeIndex(sorted(set(td.dropna())))
            lag = int((days > last).sum())
            if lag >= 2:
                self._aux_warned.add(key)
                self._log(
                    f"{st.title()}：衍生数据只到 {str(last)[:10]}，"
                    f"落后 {lag} 个交易日 —— 展期 / 期权因子用的是旧快照，"
                    f"去「数据管理」页补一次"
                )
        except Exception:  # noqa: BLE001
            pass

    # ---- 手数 ----

    def _quote_obj(self, symbol: str):
        """按合约取盘口。**统一走全局行情源**，源没连上才退回账户那条连接。

        为什么不是「账户有就用账户的」：一条策略的盘口只该有一个来源。行情源和
        账户各取一个价，会出现「按 A 源定价、报文发到 B 柜台」，追单时两边来回
        跳。源断了才退化到账户，因为柜台自己也有 md，能撑一会儿。
        """
        if not symbol:
            return None
        src = self.feed if (self.feed is not None and self.feed.ready) else self.api
        if src is None:
            return None
        try:
            return src.get_quote(symbol)
        except Exception:  # noqa: BLE001
            return None

    def _contract_quote(self, symbol: str):
        """真实合约的行情对象。拿不到就返回 None —— 定仓失败不该让策略停机。"""
        return self._quote_obj(symbol)

    def _mark_price(self, st: SlotState, df: pd.DataFrame) -> float:
        """算手数用的价格。优先真实合约的最新价，没有就用最后一根收盘。"""
        q = self._contract_quote(st.underlying)
        p = float(getattr(q, "last_price", 0) or 0) if q is not None else 0.0
        if p > 0 and math.isfinite(p):
            return p
        try:
            return float(df["close"].iloc[-1])
        except Exception:  # noqa: BLE001
            return 0.0

    # ---- 品种价格 / 当日盈亏 / 持仓盈亏（界面上那三列） ----

    def _last_px(self, symbol: str) -> float:
        """合约最新价。取不到返回 0（调用方一律按「没有价」处理，不当成 0 元）。"""
        if not symbol:
            return 0.0
        q = self._contract_quote(symbol)
        try:
            p = float(getattr(q, "last_price", 0) or 0) if q is not None else 0.0
        except (TypeError, ValueError):
            return 0.0
        return p if p > 0 and math.isfinite(p) else 0.0

    def _day_base(self, st: "SlotState", today: str, contract: str = "") -> tuple[float, str]:
        """**昨收基准**（当日盈亏 / 已落袋那一半共用）—— 真昨收优先。

        🔴 **不能把 `_pre_px()` 排第一**（2026-12-02 用户报 NR 30m / 2h）：
        `_pre_px()` 读的 `pre_close` 在**天勤和 CTP 两边都是「昨结算价」**，不是
        「昨日收盘价」（见 `broker_api._fill_quotes()` 的注释）。用户定的口径是
        「昨仓按 **当前价 − 昨日收盘价**」——结算价和收盘价能差几十点，NR 那两条
        腿就差出 353 元（昨收 16280、昨结算 16244.7，1 手 × 乘数 10）。

        真昨收只能从行情里取「`today` 之前、最后一根**日盘** bar 的 close」：
        `_prev_close()` 明确要求 `hour < 18`（夜盘 21:00 那根属于次日，不能当
        昨收）。所以顺序是 实时序列 → 本地库 → 昨结算兜底。

        🔴 **换月日必须把昨收折到 `contract`（默认当前主力）的价空间**：
        主连原始序列里昨天收盘那根还是**老合约**的价（JM 2026-12-16 换月：
        昨收 1493 属于 jm2701，今天新主力 jm2705 现价 1358.5）。直接相减会把
        −134.5 点的换月价差当亏损（48 手 × 60 = 38 万）。这里按切换表把
        「`today` 之前生效的合约 → `contract`」的 ratio 折上去；落在最后那级
        昨结算兜底时本来就读的是 `contract` 自己的盘口，不再折。

        返回 `(基准价, 说明)`；说明非空表示**退到了昨结算**，调用方必须写进
        note / 日志 —— 不能让用户把一个不同口径的数字当成昨收看。
        """
        target = str(contract or getattr(st, "underlying", "") or "")
        scale = 1.0
        if target and getattr(st, "cfg", None) is not None:
            try:
                rec = self._roll_table(st)
                raw_space = _contract_before_day(rec, today)
                scale = _roll_scale_rec(rec, raw_space, target, ref_day=today,
                                        factors=roll_cache.factors(rec, _contract_factors))
            except Exception:                  # noqa: BLE001 - 折算失败按不折（老口径）
                scale = 1.0
        def _one(fn) -> float:
            try:
                v = float(fn() or 0)
            except Exception:                  # noqa: BLE001 - 只影响显示
                v = 0.0
            return v if (v > 0 and math.isfinite(v)) else 0.0

        lv = _one(lambda: self._live_prev_close(st, today))
        dv = _one(lambda: self._db_prev_close(st, today))
        scaled = scale > 0 and math.isfinite(scale) and abs(scale - 1.0) > 1e-12
        if not scaled:
            if lv > 0:
                return lv, ""
            if dv > 0:
                return dv, ""
        elif lv > 0:
            # 🔴 换月日的实时昨收可能是两种空间：本地库（adjust="none"）肯定是
            # 老合约原始价；实时序列则看来源 —— 柜台历史段 / 天勤主连的历史段
            # 可能已经是当前主力空间（JM 2026-12-16 实时取到的 12-15 昨收是
            # 1357.5，已经是 jm2705 的价），再乘 0.907785 就成了 1232.3 的二次
            # 复权（当日盈亏凭空多出 35 万）。拿本地老价当参照比远近区分。
            if dv > 0:
                if abs(lv - dv) <= abs(lv - dv * scale):
                    return lv * scale, ""
                return lv, ""
            return lv, ""
        elif dv > 0:
            return dv * scale, ""
        v = self._pre_px(st.underlying)
        if not (v > 0 and math.isfinite(v)) and target and target != st.underlying:
            v = self._pre_px(target)
        if v > 0 and math.isfinite(v):
            return v, "昨收没取到，退用昨结算价（口径不同，去数据管理补该品种历史）"
        return 0.0, ""

    def _pre_px(self, symbol: str) -> float:
        """昨结算价。天勤叫 `pre_close`（它就是昨结算），CTP / 融航叫
        `pre_settlement` / `pre_close` —— 都试一遍，取到就用。

        🔴 它是**昨结算**，不是昨收。要昨收走 `_day_base()`。"""
        if not symbol:
            return 0.0
        q = self._contract_quote(symbol)
        if q is None:
            return 0.0
        for name in ("pre_close", "pre_settlement"):
            try:
                v = float(getattr(q, name, 0) or 0)
            except (TypeError, ValueError):
                continue
            if v > 0 and math.isfinite(v):
                return v
        return 0.0

    def _live_prev_close(self, st: SlotState, today: str) -> float:
        """从**实时序列**里取昨收 —— `_pre_px` 的兜底。

        发单那一刻（`_note_order_close`）手上没有回测那份 `df`，只有 `_klines`
        的原始序列。口径注意：这里是**原始价**（没走前复权），和发单价 `px`
        同源，正是内存腿需要的那个基准。

        🔴 **不要 resample 到策略周期**：`_klines` 存的是**源周期**（4h 策略存
        的是 1h 序列），resample 成 4h 之后「日盘最后一根」会变成 10:00 那根、
        close 是 3135，而真正的日收盘是 14:00 的 3126 —— 差 9 个点。就用源周期
        原样筛「日盘那根」，1h 的最后日盘 bar 才是当日收盘。

        订阅还没回填、序列为空 ⇒ 返回 0，调用方自己想办法。
        """
        kl = self._klines.get(self._skey(st.cfg))
        if kl is None or not len(kl):
            return 0.0
        src = tqdata.PERIODS.get(st.cfg.period, (st.cfg.period, 1))[0]

        def _calc() -> float:
            return self._prev_close(bars_from_serial(kl, src), today)

        return self._pc_cache_get(("live",) + self._pc_key(st, today), _calc)

    def _db_prev_close(self, st: SlotState, today: str) -> float:
        """从**本地库**取昨收（`adjust="none"`，原始价，和发单价同口径）。

        前两条路（买盘口 `pre_close` / 实时序列）都没了才走这儿 —— 订阅一条都
        没起来时，昨收只有库里还有。平仓发单一天也就几笔，读一次库几十毫秒
        不算什么，远小于「退到开仓价算错一整笔账」。

        🔴 **必须读日线，不能读策略自己的周期**：4h / 1h 的最后一根是夜盘
        （21:00 起），夜盘属于下一个交易日，它的 close 不是「昨日收盘」。
        甲醇 2026-11-29：4h 末根 11-27 22:00 close=3174（夜盘），而 11-27
        日线 close=3126（日盘收盘）—— 差 48 点 = 5 手 × 10 × 48 = 2400 元，
        直接把 −2250 算成了 +150。

        🔴 **必须按天缓存**：`_slot_pnl` 每秒会被界面刷新调好几次 × 27 条策略，
        没缓存时只要哪条策略没 quote，就是每秒几十次读 2400 行 —— 界面直接卡住。
        取到值就一整天不再读；没取到按 60 秒重试（库可能正被下载器锁着）。
        """
        def _calc() -> float:
            # 日线优先：库里的日线按交易日落盘，11-27 那根就是 11-27 日盘收盘
            for p in ("1d_tq", "1d"):
                try:
                    df = tqdata.load_main(st.cfg.symbol, st.cfg.exchange,
                                          p, adjust="none")
                except Exception:      # noqa: BLE001 - 这个周期没有就试下一个
                    continue
                v = self._prev_close(df, today)
                if v > 0:
                    return v
            # 连日线都没有：只能退本周期（1h 准、4h 略偏，至少不是开仓价）
            df = tqdata.load_main(st.cfg.symbol, st.cfg.exchange,
                                  st.cfg.period, adjust="none")
            return self._prev_close(df, today)

        return self._pc_cache_get(("db",) + self._pc_key(st, today), _calc)

    @staticmethod
    def _pc_key(st: SlotState, today: str) -> tuple:
        return (st.cfg.symbol, st.cfg.exchange, st.cfg.period, str(today))

    def _pc_cache_get(self, key: tuple, calc) -> float:
        """昨收小缓存：**取到就不再看**（当天不会变），取不到 60 秒后再试。"""
        cache = getattr(self, "_pc_cache", None)
        if cache is None:
            cache = self._pc_cache = {}
        now = time.time()
        hit = cache.get(key)
        if hit is not None:
            val, ts = hit
            if val > 0 or now - ts < 60.0:
                return val
        try:
            val = float(calc() or 0.0)
        except Exception:  # noqa: BLE001 - 任何异常都当「这次没取到」
            val = 0.0
        if not (val == val and val > 0 and math.isfinite(val)):
            val = 0.0
        cache[key] = (val, now)
        if len(cache) > 200:                 # 界面跑几天也不会涨到天上去
            for k in list(cache)[:-100]:
                cache.pop(k, None)
        return val

    @staticmethod
    def _prev_close(df: pd.DataFrame, today: str) -> float:
        """这份行情里「`today` 那根之前」最后一根的收盘价 —— **昨收**。

        🔴 当日盈亏的已落袋只能用 `(平仓价 − 昨收)`，**绝不能退到开仓价**。
        退到开仓价算出来的是「整段持仓盈亏」，不是当日盈亏：白糖 2026-11-29
        平仓 5221、开仓 5250，行情没订阅上（`_pre_px` 拿不到 `pre_close`）就
        退成了 `(5221−5250)×7×10 = −2030`，用户当场指出不对。

        为什么从**行情**取而不去查 quote：这份 `df` 就是回测重放用的那一份，
        它的 `close` 和 `exit_price` 同一个复权口径（`_signal_frame` 给的是
        前复权），拿它当基准天然对齐 —— quote 的 `pre_close` 是原始价，遇到
        换月那段反而会差一个复权因子。

        取不到返回 0（调用方再想别的办法，但**不许**用开仓价兜底）。
        """
        if df is None or not len(df) or "close" not in df.columns:
            return 0.0
        try:
            # 🔴 三个条件缺一不可，甲醇 2026-11-29 就是第二个漏了：
            #   ① 必须早于 `today`；
            #   ② 必须是**日盘**（`hour < 18`）—— 1h / 4h 的最后一根可能是夜盘
            #      （21:00 起），**夜盘 bar 属于下一个交易日**，它的 close 不是
            #      「昨日收盘」。拿它当昨收，甲醇算出 +150，真实是 −2250。
            #   ③ `Series` 没有 `.strftime`（只有 `DatetimeIndex` 有），必须走 `.dt`。
            idx = pd.to_datetime(df.index)
            dayk = idx.strftime("%Y-%m-%d")
            keep = (idx.hour < 18) & (dayk < str(today))
            if not keep.any():
                return 0.0       # 这份行情里没有「今天之前」的日盘 bar（很少见）
            sub = df.loc[keep, "close"]
            v = float(pd.to_numeric(sub, errors="coerce").dropna().iloc[-1])
            return v if v > 0 and math.isfinite(v) else 0.0
        except Exception:  # noqa: BLE001 - 取不到就是 0，别把算账打挂
            return 0.0

    def _ib_open_trade(self, st: SlotState, df: pd.DataFrame,
                       e_long=None, e_short=None, x_long=None, x_short=None,
                       stop_dist=None):
        """K 线内那一族：拿到「最近一笔还没平的开仓」＝ (哪根, 成交基准价, 手数)。

        真正的活儿在模块级 `ib_open_trade()`（照 `run_intrabar_backtest` 那台
        状态机走一遍）。这里只负责两件事：① 按策略配置造出**和回测同一份**
        `BacktestConfig`（`replay.make_bt`，研究页 / 实盘共用这一个出口，免得
        两边乘数、保证金率、多空方向各写一遍）。

        🔴 **不缓存**（2026-12-02 用户拍板「回到极简」）。以前这里有个
        `_ibt_cache`，键是 `(sid, 根数, 末根, 参数指纹)`，省的是「2.6 万根 1h
        扫一遍 ≈ 25 毫秒、每小时每品种一次」—— 而键只要漏一项就给旧手数
        （2026-12-02：改完止损比例，回测 20 手、理论还是 17）。为 25ms 承担
        「静默旧数」这一类 bug 不划算。真慢的话先量再优化，别先猜。
        """
        if len(df) < 2:
            return None
        try:
            bt = bt_cfg(st.cfg)
        except Exception:                    # noqa: BLE001 - 造不出配置就当没仓
            return None
        return ib_open_trade(df, bt, e_long, e_short, x_long, x_short, stop_dist)

    def _entry_lots_at(self, st: SlotState, df: pd.DataFrame, j: int,
                       px: float, stop_dist=None, atr_j: int | None = None) -> int:
        """第 `j` 根（**开仓那一根**）按当时的价 / 止损距离算出来的手数。

        和回测 `size_lots(cfg, 开仓价, 现金, 开仓那根的 ATR)` / `size_lots_intrabar`
        是同一件事 —— 回测在开仓那一根算一次就再也不动了，这里也必须同一根、
        同一套输入，否则「回测 39 手、界面理论 106 手」这种账永远对不上。

        `stop_dist`：K 线内那一族的止损距离序列（策略自己给的）。`risk` 口径
        **必须**用它，不能用 `stop_mult × ATR` 反推 —— 后者要求两个配置和策略
        参数一字不差（同 `_ib_arm` 里那段注释）。
        """
        if not (px == px and px > 0):
            return 0
        cfg = st.cfg
        if (cfg.sizing or "").lower() == "risk" and stop_dist is not None:
            try:
                # 🔴 传进来的常常是 **Series**（`run_strategy` 的那一列），拿整数
                # 下标取会给到「标签索引」→ KeyError → 悄悄退回 ATR 那条路，
                # 手数就和回测差一大截（RB 1h 实测 61 vs 77）。必须按位置取。
                d = float(stop_dist.iloc[j] if hasattr(stop_dist, "iloc")
                          else stop_dist[j])
            except (IndexError, KeyError, TypeError, ValueError):
                d = float("nan")
            m = self._volume_multiple(st)
            if d == d and d > 0 and m > 0:
                # 和回测 K 线内那一族**同一个函数**（`size_lots_intrabar` 的 risk
                # 分支就是 `max(1, lots_round(risk_amount / (stop_dist × 乘数)))`）
                return int(size_lots_intrabar(bt_cfg(cfg), float(px), 0.0, d, m))
        try:
            # 🔴 j 是 T+1 成交那根；回测在开盘成交时只认 T 根已收完的 ATR
            # （`atr_arr[i-1]`），不能把 j 这根自己的 high/low/close 算进去。
            # 2026-12-01 起与 `backtest.run_backtest` / `run_level_backtest` 同口径。
            # 信号刚出在末根（T+1 还没长出来）时，调用方传 `atr_j = j + 1`：
            # 要算的是 T 那根已收完的 ATR，而不是倒退到 T-1。
            jj = int(atr_j) if atr_j is not None else int(j)
            if jj > len(df):
                jj = len(df)
            cut = df.iloc[:jj] if jj > 0 else df.iloc[:1]
            a = atr(cut, cfg.stop_atr_n)
        except Exception:                    # noqa: BLE001 - 算不出就退回本根
            return 0
        n, _why = self._size(st, float(px), a)
        return int(n)

    def _note_theo_entry(self, st: SlotState, df: pd.DataFrame,
                         series, stop_dist=None,
                         e_long=None, e_short=None,
                         x_long=None, x_short=None) -> None:
        """兜底：从信号序列倒推「理论建仓价 / 建仓交易日 / **开仓手数**」。

        🔴 **价格这一半不是主口径**（用户 2026-11-20）：「理论开仓价格，应该是从
        实盘策略中直接获取，不然如果 k 线中开仓，又算不对了」。价格的主口径是
        策略自己写下来的那个价 —— `_send()` 记的**下单价**、`_intrabar_tick()`
        记的**触发价**，见 `SlotState.theo_src`。

        🔴 **手数这一半反过来，只有这一条口径**（用户 2026-11-23）：「理论列需要
        按照开仓的手数来算，不能根据当前 K 线来算，实际上应该就从开仓那边获取，
        而不是自己擅自计算」。所以这里倒推到这波信号的起点 `k`、取成交的那一根
        `j = k+1`，用**那根 K 线的价格和 ATR** 算手数，写进 `st.theo_lots`；
        整波持有期间不再重算（回测就是这么做的，见 `SlotState.theo_lots`）。
        唯一的例外是 K 线内那一族真的触发了 —— 那一刻会按**实际下单的手数**
        刷新（`theo_lots_src = "ib"`），这里不覆盖它。

        这里只在两种情况下补价格：① 策略还没发出过委托（没行情、非交易时段、
        刚启动第一根 bar 还没走完）；② 机器学习那条路没有信号序列可推（走
        `_sync_theo_entry`）。写进去的记为 `sig` 档，**覆盖不了** `order`/`ib`
        —— 否则真成交价会被「下一根开盘」这种推断冲掉。

        `theo_day` 存的是**交易日**（夜盘 20 点后归下一个），不是自然日：拿自然
        日跟 `daylimit.trading_day()` 比，夜盘那段永远不相等，「今天开的仓」会被
        当成隔夜仓，两个数又对不上了。
        """
        try:
            n = len(series)
        except TypeError:
            n = 0
        if not n or len(df) != n:
            return
        # 🔴 **降级帧一律不写理论值**（用户 2026-11-23：白银基本面分位组合回测
        # 最后一笔 11-18 就平了、理论该是 0，界面却显示 −2）。原因就是那一轮
        # 行情是「没有本地历史，用实时原始价 2643 根」（见 `_signal_frame`）——
        # 原始价带换月跳空，算出来的信号和回测压根不是一回事。信号照算、单照下
        # （那是交易链路的事），但「理论」这一列只认**和回测同源**的前复权帧；
        # 帧一降级就冻住上一次的值，宁可不更新，也不给一个看着像真的错数字。
        if not bool(getattr(st, "frame_ok", True)):
            return
        last = series.iloc[-1]
        sig = 0 if pd.isna(last) else int(last)
        # 🔴 `signal` 列是 0 **不等于**没仓 —— 对 K 线内那族（`sbbox_ib` /
        # `im_orb`）那一列根本不是持仓状态。2026-12-02 基本面空 RB：白天空单还
        # 开着，`signal` 列是 0，这里直接把六个字段清空返回，组合页「理论 +0」
        # 挂了一下午（回测里明明有 23 手空单）。
        # 所以：**只有「没有触发列可问」时**才按 signal 列判空仓；带触发列的
        # （K 线内那族）进去问状态机，状态机也说没仓才清。
        has_triggers = e_long is not None or e_short is not None
        if sig == 0 and not has_triggers:
            drop_entry(st)
            return

        # ---- 开仓那一根：按**回测那台状态机**找，不再拿「信号段起点」当它 ----
        # 顺序很重要：手数**必须在下面那个 `rank >= order` 早退之前算**。早退是
        # 「价格已经有更可信的来源了，别再改价」，和手数是两件事 —— 放在早退
        # 后面，一旦这一波发过委托，`theo_lots` 就永远停在上一波的值上。
        #
        # 🔴 2026-11-23 用户两次点出这里的病根：
        #   「signal 段起点如果是 10-22，那确实会很多错误的」
        #   「实盘引擎的开始时间要和回测的一致」
        # `signal` 列**不是持仓状态**：AG 的段起点（09-24 00:00）比回测真正的
        # 开仓（09-23 21:00）还晚，RB 的段起点（10-22 09:00）比回测开仓
        # （09-09 22:00）晚六周 —— 拿它推手数当然对不上。现在整段交给
        # `ib_open_trade()`：同一份帧、同一个起点、同一台状态机。
        arr = series.to_numpy()
        k = n - 1
        while k > 0 and (int(arr[k - 1]) if not pd.isna(arr[k - 1]) else 0) == sig:
            k -= 1                       # 信号段起点（只在状态机给不出时兜底用）
        filled = k + 1 <= n - 1
        got = 0
        ib_dir = 0          # 状态机给的方向（K 线内那族）；0 = 没这一说
        j = min(k + 1, n - 1)
        try:
            ref = float(df["open" if filled else "close"].iloc[j])
        except (KeyError, IndexError, TypeError, ValueError):
            ref = 0.0
        if e_long is not None or e_short is not None:
            # K 线内那一族：开仓不是「信号的下一根」，而是状态机说**真正成交过**的
            # 那根 —— 那一根定了手数，整笔持有期间不再变
            hit = self._ib_open_trade(st, df, e_long, e_short,
                                      x_long, x_short, stop_dist)
            if hit is not None:
                j, ref, got = hit
                # 🔴 状态机给的方向才是真的（`ib_open_trade` 现在返回带符号手数）
                ib_dir = 1 if got > 0 else (-1 if got < 0 else 0)
                got = abs(int(got))
            elif sig == 0:
                # 带触发列但状态机也说没仓 ⇒ 真的空仓（signal 列 0 只是巧合）
                drop_entry(st)
                return
        # 🔴 价格**不折回原始价**（和 `theo_px` 那里相反），因为要跟回测对齐：
        # 回测就是用这份（前复权）帧算 `size_lots(cfg, open[i], ...)` 的。前后复权
        # 只差一个常数因子，`risk` 口径（ATR 也在同一空间）逐位相等；`capital`
        # 口径下回测本来也是按前复权价算的，折回来反而两边又分叉。而**末根的
        # adj_factor 恒为 1**，所以真正开仓那一刻，这里的数和实盘按实时报价算出
        # 来的手数是同一个。
        # 🔴 只有「换了方向」或「还没算过」才重算手数。同一波里每根都重算，就等于
        # 又拿当前 K 线算了一遍 —— 那正是用户 11-23 报的 bug。
        # 🔴 一律 `getattr` 取：自检里常有 `__new__` 造的精简桩（`_St`），
        # 少一个属性就 AttributeError，整条策略直接判「错误」
        prev_lots = int(getattr(st, "theo_lots", 0) or 0)
        prev_sig = int(getattr(st, "theo_lots_sig", 0) or 0)
        prev_src = str(getattr(st, "theo_lots_src", "") or "")
        if got > 0:
            # 状态机报得出「有一笔没平的开仓」⇒ 它**就是**回测口径，每根都按它写。
            # 置的同一个输入不会变（同一笔持仓算出来恒等），所以不会漂。
            # 🔴 它可以盖掉 `ib` 档：`ib` 档记的是「盘中触发那一刻 `st.lots` 是多少」，
            # 而 `st.lots` 是按**当根** ATR 重算的 —— 正是用户说不许拿来当显示值的
            # 那个数（2026-11-23：AG 理论 −1、回测 −2，其余 6 个品种都对上）。
            dir_eff = int(ib_dir or sig)
            if int(got) != prev_lots or prev_sig != dir_eff or prev_src != THEO_SIG:
                st.theo_lots = int(got)
                st.theo_lots_sig = dir_eff
                st.theo_lots_src = THEO_SIG
                # 只在**变了**的时候落一行，方便事后核「这一笔到底怎么来的」
                # （自检里的精简桩没有 `_diagw`，所以 getattr 兜一下）
                diag = getattr(self, "_diagw", None)
                if diag is not None:
                    # 🔴 带品种键（2026-12-04）：多品种策略 35 行长得一样，用户报
                    # 「重新加载后手数 6→7」时没法逐品种比「开仓根」是哪一根。
                    # 手数公式只用开仓前数据（见自检 size 那三条），所以手数变
                    # **只可能**是开仓根换了 —— 这行把那一根钉住。
                    diag("LOTS", f"{st.title()}[{st.cfg.key()}]："
                                 f"开仓手数 {prev_lots} → {int(got)}"
                                 f"（回测口径，开仓根 {df.index[j]:%m-%d %H:%M}）")
        elif prev_src != THEO_IB and sig:
            # 状态机说现在空仓：才退回「信号下一根」估一个（总比 0 手强）。
            # `ib` 档（盘中真触发过、这一根还没收盘）不许盖 —— 那是最接近实时
            # 真相的一档，收盘后状态机会自己追上并把来源降回 `sig`。
            # 🔴 `and sig`：signal 列 0 就是「没有这一波」，不能拿它去估手数
            # （`_entry_lots_at` 会按信号段起点那根硬算出一个数）。
            got = self._entry_lots_at(
                st, df, j, ref, stop_dist,
                atr_j=(j if filled else min(n, j + 1)))
            if got > 0 and (int(got) != prev_lots or prev_sig != sig
                            or prev_src != THEO_SIG):
                st.theo_lots = int(got)
                st.theo_lots_sig = int(sig)
                st.theo_lots_src = THEO_SIG

        # 同一波已经拿到策略自己的价（`order`/`ib`）⇒ 推断出的开盘价原地作废，
        # 不许覆盖。覆盖了就会出现「持仓盈亏按对手价、当日盈亏按开盘价」两套。
        dir_eff = int(ib_dir or sig)
        if (int(getattr(st, "theo_sig", 0) or 0) == dir_eff
                and self._theo_rank(st) >= _THEO_RANK[THEO_ORDER]):
            return
        # 🔴 **价格每根 bar 都重算**，不搞「方向没变就沿用上次」。
        # 那套缓存会锁死一个错值：2026-11-20 16:49 本地库被锁、`_signal_frame`
        # 退回「实时原始价 2642 根」，当时按降级帧记下的建仓价（15,740）就一直
        # 挂着 —— 等真正的库内前复权回来了也不再更新，于是持仓盈亏按 15,740、
        # 当日盈亏按昨结算 15,545，两个数永远对不上。重算一次只是往回扫几千个
        # int，新 bar 才触发一次，可以忽略。
        # 🔴 **成交价取下一根的「开盘」，不是收盘**（用户 2026-11-20 指出：
        # 「开仓价格是开盘价格+成本，收盘价格比这个低，应该有亏损，不是 0」）。
        # 信号是**收盘**才定下来的，回测里 `position(t) = signal(t-1)`，成交发生在
        # t 那根的**开盘**。以前取 close[k+1]，于是「今天开仓」的理论价等于今天的
        # 收盘价 —— 两列必然都是 0，看着像没仓。
        # 已经翻到最后一根（没有下一根）时，这笔仓**还没成交**：按这根收盘记，
        # 盈亏 0，避免拿窗口内不存在的开盘价（那是偷未来）。
        # 🔴 开仓价优先取 `ref`：K 线内那一族它是状态机算出来的**成交基准价**
        # （`max(开, 触发价)`，跳空时就是开盘价），和回测 `Trade.entry_price`
        # 的毛价口径一致；其余策略 `ref` 本来就是「下一根开盘」。
        col = "open" if filled else "close"
        px = float(ref) if (ref == ref and ref > 0) else 0.0
        if not px:
            try:
                px = float(df[col].iloc[j])
            except (KeyError, IndexError, TypeError, ValueError):
                try:
                    px = float(df["close"].iloc[j])
                except (KeyError, IndexError, TypeError, ValueError):
                    return
        # 🔴 帧是**前复权**价，`_last_px` / `_pre_px` 是**实时报价**（原始价）。
        # 换月前后 adj_factor ≠ 1，直接拿前复权价当建仓价，乘出来的盈亏是错的
        # 价格空间的差（AG 早年能差 30%）。统一折回原始价，和报价同一个口径。
        div_ok = False
        try:
            f = float(df["adj_factor"].iloc[j])
            if f > 0 and f == f:
                px /= f
                div_ok = True
        except (KeyError, IndexError, TypeError, ValueError):
            pass
        if not (px == px and px > 0):
            return
        # 加**每边成本**（滑点 + 手续费，折成价格）：开仓价 = 开盘价 ± 成本。
        # 多头买贵、空头卖贱，所以按信号方向加号。
        cost = self._side_cost_px(st, px)
        if cost > 0:
            px += sig * cost
        try:
            day = tqdata.trading_days(df.index).iloc[j]
            theo_day = pd.Timestamp(day).strftime("%Y-%m-%d")
        except Exception:                # noqa: BLE001 - 日历读不出来就退回自然日
            theo_day = pd.Timestamp(df.index[j]).strftime("%Y-%m-%d")
        st.theo_px = px
        st.theo_day = theo_day
        # 🔴 方向用**状态机**给的（`ib_dir`），不是 `signal` 列：`sbbox_ib` 那一列
        # 不是持仓状态，只做多时还会被裁一刀（2026-12-02 碳酸锂）
        st.theo_sig = int(dir_eff)
        st.theo_src = THEO_SIG
        # 价格所属合约空间：上面按 `df["adj_factor"].iloc[j]` 折回原始价时是
        # **j 那根所在交易日**的主力；没折回则是帧末交易日的主力
        try:
            rec = self._roll_table(st)
            if div_ok:
                d_j = _td_vec([df.index[j]])[0]
                st.theo_sym = _contract_on_day(rec, f"{d_j:%Y-%m-%d}")
            else:
                # 没折回原始价时，px 留在帧的价格空间里 —— 以帧自己标的锚定合约
                # 为准（`_roll_merge` 折过的帧锚在实时段末根，不是帧末那根的日期）
                space = str(getattr(df, "attrs", {}).get("roll_space", "") or "")
                if not space:
                    d_tail = _td_vec([df.index[-1]])[0]
                    space = _contract_on_day(rec, f"{d_tail:%Y-%m-%d}")
                st.theo_sym = space
        except Exception:                    # noqa: BLE001 - 没表就老口径
            st.theo_sym = ""

    # ---- 理论建仓价：由策略自己写（主口径） ----

    @staticmethod
    def _theo_rank(st: SlotState) -> int:
        """当前 `theo_px` 的可信程度，见 `SlotState.theo_src` 那张表。"""
        return _THEO_RANK.get(str(getattr(st, "theo_src", "") or ""), 0)

    def _put_theo(self, st: SlotState, px: float, sig: int, src: str,
                  day: str = "", space: str = "") -> bool:
        """把策略自己给出的建仓价写进去（`src` 见 `SlotState.theo_src`）。

        覆盖规则只有一条：**低档不许盖高档**。具体是

        - `order`（真实下单价）盖 `ib`（触发价）盖 `sig`（推断）；
        - 同档不覆盖 —— 同方向加仓会把「建仓价」刷成加仓价，持仓盈亏立刻假
          涨一截；反过来 `order` 一直在盖 `order` 也会让每次追单都把成本往上挪。
        - 方向变了（`sig` 和记着的那一波不同）**无条件覆盖**：这是新的一仓。

        `space`：`px` 所在的合约（默认当前主力）。换月后 `_slot_pnl` 靠它把
        建仓价折到新合约价空间，不能丢。

        返回是否真的写了。
        """
        px = float(px or 0)
        if not (px == px and px > 0) or not sig:
            return False
        cur_sig = int(getattr(st, "theo_sig", 0) or 0)
        rank = _THEO_RANK.get(src, 0)
        if cur_sig == sig and self._theo_rank(st) >= rank:
            return False
        st.theo_px = px
        # 🔴 兜底**不许**用 `daylimit.trading_day()`（2026-12-11 用户报原油夜盘）：
        # 它是「**此刻**的交易日」，21:00 夜盘一开就跳到次一交易日，而策略这一
        # 刻算的还是**今天日盘**那根 ⇒ `theo_day` 比 `_day_td()` 早一天对上不
        # ⇒ `_slot_pnl` 把今晚刚开的仓判成隔夜仓、浮动基准换成昨收，当日盈亏
        # 凭空多出一大截（现场 +10,500 vs 实际的 +1,080）。
        # `_asof_td()` = 策略最后一根 K 线所属交易日，正是 `_day_td()` 的口径，
        # 两边同源才能判出「这笔仓就是该交易日建的」。
        st.theo_day = day or self._asof_td(st)
        st.theo_sig = int(sig)
        st.theo_src = src
        st.theo_sym = str(space or getattr(st, "underlying", "") or "")
        return True

    def _note_order_entry(self, st: SlotState, delta: int, px: float,
                          symbol: str = "") -> None:
        """`_send()` 出口：**策略真正下出这一笔**时记下它的价格（主口径）。

        为什么用下单价而不是成交回报：成交回报要到 `_chase` 下一轮才回来，
        而且**这张页面的两个数本来就是理论值**（用户 2026-11-20「和实际账户
        交易无关」）—— 拿不到回报时（挂单没成、被拒、非交易时段）也得有个数。
        下单价是策略在这一刻自己算出来的、真正报进交易所的价，已经是这一笔
        最真实的「策略给的价格」。

        成本**不再另加**：`_price_at()` 取的是**对手价**（买 ask1 / 卖 bid1），
        滑点已经含在价差里，再叠一层 `_side_cost_px` 就是双重计算。这也和账户
        的「开仓均价」同口径，用户两个数能直接对着看。

        只在**开仓 / 反手**时写（`delta` 方向 == 目标方向）。减仓不写 —— 减仓
        的低价不是建仓价。

        🔴 **换月接力不能把连续持仓的建仓价刷成新合约开仓价**：
        老合约上的仓还持着、主力换了，`_rebalance` 会先平老合约再在新合约
        开出同方向单子。这一笔是同一笔理论的延续，不是新开仓；旧 `theo_px`
        在旧合约价空间，折到新合约空间后原样保留（`theo_sym` 更新为新合约）。
        刷掉的话持仓盈亏会从「整段连续持仓」瞬间跳成「只剩新合约这一腿」，
        和 `bt` 播种 / 回测口径分叉。
        """
        tgt = int(getattr(st, "target", 0) or 0)
        if not tgt or not delta:
            return
        if (1 if tgt > 0 else -1) != (1 if delta > 0 else -1):
            return                      # 这一笔是平仓，不是建仓
        sig = 1 if tgt > 0 else -1
        space = str(symbol or getattr(st, "underlying", "") or "")
        cur_px = float(getattr(st, "theo_px", 0.0) or 0.0)
        cur_sig = int(getattr(st, "theo_sig", 0) or 0)
        src_space = str(getattr(st, "theo_sym", "") or "")
        if sig == cur_sig and cur_px > 0 and src_space and space \
                and _contract_code(src_space) != _contract_code(space):
            f = self._roll_scale(st, src_space, space,
                                 day=self._asof_td(st) or None)
            if f > 0 and math.isfinite(f) and abs(f - 1.0) > 1e-12:
                st.theo_px = cur_px * f
                st.theo_sym = space
                return
        # 🔴 `day` 必须和 `_day_td()` 同一口径（2026-12-11 用户报原油夜盘策略）：
        # 原来不传，`_put_theo` 落到 `daylimit.trading_day()` = **此刻**的交易日。
        # 21:00 夜盘一开，此刻是「次一交易日」，而策略算的还是**今天日盘**那根
        # ⇒ `theo_day`(次日) ≠ `_day_td`(今天) ⇒ `_slot_pnl` 把这一仓判成
        # **隔夜仓**、基准换成昨收。
        #
        # 现场（截图）：SC 5m，今晚 21:0x 开仓 557.62，最新价 558.7，1 手 ×1000。
        #   持仓盈亏 = (558.7 − 557.62)×1000 = **+1,080** ✅
        #   当日盈亏 = (558.7 − 548.2)×1000 = **+10,500** ❌ 基准是昨收不是开仓价
        # 用户原话：「这个持仓是今天晚上开仓的，应该和开仓价格比较」。
        #
        # `_asof_td()` 本来就是「策略最后一根 K 线所属的交易日」，正是
        # `_day_td()` 用的那个 —— 两边取同一个值，`theo_day == td` 才判得对。
        self._put_theo(st, px, sig, THEO_ORDER,
                       day=self._asof_td(st), space=space)
        # 当日流水：开仓也落一行**内存腿**（用户 2026-11-29「实时的当日开仓
        # 平仓要记录下来」，且「不要用 json 这种持久化设计」）。金额不用它算 ——
        # 持仓浮动的基准是 `theo_px`，这里只为「这一行今天开过仓」留个据
        # （反手时 `delta` 里含平掉的旧仓，所以只记 `|target|`）。
        opened = min(abs(int(delta)), abs(tgt))
        if opened:
            # 🔴 同 `theo_day`：用策略当前那根 K 线的交易日，**不是**此刻
            # （理由见上面 `_put_theo` 那段）。否则今晚 21:00 开的仓会被记到
            # 次一交易日，`_realized_today()` 按 `_day_td()` 去取就取不到。
            day = self._asof_td(st)
            st.real_legs.append({"t": day, "kind": "open", "px": float(px or 0),
                                 "pre": 0.0, "lots": int(opened),
                                 "dir": 1 if tgt > 0 else -1})
            if len(st.real_legs) > 200:
                st.real_legs = st.real_legs[-200:]

    def _note_ib_entry(self, st: SlotState, px: float, sig: int) -> None:
        """K 线内触发：用**策略算出来的触发价**记建仓价（`ib` 档）。

        非规则策略没有触发价这一说，`_ib_on()` 已经把这条路口关掉了。紧跟着的
        `_send()` 会用真实对手价把它升成 `order` 档；这里兜的是「这一轮还没
        发出去」的窗口（没盘口、刚开盘、被门禁挡住），那时候显示触发价总比
        显示「—」或者拿下一根开盘瞎猜准。

        触发价是**纯触发位**，不含滑点，所以这里把每边成本叠上去，和回测
        `fill = max(open, entry_long) + slip` 同一个意思。
        """
        cost = self._side_cost_px(st, px)
        if cost > 0:
            px = px + sig * cost
        self._put_theo(st, px, sig, THEO_IB)

    def _side_cost_px(self, st: SlotState, px: float) -> float:
        """**每手每一边**的成本，折成价格（元/吨、元/点）。

        为什么显示上也要算成本：用户 2026-11-20 的口径是「开仓价 = 开盘价 + 成本」。
        不算的话，理论开仓价正好等于开盘价，一跳的滑点就白送了，读起来像「白捡
        一个开盘价」。口径和回测**同一个成本模型**（`costs.apply` 那一套：手续费
        按手或按成交额 + 跳数滑点，或 bp 滑点），所以两边的「理论盈亏」能对得上。

        取不到品种信息 / 成本档位就返回 0：显示上少算一点，不该因为读不到表就
        把整列变成「—」。
        """
        try:
            from ttrade import costs as _costs

            p = _costs.profile(getattr(st.cfg, "cost_profile", "") or None)
            si = symbols_info.info(st.cfg.symbol, st.cfg.exchange)
            fee_mult = float(p.get("fee_mult") or 0.0)
            # 滑点（价格单位）
            if str(p.get("mode") or "tick") == "bp":
                slip = px * float(p.get("slip_bp") or 0.0) / 1e4
            else:
                tick = float(si.get("tick") or 0.0)
                slip = tick * float(p.get("slip_ticks") or 0.0)
                if tick <= 0:                    # 没有 tick 时和回测一样退回 bp
                    slip = px * 0.0002
            # 手续费（价格单位）
            fee_val = float(si.get("fee_value") or 0.0) * fee_mult
            if str(si.get("fee_mode")) == "lot":
                mult = float(si.get("mult") or 0.0) or self._volume_multiple(st)
                fee = fee_val / mult if mult > 0 else 0.0
            else:
                fee = fee_val * px
            out = slip + fee
            return out if (out == out and out > 0) else 0.0
        except Exception:                        # noqa: BLE001 - 只影响显示
            return 0.0

    def _latch_theo_lots(self, st: SlotState) -> None:
        """没有信号序列可倒推时（机器学习那一族）：方向一变就把这一刻的手数锁存。

        与 `_note_theo_entry` 的分工：那边能从信号波段的起点倒推出「开仓那一根」，
        更准；这里只知道「方向是在这会儿变的」，于是把当下这根的手数当成开仓
        手数。共同点是**锁存** —— 同一波持有期间绝不重算，否则 ATR 一漂，
        「理论」列就跟着漂（用户 2026-11-23 报的就是这个）。
        """
        sig = int(getattr(st, "signal", 0) or 0)
        sig = 1 if sig > 0 else (-1 if sig < 0 else 0)
        if not sig:
            st.theo_lots, st.theo_lots_sig, st.theo_lots_src = 0, 0, ""
            return
        if (sig != int(getattr(st, "theo_lots_sig", 0) or 0)
                or int(getattr(st, "theo_lots", 0) or 0) <= 0):
            st.theo_lots = max(1, int(st.lots or 1))
            st.theo_lots_sig = int(sig)
            st.theo_lots_src = THEO_SIG

    def _sync_theo_entry(self, st: SlotState, px: float = 0.0) -> None:
        """兜底：`_signal` 没记过理论建仓价时，用当前价补一个（`sig` 档）。

        `_note_theo_entry` 从**信号序列**倒推建仓点，规则 / 因子两条路都有；
        只有机器学习那条（信号是模型给的）没有序列可倒推，只能在「目标刚变
        方向」的那一刻按当时的价格记一笔。方向没变就不动，否则每 tick 都会
        把建仓价刷成最新价，两列永远显示 0。

        ML 的真实下单价由 `_send()` 记（`order` 档，比这里的标记价可信），
        这里只是「委托还没发出去」那一下的占位。
        """
        tgt = int(getattr(st, "target", 0) or 0)
        sig = 1 if tgt > 0 else (-1 if tgt < 0 else 0)
        if not sig:
            st.theo_px, st.theo_day, st.theo_sig, st.theo_src = 0.0, "", 0, ""
            return
        got = float(px or 0) or self._last_px(st.underlying)
        if not (got == got and got > 0):
            return
        self._put_theo(st, got, sig, THEO_SIG)

    def _theo_lots_qty(self, st: SlotState) -> int:
        """**方向 × 开仓手数**（锁存值）。K 线内那族的理论仓、普通策略的 target
        都从这里来。

        `theo_lots` 为 0（历史不够 / 还没算过）时退回 `lots` 兜一下 —— 退回的那个
        会随 ATR 漂，但总比显示 0 手强，而且只在启动第一根之前出现。
        """
        sig = int(getattr(st, "signal", 0) or 0)
        sig = 1 if sig > 0 else (-1 if sig < 0 else 0)
        if not sig:
            return 0
        n = int(getattr(st, "theo_lots", 0) or 0) or int(st.lots or 0)
        return sig * n

    def _theo_qty(self, st: SlotState) -> int:
        """策略的**理论持仓**：就是 `target`（2026-11-28 用户定稿）。

        用户原话：「只用 target 来做为理论持仓」—— 界面的「理论」列、两个盈亏
        列、一键对齐、监控器全部读这一个数，不再有第二份 held 跟它比。

        两类策略怎么得到这个数：

        - 普通策略：`_refresh_signal()` 每根 bar 把 `target` 写成
          `_theo_lots_qty()`（= 方向 × **开仓那一根**定的手数，不随当前 ATR 漂）；
        - **K 线内那一族**（`sbbox_ib` / `strat_im_orb`）：状态机自己改 ——
          盘中触发入场写 ±手数，反向突破 / 止损写 0；加载首轮由
          `_seed_theo()` 按回测末态（`signal × theo_lots`）补上，所以冷启动
          也看得见「该持 -8 手」，不必等触发价。

        🔴 与账户、成交回报、一键对齐一律无关（用户 2026-11-20 / 11-28 三次
        强调）：这三个事件都不许改 target，也就改不动理论仓。
        """
        return int(getattr(st, "target", 0) or 0)

    def _seed_theo(self, st: SlotState) -> int:
        """加载首轮：把理论仓摆成**回测末态**，并让发单基线跟它相等（H 方案）。

        为什么要补 K 线内那一族：普通策略的 `target` 本来就由信号算出（回测是
        同一个数）；K 线内那族加载时还没走到触发价，`target` 恒 0，不回填的话
        界面会说「策略空仓」、一键对齐也看不见这些腿（2026-11-23 用户报的
        「34 个品种理论持仓全是 0、回测里 29 个品种有仓」）。

        K 线内那族的回填值走 `_theo_lots_qty()`（方向 × 手数），而方向由
        `_ib_signal()` 从**状态机**取 —— 不是 `signal` 列（那一列对 `sbbox_ib`
        不是持仓状态，只做多时还会被裁一刀）。

        🔴 **一次性**：进来先把 `based` 立起来。否则盘中出了离场信号、`target`
        被状态机改成 0 之后，下一拍"补种"又会把它补回老仓 —— 平仓单永远发不出去
        （没接账户时 `_rebalance` 不走，这个坑必现）。

        只写内存：不读账户、不发单、不写盘；`based_target = target` 保证加载
        这一刻 `delta = 0`，一手不发。

        🔴 **只在「真的算过一轮」之后才落定**（`st.sig_ok`，见上面的注释）：
        加载首轮行情还没到位时 `target` 是初始 0，「拿它当空仓基线」会让第一根
        真数据算出来的 −1 变成一笔新开仓。没算出来就**不落定**，等下一轮 ——
        `based` 保持 False，`_rebalance` 那一轮本来也不许发单。
        """
        if st.based:
            return int(st.target or 0)
        # 🔴 这一轮**还没真算出信号**时不许落定基线（2026-11-29）：
        # `target` 那时还是 dataclass 的初始值 0，它不是「策略认为该空仓」，
        # 是「还不知道」。拿它当基线 ⇒ 等帧恢复、算出 −1 时 `delta = −1 − 0`
        # 会**再发一笔同向开仓**。周日的现场就是这样：NR 30m / 2h 的帧被判
        # 「库没补上」整帧降级、target 一次没写，基线被落成 0，而账户里周五
        # 那 1 手空单还在 —— 界面「理论 +0」，周一开盘却会各自再卖一手。
        # 判据只能是「真的算过一轮」（`sig_ok`）：用「target 非 0」会把真正
        # 空仓的策略挡在门外，`based` 永远立不起来。
        if not bool(getattr(st, "sig_ok", False)):
            return int(st.target or 0)
        if self._ib_on(st) and not int(st.target or 0):
            n = int(self._theo_lots_qty(st) or 0)
            if not n:
                # 🔴 兜一层：`_theo_lots_qty()` 用的是 `st.signal`，只要那一刻它是 0
                # 就直接回 0 —— 而 `based` 一旦立起来就**再也不补种**，于是「理论」
                # 整场停在 +0（2026-12-02 碳酸锂：LOTS 日志明明算出「09:00 开多 5 手」，
                # 组合页却一直是 +0）。手数/方向其实都有，只是取值的入口被 signal 卡了。
                te = self._ib_signal(st)
                lots = int(getattr(st, "theo_lots", 0) or 0)
                if te and lots > 0:
                    n = te * lots
            if n:
                st.target = n
            diag = getattr(self, "_diagw", None)
            if diag is not None:
                # 一行把「播种怎么算的」钉在日志里：这类「理论恒 0」光看界面没法定责。
                #
                # 🔴 必须带**品种**（2026-12-04）：原来只打策略名，多品种策略的
                # 35 行完全一样，用户报「重新加载后理论仓会变」时根本没法逐品种
                # 比对 —— 只能看到条数在变。`tail` 是**喂进去那帧的最后一根**，
                # 它是「差一根」类变化的直接证据（帧尾不同 ⇒ 状态机末态不同）。
                diag("SEED", f"{st.title()}[{st.cfg.key()}]："
                             f"target={int(st.target or 0)} "
                             f"signal={int(getattr(st, 'signal', 0) or 0)} "
                             f"theo_lots={int(getattr(st, 'theo_lots', 0) or 0)} "
                             f"theo_sig={int(getattr(st, 'theo_sig', 0) or 0)} "
                             f"lots={int(st.lots or 0)} "
                             f"tail={getattr(st, 'last_bar', None)} "
                             f"frame_ok={bool(getattr(st, 'frame_ok', True))}")
        st.based_target = int(st.target or 0)
        st.based = True
        # ---- 首算耗时打点 ----
        # 一行说完「这个品种从建槽到算出第一份信号花了多久」，以及钱花在哪：
        # 帧长度（读库/复权的规模）、信号、手数、帧是否降级。用户看到的是
        # 「每 5~10 秒多一个品种」，靠这几行才能定位是读库慢还是因子慢。
        try:
            if not getattr(st, "_warm_logged", False):
                st._warm_logged = True
                _t0 = float(getattr(st, "_warm_t0", 0.0) or 0.0)
                _cost = (time.monotonic() - _t0) if _t0 > 0 else 0.0
                _diag = getattr(self, "_diagw", None)
                _slots = list(getattr(self, "_slots", {}).values())
                _done = [x for x in _slots if getattr(x, "based", False)]
                if _diag is not None:
                    _diag("WARM",
                          f"{st.title()}：首算 {_cost:.1f}s"
                          f"（{len(_done)}/{len(_slots)}，"
                          f"signal={int(getattr(st, 'signal', 0) or 0)} "
                          f"target={int(st.target or 0)} "
                          f"lots={int(getattr(st, 'lots', 0) or 0)} "
                          f"frame_ok={bool(getattr(st, 'frame_ok', True))}）")
                if _slots and len(_done) == len(_slots) and _diag is not None:
                    _tt0 = min((float(getattr(x, "_warm_t0", 0.0) or 0.0)
                                for x in _slots), default=0.0)
                    _total = (time.monotonic() - _tt0) if _tt0 > 0 else 0.0
                    _diag("WARM",
                          f"启动预热完成 {len(_done)}/{len(_slots)} 个品种，"
                          f"合计 {_total:.1f}s")
        except Exception:                            # noqa: BLE001
            pass
        return int(st.target or 0)

    def _ib_signal(self, st: SlotState) -> int:
        """K 线内那族的「当前持仓方向」—— 以**状态机**为准，不信 `signal` 列。

        🔴 2026-12-02 碳酸锂 `sbbox多品种波段1h 基本面多`（只做多 / 4 品种）：
        状态机（`ib_open_trade`）说「12-02 09:00 开多 1 手」，回测里那笔还开着、
        账户也真买到 2 手，可 `signal` 列末根是 **−1**，只做多再 `max(0, ·)` 裁成
        0 ⇒ `_theo_lots_qty()` = 0 ⇒ 冷启动 `_seed_theo` 种成 0 ⇒ 组合页「理论 +0」、
        一单不发、对齐一直报不一致，看着像「早上那笔开仓凭空没了」。

        为什么 `signal` 列不能用来判方向：`sbbox_ib` 的 `signal` 只是「给信号图看的
        持仓状态」，和回测真正开仓能差六周（见 `ib_open_trade` 的 docstring 表格）。
        方向由 `_note_theo_entry()` 从 `ib_open_trade()` 写进 `theo_sig`（带符号）。

        状态机没给出（`theo_lots`/`theo_sig` 为 0，比如首轮还没算）才退回原值。
        """
        lots = int(getattr(st, "theo_lots", 0) or 0)
        sig = int(getattr(st, "theo_sig", 0) or 0)
        if lots <= 0 or not sig:
            return int(getattr(st, "signal", 0) or 0)
        # 🔴 判「能不能做空」用全平台唯一那个判据（`resolve_allow_short`），
        # 别自己写 `note == "short"`：`note` 只有 long / short / 其他(按市场默认)
        # 三态，写成 `note != "short"` 会把「期货默认能做空」的这些策略也砍成
        # 只做多（2026-11-16 那次 930 条策略全变多头的老坑）。
        try:
            allow_short = bool(replay.resolve_allow_short(st.cfg))
        except Exception:                    # noqa: BLE001 - 精简桩没有完整 cfg
            allow_short = str(getattr(st.cfg, "note", "") or "") == "short"
        if not allow_short:
            return max(0, sig)
        if getattr(st.cfg, "short_only", False):
            return min(0, sig)
        return sig

    def _has_bars(self, st: SlotState) -> bool:
        """这条策略手上到底有没有一根 K 线。

        `_asof_td()` 在「没有 K 线」时退回 `daylimit.trading_day()`（= 此刻属于
        哪个交易日），那是给 `day_td` 兜底用的。可 `market_day()` 拿「最晚的
        asof」当**市场交易日** —— 21:00 之后 `trading_day()` 给的是**次日**，
        于是刚加进来、还没订阅到行情的策略会把整页推到次日，把别人的当日盈亏
        全归零。所以给 `market_day()` 的那一份必须用「真有没有 bar」来判。
        """
        try:
            kl = self._klines.get(self._skey(st.cfg))
        except Exception:                  # noqa: BLE001 - 桩对象没有 _klines
            return False
        try:
            return kl is not None and len(kl) > 0
        except TypeError:
            return False

    def _asof_td(self, st: SlotState) -> str:
        """策略**最后一根 K 线**所属的交易日 —— 也就是「当日盈亏」的那个「当日」。

        🔴 不能用 `daylimit.trading_day()`（= 此刻的交易日）。2026-11-29 用户报：
        「IC、IM 这些短线策略都是周五开仓、还没平仓，持仓盈亏和当日盈亏应该一样，
        现在当日盈亏多了些 …… 当日应该是算策略的最后一根 K 线的交易日？」

        根因就是拿「现在」当当日：IC / IM **没有夜盘**，周日（或任何一种休市状态）
        打开界面时 `trading_day()` 给的是**下周一**，而策略最后一根 K 线是
        周五 15:00 ⇒ 周五建的仓被判成「隔夜仓」，浮动基准从建仓价换成昨收，
        当日盈亏立刻比持仓盈亏多出一截。工作日 20:00 之后（夜盘还没开）同理 ——
        它会把「今天」算成明天。

        bar 的交易日口径和 `daylimit.trading_day()` 完全一致（夜盘 20:00 后归
        下一个工作日、周末顺延），所以这里只换「取哪一刻」，不另立一套规则。
        """
        key = self._skey(st.cfg)
        kl = self._klines.get(key)
        if kl is None or not len(kl):
            return daylimit.trading_day()
        try:
            ns = int(kl["datetime"].iloc[-1])
        except (KeyError, IndexError, TypeError, ValueError):
            return daylimit.trading_day()
        cache = getattr(self, "_asof_cache", None)
        if cache is None:
            cache = self._asof_cache = {}
        ck = (key, ns)
        hit = cache.get(ck)
        if hit is not None:
            return hit
        try:
            from ttrade.tqfetch import local_time
            td = daylimit.trading_day(local_time([ns])[0])
        except Exception:                  # noqa: BLE001 - 换算不了就退回此刻
            td = daylimit.trading_day()
        if len(cache) > 500:
            cache.clear()
        cache[ck] = td
        return td

    def _slot_pnl(self, st: SlotState) -> tuple[float, float, float, str]:
        """这条策略的「品种价格 / 当日盈亏 / 持仓盈亏」——**全是理论值**。

        🔴 口径（2026-11-20 用户两次明确）：
        「持仓盈亏和当日盈亏都是策略理论上的，和实际账户交易无关」
        「不需要和实际交易和台账的情况拿来算」

        持仓盈亏只读三样东西：理论仓位（`_theo_qty` = `target`，2026-11-28
        定稿）、理论建仓价 `theo_px`（**策略自己写下来的**，见
        `SlotState.theo_src`）、当前行情价。均价 `cost` 和账户持仓一律不参与
        —— 以前拿成交/账户算，于是「实际成交和理论不一致」时这两列会跟着
        手工单走，看起来像策略赚了钱。

        🔴 **当日盈亏例外**（2026-11-26 用户明确）：当日盈亏 = 理论仓的当日浮动
        **＋ 这条策略本交易日已落袋的平仓盈亏**（`real_day`，只由本策略自己的
        减仓/反手记账，不读账户、不读别的策略和手工单）。当天平过仓、现在
        空仓时也要把那一半留着 —— 原油策略当天全平后这一格以前被写成 0。
        🔴 2026-11-27 改口径：已落袋那一半按 **(平仓价 − 昨收)** 记，不再是
        (平仓价 − 开仓价)；浮动那一半隔夜也是昨收，两半基准统一为昨天收盘。

        🔴 `theo_px` 的主口径是**策略的下单价 / K 线内触发价**，不是显示层自己
        按「下一根开盘 + 成本」推出来的（用户 2026-11-20：「理论开仓价格，应该
        是从实盘策略中直接获取，不然如果 k 线中开仓，又算不对了」）。推断只在
        策略还没发出过委托时兜底。

        - **品种价格** = 当前主力合约最新价（没仓也显示）。
        - **持仓盈亏** = (最新价 − 理论建仓价) × 理论手数 × 乘数。
        - **当日盈亏** = (最新价 − **当日基准**) × 理论手数 × 乘数
          **＋ 本策略本交易日已落袋的平仓盈亏**（`real_day`：`(平仓价 − 昨收) ×
          手数 × 乘数 × 方向`，来源见 `_realized_today`：当日流水优先、拼接帧
          回测兜底）。

        🔴 **「当个交易日」= `_day_td`**：策略最后一根 K 线所属的交易日，与最近
        一笔平仓成交日，取较晚的那个。不是此刻的交易日，更不是自然日（用户
        2026-11-29）。两档基准：
        · 理论仓是**该交易日**建的 ⇒ 基准 = 理论建仓价（当日盈亏 ≡ 持仓盈亏）；
        · 隔夜仓 ⇒ 昨收（当日盈亏只算这一天，见 11-27 口径）。
        IC / IM 这类没有夜盘的短线策略就是被「此刻」坑的：周日打开界面时
        `trading_day()` 是下周一，周五建的仓被判成隔夜仓，基准从建仓价换成昨收，
        当日盈亏立刻比持仓盈亏多一截 —— 用户原话「持仓盈亏和当日盈亏应该一样的，
        现在当日盈亏多了些 …… 当日应该是算策略的最后一根 K 线的交易日」。
        反过来只认「最后一根 K 线」也不行：夜盘平掉的仓属于下一个交易日，而这里
        「最后一根」读的是策略**算到**的那一根 —— 21:00 发单那一刻策略还没算到
        新的那根，仍是昨天最后一根 ⇒ 整笔记到昨天，今天这格变回 0。白糖
        2026-11-27 21:00 那一笔就是这么漏的（`_day_td` 会把「当日」抬到平仓
        成交那天）。

        🔴 注意「日线帧里有没有正在走的那根」和这件事**无关**：有夜盘数据时，
        21:00 一开，次日那根日线就在帧里了（只是 `_refresh_signal` 算信号时会
        把「还在走」的末根 `iloc[:-1]` 切掉）。当日已落袋的**底数**读的是没切的
        那份帧（`_signal_frame`），所以它看得见这一笔。

        🔴 两档的分界就是「这笔仓是不是**该交易日**建的」：
        · 是该交易日建的 ⇒ 基准 = 建仓价 ⇒ `当日盈亏 ≡ 持仓盈亏`（同一个式子）。
          日内策略（IC / IM 那种当天进当天出的）永远落在这一档，用户 11-29
          的原话就是「持仓盈亏和当日盈亏应该一样的」。
        · 隔夜仓 ⇒ 基准 = 昨收，当日盈亏只算「这一天」的变动。

        🔴 **截面腿同样走这两档**（2026-12-01 用户：「截面策略的当日盈亏和持仓
        盈亏，也要按照其余策略的当日盈亏和持仓盈亏计算方式来显示」）。它的
        `theo_px / theo_day` 由冷启动播种成**回测最后一笔仍持仓那一笔的真实
        建仓价 / 建仓日**（见 `CrossLive.bt_targets` 与
        `cross_live.backtest_terminal_positions`），不是「冷启动那一刻的现价 +
        今天」。以前是后者，于是 `theo_day == 当日` 恒成立，两个数字永远一模一样。
        """
        price = self._last_px(st.underlying)
        qty = self._theo_qty(st)
        real = self._realized_today(st)
        if not qty:
            # 理论空仓：持仓盈亏是 0；**当日盈亏仍要留着当天已平仓那一半**
            # （用户 11-26：原油策略当天全平，这一格不能变回 0）。
            return price, real, 0.0, ""
        mult = self._volume_multiple(st)
        if mult <= 0:
            return price, float("nan"), float("nan"), "乘数没维护，算不出盈亏"
        px = price if price > 0 else 0.0
        if px <= 0:
            return price, float("nan"), float("nan"), "没有行情价，算不出盈亏"
        entry = float(getattr(st, "theo_px", 0.0) or 0)
        # 方向对不上 = 手上那个价是**上一波**的（刚翻向、这一笔还没发出去）。
        # 拿它算会把上一波的建仓价按在新方向上，盈亏符号直接反掉
        if int(getattr(st, "theo_sig", 0) or 0) != (1 if qty > 0 else -1):
            entry = 0.0
        if entry <= 0:
            return (price, float("nan"), float("nan"),
                    "策略还没给出建仓价（这一笔的委托还没发出去）")
        # 🔴 换月：建仓价在**旧合约价空间**里时，先按切换表 ratio 折到当前
        # 主力合约再和 `px` 相减（`theo_sym` 老状态为空则不折）。不折的话
        # 换月价差整段被当成持仓浮亏（JM 2026-12-16 48 手 × 60：−23.6 万）。
        entry = self._theo_price_now(st)
        pos = (px - entry) * qty * mult
        # 🔴 「当日」= `_day_td`：策略最后一根 K 线所属的交易日，与最近一笔
        # **平仓真的成交**的交易日，取较晚的那个。不是此刻：
        #   · 该交易日建的仓 ⇒ 基准就是建仓价，于是当日盈亏 ≡ 持仓盈亏
        #     （用户 2026-11-29：「周五开仓、还没平仓，两个数应该一样」）；
        #   · 隔夜仓 ⇒ 昨收（当日盈亏只算这一天）。
        # 用「此刻的交易日」判这两档就是 IC / IM 那条 bug：周日打开界面时
        # `trading_day()` 是下周一，周五建的仓被当成隔夜仓，基准换成昨收，
        # 当日盈亏立刻比持仓盈亏多出一截。
        # 反过来只认「最后一根 K 线」也会错：夜盘平的仓属于下一个交易日，而
        # 21:00 发单那一刻策略还没算到新的那根（白糖 2026-11-27 21:00 那一笔）。
        td = self._day_td(st)
        theo_day = str(getattr(st, "theo_day", "") or "")
        note = ""
        if theo_day and theo_day == td:
            pre = entry
        else:
            # 隔夜仓 ⇒ **昨收**（昨日日盘那根的 close），与 `_note_order_close`
            # 完全同一条链：实时序列 → 本地库 → 昨结算兜底 → 建仓价。
            # 🔴 顺序不能改：`_pre_px()` 的 `pre_close` 是昨结算，不是昨收 ——
            # 2026-12-02 NR 30m/2h 就是把它排第一，当日盈亏比持仓多出 353 元。
            pre, base_note = self._day_base(st, td)
            if pre <= 0:
                # 三条路全废（刚加载、主连还没推来、库也没有）：退回建仓价兜底，
                # 绝不因此把这一格写成 0（11-26 那三条「平仓盈亏为 0」的坑）
                pre = entry
                note = "实时序列/库都拿不到昨收，当日盈亏暂按建仓价算"
            elif not theo_day:
                note = "理论建仓日未知，当日盈亏按昨收算"
            if base_note:
                note = f"{note}；{base_note}" if note else base_note
        day = (px - pre) * qty * mult + real
        return price, day, pos, note

    def _note_order_close(self, st: SlotState, delta: int, px: float,
                          symbol: str = "") -> None:
        """`_send()` 出口的**平仓那一半**：用**发单价**落一笔当日已落袋。

        为什么只有这里可信：平仓价是策略在这一刻真正报进交易所的价（对手价），
        和 `theo_px` 的 `order` 档完全对称。目标变的那一刻还没有价 —— 收盘、
        午休、夜盘前都可能差十几分钟甚至一整个跳空（2026-11-27 的白糖：目标
        20:42 翻平、21:00 成交在 5221，中间 4 个点 = 280 元）。

        **结算日 = 发单时刻的交易日**（`daylimit.trading_day()`，夜盘 21:00 归
        次日）—— 不是「信号那根 K 线的交易日」。所以夜盘平的仓落在下周一，
        `_day_td` 会把这一行的「当日」也抬到那天。

        平掉了多少手（只要两个数：`target` 和 `based_target`）：

        - 同方向减仓 ⇒ `|旧仓| − |目标|`；
        - 反手 / 全平 ⇒ `|旧仓|`；
        - 不会超过这一笔真正发出去的手数（`|delta|`）。

        🔴 `旧仓` = `based_target`（**已经按哪个 target 发过单**）。调用点就在
        `_send` 里，那一刻它还没前移（前移是 `_rebalance` 在 `_send` 返回之后做
        的），正好就是这一笔要平掉的那一仓。所以「目标 20:42 归零、21:00 才发单」
        这种跨好几个 tick 的情形**不需要任何中间状态**：20:42 那一刻只是 target
        变了、没发单，就什么都别记（`_slot_pnl` 也不许动这个数）。
        """
        tgt = int(getattr(st, "target", 0) or 0)
        prev = int(getattr(st, "based_target", 0) or 0)
        if not delta or not prev:
            return
        if tgt and (prev > 0) == (tgt > 0):
            closed = abs(prev) - abs(tgt)        # 同方向减仓
        else:
            closed = abs(prev)                   # 反手 / 全平
        closed = min(int(closed), abs(int(delta)))
        if closed <= 0:
            return
        mult = self._volume_multiple(st)
        if mult <= 0:
            return
        px = float(px or 0)
        if not (px == px and px > 0):
            return
        # 昨收在**这一刻**定下来（事后结算价一改，这笔数就漂了）。
        # 四级退路，一律**原始价**口径（和发单价 `px` 同源）：
        #   实时序列「今天那根之前」最后一根**日盘** → 本地库（`adjust="none"`）
        #   → 昨结算兜底 → 理论建仓价。
        # 🔴 `pre_close` 是**昨结算**不是昨收，只能垫底（`_day_base()`）；
        # 最后那级是「整段持仓盈亏」不是当日盈亏，只在前面全废时才用，
        # 而且必须留日志（白糖 2026-11-29 的 −2030 就是无提示地退到了它）。
        day = daylimit.trading_day()
        # 基准折到**发单合约**（`symbol`，缺省当前主力）的价格空间：换月日昨收
        # 还是老合约的价，直接和发单价相减会把换月价差当成已落袋盈亏
        pre, base_note = self._day_base(st, day, symbol)
        if base_note:
            self._log(f"{st.title()}：{base_note}")
        if pre <= 0:
            pre = self._theo_price_now(st) or float(getattr(st, "theo_px", 0) or 0)
            self._log(f"{st.title()}：实时序列、本地库都拿不到昨收，"
                      f"这一笔已落袋暂用理论建仓价 {pre:.2f} 当基准 —— "
                      "那不是当日盈亏口径，去「数据管理」补一下该品种历史")
        # 记一条**内存腿**（用户 2026-11-29：流水只记在内存里，不落盘）。
        if st.real_day_of != day:
            # 换交易日：上一天那份底数和腿一起作废
            st.real_day_of = day
            st.real_base = 0.0
            st.real_base_td = ""
            st.real_legs = []
        elif (str(getattr(st, "real_base_td", "") or "") >= day) and st.real_base:
            # 🔴 同一天，而底数是照「数据已经长到这一天」的那份算出来的 ⇒ 回测早就
            # 按当天那根 bar 的**开盘价**把这一笔结掉了，底数里那一笔**就是它**。
            # 底数原样留着再记一条腿，同一笔就成两份 —— 白糖 2026-11-27 的
            # `(5221−5217)×7×10 = 280` 会显示成 560。
            # 所以：作废底数，改由内存腿记。本进程发的每一笔都进腿，重启之前
            # 那些仍由底数给（那种情形下 `real_day_of` 还是上一天，走上面那一支）。
            st.real_base = 0.0
            st.real_base_td = ""
        st.real_legs.append({"t": day, "kind": "close", "px": px, "pre": pre,
                             "lots": int(closed),
                             "dir": 1 if prev > 0 else -1})
        # 🔴 **内存腿一律用昨收**，不加「当日开仓就用开仓价」那一档
        # （2026-12-11 自检钉住的）：这条腿是在 `_send()` 出口按**发单价**记的，
        # 而那一刻 `theo_px` 可能已经被新 target 覆盖、也可能刚被清零 ——
        # 拿它当基准会把这一笔算成另一个仓的盈亏。当日开仓那档只在
        # `_today_realized_from_backtest` 里做，那里有回测记录的真实 `entry_date`。
        if len(st.real_legs) > 200:          # 内存上限，日内高频策略也不会到
            st.real_legs = st.real_legs[-200:]
        # 按「底数 + 内存腿」重算一次（不在这里做加法：唯一真源只有这两份）
        st.day_extra = day
        st.real_day = float(getattr(st, "real_base", 0.0) or 0.0) \
            + self._legs_realized(st, day, mult)
        self._log(
            f"{st.title()}：当日已落袋 {st.real_day:+.2f}"
            f"（平 {closed} 手 @ {px:.2f}，昨收 "
            f"{pre:.2f}，交易日 {day}）")

    def _today_realized_from_backtest(self, st: SlotState,
                                     today: str = "") -> tuple:
        """从 f(data) 的**回测交易记录**算今天已落袋 —— 加载 / 换日时的**底数**。

        用户 2026-11-28：「当日盈亏 real_day 也不需要持久化，从策略的回测记录里
        头完全可以算出当日的盈亏。」2026-11-29 定做法：「只用管理论的，不用管
        实际的成交情况」「每次重启加载都会读取到正确的理论流水」—— 所以每次
        加载（以及每换一个交易日）都跑**一次**这个函数当底数，本进程新发的
        平仓另外记在内存腿里（`_note_order_close`），两者相加。

        仍然是**和回测同一份 f(data)**（历史 + 补历史 + 实时拼起来那份）跑一遍
        回放，只取 `exit_date` 落在 `today` 的那几笔，按用户口径
        `(平仓价 − 昨收) × 手数 × 乘数 × 方向` 求和。

        🔴 「今天」由调用方给（`_day_td`：帧末交易日与最近一笔平仓成交日取
        较晚），**不在这里另取一份** —— 以前这里用 `_asof_td`（帧末交易日）
        单独判，于是「夜盘 21:00 已发单、策略还停在昨天那根」时，回测里那笔的
        `exit_date` 属于新的交易日，被这一行筛掉 → 恒 0（2026-11-29 白糖）。
        同一个页面里两个「当日」各算一次，就是这类账永远对不上的根源。

        截面腿 / 机器学习没有可直接复用的单品种回测交易记录：这里返回 0（那是
        「本来就没有」，不是失败），它们靠当日流水（`_note_order_close` 记的）拿
        已落袋 —— 比原来「跨日恒 0」还准一点。

        🔴 **算不出来时才返回 `None`，不是遇事就 0**。实盘能用的数据是**三块**
        （用户 2026-11-29）：「本地数据库的历史行情 + 天勤补历史行情 + 实时」。
        按「谁最全用谁」退：

        | 情况 | 拿什么算 | 返回 |
        |---|---|---|
        | 实时帧正常（订阅上了） | 本地库 + 天勤补的 + 实时，三块拼起来那份 | `(数, 帧末交易日)` |
        | 没订阅上 / 帧降级 | **天勤补进库的那段历史**（`load_main`） | `(数, 库尾交易日)` |
        | 库也读不出来 | —— | `(None, "")`，下一轮重试 |

        🔴 第二行**不是「只配当参考值」**。用户 2026-11-29 原话：「天勤能补历史也
        可以补充到最新状态，所以天勤能补历史，数据就已经比较完整了，应该算。」
        天勤的 `get_kline_serial` 一路给到**当下正在走的那根**（日线几十年、1h 约
        五年、5m 约半年），补进库之后 `load_main` 的库尾就是今天 —— 这种底数跟
        实时帧那份**等价**，直接采用、该缓存就缓存。

        真正要小心的是「库尾还停在上一交易日」那种（后台补数还没跑完 / 网络不通）：
        这时「今天平的那笔」在回测记录里根本不存在，算出来是个**缺料的 0**。所以
        判据不用「有没有实时帧」，而是**这份 df 到底长到了哪天** —— 见返回的第二个
        值 `seen_td`：`seen_td >= today` 才允许缓存，否则 `_realized_today` 会
        弃用它并在 `BASE_RECHECK` 之后重算，同时 `_wake_hist_topup` 会去催天勤补。
        """
        if self._is_ml(st.cfg) or self._child_of.get(st.cfg.sid) in self._cross:
            return 0.0, ""
        try:
            kl = self._klines.get(self._skey(st.cfg))
            df = None
            if kl is not None and len(kl):
                df = self._signal_frame_cached(st, kl)
            if df is None or df.empty:
                # 没订阅上 / 帧降级（库有断口、帧尾落后）⇒ 退到**库里的历史**
                # （＝天勤补历史补进来的那份，见 `_top_up` / `SupplementThread`）
                df = tqdata.load_main(st.cfg.symbol, st.cfg.exchange,
                                      st.cfg.period, adjust="qfq")
            if df is None or df.empty:
                return None, ""
            today = today or self._day_td(st)
            try:
                seen = str(daylimit.trading_day(df.index[-1]))
            except Exception:  # noqa: BLE001 - 索引不是时间就当没覆盖
                seen = ""
            self._wake_hist_topup(st, df, today)
            mode = getattr(st.cfg, "factor_mode", "") or ""
            if st.cfg.family == "factor" or mode:
                df = self._with_aux(st, df)
                extra = self._period_extra(
                    st, replay.factor_config(st.cfg.factor_cfg or {}))
            else:
                extra = None
            rp = replay.run(st.cfg, df, extra=extra, with_bh=False)
            trades = (getattr(getattr(rp, "res", None), "trades", None)
                      or [])
        except Exception:  # noqa: BLE001 - 真的取不到数才放弃，绝不写 0 进缓存
            return None, ""

        mult = self._volume_multiple(st)
        # 🔴 基准只能是**昨收**（昨日日盘那根 close），统一走 `_day_base()`：
        # 实时序列 → 本地库 → 昨结算兜底。**绝不退到开仓价** —— 那算的是整段
        # 持仓盈亏，不是当日盈亏（白糖 2026-11-29：平 5221 / 开 5250 → −2030）。
        # 🔴 `pre_close` 是昨结算不是昨收，只能垫底（2026-12-02 NR 那两条腿）。
        # 🔴 也**不能**用手上这份 `df`（策略周期）的最后一根：4h 的末根是夜盘
        # 22:00 那根，夜盘属于下一个交易日，它的 close 不是昨收（甲醇 2026-11-29
        # 就是这么把 −2250 算成 +150 的）。
        # 回测价（`exit_price`/`entry_price`）是这份帧的前复权价 ⇒ 在帧末交易日的
        # 主力合约价空间里；昨收基准也要折到同一个空间再相减
        try:
            rec = self._roll_table(st)
            d_last = _td_vec([df.index[-1]])[0]
            space = _contract_on_day(rec, f"{d_last:%Y-%m-%d}")
        except Exception:        # noqa: BLE001
            space = ""
        pre, _ = self._day_base(st, today, space)
        out = 0.0
        for t in trades:
            if getattr(t, "open_position", False):
                continue
            when = getattr(t, "exit_date", None)
            if when is None or daylimit.trading_day(when) != today:
                continue
            px = float(getattr(t, "exit_price", 0) or 0)
            # 🔴 基准要分两档（2026-12-11 用户：「策略的当日盈亏，好像又把当日
            # 平仓的盈亏给漏掉了」）。原来**一律用昨收**，于是「当天开、当天平」
            # 那一笔只算到「平仓价 − 昨收」，把建仓→昨收那一段整段丢了：
            #   IF 2026-12-11：空 2 手，开 3944.30、平 3950.10
            #     昨收口径 (3950.10−4006.60)×2×300×(−1) = **+33,900**
            #     真实        (3950.10−3944.30)×2×300×(−1) = **−3,480**
            # 差 3.7 万，当日盈亏直接反号。
            # 所以：**这仓也是当交易日开的 ⇒ 基准 = 开仓价**（当日全段都归今天）；
            # 隔夜仓（开仓日 < 今天）⇒ 基准仍是昨收（只算今天这一段）。
            # 这和 `_slot_pnl()` 里「当日建的仓基准=建仓价、隔夜仓基准=昨收」
            # 是**同一条口径**，两处必须一致，否则同日盈亏被算两遍或漏一遍。
            entry_day = getattr(t, "entry_date", None)
            try:
                same_day = (entry_day is not None
                            and daylimit.trading_day(entry_day) == today)
            except Exception:              # noqa: BLE001
                same_day = False
            if same_day:
                basis = float(getattr(t, "entry_price", 0) or 0)
            else:
                basis = pre or float(getattr(t, "entry_price", 0) or 0)
            lots = float(getattr(t, "lots", 0) or 0)
            direction = int(getattr(t, "direction", 0) or 0)
            if px > 0 and basis > 0 and lots and mult > 0:
                out += (px - basis) * lots * mult * direction
        return out, seen

    def _wake_hist_topup(self, st: SlotState, df, today: str) -> bool:
        """手上的帧只要没长到 `today`，就叫一次后台补数（天勤补历史）。

        🔴 为什么非要有这一步：实盘能用的数据是**三块**（用户 2026-11-29）——
        本地库历史 + 天勤补进库的历史 + 实时。少了实时那一块时（柜台账户没有
        中金所行情、订阅还没回填），`load_main` 给的最后那根往往就是上一个已
        收盘交易日，于是「今天平的那一笔」在回测记录里**根本不存在**，当日
        盈亏眼睁睁看着是 0。这时候唯一能救的就是让天勤把当天那根补进库。

        **不阻塞、不报错**：`SupplementThread` 自己单线程排队、同品种 10 分钟
        内只跑一次、失败也只写一行日志。这里全是尽力而为 —— 补不上，
        `_realized_today` 那边还有「按时间重算」兜着。

        返回是否真的叫了一次补数（自检用）。
        """
        try:
            last = None
            if df is not None and len(df):
                last = str(daylimit.trading_day(df.index[-1]))
            if last and today and last >= today:
                return False          # 这份帧已经覆盖当天，没什么可补的
            key = self._skey(st.cfg)
            seen = getattr(self, "_hist_wake", None)
            if seen is None:
                seen = self._hist_wake = {}
            now = time.time()
            if now - seen.get(key, 0.0) > 300:      # 日志每 5 分钟最多一条
                seen[key] = now
                self._log(
                    f"{st.title()}：手上的行情只到 {last or '—'}（要 {today}），"
                    "叫天勤补当天那根（后台，不挡主循环）")
            if is_stock(st.cfg.symbol, st.cfg.exchange):
                return False          # 股票历史走 stock.duckdb，不是天勤主连库
            # 🔴 只让天勤补历史：这里以前写的是 `{"price": True}`，走的是
            # Tushare 日线（日志却写着「叫天勤补」）；柜台当行情源时更要明确
            # —— CTP / 融航没有历史 K 线，补进库的只能是天勤的主连数据。
            live_data.SupplementThread.get().submit(
                st.cfg.symbol, st.cfg.exchange,
                {"price_tq": True, "price_period": st.cfg.period or "5m"},
                log=self._log)
            return True
        except Exception:  # noqa: BLE001 - 补数是锦上添花，绝不影响算当日盈亏
            return False

    def _day_td(self, st: SlotState) -> str:
        """这一行「当日盈亏」到底是**哪个交易日**的 —— 全页面唯一口径。

        取两者较晚的那个：

        - `_asof_td`：策略最后一根 K 线所属的交易日；
        - `day_extra`：最近一笔**理论平仓真的成交**的交易日。

        为什么要取较晚的：`_asof_td` 读的是**策略算到的那一根**所属的交易日，而
        发单发生在下一根刚开、策略还没算到它的时候（20:42 翻平、21:00 夜盘开盘
        才发单），这一笔属于**平仓成交的那个交易日**，比策略当前那根晚一天。
        只认 `_asof_td` 就会把这一整笔按到昨天去 —— 2026-11-29 用户报的「白糖
        当日盈亏该有几百，却显示 0」就是这么来的。

        🔴 这跟「日线帧里有没有正在走的那根」是两件事：有夜盘数据时 21:00 那根
        就在帧里了，但 `_slot_pnl` 的「当日」（`_asof_td`）读的是**策略当前这根**，
        所以还是要靠 `day_extra` 把「当日」抬到平仓成交那天。

        IC / IM 那类（`⑤` 修的那条）没有平仓，`day_extra` 恒空，取到的就是
        `_asof_td`，行为不变。
        """
        a = self._asof_td(st)
        x = str(getattr(st, "day_extra", "") or "")
        if a and x:
            return a if a >= x else x
        return a or x

    def _legs_realized(self, st: SlotState, day: str, mult: float) -> float:
        """把内存里当天的**平仓腿**按 `(理论平仓价 − 昨收) × 手数 × 乘数 × 方向` 加起来。

        口径与 `_today_realized_from_backtest` 完全一致（都是用户 2026-11-27 定的
        那个式子），数据来自**策略自己发出去的理论单**，不看柜台成交
        （用户 2026-11-29：「就是只用管理论的，不用管实际的成交情况」）。
        """
        if mult <= 0:
            return 0.0
        out = 0.0
        for leg in (getattr(st, "real_legs", None) or []):
            if str(leg.get("kind") or "") != "close":
                continue
            if day and str(leg.get("t") or "") != str(day):
                continue
            px = float(leg.get("px") or 0.0)
            pre = float(leg.get("pre") or 0.0)
            lots = int(leg.get("lots") or 0)
            dirn = int(leg.get("dir") or 0)
            if px > 0 and lots and dirn:
                out += (px - (pre or px)) * lots * mult * dirn
        return out

    def _realized_today(self, st: SlotState) -> float:
        """本交易日已落袋 = **回测底数 + 内存里的当日流水**。

        🔴 纯内存，磁盘上一份都不留（用户 2026-11-29：「不要用 json 这种持久化
        设计，把这个流水在策略实盘加载后记录到内存里头，这样每次重启加载都会
        读取到正确的理论流水」）。所以：

        | 什么时候 | 谁给 | 代价 |
        |---|---|---|
        | 加载后第一次读 / 换交易日 | `_today_realized_from_backtest`：把「历史 +
          补历史 + 实时」那份拼接帧**重跑一遍**，取当日已平仓的笔 | 每条策略一次 |
        | 同一交易日内再读 | 直接用缓存（`real_day_of` 挡住） | 0 |
        | 本进程新发出的平仓 | `_note_order_close` 用发单价记一条内存腿 | 0 |

        🔴 **两份是「二选一」不是「相加」**：帧已经长到这一天时，回测底数里就含着
        那一笔（它按当天那根 bar 的开盘价结仓，而开盘价正是我们的成交价），此时
        `_note_order_close` 会**作废底数、改记腿**（判据 `real_base_td`）。所以：
        · 帧看得见 ⇒ 本进程发的都进腿，底数置 0；
        · 帧还停在上一交易日（21:00 刚发单、新的那根还没进实时序列）⇒ 底数是 0，
          腿补上。
        重启后腿清空，底数照同一份帧重算 ⇒ 拿到的永远是「这份帧对应的理论流水」。
        """
        td = self._day_td(st)
        live_ok = self._live_frame_ok(st)
        # 帧没背书的老底数要按时间自己重算（`BASE_RECHECK` 那段注释讲了为什么
        # 一定要有时间这一条：库被后台补好了**不会发事件**）。
        stale = bool(
            not st.real_base_td
            and time.time() - float(getattr(st, "real_base_at", 0.0) or 0.0)
            > BASE_RECHECK)
        if st.real_day_of != td or (not st.real_base_td and (live_ok or stale)):
            base, seen = self._today_realized_from_backtest(st, td)
            if base is None:
                # 🔴 **真的取不到数**才走这里（实时帧没有、库也读不出来）。
                # 绝不写 `real_day_of` 缓存 —— 写进去这一整天就再也不重算了。
                # 节流 5 秒，别每个 tick 都把几十条策略的全量回测跑一遍。
                now = time.time()
                seen_at = getattr(self, "_base_retry", None)
                if seen_at is None:
                    seen_at = self._base_retry = {}
                if now - seen_at.get(st.cfg.sid, 0.0) > 5.0:
                    seen_at[st.cfg.sid] = now
                    self._log(f"{st.title()}：当日已落袋的底数还没算出来"
                              f"（{st.frame_note or '实时行情没就绪、库也读不到'}），"
                              "等下一轮重试")
            else:
                first = not st.real_day_of
                old = float(getattr(st, "real_base", 0.0) or 0.0)
                if st.real_day_of != td:
                    st.real_legs = []        # 换交易日：上一天的腿作废
                elif base:
                    # 同一天重算（上一次是「库尾没到当天」那份），新底数里已经含
                    # 着本进程发的那一笔 ⇒ 腿清掉，否则同一笔算两遍
                    st.real_legs = []
                st.real_day_of = td
                st.real_base = float(base)
                # 🔴 判据是**这份帧长到了哪天**（`seen`），不是「有没有实时帧」。
                # 用户 2026-11-29：「天勤能补历史也可以补充到最新状态，所以天勤
                # 能补历史，数据就已经比较完整了，应该算。」—— 天勤补进库的末根
                # 就是今天时，这份底数和实时帧那份等价，照常写缓存。
                # 只有库尾还停在上一交易日（补数没跑完）才留空串：那表示「这是
                # 一份缺当天那根的底数」，`_note_order_close` 不会作废它，
                # `BASE_RECHECK` 之后这里会重算，`_wake_hist_topup` 会去催补数。
                st.real_base_td = seen if (seen and seen >= td) else ""
                st.real_base_at = time.time()
                # 日志只在「第一次」「底数变了」「从缺料变成可信」时打：没有帧背书
                # 时这个分支每 `BASE_RECHECK` 秒就来一次，逐次打就是刷屏。
                if first or abs(st.real_base - old) > 1e-9:
                    self._log(f"{st.title()}：当日已落袋底数 "
                              f"{st.real_base:+.2f}（交易日 {td}，"
                              f"{'实时帧' if live_ok else '天勤补的历史'}"
                              f"，数据到 {seen or '—'}）")
        st.real_day = float(getattr(st, "real_base", 0.0) or 0.0) \
            + self._legs_realized(st, td, self._volume_multiple(st))
        return st.real_day

    def _live_frame_ok(self, st: SlotState) -> bool:
        """这条策略此刻有没有**完整可用的实时帧**（订阅上了且没降级）。

        `frame_ok` 是 `_signal_frame` 上一轮给的结论（降级时为 False）。信号还没
        算过第一轮时它也是 False —— 那正好，这一轮先用「天勤补的历史」兜底，
        等第一轮信号算完再重算一次。
        """
        kl = self._klines.get(self._skey(st.cfg))
        return bool(kl is not None and len(kl)
                    and getattr(st, "frame_ok", False))

    @staticmethod
    def _terms(cfg) -> tuple[float, float, str]:
        """乘数 / 保证金率 —— **实盘和回测只读「数据管理 → 品种信息」那一张表**。

        🔴 以前实盘走天勤合约上的 `quote.volume_multiple` / `quote.margin`，
        回测走这张表，两边天生对不上，而实盘那一侧还有一串不确定性：

        - 主连（`KQ.m@`）压根没有 `margin`，恒 0；
        - 模拟 / 快照环境不推这个字段，也恒 0；
        - 真合约的 `margin` 按**当日结算价**天天变，同一天里价格一动比例就漂；
        - 上面任一情况都掉进「每手保证金 = 0 → 保底 1 手」，**不报错**。

        实测同一条 T 策略一天之内手数可以在 1~4 手之间跳，而回测永远是 4~5 手 ——
        用户没法解释、也没法对账。

        现在两边同源：**表的维护只有一个入口**（「从天勤刷新」一次写进来，或者
        手填），下多少手事先就能算出来，历史回测也能复现。代价是保证金率不再
        跟交易所逐日变动 —— 所以表里该填**实盘真实冻结**的比例（含经纪商加收），
        而不是交易所裸标准，否则实盘会因为保证金不足被拒单。

        返回 `(乘数, 保证金率, 来源说明)`。表里没维护（0）才兜底，并写进说明里，
        免得「保底 1 手」再次变成静默失败。
        """
        sym = str(getattr(cfg, "symbol", "") or "")
        ex = str(getattr(cfg, "exchange", "") or "")
        si = symbols_info.info(sym, ex)
        try:
            mult = float(si.get("mult") or 0)
            rate = float(si.get("margin") or 0)
        except (TypeError, ValueError):
            mult, rate = 0.0, 0.0
        bits = []
        if mult <= 0:
            bits.append("乘数没维护")
        elif mult < 2:
            bits.append(f"乘数 {mult:g} 可疑（国内期货不会这么小），去品种信息页刷一下")
        if rate <= 0:
            rate = default_margin_rate(sym)
            bits.append(f"保证金率没维护，按 {rate:.1%} 兜底")
        src = "品种信息表" + ("｜" + "；".join(bits) if bits else "")
        return mult, rate, src

    def _volume_multiple(self, st: SlotState) -> float:
        """这个合约每手多少单位（合约乘数）。和回测同源（读品种信息表）。"""
        return self._terms(st.cfg)[0]

    def _lots(self, st: SlotState, price: float, atr_value: float) -> int:
        """这条策略满仓该下几手。

        - `capital`：手数 = 本金 × 资金比例 / 每手保证金。100 万本金取 30%，
          就是拿 30 万铺 10 倍杠杆的品种 = 300 万名义价值；1 手 10 万的合约正好
          30 手。国债保证金低（3% 左右），同样的钱自然铺出更多手 —— 这就是
          「杠杆按品种自己的保证金比例」的意思。
        - `risk`：手数 = 本金 × 止损比例 / (止损距离 × 合约乘数)。止损距离 =
          倍数 × ATR，和策略自己的止损口径一致，所以「打止损就亏 1% 本金」
          是真的 1%。
        - `budget`：「按分配资金定手数」，手数 = 分配资金 ÷ **名义价值**
          （价格 × 乘数），四舍五入且最少 1 手。网格策略用这个口径（股指一手
          名义就 80~120 万，按保证金算会算出 0 手），回测里一直是这么算的 ——
          实盘以前漏了这一支，会掉进 `capital` 分支，两边手数差一个保证金率
          的倒数。
        - `unit`：名义敞口 = 本金（`principal`，不是分配资金）。实盘只能整手，
          所以四舍五入取整并保底 1 手；回测里它可以是小数。
        - `fixed`：老行为，固定手数。

        🔴 手数一变就记一行**凭什么**：手数的四个输入（预算 / 乘数 / 价格 /
        保证金率）里，乘数和保证金率现在**和回测同源**（品种信息表），所以
        回测报 4 手、实盘下 1 手这种「对不上账」不该再出现；真出现了，日志这
        一行会直接指出是哪个数不同（价格另算，实盘是实时价、回测是收盘价）。
        """
        n, why = self._size(st, price, atr_value)
        if int(n) != int(getattr(st, "lots", 0) or 0):
            self._log(f"{st.title()}：{int(n)} 手 —— {why}")
        return int(n)

    def _size(self, st: SlotState, price: float, atr_value: float) -> tuple[int, str]:
        """算手数，并返回「这个数是怎么来的」（给 `_lots` 记日志用）。

        🔴 **公式只有一份**：`backtest.size_plan(..., integer=True)`。这里只做
        三件事 —— ① 把实盘配置映射成回测配置（`bt_cfg`）；② 传 `integer=True`
        （实盘只能整手，这是物理约束，不是另一个口径）；③ 把返回的中间量讲成
        人话给日志。

        以前这里和 `size_lots` 各写一份五分支实现，靠一条自检钉着。改一处忘
        另一处就分叉，而且只在某个口径、某个价位上分叉（比如 0.45 手那条线），
        界面上看不出来 —— 用户只能看到「回测 4 手、实盘 1 手」。
        """
        cfg = st.cfg
        mode = (cfg.sizing or "capital").lower()
        # `_terms` 只为了在日志里点名「乘数没维护 / 保证金率兜底」——数字不吃它。
        # 但**乘数是 0 这一条必须当闸门**：`replay.make_bt` 对缺失的乘数兜底成
        # 1.0（回测那边「别崩」够了），照它算就是 105,033 ÷ (110×1×3%) = 31,810 手。
        # 2026-11-23 自检当场抓到这一条：共用公式之后，安全网不能跟着丢。
        mult, _rate, src = self._terms(cfg)
        if mode != "fixed" and mult <= 0:
            return 1, f"乘数没维护（{src}）：先 1 手，不按兜底乘数放大手数"
        try:
            bt = bt_cfg(cfg)
        except Exception as exc:              # noqa: BLE001 - 造不出配置也要能下单
            return 1, f"造不出回测配置（{type(exc).__name__}: {exc}）：先 1 手"
        n, plan = size_plan(bt, float(price), 0.0, atr_value, integer=True)
        n = int(n)
        mode = str(plan.get("mode") or mode)
        mult = float(plan.get("mult") or 0.0)
        rate = float(plan.get("margin_rate") or 0.0)
        raw = float(plan.get("raw") or 0.0)
        per = float(plan.get("per") or 0.0)
        budget = float(plan.get("budget") or 0.0)

        if mode == "fixed":
            return n, f"固定手数 {n}"
        if mode == "risk":
            stop_px = float(cfg.stop_mult or 0) * float(atr_value or 0)
            if not plan.get("note"):
                return n, (f"risk 口径，止损额 {float(cfg.risk_amount or 0):,.0f} ÷ "
                           f"(止损距离 {stop_px:.4g} × 乘数 {mult:g}，{src})")
            return n, f"%s：先 {n} 手" % plan["note"]
        if mode == "budget":
            if plan.get("note"):
                return n, f"{plan['note']}：先 {n} 手"
            return n, (f"budget 口径，预算 {budget:,.0f} ÷ 名义 {per:,.0f}"
                       f"（乘数 {mult:g}，价 {price:.3f}）")
        if mode == "unit":
            if plan.get("note"):
                return n, f"{plan['note']}：先 {n} 手"
            why = (f"unit 口径，本金 {float(plan.get('principal') or 0):,.0f} ÷ "
                   f"名义 {per:,.0f}（乘数 {mult:g}，价 {price:.3f}）")
            if plan.get("floored"):
                why += (f"；本金只够 {raw:.2f} 手，实盘按 1 手兜底"
                        "（回测在这是 0~小数手）")
            return n, why

        # capital（默认）
        if plan.get("note"):
            return n, f"{plan['note']}（{src}）：先 {n} 手"
        why = (f"capital 口径，预算 {budget:,.0f} ÷ 每手保证金 {per:,.0f}"
               f"（{src}：乘数 {mult:g} × 价 {price:.3f} × 保证金率 {rate:.2%}）")
        if plan.get("floored"):
            # 回测在这是 0 手（四舍五入到 0，钱不够半手），实盘保底 1 手而不是
            # 不动 —— 但这一手会明显超出预算，必须说出来，否则就是「开了但不知道
            # 为什么被拒」。
            # 🔴 分界点是 0.5 不是 1：0.6 手四舍五入就是 1 手，两边一致，不该报警
            why += (f"；预算只够 {raw:.2f} 手（不足半手，回测在这里是 0 手），"
                    "实盘按 1 手兜底，可能因保证金不足被拒")
        elif per > 0 and n > raw:
            # 四舍五入会略微超出预算（4.77 手 → 5 手 = 多占 4.8%）。这是这个
            # 取整口径的必然代价，写清楚才不会让人以为占用算错了
            over = n * per / max(budget, 1e-9) - 1.0
            why += (f"；四舍五入进位，占用 {n * per:,.0f}，超预算 {over:.1%}")
        return n, why

    # ---- 调仓 ----

    @staticmethod
    def _bar_seconds(period: str) -> float:
        """一个周期多少秒。

        `PERIODS` 记的是 (源周期, 几倍) —— `15m` 是 `("5m", 3)`，所以秒数是
        「源周期自己的秒数 × 倍数」，不是「倍数 × 60」。按后者算会把 15m 当成
        3 分钟，行情活性判据提前 5 倍判死，收盘前的调仓就全被拦掉了。
        """
        unit, n = tqdata.PERIODS.get(period, (period, 1))
        digits = "".join(ch for ch in unit if ch.isdigit())
        num = float(digits) if digits else 1.0
        if unit.endswith("m"):
            return float(n) * num * 60.0
        if unit.endswith("h"):
            return float(n) * num * 3600.0
        if unit.endswith("w"):
            # 周线不在 `PERIODS` 里（走默认分支，unit 就是 "1w"），但万一哪天
            # 放开了实时，7 天不能算成 1 天 —— 活性判据会把「刚来一根」误判成
            # 「行情停了」，收盘前该调仓的全被拦掉
            return float(n) * num * 7 * 86400.0
        return float(n) * num * 86400.0

    def _market_alive(self, st: SlotState) -> bool:
        """最近一根 bar 是不是刚来的 —— 判断行情还在不在走。

        为什么需要：机器学习信号在后台线程算，算完那一刻 `ml_ready` 就翻成
        True，`_rebalance` 当场就会算出新目标仓。如果这一刻已经收盘（日盘
        15:00、夜盘 23:00 结束），单子发出去只会被打回，攒够 3 次策略就停机。
        「多久没来新 bar」是这里唯一拿得到、又不依赖交易所日历的活性判据。
        """
        try:
            bar_s = float(st.last_bar) / 1e9      # 天勤 datetime 是纳秒
        except (TypeError, ValueError):
            return False
        if bar_s <= 0:
            return False
        # 有的品种 bar 记开盘、有的记收盘：收盘记法下 age 是负的，同样算「没过期」
        age = time.time() - bar_s
        return age < self._bar_seconds(st.cfg.period) * 1.1

    def _open_now(self, cfg) -> bool:
        """这条策略此刻有没有品种在**交易时段**内 —— 信号与下单的唯一门禁。

        判据是品种信息表里的「交易时段」（`symbols_info.in_session`），
        **不是** `_market_alive()`。两者解决的是不同问题，别合并：

        - `_market_alive()`：**断流**检测（最近一根 bar 是不是刚来的）——
          ML 信号在后台线程算，算完那一刻行情可能已经断了；
        - `_open_now()`：**交易时段**（这个品种现在根本不该有行情）。

        🔴 为什么非加不可：天勤模拟账户在收盘之后照样推 bar、推最新价，
        CTP 也会把最后一次快照一直往外吐 —— `_market_alive()` 会一路判 True，
        策略就跟着在非交易时段触发、开仓、下单。这个门禁是「按交易所日历」
        的，不看行情本身活不活。

        板块级策略（没有 `symbol`、只有 `multi_symbols`）按「**任一**成员开市」
        算：各腿的交易时段本来就不同，只要有一腿在交易，这一轮就该跑。
        连品种都没有（配置还没填完）时返回 True —— 宁可让它按老样子跑，
        也不要因为查不到时段把一条正在跑的实盘策略静默停掉。
        """
        sym = str(getattr(cfg, "symbol", "") or "")
        ex = str(getattr(cfg, "exchange", "") or "")
        if sym:
            return symbols_info.in_session(sym, ex)
        keys = list(getattr(cfg, "multi_symbols", None) or [])
        if not keys:
            return True
        for k in keys:
            s, _, e = str(k).partition("_")
            if s and symbols_info.in_session(s, e or ex):
                return True
        return False

    def _net_pos(self, symbol: str) -> int:
        if self._pos is None:
            return 0
        p = self._pos.get(symbol)
        if p is None:
            return 0
        try:
            return int(p.pos_long) - int(p.pos_short)
        except (TypeError, ValueError):
            return 0

    def _others_book(self, st: SlotState, symbol: str) -> int:
        """别的策略在这个合约上的账本合计。

        用途只有一个：从账户净仓里把「别人的仓」剥掉，剩下的才可能算本策略的。
        账户 -11 手、别的策略账本合计 -11 手 ⇒ 账户里没有无主的仓，本策略的账本
        是 0 就是真的 0（纯建仓可以放行）；反过来差 -1 手，说明账户上那 1 手没人
        认领（多半是重启丢了账本），这时不能照着目标再开一笔。
        """
        total = 0
        for other in self._slots.values():
            if other is st or other.underlying != symbol:
                continue
            total += int(other.based_target or 0)
        return total

    def _side_pair(self, symbol: str) -> tuple[int, int]:
        """(多头手数, 空头手数)。**锁仓时两边都非零**。

        只用 `_net_pos` 看账户是不够的：多 4 空 4 的净仓是 0，和「什么仓都没有」
        长得一模一样。2026-11-11 的实盘就是这样 —— ag2612 多 4 空 4、cu2612 多 1
        空 1、lc2701 多 1 空 1，三笔共 47 万保证金占着，监控器却报「一致」，
        一键对齐点下去一笔都不发。要判断仓位对不对得上，必须看两条腿。
        """
        if self._pos is None:
            return 0, 0
        if symbol not in self._pos:
            return 0, 0
        return self._side_pos(symbol, "long"), self._side_pos(symbol, "short")

    def _pos_detail(self, symbol: str) -> str:
        """账户这个合约的「今 / 昨」明细，拼成一句挂在 `[ALIGN]` 日志后面。

        🔴 为什么值得多打这一行（2026-11-23）：那天监控器上 `lc2701` 写着
        「账户 +3」、交易页的持仓表却写着「净 -1 空1」，同一时刻两个界面给出
        两个数，而日志里只有一个净数 —— 分不清是 `_pos` 没跟上、还是今昨仓被
        算重复了。把 `多/空/今多/今空/昨多/昨空` 全打出来，下次一跑就能定位。
        取不到明细就返回空串：这只是诊断，不能因为它让对齐失败。
        """
        try:
            out = []
            for side, cn in (("long", "多"), ("short", "空")):
                got = self._split_pos(symbol, side)
                total = self._side_pos(symbol, side)
                if got is None:
                    out.append(f"{cn} {total}（今昨未就绪）")
                else:
                    out.append(f"{cn} {total}=昨{got[0]}+今{got[1]}")
            return " ｜ 明细 " + "，".join(out)
        except Exception:  # noqa: BLE001
            return ""

    def _pos_raw(self, symbol: str) -> str:
        """把账户接口里这个合约的**原始字段**打出来，给 `[MM]` 诊断用。

        监控器显示「账户 -2」而交易页持仓表里根本没有这个合约时，可选的成因
        只有两个：`_pos` 没跟上（活引用断了），或者读数口径错了（今昨仓叠了
        一遍）。只看净数永远分不清，所以把两条腿和今昨两个字段一起打。
        """
        try:
            if self._pos is None:
                return "_pos 还没拿到"
            p = self._pos.get(symbol)
        except Exception:  # noqa: BLE001
            return "读 _pos 失败"
        if p is None:
            return "不在 _pos 里（账户接口已经没有这个合约）"
        out = []
        for name in ("pos_long", "pos_short", "volume_long", "volume_short",
                     "pos_long_today", "pos_short_today",
                     "pos_long_his", "pos_short_his"):
            try:
                out.append(f"{name}={getattr(p, name, '-')}")
            except Exception:  # noqa: BLE001
                out.append(f"{name}=?")
        return " ".join(out)

    def _reanchor(self) -> None:
        """按账户接口重新拿一次持仓 / 委托的**引用**，并让比对缓存失效。

        🔴 为什么需要（2026-11-23）：`_pos` 只在 `_connect_account()` 里取一次，
        指望账户接口返回的是「活引用」（`broker_api` 和天勤 `Entity` 都承诺这
        一点）。实盘看到的却是：账户已经把 `T2612` 平掉了、交易页的持仓表里
        也没有它，组合页的监控器还写着「账户 -2、平空2」，一直不动 —— 活引用
        在某条链路上断了，而**断了不报错**，读到的永远是冻住的那一份。

        每 2 秒重挂一次是最便宜的兜底：`broker_api.get_position()` 返回的就是
        同一个 dict，天勤的 `get_position()` 只是重走一遍 `_data` 树，两者都
        不发网络请求、不占柜台查询额度。

        顺带把 `MISMATCH_GAP` 的缓存清掉：持仓刚变过，界面不该再等一个 5 秒
        周期才显示「已对齐」——用户看到的「刷新太慢」就是这个缓存。
        """
        now = time.time()
        if now - getattr(self, "_pos_ts", 0.0) < POS_ANCHOR_SEC:
            return
        self._pos_ts = now
        try:
            pos = self.api.get_position()
            if pos is not None and pos is not self._pos:
                self._pos = pos
            # 委托同理：天勤的 `get_order()` 也是活引用，断了就看不到在途单
            orders = self.api.get_order()
            if orders is not None and orders is not self._orders:
                self._orders = orders
        except Exception:  # noqa: BLE001
            return                       # 账户抖动：沿用上一份，别把策略带崩
        # 引用换过了就一定重算一次（重算本身很便宜，见 `MISMATCH_GAP`）
        self._mm_ts = 0.0

    def refresh_now(self) -> list[dict]:
        """界面「刷新」按钮：**立刻**重挂持仓引用 + 清掉比对缓存，返回当下的不一致。

        为什么要专门一个方法（2026-11-23 用户要求）：「一键对齐」旁边加个刷新，
        点一下就要看到最新的差额，而不是等 `MISMATCH_GAP=5` 秒的缓存过期、再等
        `_reanchor()` 的 `POS_ANCHOR_SEC=2` 秒节拍。

        三步每步都有用：
          - `_pos_ts = 0` → 下面 `_reanchor()` 这一拍**必定**重挂（否则 2 秒内的
            第二次点刷新会什么都不做，用户以为按钮坏了）；
          - `_reanchor()` → 账户接口的活引用断了也能续上（见那个方法的长注释）；
          - `_mm_ts = 0` → 下一次 `mismatch()` 不走缓存。

        🔴 还要**先把这一拍的查询抢出去**（`refresh_account(force=True)` 绕过
        每秒一个的闸门），再等一小会儿让回包落地 —— 否则「刷新」只是把手里
        那份旧数据重挂一遍，点完看着毫无变化（用户说的「点刷新也没用」）。

        返回的是**此刻**的不一致行；界面也会在 0.4 秒内收到一份新快照（worker 的
        推送节拍），两处内容一致。
        """
        pump = getattr(getattr(self, "api", None), "refresh_account", None)
        if pump is not None:
            try:
                pump(force=True)          # 这一拍一定要发出去
                time.sleep(0.35)          # 柜台回包几十到几百毫秒，等一轮再读
            except Exception:  # noqa: BLE001 - 账户抖动：沿用上一份
                pass
        self._pos_ts = 0.0
        self._reanchor()
        self._mm_ts = 0.0
        return self.mismatch(fresh=True)

    def _arm_sym_gate(self, symbol: str, sig=None) -> None:
        """记下一笔刚发出 / 正在追的调仓，给同合约的其它策略让路（见 `_sym_busy`）。

        `sig` 是**发单前**账户该合约的 (多, 空)。不传就沿用闸门里原来那份 ——
        追单重报时不能拿「已经反映成交后」的快照当基线，否则持仓一变就把闸门
        误判成「已经跟上」放行了。
        """
        if not symbol:
            return
        g = getattr(self, "_sym_gate", None)
        if g is None:
            g = self._sym_gate = {}
        if sig is None:
            old = g.get(symbol)
            if old is not None:
                sig = old[0]
            else:
                sig = (self._side_pos(symbol, "long"),
                       self._side_pos(symbol, "short"))
        g[symbol] = (sig, time.time())

    def _sym_busy(self, symbol: str) -> bool:
        """这个合约此刻还能不能发单。

        🔴 2026-12-16 eb2701 现场：`eb·多因子·1h` 与 `eb·多因子·1h 2` 同一秒翻空，
        两者的 `_legs()` 都读到同一份旧快照（账户多头 21 手），于是都拆成
        「CLOSE 21 + OPEN x」；第一条的 CLOSE 21 成交后，第二条的 CLOSE 21 被
        柜台打回 `[30] 平仓量超过持仓量`，只剩 OPEN 10 成交，理论该有的 31 手
        只到位 10 手。账户反向仓被两条策略各平了一次 —— 执行层必须串行：

          ① 本合约上还有任何槽位的在途单（含别的策略、含追单中）⇒ 等它了结；
          ② 刚发过单、持仓快照还没变化 ⇒ `_legs()` 读到的还是旧的，继续等
             （快照一变就放行；一直不变最多等 `SYM_SETTLE_SEC`，别卡死）。
        """
        if not symbol:
            return False
        slots = getattr(self, "_slots", None) or {}
        for other in list(slots.values()):
            for o in list(getattr(other, "pending", []) or []):
                if getattr(o, "symbol", "") == symbol:
                    return True
        g = getattr(self, "_sym_gate", None)
        if g and symbol in g:
            sig, ts = g[symbol]
            cur = (self._side_pos(symbol, "long"),
                   self._side_pos(symbol, "short"))
            if cur != sig or time.time() - ts >= SYM_SETTLE_SEC:
                g.pop(symbol, None)
            else:
                return True
        return False

    def _rebalance(self, st: SlotState) -> None:
        if not st.underlying:
            return
        if self._align_slot.pending:
            # 一键对齐的委托还在路上。它要达成的目标仓位和策略此刻算出来的
            # 未必一样（信号刚翻、手数刚变），两边一起动手就会「平了又开」。
            # 对齐是用户明确要求的动作，让它先落地。
            return
        if st.pending:
            return                       # 还有没追完的单，等它落地

        # 换月留下的老合约先平掉。一次只发一笔，等它落地再谈新合约 ——
        # 同时发两笔，账户上会出现一段「老合约还持着、新合约已开着」的双倍敞口。
        # 🔴 E 方案：策略层不记老仓，执行层按账户净仓平老合约。
        # 账户该老合约上有净仓就先平掉（含平今平昨），没有就移出 retired。
        for sym in list(st.retired):
            have = self._net_pos(sym)     # 账户净仓（多−空），恒为 int
            if have == 0:
                st.retired.remove(sym)
                continue
            # 不传 closeable ⇒ `_legs()` 按账户真实持仓净额平（反向持仓先平）
            if self._sym_busy(sym):
                return                   # 同合约还有单在途 / 快照没跟上，等下一 tick
            n = self._send(st, sym, -have)
            if n:
                # 老合约上的理论仓跟着归零（新合约的仓另起一笔）
                st.based_target = 0
            return

        # ---- 🔴 唯一交易触发源：target 变了 ----
        #
        # `delta = target − based_target`：
        #   · `target` = 策略口径的**理论持仓**（普通策略 = signal × 开仓手数；
        #     K 线内那族由状态机 / 触发价改，加载首轮按回测末态播种）；
        #   · `based_target` = **已经按哪个 target 发过单**；
        #   · 加载首轮两者对齐 ⇒ delta=0，回测里已有仓一手也不开；
        #   · 之后只有新 bar / 盘中 tick / ML 信号改变 target，delta 才非 0；
        #   · 发单成功就把 based_target 前移到新 target ⇒ 同一信号只发一次。
        #
        # 账户净仓 **完全不参与决策**。理论与账户是否一致交给外部「一键对齐」
        # 手动修复，系统绝不自动补（用户要极致简化 + 实盘稳定）。
        # 换月段在上面：老合约平仓是独立的实时事件，不受这套逻辑影响。
        if not st.based:
            # 🔴 H 方案：加载首轮把两边都摆成回测末态（K 线内那族 target 还是
            # 0，由 `_seed_theo()` 按 signal × 开仓手数补上）。只摆内存，
            # 不读账户、不发单、不写盘，加载这一刻依旧零交易。
            qty = self._seed_theo(st)
            if st.based:
                st.last_action = (
                    f"已加载：回测末态理论仓 {qty:+d} 手（已作为发单基线），"
                    "加载这一刻不开仓（等新数据改变理论仓）")
                self._log(f"{st.title()}：{st.last_action}")
            # 没落定（这一轮还没算出理论仓）⇒ 也不发单，直接等下一轮。
            # `last_action` 里此刻是 `_refresh_signal` 写的原因（帧降级 /
            # 行情未就绪），**别覆盖它** —— 那正是用户要看的解释。
            return

        desired = int(st.target or 0)
        delta = desired - int(st.based_target or 0)
        if delta == 0:
            st.rejects = 0
            st.reject_msg = ""
            return
        if self._sym_busy(st.underlying):
            # 同一合约刚发过单 / 还有别的策略的单在途：等持仓快照跟上再算腿，
            # 否则两个策略会拿同一份旧快照把账户那点反向仓各平一次（见 `_sym_busy`）。
            # 这里**不落定** based_target，下一 tick 重新按 Δ 发。
            return
        if st.rejects >= MAX_REJECTS:
            return                       # `_chase` 已经停机，这里只是兜底
        if st.rejects and time.time() - st.reject_ts < REJECT_COOL:
            return                       # 刚被打回，冷一会儿再试
        if self._is_ml(st.cfg) and not self._market_alive(st):
            # 行情已经停了（收盘 / 断流）。机器学习信号是后台线程算的，算完那一刻
            # ml_ready 就翻成 True，这里当场就会算出新目标仓 —— 但收盘之后发出去
            # 的单只会被打回，攒够 3 次策略就停机了。等下一根 bar 再说。
            st.last_action = "行情已停（收盘或断流），等下一根 bar 再调仓"
            return
        # 🔴 执行层按**账户净额**拆单（E 方案，2026-11-28 用户定的：
        # 「策略不用管账户持仓。执行层面开仓时若有反向持仓就先平仓、不开仓，
        # 这是执行层不是策略信号层」）。所以这里**不传 closeable**。
        #
        # ⚠ 2026-12-11 LI 现场（「平空 4 手之后又发出 4 手多单」）**不是这里的问题**：
        # 那一刻账户 short 边确实是 0（空单在 14:35 已被别处平掉 —— 日志里
        # 14:35:35 的 CLOSE 4 手不是 LI 发的），`_legs()` 按账户口径只能 OPEN 4。
        #
        # 试过「传 closeable = 策略自己的 based_target」，**自检当场两条红**：
        # E 方案（2026-11-28 用户定「策略不用管账户持仓」）被推翻、重启后按账户
        # 净仓平仓失效；H 方案（K 线内离场 +8）也发不出单。已回退。
        #
        # 正解在**执行层之外**：那种「策略记着 -4、账户却是 0」是仓位对不上的
        # 事故，要靠 `[MM]` 监控 + 一键对齐收尾，不是靠策略层夹可平量。
        n = self._send(st, st.underlying, delta)
        if n:
            # 🔴 F 方案：**发单即落定基线**。发单那一刻把 based_target 摆成这一轮
            # 的 target，不等成交、不看 orderref 回报；成交没成、被拒、追单全是
            # 执行层 `_chase` 的事，实在补不回来交一键对齐 / 手动交易收尾。
            st.based_target = desired

    # ---- 日内额度 ----

    def _halt(self, reason: str, exchange: str | None = None) -> None:
        """额度用完就停机。继续重试只会把交易所的限制招来。

        🔴 `exchange` 给了就**只停这个交易所的那些槽位**（2026-11-30 用户：
        「撤单次数按照交易所分开，每个交易所 500 次的上限」）。交易所各算各的
        额度，上期所撤满 500 笔不代表大商所也不能做了；一刀切地全停，等于把
        我们自己算错的口径变成「整个组合瘫痪」。
        `exchange=None` 是真正全局的原因（报单总闸），照旧全停。
        """
        if self._halted == reason:
            return
        self._halted = reason
        for st in self._slots.values():
            if not st.running:
                continue
            if exchange is not None:
                ex = self._ex_of(getattr(st, "underlying", "") or st.cfg.symbol)
                # 多品种父槽位自己没有 underluing，不负责发单，别跟着停
                if ex != exchange:
                    continue
            st.running = False
            st.error = reason
        self._log(reason)

    @staticmethod
    def _ex_of(symbol: str) -> str:
        """合约 → 交易所（`SHFE.rb2601` / 裸 `rb2601` 都认，认不出给空串）。

        额度是**按交易所分开数**的，所以每一步发单/撤单都要知道自己在哪个交易所。
        🔴 必须走 `symbols_info.exchange_of()`：它认**裸代码**（`rb2701` → SHFE）。
        只调 `contract_product()[1]` 时裸代码给的是空串（它只从字符串本身取交易所），
        于是委托表里那些没有交易所前缀的单子全落进「未知」桶 —— 2026-12-14 用户
        看到「未知交易所 · 撤单 18/500」就是这个原因。
        """
        try:
            return symbols_info.exchange_of(str(symbol or ""))
        except Exception:  # noqa: BLE001 - 认不出就落「未知」桶，不能因此挡住交易
            return ""

    def _order(self, source: str = "", **kw):
        """统一下单入口。额度不够返回 None，调用方按「没发出去」处理。

        `source` 是委托表「说明」列要显示的文案（策略名）。**不能塞进 `kw`**：
        它会被原样转给 `insert_order()`，天勤那边没有这个参数，会直接报错。
        

        计数在**发报文之前** +1：就算 `insert_order` 抛异常也认这一笔，因为报文
        可能已经到了交易所 —— 宁可少用一次额度，不要超。
        """
        if self.api is None:
            return None
        ex = self._ex_of(kw.get("symbol"))
        if not self.limit.order(ex):
            self._halt(
                f"「{ex or '未知'}」今日报单已达 {daylimit.order_limit()} 次上限，"
                "已停止该交易所的调仓（再发会被交易所限制交易）",
                exchange=ex,
            )
            return None
        order = self.api.insert_order(**kw)
        # 记下来。程序下次启动时按这个名单把还挂着的撤掉
        # 顺手记来源：委托表「说明」列要显示「哪条策略发的」
        # （2026-12-11 用户）。柜台回报里没有这个字段，只能自己记。
        # 来源记在**账户名**下（`spec.name`），不是 `_book_key`（那是
        # `spec.label()`，带「· CTP 柜台」那串后缀）。委托表的 `account`
        # 就是 `spec.name`，两边对不上就永远查不到来源（2026-12-11）。
        orderbook.remember(self._order_account_key(), self._order_id(order),
                           source=str(source or "策略自动"))
        return order

    def _cancel(self, order) -> bool:
        """统一撤单入口。返回**撤单请求有没有真的发出去**。

        🔴 返回值是 2026-11-30 补的。以前这里只写日志不告诉调用方，`_chase`
        就闭着眼睛把 `o.phase` 翻成 `cancelling` —— 而柜台回「找不到委托」时
        这笔单根本不存在，`cancelling` 等的那个 `DEAD` 永远不会来，`st.pending`
        从此永久非空。现在调用方拿得到 False，能当场按幽灵单处理。

        撤单次数也是交易所盯的一项 —— **每个交易所各 500**。
        """
        if self.api is None or order is None:
            return False
        ex = self._ex_of(getattr(order, "symbol", "") or getattr(order, "instrument_id", ""))
        if not self.limit.cancel(ex):
            self._halt(
                f"「{ex or '未知'}」今日撤单已达 {daylimit.cancel_limit()} 次上限，"
                "已停止该交易所的调仓",
                exchange=ex,
            )
            return False
        try:
            self.api.cancel_order(order)
        except Exception as exc:  # noqa: BLE001
            # 🔴 撤单失败以前是**静默**的：那笔单还挂在交易所，界面却当它撤了，
            # 之后账户突然多出一个仓谁也说不清。现在必须留痕，而且要把失败
            # 报回给 `_chase` —— 那里是唯一能决定「这笔单还算不算在途」的地方。
            self._log(f"撤单没成功：{exc}")
            self._diagw("ORD", f"撤单没成功：{exc}")
            return False
        return True

    def _side_pos(self, symbol: str, side: str) -> int:
        """单边总持仓（手）。`side` 是 long / short。"""
        _pos = getattr(self, "_pos", None)
        p = _pos.get(symbol) if _pos is not None else None
        if p is None:
            return 0

        def _i(name: str) -> int:
            try:
                return int(getattr(p, name, 0) or 0)
            except (TypeError, ValueError):
                return 0

        return max(_i(f"pos_{side}"), _i(f"volume_{side}"))

    def _split_pos(self, symbol: str, side: str) -> tuple[int, int] | None:
        """(昨仓, 今仓)；明细还没跟上时返回 None。`side` 是 long / short。

        天勤有**两套**字段描述同一件事：模拟盘填 `pos_long_his` / `pos_long_today`，
        实盘 CTP 填 `volume_long_his` / `volume_long_today`。只读一套的话，另一套
        环境里今仓恒为 0 —— 明明全是今天开的仓，也会被判成「昨仓足够」而发 CLOSE，
        交易所直接打回「平昨手数超过持仓仓量」，追单再把这笔注定失败的单重报几次。

        两套加起来还小于总数，说明明细滞后（刚成交那几百毫秒经常这样）。
        **不能猜**：早先猜成昨仓，发出去必然被打回。返回 None 让调用方等下一轮 ——
        行情一秒推十几次，下一轮很快就到。
        """
        p = self._pos.get(symbol) if self._pos is not None else None
        if p is None:
            return None

        def _i(name: str) -> int:
            try:
                return int(getattr(p, name, 0) or 0)
            except (TypeError, ValueError):
                return 0

        his = max(_i(f"pos_{side}_his"), _i(f"volume_{side}_his"))
        today = max(_i(f"pos_{side}_today"), _i(f"volume_{side}_today"))
        total = self._side_pos(symbol, side)
        if his + today < total:
            return None
        # 总仓是硬约束。两套字段（天勤 pos_* / 柜台 volume_*）混着取 max，
        # 或者柜台把今昨分两条推、累加后各自都等于总仓，都会让 his+today > total。
        # 这时**以今仓为准**（TodayPosition 是柜台对「今天开的」直接计数，
        # YdPosition 在分条推送下并不可靠），剩下的才算昨仓。
        # 反过来做（信 YdPosition、把余量算今仓）正是 2026-11-19 那次
        # 「一键对齐平 sn 今仓却发 CLOSE，被 [51] 平昨仓位不足 打回」的成因。
        if today > total:
            today = total
        his = max(0, total - today)
        return his, today

    def _legs(self, symbol: str, delta: int,
              closeable: int | None = None) -> list[tuple[str, int]] | None:
        """把一次调仓拆成「平昨 → 平今 → 开仓」几笔。今昨明细没就绪时返回 None。

        交易所对 CLOSE / CLOSETODAY 的手数**分别**校验：CLOSE 超过昨仓会被整单
        打回。反手时最明显 —— 持 5 手多、目标 -3 手空，delta = -8，整笔当 CLOSE
        发出去就是「平 8 手多」，而实际只有 5 手，于是被拒、重报、再被拒。

        `closeable` 是**这条策略自己**能平的手数。不给就按账户持仓算 —— 一键
        对齐要的就是账户口径。给的话取两者的小值：账户里确实有、而且这部分是
        自己的，才拿去平；剩下的算开仓。

        **只有上期所（SHFE）和能源中心（INE）分平今平昨**，其余交易所（含大商所、
        郑商所、中金所）一律用 CLOSE。判交易所必须看 `symbol` 的前缀
        （`SHFE.rb2601` → `SHFE`）。早先写 `symbol.startswith("CFFEX")` 永远不成立，
        于是给大商所也发了 CLOSETODAY，整单被交易所打回。
        """
        vol = abs(int(delta))
        if vol <= 0:
            return []
        direction = "BUY" if delta > 0 else "SELL"
        side = "long" if direction == "SELL" else "short"
        ex = (symbol.split(".")[0] or "").upper()
        split = ex in SPLIT_OFFSET_EX

        his = today = 0
        have = self._side_pos(symbol, side)
        cap = None if closeable is None else max(0, int(closeable))
        if cap is not None:
            have = min(have, cap)
        if split and have > 0:
            got = self._split_pos(symbol, side)
            if got is None:
                return None              # 明细还没跟上，等下一轮，别瞎猜
            his, today = got
            # 🔴 这里必须**再夹一次** `cap`。`his + today` 是**账户口径**（所有策略
            # + 手工单），拿它覆盖 `have` 会把「自己只有 2 手」抬成「账户有 9 手」，
            # 于是平 5 手 —— 顺手把别的策略的仓平掉了。上期所/能源中心才走这条，
            # 其余交易所没有 `_split_pos`，所以这个洞只在 rb/au/ag/cu/ni/sc… 上出现。
            have = max(have, his + today)
            if cap is not None:
                have = min(have, cap)

        out: list[tuple[str, int]] = []
        if have > 0:
            closing = min(vol, have)
            if split:
                n_his = min(closing, his)
                if n_his > 0:
                    out.append(("CLOSE", n_his))
                if closing > n_his:
                    out.append(("CLOSETODAY", closing - n_his))
            else:
                out.append(("CLOSE", closing))
        rest = vol - min(vol, have)
        if rest > 0:
            out.append(("OPEN", rest))
        return out

    def _price_at(self, symbol: str, direction: str, ticks: int = 0) -> float:
        """按**合约**取对手价，往成交方向让 `ticks` 跳。盘口还没来就返回 NaN。

        不能拿订阅主连时缓存的那个 quote：要下单的是 `underlying`（真实主力），
        和 `KQ.m@...` 是两个 symbol，换月之后更是完全不同的一本盘口。
        `get_quote` 对同一合约是幂等的，重复调不会产生新订阅。
        """
        q = self._quote_obj(symbol)
        if q is None:
            return float("nan")
        tick = float(getattr(q, "price_tick", 0) or 0)
        if direction == "BUY":
            base = float(getattr(q, "ask_price1", 0) or 0) or float(getattr(q, "last_price", 0) or 0)
            return base + tick * ticks
        base = float(getattr(q, "bid_price1", 0) or 0) or float(getattr(q, "last_price", 0) or 0)
        return base - tick * ticks

    @staticmethod
    def _order_id(order) -> str:
        """从 `insert_order()` 的返回值里取订单号。

        tqsdk 3.x 的 `insert_order()` 返回的是 **Order 对象**（dict 子类），不是
        订单号字符串。早先直接把返回值当 id 存进 `PendingOrder`，下一轮
        `self._orders.get(o.order_id)` 就拿一个 dict 去查字典 ——
        `TypeError: unhashable type: 'Order'`，策略在第一个 tick 之后全部停机。
        """
        oid = getattr(order, "order_id", None)
        if oid is None and isinstance(order, dict):
            oid = order.get("order_id")
        return str(oid or "")

    def _send(self, st: SlotState, symbol: str, delta: int,
              closeable: int | None = None) -> int:
        """按差额下发委托，返回实际发出去的笔数。"""
        # 最后一道闸。`tick()` 已经按交易时段整槽跳过了，这里再挡一次是因为
        # `_send` 是唯一的发单出口 —— 以后谁加了别的调用方，也不会绕过门禁。
        if not self._open_now(st.cfg):
            st.last_action = CLOSED_NOTE
            return 0
        # 同一个出口还要按**这一个合约**再判一次。上面那句看的是 `st.cfg`
        # （策略有没有在跑的品种），而「一键对齐」的槽位没有 symbol，永远判成
        # 开市 —— 于是午休 / 收盘点对齐时，`_price_at` 要么拿不到价（静默不发），
        # 要么拿到**收盘前最后一次 tick** 的陈旧价去报单。两种都不对：前者让
        # 用户以为「平今平昨写错了」，后者直接把昨天的价报进今天的交易所。
        # 注意拆分方向：`symbol` 是「交易所.合约」（`SHFE.ni2612`），
        # 前半段才是交易所 —— 反了的话 `in_session` 解析不出时段会一律放行。
        ex, _, code = str(symbol or "").partition(".")
        if code and ex and not symbols_info.in_session(code, ex):
            st.last_action = "非交易时段：这个合约现在不能下单（开盘后再点对齐）"
            return 0
        # 账户侧再问一句能不能报单（柜台接口才有这个方法：登录 + 结算确认）。
        # 🔴 为什么要问而不是「发出去再说」：`insert_order` 抛异常会被 `tick()`
        # 接住 → 「这条策略出错停机」。跨交易日那几秒（柜台正在结算）会把所有
        # 策略一起停掉，用户看到一排「出错停机」，实际什么事都没有。
        gate = getattr(self.api, "ready_to_trade", None)
        if gate is not None:
            try:
                ok, why = gate()
            except Exception:  # noqa: BLE001 - 判据出错就放行，别挡住下单
                ok, why = True, ""
            if not ok:
                st.last_action = why
                return 0
        legs = self._legs(symbol, delta, closeable)
        if legs is None:
            st.last_action = "持仓今昨明细未就绪，等下一轮"
            return 0
        if not legs:
            return 0
        direction = "BUY" if delta > 0 else "SELL"
        price = self._price_at(symbol, direction)
        if not price or price != price:      # NaN / 0 都说明盘口还没来
            st.last_action = "等盘口（这个合约还没收到行情，可能是冷门合约或刚开盘）"
            return 0
        parts = []
        # 发单前的账户 (多, 空)：发完要让同合约的其它策略等这份快照变化（见 `_sym_busy`）
        _sig0 = (self._side_pos(symbol, "long"),
                 self._side_pos(symbol, "short"))
        for offset, vol in legs:
            # 🔴 `insert_order` / `place` 现在会**在柜台没受理时报错**
            # （`ReqOrderInsert` 返回非 0 就抛，见 `ctp_client.place`）。以前
            # 谁都不看返回值，「发了个寂寞」和「发出去挂着了」长得一模一样。
            # 这里接住并落成「没发出去」，别让它冒到 `tick()` 那里变成
            # 「这条策略出错停机」—— 一次流控不该停掉一条实盘策略。
            try:
                order = self._order(
                    source=st.title(),
                    symbol=symbol, direction=direction, offset=offset,
                    volume=vol, limit_price=price,
                )
            except Exception as exc:  # noqa: BLE001
                st.last_action = f"报单没发出去：{exc}"
                self._log(f"{st.title()}：{symbol} {st.last_action}")
                break
            if order is None:
                st.last_action = "今日报单次数已用完，停手"
                break
            oid = self._order_id(order)
            st.pending.append(
                PendingOrder(order_id=oid, symbol=symbol, direction=direction,
                             offset=offset, volume=vol, price=price, ts=time.time())
            )
            parts.append(f"{offset} {vol}")
        if not parts:
            return 0
        self._arm_sym_gate(symbol, _sig0)
        # 理论建仓价**由策略自己写**：这一刻真正报进交易所的价（对手价）。
        # 组合页那两列只认这个数，显示层不再按「下一根开盘 + 成本」去猜 ——
        # 猜出来的价碰到 K 线内（`intrabar`）那一族必错，触发价是盘中算的。
        if st is not self._align_slot:
            self._note_order_entry(st, delta, price, symbol=symbol)
            # 平仓那一半：用**这一笔的发单价**落当日已落袋（见 `_note_order_close`）
            self._note_order_close(st, delta, price, symbol=symbol)
        st.last_action = (
            f"{'买' if direction == 'BUY' else '卖'} {' + '.join(parts)} 手 @ {price:.2f}"
        )
        self._log(f"{st.title()}：{st.last_action}")
        # 每一笔真发出去的委托都落盘。以前只有界面日志，事后复盘时「到底发的是
        # 平仓还是开仓、几手、什么价」全无据可查（2026-11-20 那次就只剩截图）。
        self._diagw("ORD", f"{st.title()}：{symbol} {st.last_action}")
        return len(parts)

    def _align_timeout(self) -> float:
        """对齐单最多挂多久（秒）。

        不能只写死 `ALIGN_TIMEOUT`：追单是「等 `wait_sec` 没成交就撤掉重报，
        最多 `retries` 次」。默认 5 秒 × 3 次 + 首轮 ≈ 20 秒，30 秒的窗口是够的
        —— 但只要用户把 `wait_sec` 调大（比如 10 秒），对齐就会在追单正做到一半
        时把整批撤掉，用户看到的是「点了好几次，仓位还是没对齐」（2026-11-23）。
        所以按追单参数放大：至少要覆盖「首轮 + 每次重报」各等一遍。
        """
        try:
            c = self.chase
            if not getattr(c, "enabled", False):
                return ALIGN_TIMEOUT
            need = float(c.wait_sec) * (int(c.retries) + 2)
        except Exception:  # noqa: BLE001
            return ALIGN_TIMEOUT
        return max(ALIGN_TIMEOUT, need)

    def _pending_detail(self, st: SlotState) -> list[str]:
        """在途单的「合约 / 开平 / 委x 剩y / 状态」，给撤单前的日志用。

        🔴 「ALIVE」**不许**用来描述我们自己填的那一行（2026-11-23 融航）：
        柜台一条委托回报都没回时，`BrokerApi` 里那行是下单瞬间按「乐观」写的，
        `status="ALIVE"` 是我们填的、不是柜台说的。日志写「剩2 ALIVE」等于告诉
        用户「单子在交易所好好挂着」，而实际可能是根本没报进去 —— 那天四笔
        TL2612 每笔都「ALIVE」30 秒然后被撤，委托框里一笔都没有。
        这类行统一写「无回报」，和「挂着等成交」分开。
        """
        out = []
        now = time.time()
        for o in list(st.pending):
            order = self._orders.get(o.order_id) if self._orders is not None else None
            status = getattr(order, "status", "") if order is not None else "查不到"
            left = getattr(order, "volume_left", "?") if order is not None else "?"
            if getattr(order, "optimistic", False):
                age = now - float(getattr(order, "ts", 0.0) or 0.0)
                status = f"柜台 {age:.0f} 秒没回委托"
            out.append(f"{o.symbol.split('.')[-1]} {o.offset} "
                       f"{o.volume}手 剩{left} {status}")
        return out

    def _ack_note(self, st: SlotState, o: PendingOrder) -> None:
        """报单发出去 `ORD_ACK_SEC` 秒柜台还没回委托回报，落一行日志（每单一次）。

        `optimistic` 只在柜台真回包时才会被 `BrokerApi._fill_orders()` 覆盖成
        False（它按 `OrderRef` 对 key，和下单那一刻写进去的那行**是同一个**），
        所以「一直是 True」确实等于「柜台从没回过这笔」。这是唯一能回答
        「到底发没发出去」的判据 —— 单纯看 `st.pending` 看不出来。
        """
        if not o.order_id:
            return
        order = self._orders.get(o.order_id) if self._orders is not None else None
        if order is None or not getattr(order, "optimistic", False):
            return
        warned = getattr(self, "_ack_warned", None)
        if warned is None:
            warned = self._ack_warned = set()
        if o.order_id in warned:
            return
        age = time.time() - float(getattr(order, "ts", 0.0) or 0.0)
        if age < ORD_ACK_SEC:
            return
        warned.add(o.order_id)
        msg = (f"{o.symbol} {o.offset} {o.volume} 手（OrderRef={o.order_id}）"
               f"已发出 {age:.0f} 秒，柜台一条委托回报都没有 —— 要么报单没进柜台，"
               f"要么回报没回来。去「账户透视和交易」页核一下这个合约有没有这笔委托")
        if st is self._align_slot:
            self._align_log(msg)
        else:
            self._log(f"{st.title()}：{msg}")
            self._diagw("ORD", f"{st.title()}：{msg}")

    def _cancel_all(self, st: SlotState) -> None:
        if self.api is None:
            st.pending.clear()
            return
        for o in st.pending:
            try:
                order = self._orders.get(o.order_id) if self._orders is not None else None
                if order is not None and getattr(order, "status", "") == "ALIVE":
                    self._cancel(order)
            except Exception:  # noqa: BLE001
                pass
        st.pending.clear()

    # ---- 追单 ----

    def _book(self, st: SlotState, o: PendingOrder, filled: int) -> None:
        """成交回报只记诊断日志，**不回写任何策略状态**（F 方案）。

        用户 2026-11-28 定稿：策略单子发出去就等于理论持仓已经改变、
        `based_target` 已经前移，之后不用管 orderref 的成交回报。成交 / 部分
        成交 / 被拒这些物理事件留在执行层 `_chase` 处理（追单、撤单、拒单计数），
        策略状态不再随它们翻动 —— 这样柜台回报快慢、顺序都不会改变策略行为。

        「一键对齐」的单子不属于任何策略，更不该记进策略状态（会出现 `__align__`
        幽灵持仓），这里一并跳过日志之外的动作。
        """
        filled = int(filled or 0)
        if not filled or st is self._align_slot:
            return
        self._diagw("FILL", f"{st.title()}：{o.symbol} {o.offset} 回报成交 {filled} 手"
                            "（策略状态已在发单时落定，此处只记日志）")

    # F 方案（2026-11-28）：原 `_book_cost()` 已删除 —— 它按成交回报更新台账
    # 均价 `st.cost`，但 F 方案下成交回报不再回写策略状态（策略发单即落定基线），
    # 而 `cost` 既不参与盈亏（`_slot_pnl` 只认理论价 theo_px）也无界面读取点。
    # 留着只会被误用，直接删掉（历史演进见日志 2026-11-28）。

    def _chase(self, st: SlotState) -> None:
        """追单状态机：live →（超时）cancelling →（确认死）重报 → live …

        两个坑，都是「看起来能跑、其实没生效」那种：

        - 撤单之后必须等 `status == "DEAD"` 才重报。旧单还有效的窗口里重报，
          一次信号会变成两倍仓位；
        - 判断「这笔结束了」只能看 `FINISHED`（成交）和**自己撤掉之后**的
          `DEAD`。把 DEAD 一律当成结束，重报那条分支永远走不到 —— 追单就退化
          成「只撤不追」，界面上「最多追 3 次」是个摆设。
        """
        if not st.pending or self._orders is None:
            return
        now = time.time()
        keep: list[PendingOrder] = []
        for o in st.pending:
            order = self._orders.get(o.order_id)
            status = getattr(order, "status", "") if order is not None else ""
            left = int(getattr(order, "volume_left", 0) or 0) if order is not None else 0

            # 「柜台到底有没有这笔单」只有 `optimistic` 能回答。必须在状态机
            # 之前问一句 —— 它卡在 ALIVE 上时，下面所有分支都表现得像「正常在途」
            self._ack_note(st, o)

            # 🔴 2026-12-16 NR 20号胶现场：天勤账户（快期模拟）撤单成功后
            #   `status` 也会翻成 `FINISHED`（不是 CTP 的 `DEAD`），而
            #   `volume_left` 仍是未成交手数。原来只看 `status == "FINISHED"`
            #   就当「全部成交」：`_book(o.volume)` 记一笔假成交、把单子从
            #   `pending` 摘掉，`_chase` 于是只撤了一次就结束 —— 界面上就是
            #   「报单一次、撤单一次」，设置的最多追 5 次一次都没发生。
            #   现在两种终态都按 `volume_left` 算真实成交量；剩下没成交的：
            #     · 自己撤的（phase == "cancelling"）⇒ 进追单重报；
            #     · 不是自己撤的（拒单 / 被交易所撤）⇒ 走拒单计数那条路。
            if status in ("FINISHED", "DEAD"):
                filled = max(0, o.volume - left)
                if filled:
                    self._book(st, o, filled)
                    o.volume -= filled
                orderbook.forget(self._book_key, o.order_id)
                if o.volume <= 0:
                    st.last_action = "已成交"
                    st.rejects = 0
                    st.reject_msg = ""
                    self._arm_sym_gate(o.symbol)
                    continue
                if o.phase != "cancelling":
                    # 不是我们撤的：拒单、涨跌停打回、资金不足……
                    # 只记一笔是不够的 —— `_rebalance` 下一轮照样再发，而 tick
                    # 跟着行情推送一秒能跑十几次，一个注定失败的单会把日志刷爆、
                    # 把主线程拖死。所以计数 + 冷却，连续几次直接停机。
                    why = getattr(order, "last_msg", "") or "未知原因"
                    # 平今平昨判错是**可以自己纠正**的：手数、方向、价格都没问题，
                    # 只是告诉交易所「平哪一边」错了。这里换一边重报一次，
                    # 不占「连续被拒」的次数 —— 否则一次判错就直接停机
                    # （2026-11-19 一键对齐平 sn 今仓，发成 CLOSE 被打回）。
                    if self._flip_offset(st, o, why):
                        keep.append(o)
                        continue
                    st.rejects += 1
                    st.reject_ts = now
                    st.reject_msg = why
                    st.last_action = f"委托被拒（第 {st.rejects} 次）：{why}"
                    self._log(f"{st.title()}：{st.last_action}")
                    if st.rejects >= MAX_REJECTS:
                        st.error = f"连续 {st.rejects} 次被拒，已停机：{why}"
                        st.running = False
                        self._log(f"{st.title()}：{st.error}")
                    self._arm_sym_gate(o.symbol)
                    continue
                # 自己撤的：撤单已确认，剩下的手数按追单设置重报
                if o.retries >= self.chase.retries:
                    st.last_action = f"追单 {o.retries} 次仍未成交，放弃"
                    self._log(f"{st.title()}：{st.last_action}")
                    self._arm_sym_gate(o.symbol)
                    continue
                o.retries += 1
                o.phase = "live"
                o.ts = now
                o.cancel_ts = 0.0
                o.cancel_tries = 0
                price = self._price_at(o.symbol, o.direction, self.chase.ticks * o.retries)
                if self.chase.use_market and o.retries >= self.chase.retries:
                    price = float("nan")     # 天勤用 NaN 表示市价
                try:
                    again = self._order(
                        source=st.title(),
                        symbol=o.symbol, direction=o.direction, offset=o.offset,
                        volume=o.volume, limit_price=price,
                    )
                    if again is None:
                        st.last_action = "今日报单次数已用完，停手"
                        continue
                    o.order_id = self._order_id(again)
                    o.price = price
                    self._arm_sym_gate(o.symbol)
                    # 末次追单可能是市价（`price` 是 NaN），别把「@ nan」写进日志
                    px_txt = "市价" if price != price else f"{price:.2f}"
                    st.last_action = f"追单第 {o.retries} 次 @ {px_txt}"
                    self._log(f"{st.title()}：{st.last_action}")
                except Exception as exc:  # noqa: BLE001
                    st.last_action = f"追单失败：{exc}"
                    continue
                keep.append(o)
                continue

            # 已经撤了、还没确认死。**但不能无限等** —— 见 `CANCEL_GHOST_SEC`：
            # 柜台从没回过这笔单时 `DEAD` 永远不会来，等下去只会把
            # `st.pending` 永久挂住，`align()` 从此把这几个合约判成 busy。
            if o.phase == "cancelling":
                waited = now - float(o.cancel_ts or o.ts or now)
                # `order is None`（查不到这笔委托）和 `optimistic`（那行 ALIVE 是
                # 我们下单时自己填的、柜台一个字都没回）是**唯一**能回答「柜台
                # 到底有没有这笔单」的判据，和 `_ack_note()` 同一套。
                ghost = order is None or bool(getattr(order, "optimistic", False))
                if ghost and waited >= CANCEL_GHOST_SEC:
                    self._ghost(st, o, waited)
                    orderbook.forget(self._book_key, o.order_id)
                    continue                       # 不 keep ⇒ 从在途名单摘掉
                # 柜台确实有这笔单，只是撤单确认慢：隔一会儿重撤一次。
                # 撤单也占额度，所以有冷却、有上限。
                if not ghost and waited >= CANCEL_RETRY_SEC:
                    if o.cancel_tries < CANCEL_MAX_TRIES:
                        o.cancel_tries += 1
                        o.cancel_ts = now
                        if not self._cancel(order):
                            self._diagw("ORD",
                                        f"{o.symbol} 第 {o.cancel_tries} 次撤单没成功"
                                        f"（OrderRef={o.order_id}），继续占着在途名额")
                    elif o.cancel_tries == CANCEL_MAX_TRIES:
                        # 撤到上限还是不确认。**不能摘** —— 这笔单可能真的挂在
                        # 交易所，摘掉 `_rebalance` 会再发一笔，仓位直接翻倍。
                        # 但也不能不吭声：界面会永远显示「有委托在途」，
                        # 没人知道为什么对齐点不动。到这里只喊一次。
                        o.cancel_tries += 1          # 兼作「已经喊过」的标记
                        msg = (f"{o.symbol} {o.offset} {o.volume} 手"
                               f"（OrderRef={o.order_id}）连撤 {CANCEL_MAX_TRIES} 次"
                               "柜台都不确认，仍按在途挂着 —— 去「账户透视和交易」"
                               "页手工确认这笔委托到底还在不在")
                        if st is self._align_slot:
                            self._align_log(msg)
                        else:
                            self._log(f"{st.title()}：{msg}")
                            self._diagw("ORD", f"{st.title()}：{msg}")
                        st.last_action = "有委托撤不掉，仍在等柜台确认"
                keep.append(o)
                continue

            # 成交吃满了但状态还没翻成 FINISHED
            if order is not None and left == 0:
                self._book(st, o, o.volume)
                continue

            # 还活着。关掉追单、或者本来就不追，就一直挂着等它自己成交 ——
            # 这里不能把单子从 pending 里丢掉：丢了 `_rebalance` 会以为没在途，
            # 立刻再发一笔，仓位直接翻倍
            if not self.chase.enabled or self.chase.retries <= 0:
                keep.append(o)
                continue
            if now - o.ts < self.chase.wait_sec:
                keep.append(o)
                continue
            # 🔴 撤单成没成都要留 `cancel_ts`：`cancelling` 相的等待时间是从
            # 「最近一次撤单」算的，不是从下单算的。撤单失败（柜台回「找不到
            # 委托」）也一样翻相 —— 那种单就是幽灵单，靠 `CANCEL_GHOST_SEC` 收尾。
            ok = self._cancel(order) if order is not None else False
            o.phase = "cancelling"
            o.cancel_ts = now
            o.cancel_tries = 1 if ok else 0
            keep.append(o)
        st.pending = keep

    def _ghost(self, st: SlotState, o: PendingOrder, waited: float) -> None:
        """把一笔**柜台从来没有过**的委托从在途名单里摘掉，并把原因说清楚。

        这是 `cancelling` 相唯一的自救出口（2026-11-30）。判据只有一个：撤单
        请求发出去 `CANCEL_GHOST_SEC` 秒，`self._orders.get(o.order_id)` 还是
        查不到，或者那行 `ALIVE` 始终是下单时我们**自己填的**（`optimistic`）。
        两种都说明柜台没这笔单 —— 它不会成交、不会翻 `DEAD`，也就永远不会
        自己离开 `st.pending`。

        🔴 摘掉之后**策略不会自己重发**：F 方案下 `based_target` 在发单那一刻就
        前移了，`delta = target − based_target` 仍是 0。这是对的 —— 那一笔的
        差额留成「理论有仓、账户没仓」，交给监控器显示、由用户点一键对齐补齐。
        反过来说，正因为策略不会重发，摘掉幽灵单**不会**造成仓位翻倍。
        """
        why = ("柜台从没有这笔单的任何回包" if not getattr(o, "cancel_tries", 0)
               else "多次撤单都没成功，柜台不认这笔单")
        msg = (f"{o.symbol} {o.offset} {o.volume} 手（OrderRef={o.order_id}）"
               f"撤单后等了 {waited:.0f} 秒仍未确认、{why} "
               f"—— 判定为幽灵委托，从在途名单摘掉（它不会成交，也不再挡住对齐）")
        if st is self._align_slot:
            self._align_log(msg)
        else:
            self._log(f"{st.title()}：{msg}")
            self._diagw("ORD", f"{st.title()}：{msg}")
        st.last_action = "撤掉一笔柜台不认的幽灵委托"

    def _flip_offset(self, st: SlotState, o: PendingOrder, why: str) -> bool:
        """「平昨仓位不足」这类拒单：把 CLOSE / CLOSETODAY 换一边重报一次。

        上期所（SHFE）和能源中心（INE）把平今、平昨当成**两个指令**分别校验：
        报 CLOSE 而昨仓是 0，整单被 `[51] 平昨仓位不足` 打回；报 CLOSETODAY
        而今天没开过仓，同样打回。手数、方向、价格都是对的，错的只是
        「平哪一边」这一位 —— 换一边重报，成交了平掉的还是同一笔仓。

        只在拒单文案确实指向仓位不足时动手（资金不足、涨跌停之类换了没用），
        且 `o.flipped` 保证只翻一次：两边都说没仓就是真没仓，交给计数 + 停机。

        这是**兜底**，不是正路。正路是 `_split_pos` 拿到对的今昨明细，
        一开始就发对指令（2026-11-19 的根因在 `broker_api._fill_positions`
        把 YdPosition 当昨仓，与持仓表口径不一致）。
        """
        if o.flipped:
            return False
        if o.offset not in ("CLOSE", "CLOSETODAY"):
            return False
        ex = str(o.symbol or "").split(".")[0].upper()
        if ex not in SPLIT_OFFSET_EX:
            return False
        text = str(why or "")
        if not any(k in text for k in ("仓位不足", "持仓不足", "可平", "平昨", "平今")):
            return False
        price = self._price_at(o.symbol, o.direction)
        if not price or price != price:      # NaN：盘口还没来，等下一轮
            return False
        want = "CLOSETODAY" if o.offset == "CLOSE" else "CLOSE"
        try:
            again = self._order(
                source=st.title(),
                symbol=o.symbol, direction=o.direction, offset=want,
                volume=o.volume, limit_price=price,
            )
        except Exception as exc:  # noqa: BLE001
            st.last_action = f"换平今平昨重报失败：{exc}"
            return False
        if again is None:
            return False                     # 额度用完，交给上层按「报单到顶」处理
        o.offset = want
        o.flipped = True
        o.order_id = self._order_id(again)
        o.price = price
        o.phase = "live"
        o.ts = time.time()
        st.last_action = (
            f"平今平昨对不上（{text}），改 {want} 重报 {o.volume} 手 @ {price:.2f}")
        self._log(f"{st.title()}：{st.last_action}")
        return True

    # ---- 监控器 ----

    def theoretical(self) -> dict[str, int]:
        """按合约汇总策略的**理论净仓**。同一个品种被多个策略持有时取和。

        2026-11-28 用户定稿：「只用 target 来做为理论持仓」—— 这里就按
        `_theo_qty()`（= `target`）汇总，和策略表「理论」列、盈亏、一键对齐
        全部同一个数。以前分叉过：监控器按 `target`、策略表按另一套 held，
        结果「一键对齐没有读出来这个多品种模型的持仓」（2026-11-24 用户报），
        融航 `sbbox多品种波段1h 基本面空` 7 条腿里只有 AL 出现过。

        换月留下的老合约（`retired`）先占一个 0 行：它仍归这条策略管，不算
        进 `managed` 的话一键对齐会绕开它，仓位就永远挂在那儿。

        ⚠️ 对齐口径 = 「策略认为该持多少」，和下单路径**不是**一回事：K 线内
        那族的入场仍要等触发价（`_rebalance` 按 `target − based_target` 发单，
        没触发时两者相等，一手不发）。对齐是用户显式点、看过确认框的动作。
        """
        out: dict[str, int] = {}
        for st in self._slots.values():
            if not st.running:
                continue
            for sym in st.retired:
                out.setdefault(sym, 0)
            if st.underlying:
                out[st.underlying] = out.get(st.underlying, 0) + self._theo_qty(st)
        return out

    def _theo_pending(self) -> set[str]:
        """恒为空集 —— 保留接口只为兼容监控器的 `theo_only` 字段。

        它过去标的是「理论有仓、但 `target` 还是 0（K 线内还没触发）」那种腿。
        2026-11-28 把理论仓与 `target` 合成一个数之后，这种腿不再存在：
        加载首轮 `_seed_theo()` 就把回测末态写进 `target`，没触发过的腿也
        直接显示该持多少手。对齐下去补开的那几行仍会出现在不一致表里，
        只是不再需要单独一句「这是按市价补开」的提示。
        """
        return set()

    def _pos_live(self) -> bool:
        """账户持仓到底**读到手里**没有 —— 「账户真没仓」≠「柜台一条都没回」。

        🔴 为什么要单独一个判据（2026-11-23 融航）：用户账户里明明有 6 个合约的
        持仓，组合页的监控器却写「账户仓位与策略理论持仓一致」。比对没算错，是
        这条连接**一条持仓回调都没收到** —— `_pos` 是个空字典，而 `mismatch()`
        的合约集合是「理论持仓 ∪ `_pos` 里有的合约」，两边都空，集合就是空的，
        于是「一个不一致都没有」。

        空字典本来有两种含义，早先被混成了一种：

          - 账户真没仓     → 可以报「一致」
          - 柜台没回 / 被拒 → 只能说「还没读到」；`align()` 更不能拿它去算差额
                            （会以为账户是空的，把整个理论仓位重新开一遍）

        判据放在账户接口那一侧（`BrokerApi.positions_ready()`），因为交易页和
        组合页是**同一个账户的两个会话**，一条读到了不代表另一条读到了。
        """
        if self._pos is None:
            return False
        ready = getattr(self.api, "positions_ready", None)
        if ready is None:
            # 天勤：`get_position()` 是活引用，登上去了就在，没有「还没到」这个状态
            return True
        try:
            return bool(ready())
        except Exception:  # noqa: BLE001
            return True                  # 判不了就别拦着用户

    def _pos_note(self) -> None:
        """持仓一直读不回来时往 `live.log` 写一行 `[POS]`，把柜台那边的情况带上。

        界面这时候只会写「还没同步」，用户没法判断是「再等几秒」还是要去找中台
        开通查询权限。日志里必须有：发过多少拍查询、`positions_loaded`、柜台最后
        一句错话、`_pos` 里几个合约 —— 否则下次还是只能靠猜（见 `POS_LOG_SEC`）。
        """
        now = time.time()
        # 没接账户（收盘后登出、只算信号）是**正常**状态，不是「读不到」——
        # 不区分的话，登出 30 秒后就会冒出一行「持仓没从柜台读到」，纯噪音
        if self.api is None or self._pos_live():
            self._pos_blind_at = 0.0
            self._pos_warned = 0.0
            return
        # 这两个字段同样要 `getattr` 兜：自检里常用 `__new__` 造精简桩，
        # 而 `snapshot()`（进而 `mismatch()`）是 0.4 秒一次的实盘主路径
        since = getattr(self, "_pos_blind_at", 0.0)
        if not since:
            self._pos_blind_at = since = now
        warned = getattr(self, "_pos_warned", 0.0)
        # 第一次等够 `POS_LOG_SEC` 才说话，之后每 4 倍时长再提一次（别刷屏）
        if now - since < POS_LOG_SEC or (warned and now - warned < POS_LOG_SEC * 4):
            return
        self._pos_warned = now
        hub = getattr(self.api, "hub", None)
        trader = getattr(hub, "trader", None)
        err = (getattr(self.api, "last_error", "")
               or getattr(hub, "last_error", "") or "（柜台没有报错）")
        # `_book_key` 是个 property（要读 `self.spec`），精简桩上可能取不到；
        # 诊断代码绝不能把 snapshot() 这条主路径带崩
        try:
            who = self._book_key
        except Exception:  # noqa: BLE001
            who = ""
        # 资金那边的占用保证金是**独立证据**：仓位一条都没读到、保证金却大于 0，
        # 那就不是「账户没仓」，而是「柜台没把持仓给我们」—— 这两种情况在
        # `_pos` 上长得一模一样，只有对一下资金才分得开
        acct = getattr(trader, "account", None) or {}
        try:
            margin = float(acct.get("margin") or 0.0)
        except Exception:  # noqa: BLE001
            margin = 0.0
        hint = ("（占用保证金 %.0f 却一条持仓都没读到 —— 这不是「没仓」，"
                "是柜台没把持仓给这条连接）" % margin) if margin > 0 else ""
        # 有一轮收到了半截 / 有几轮有开头没结尾（柜台丢包）。这两个数只在这里
        # 才有意义：`positions` 现在**只存收全的整轮**，所以「少一个合约」不可能
        # 再是半份表造成的，只可能是柜台这轮真没给（或查询被丢了）
        partial = "、正在收一轮（还没收全）" if getattr(trader, "_pos_stage", None) is not None else ""
        dropped = int(getattr(trader, "_pos_dropped", 0) or 0)
        self._diagw("POS", (
            f"{who} 的持仓已经 {now - since:.0f} 秒没从柜台读到："
            f"发过 {int(getattr(hub, '_pos_try', 0) or 0)} 拍持仓查询、"
            f"positions_loaded={bool(getattr(trader, 'positions_loaded', False))}、"
            f"最近一轮回包 {int(getattr(trader, '_pos_rows', -1) or 0)} 行、"
            f"_pos 里 {len(self._pos or {})} 个合约、"
            f"丢包 {dropped} 轮{partial}"
            f" ｜ 柜台最后一句：{err}{hint}"
            " ｜ 只要还在这个状态，界面上所有「一致」都不作数"
            "（不是比对算错，是一条持仓都没读到）"))

    def mismatch(self, fresh: bool = False) -> list[dict]:
        """理论持仓与实际持仓不一致的合约。

        `managed` 表示这个合约上有**正在运行**的策略。为 False 的多半是「策略停了
        但仓位还留着」，或者是用户手工开的仓。界面靠这个标记把两类分开显示 ——
        前者是策略自己没跟上，后者得先让人看清楚再动。

        **比对的是两条腿，不是净仓。** 策略理论仓位是个净数（`theoretical()`
        从 target 汇总，正多负空），
        落成目标只能是「只多」或「只空」：`target>0 → (target, 0)`。账户那边
        多空可以同时非零（锁仓），净仓会把它压成 0 —— 早先只看净仓，于是
        「多 4 空 4」被判成「没有仓」，既不上报也平不掉。现在按
        `(多, 空) == (目标多, 目标空)` 判，锁仓一定会露出来。

        结果缓存 `MISMATCH_GAP` 秒：快照 0.4 秒推一次，每次都重算纯属空转。
        `fresh=True` 绕过缓存 —— 真正要下单（`align()`）时必须用当下的持仓，
        拿 5 秒前的旧数去补仓，补出来的量就是错的。

        🔴 **返回空表不等于「一致」**。这个函数只回答「按我知道的持仓，哪几个
        对不上」；「我知道的持仓」是否可信，由 `_pos_live()` 单独回答：

          - `_pos` 还没拿到（`None`）        → 空表是「不知道」
          - 柜台一条持仓回调都没回来（空字典）→ 空表还是「不知道」

        两种情况下 `keys` 都会是空的（理论持仓空 + `_pos` 空），一行都不产出。
        所以界面必须按 `pos_synced` 分开说，`align()` 也必须自己再拦一道 ——
        2026-11-23 融航就是拿这张空表报了「账户仓位与策略理论持仓一致」，
        而账户里实际有 6 个合约的仓。
        """
        now = time.time()
        if not fresh and now - self._mm_ts < MISMATCH_GAP:
            # 给副本。界面拿到的 list 会被到处传，别让它改到缓存里的 dict。
            return [dict(r) for r in self._mm_cache]
        theo = self.theoretical()
        # 「理论有仓、实盘还没触发过」的合约：只用来给界面补一句话，
        # 不参与差额（差额一律是 target − actual）
        pending = self._theo_pending()
        keys = set(theo)
        if self._pos is not None:
            for sym in list(self._pos):
                if any(self._side_pair(sym)):
                    keys.add(sym)
        out = []
        for sym in sorted(keys):
            want = int(theo.get(sym, 0))
            have = self._net_pos(sym)
            a_long, a_short = self._side_pair(sym)
            # 目标落成两条腿。want 是净数，只能占一边
            t_long, t_short = (want, 0) if want > 0 else (0, -want)
            if (a_long, a_short) == (t_long, t_short):
                continue
            out.append({
                "symbol": sym, "target": want, "actual": have,
                "delta": want - have, "managed": sym in theo,
                "t_long": t_long, "t_short": t_short,
                "a_long": a_long, "a_short": a_short,
                # 多空双开。界面据此把「账户实际」写成 `0（多4 空4）`，
                # 否则一行 `0 / 0 / +0` 摆在那里，谁都不知道要动什么
                "locked": bool(a_long and a_short),
                # 「理论仓来自回测口径、实盘从没触发过」⇒ 对齐会市价补开
                "theo_only": sym in pending,
            })
        self._mm_cache = out
        self._mm_ts = now
        self._mm_note(out)
        return [dict(r) for r in out]

    def _mm_note(self, rows: list[dict]) -> None:
        """不一致**一直**存在时落一行 `[MM]`，把账户接口的原始读数记下来。

        🔴 为什么要（2026-11-23）：监控器一直写着「`T2612` 账户 -2、平空2」，
        而账户其实早就平了、交易页的持仓表里连这个合约都没有。日志里只有
        `[ALIGN]` 行，没有任何「此刻 `_pos` 里是什么」的记录 —— 到底是活引用
        断了（读到一份冻住的旧数），还是今昨仓被叠了一遍，只能猜。

        只在**连续** `MM_LOG_SEC` 秒都一样的时候写一次，合约恢复一致就把记录
        清掉：界面每 2 秒算一次，不设门槛会把 `live.log` 刷满。
        """
        now = time.time()
        # 这三个容器用 `getattr` 兜一下：单元测试里常用
        # `PortfolioRunner.__new__` 造一个只有几个字段的桩，直接 `self._mm_since`
        # 会抛 AttributeError —— 而 `mismatch()` 在实盘是 0.4 秒一次的路径，
        # 诊断代码把主流程带崩是最不能接受的一种崩法
        since_map = getattr(self, "_mm_since", None)
        if since_map is None:
            since_map = self._mm_since = {}
        logged = getattr(self, "_mm_logged", None)
        if logged is None:
            logged = self._mm_logged = set()
        live = set()
        for r in rows:
            sym = str(r.get("symbol") or "")
            if not sym:
                continue
            live.add(sym)
            since = since_map.setdefault(sym, now)
            if sym in logged or now - since < MM_LOG_SEC:
                continue
            logged.add(sym)
            self._diagw("MM", (
                f"{sym} 已经不一致 {now - since:.0f} 秒：目标 {int(r['target']):+d}"
                f"（多{int(r.get('t_long') or 0)} 空{int(r.get('t_short') or 0)}）"
                f" 账户 净{int(r['actual']):+d}"
                f"（多{int(r.get('a_long') or 0)} 空{int(r.get('a_short') or 0)}）"
                f" ｜ 账户接口原始读数：{self._pos_raw(sym)}"
                " ｜ 一直不动就是这个合约的持仓没读对（不是「对齐没生效」）"))
        for sym in list(since_map):
            if sym not in live:
                since_map.pop(sym, None)
                logged.discard(sym)

    def align(self, close_orphans: bool = True,
              rows: list[dict] | None = None) -> int:
        """把账户仓位调成和策略列表完全一致。返回下发的委托数。

        - 托管合约（有策略在跑）：补到理论净仓，多了减、少了加
        - 未托管合约（没有策略在管）：`close_orphans=True` 时平到 0
        - **锁仓（多空双开）**：两条腿各自减到目标，见 `_send_row`
        - `rows`：**确认框里给用户看过的那几行**。传了就只在这几个合约上动作，
          而且账户持仓必须还和框里写的一样。

        第二类是「策略停掉之后留下的仓」和「手工开的仓」。默认平掉是因为
        用户对这个按钮的预期就是「一键把账户摆成策略列表的样子」；但这是
        真金白银，调用方必须先确认过再调，别在启动流程里顺手带上。

        🔴 **为什么要有 `rows`**（2026-11-20 那次）：确认框是用界面缓存的那份
        `mismatch` 拼的，而这里又自己算了一遍 `mismatch(fresh=True)`。两份数据
        一旦不同步，用户确认的是「2 个合约 · 平空4 / 平多2」，实际发出去的却是
        另一批，还多了一个框里没出现过的合约。所以：

          - **合约集合**以确认框为准，框里没有的一笔都不发；
          - **持仓基数**也必须对得上，`多/空` 两条腿和框里不一样就跳过这个
            合约并写明原因 —— 换个基数去算，会把「平空4」算成「开空2」；
          - 量仍然按当下持仓差多少平多少（`_send_row` 只许平、不许反手开）。

        **一次点击只发一轮**。单子记进 `_align_slot.pending`，之后由 `_chase`
        负责追价 / 撤单 / 重报，追完为止；期间 `_rebalance` 全体让路。上一轮
        还没落地时再点直接忽略 —— 否则「仓位还没变 → 判定没对齐 → 再发一遍」
        会变成一个每秒十几次的死循环。
        """
        if self.api is None:
            self._align_log("对齐没有发出委托：账户没有接进来（只算信号不下单）")
            return 0
        if not self._pos_live():
            # 持仓还没同步就发单，等于拿着「账户是空的」去算差额 —— 会把
            # 整个理论仓位重新开一遍。宁可让用户再点一次。
            # 🔴 判据用 `_pos_live()` 而不是 `self._pos is None`：柜台一条持仓
            # 回调都没回来时，`_pos` 是个**空字典**（不是 None），拿它算差额
            # 和「账户真的空仓」得到的结果一模一样（2026-11-23 融航）
            self._align_log(
                "账户持仓还没从柜台读回来，这会儿对齐会把仓位重开一遍，等几秒再点")
            return 0
        if self._align_slot.pending:
            self._align_log("上一轮对齐还没落地，等它成交或撤掉再点")
            return 0
        now = time.time()
        if now - self._align_ts < ALIGN_GAP:
            self._align_log(f"对齐刚点过，{ALIGN_GAP:.0f} 秒内不重复下发")
            return 0
        self._align_ts = now
        self._align_slot.rejects = 0
        self._align_slot.reject_msg = ""
        self._align_slot.last_action = ""
        wanted = None
        if rows is not None:
            wanted = {str(r.get("symbol")): (int(r.get("a_long") or 0),
                                            int(r.get("a_short") or 0))
                      for r in rows}
        n = 0
        skipped, stale, busy = [], [], []
        # 🔴 G 方案（2026-11-28）：一键对齐是**账户层面**的手动修复，和策略状态
        # 无关 —— 不再摆 target / based_target（`_sync_after_align` 已删）。策略
        # 的 based_target 只由自己的发单落定（F 方案），对齐动的是账户。
        for row in self.mismatch(fresh=True):
            sym = row["symbol"]
            pair = (int(row.get("a_long") or 0), int(row.get("a_short") or 0))
            if wanted is not None:
                if sym not in wanted:
                    # 确认框里没有它：多半是刚冒出来的未托管仓。绝不能顺手平掉
                    skipped.append(sym)
                    continue
                if pair != wanted[sym]:
                    stale.append(f"{sym}（确认时 {wanted[sym][0]}多/{wanted[sym][1]}空，"
                                 f"现在 {pair[0]}多/{pair[1]}空）")
                    continue
            if not row["managed"] and not close_orphans:
                continue
            # 这个合约上还有策略自己的委托在途。账户下一秒就会变，这时候按
            # 「账户现在没有」去补差额，就是把同一笔仓开两遍 —— 而且策略那笔
            # 成交后账本才算数，两边各开一半，谁都对不上。等它落地，几秒后
            # 再点一次就行。
            #
            # 🔴 这条是「理论仓改走 `_theo_qty`」带来的新敞口：以前只有真触发过
            # 的腿才有 `target`，那种腿本来就有单在飞；现在从没触发过的腿也算
            # 理论仓，而它的单可能是刚刚才报出去的。
            if any(st.pending and sym == st.underlying
                   for st in self._slots.values()):
                busy.append(sym)
                continue
            self._align_log(
                f"对齐 {sym}：目标 {int(row['target']):+d} 手"
                f"（多{int(row.get('t_long') or 0)} 空{int(row.get('t_short') or 0)}）"
                f" 账户 净{int(row['actual']):+d}"
                f"（多{pair[0]} 空{pair[1]}） 差额 {int(row['delta']):+d}"
                f"{self._pos_detail(sym)}")
            sent = self._send_row(self._align_slot, row)
            # 🔴 G 方案：对齐发单后**不碰策略状态**。成交/撤单由 `_chase` 在
            # `_align_slot` 上管理；策略的 target / based_target 继续按自己的信号
            # 走，两边完全独立。对齐就算没成交，也不会污染任何策略账本。
            if not sent:
                # 这笔一笔都没发出去。原因（等盘口 / 明细未就绪 / 非交易时段 /
                # 可平量不够）写在 `last_action` 里，**必须逐个落日志** ——
                # 以前只在「整轮一笔都没发」时才 echo 一次，于是「监控器上 10 个
                # 合约、委托框里只有 5 笔」在日志里完全看不出另外几个为什么不动，
                # 用户只能反复点（2026-11-23 报的「发出的委托单很少」）。
                self._align_log(
                    f"对齐 {sym} 没发出去："
                    f"{self._align_slot.last_action or '没有需要动的腿'}")
            n += sent
        if skipped:
            self._align_log("对齐跳过（确认框里没有这几个合约）："
                            + "、".join(skipped[:8]) + ("…" if len(skipped) > 8 else ""))
        if stale:
            self._align_log("对齐跳过（持仓在点确认之后变了，换个基数会把平仓算成开仓）："
                            + "、".join(stale[:6]) + ("…" if len(stale) > 6 else "")
                            + "　—— 看清楚了再点一次")
        if busy:
            self._align_log("对齐跳过（这几个合约上还有策略自己的委托在途，"
                            "等成交或撤掉再点）："
                            + "、".join(busy[:8]) + ("…" if len(busy) > 8 else ""))
        if n:
            self._align_log(f"对齐已下发 {n} 笔，剩下的交给追单")
        else:
            # 一笔都没发时**必须说话**。以前这里静默返回 0，用户点了按钮看不到
            # 任何反应，只能猜「是不是平今平昨写错了」—— 实际多半是收盘/午休、
            # 冷门合约没有盘口，或者本轮已经有单在途。
            #
            # 🔴 但不能用 `last_action or '没有需要调整的仓位'` 兜底（2026-11-30）：
            # 全部合约都被 busy / stale / skipped 跳过时 `last_action` 是空串，
            # 于是日志上「这几个合约上还有策略自己的委托在途」下面紧跟着
            # 「对齐没有发出委托：没有需要调整的仓位」—— 用户看到的两句互相
            # 打架，还以为监控器在骗人。**真实原因逐条列出来**，一条都没有才
            # 允许说「没需要调整的仓位」。
            reasons = []
            if busy:
                reasons.append(f"{len(busy)} 个合约上还有策略自己的委托在途"
                               "（等成交或撤掉再点）")
            if stale:
                reasons.append(f"{len(stale)} 个合约的持仓在点确认之后变了"
                               "（看清楚了再点一次）")
            if skipped:
                reasons.append(f"{len(skipped)} 个合约不在确认框里（不顺手动它们）")
            if not reasons:
                reasons.append(self._align_slot.last_action or "没有需要调整的仓位")
            self._align_log("对齐没有发出委托：" + "；".join(reasons))
        return n

    def _align_log(self, msg: str) -> None:
        """对齐的每一步都要留痕 —— 只进界面日志等于没有。

        界面日志在内存里，关窗就没了；而「对齐到底发了什么、为什么没发」恰恰是
        事后才问的（2026-11-20 那次就只剩截图）。所以除界面外再写一行 `[ALIGN]`
        到 `live.log`。
        """
        self._log(msg)
        self._diagw("ALIGN", msg)

    def _send_row(self, st: SlotState, row: dict) -> int:
        """按「多边 / 空边」各发一笔，返回发出的笔数。

        净额口径表达不了锁仓：多 4 空 4、目标 0，`delta` 算出来是 0，
        `_send(st, sym, 0)` 一笔都不发 —— 这正是 2026-11-11 那三笔平不掉的原因。

        两条边都要减的时候拆成两笔：SELL 平多、BUY 平空。它们各自只动自己那一
        侧（`_send` 按方向反推可平量），互不占用额度，所以同时发是安全的；
        不像「先平后开」，那样第二笔会把第一笔还没成交的量重复算进可平量，
        发出去就是超量平仓、被交易所打回。
        """
        sym = row["symbol"]
        a_long = int(row.get("a_long") or 0)
        a_short = int(row.get("a_short") or 0)
        t_long = int(row.get("t_long") or 0)
        t_short = int(row.get("t_short") or 0)
        close_long = max(0, a_long - t_long)      # 要 SELL 平掉的多头
        close_short = max(0, a_short - t_short)   # 要 BUY 平掉的空头

        # 🔴 「本意是平」就必须在账户上查到那么多可平量，查不到**不许开反向仓**。
        #
        # 这是 2026-11-20 那次「一键对齐点确定后发出去的是反方向的开仓」的直接
        # 闸门。`_legs()` 在 `have == 0` 时会把整笔当 OPEN 发出去：想平 2 手多，
        # 账户那一刻读不到多头（刚成交、刚对齐过一轮），就变成「开 2 手空」——
        # 方向反了、仓位还多了一倍，而且界面上的委托看起来完全正常。
        # `_rebalance()` 早就有这道闸（见 `_legs()` 里按账户净仓拆开平那段），
        # 一键对齐这条路径漏了。
        for side, want, cn in (("long", close_long, "多"),
                               ("short", close_short, "空")):
            if want and self._side_pos(sym, side) < want:
                st.last_action = (
                    f"{sym} 本意平{cn}{want} 手，账户只查到 "
                    f"{self._side_pos(sym, side)} 手（持仓快照还没跟上）"
                    "—— 不发反向开仓，等下一轮")
                self._align_log(f"{st.title()}：{st.last_action}")
                return 0

        if close_long and close_short:
            n = self._send(st, sym, -close_long, closeable=close_long)   # SELL 平多
            n += self._send(st, sym, close_short, closeable=close_short)  # BUY 平空
            if n:
                st.last_action = f"平锁仓：卖 {close_long} + 买 {close_short} 手"
            return n
        # `closeable` 一定要给：不给的话 `_legs` 按账户口径算可平量，而账户里
        # 还有别的策略的仓 —— 一笔「平自己 2 手」会变成「平账户 9 手」。
        delta = int(row["delta"])
        closed = min(close_long + close_short, abs(delta))
        return self._send(st, sym, delta, closeable=closed)

    # G 方案（2026-11-28）：原 `_sync_after_align()`（发单后摆 target/基线）
    # 与 `_resync_books()`（撤单后按账户回摆策略仓）已删除。理由：一键对齐是
    # **账户层面**的手动修复，和策略状态无法关联 —— 策略的 target 与
    # based_target 只由自己的信号与发单（F 方案）决定，对齐动的是账户仓位，
    # 两边互不回写。历史演进见工作日志 2026-11-28。

    # ---- 给界面看的实时 K 线 ----

    def bars_of(self, sid: str) -> pd.DataFrame | None:
        """某个策略当前订阅着的 K 线，含正在走的那根。没有就返回 None。

        组合页原来只画本地库里的历史 —— 打开一看停在几天前，用户会以为策略
        没在跟行情。引擎这边本来就是实时的，缺的只是一个把它交出去的通道。
        """
        st = self._slots.get(sid)
        if st is None:
            return None
        kl = self._klines.get(self._skey(st.cfg))
        if kl is None or not len(kl):
            return None
        try:
            df = bars_from_serial(kl, st.cfg.period)
            n = tqdata.PERIODS.get(st.cfg.period, (st.cfg.period, 1))[1]
            return tqdata.resample(df, n)
        except Exception:  # noqa: BLE001
            return None

    def want_bars(self, sids: list[str]) -> None:
        """下一份快照里带上这些策略的实时 K 线。

        不做成「每份快照都带」：3000 行转 DataFrame 要几毫秒，0.4 秒一次、
        账户里还有好几个策略，等于白烧。界面看 K 线是 5 秒一次的事。
        """
        self._want = list(sids or [])

    # ---- 快照 ----

    def _group_slots(self, pnl: dict | None = None) -> list[dict]:
        """多品种策略在列表里那一行：把 N 个子槽位汇成一条。

        没有这一行，界面上就找不到这条策略（子槽位的 sid 是 `父#品种`）。

        目标仓这里写 `None`（界面显示「—」），**这是用户 11-17 15:43 明确要求的
        口径**：19 个品种各有一个目标，加起来没有金融含义（一手对应的价值差几十
        倍），逐合约的目标在右下监控器里列。这条策略「有没有仓」用 `action` 回答
        —— 写成「19 个品种：5 个有仓」，比一个 0 或一个「—」清楚。
        别再往这里塞 `tgt_long`/`tgt_short` 之类的合计（那套已经被回滚过）。

        **盈亏是例外，可以合计**：金额是可加的（每个品种已经按自己的手数 ×
        乘数折成元），加起来就是「这条多品种策略今天一共赚了多少」。价格不行
        —— 19 个品种没有一个共同的价，写 `None`，让界面显示「—」。
        """
        pnl = pnl or {}
        out = []
        for pid, kids in self._groups.items():
            rows = [self._slots[k] for k in kids if k in self._slots]
            if not rows:
                continue
            cfg = self._parents.get(pid) or rows[0].cfg
            n_pos = sum(1 for r in rows if r.target)
            n_err = sum(1 for r in rows if r.error)
            running = any(r.running for r in rows)
            err = next((r.error for r in rows if r.error), "")
            action = f"{len(rows)} 个品种：{n_pos} 个有仓"
            if n_err:
                action += f"，{n_err} 个出错"
            # 汇总子槽位的盈亏。**只要有一个算不出来就整体不写**：拿部分品种
            # 的和当合计，用户会以为「只有这几十块」，比显示「—」更容易误判
            #
            # 🔴 当日盈亏**只合计一个交易日**（2026-11-29 用户）：有夜盘品种周五
            # 夜盘的末根属于**下周一**（`_asof_td`），无夜盘品种的末根属于**周五**
            # ⇒ 混着加就是「周五的钱 + 下周一第一小时的钱」，两天的行情记进一个
            # 数字。基准取**最晚**那天（= 有夜盘那条腿），更早的腿不计入当日，
            # 它们自己那一行照旧显示自己的当日盈亏。
            day_sum = pos_sum = 0.0
            bad = []
            days = []            # (as-of 交易日, 品种, 当日盈亏)
            for r in rows:
                _px, d, p, note = pnl.get(r.cfg.sid, (0.0, 0.0, 0.0, ""))
                if d != d or p != p:
                    bad.append(r.cfg.symbol)
                    continue
                days.append((str(self._asof_td(r)), r.cfg.symbol, float(d)))
                pos_sum += float(p)
                if note:
                    bad.append(r.cfg.symbol)
            day_td = max((t for t, _s, _d in days), default="")
            off = []
            for t, sym, d in days:
                if not day_td or not t or t == day_td:
                    day_sum += d
                else:
                    off.append(f"{sym}（{t}）")
            note = (f"{len(bad)} 个品种算不全（缺价 / 缺乘数）："
                    + "、".join(bad[:6]) + ("…" if len(bad) > 6 else "")) if bad else ""
            if off:
                note = (note + "；" if note else "") + (
                    f"{len(off)} 个品种的最后交易日早于 {day_td}，当日盈亏未计入"
                    "本行合计（持仓盈亏仍计）：" + "、".join(off[:6])
                    + ("…" if len(off) > 6 else ""))
            out.append({
                "sid": pid,
                "title": cfg.title(),
                "key": "",
                "period": cfg.period,
                "strategy": cfg.strategy_label(),
                "volume": cfg.volume,
                "sizing": cfg.sizing,
                "size_text": cfg.size_text(),
                "lots": 0,
                "running": running,
                "signal": 0,
                "target": None,          # 没有「一个」目标仓
                "underlying": "",
                # 多品种没有「一个价」；盈亏是合计（见上一段）
                "price": None,
                "day_pnl": float(day_sum),
                "day_td": day_td,
                # 多品种父行的 `day_td` 本来就是各腿 `_asof_td` 的最晚值
                # （不收 `day_extra`），所以两者相同 —— 补上是为了让
                # `market_day()` 统一走 `asof_td`
                "asof_td": day_td,
                "pos_pnl": float(pos_sum),
                "pnl_note": note,
                # 一个都没跑起来才把错误顶到这一行；部分失败写进 action，
                # 免得 18/19 个品种正常、界面上却是红字「错误」
                "error": err if (n_err and not running) else "",
                "action": action,
                "retired": [],
                "group": "",
                "multi": len(rows),
                "ml_wait": any((not r.ml_ready and r.running) for r in rows),
                "ml_age": max((float(r.ml_age or 0) for r in rows), default=0.0),
                # 多品种时取「最严重」的那个原因：只要有一个品种永远算不出来，
                # 整条策略就等下去 —— 得让用户看到那个真实原因。
                "ml_why": next((r.ml_why for r in rows
                                if r.ml_why and r.ml_why != "retrain"), "") or (
                    "retrain" if any((not r.ml_ready and r.running
                                      and r.ml_why == "retrain") for r in rows) else ""),
            })
        return out

    def _log_errors(self) -> None:
        """把槽位错误**落一次盘**（GUI 那份日志只在内存里，关窗就没了）。

        表格「错误」那一格只有 tooltip 一句话，事后想查是启动校验拦下的、还是
        tick 里抛的，盘上没有任何记录 —— 只能说「不知道」。同一条错误只记一次，
        否则每 0.4 秒一份快照会刷满 `live.log`。
        """
        for st in self._slots.values():
            if not st.error:
                continue
            key = (st.cfg.sid, st.error)
            if key in self._err_logged:
                continue
            self._err_logged.add(key)
            self._diagw("LIVE", f"{st.title()}：{st.error}")

    def snapshot(self) -> dict:
        self._log_errors()
        self._pos_note()
        # 取一次就清掉。没清的话界面关掉 K 线之后，这份开销还每份快照都付
        want, self._want = self._want, []
        # 盈亏每个槽位只算一次：多品种的父行要按子槽位汇总，直接读这里的结果，
        # 否则 27 个品种就要取 54 遍盘口
        pnl = {sid: self._slot_pnl(st) for sid, st in self._slots.items()}
        slots = []
        for st in self._slots.values():
            px, day, pos, note = pnl[st.cfg.sid]
            slots.append({
                "sid": st.cfg.sid,
                "title": st.title(),
                "key": st.cfg.key(),
                "period": st.cfg.period,
                "strategy": st.cfg.strategy_label(),
                "volume": st.cfg.volume,
                "sizing": st.cfg.sizing,
                "size_text": st.cfg.size_text(),
                "lots": st.lots,
                "running": st.running,
                "signal": st.signal,
                "target": st.target,
                # 「理论持仓」——界面「理论」列和两个盈亏列按它算。
                # 大多数策略 `theo == target`；K 线内那一族不一样：`target` 是
                # 下单目标（没触发就是 0），`theo` 才是策略口径该持多少
                "theo": self._theo_qty(st),
                "underlying": st.underlying,
                # 品种价格 / 当日盈亏 / 持仓盈亏。NaN 一律转 None —— 界面拿
                # 「不知道」显示成「—」，不能显示成 0（0 会被读成「不赚不亏」）
                "price": px if px == px and px > 0 else None,
                "day_pnl": None if day != day else float(day),
                # 🔴 这一格「当日盈亏」是**哪个交易日**的（`_day_td`：策略最后
                # 一根 K 线所属的交易日，与最近一笔平仓成交日取较晚）。
                # 界面的「合计」要靠它筛：有夜盘品种周五夜盘的末根属于**下周一**，
                # 无夜盘品种的末根属于**周五**，两条腿的「当日」差一天，混在一起
                # 加就是两天的钱（2026-11-29 用户）。
                "day_td": self._day_td(st),
                # 「市场走到哪天」只看行情：策略最后一根 K 线所属交易日，**不含**
                # 平仓成交日（见 `market_day()` 的说明）。没有 K 线的策略给空串
                # —— `_asof_td()` 的空值兜底是「此刻的交易日」，21:00 之后是次日，
                # 拿它当市场日会把整页提前归零（`_has_bars` 的注释）
                "asof_td": self._asof_td(st) if self._has_bars(st) else "",
                "pos_pnl": None if pos != pos else float(pos),
                "pnl_note": note,
                "error": st.error,
                "action": st.last_action,
                # 当日最后一笔交易是「开」还是「平」（2026-12-11 用户：
                # 「策略列表的名称这边，如果当天有开仓或者平仓交易的，最后一笔是
                # 开仓则标绿色，最后一笔是平仓则标橙色，一眼提示当天哪些策略有
                # 交易、而且是开还是平」）。没有交易给空串。
                "last_trade": self._today_trade_from_frame(st),
                "retired": list(st.retired),
                "group": self._child_of.get(st.cfg.sid, ""),
                "ml_wait": bool(not st.ml_ready and st.running),
                "ml_age": float(st.ml_age or 0.0),
                "ml_why": str(st.ml_why or ""),
                "cross_w": float(getattr(st, "cross_w", 0.0) or 0.0),
                # K 线内那一族：界面要能看到「这一根的触发价 / 止损挂在哪」，
                # 否则用户只知道「有仓」，不知道离被打掉还有多远
                "intrabar": bool(self._ib_on(st)),
                "ib_entry_long": (None if st.ib_entry_long != st.ib_entry_long
                                  else float(st.ib_entry_long)),
                "ib_entry_short": (None if st.ib_entry_short != st.ib_entry_short
                                   else float(st.ib_entry_short)),
                "ib_stop": None if st.ib_stop != st.ib_stop else float(st.ib_stop),
            })
        slots.extend(self._group_slots(pnl))
        return {
            "connected": self.alive,
            "error": self.last_error,
            "account": self._book_key,
            # 🔴 **账户登录**（≠ 行情）。`alive` 看的是 feed，账户登出了策略照样跑；
            # 一键对齐必须看这一个：没登账户时发单只是空转（`align()` 直接
            # 返回 0），界面得先把这些账户排除掉，别让用户以为点过了就平完了
            "account_ready": self.api is not None,
            # 「账户没有」有两种：用户自己登出了（要尊重），和它压根没接上
            # （启动时接入失败 / 账户在交易页重新登录过）。后者界面「刷新」
            # 应当真的去接一次，而不是把空引用再挂一遍装作刷新过了
            # `getattr` 兜一下：自检里常用 `__new__` 造精简桩，而 `snapshot()`
            # 是 0.4 秒一次的实盘主路径，不能因为桩少一个属性就抛
            "user_detached": bool(getattr(self, "_detached_by_user", False)),
            # 账户持仓是否已经拉到手。为 False 时 `mismatch()` 一定返回空 ——
            # 那不是「一致」，是「还不知道」。界面必须分开说，否则用户点一键对齐
            # 会毫无反应，还以为是按钮坏了
            "pos_ready": self._pos is not None,
            # 🔴 比 `pos_ready` 更严的一条：**持仓真的从柜台读回来过一整轮**。
            # `pos_ready` 只表示「账户接口挂上了」，它同时被界面用来判断「账户在
            # 线/该显示登出还是登录」，所以不能拿来当「比对结果作不作数」用。
            # 为 False 时 `mismatch()` 的空表是「不知道」，不是「一致」——
            # 2026-11-23 融航就是拿这个空表报了「账户与策略理论持仓一致」，
            # 而账户里实际有 6 个合约的仓。
            "pos_synced": self._pos_live(),
            # 读到了几个合约的持仓。界面不用它做判断，出问题时一眼看得出
            # 「读到了但比对说一致」和「一条都没读到」的区别
            "pos_count": len(self._pos) if self._pos is not None else 0,
            "slots": slots,
            "mismatch": self.mismatch(),
            # `want_bars()` 点名的策略才带，其余时候是空字典
            "bars": {sid: self.bars_of(sid) for sid in want} if want else {},
            # 额度是**按交易所分开**的（每个交易所各 500 撤单）。状态栏只放一句
            # 短的（用得最满的那个交易所），明细走「日内额度」弹窗：
            # `limit_rows` 每行一个交易所，`limit_detail` 是多行文本给 tooltip。
            "limits": self.limit.summary(),
            "limit_rows": self.limit.rows(),
            "limit_detail": self.limit.detail_text(),
            "limit_used": self.limit.exhausted(),
            "aligning": len(self._align_slot.pending),
            "align_action": self._align_slot.last_action,
        }


# ---- 旧名兼容（2026-12-04 改名）----
# 「影子」是天勤基础行情的旧称：它给所有源提供「本地历史 + 近 N 天到 T」。
PortfolioRunner._attach_shadow = PortfolioRunner._attach_base
PortfolioRunner._shadow_segment = PortfolioRunner._base_segment
PortfolioRunner._shadow_note = PortfolioRunner._base_note


class _FrameWork(PortfolioRunner):
    """Isolated frame builder. Do not initialise a runner or retain its SDK/slots.

    The history is a replace-only snapshot, shared for LiveFramePrefix identity.
    Mutable prefix and signal caches have one owner until commit or discard.
    """

    def __init__(self, owner, st, kl, key, open_now):
        from types import SimpleNamespace

        self.cfg = cfg = copy.deepcopy(st.cfg)
        self.slot = SlotState(cfg=cfg, running=True, based=st.based)
        self.slot.factor_signal_cache = st.factor_signal_cache
        self.slot._profile_details = {}
        self.key, self.open_now = key, open_now
        lock = getattr(owner.feed, "lock", None)
        if callable(lock):
            with lock():
                self.kl = kl.copy(deep=True)
        else:
            self.kl = kl.copy(deep=True)
        self.slot.last_bar = int(self.kl["datetime"].iloc[-1])
        base = owner._qfq_base[key]
        self._qfq_base = {key: base}
        self.segment = None
        if not getattr(owner, "_feed_is_tq", True):
            segment = owner._base_segment(st, base)
            if segment is not None:
                self.segment = segment.copy(deep=True)
        self._live_frame_prefix = {}
        prefix = getattr(owner, "_live_frame_prefix", {}).pop(key, None)
        if prefix is not None:
            self._live_frame_prefix[key] = prefix
        self._switch_seen = dict(getattr(owner, "_switch_seen", {}))
        self._gap_note = {}
        self._aux_warned = set(getattr(owner, "_aux_warned", ()))
        self.messages = []
        self.topup = False
        self.feed = None
        self.aux_key = f"{cfg.symbol}_{cfg.exchange}"
        aux = getattr(owner, "_live_aux", {}).get(self.aux_key)
        if aux and aux.quote_syms and live_data.is_intraday(cfg.period):
            self._live_aux = {self.aux_key: copy.deepcopy(aux)}
            self._data_need = {key: copy.copy(getattr(owner, "_data_need", {}).get(key))}
            quotes = {}
            for sym in aux.quote_syms:
                try:
                    q = owner.feed.peek_quote(sym)
                    if q is not None:
                        price, oi = aux._px(q)
                        quotes[sym] = dict(last_price=price, open_interest=oi)
                except Exception:
                    continue
            self.feed = SimpleNamespace(peek_quote=quotes.get)

    def _refresh_db_stamp(self):
        pass  # checked on the owner before dispatch and collection

    def _base_segment(self, st, base):
        return self.segment

    def _maybe_switch_topup(self, st):
        self.topup = True

    def _log(self, msg):
        self.messages.append(msg)

    def _note_once(self, st, msg):
        self.messages.append((msg,))

    def run_timed(self):
        begin = time.monotonic()
        st = self.slot
        base = self._qfq_base[self.key]
        df = self._signal_frame(st, self.kl)
        self.frame_ms = (time.monotonic()-begin)*1000
        if not st.frame_ok or self._qfq_base.get(self.key) is not base or len(df) < MIN_BARS:
            return None, time.monotonic()
        begin = time.monotonic()
        cfg = self.cfg
        if not self.open_now or barclock.tail_is_live(
                df.index[-1], cfg.symbol, cfg.exchange, cfg.period):
            df = df.iloc[:-1]
        inputs = self._signal_inputs(st, df) if len(df) >= MIN_BARS else None
        if inputs is None:
            return None, time.monotonic()
        self.frame, self.cache = inputs.frame, inputs.cache
        self.prepare_ms = (time.monotonic()-begin)*1000
        return inputs.run_timed()

    def commit(self, owner, st):
        st.frame_ok, st.frame_note = self.slot.frame_ok, self.slot.frame_note
        st._profile_details.update(self.slot._profile_details)
        owner._gap_note.pop(self.key, None)
        owner._aux_warned.update(self._aux_warned)
        if len(owner._live_frame_prefix) >= 256 and self.key not in owner._live_frame_prefix:
            owner._live_frame_prefix.pop(next(iter(owner._live_frame_prefix)))
        owner._live_frame_prefix.update(self._live_frame_prefix)
        if not hasattr(owner, "_switch_seen"):
            owner._switch_seen = {}
        for key, entry in self._switch_seen.items():
            if key[0] == self.aux_key and entry[0] > owner._switch_seen.get(key, (0,))[0]:
                owner._switch_seen[key] = entry
        if len(owner._switch_seen) > 400:
            owner._switch_seen.clear()
        if self.topup:
            owner._maybe_switch_topup(st)
        aux = getattr(owner, "_live_aux", {}).get(self.aux_key)
        if aux and self.feed is not None:
            local = self._live_aux[self.aux_key]
            if aux.quote_syms == local.quote_syms:
                for sym, pair in local.open_px.items():
                    if sym not in aux.open_px or aux.open_px[sym][0] < pair[0]:
                        aux.open_px[sym] = pair
        for msg in self.messages:
            if isinstance(msg, tuple):
                owner._note_once(st, msg[0])
            else:
                owner._log(msg)
