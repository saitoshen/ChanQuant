"""「策略交易和组合」页。

和「策略研究」「账户透视和交易」平级的第三个大页面。它管的是**跑起来之后的事**：
组合里有哪些策略、每个绑哪个账户、现在跑到哪一步、账户仓位和策略理论仓位对不对得上。
页面结构：

    顶部  默认账户 / 启动全部 / 停止全部 / 状态灯
    左侧  策略列表：增删、单独启停、从策略库添加、绑定交易账户、查看回测
    右侧  监控器：逐合约列出「策略理论 / 账户实际 / 差额」，一键对齐
    底部  追单设置：等几秒撤单重报、追几次、每次追几跳

## 为什么这里也有一套 K 线 / 绩效 / 因子

「策略研究」页里那三页是**调参时**看的：改一个滑杆，图跟着变。但策略存进组合
之后，用户想知道的是「我存下的这一条，历史表现到底怎么样」—— 那不该让他跑回
研究页把参数一格一格调回来。所以双击列表里的一行，就地打开同一套结果视图。

结果视图是 `gui/result_view.ResultView`，和研究页**同一份实现**：一处改动两处
生效，不会出现「这边修好了那边还是老图」。

## 组合报告为什么只有一页绩效

单选一条策略：K 线、绩效对比（对买入持有）、因子分析、交易记录、阶段分析。
多选：只给绩效、交易记录、阶段分析 —— 组合是跨品种、跨周期加权，没有单一
对照物，硬拉一个「等权买入持有」只会误导。

## 为什么按账户分多个 Runner

天勤的 `TqApi` 在构造时绑定资金账号，一个 api 只能对一个账户；同账号再开第二个
连接还会把第一个踢下线。所以「策略 A 跑在账户甲、策略 B 跑在账户乙」只能靠
多个 Runner —— 每个账户一条连接。这一页负责把组合按 `cfg.account` 分组，
一组一个 `RunnerWorker`。

`cfg.account` 为空表示「跟随默认账户」，也就是顶部那个下拉框。

## 账户可以是天勤，也可以是柜台（CTP / 融航）

三种后端都能在这一页跑，差别只在「行情和下单走谁」：

| 后端 | 历史行情 | 实时行情 | 下单 |
|---|---|---|---|
| `tq` | 本地天勤数据 | 天勤 `TqApi` | 天勤 |
| `ctp` | 本地天勤数据 | CTP 柜台 | CTP |
| `rohon` | 本地天勤数据 | 融航柜台 | 融航 |

**历史行情一律读本地天勤数据**（`data_tq` 的主连 5m/1h）：柜台根本不提供历史
K 线，而策略的信号窗口要几百到几千根。柜台那条连接只负责「实时 tick 拼 bar +
报单 + 持仓」，全部由 `ttrade/broker_api.py` 装成 `TqApi` 的形状，引擎主体
（`ttrade/strategy_runner.py`）一行都不用改。

柜台账户在界面上会标一句「历史行情读本地天勤数据」，用户得知道本地数据停在
几天前信号就会算不准 —— 这不是柜台能补的。

## 为什么启停要经过队列

和 `gui/live.py` 同一个道理：`TqApi` 不是线程安全的，`insert_order` / `cancel_order`
必须在它自己的线程里调。界面线程只往队列里塞闭包，worker 每轮 `wait_update`
之后统一执行。

## 一键对齐为什么连未托管仓位一起平

用户对这个按钮的预期是「账户和策略列表完全一致」。只补托管合约的话，策略停掉后
留在账户里的仓位、手工开的仓会一直挂在那儿 —— 监控器上永远红着，而按钮点下去
毫无反应。所以 `align()` 默认把未托管合约也平到 0。

但平仓是真金白银，而且这些仓位往往是用户自己开的。所以点下去先弹确认框，把
「哪个合约、现在几手、变成几手」一条条列出来，确认了才发单。
`align(close_orphans=False)` 保留「只补托管」的老行为，给脚本用。

## 为什么按两条腿比对，不按净仓

策略的 `target` 是个净数（正多负空），落成目标只能是「只多」或「只空」；
账户那边多空可以**同时**非零，也就是锁仓。净仓把锁仓压成 0 ——
多 4 空 4 和「什么仓都没有」算出来一模一样。

2026-11-11 的实盘就是这么漏的：`ag2612` 多 4 空 4、`cu2612` 多 1 空 1、
`lc2701` 多 1 空 1，三笔合起来 47 万保证金占着，监控器报「一致」，
一键对齐一笔都不发。所以 `mismatch()` 比的是 `(多, 空)` 两条腿，
`align()` 也按腿发单：真要平两边时拆成「卖平多 + 买平空」两笔 ——
它们各自只动自己那一侧，同时发是安全的；换成「先平后开」就不行，
第二笔会把第一笔还没成交的量重复算进可平量，发出去就是超量平仓。

锁仓是**会自己长出来**的，不是脏数据：策略反手时，可平量按「自己账本上那部分」
算（`_closeable`），账户里属于别人的反向仓一概不碰。假设账户已有 4 手空、
某个 held=0 的策略要开 4 手多，`closeable=0`，`_legs` 的可平量被压成 0，
这 4 手只能发成 OPEN —— 账户就成了「多 4 空 4」。净额 0、保证金翻倍。
这类仓位只能靠一键对齐收掉，所以它必须被看见。

## 为什么持仓没同步时不让点

`mismatch()` 在持仓还没到手时一定返回空。那是「还不知道」，不是「一致」。
这时候点一键对齐，等于拿「账户是空的」去算差额，会把整个理论仓位重新开一遍。

判据有两条，**别混用**：

- `pos_ready`：账户接口挂上了（`_pos is not None`）。界面用它判断「账户在不在线、
  按钮该写登录还是登出」。
- `pos_synced`：持仓**真从柜台读回来过一整轮**。界面用它判断「比对结果作不作数」。

只有 `pos_ready` 是不够的：柜台可能一条持仓回调都没回，这时 `_pos` 是个**空字典**
（不是 None），和「账户真的空仓」长得一模一样 —— 2026-11-23 融航就是这样，
账户里 6 个合约有仓，监控器却写「账户仓位与策略理论持仓一致」。

同理，没挂策略的账户根本没有连接，它的持仓一律不在比对范围 —— 标签里会点名，
不能让「一致」两个字蒙过去。

## 为什么策略列表里没有「实际仓位」

账户是**一个**，策略是**一群**。同一个品种完全可能被两条策略同时交易，账户里的
净仓是它们的和 —— 单看账户分不出哪几手是谁的。而且用户可能同时在别的平台上跑
自动交易，或者自己手工下单，这些仓也都混在同一个账户里。

所以「每条策略的实际仓位」这个东西根本不存在。早先那栏显示的是账户净仓，再拿它
和理论仓比对、不一致就自动发单补齐，结果是：

- 两条策略做同一个品种时互相把对方的仓当成自己的，一条要 -11、一条要 0，
  两边都认为自己差 11 手，来回对打；
- 用户手工开一笔仓，策略立刻把它当成自己的偏差平掉 —— 甚至开成反向仓。

现在策略只跟**自己记的仓位**比（`ttrade/positionbook.py`，按自己委托的成交累计、
落盘），账户里多出来的部分一概不碰。要对齐账户，只有这里的一键对齐一个入口。
"""

from __future__ import annotations

import os
import queue
import time
from dataclasses import replace

from PySide6.QtCore import QObject, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QSplitter,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from gui.pickers import SymbolPicker
from gui.range_picker import RangePicker
from gui.result_view import PERIOD_LABEL, ResultView, ViewCtx, set_tab_visible
from gui.workspace_bar import AllocDialog, WorkspaceBar
import pandas as pd

from ttrade import replay
from ttrade import barclock
from ttrade import daylimit
from ttrade import riskguard
from ttrade import cross as cross_engine
from ttrade import frame_build
from ttrade import portfolio_plan as PL
from ttrade import strategy_store as SStore
from ttrade import symbols_info as SI
from ttrade import tqlive
from ttrade import uitrace
from ttrade import workspace_store as WS
from ttrade.tqlive import merge_live, merge_live_rolled
from ttrade.backtest import combine, combine_trades
from ttrade.strategies import STRATEGIES, param_label
from ttrade.strategy_runner import (GROUP_SEP, PortfolioRunner, day_on_market,
                                    hole_days, market_day)
from ttrade.universe import cn_name

# 与 trade_page.py / app.py 同一套配色。不 import 那两处：app 会 import 本模块。
C_TEXT = "#1f2937"
C_MUTED = "#6b7280"
C_UP = "#d92b2b"
C_DOWN = "#0f9d58"
# 策略名称的「今天动过没有」标记（2026-12-11 用户要求）：
#   最后一笔是**开仓** → 绿色；最后一笔是**平仓** → 橙色。
# 和涨跌红绿是两套语义，别混用：这里表达的是「动作类型」，不是盈亏方向。
C_TRADE_OPEN = "#1a9c4a"
C_TRADE_CLOSE = "#e08a1e"
C_OK = "#16a34a"
C_BAD = "#dc2626"
C_IDLE = "#94a3b8"
#: 策略表最后一行「合计」的底色。浅灰蓝，和上面每一行的数据区分开，
#: 又不至于像选中行（系统高亮）那样抢眼
C_TOTAL_BG = "#eef2f7"


def _int(v) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


#: 「策略交易和组合」能跑三种账户：天勤、CTP、融航。
#: 柜台账户的**历史行情仍然读本地天勤数据**（`data_tq` 的主连 5m/1h），
#: 只有实时行情和下单走柜台 —— 柜台本身不提供历史 K 线。
BROKER_HINT = "实时行情/下单走柜台，历史行情读本地天勤数据"

#: 没绑账户的那一组策略的键名。策略和账户解耦之后，一个 runner 可以完全不
#: 挂账户 —— 信号照算、理论仓位照显示，接入账户时才真正开始报单。
NO_ACCOUNT_KEY = "（未接账户）"


def auto_ok(spec) -> bool:
    """这个账户能不能挂到「策略交易和组合」里跑自动交易。

    天勤、CTP、融航都行（执行层见 `ttrade/broker_api.py`）。唯一不行的是
    「柜台 + A 股」：CTP / 融航 只做期货，没有股票代码可报。
    """
    backend = getattr(spec, "backend", "tq")
    if backend == "tq":
        return True
    return not getattr(spec, "is_stock", False)


def account_label(spec) -> str:
    """账户在「默认账户」下拉框里的名字 —— **只要纯账号名**。

    2026-11-30 用户：「账户名字缩短，一大行说明（实时行情走柜台、历史行情
    读天勤之类）都不需要，就简单账号名字」。以前这里把 `BROKER_HINT` 拼在
    名字后面，下拉框被撑成一大行。现在只返回 `spec.name`（如 `simnow091438`），
    说明文字挪到下拉框的 tooltip —— 想看的人 hover 得到，不占布局。
    """
    return getattr(spec, "name", None) or (
        spec.label() if hasattr(spec, "label") else str(spec))


def _pos_text(actual, r: dict) -> str:
    """账户持仓写成一行。锁仓要带两条腿，不然 `0` 看不出有仓。"""
    if r.get("locked"):
        return f"{actual}（多{r.get('a_long')} 空{r.get('a_short')}）"
    return f"{actual:+d} 手"


def split_alignable(snaps: dict) -> tuple[dict, list]:
    """把「可以对齐的账户」和「账户没登录的」分开。

    返回 `(可对齐的 {账户: mismatch 行}, ['账户（N 个合约）', …])`。

    🔴 **为什么必须分开**（2026-11-20 用户要求）：账户没登录时 `api is None`，
    `align()` 会一句「账户没有接进来」直接返回 0 —— 于是用户点了确认，对话框
    里明明列着一堆合约，实际一笔都没发，还以为是按钮坏了。更糟的是那种「半登录」
    状态：`_pos` 还是上次登出前的旧数，`mismatch` 照常算出差额，看起来一切正常。

    所以判据放在**账户登录**这一层（`api is not None`），不是行情、也不是
    `pos_ready`：行情连着不代表账户登着（`alive` 看的是 feed）。

    没有 mismatch 的账户两边都不进 —— 不登也不报，免得每次点都刷一排无关账户。
    """
    ready: dict[str, list] = {}
    blocked: list[str] = []
    for key, snap in (snaps or {}).items():
        rows = snap.get("mismatch") or []
        if not rows:
            continue
        if not snap.get("account_ready", True):
            blocked.append(f"{key}（{len(rows)} 个合约）")
            continue
        ready[key] = rows
    return ready, blocked


def _delta_text(r: dict) -> str:
    """监控器「差额」一栏的文字。

    不能只写净额：锁仓（多 4 空 4）净差额是 0，一栏 `+0` 会让人以为不用动。
    按两条腿分别算，写成「平多4　平空4」这样一眼能对上单子。
    """
    a_long, a_short = _int(r.get("a_long")), _int(r.get("a_short"))
    t_long, t_short = _int(r.get("t_long")), _int(r.get("t_short"))
    bits = []
    if a_long > t_long:
        bits.append(f"平多{a_long - t_long}")
    elif a_long < t_long:
        bits.append(f"开多{t_long - a_long}")
    if a_short > t_short:
        bits.append(f"平空{a_short - t_short}")
    elif a_short < t_short:
        bits.append(f"开空{t_short - a_short}")
    if not bits:
        return "0"
    return "　".join(bits)


# ------------------------------------------------------------------ 线程层


def run_replay_job(cfg, kind: str, payload, with_bh: bool = True):
    """跑一份**已经取好数**的回放。纯计算，可以在后台线程里跑。

    `kind` 是取数方式（`cross` / `multi` / `single`），`payload` 是对应的行情。
    取数留在主线程是有意的：`DataStore` 是主线程的缓存，后台线程同时读同一个
    DuckDB 连接不安全（研究页那条多品种也是先取数再进线程的）。
    """
    # payload 可能是 `(行情, 跨周期行情)` 这种两元组：别的周期的行情在主线程
    # 里已经读好了（`_prepare`），后台线程只算。没配跨周期因子时就是单份行情。
    # 截面还可能是**三元组**（多一份第一步 / 第二步专用周期的行情），见下面。
    extra = None
    step1_frames = step2_frames = None
    if isinstance(payload, tuple):
        if len(payload) == 3:
            payload, extra, steps = payload
            step1_frames, step2_frames = steps
        else:
            payload, extra = payload
    if kind == "cross":
        # 两份都是 `{品种: {周期: 行情}}`，同一份就够 —— 截面腿和时序腿可以指到
        # 不同周期上，但读的都是这几个品种的那几档行情
        return replay.run_cross(cfg, payload, timing_extra=extra,
                                factor_extra=extra,
                                step1_frames=step1_frames,
                                step2_frames=step2_frames)
    if kind == "multi":
        return replay.run_multi(cfg, payload, extras=extra)
    return replay.run(cfg, payload, with_bh=with_bh, extra=extra)


def _combo_legs(reps: list) -> dict:
    """组合报告的「分策略」明细：策略名 → 那条策略自己的 `Result`。

    绩效页的下拉框读它，切进去就能单独看某一条的曲线和指标 —— 没有这一步，
    「三条策略的组合赚 20%」这句话就只有一个合计，看不出是一条赚翻两条在亏
    还是每条都赚一点，而这两种情况的处理方式完全相反。

    🔴 键必须是**策略名**，不能用品种：同一个品种上经常挂着好几条策略（工作区里
    5 条鸡蛋、4 条碳酸锂），用品种名会互相覆盖，下拉框里只剩一个。
    重名的策略（策略库里允许）再加序号区分，不能悄悄吃掉一条。
    """
    legs, seen = {}, {}
    for cfg, rp in reps:
        nm = str(cfg.title() or getattr(cfg, "sid", "") or "策略")
        seen[nm] = seen.get(nm, 0) + 1
        if seen[nm] > 1:
            nm = f"{nm} #{seen[nm]}"
        legs[nm] = replace(rp.res, label=nm)
    return legs


class ReplayWorker(QObject):
    """在后台跑「查看回测 / 组合报告」。

    多品种一次是 N 遍策略计算，机器学习还要各训几十折 —— 组合页那条 19 品种 /
    5m 十年的策略实测十几分钟。同步跑的话整个窗口「未响应」，连「停止」都点
    不动，用户只能强杀进程。

    进度报不了折（`replay` 那层没接回调），所以这里只报「第几条 / 共几条」：
    组合报告几条策略时至少知道还在动。
    """

    done = Signal(object)      # [(cfg, Replay), ...]
    failed = Signal(str)
    progress = Signal(int, int, str)

    def __init__(self, jobs: list) -> None:
        super().__init__()
        self.jobs = list(jobs)

    def run(self) -> None:
        out = []
        try:
            for i, (cfg, kind, payload) in enumerate(self.jobs, 1):
                self.progress.emit(i, len(self.jobs), cfg.title())
                out.append((cfg, run_replay_job(cfg, kind, payload)))
        except Exception as exc:  # noqa: BLE001 - 错误要回到界面上说清楚
            self.failed.emit(f"{type(exc).__name__}: {exc}")
            return
        self.done.emit(out)


class MeasureWorker(QObject):
    """在后台量「这条策略实际压了多少钱」。

    为什么必须后台：一条 5m 十年的策略回测要几秒到几十秒，工作区里几十条，
    同步跑窗口会「未响应」。这和「组合报告」那条线程分开 —— 量占用只关心
    `res.position` 和行情，不需要出图。

    占用口径和 `ttrade/portfolio_plan.py` 的 `measure()` 是同一份实现，
    这里一行算法都不重写：两处各算一套的话，界面显示的占用和配权用的占用
    迟早会不一样。
    """

    progress = Signal(int, int, str)
    done = Signal(object)      # ([PL.Usage], [没量出来的说明])
    failed = Signal(str)

    def __init__(self, jobs: list) -> None:
        super().__init__()
        self.jobs = list(jobs)

    def run(self) -> None:
        out, bad = [], []
        try:
            for i, (cfg, kind, payload) in enumerate(self.jobs, 1):
                self.progress.emit(i, len(self.jobs), cfg.title())
                try:
                    rp = run_replay_job(cfg, kind, payload, with_bh=False)
                    if not rp.ok:
                        bad.append(f"{cfg.title()}（{rp.error[:40]}）")
                        continue
                    # 占用要「持仓 × 收盘」，所以得有一份和 `res.position` 同索引
                    # 的行情。单品种用回测真正吃进去的那份（`rp.raw`），
                    # 多品种 / 截面是逐品种拼出来的组合曲线，没有单一收盘价 ——
                    # 传 None，`measure()` 会退回「只按波动率配权」并留一句备注
                    frame = getattr(rp, "raw", None)
                    if frame is None and kind == "single":
                        frame = payload[0] if isinstance(payload, tuple) else payload
                    mk = replay.market_of(cfg)
                    bt = replay.make_bt(mk, replay.resolve_allow_short(cfg), cfg)
                    out.append(PL.measure(cfg, frame, rp.res,
                                          bt.multiplier, bt.margin_rate))
                except Exception as exc:           # noqa: BLE001
                    bad.append(f"{cfg.title()}（{type(exc).__name__}: {exc}）")
        except Exception as exc:                   # noqa: BLE001
            self.failed.emit(f"{type(exc).__name__}: {exc}")
            return
        self.done.emit((out, bad))


class DataWorker(QObject):
    """在后台补一次行情：主力连续日线 + 展期 / 期权衍生数据。

    为什么不复用数据管理页那个 worker：那一页带一整套市场、周期、范围的下拉，
    这里要的只是「把这一页用到的数据补到最新」，参数写死近一年就够 —— 两个
    函数都只补本地缺的部分，多给日期不会重复请求。

    跑在独立线程里是因为一次可能要几分钟：Tushare 限速 + 期权那张表要逐日
    遍历。放在主线程里，整个窗口会「未响应」，用户以为死机。
    """

    log = Signal(str)
    done = Signal(bool, str)           # (成功?, 一句话)

    def __init__(self, range_key: str = "1y") -> None:
        super().__init__()
        self.range_key = range_key
        self._cancel = False

    def cancel(self) -> None:
        self._cancel = True

    def run(self) -> None:
        from ttrade import updater

        cb = lambda d, t, m: self.log.emit(f"[{d}/{t}] {m}")   # noqa: E731
        try:
            res = updater.update_futures(
                None, self.range_key, progress=cb, cancel=lambda: self._cancel
            )
            self.log.emit(f"日线：{res.summary()}")
            aux = updater.update_aux(
                range_key=self.range_key, want_contracts=True, want_options=True,
                progress=cb, cancel=lambda: self._cancel,
            )
            n = int(getattr(aux, "days", 0) or 0)
            self.log.emit(f"衍生数据（展期 / 期权）：补了 {n} 个交易日" if n
                          else "衍生数据（展期 / 期权）：已是最新")
        except Exception as exc:       # noqa: BLE001
            self.done.emit(False, f"{type(exc).__name__}: {exc}")
            return
        self.done.emit(True, "补数据完成")


class TrainWorker(QObject):
    """在后台训练机器学习模型，产出 .pkl 供实盘直接调用。

    为什么要单独一个 worker：一次训练是**每个品种 30~40 秒**（65 因子 ×
    26 万根 5m 的 48 折 walk-forward），19 个品种就是十几分钟。放主线程里
    整个窗口会「未响应」，用户以为死机。

    训练完的产物落在用户目录的 `ml_models/` 下（`ttrade/ml_artifact`）。
    实盘启动时会自动加载它 —— 走「只预测」快路径，每根 bar 几秒，
    不再重训。
    """

    log = Signal(str)
    done = Signal(bool, str)           # (成功?, 一句话)

    def __init__(self, cfg, symbols: list) -> None:
        super().__init__()
        self.cfg = cfg
        self.symbols = list(symbols)
        self._cancel = False

    def cancel(self) -> None:
        self._cancel = True

    def run(self) -> None:
        from ttrade import ml_artifact
        from ttrade import replay
        from ttrade import tqdata

        cfg = self.cfg
        fcfg = replay.factor_config(cfg.factor_cfg or {})
        keys = list(cfg.factor_keys or [])
        if len(keys) < 2:
            self.done.emit(False, "机器学习至少要 2 个因子")
            return

        # 截面 ML：整篮子一个模型，产物按**父 sid** 存一份。
        # 和因子 ML 的「合并训练」不是一回事 —— 这里学的是相对强弱，
        # 标签在横截面上减过均值，见 `cross.ml_score_panel`。
        if str(getattr(cfg, "family", "") or "") == "cross" \
                and str(getattr(cfg, "factor_mode", "") or "") == "ml":
            from ttrade import cross_ml

            self.log.emit(f"截面机器学习：{len(cfg.symbols)} 个品种一起训一个模型…")
            try:
                from ttrade import auxdata
                from ttrade.auxdata import bar_period

                def _frames(p):
                    out = {}
                    for key in (cfg.symbols or []):
                        sym, exn = replay.split_key(key, cfg.market)
                        df = tqdata.load_main(sym, exn, p, adjust="qfq")
                        if df is None or df.empty:
                            continue
                        df = replay.window_of(df, cfg)
                        # 🔴 必须挂衍生列，否则展期 / 期权 / 基本面因子整列 NaN，
                        # 被 factor available 静默剔掉 —— 用户 2026-11-25 油脂截面
                        # 的 roll_main_oi 就是这样丢的（研究页有值、训练侧没有）。
                        # 口径和研究页 / 实盘跨周期帧一致：attach_for_period
                        # （日线同日、分钟隔一日），别在这里另写一份。
                        try:
                            df = auxdata.attach_for_period(df, sym, exn, p or bar_period(df))
                        except Exception:      # 衍生数据缺了不该让整场训练停摆
                            pass
                        out[key] = df
                    return out

                base = _frames(cfg.period)
                bt = replay.make_bt(replay.market_of(cfg),
                                    replay.resolve_allow_short(cfg), cfg)
                ccfg = replay.cross_config(cfg, bt, period=cfg.period)
                step2 = None
                if getattr(ccfg, "step2_period", "") \
                        and ccfg.step2_period != cfg.period:
                    step2 = _frames(ccfg.step2_period)
                if len(step2 if step2 is not None else base) < 2:
                    self.done.emit(False, "截面 ML 至少要 2 个品种有数据")
                    return
                art = cross_ml.train_from_strategy(
                    cfg, base, step2_frames=step2,
                    progress=lambda d, t, m: self.log.emit(f"    [{d}/{t}] {m}"),
                    cancel=lambda: self._cancel)
                self.done.emit(
                    True, f"截面 ML 训练完成：{art.n_folds} 折  "
                          f"{art.train_seconds:.1f}s  "
                          f"（{len(art.symbols)} 个品种一个模型）")
            except Exception as exc:  # noqa: BLE001
                self.done.emit(False, f"截面 ML 训练失败：{type(exc).__name__}: {exc}")
            return

        # 合并训练：所有品种的样本一起训一个模型，产物按父 sid 存一份
        if getattr(fcfg, "pooled", False) and len(self.symbols) >= 2:
            self.log.emit(f"合并训练 {len(self.symbols)} 个品种…")
            try:
                frames = {}
                for sym, ex in self.symbols:
                    df = tqdata.load_main(sym, ex, cfg.period, adjust="qfq")
                    if df is not None and not df.empty:
                        df = replay.window_of(df, cfg)
                        frames[f"{sym}_{ex}"] = df
                if len(frames) < 2:
                    self.done.emit(False, "合并训练至少要 2 个品种有数据")
                    return
                art, fs = ml_artifact.train_fold_set_pooled(
                    frames, sid=cfg.sid, cfg=fcfg, keys=keys,
                    name=cfg.name, period=cfg.period, save=True,
                    progress=lambda d, t, m: self.log.emit(f"    [{d}/{t}] {m}"),
                    cancel=lambda: self._cancel,
                )
                self.done.emit(
                    True, f"合并训练完成：{len(fs.folds)} 折  "
                          f"{art.train_seconds:.1f}s  "
                          f"（{len(frames)} 品种一个模型）")
            except Exception as exc:  # noqa: BLE001
                self.done.emit(False, f"合并训练失败：{type(exc).__name__}: {exc}")
            return

        # 逐品种训练
        ok_n = 0
        todo = list(self.symbols)
        for i, (sym, ex) in enumerate(todo, 1):
            if self._cancel:
                self.done.emit(False, "已取消")
                return
            self.log.emit(f"[{i}/{len(todo)}] {sym}_{ex} 读历史…")
            try:
                df = tqdata.load_main(sym, ex, cfg.period, adjust="qfq")
                if df is None or df.empty:
                    self.log.emit(f"    {sym}_{ex}：没有数据，跳过")
                    continue
                df = replay.window_of(df, cfg)
                # 产物按「父 sid#品种_交易所」命名，和引擎里子槽位的 sid 一致
                sid = (f"{cfg.sid}#{sym}_{ex}"
                       if len(cfg.multi_symbols or []) >= 2 else cfg.sid)
                art, fs = ml_artifact.train_fold_set(
                    df, sid=sid, cfg=fcfg, keys=keys, name=cfg.name,
                    symbol=sym, exchange=ex, period=cfg.period, save=True,
                    progress=lambda d, t, m: self.log.emit(f"    {m}"),
                    cancel=lambda: self._cancel,
                )
                ok_n += 1
                self.log.emit(f"    ✓ {sym}_{ex}  {len(fs.folds)} 折  "
                              f"{art.train_seconds:.1f}s")
            except Exception as exc:       # noqa: BLE001
                self.log.emit(f"    ✗ {sym}_{ex}：{type(exc).__name__}: {exc}")
        if ok_n:
            self.done.emit(True, f"训练完成 {ok_n}/{len(todo)} 个品种，"
                                 f"实盘会直接用这些模型")
        else:
            self.done.emit(False, "一个都没训成")


class RunnerWorker(QObject):
    """跑在天勤线程里：一条连接 + 一组策略。"""

    snapshot = Signal(str, object)     # (账户名, 快照)
    log = Signal(str)
    failed = Signal(str)

    def __init__(self, key: str, spec, cfgs: list, chase, monitor=None) -> None:
        super().__init__()
        self.key = key
        self.spec = spec
        self.cfgs = cfgs
        self.chase = chase
        # 监控设置（账户重读周期）。None = runner 自己去 `monitor.json` 读
        self.monitor = monitor
        self._stop = False
        self._queue: queue.Queue = queue.Queue()

    def submit(self, fn) -> None:
        self._queue.put(fn)

    def stop(self) -> None:
        self._stop = True

    def run(self) -> None:
        runner = PortfolioRunner(self.spec, self.chase, self.monitor)
        # 🔴 `add()` 也可能抛（截面 / ML 的产物缺失、配置字段不全）——
        # 它在 try 外面的话，异常直接冒到 QThread.run 里，PySide 只会打一行
        # 到 stderr，界面上停在「接入中」，什么都没有（2026-12-11 现场）。
        try:
            # 建槽 / 启动 / 开策略 / 每拍 tick 各计一段：启动工作区卡顿时，这里能
            # 分清是「建槽慢」、「连接慢」还是「第一拍 tick 把线程占住了」。
            with uitrace.span(f"worker[{self.key}].add"):
                for cfg in self.cfgs:
                    runner.add(cfg)
            runner.on_log(self.log.emit)
        except Exception as exc:  # noqa: BLE001
            import traceback as _tb
            _msg = f"{self.key} 建槽失败：{type(exc).__name__}: {exc}"
            try:
                print(f"[RUNNER] {_msg}", flush=True)
                _tb.print_exc()
            except Exception:                    # noqa: BLE001
                pass
            self.failed.emit(_msg)
            try:
                runner.close()
            except Exception:                    # noqa: BLE001
                pass
            return
        try:
            with uitrace.span(f"worker[{self.key}].start"):
                runner.start()
        except Exception as exc:  # noqa: BLE001
            # 🔴 落盘（2026-12-11 用户报「启动之后无法进入运行中状态，工作区的
            # 启动也没用」—— 界面上全是「接入中」，`live.log` 里一条失败都没有，
            # 说明这条 except 走到了但没人看得见）。
            import traceback as _tb
            _msg = f"{self.key} 启动失败：{type(exc).__name__}: {exc}"
            try:
                print(f"[RUNNER] {_msg}", flush=True)
                _tb.print_exc()
            except Exception:                    # noqa: BLE001
                pass
            self.failed.emit(_msg)
            runner.close()
            return

        # 连接成功之后再打开之前存下来的「运行中」标记 —— 连不上时打开没有意义，
        # 而且 enable() 里会去撤单，那时候还没有 api 对象。
        with uitrace.span(f"worker[{self.key}].enable"):
            for cfg in self.cfgs:
                if cfg.enabled:
                    runner.enable(cfg.sid, True)

        last = 0.0
        try:
            while not self._stop:
                try:
                    runner.wait(0.8)
                except Exception as exc:  # noqa: BLE001
                    self.failed.emit(f"{self.key} 行情中断：{exc}")
                    break

                while True:
                    try:
                        fn = self._queue.get_nowait()
                    except queue.Empty:
                        break
                    try:
                        fn(runner)
                    except Exception as exc:  # noqa: BLE001
                        self.failed.emit(f"{self.key} 操作失败：{type(exc).__name__}: {exc}")

                with uitrace.span(f"worker[{self.key}].tick"):
                    runner.tick()

                now = time.monotonic()
                if now - last > 0.4:
                    last = now
                    with uitrace.span(f"worker[{self.key}].snapshot"):
                        self.snapshot.emit(self.key, runner.snapshot())
        finally:
            runner.close()


class PortfolioController(QObject):
    """主线程这一侧：按账户起停线程，转发快照，排队界面操作。"""

    snapshot = Signal(str, object)
    log = Signal(str)
    failed = Signal(str)
    stopped = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._workers: dict[str, RunnerWorker] = {}
        self._threads: dict[str, QThread] = {}

    @property
    def running(self) -> bool:
        return bool(self._workers)

    def is_running(self, key: str) -> bool:
        """这个账户的连接在不在跑。单条启停要看账户粒度，不能只看整体。"""
        return key in self._workers

    def keys(self) -> list[str]:
        return list(self._workers)

    def start(self, spec, cfgs: list, chase, monitor=None) -> None:
        """起一条 runner。`spec` 可以为 None —— **没接账户也能起策略**。

        2026-11-20 起账户只是「最后一步」：行情走全局 `MarketFeed`，账户只负责
        下单。所以这里不再要求 spec 非空，键名退化成 `NO_ACCOUNT_KEY`，等用户
        在交易页接入账户时再 `attach()`。
        """
        key = spec.name if spec is not None else NO_ACCOUNT_KEY
        if key in self._workers:
            return
        worker = RunnerWorker(key, spec, cfgs, chase, monitor)
        thread = QThread(self)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.snapshot.connect(self.snapshot)
        worker.log.connect(self.log)
        worker.failed.connect(self.failed)
        # 连接失败时 `run()` 直接 return，不会再进 while 循环。线程的事件循环还
        # 开着，不显式 quit 就永远不发 `finished` —— `_workers` 里会残留一条
        # 「正在跑」的记录，「启动全部」按钮的逻辑就跟着错。
        worker.failed.connect(thread.quit)
        thread.finished.connect(worker.deleteLater)
        thread.finished.connect(thread.deleteLater)
        thread.finished.connect(lambda k=key: self._on_done(k))
        self._workers[key] = worker
        self._threads[key] = thread
        thread.start()

    def stop(self, wait: bool = False) -> None:
        for key, worker in list(self._workers.items()):
            worker.stop()
            thread = self._threads.get(key)
            if thread is None:
                continue
            thread.quit()
            if wait:
                # worker 可能正卡在 wait_update(0.8)，最多等 5 秒
                thread.wait(5000)

    def _on_done(self, key: str) -> None:
        self._workers.pop(key, None)
        self._threads.pop(key, None)
        if not self._workers:
            self.stopped.emit()

    # ---- 账户：接入 / 登出（策略不停） ----

    def attach(self, key: str, spec) -> bool:
        """给正在跑的 runner 接入 / 切换账户。**不重启策略、不清 K 线缓存。**

        这是「账户是最后一步」的落地点：先起策略（有行情就算信号），用户想
        真下单时再把账户接进来；柜台账户日终登出、次日登录，策略一直不停。
        """
        return self._submit(key, lambda r: r.attach_account(spec))

    def detach(self, key: str) -> bool:
        """登出账户，策略继续跑（只算信号、不下单）。"""
        return self._submit(key, lambda r: r.detach_account())

    # ---- 操作：全部排队给对应账户的 worker ----

    def _submit(self, key: str, fn) -> bool:
        worker = self._workers.get(key)
        if worker is None:
            return False
        worker.submit(fn)
        return True

    def enable(self, key: str, sid: str, on: bool) -> bool:
        return self._submit(key, lambda r: r.enable(sid, on))

    def add(self, key: str, cfg) -> bool:
        return self._submit(key, lambda r: r.add(cfg))

    def add_or_update(self, key: str, cfg) -> bool:
        """让引擎把这条接上：已有就只更新配置，没有才建槽位。

        界面新加的策略只写了磁盘，`add()` 会重建槽位把正在跑的抹掉，
        `update()` 又对不存在的槽位直接返回 —— 两个都不能用来「补挂」。
        """
        return self._submit(key, lambda r: r.add_or_update(cfg))

    def remove(self, key: str, sid: str) -> bool:
        return self._submit(key, lambda r: r.remove(sid))

    def update_cfg(self, key: str, cfg) -> bool:
        return self._submit(key, lambda r: r.update(cfg))

    def align(self, key: str, rows=None) -> bool:
        """`rows` = 确认框里给用户看过的那几行（含当时的 多/空 两条腿）。

        运行时以它为准：没在框里出现过的合约一笔都不发；框里的合约如果持仓已经
        变了，也跳过并写原因。以前这里什么都不传，`align()` 自己重算一遍
        `mismatch`，两份数据不同步时会把用户没确认过的仓也动了（2026-11-20）。
        """
        return self._submit(key, lambda r: r.align(rows=rows))

    def req_bars(self, key: str, sids: list) -> bool:
        """让引擎在下一份快照里带上这些策略的实时 K 线。"""
        return self._submit(key, lambda r: r.want_bars(sids))

    def refresh(self, key: str) -> bool:
        """让这个账户**立刻**重挂持仓引用、清掉比对缓存。

        监控器上的「刷新」按钮走这里。不重启策略、不清 K 线、不动台账 ——
        只是把「账户现在到底持着什么」重新读一遍并重算差额。
        """
        return self._submit(key, lambda r: r.refresh_now())

    def set_chase(self, chase) -> None:
        for key in list(self._workers):
            self._submit(key, lambda r, c=chase: setattr(r, "chase", c))

    def set_monitor(self, monitor) -> None:
        """把「监控设置」下发给每条正在跑的 runner（改完立刻生效）。

        `_submit` 的回调拿到的是 **runner** 本体（`fn(runner)`），不是 worker，
        所以这里 `setattr` 直接改到跑着的那条实例上 —— `PortfolioRunner.monitor`
        的 setter 会顺手换掉节流用的 `_acct_sec`。只写文件的话，用户点完「确定」
        界面上什么都不会变，只能重启策略才生效。
        """
        for key in list(self._workers):
            self._submit(key, lambda r, c=monitor: setattr(r, "monitor", c))


# ------------------------------------------------------------------ 对话框


class WatchDialog(QDialog):
    """选要**监控哪几个账户**（用户 2026-11-23 要求）。

    「没选的账户就不做监控」有两条后果，框里必须写清楚，否则用户勾掉一个之后
    会以为它的仓凭空消失了：

      - 不进监控器：它的不一致**不会**出现在右下那张表里（不是「它对齐了」）；
      - 一键对齐不会动它：`_align()` 只按监控范围内的账户算差额。
    """

    def __init__(self, names: list, checked: list, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("监控账户")
        self.setMinimumWidth(420)
        lay = QVBoxLayout(self)

        tip = QLabel("勾上的账户才监控：持仓比对、监控器列表、一键对齐都只按勾上的算。")
        tip.setWordWrap(True)
        lay.addWidget(tip)

        box = QHBoxLayout()
        btn_all = QPushButton("全选")
        btn_none = QPushButton("全不选")
        btn_all.clicked.connect(lambda: self._set_all(True))
        btn_none.clicked.connect(lambda: self._set_all(False))
        box.addWidget(btn_all)
        box.addWidget(btn_none)
        box.addStretch(1)
        lay.addLayout(box)

        self.lst = QListWidget()
        on = set(checked or [])
        for name in names:
            it = QListWidgetItem(name)
            it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
            it.setCheckState(Qt.Checked if (not on or name in on) else Qt.Unchecked)
            self.lst.addItem(it)
        lay.addWidget(self.lst, 1)

        hint = QLabel("提示：勾掉 ≠ 登出。账户照常连接、策略照常下单，只是这边的监控器"
                      "和「一键对齐」不管它了。\n"
                      "全勾等于「全部监控」—— 以后新加的账户会自动纳入，不用再来勾一次。")
        hint.setObjectName("Hint")
        hint.setWordWrap(True)
        lay.addWidget(hint)

        btns = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        btns.accepted.connect(self.accept)
        btns.rejected.connect(self.reject)
        lay.addWidget(btns)

    def _set_all(self, on: bool) -> None:
        for i in range(self.lst.count()):
            self.lst.item(i).setCheckState(Qt.Checked if on else Qt.Unchecked)

    def picked(self) -> list[str]:
        """勾上的账户名（保持列表顺序）。"""
        return [self.lst.item(i).text() for i in range(self.lst.count())
                if self.lst.item(i).checkState() == Qt.Checked]


class MonitorDialog(QDialog):
    """监控设置：账户（= 一键对齐的差额）**多久重读一次**。

    用户原话（2026-11-23）：「一键对齐的刷新时间改为每 5 秒刷新一次，增加一个
    监控设置按钮，可以设置一键对齐的刷新时间，目前 1-2 秒太少。」

    🔴 为什么默认 5 秒、为什么下限是 1 秒：柜台限制同一会话「每秒最多一个查询」，
    而且**查询和报单共用这一个名额**。周期压到 1~2 秒时，账户一多、策略一密集
    发单，查询就会和报单抢 —— 抢输的常常是报单（表现成「点了没反应 / 单子晚到」）。
    监控比对用「几秒前」的持仓完全够，差额是给人做决策的。

    要「此刻就准」有监控器上的「刷新」按钮，它走 `refresh_now()`，不受这个周期
    限制 —— 所以这里不需要把周期调得很小。
    """

    def __init__(self, cfg, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("监控设置")
        self.setMinimumWidth(430)
        lay = QVBoxLayout(self)

        tip = QLabel("监控器（含「一键对齐」算差额）**多久重新读一次账户**。")
        tip.setWordWrap(True)
        lay.addWidget(tip)

        row = QHBoxLayout()
        row.addWidget(QLabel("每"))
        self.sp_sec = QSpinBox()
        self.sp_sec.setRange(1, 60)
        self.sp_sec.setSuffix(" 秒")
        self.sp_sec.setMinimumWidth(90)
        self.sp_sec.setValue(max(1, min(60, int(getattr(cfg, "refresh_sec", 5) or 5))))
        row.addWidget(self.sp_sec)
        row.addWidget(QLabel("重读一次账户"))
        row.addStretch(1)
        lay.addLayout(row)

        hint = QLabel(
            "提醒：柜台每秒只受理**一个**查询，而且查询和报单共用这个名额。\n"
            "周期调到 1~2 秒，账户一多就会和报单抢，单子可能晚到甚至被流控挡掉；\n"
            "5 秒是「够新」和「不添乱」的折中。\n"
            "要立刻看准数，点监控器上的「刷新」—— 它不受这个周期限制。")
        hint.setObjectName("Hint")
        hint.setWordWrap(True)
        lay.addWidget(hint)

        btns = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        btns.accepted.connect(self.accept)
        btns.rejected.connect(self.reject)
        lay.addWidget(btns)

    def refresh_sec(self) -> int:
        return max(1, min(60, int(self.sp_sec.value())))


class LimitDialog(QDialog):
    """日内额度明细：**每个账户 × 每个交易所**各算各的。

    两处用户要求（2026-11-30）：
      ①「撤单次数按照交易所分开，每个交易所 500 次的上限」——口径在
        `ttrade/daylimit.py`，这里只负责显示；
      ②「显示这个信息现在挤在这边看不全了，设置一个弹出对话框来显示」——顶上
        那排按钮右边原来把每个账户的 `报单 x/1000 · 撤单 y/500` 全拼进一个
        QLabel，账户一多就挤成一长条被截断。现在状态栏只留「用得最满的那个
        交易所」一句，全量明细放这个弹窗里。

    「未知」那一行是升级前的老数据（那时还没分交易所）或合约认不出交易所时
    落下的兜底桶 —— 它不是某个交易所的额度，看到它别当成额度用满了。
    """

    def __init__(self, rows: list, note: str = "", parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("日内额度 · 阈值设置（按交易所）")
        self.resize(680, 700)
        lay = QVBoxLayout(self)
        self._rows = list(rows or [])

        # 🔴 QLabel 不认 Markdown：写 `**加粗**` 会把星号原样显示出来（截图验过）
        tip = QLabel(
            "交易所对每个账户、每个交易所的日内报单 / 撤单笔数各有硬上限。\n"
            "某个交易所用尽时，本程序只停这个交易所的调仓，别的交易所照常。")
        tip.setWordWrap(True)
        lay.addWidget(tip)

        # ---- 阈值设置（3.3.2.1 / 3.3.2.2 的「设置」那一张截图）----
        # 原来这里的上限是 `daylimit.py` 写死的 1000 / 500，界面上只能看不能改，
        # 测试要的「阈值可设置」根本截不出来。现在可改、落盘、点保存立即生效。
        cfg = riskguard.limits()
        box = QFrame()
        box.setObjectName("Card")
        bf = QFormLayout(box)
        bf.setContentsMargins(10, 8, 10, 8)
        bf.setHorizontalSpacing(12)
        self.sp_order_lim = QSpinBox()
        self.sp_order_lim.setRange(1, 100000)
        self.sp_order_lim.setValue(int(cfg.get("order") or 1000))
        self.sp_order_lim.setSuffix(" 笔 / 交易日 / 每交易所")
        self.sp_cancel_lim = QSpinBox()
        self.sp_cancel_lim.setRange(1, 100000)
        self.sp_cancel_lim.setValue(int(cfg.get("cancel") or 500))
        self.sp_cancel_lim.setSuffix(" 笔 / 交易日 / 每交易所")
        self.chk_win = QCheckBox("启用滑动窗口预警（单位时间内笔数）")
        self.chk_win.setChecked(bool(cfg.get("window_on", True)))
        self.sp_win_sec = QSpinBox()
        self.sp_win_sec.setRange(1, 600)
        self.sp_win_sec.setValue(int(cfg.get("window_sec") or 5))
        self.sp_win_sec.setSuffix(" 秒")
        self.sp_win_order = QSpinBox()
        self.sp_win_order.setRange(1, 10000)
        self.sp_win_order.setValue(int(cfg.get("window_orders") or 20))
        self.sp_win_order.setSuffix(" 笔（报单）")
        self.sp_win_cancel = QSpinBox()
        self.sp_win_cancel.setRange(1, 10000)
        self.sp_win_cancel.setValue(int(cfg.get("window_cancels") or 10))
        self.sp_win_cancel.setSuffix(" 笔（撤单）")
        bf.addRow("日内报单上限", self.sp_order_lim)
        bf.addRow("日内撤单上限", self.sp_cancel_lim)
        bf.addRow("", self.chk_win)
        bf.addRow("窗口长度", self.sp_win_sec)
        bf.addRow("窗口内报单预警", self.sp_win_order)
        bf.addRow("窗口内撤单预警", self.sp_win_cancel)
        srow = QHBoxLayout()
        self.btn_save_lim = QPushButton("保存阈值（立即生效）")
        self.btn_save_lim.clicked.connect(self._save_limits)
        self.btn_clear_unknown = QPushButton("清掉「未知」计数")
        self.btn_clear_unknown.setObjectName("Ghost")
        self.btn_clear_unknown.setToolTip(
            "「未知」那一行不是某个交易所的额度，是合约认不出交易所时的兜底桶。\n"
            "新版已经能认裸代码（rb2701 → SHFE），不会再往里记；\n"
            "这里只是把今天残留的清掉，计数文件里其它交易所一分不动。")
        self.btn_clear_unknown.clicked.connect(self._clear_unknown)
        self.lbl_saved = QLabel("")
        self.lbl_saved.setObjectName("Hint")
        srow.addWidget(self.btn_save_lim)
        srow.addWidget(self.btn_clear_unknown)
        srow.addWidget(self.lbl_saved, 1)
        bf.addRow("", srow)
        lay.addWidget(box)

        t = QTableWidget(0, 6)
        self._t = t
        t.setHorizontalHeaderLabels(
            ["账户", "交易所", "报单", "报单上限", "撤单", "撤单上限"])
        t.verticalHeader().setVisible(False)
        t.setEditTriggers(QAbstractItemView.NoEditTriggers)
        t.setSelectionBehavior(QAbstractItemView.SelectRows)
        t.setSelectionMode(QAbstractItemView.SingleSelection)
        self._fill_table(rows)
        hh = t.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.Stretch)
        for j in range(1, 6):
            hh.setSectionResizeMode(j, QHeaderView.ResizeToContents)
        lay.addWidget(t, 1)

        foot = QLabel(note or "额度按交易日清零：夜盘 20:00 起算下一个交易日。"
                             "重启程序不清零 —— 交易所记的是账户当天真正发出去的笔数。")
        foot.setObjectName("Hint")
        foot.setWordWrap(True)
        lay.addWidget(foot)

        btns = QDialogButtonBox(QDialogButtonBox.Close)
        # 系统语系给的是英文 "Close"，界面别混语言
        _btn = btns.button(QDialogButtonBox.Close)
        if _btn is not None:
            _btn.setText("关闭")
        btns.rejected.connect(self.reject)
        btns.clicked.connect(self.accept)
        lay.addWidget(btns)

    def _fill_table(self, rows: list) -> None:
        """按行重画表格（保存阈值 / 清未知桶之后都要重画）。"""
        t = self._t
        t.setRowCount(0)
        for r in rows:
            i = t.rowCount()
            t.insertRow(i)
            vals = [
                str(r.get("account") or ""),
                str(r.get("exchange") or "未知"),
                str(r.get("orders", 0)),
                str(r.get("order_limit", 0)),
                str(r.get("cancels", 0)),
                str(r.get("cancel_limit", 0)),
            ]
            for j, v in enumerate(vals):
                item = QTableWidgetItem(v)
                if j >= 2:
                    item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                if j == 4 and int(r.get("cancels", 0)) >= int(r.get("cancel_limit", 1)):
                    item.setForeground(QColor(C_BAD))
                if j == 2 and int(r.get("orders", 0)) >= int(r.get("order_limit", 1)):
                    item.setForeground(QColor(C_BAD))
                if j == 1 and not r.get("exchange"):
                    item.setForeground(QColor(C_MUTED))
                t.setItem(i, j, item)

    def _clear_unknown(self) -> None:
        """清掉今天「未知交易所」桶的计数（不动其它交易所）。

        🔴 先问再清：`clear_unknown()` 是**改计数**，不能先扣掉再弹确认 ——
        用户点「否」的时候数字已经没了。
        """
        n = sum(int(r.get("orders") or 0) + int(r.get("cancels") or 0)
                for r in (self._rows or []) if r.get("exchange") == "未知")
        if not n:
            self.lbl_saved.setText("今天没有「未知」计数，不用清")
            return
        if QMessageBox.question(
                self, "清掉「未知」计数",
                f"今天有 {n} 笔报单 / 撤单记在「未知」桶里（合约认不出交易所）。\n"
                "清掉之后这些笔数不再出现在额度表里，其它交易所的计数不受影响。\n"
                "确定清掉？") != QMessageBox.Yes:
            return
        done = daylimit.clear_unknown()
        got = daylimit.all_rows([str(r.get("account") or "") for r in (self._rows or [])])
        self._rows = got
        self._fill_table(got)
        self.lbl_saved.setText(f"已清掉「未知」计数 {done} 笔")

    def _save_limits(self) -> None:
        """保存并**当场**把表里的上限列换掉 —— 只写文件不改表，用户会以为没生效。"""
        d = riskguard.save({
            "order": self.sp_order_lim.value(),
            "cancel": self.sp_cancel_lim.value(),
            "window_on": self.chk_win.isChecked(),
            "window_sec": self.sp_win_sec.value(),
            "window_orders": self.sp_win_order.value(),
            "window_cancels": self.sp_win_cancel.value(),
        })
        t = getattr(self, "_t", None)
        for i, r in enumerate(getattr(self, "_rows", [])):
            r["order_limit"] = d["order"]
            r["cancel_limit"] = d["cancel"]
            if t is None or i >= t.rowCount():
                continue
            # 改文字而不是换 item：换 item 会把原来设好的对齐 / 颜色一起丢掉
            for col, val in ((3, d["order"]), (5, d["cancel"])):
                it = t.item(i, col)
                if it is None:
                    t.setItem(i, col, QTableWidgetItem(str(val)))
                else:
                    it.setText(str(val))
        self.lbl_saved.setText(
            f"已保存并生效：日内报单 {d['order']} / 撤单 {d['cancel']}；"
            f"窗口 {d['window_sec']} 秒内报单 {d['window_orders']} / 撤单 "
            f"{d['window_cancels']} 笔触发预警")


def limit_rows_text(rows: list) -> tuple[str, bool]:
    """状态栏那一句短的：取「用得最满」的那条。

    返回 `(文字, 是否已满)`。账户一多就只可能放一句 —— 明细去弹窗看。
    """
    if not rows:
        return "", False

    def util(r: dict) -> float:
        c = int(r.get("cancels", 0)) / max(1, int(r.get("cancel_limit", 1)))
        o = int(r.get("orders", 0)) / max(1, int(r.get("order_limit", 1)))
        return max(c, o)

    w = max(rows, key=util)
    ex = str(w.get("exchange") or "未知")
    c_ratio = int(w.get("cancels", 0)) / max(1, int(w.get("cancel_limit", 1)))
    o_ratio = int(w.get("orders", 0)) / max(1, int(w.get("order_limit", 1)))
    if c_ratio >= o_ratio:
        used, lim, what = int(w.get("cancels", 0)), int(w.get("cancel_limit", 0)), "撤单"
    else:
        used, lim, what = int(w.get("orders", 0)), int(w.get("order_limit", 0)), "报单"
    full = used >= lim
    short = f"{ex} {what} {used}/{lim}"
    return (f"⚠ {short} 已满" if full else f"日内额度 {short}"), full


#: 「策略交易和组合」页的功能说明（2026-12-09 用户要求收进弹窗）。
#: 原来这十几行 Hint 摊在策略表格下面，把表格挤掉半屏，而它一年看不了两次 ——
#: 改成表格下面一个按钮，要看再点。文本原样搬过来，一个字没改。
HELP_TEXT = (
    "双击一行 = 打开它的 K 线与绩效。按住 Ctrl 多选后点「组合报告」，"
    "看这几条策略等权组合的资金曲线。\n\n"
    "「品种价格 / 当日盈亏 / 持仓盈亏」跟着策略实时刷新（约 1 秒一次），"
    "三个数**全按理论仓算**（理论仓 = 方向 × **开仓那根定的手数**，与账户"
    "成交、台账无关；波动变了只会影响下一笔，不会改这一笔的手数）：\n\n"
    "🔴 「理论」列只在**下一根 K 线开盘**那一刻变（和实际发单同一时刻）："
    "收盘后看到的是「当天持有的那个仓」，"
    "刚收盘那根算出的新方向要等下一根开盘（夜盘 21:00 / 次日 09:00）才生效。\n\n"
    "    持仓盈亏 = (最新价 − 理论建仓价) × 理论手数 × 乘数；\n"
    "    当日盈亏 = 本**交易日**的盯市盈亏，基准分两档：\n"
    "　　　· **当日建的仓** ⇒ 基准 = 建仓价（和持仓盈亏同一个式子，两数相等）；\n"
    "　　　· **隔夜仓**　　 ⇒ 基准 = 昨交易日收盘（昨日的日盘那根，不是昨结算；"
    "夜盘归次日）。\n"
    "　　　再加上本交易日已平仓的 Σ(平仓价 − 昨收) × 手数 × 乘数 × 方向。\n\n"
    "    「当日」= **整个市场最新交易日**（夜盘归下一个交易日），"
    "不是每条策略自己最后一根 K 线那天：\n"
    "　　　夜盘 21:00 一开，有夜盘的品种已经跑到次日，而股指那类没有夜盘的"
    "还停在当天；09:30 前金融期货也都是这样。\n"
    "　　　所以**品种还没有市场最新交易日行情的，当日盈亏一律写 0**"
    "（0 = 它今天还没开盘，不赚不亏），\n"
    "　　　鼠标停在那一格上会写明「它最新只有哪天的行情」。\n\n"
    "    理论建仓价由**策略自己给出**（下单价 / K 线内触发价）。\n\n"
    "最后一行「合计」= 上面所有策略的这两个数相加（展开出来的品种行不重复计）；"
    "有策略暂时算不出来时，合计只加算得出来的部分，并在数字后面标 `*`。\n\n"
    "🔴 合计的当日盈亏**全部是同一个交易日**（整个市场最新那个）的数，"
    "可以直接相加 —— 还没走到那天的品种已经记 0，不会再出现「两天的钱混在"
    "一起」；持仓盈亏没有「哪一天」这回事，照旧全部相加。\n\n"
    "多品种 / 截面策略的名称前有 ▸：点一下名称（或者双击名称）展开成"
    "「一个品种一行」，再点名称收起 —— 支行的价格和盈亏是那个品种自己的，"
    "父行显示各品种的合计（价格没有合计，写「—」）。"
    "截面子行的「仓位」写这一腿的权重和名义额（不是本金 ÷ 品种数）。\n\n"
    "双击名称不再打开回测，双击别的列才是打开回测。\n\n"
    "「启动 / 停止」只作用于选中的那一条：账户还没连上时会把它的账户单独连上。"
)



class LibraryDialog(QDialog):
    """从策略库挑一条。两处用：加进组合、在研究页加载参数。

    会记住**上次滚到哪一行**（用户 2026-11-20：「加载策略的时候，记住滚动滑轮的
    位置，下次打开继续在这个位置，方便找策略」）。库长了以后每次打开都回到顶部，
    等于每次都要重新滚一遍找同一条。

    记的是**那一行策略的 sid** 而不只是滚动条的像素值：库中间增删过条目之后，
    像素值对应的是另一条策略，而 sid 还能找回同一条（找不到了再退回行号）。
    """

    #: `strategy_store.ui_state` 里的键。两个入口（加进组合 / 加载参数）共用 ——
    #: 它们列的是同一份库，滚到哪儿就该是哪儿
    SCROLL_KEY = "library_scroll"

    def __init__(self, items: list, parent=None, title: str = "从策略库添加",
                 hint: str = "") -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumWidth(520)
        lay = QVBoxLayout(self)
        # 🔴 面板级字号（2026-12-11 用户：「弹出框里头策略的字体可以改大些，
        # 便于观看」）。挂在对话框自己的样式表上、用类选择器限定，不污染全局 ——
        # 全局改字号会把主窗口所有表都撑变形（#208 那个坑）。
        self._items = list(items or [])

        # 搜索框：924 条策略平铺一列根本找不着（用户 2026-12-11：「策略太多，
        # 找一个策略太麻烦，增加一个搜索策略的搜索框，类似因子库的搜索功能」）。
        # 匹配范围照因子库那套：标题 / 品种 / 策略名 / 板块，全部 lowercase 子串。
        self.ed_filter = QLineEdit()
        self.ed_filter.setPlaceholderText(
            "搜索：策略名 / 品种 / 板块，比如「IC」「黑色」「多因子」")
        self.ed_filter.setClearButtonEnabled(True)
        self.ed_filter.textChanged.connect(lambda _t: self._fill())
        lay.addWidget(self.ed_filter)

        self.lst = QListWidget()
        # 字体调大（`DlgList` 是专门给这个列表的类名，见下面 setStyleSheet）
        self.lst.setObjectName("DlgList")
        self.lst.setStyleSheet(
            "QListWidget#DlgList { font-size: 14px; }"
            "QListWidget#DlgList::item { padding: 3px 2px; }")
        self.lst.itemDoubleClicked.connect(lambda _i: self.accept())
        lay.addWidget(self.lst, 1)

        # 分组标题行单独一个特征：`UserRole` 是 ("head", 标签)，选不中
        if self._items:
            self._fill()
        else:
            self.lst.addItem(QListWidgetItem("（策略库是空的）"))

        self.hint_lbl = QLabel(hint or
                               "加入组合会复制一份独立配置，之后在组合里改手数、改账户都不影响库里的模板。")
        self.hint_lbl.setObjectName("Hint")
        self.hint_lbl.setWordWrap(True)
        lay.addWidget(self.hint_lbl)

        box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        box.accepted.connect(self.accept)
        box.rejected.connect(self.reject)
        lay.addWidget(box)

        # 🔴 打开时多大（2026-11-29 用户）：「加载策略的弹出框太小了，高度增加为
        # 目前的 2.5 倍，宽度增加为目前的 2 倍」。
        # 改之前实测 520 × 286 —— 宽被 `setMinimumWidth(520)` 撑住，高是
        # `sizeHint`（列表控件不会因为条目多而变高）。所以目标 1040 × 715。
        # 基准不写死：换字体 / 换 DPI 时两个基准数会一起变，跟着缩放才对。
        # 用 `resize` 而不是抬 `minimumSize`：库有九百多条时用户还会自己拖大，
        # 这里只定「打开那一刻多大」。
        _hint = self.sizeHint()
        self.resize(max(self.minimumWidth(), _hint.width()) * 2,
                    max(240, _hint.height()) * 5 // 2)

        # 恢复滚动位置。**必须等窗口显示、列表排完版再滚**：`__init__` 里
        # viewport 还没有真实高度，`scrollToItem` 算出来的位置会被随后的
        # 布局动作冲掉（表现成「记了但没生效」）
        self._scroll_done = False
        self._saved = SStore.ui_state(self.SCROLL_KEY, {}) or {}
        self.finished.connect(lambda _r: self._save_scroll())

    def showEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        super().showEvent(event)
        if self._scroll_done:
            return
        self._scroll_done = True
        QTimer.singleShot(0, self._restore_scroll)

    def _row_of_sid(self, sid: str) -> int:
        if not sid:
            return -1
        for i in range(self.lst.count()):
            it = self.lst.item(i)
            if it is None:
                continue
            d = it.data(Qt.UserRole)
            # 分组标题行的 UserRole 是 ("head", 板块)，不能当 sid 比
            if isinstance(d, tuple):
                continue
            if str(d or "") == sid:
                return i
        return -1

    def _restore_scroll(self) -> None:
        """滚回上次那一行。sid 找不到（那条策略被删了）就退回行号。"""
        row = self._row_of_sid(str(self._saved.get("sid") or ""))
        if row < 0:
            try:
                row = int(self._saved.get("row") or 0)
            except (TypeError, ValueError):
                row = 0
        if row <= 0 or row >= self.lst.count():
            return                       # 第一行本来就是默认位置，不用滚
        # 按板块分组之后，落点可能正好是分组标题行（用户上次是滚到组头）。
        # 标题行能滚、但选不中 —— 滚它没问题，别把 current 也挪过去。
        self.lst.scrollToItem(self.lst.item(row),
                              QAbstractItemView.PositionAtTop)

    def _save_scroll(self) -> None:
        """记下**视口最上面那一行**。窗口已经关掉也照记，值不依赖可见性。"""
        try:
            idx = self.lst.indexAt(self.lst.viewport().rect().topLeft())
            row = idx.row() if idx.isValid() else 0
            it = self.lst.item(row)
            d = None if it is None else it.data(Qt.UserRole)
            SStore.put_ui_state(self.SCROLL_KEY, {
                "row": int(row),
                # 分组标题行存空串：下次按行号退回时也不会把它当成一条策略
                "sid": "" if (d is None or isinstance(d, tuple)) else str(d),
            })
        except (RuntimeError, AttributeError):
            pass                         # 控件已经销毁：这次不记就是了

    def _fill(self) -> None:
        """按搜索词过滤 + 按**板块**分组重画列表（2026-12-11 用户要求）。

        用户原话：「增加一个搜索策略的搜索框，类似因子库的搜索功能 …… 最好可以
        按照板块来分类下，这样找起来也更方便些，多品种的策略，也可以按照混合
        板块」。

        分组依据是 `SStore.sector_of_config()` **现算**的（策略库本身没有板块
        字段，存一份进 JSON 就会过期）。搜索命中的范围包含板块名本身 ⇒ 输入
        「黑色」就等于只看黑色系，和因子库「输类别名 = 只看那一类」一致。
        """
        q = ""
        if hasattr(self, "ed_filter"):
            q = self.ed_filter.text().strip().lower()
        # 记住当前选中的 sid，重画之后尽量还原，免得一输入搜索词选择就跳走
        keep = ""
        cur = self.lst.currentItem()
        if cur is not None:
            d = cur.data(Qt.UserRole)
            if isinstance(d, str):
                keep = d

        self.lst.clear()
        groups: dict[str, list] = {}
        for cfg in self._items:
            sec = SStore.sector_of_config(cfg)
            tag = "内置" if SStore.is_template(cfg.sid) else "我的"
            title = cfg.title()
            if q and not (q in title.lower()
                          or q in sec.lower()
                          or q in str(cfg.symbol).lower()
                          or q in " ".join(str(s) for s in (cfg.symbols or [])).lower()
                          or q in str(getattr(cfg, "strategy_label", lambda: "")()).lower()
                          or q in (cfg.describe() or "").lower()):
                continue
            groups.setdefault(sec, []).append((cfg, tag, title))

        if not groups:
            it = QListWidgetItem(f"　没有匹配「{self.ed_filter.text().strip()}」的策略")
            it.setFlags(Qt.NoItemFlags)
            self.lst.addItem(it)
            self._update_hint()
            return

        for sec in sorted(groups, key=SStore.sector_sort_key):
            rows = groups[sec]
            head = QListWidgetItem(f"— {sec}（{len(rows)}） —")
            head.setFlags(Qt.NoItemFlags)
            head.setData(Qt.UserRole, ("head", sec))
            f = head.font()
            f.setBold(True)
            head.setFont(f)
            head.setForeground(QColor(C_MUTED))
            self.lst.addItem(head)
            for cfg, tag, title in sorted(rows, key=lambda r: r[2]):
                it = QListWidgetItem(f"　［{tag}］{title}")
                it.setData(Qt.UserRole, cfg.sid)
                it.setToolTip(cfg.describe())
                self.lst.addItem(it)
                if keep and cfg.sid == keep:
                    self.lst.setCurrentItem(it)
        if self.lst.currentRow() < 0:
            # 默认落在第一条**可选**行（跳过分组标题）
            for i in range(self.lst.count()):
                if self.lst.item(i).flags() != Qt.NoItemFlags:
                    self.lst.setCurrentRow(i)
                    break
        self._update_hint()

    def _update_hint(self) -> None:
        """底部小字加上「当前筛出几条 / 共几条」，搜索有没有生效一眼能看出来。"""
        if not hasattr(self, "hint_lbl"):
            return
        base = ("加入组合会复制一份独立配置，之后在组合里改手数、改账户都不影响库里的模板。")
        picked = sum(1 for i in range(self.lst.count())
                     if self.lst.item(i).flags() != Qt.NoItemFlags)
        self.hint_lbl.setText(f"{base}\n策略库共 {len(self._items)} 条，"
                              f"当前列出 {picked} 条。")

    def sid(self) -> str:
        it = self.lst.currentItem()
        if it is None:
            return ""
        d = it.data(Qt.UserRole)
        return "" if d is None or isinstance(d, tuple) else str(d)


def _hint(text: str) -> QLabel:
    """表单里的一行小字说明。用 QLabel 而不是 groupbox：QSS 里没有它的样式。"""
    lbl = QLabel(text)
    lbl.setObjectName("Hint")
    lbl.setWordWrap(True)
    return lbl


def _split_key(key: str, market: str = "") -> tuple[str, str]:
    """把 `DataStore` 的键拆回配置里的 (代号, 交易所)。

    和研究页 `_current_config` 同一个口径，**不能直接用 `replay.split_key`**：
    那边为了 `key()` 能原样拼回来，A 股把代号拆成 `600000`；而配置里的 `symbol`
    一直是**带前缀的整键**（`SSE.600000`，`cn_name` / 天勤合约都要这个写法）。
    """
    k = str(key or "")
    if market == "cn_stock":
        return k, (k.split(".", 1)[0] if "." in k else "")
    if market == "cn":
        sym, _, ex = k.rpartition("_")
        return (sym or k), ex
    return k, ""


def _is_multi_cfg(cfg) -> bool:
    """这条策略能不能「展开成一个品种一行」。

    多品种等权和截面都算（2026-11-24 用户要求）：两条路在实盘里都拆成
    「一个品种一个子槽位」（`PortfolioRunner.children_of`），快照里本来就
    有逐品种的目标 / 理论 / 盈亏。区别只在钱的口径 —— 多品种按 1/N 折本金，
    截面按父级一篮子给的权重（`cross_w`）折手数。以前把截面挡在外面，是
    因为误以为「它只有权重没有手数」；现在腿上确实有手数了，没理由不显示。
    """
    try:
        return len(list(getattr(cfg, "symbols", None) or [])) >= 2
    except Exception:  # noqa: BLE001 - 坏配置不该把整页带崩
        return False


def _lots_label(lots: int, theo: int) -> str:
    """仓位格里「→ N 手」那截。**分清是哪一种手数**（用户 2026-12-04）。

    - 有理论仓（`theo != 0`）⇒ 给**开仓那一根锁下来**的手数，和回测交易记录里
      那一笔逐位相等，整笔持有期间不变；
    - 空仓 ⇒ 才是「按当前这根 ATR 现算」，必须标「现算」。

    以前一律写引擎的 `lots`（每根 bar 按**当根**止损距离重算），所以每次加载、
    每根 K 线它都会轻微变一下。用户拿它跟回测对账，自然会问「是不是没用开仓前
    的数据分配手数」—— 对，那个数字确实是现算的；但下单和「理论」列从来用的是
    锁存值，两个数不该长得一模一样。
    """
    locked = abs(int(theo or 0))
    if locked:
        return f" → {locked} 手"
    n = int(lots or 0)
    return f" → 现算 {n} 手" if n > 0 else ""


def _child_size_text(cfg) -> str:
    """展开出来的子行「仓位」列：**这个品种**分到多少钱。

    父策略那格写的是总本金（540 万）；子行要写它自己那份 ——
    `children_of` 先按品种数均分，再按 `capital_pct` 取比例，两步都要算进来，
    否则 27 个品种的行全都写着 540 万，看着像每个品种都拿全额。
    """
    n = len(list(getattr(cfg, "symbols", None) or [])) or 1
    mode = str(getattr(cfg, "sizing", "") or "capital").lower()
    if mode == "fixed":
        return f"固定 {int(getattr(cfg, 'volume', 0) or 1)} 手"
    try:
        per = float(cfg.per_symbol_principal(n))
    except Exception:  # noqa: BLE001 - 老配置没有这个方法
        per = float(getattr(cfg, "principal", 0) or 0) / n
    if mode == "risk":
        pct = float(getattr(cfg, "risk_pct", 0) or 0)
        return f"止损 {pct:g}% · {per * pct / 100 / 10000:g} 万"
    if mode == "unit":
        return "本金全额"
    pct = float(getattr(cfg, "capital_pct", 0) or 0)
    return f"资金 {pct:g}% · {per * pct / 100 / 10000:,.1f} 万"


def _cross_child_size_text(cfg, slot: dict | None = None) -> str:
    """截面子行的「仓位」：这一腿分到的**权重**和对应名义额。

    截面不能套 `_child_size_text()` 的「本金 ÷ 品种数」—— 权重是按一篮子归一
    过的（Σ|w| = 杠杆），再除 N 就把杠杆除没了。这里直接显示引擎写进槽位的
    `cross_w`：正数多头、负数空头，名义额 = 整份本金 × |权重|。
    """
    mode = str(getattr(cfg, "cross_weight", "") or "equal")
    label = {"risk": "风险平价", "equal": "等权", "score": "按分数",
             "tier": "分档"}.get(mode, mode)
    w = 0.0
    if slot:
        try:
            w = float(slot.get("cross_w", 0.0) or 0.0)
        except (TypeError, ValueError):
            w = 0.0
    if not w:
        return f"{label}权重（待算）"
    principal = float(getattr(cfg, "principal", 0) or 0)
    side = "多" if w > 0 else "空"
    return (f"{label} {side} {w:+.3f} · "
            f"{principal * abs(w) / 10000:,.1f} 万")


def _sym_text(cfg) -> str:
    """策略表「标的」列。

    多品种 / 截面只写「N 个品种」：`key()` 是清单里的第一个，写出来会让人以为
    这条策略只跑那一个（存盘里明明有 78 个）。
    """
    n = len(cfg.symbols or [])
    if n >= 2 or (cfg.family == "cross" and n):
        return f"{n} 个品种 {cfg.period}"
    return f"{cfg.key()} {cfg.period}"


def _sym_tip(cfg) -> str:
    """「标的」列的悬停说明：多品种把清单摊开前几个。"""
    syms = list(cfg.symbols or [])
    if len(syms) < 2 and cfg.family != "cross":
        return cfg.key()
    head = "、".join(syms[:8]) + ("…" if len(syms) > 8 else "")
    kind = ("截面品种池" if cfg.family == "cross"
            else "多品种等权：每个品种各跑一遍再平均")
    return f"{kind}，共 {len(syms)} 个\n{head}"


class FactorPickDialog(QDialog):
    """因子多选：`用` / `因子` / `反向` 三列 + 一个过滤框。

    为什么不复用「策略研究」页那张大表：那张表挂在 `MainWindow` 的侧边栏上，
    是**同一条策略的编辑现场**（切换策略、保存配置都认它）。组合页里的
    「设置参数」是另一份配置（`portfolio.json` 里那一条），两边共用一张表的话，
    在这个框里勾一下就把研究页正在调的因子改了 —— 正是本项目一直在防的
    「同一个东西两个出处」。

    这里只要能改**用哪几个、哪个要反向**，所以按市场过滤 + 搜索就够了。
    """

    def __init__(self, market: str, keys, reverse, single: bool = False,
                 title: str = "选择因子", parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(460, 560)
        self._single = bool(single)

        from ttrade import factors as F

        self._F = F
        want = set(keys or [])
        rev = dict(reverse or {})
        # 按市场过滤，再按类别分组排。**顺序取自注册表**（`CATEGORIES` 的次序），
        # 不按字母排 —— 用户找「动量」时是成组找的，不是按拼音找
        allowed = set(F.filter_by_market(market))
        rows: list[tuple[str, str, str]] = []
        for cat in F.categories_for_market(market):
            for k, spec in F.FACTORS.items():
                if k in allowed and spec.category == cat:
                    rows.append((k, spec.label, cat))
        # 选中但不在注册表里的（自定义因子被删了、或跨市场配置）也要列出来，
        # 否则一保存就被静默丢掉
        known = {r[0] for r in rows}
        for k in (keys or []):
            if k not in known:
                rows.insert(0, (k, F.FACTORS[k].label if k in F.FACTORS else k, "其它"))

        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 12, 12, 12)
        lay.setSpacing(8)
        self.ed_find = QLineEdit()
        self.ed_find.setPlaceholderText("输入关键字过滤（因子名 / 类别）")
        self.ed_find.textChanged.connect(self._filter)
        lay.addWidget(self.ed_find)

        self.lbl_n = _hint("")
        lay.addWidget(self.lbl_n)

        self.tbl = QTableWidget(0, 3)
        self.tbl.setHorizontalHeaderLabels(["用", "因子", "反向"])
        self.tbl.verticalHeader().setVisible(False)
        self.tbl.setSelectionMode(QAbstractItemView.NoSelection)
        self.tbl.setEditTriggers(QAbstractItemView.NoEditTriggers)
        hh = self.tbl.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.Fixed)
        hh.resizeSection(0, 34)
        hh.setSectionResizeMode(1, QHeaderView.Stretch)
        hh.setSectionResizeMode(2, QHeaderView.Fixed)
        hh.resizeSection(2, 46)
        self.tbl.setRowCount(len(rows))
        flags = Qt.ItemIsUserCheckable | Qt.ItemIsEnabled
        for i, (k, label, cat) in enumerate(rows):
            c0 = QTableWidgetItem("")
            c0.setFlags(flags)
            c0.setCheckState(Qt.Checked if k in want else Qt.Unchecked)
            c0.setData(Qt.UserRole, k)
            self.tbl.setItem(i, 0, c0)
            c1 = QTableWidgetItem(f"{label}　·　{cat}")
            c1.setData(Qt.UserRole, label)
            self.tbl.setItem(i, 1, c1)
            c2 = QTableWidgetItem("")
            c2.setFlags(flags)
            c2.setCheckState(Qt.Checked if rev.get(k) else Qt.Unchecked)
            self.tbl.setItem(i, 2, c2)
            if k in want:
                self.tbl.selectRow(i)
        self.tbl.itemChanged.connect(self._on_item)
        lay.addWidget(self.tbl, 1)

        box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        box.accepted.connect(self.accept)
        box.rejected.connect(self.reject)
        lay.addWidget(box)
        self._refresh()

    def _filter(self, text: str) -> None:
        flt = str(text or "").strip().lower()
        for i in range(self.tbl.rowCount()):
            it = self.tbl.item(i, 1)
            hit = (not flt) or flt in (it.text() if it is not None else "").lower()
            self.tbl.setRowHidden(i, not hit)

    def _on_item(self, item: QTableWidgetItem) -> None:
        """单选模式：勾一个就把别的取消掉。

        `itemChanged` 里改别的行会**递归**触发一遍，所以先 `blockSignals`。
        """
        if not self._single or item.column() != 0:
            return
        if item.checkState() != Qt.Checked:
            return
        self.tbl.blockSignals(True)
        for i in range(self.tbl.rowCount()):
            other = self.tbl.item(i, 0)
            if other is not None and other is not item:
                other.setCheckState(Qt.Unchecked)
        self.tbl.blockSignals(False)
        self._refresh()

    def _refresh(self) -> None:
        n = len(self.value()[0])
        self.lbl_n.setText(f"已选 {n} 个" + ("（单选）" if self._single else ""))

    def value(self) -> tuple[list[str], dict]:
        """(选中的因子 key 列表, {key: 反向})。顺序 = 表里的顺序。"""
        keys, rev = [], {}
        for i in range(self.tbl.rowCount()):
            c0, c2 = self.tbl.item(i, 0), self.tbl.item(i, 2)
            if c0 is None or c0.checkState() != Qt.Checked:
                continue
            k = c0.data(Qt.UserRole)
            if not k:
                continue
            keys.append(k)
            if c2 is not None and c2.checkState() == Qt.Checked:
                rev[k] = True
        return keys, rev

    def accept(self) -> None:
        if not self.value()[0]:
            QMessageBox.information(self, "还没选因子",
                                    "至少要勾一个因子（一个都不勾就退出）")
            return
        super().accept()


class EditDialog(QDialog):
    """一条组合策略的全部可调项。

    分两段，因为影响的范围不一样：

    - **执行**（手数 / 做空 / 账户）只决定实盘怎么下单；
    - **策略参数**（快线、慢线…）实盘和回测同时生效 —— 改了它，下一根 K 线的
      信号就按新参数算；
    - **回测区间**只决定「双击这条策略看哪一段历史」，实盘信号永远只用最近的
      K 线，和这个值无关。

    **交易品种**这一栏是后加的：一条策略可以同时跑一批品种（等权组合）。以前
    品种只能从「策略研究」页带过来，进了组合就再也改不了 —— 存盘里明明记着
    78 个品种，这里显示的还是第一个，想加一个只能删掉重加。
    """

    def __init__(self, cfg, accounts: list[str], parent=None,
                 universe: list[dict] | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("设置参数")
        self.setMinimumWidth(430)
        form = QFormLayout(self)

        self.ed_name = QLineEdit(cfg.name)
        self.ed_name.setPlaceholderText(cfg.title())
        form.addRow("名称", self.ed_name)

        # ---- 交易品种 ----
        # `pick` 为 None 表示这一条不动品种：截面族（品种池在研究页管）、
        # 以及调用方没递品种清单（老调用、脚本）的时候
        self.pick: SymbolPicker | None = None
        self.lbl_pick: QLabel | None = None
        self._mk = cfg.market
        if cfg.family == "cross":
            form.addRow(_hint("截面策略的品种池在「策略研究」页勾选，这里不单独设"))
        elif universe:
            self.pick = SymbolPicker("交易品种")
            self.pick.set_items(list(universe), keep=cfg.symbols)
            # 存盘里那个品种可能已经不在本地库里（换了机器、只下了一部分数据）。
            # `set_selected` 只认清单里有的键，所以这种情况下会是「一个都没勾」，
            # 而 `apply_to` 见空就不写 —— 不会因为开一次设置框把品种抹掉
            self.pick.set_selected(cfg.symbols)
            form.addRow("交易品种", self.pick)
            self.lbl_pick = _hint("")
            form.addRow("", self.lbl_pick)
            self.pick.changed.connect(self._sync_pick)
            self._sync_pick()

        # ---- 本金与仓位分配 ----
        # 默认不再是「1 手」：1 手螺纹和 1 手铜差 40 倍名义价值，同一条策略在两个
        # 品种上跑出来的风险完全不是一回事。默认按「本金 × 比例 ÷ 每手保证金」铺满。
        # 本金单独一行、不跟着口径隐藏：四种口径下它都决定净值曲线的起点。
        self.cb_size = QComboBox()
        for text, val in (("按资金分配", "capital"),
                          ("按止损金额", "risk"),
                          ("固定手数", "fixed"),
                          # 🔴 `unit` 以前**没列在这儿**，而它是 `BacktestConfig`
                          # 的默认口径（「名义敞口 = 权益，不加杠杆、不看乘数」）。
                          # 库里存着 `sizing=unit` 的策略，只要在这一页点开一次
                          # 「设置参数」再确定，`findData` 回 -1、`max(i,0)` 落到
                          # 第一项 ⇒ 静默变成 `capital`，手数从「本金全额」变成
                          # 「本金 ÷ 每手保证金」，同一条策略凭空多出十倍杠杆
                          # （2026-11-24 和「截面参数没读出来」一起发现的）
                          ("本金全额（不加杠杆）", "unit")):
            self.cb_size.addItem(text, val)
        i = self.cb_size.findData(cfg.sizing or "capital")
        self.cb_size.setCurrentIndex(max(i, 0))
        self.cb_size.setToolTip(
            "按资金：手数 = 本金 × 资金比例 ÷ 每手保证金。\n"
            "杠杆由品种自己的保证金比例决定（商品、股指约 10 倍，国债 30~50 倍）。\n"
            "按止损金额：手数 = 本金 × 止损比例 ÷（止损倍数 × ATR × 合约乘数）。\n"
            "固定手数：老的「几手」口径。\n"
            "本金全额：名义敞口就等于权益，不加杠杆也不看合约乘数（美股 / 批量脚本）。"
        )
        form.addRow("仓位分配", self.cb_size)

        self.sp_principal = QDoubleSpinBox()
        self.sp_principal.setRange(10_000, 1_000_000_000)
        self.sp_principal.setDecimals(0)
        self.sp_principal.setSingleStep(500_000)
        self.sp_principal.setSuffix(" 元")
        self.sp_principal.setValue(float(cfg.principal or 1_000_000))
        self.sp_principal.setToolTip(
            "这条策略的账户规模，默认 100 万。\n"
            "资金曲线从它起步，下面两个比例都按它折算。"
        )
        form.addRow("本金", self.sp_principal)

        self.sp_capital = QDoubleSpinBox()
        self.sp_capital.setRange(0.1, 500.0)
        self.sp_capital.setDecimals(1)
        self.sp_capital.setSingleStep(5.0)
        self.sp_capital.setSuffix(" %")
        self.sp_capital.setValue(float(cfg.capital_pct or 30.0))
        self.sp_capital.setToolTip(
            "拿本金的百分之多少开仓，默认 30%。手数按每手保证金折算，不按「几手」拍。"
        )
        form.addRow("资金比例", self.sp_capital)

        self.sp_vol = QSpinBox()
        self.sp_vol.setRange(1, 9999)
        self.sp_vol.setValue(max(1, _int(cfg.volume) or 1))
        form.addRow("固定手数", self.sp_vol)

        self.sp_risk = QDoubleSpinBox()
        self.sp_risk.setRange(0.01, 100.0)
        self.sp_risk.setDecimals(2)
        self.sp_risk.setSingleStep(0.5)
        self.sp_risk.setSuffix(" %")
        self.sp_risk.setValue(float(cfg.risk_pct or 1.0))
        self.sp_risk.setToolTip(
            "打止损时最多亏本金的百分之多少，默认 1%，手数由止损距离反推。"
        )
        form.addRow("止损比例", self.sp_risk)

        self.sp_atr = QSpinBox()
        self.sp_atr.setRange(2, 200)
        self.sp_atr.setValue(max(2, _int(cfg.stop_atr_n) or 14))
        form.addRow("止损 ATR 周期", self.sp_atr)

        self.sp_stop = QDoubleSpinBox()
        self.sp_stop.setRange(0.1, 50.0)
        self.sp_stop.setSingleStep(0.5)
        self.sp_stop.setDecimals(1)
        self.sp_stop.setValue(float(cfg.stop_mult or 5.0))
        form.addRow("止损 ATR 倍数", self.sp_stop)

        self.cb_size.currentIndexChanged.connect(self._sync_size)
        self._sync_size()

        self.chk_short = QCheckBox("允许做空")
        self.chk_short.setChecked(replay.resolve_allow_short(cfg))
        form.addRow("", self.chk_short)

        # 和研究页那对开关同一语义：只做空要先允许做空，两个都勾等于不做，
        # 所以关掉「允许做空」时「禁止做多」直接灰掉并清空
        self.chk_no_long = QCheckBox("禁止做多（只做空）")
        self.chk_no_long.setChecked(bool(getattr(cfg, "short_only", False)))
        self.chk_no_long.setEnabled(self.chk_short.isChecked())
        self.chk_short.toggled.connect(self._sync_dir)
        self.chk_no_long.toggled.connect(self._sync_dir)
        form.addRow("", self.chk_no_long)

        # 反向交易只在规则族上有意义：因子策略的方向由因子本身的正负决定，
        # 要翻方向是在研究页把因子反过来，不是在这里
        self.chk_reverse = None
        if cfg.family == "rule":
            self.chk_reverse = QCheckBox("反向交易（多 ↔ 空）")
            self.chk_reverse.setChecked(bool(getattr(cfg, "rule_reverse", False)))
            self.chk_reverse.setToolTip(
                "信号整体取反：原先做多的地方做空、原先做空的地方做多，空仓不变。\n"
                "和「策略研究」页那个开关是同一个字段，回测和实盘同时生效。"
            )
            form.addRow("", self.chk_reverse)

        # 多账户：勾几个就在几个账户上各跑一份。**一个都不勾 = 跟随默认账户**，
        # 和老配置（只有 `account` 一个字段）的语义完全一致
        self.lst_acct = QListWidget()
        self.lst_acct.setMaximumHeight(104)
        self.lst_acct.setToolTip(
            "勾几个就在几个账户上同时跑这一条策略。\n"
            "一个都不勾 = 跟随顶部的默认账户。\n\n"
            "每个账户各算各的手数（各自的本金、各自的保证金），策略参数只有一份 ——\n"
            "所以不用为每个账户复制一遍策略。")
        chosen = list(cfg.accounts or ([cfg.account] if cfg.account else []))
        # 账户名 → 柜台。柜台账户能选，但历史行情不是柜台给的，**当场标在名字上**
        # 而不是等启动后在日志里才说 —— 那时候用户已经以为配好了。
        try:
            _specs = {s.name: s for s in tqlive.load_accounts()}
        except Exception:                                # noqa: BLE001
            _specs = {}
        bad_acct: list[str] = []
        for a in accounts:
            sp = _specs.get(a)
            unsupported = sp is not None and not auto_ok(sp)
            hint = "柜台只做期货，跑不了股票策略" if unsupported else BROKER_HINT
            is_broker = (sp is not None and not unsupported
                         and getattr(sp, "backend", "tq") != "tq")
            it = QListWidgetItem(
                f"{a} —— {hint}" if (unsupported or is_broker) else a)
            it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
            it.setCheckState(Qt.Checked if a in chosen else Qt.Unchecked)
            it.setData(Qt.UserRole, a)      # 显示名带后缀，存盘只能用原始名
            if unsupported:
                it.setForeground(QColor(C_MUTED))
                bad_acct.append(a)
            self.lst_acct.addItem(it)
        # 高度按行数给：这条对话框本来就长，一个空列表也占满 104px 纯属浪费。
        # 上限还是 104（账户多的时候照旧能滚），空的时候只留一行的高度。
        self.lst_acct.setMaximumHeight(
            min(104, 26 * max(1, self.lst_acct.count()) + 8))
        form.addRow("交易账户", self.lst_acct)
        if not accounts:
            form.addRow("", _hint("还没有交易账户，先到「账户透视和交易」页添加"))
        elif bad_acct:
            form.addRow("", _hint(
                f"{len(bad_acct)} 个账户是 CTP / 融航柜台，这一页跑不了自动交易"
                "（只支持手工下单）。自动交易请勾天勤账户：快期模拟 / 天勤实盘 / 本地模拟。"))

        # ---- 策略参数 ----
        # 小数参数（vol_ratio 0.4、stop_mult 2.5）必须用 QDoubleSpinBox：
        # QSpinBox 的 setRange(int(lo), int(hi)) 会把 (0.1, 1.5) 夹成 (0, 1)，
        # 0.4 读出来是 0 —— 用户什么都没改，策略的波幅门槛就变成 0 了
        self.sp_params: dict[str, QWidget] = {}
        spec = STRATEGIES.get(cfg.rule_key) if cfg.family == "rule" else None
        if spec is not None and spec.params:
            form.addRow(_hint(f"策略参数 · {spec.label}（实盘与回测同时生效）"))
            for name, default in spec.params.items():
                lo, hi, step = spec.param_meta.get(name, (1, 1000, 1))
                cur = cfg.rule_params.get(name, default)
                if isinstance(default, float):
                    sp = QDoubleSpinBox()
                    sp.setDecimals(2)
                    sp.setRange(float(lo), float(hi))
                    sp.setSingleStep(float(step))
                else:
                    sp = QSpinBox()
                    sp.setRange(int(lo), int(hi))
                    sp.setSingleStep(max(1, int(step)))
                try:
                    sp.setValue(float(cur) if isinstance(default, float) else int(cur))
                except (TypeError, ValueError):
                    sp.setValue(default)
                self.sp_params[name] = sp
                form.addRow(param_label(spec, name), sp)
        elif cfg.family == "factor":
            # 因子策略以前这里只有一句「去研究页调」—— 于是「标准化口径」
            # （z-score / 分位）和进场阈值在实盘这一侧**完全没有入口**：
            # 实盘引擎按 `factor_cfg` 里的 `method` / `entry_z` 出信号，用户在
            # 这一页看不到也改不了，只能回研究页重调、存库、再整条重加。
            # 窗口和因子清单仍然留在研究页（那边要看因子表才选得准）
            self._build_factor_params(cfg, form)
        else:
            # 非因子族：明确清空，`getattr` 兜不住上一个框残留的属性
            self.cb_method = None
        self._build_timing_factor_params(cfg, form)

        # ---- 截面策略参数（两步）----
        # 2026-11-24 用户报「同一份配置，组合页和研究页两个结果」之后补的。
        # 当时这一页对截面策略**一个专科参数都没有**（既没有 rule_params 也没有
        # 因子块），于是「先筛池多久重排一次」「第一步 / 第二步各自用哪个周期的
        # 因子」「多空是合并分钱还是各半仓」这些只有研究页能改 —— 而研究页改完
        # 存进策略库、再加进组合，这里又看不见，用户自然会怀疑"没读出来"。
        if cfg.family == "cross":
            self._build_cross(cfg, form)
        else:
            self.cb_pool = None

        # ---- 回测区间 ----
        # 和研究页同一个控件（`gui/range_picker.py`）：年份档 + 精确起止日。
        # 两处各写一个下拉的话，档位顺序会漂，同一份配置在两边切出不同区间
        self.cb_range = RangePicker()
        self.cb_range.set_value(float(cfg.range_years or 0),
                                getattr(cfg, "bt_start", "") or "",
                                getattr(cfg, "bt_end", "") or "")
        self.cb_range.setToolTip(
            "双击这条策略时回测和看图的范围。\n"
            "实盘信号只用最近的 K 线，不受这里影响（结束日期也不会卡住实盘）。"
        )
        form.addRow("回测区间", self.cb_range)

        # 多品种写「N 个品种」：`key()` 只是清单里的第一个，写出来会让人以为
        # 这条策略只跑那一个
        n_sym = len(cfg.symbols or [])
        lab = QLabel((f"{n_sym} 个品种" if n_sym >= 2 and cfg.family != "cross"
                      else cfg.key()) + f" {cfg.period}｜{cfg.strategy_label()}")
        lab.setObjectName("Hint")
        form.addRow("策略", lab)

        box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        box.accepted.connect(self.accept)
        box.rejected.connect(self.reject)
        form.addRow(box)

    # ---- 截面策略参数（两步）------------------------------------------

    def _build_cross(self, cfg, form: QFormLayout) -> None:
        """截面策略的专科参数。**字段名和研究页一一对应**，两边读同一份存盘。

        分两段是照抄研究页的理由：第一步只决定「谁有资格进场」，第二步才决定
        「谁强谁弱、怎么分钱」。混成一片的话，改「筛池保留比例」会让人以为
        连排名也动了。
        """
        from gui.app import CROSS_SCOPES, CROSS_WEIGHTS
        from ttrade import factors as F
        from ttrade import tqdata

        self._cross_market = cfg.market
        self._f_keys = list(cfg.factor_keys or [])
        self._f_rev = dict(cfg.factor_reverse or {})
        self._pool_keys = list(cfg.cross_pool_keys or [])
        self._pool_rev = dict(cfg.cross_pool_reverse or {})

        def _per_combo(cur: str) -> QComboBox:
            """「跟随策略周期 + 各档周期」。当前值不在清单里就补进去。"""
            cb = QComboBox()
            cb.addItem("跟随策略周期", "")
            order = list(tqdata.PERIOD_ORDER)
            if cur and cur not in order:
                order.insert(0, cur)
            for p in order:
                cb.addItem(PERIOD_LABEL.get(p, p), p)
            i = cb.findData(cur or "")
            cb.setCurrentIndex(max(0, i))
            return cb

        # ---------------- 两栏并排 ----------------
        # 用户 2026-11-24：这个框竖着排了二十多行，右边还有一根滚动条，一屏看
        # 不完。而第一步 / 第二步本来就是一左一右两件事 —— 研究页那个
        # `CrossSetupDialog` 也是左右并排（参照期权 T 型报价：左边一列、右边
        # 一列、中间一道分隔）。这里照做，同时把能合的行合掉：
        # 间隔+单位、多头+空头、档数+份数 各占一行，右栏从 10 行压到 7 行。
        def _row(a, b, sa: int = 0, sb: int = 1) -> QWidget:
            """两个控件挤一行。`sa` / `sb` 是拉伸比例。"""
            w = QWidget()
            h = QHBoxLayout(w)
            h.setContentsMargins(0, 0, 0, 0)
            h.setSpacing(6)
            h.addWidget(a, sa)
            h.addWidget(b, sb)
            return w

        wrap = QWidget()
        cols = QHBoxLayout(wrap)
        cols.setContentsMargins(0, 0, 0, 0)
        cols.setSpacing(16)

        left, col1 = self._cross_column("1", "第一步 · 筛品种池",
                                        "谁有资格进场，不改方向")
        right, col2 = self._cross_column("2", "第二步 · 截面选多空",
                                         "谁强谁弱、怎么分钱")
        cols.addWidget(left, 1)
        cols.addWidget(right, 1)
        form.addRow(wrap)
        self._cross_cols = (left, right)

        # ---------------- 第一步 · 左栏 ----------------
        self.cb_pool = QComboBox()
        self.cb_pool.addItem("关闭（全部品种都参与排名）", "off")
        self.cb_pool.addItem("单因子筛池", "single")
        _pm = str(cfg.cross_pool_mode or "off")
        if _pm not in ("off", "single"):
            # multi / ml 的筛池只能在研究页配（要多因子表或训练），这里只保证
            # **显示成它本来的样子**，不许静默改成 single
            self.cb_pool.addItem(f"{_pm}（在研究页配）", _pm)
        self.cb_pool.setCurrentIndex(max(0, self.cb_pool.findData(_pm)))
        self.cb_pool.setToolTip(
            "用「能不能交易」这类慢变量筛一遍池子，再在池内排强弱。\n"
            "典型：成交额 20 日（对数）留前 60% —— 流动性差的品种不进排名，\n"
            "否则等权之后小品种的权重被放大，换手和滑点全上去了。"
        )
        col1.addRow("筛池方式", self.cb_pool)

        self.btn_pool_factor = QPushButton("")
        self.btn_pool_factor.clicked.connect(self._pick_pool_factor)
        col1.addRow("筛池因子", self.btn_pool_factor)

        self.sp_pool_pct = QDoubleSpinBox()
        self.sp_pool_pct.setRange(1.0, 100.0)
        self.sp_pool_pct.setDecimals(0)
        self.sp_pool_pct.setSingleStep(5.0)
        self.sp_pool_pct.setSuffix(" %")
        self.sp_pool_pct.setValue(float(cfg.cross_pool_pct or 60.0))
        self.sp_pool_pct.setToolTip("池里保留分数最高的百分之几。")
        col1.addRow("筛池保留", self.sp_pool_pct)

        self.sp_pool_reb = QSpinBox()
        self.sp_pool_reb.setRange(1, 240)
        self.sp_pool_reb.setValue(max(1, _int(cfg.cross_pool_reb) or 1))
        self.sp_pool_reb.setToolTip(
            "多久重排一次池子。两次重排之间**沿用上一次的池**。\n\n"
            "筛池因子是慢变量（成交额 20 日、持仓），每根 bar 重排一次不但是白算，\n"
            "盘中的抖动还会让边界品种进进出出、换手凭空变高。\n\n"
            "🔴 这一项以前没被读出来：库里存 200 天，组合页按默认 1 天跑，\n"
            "同一条策略年化 128.98% 变成 71.90%（2026-11-24）。"
        )
        self.cb_pool_unit = QComboBox()
        self.cb_pool_unit.addItem("交易日", "day")
        self.cb_pool_unit.addItem("个月", "month")
        i = self.cb_pool_unit.findData(str(cfg.cross_pool_reb_unit or "day"))
        self.cb_pool_unit.setCurrentIndex(max(0, i))
        # 「127 交易日」是一个数，不该拆成两行；拆开之后右栏就多一行要滚
        col1.addRow("筛池重排",
                    _row(self.sp_pool_reb, self.cb_pool_unit, sa=0, sb=1))

        self.cb_step1p = _per_combo(str(cfg.cross_step1_period or ""))
        self.cb_step1p.setToolTip(
            "第一步的筛池因子按哪个周期算。\n"
            "典型：策略跑 5 分钟、第一步用**日线**成交额筛池 —— 流动性是几天、\n"
            "几周的量级，拿 5 分钟成交额排名只会被当天消息面带着走。\n\n"
            "跨周期只用**已经收完**的那一根，不会把收盘结果提前灌进上午的 bar。"
        )
        col1.addRow("第一步因子周期", self.cb_step1p)

        # ---------------- 第二步 · 右栏 ----------------
        self.cb_fmode = QComboBox()
        for key, label in (("single", "单因子"), ("multi", "多因子"),
                           ("ml", "机器学习（组合页跑会现场训练）")):
            self.cb_fmode.addItem(label, key)
        i = self.cb_fmode.findData(str(cfg.factor_mode or "multi"))
        self.cb_fmode.setCurrentIndex(max(0, i))
        col2.addRow("因子模式", self.cb_fmode)

        self.btn_factors = QPushButton("")
        self.btn_factors.clicked.connect(self._pick_factors)
        col2.addRow("截面因子", self.btn_factors)

        self.cb_step2p = _per_combo(str(cfg.cross_step2_period or ""))
        self.cb_step2p.setToolTip(
            "第二步（排名 / 分强弱）按哪个周期的因子算，**和第一步互不影响**。\n"
            "典型：第一步日线筛池、第二步用 1 小时动量排名。"
        )
        col2.addRow("第二步因子周期", self.cb_step2p)

        self.sp_reb = QSpinBox()
        self.sp_reb.setRange(1, 250)
        self.sp_reb.setValue(max(1, _int(cfg.cross_rebalance) or 5))
        self.sp_reb.setToolTip(
            "多久换一次仓。按「根」时是 K 线根数（对冲模式默认），\n"
            "按「交易日 / 个月」时回测会自动按数据的实际密度折成根数。"
        )
        self.cb_reb_unit = QComboBox()
        for text, key in (("根", "bar"), ("交易日", "day"), ("个月", "month")):
            self.cb_reb_unit.addItem(text, key)
        i = self.cb_reb_unit.findData(str(cfg.cross_rebalance_unit or "bar"))
        self.cb_reb_unit.setCurrentIndex(max(0, i))
        col2.addRow("调仓间隔",
                    _row(self.sp_reb, self.cb_reb_unit, sa=0, sb=1))

        self.sp_top = QDoubleSpinBox()
        self.sp_top.setRange(1.0, 50.0)
        self.sp_top.setDecimals(0)
        self.sp_top.setSingleStep(1.0)
        self.sp_top.setSuffix(" %")
        self.sp_top.setValue(float(cfg.cross_top_pct or 10.0))
        self.sp_top.setToolTip("多头：选截面分数最强的 top X%。")
        self.sp_bot = QDoubleSpinBox()
        self.sp_bot.setRange(1.0, 50.0)
        self.sp_bot.setDecimals(0)
        self.sp_bot.setSingleStep(1.0)
        self.sp_bot.setSuffix(" %")
        self.sp_bot.setValue(float(cfg.cross_bot_pct or 10.0))
        self.sp_bot.setToolTip("空头：选截面分数最弱的 bottom X%（可以和多头不同）。")
        # 多 / 空是一对，并成一行：「多 30% 空 30%」比上下两行好读
        _legs = QWidget()
        _lh = QHBoxLayout(_legs)
        _lh.setContentsMargins(0, 0, 0, 0)
        _lh.setSpacing(4)
        _lh.addWidget(QLabel("多"))
        _lh.addWidget(self.sp_top, 1)
        _lh.addWidget(QLabel("空"))
        _lh.addWidget(self.sp_bot, 1)
        col2.addRow("多空比例", _legs)

        self.cb_weight = QComboBox()
        for key, label, tip in CROSS_WEIGHTS:
            self.cb_weight.addItem(label, key)
            self.cb_weight.setItemData(self.cb_weight.count() - 1, tip,
                                       Qt.ToolTipRole)
        i = self.cb_weight.findData(str(cfg.cross_weight or "risk"))
        self.cb_weight.setCurrentIndex(max(0, i))
        col2.addRow("资金分配", self.cb_weight)

        self.cb_scope = QComboBox()
        for key, label, tip in CROSS_SCOPES:
            self.cb_scope.addItem(label, key)
            self.cb_scope.setItemData(self.cb_scope.count() - 1, tip,
                                      Qt.ToolTipRole)
        i = self.cb_scope.findData(str(cfg.cross_weight_scope or "pooled"))
        self.cb_scope.setCurrentIndex(max(0, i))
        self.cb_scope.setToolTip(
            "分母取「多 + 空合起来」还是「各腿自己」——\n"
            "这一项决定**净敞口是否钉 0**，同一条策略两种口径能差一倍。\n"
            "复现 HL point 那类严格中性策略必须用「多空各半仓」。"
        )
        col2.addRow("分配范围", self.cb_scope)

        self.sp_tiers = QSpinBox()
        self.sp_tiers.setRange(2, 6)
        self.sp_tiers.setValue(max(2, _int(cfg.cross_tiers) or 3))
        self.sp_tiers.setPrefix("分 ")
        self.sp_tiers.setSuffix(" 档")
        self.ed_units = QLineEdit()
        # placeholder 只放一个例子：写长句会被挤成「份数 4,2,1（留空＝按 2…」，
        # 说法放 tooltip 里（两栏并排后这一格只有一百多像素宽）
        self.ed_units.setPlaceholderText("4,2,1")
        self.ed_units.setToolTip(
            "每档分配几份，从第 1 档（分数最高）往后依次给。\n"
            "留空 = 按 2 的幂递减：4,2,1（分 3 档时）。\n\n"
            "只有「资金分配」选「分档（排名越靠前给越多）」时这一项才有用。")
        self.ed_units.setText(
            "、".join(f"{u:g}" for u in (cfg.cross_tier_units or [])))
        col2.addRow("分档 / 份数",
                    _row(self.sp_tiers, self.ed_units, sa=0, sb=1))

        if str(cfg.cross_mode or "hedge") != "hedge":
            form.addRow(_hint(
                "「截面选品种 + 时序交易」的时序腿（用哪条规则 / 因子、怎么进怎么出）"
                "还在「策略研究」页调 —— 这里只调截面那两步"))

        self.cb_pool.currentIndexChanged.connect(self._sync_cross)
        self.cb_weight.currentIndexChanged.connect(self._sync_cross)
        self.cb_fmode.currentIndexChanged.connect(self._sync_cross)
        self._sync_cross()
        # 两栏等宽：右栏字段多（还有一条带 placeholder 的输入框），最小宽度天生
        # 比左栏大（实测 285 vs 580），不抹平的话左栏被挤成一条窄带、标签全成
        # 省略号。**必须在所有行都 addRow 完之后算** —— 早算时两栏都还是空的。
        _l, _r = self._cross_cols
        _w = max(_l.minimumSizeHint().width(), _r.minimumSizeHint().width())
        _l.setMinimumWidth(_w)
        _r.setMinimumWidth(_w)
        # 两栏并排之后比原来宽一倍：窄了会把「机器学习（组合页跑会现场训练）」
        # 这种长标签挤成省略号，反而更难看
        self.setMinimumWidth(max(760, 2 * _w + 80))

    def _cross_column(self, step: str, title: str,
                      sub: str) -> tuple[QWidget, QFormLayout]:
        """截面参数的一栏：徽标 + 标题 + 一句说明 + 自己的 `QFormLayout`。

        用 `QFrame#SubCard` 包起来（和研究页 `CrossSetupDialog._pane` 同一个观感）：
        两栏并排却没有任何边界时，右边那栏的「因子模式」看着像是左边「第一步因子
        周期」的下一行 —— 那正是这一块要避免的误读。

        样式直接借 `gui.cross_dialog` 的 `_TITLE` / `_HINT` / `_BADGE`：两个页面
        说的是同一件事，长得不一样反而让人以为是两套参数。
        """
        from PySide6.QtWidgets import QFrame
        from gui.cross_dialog import _BADGE, _HINT, _TITLE

        box = QFrame()
        box.setObjectName("SubCard")
        v = QVBoxLayout(box)
        v.setContentsMargins(12, 10, 12, 10)
        v.setSpacing(4)

        head = QHBoxLayout()
        head.setSpacing(8)
        badge = QLabel(step)
        badge.setStyleSheet(_BADGE)
        badge.setAlignment(Qt.AlignCenter)
        head.addWidget(badge, 0, Qt.AlignTop)
        col = QVBoxLayout()
        col.setSpacing(1)
        t = QLabel(title)
        t.setStyleSheet(_TITLE)
        s = QLabel(sub)
        s.setStyleSheet(_HINT)
        s.setWordWrap(True)
        col.addWidget(t)
        col.addWidget(s)
        head.addLayout(col, 1)
        v.addLayout(head)
        inner = QFormLayout()
        inner.setContentsMargins(0, 6, 0, 0)
        inner.setSpacing(6)
        inner.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)
        inner.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        v.addLayout(inner)
        v.addStretch(1)
        return box, inner

    def _factor_text(self, keys, rev: dict, empty: str = "（未选）",
                     limit: int = 6) -> str:
        """按钮上那行字：因子标签 + 反向标记 + 条数。"""
        from ttrade import factors as F

        ks = list(keys or [])
        if not ks:
            return empty
        names = []
        for k in ks[:limit]:
            base = str(k).split("@")[0]
            lab = F.FACTORS[base].label if base in F.FACTORS else base
            suffix = str(k)[len(base):]
            names.append(f"{lab}{suffix}" + ("↺" if rev.get(k) else ""))
        more = f" 等 {len(ks)} 个" if len(ks) > limit else ""
        return "、".join(names) + more

    def _factor_list_text(self, keys, rev: dict, per_line: int = 4) -> str:
        """完整因子清单，给 tooltip 用（按钮上只写条数）。

        右栏的「截面因子」原来把最多 6 个因子名铺在按钮上、后面跟「等 23 个」，
        最小宽度被撑到 470px —— 两栏并排之后左栏只剩 285px，长标签全成了省略号
        （2026-11-24 实测）。条数写在按钮上、清单放进 tooltip，两栏才能等宽。
        """
        from ttrade import factors as F

        ks = list(keys or [])
        if not ks:
            return ""
        names = []
        for k in ks:
            base = str(k).split("@")[0]
            lab = F.FACTORS[base].label if base in F.FACTORS else base
            suffix = str(k)[len(base):]
            names.append(f"{lab}{suffix}" + ("↺" if rev.get(k) else ""))
        lines = ["、".join(names[i:i + per_line])
                 for i in range(0, len(names), per_line)]
        return "\n".join(lines) + "\n\n（↺ = 反向）"

    def _pick_pool_factor(self) -> None:
        dlg = FactorPickDialog(self._cross_market, self._pool_keys,
                              self._pool_rev, single=True,
                              title="筛池因子（单因子）", parent=self)
        if dlg.exec() == QDialog.Accepted:
            self._pool_keys, self._pool_rev = dlg.value()

    def _pick_factors(self) -> None:
        dlg = FactorPickDialog(self._cross_market, self._f_keys, self._f_rev,
                              single=self.cb_fmode.currentData() == "single",
                              title="截面因子", parent=self)
        if dlg.exec() == QDialog.Accepted:
            self._f_keys, self._f_rev = dlg.value()

    def _sync_cross(self) -> None:
        """按「筛池开关 / 资金分配」把用不上的行灰掉，按钮文字跟着刷新。

        灰掉而不是隐藏：`QFormLayout.setRowVisible` 在老 Qt 上没有，而且这些
        参数一旦藏起来，用户会以为「没这一项」。
        """
        if getattr(self, "cb_pool", None) is None:
            return
        pool_on = self.cb_pool.currentData() != "off"
        # 第一步因子周期也算「筛池」的一部分：池子关掉之后它读都不读，
        # 留着可点只会让人以为筛池还在起作用
        for w in (self.btn_pool_factor, self.sp_pool_pct, self.sp_pool_reb,
                  self.cb_pool_unit, self.cb_step1p):
            w.setEnabled(pool_on)
        self.btn_pool_factor.setText(
            self._factor_text(self._pool_keys, self._pool_rev,
                              empty="点这里选一个筛池因子"))
        multi = self.cb_fmode.currentData() != "single"
        # 按钮上只写「几个因子」，完整清单进 tooltip —— 见 `_factor_list_text`
        _n = len(self._f_keys)
        self.btn_factors.setText(
            (f"{_n} 个因子 · 点这里改" if _n else "点这里选截面因子")
            + ("" if multi else "（只取第一个）"))
        _tip = self._factor_list_text(self._f_keys, self._f_rev)
        self.btn_factors.setToolTip(_tip + "\n\n点这里改因子和方向" if _tip
                                    else "点这里选截面因子")
        tier_on = self.cb_weight.currentData() == "tier"
        for w in (self.sp_tiers, self.ed_units):
            w.setEnabled(tier_on)

    def _apply_cross(self, cfg) -> None:
        """把这一块写回配置。字段名和研究页**逐个对应**，漏一个就是又一条曲线。"""
        if getattr(self, "cb_pool", None) is None:
            return
        cfg.cross_pool_mode = self.cb_pool.currentData() or "off"
        cfg.cross_pool_keys = list(self._pool_keys)
        cfg.cross_pool_reverse = dict(self._pool_rev)
        cfg.cross_pool_pct = float(self.sp_pool_pct.value())
        cfg.cross_pool_reb = int(self.sp_pool_reb.value())
        cfg.cross_pool_reb_unit = self.cb_pool_unit.currentData() or "day"
        cfg.cross_step1_period = self.cb_step1p.currentData() or ""

        cfg.factor_mode = self.cb_fmode.currentData() or "multi"
        keys = list(self._f_keys)
        # 单因子模式只认第一个：`score_panel` 在 single 下本来也只取 keys[0]，
        # 留着 16 个会让「因子」那一列显示 16 个而实际只用了 1 个
        if cfg.factor_mode == "single" and len(keys) > 1:
            keys = keys[:1]
        cfg.factor_keys = keys
        cfg.factor_reverse = dict(self._f_rev)
        cfg.cross_step2_period = self.cb_step2p.currentData() or ""

        cfg.cross_rebalance = int(self.sp_reb.value())
        cfg.cross_rebalance_unit = self.cb_reb_unit.currentData() or "bar"
        cfg.cross_top_pct = float(self.sp_top.value())
        cfg.cross_bot_pct = float(self.sp_bot.value())
        cfg.cross_weight = self.cb_weight.currentData() or "risk"
        cfg.cross_weight_scope = self.cb_scope.currentData() or "pooled"
        cfg.cross_tiers = (int(self.sp_tiers.value())
                           if cfg.cross_weight == "tier" else 0)
        units: list[float] = []
        for tok in str(self.ed_units.text() or "").replace("，", ",").split(","):
            tok = tok.strip()
            if not tok:
                continue
            try:
                v = float(tok)
            except ValueError:
                continue
            if v > 0:
                units.append(v)
        cfg.cross_tier_units = units

    def _sync_dir(self, _checked: bool = False) -> None:
        """方向两个开关联动，和研究页同一套规则（见 `MainWindow._sync_dir_flags`）。"""
        allow = self.chk_short.isChecked()
        self.chk_no_long.setEnabled(allow)
        if not allow and self.chk_no_long.isChecked():
            self.chk_no_long.blockSignals(True)
            self.chk_no_long.setChecked(False)
            self.chk_no_long.blockSignals(False)

    def _sync_size(self) -> None:
        """只显示当前口径用得上的字段，免得一堆数字看不出哪个生效。

        本金不参与这个开关：四种口径下它都决定净值曲线的起点。
        """
        mode = self.cb_size.currentData()
        form = self.layout()
        if form is None:
            return
        for w, on in ((self.sp_capital, mode == "capital"),
                      (self.sp_vol, mode == "fixed"),
                      (self.sp_risk, mode == "risk"),
                      (self.sp_atr, mode == "risk"),
                      (self.sp_stop, mode == "risk")):
            try:
                form.setRowVisible(w, on)
            except (TypeError, AttributeError):   # 老 Qt 没有这个重载
                pass

    def _sync_pick(self) -> None:
        """勾选变了就改下面那行小字：一眼看出现在是单品种还是多品种。"""
        if self.pick is None or self.lbl_pick is None:
            return
        picked = [k for k in self.pick.selected() if k]
        n = len(picked)
        if n >= 2:
            self.lbl_pick.setText(
                f"多品种：{n} 个，每个品种各跑一遍再等权平均。"
                "实盘会拆成 n 个槽位，每个品种分到 1/n 的本金"
            )
        elif n == 1:
            self.lbl_pick.setText(f"单品种：{picked[0]}")
        else:
            self.lbl_pick.setText("一个都没勾 —— 保存时品种保持不变")

    def apply_to(self, cfg) -> None:
        cfg.name = self.ed_name.text().strip()
        cfg.sizing = self.cb_size.currentData() or "capital"
        # 界面收百分比，配置里存本金 + 百分比（`capital` / `risk_amount` 是
        # property，按本金折算出来，不用也不能直接赋）
        cfg.principal = float(self.sp_principal.value())
        cfg.capital_pct = float(self.sp_capital.value())
        cfg.risk_pct = float(self.sp_risk.value())
        cfg.stop_atr_n = int(self.sp_atr.value())
        cfg.stop_mult = float(self.sp_stop.value())
        cfg.volume = self.sp_vol.value()
        cfg.note = "short" if self.chk_short.isChecked() else "long"
        cfg.short_only = bool(self.chk_no_long.isChecked() and self.chk_short.isChecked())
        # 显示名可能带「实时行情/下单走柜台…」后缀，存盘只认 `UserRole` 里的原始
        # 账户名 —— 拿 text 存会把后缀写进 `cfg.accounts`，下次就找不到这个账户
        picked = [self.lst_acct.item(i).data(Qt.UserRole)
                  or self.lst_acct.item(i).text()
                  for i in range(self.lst_acct.count())
                  if self.lst_acct.item(i).checkState() == Qt.Checked]
        cfg.accounts = picked
        cfg.account = picked[0] if picked else ""
        if self.sp_params:
            cfg.rule_params = {k: sp.value() for k, sp in self.sp_params.items()}
        if self.chk_reverse is not None:
            cfg.rule_reverse = self.chk_reverse.isChecked()
        cfg.range_years, cfg.bt_start, cfg.bt_end = self.cb_range.value()
        # 截面两步的专科参数（筛池 / 跨周期 / 腿数 / 分配范围）。不在这一页的
        # 策略没有这些控件，`_apply_cross` 自己会跳过
        self._apply_cross(cfg)
        # 因子那一侧的标准化口径 / 进场阈值（因子族 + 截面时序腿）
        self._apply_factor_params(cfg)
        self._apply_timing_factor_params(cfg)

        if self.pick is not None:
            picked = [k for k in self.pick.selected() if k]
            if picked:
                # `key()` 是拼出来的，反向拆要按市场走：A 股的键自带交易所前缀
                # （`SSE.600000`），一律按 `_` 拆会拆出一个不存在的交易所
                sym, ex = _split_key(picked[0], self._mk)
                cfg.symbol, cfg.exchange = sym, ex
                # 只勾了一个就退回单品种：留着一份单元素清单的话，`symbols`
                # 会一直返回它，之后改了 `symbol` 也不生效
                cfg.multi_symbols = list(picked) if len(picked) >= 2 else []

    # ---- 因子口径（z-score / 分位）与阈值 ------------------------------
    #
    # 实盘引擎出信号读的是 `factor_cfg` 里的 `method` / `entry_z` / `exit_z`
    # （见 `ttrade/replay.factor_config`）。这一页以前一个入口都没有：
    # 用户要看「这条策略到底按 z 还是按分位算分」，只能回研究页翻。
    #
    # 控件只在需要时存在（`cb_method is None` = 这条策略没有这一组），
    # `_apply_*` 见 None 就跳过 —— 截面 / 规则族不该被写进一份空配置。

    @staticmethod
    def _cfg_num(fc: dict, key: str, default: float) -> float:
        try:
            v = float((fc or {}).get(key, default))
        except (TypeError, ValueError):
            return float(default)
        return float(default) if v != v else v          # NaN 也回默认

    def _build_factor_common(self, fc: dict, form, p: str = "") -> None:
        """口径 + 进场 / 离场阈值。因子族和截面时序腿共用。

        `p` 是属性名前缀：因子族用空串（`cb_method` / `sp_entry_z`），截面
        时序腿用 `"t"`（`cb_tmethod` / `sp_tentry_z`）。两套控件同时可能出现在
        同一张表里，共用 `self.` 上的同名槽位会互相覆盖。
        """
        from gui.app import FACTOR_PARAMS

        cb = QComboBox()
        # 文案和研究页**逐字一致**：两边说的不是一回事的话，用户会以为自己
        # 切错了版本。`rank` 那一档在引擎里叫分位
        for text, val, tip in (
            ("z-score（±4 截断）", "z",
             "减去窗口均值、除以标准差，再按 ±4 截断。动量 / 波动这类接近正态"
             "的因子用它。"),
            ("分位（±4 映射）", "rank",
             "同一窗口内的排名映射到 ±4（中位 0、最高 +4、最低 −4）。\n"
             "对极端值免疫，代价是丢掉幅度（涨 2% 和涨 20% 可能同一档）。\n\n"
             "⚠ 阈值不等价：z 的 1.0 ≈ 84 分位，分位的 1.0 只有 62.5 分位。\n"
             "想保持同样的交易频率，切到分位后阈值要放大到 2~2.5 倍。"),
        ):
            cb.addItem(text, val)
            cb.setItemData(cb.count() - 1, tip, Qt.ToolTipRole)
        cb.setToolTip(
            "分数怎么标准化 —— 直接决定「同一个进场阈值有多难触发」。\n"
            "改它等于换了一套阈值语义，进场 / 离场阈值要跟着看一遍。")
        i = cb.findData(str(fc.get("method") or "z"))
        cb.setCurrentIndex(max(0, i))
        setattr(self, f"cb_{p}method", cb)
        form.addRow("标准化口径", cb)

        # 窗口单位：**实盘出信号也读它**（`FactorConfig.window_unit` 决定
        # `window=252` 是 252 根还是 252 个交易日）。两档在 1 小时线上差十倍：
        # 252 根 ≈ 2 个月、252 交易日 ≈ 1100 根。实测同一份因子策略
        # 根 → +105.62% / 324 笔、交易日 → +205.78% / 298 笔。
        # 以前这一页也没有入口，实盘跑的和研究页看到的可能根本不是一条策略。
        wu = QComboBox()
        for text, val, tip in (
            ("交易日", "day", "252 = 一年。换到分钟周期会自动折算根数。"),
            ("根（旧口径）", "bar",
             "252 = 最近 252 根 bar（1 小时上约 2 个月）。\n"
             "3.9.12 之前存的策略是这一档。"),
        ):
            wu.addItem(text, val)
            wu.setItemData(wu.count() - 1, tip, Qt.ToolTipRole)
        wu.setToolTip(
            "「标准化窗口」那个数的单位 —— 实盘信号按它折算，改了下一根就生效。\n"
            "和研究页是同一个字段（`factor_cfg.window_unit`），存库 / 导入导出都跟着走。")
        # 与回放和实盘共用旧存档的读取规则，避免确认参数时把根数写成交易日。
        unit = str(replay.factor_config(fc).window_unit or "bar").strip().lower()
        j = wu.findData("bar" if unit == "bar" else "day")
        wu.setCurrentIndex(max(0, j))
        setattr(self, f"cb_{p}wunit", wu)
        form.addRow("窗口单位", wu)

        spins: dict[str, QDoubleSpinBox] = {}
        # 键必须是 `factor_cfg` 里的字段名（`FACTOR_PARAMS` 按它取量程），
        # 括号里那句只是标签。写成 `("entry_z", "进场阈值")` 这种反过来的顺序，
        # `FACTOR_PARAMS.get` 取不到就一路落到默认 1.0，而控件照样摆在界面上
        # —— 看起来完全正常，存盘时把用户调过的 2.2 换成 1.0（自检踩到过）。
        for key, tip in (
            ("entry_z",
             "分数越过它才开仓：> 阈值开多，< −阈值开空。"),
            ("exit_z",
             "分数回落到它以内就平仓。可以取负：−1 = 要反向跌到 −1 才平，"
             "中间那段「方向已不对但还没坐实」照样拿着。"),
        ):
            label, lo, hi, step, default = FACTOR_PARAMS.get(
                key, (key, 0.1, 3.0, 0.1, 1.0))
            sp = QDoubleSpinBox()
            sp.setDecimals(2)
            sp.setRange(float(lo), float(hi))
            sp.setSingleStep(float(step))
            sp.setValue(self._cfg_num(fc, key, default))
            sp.setToolTip(tip)
            setattr(self, f"sp_{p}{key}", sp)
            spins[key] = sp
            form.addRow(label, sp)
        # 迟滞：离场阈值高过进场阈值的话，分数刚过线就同时满足出场条件，
        # 每根 bar 都在开平之间抖。研究页是拿滑杆上限堵死的，这里同理
        se, sx = spins["entry_z"], spins["exit_z"]

        def _tie(v, _sx=sx):
            cap = min(float(_sx.maximum()), float(v) - 0.05)
            _sx.setMaximum(max(float(_sx.minimum()), cap))

        se.valueChanged.connect(_tie)
        _tie(se.value())
        form.addRow(_hint(
            "这两个阈值和「策略研究」页是同一份参数，实盘 / 回测同时生效。"
            "窗口和因子清单仍在研究页（那边要看因子表才选得准）。"))

    def _build_factor_params(self, cfg, form) -> None:
        fc = dict(getattr(cfg, "factor_cfg", None) or {})
        form.addRow(_hint("因子参数（实盘与回测同时生效）"))
        self._build_factor_common(fc, form, "")

    def _apply_factor_params(self, cfg) -> None:
        """口径 / 窗口单位 / 阈值写回 `factor_cfg`。

        **只改这几项**，其余字段原样保留 —— 整份盖掉会把窗口数值、因子周期、
        出场规则一起冲了（那些还在研究页管）。
        """
        cb = getattr(self, "cb_method", None)
        if cb is None or str(getattr(cfg, "family", "")) != "factor":
            return
        fc = dict(getattr(cfg, "factor_cfg", None) or {})
        fc["method"] = cb.currentData() or "z"
        wu = getattr(self, "cb_wunit", None)
        if wu is not None:
            fc["window_unit"] = "bar" if str(wu.currentData()) == "bar" else "day"
        fc["entry_z"] = float(self.sp_entry_z.value())
        fc["exit_z"] = float(self.sp_exit_z.value())
        cfg.factor_cfg = fc

    def _timing_fc(self, cfg) -> dict | None:
        """截面「选品种」模式下时序腿的因子配置；用不着就 None。

        对冲模式没有单腿进出场（研究页 `_rebuild_fparams` 是同一判据），摆上去
        只会让人以为调了有用。
        """
        if str(getattr(cfg, "family", "")) != "cross":
            return None
        if str(getattr(cfg, "cross_mode", "hedge") or "hedge") != "select":
            return None
        if str(getattr(cfg, "timing_family", "rule") or "rule") != "factor":
            return None
        return dict(getattr(cfg, "timing_factor_cfg", None) or {})

    def _build_timing_factor_params(self, cfg, form) -> None:
        fc = self._timing_fc(cfg)
        self.cb_tmethod = None
        self.sp_tentry_z = None
        self.sp_texit_z = None
        if fc is None:
            return
        form.addRow(_hint("时序腿因子参数（选品种后按它进场 / 离场）"))
        self._build_factor_common(fc, form, "t")

    def _apply_timing_factor_params(self, cfg) -> None:
        cb = getattr(self, "cb_tmethod", None)
        if cb is None or self._timing_fc(cfg) is None:
            return
        fc = dict(getattr(cfg, "timing_factor_cfg", None) or {})
        fc["method"] = cb.currentData() or "z"
        wu = getattr(self, "cb_twunit", None)
        if wu is not None:
            fc["window_unit"] = "bar" if str(wu.currentData()) == "bar" else "day"
        fc["entry_z"] = float(self.sp_tentry_z.value())
        fc["exit_z"] = float(self.sp_texit_z.value())
        cfg.timing_factor_cfg = fc


# ------------------------------------------------------------------ 页面


class PortfolioPage(QWidget):
    """策略交易和组合。"""

    # 补完数据要让主窗口把 DataStore 的缓存丢掉，否则这一页还在用补之前那份
    data_updated = Signal()
    # 当天还没更新宏观 / 基本面时，请主窗口转给 DataPage 起那条链
    # （2026-12-11 用户：「启动全部 / 启动工作区时，如果当天还没更新就补一次」）。
    # 参数是 `with_edb`：这次要不要顺带跑基本面。
    macro_refresh_requested = Signal(bool)

    def __init__(self, loader=None, parent=None, universe=None, tail=None) -> None:
        super().__init__(parent)
        # loader(market, key, period) -> DataFrame | None。主窗口把它的 DataStore
        # 递进来 —— 这一页自己不该再扫一遍数据目录（那是几秒钟的事）。
        self._loader = loader
        # tail(market, key, period, df) -> DataFrame | None。「库尾 → 现在」那段：
        # 借已有会话补最新 K 线，和单品种回测用的是同一个 `DataStore.fetch_tail`。
        # 没接（脚本 / 自检）就只拼引擎推过的实时段，图停在库尾，不报错。
        self._tail = tail
        # universe(market) -> list[dict]。改品种要用：设置参数里那个勾选面板得知道
        # 这个市场有哪些品种。和 loader 一样由主窗口递进来，这一页不自己扫盘
        self._universe = universe
        # 策略池：`portfolio.json` 里那一份，参数只有这一处。工作区只记
        # 「谁在里面、分到多少本金」，见 `ttrade/workspace_store.py`
        self._pool = SStore.load_portfolio()
        all_ws = WS.load_workspaces(self._pool)
        # 已关闭的分页不进 `_wss`（页签/渲染/启动遍历都只看它），但写盘时要
        # 带上 —— 见 `_save_ws()`
        self._wss = [w for w in all_ws if not getattr(w, "closed", False)]
        self._closed = [w for w in all_ws if getattr(w, "closed", False)]
        self._ws = self._active_ws()
        self._items = []
        # 实测占用：sid -> PL.Usage。「量一下占用」之后才有，切工作区不清空 ——
        # 同一条策略换个工作区，它**历史回测里**平均压多少钱是不变的
        #
        # 🔴 但「不变」的只是**占用金额的绝对值**，而它是在**量测那一刻**的本金
        # 下量出来的。本金/占用百分比后来改了（应用分配、切工作区、手改），这份
        # 快照就跟不上，切工作区或应用分配后必须走 `_rebase_usages()` 折算 ——
        # 否则预览表和策略表都会显示上一轮的「本金(前)」，看着像没保存
        self._usages: dict = {}
        self._measure_done = 0
        self._measure_bad: list[str] = []
        # 量占用的后台线程（它和「查看回测」是两条独立的路，不共线程）
        self._ms_thread: QThread | None = None
        self._ms_worker = None
        self._accounts = tqlive.load_accounts()
        self._chase = SStore.load_chase()
        # 监控设置：账户多久重读一次（用户 2026-11-23）。落 `monitor.json`，
        # 引擎起来时也从这里读 —— 界面上改完立刻下发到在跑的 runner
        self._monitor = SStore.load_monitor()
        self._snaps: dict[str, dict] = {}
        # 监控范围：只盯着这几个账户（空 = 全监控）。用户 2026-11-23 要求
        # 「配置需要选择监控哪个账户，没有选的账户就不做监控」。
        # 落 `ui_state`：它是纯显示偏好，丢了不影响策略/台账（和滚动位置同一份）
        self._watch: list[str] = self._load_watch()
        # sid -> 快照里的 slot（单账户时的主来源）
        self._slot_view: dict[str, dict] = {}
        # sid -> {账户: slot}。多账户策略在每个账户上各有一个槽位，`_slot_view`
        # 只会留下最后写进来的那个 —— 想显示「这条策略在每个账户上分别多少手」
        # 就得留着这份。单账户时两个结构内容一致
        self._slot_multi: dict[str, dict] = {}
        # 多品种策略在列表里「展开 / 收起」的状态（存父 sid）。展开后每个品种
        # 单独一行，看得到它自己的目标、手数和状态 —— 27 个品种混成一行时，
        # 「哪个品种没开出来」根本看不出来（2026-11-19 用户要的）
        self._expanded: set[str] = set()
        # 双击「多品种名称」= 展开，可双击的两次 release 会各自发一次 clicked，
        # 那两次 clicked 会先展开再收起，净效果等于没点。双击时打一个时间戳，
        # 窗口内的 clicked 直接忽略
        self._no_toggle_ts = 0.0
        # 当前表格每一行对应什么：{"kind": "parent"|"child", "cfg":…, "key":…}
        self._rows: list[dict] = []
        self._render_ts = 0.0                     # 上次重画两张表的时刻
        # 「整个市场最新交易日」—— 这一轮渲染用的那个（`_market_day()` 算）。
        # 当日盈亏全部摆到这一天上：还没交易到这一天的品种记 0（用户 2026-12-02）
        self._mtd = ""
        self._mon_sig = None                      # 监控表上次画的内容
        # 单策略视图的实时 K 线。`_live_base` 是本地库里的历史，实时段每 5 秒
        # 拼一次 —— 引擎订的是实时行情，界面却只画本地库，打开一看停在几天前，
        # 用户会以为策略没在跟数据。`_live_busy` 防重入：请求发出去了、快照
        # 还没回来时再发一次，只会排一串没用的活。
        self._live_cfg = None
        self._live_base = None
        self._live_sid = ""
        self._live_busy = False
        self._live_req = 0.0
        # 多品种 / 截面：逐品种那份历史底 + 「品种 → 正在跑的子策略 sid」。
        # 单品种那套字段（`_live_sid` / `_live_base`）继续原样用，别把两条路
        # 搅在一个变量里 —— 一处当 DataFrame、一处当 dict，出错时很难查。
        self._live_kind = "single"      # single / multi / cross
        self._live_syms: dict[str, str] = {}
        self._live_sid_sym: dict[str, str] = {}
        # 屏上此刻画到哪一根 bar。`_apply_live` 用它判「是不是来了新 bar」：
        # 新 bar 才把回测**整份重跑**（交易记录 / 因子 / 阶段 / 绩效一起更新），
        # 同一根 bar 内的价格跳动仍然只重画 K 线
        self._live_last_bar = None
        # 图上缺交易日时的提示键（(首日, 末日)），同一条只提示一次
        self._live_seam = None
        self._live_timer = QTimer(self)
        self._live_timer.setInterval(5000)
        self._live_timer.timeout.connect(self._poll_live)
        # 补数据的后台线程。同时只允许一个 —— 两个 update_aux 并发写同一批
        # CSV 会互相覆盖
        self._data_thread: QThread | None = None
        self._data_worker = None
        # 训练模型的后台线程。同样只允许一个 —— 两个训练会往同一批产物
        # 文件里写，写一半被另一个覆盖就坏掉了
        self._train_thread: QThread | None = None
        self._train_worker = None
        # 「查看回测 / 组合报告」的后台线程。多品种一次是 N 遍策略计算，
        # 机器学习还要各训几十折，同步跑窗口会「未响应」
        self._view_thread: QThread | None = None
        self._view_worker = None
        self._view_mode = ""          # single / combo，回来时决定怎么出图
        self._view_missing: list[str] = []
        self._view_payload = None     # 单品种：原始行情，出图时当实时段的底
        self._views: dict[str, tuple[QTabWidget, ResultView]] = {}
        self.ctl = PortfolioController(self)
        self._build()
        self._load_chase_widgets()
        self._chase_hint(self._chase)
        self._monitor_hint()
        self.reload()

        # 「日内额度」按钮要**不跑策略也自己更新**：手动下单同样计入额度
        # （2026-12-14），不能等 `on_state` 才刷新 —— 那要等策略跑起来。
        self._limit_timer = QTimer(self)
        self._limit_timer.setInterval(3000)
        self._limit_timer.timeout.connect(self._refresh_limit_btn)
        self._limit_timer.start()

        self.ctl.snapshot.connect(self._on_snapshot)
        self.ctl.log.connect(self._on_log)
        self.ctl.failed.connect(self._on_failed)
        self.ctl.stopped.connect(self._on_stopped)

    # ---------------------------------------------------------- 构建

    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # 两页：管理界面 / 结果视图。用 QStackedWidget 而不是弹窗 —— 弹窗里塞
        # 五个带 matplotlib 的页签，窗口一小图表就糊成一片，还得再调一次尺寸。
        self.stack = QStackedWidget()
        self.stack.addWidget(self._build_manage())
        self.stack.addWidget(self._build_view_page())
        root.addWidget(self.stack, 1)

    def _build_manage(self) -> QWidget:
        page = QWidget()
        root = QVBoxLayout(page)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(10)
        root.addWidget(self._build_top())

        split = QSplitter(Qt.Horizontal)
        split.addWidget(self._build_strategy_card())
        split.addWidget(self._build_monitor_card())
        split.setSizes([760, 460])
        root.addWidget(split, 1)

        root.addWidget(self._build_chase_card())
        return page

    def _build_view_page(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)

        bar = QWidget()
        bar.setObjectName("Card")
        bl = QHBoxLayout(bar)
        bl.setContentsMargins(12, 6, 12, 6)
        bl.setSpacing(10)
        self.btn_back = QPushButton("← 返回策略列表")
        self.btn_back.setObjectName("Ghost")
        self.btn_back.clicked.connect(lambda: self.stack.setCurrentIndex(0))
        bl.addWidget(self.btn_back)

        self.lbl_view = QLabel("")
        self.lbl_view.setStyleSheet("font-size: 13px; font-weight: 600; color: #0f172a;")
        bl.addWidget(self.lbl_view, 1)
        lay.addWidget(bar)

        # 单策略视图和组合视图各建一次、常驻不销毁：销毁要停 QTimer、要防
        # 已排队的重绘打到已删的画布上，切回来还得重建五个页签。留着更省事，
        # 代价只是多几 MB 的 Figure。
        self._view_stack = QStackedWidget()
        lay.addWidget(self._view_stack, 1)
        return page

    def _ensure_view(self, kind: str) -> tuple[QTabWidget, ResultView]:
        hit = self._views.get(kind)
        if hit is not None:
            return hit
        tabs = QTabWidget()
        view = ResultView(kind, self)
        for title, w in view.pages():
            tabs.addTab(w, title)
        view.status.connect(self.lbl_view.setText)
        self._view_stack.addWidget(tabs)
        self._views[kind] = (tabs, view)
        return tabs, view

    def _show_view(self, kind: str, title: str) -> None:
        tabs, _view = self._ensure_view(kind)
        self._view_stack.setCurrentWidget(tabs)
        self.lbl_view.setText(title)
        self.stack.setCurrentIndex(1)

    def _build_top(self) -> QWidget:
        card = QWidget()
        card.setObjectName("Card")
        lay = QHBoxLayout(card)
        lay.setContentsMargins(12, 8, 12, 8)
        lay.setSpacing(8)

        lay.addWidget(QLabel("默认账户"))
        self.cb_acct = QComboBox()
        self.cb_acct.setMinimumWidth(200)
        self.cb_acct.setToolTip("组合里没单独指定账户的策略，都用这个账户")
        lay.addWidget(self.cb_acct)

        self.btn_start = QPushButton("启动全部")
        self.btn_start.setToolTip("启动**所有工作区**里启用的策略（按账户合并连接）")
        self.btn_start.clicked.connect(self._start_all)
        lay.addWidget(self.btn_start)

        self.btn_start_ws = QPushButton("启动工作区")
        self.btn_start_ws.setToolTip(
            "只启动当前分页这个工作区：**其他工作区不动**"
            "（正在跑的原样继续，不会因为点了这里被停掉）；账户连接不动")
        self.btn_start_ws.clicked.connect(self._start_workspace)
        lay.addWidget(self.btn_start_ws)

        self.btn_stop_ws = QPushButton("停止工作区")
        self.btn_stop_ws.setObjectName("Ghost")
        self.btn_stop_ws.setEnabled(False)
        self.btn_stop_ws.setToolTip(
            "只停止当前分页这个工作区的策略：其他工作区继续跑"
            "（撤在途单、保留理论仓），账户连接不动")
        self.btn_stop_ws.clicked.connect(self._stop_workspace)
        lay.addWidget(self.btn_stop_ws)

        self.btn_stop = QPushButton("停止全部")
        self.btn_stop.setObjectName("Ghost")
        self.btn_stop.setEnabled(False)
        self.btn_stop.clicked.connect(self._stop_all)
        lay.addWidget(self.btn_stop)

        # 账户登录 / 行情源控件不放在这一页（2026-11-30 用户要求）：会话是
        # 平台级共享的，「账户透视和交易」页已经有完整的登录 + 行情源 + 连接/
        # 断开，这里再放一份是冗余，还容易让人以为是两个独立会话。这里只留
        # 运行状态灯（在跑几条 / 接了几个账户）。

        self.lbl_dot = QLabel("●")
        self.lbl_dot.setStyleSheet(f"color: {C_IDLE}; font-size: 15px;")
        lay.addWidget(self.lbl_dot)
        self.lbl_conn = QLabel("未启动")
        self.lbl_conn.setObjectName("Hint")
        lay.addWidget(self.lbl_conn)
        # 交易所对日内报单 / 撤单次数有硬上限，**而且每个交易所各算各的**。
        # 这里只放一句最短的（用得最满的那条），点开看全部 —— 以前把每个账户
        # 的 `报单 x/1000 · 撤单 y/500` 全拼进这个 QLabel，账户一多就挤成一长条
        # 被截断（2026-11-30 用户：「显示这个信息现在挤在这边看不全了」）。
        self.btn_limit = QPushButton("日内额度")
        self.btn_limit.setObjectName("Hint")
        self.btn_limit.setFlat(True)
        self.btn_limit.setCursor(Qt.PointingHandCursor)
        self.btn_limit.setToolTip("点开看每个账户、每个交易所的报单 / 撤单用量")
        self.btn_limit.clicked.connect(self._show_limits)
        self._limit_rows: list = []
        # 🔴 按钮本身摆到页面底部的「追单设置」那一栏（2026-12-09 用户要求：
        # 「放在最后一次用市价的后面」）。它是个偶尔点开的诊断入口，占着顶部
        # 工具栏一排是浪费 —— 账户一多那里就挤。这里只负责「建好 + 连好信号」，
        # 摆放交给 `_build_chase_card`（它在 `_build_top` 之后跑，对象已在）。

        lay.addStretch(1)
        # 行情源已移到「账户透视和交易」页（2026-11-30 用户要求，平台级共享
        # 一条会话，两页各放一份是冗余）。本页由 RunnerWorker 直接用全局
        # MarketFeed，不需要在这里再摆一个切换框。
        self.lbl_msg = QLabel("")
        self.lbl_msg.setObjectName("Hint")
        lay.addWidget(self.lbl_msg)
        return card

    def _card(self, title: str) -> tuple[QWidget, QVBoxLayout, QHBoxLayout]:
        card = QWidget()
        card.setObjectName("Card")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(12, 10, 12, 10)
        lay.setSpacing(6)
        head = QHBoxLayout()
        t = QLabel(title)
        t.setObjectName("SectionTitle")
        head.addWidget(t)
        head.addStretch(1)
        lay.addLayout(head)
        return card, lay, head

    def _table(self, headers: list[str], stretch: int = 0) -> QTableWidget:
        t = QTableWidget(0, len(headers))
        t.setHorizontalHeaderLabels(headers)
        t.verticalHeader().setVisible(False)
        t.setEditTriggers(QAbstractItemView.NoEditTriggers)
        t.setSelectionBehavior(QAbstractItemView.SelectRows)
        t.setSelectionMode(QAbstractItemView.SingleSelection)
        t.setShowGrid(False)
        h = t.horizontalHeader()
        for i in range(len(headers)):
            h.setSectionResizeMode(
                i, QHeaderView.Stretch if i == stretch else QHeaderView.ResizeToContents
            )
        return t

    def _build_strategy_card(self) -> QWidget:
        card, lay, head = self._card("策略列表")

        self.btn_view = QPushButton("查看回测")
        self.btn_view.setToolTip("打开这一条策略的 K 线与信号 / 绩效 / 因子分析 / 交易记录 / 阶段分析")
        self.btn_view.clicked.connect(self._open_single)
        head.addWidget(self.btn_view)

        self.btn_combo = QPushButton("组合报告")
        self.btn_combo.setObjectName("Ghost")
        self.btn_combo.setToolTip("按住 Ctrl 选中多条策略，看它们等权组合起来的资金曲线")
        self.btn_combo.setEnabled(False)
        self.btn_combo.clicked.connect(self._open_combo)
        head.addWidget(self.btn_combo)

        btn_lib = QPushButton("从策略库添加")
        btn_lib.setObjectName("Ghost")
        btn_lib.clicked.connect(self._add_from_library)
        head.addWidget(btn_lib)

        # 这一页的策略要用到展期 / 期权因子时，本地快照过期了信号就是死的。
        # 数据管理页也能补，但那要切页、还要把市场周期对一遍 —— 就地补一次更顺
        self.btn_data = QPushButton("补数据")
        self.btn_data.setObjectName("Ghost")
        self.btn_data.setToolTip(
            "补期货主力日线 + 展期 / 期权衍生数据（近一年，只补本地缺的部分）。\n"
            "衍生数据是期权 IV、期限结构那些因子的来源；几天没开程序，它们就停在几天前。"
        )
        self.btn_data.clicked.connect(self._supplement_data)
        head.addWidget(self.btn_data)

        btn_edit = QPushButton("设置参数")
        btn_edit.setObjectName("Ghost")
        btn_edit.setToolTip("改本金与仓位分配（资金比例 / 止损比例 / 固定手数）、账户、"
                            "策略参数（快线慢线…）和回测区间")
        btn_edit.clicked.connect(self._edit_selected)
        head.addWidget(btn_edit)

        # 机器学习策略：训练一次、存成 .pkl，实盘就直接用它算信号（不重训）。
        # 没有产物也能跑，只是每根 bar 要把整段历史重走一遍（几十秒），
        # 5 分钟周期追不上 —— 所以这一条对机器学习策略才有用
        self.btn_train = QPushButton("训练模型")
        self.btn_train.setObjectName("Ghost")
        self.btn_train.setToolTip(
            "离线训练这条机器学习策略，把模型存成 .pkl。\n"
            "训完实盘就直接用这些模型算信号（只预测，不重训）—— "
            "实测 65 因子 × 26 万根 5m 的策略，重训要 34 秒/品种，"
            "用产物只要 3 秒。\n"
            "多品种策略每个品种训一份；截面机器学习整篮子训一份相对强弱模型。")
        self.btn_train.clicked.connect(self._train_selected)
        head.addWidget(self.btn_train)

        btn_toggle = QPushButton("启动 / 停止")
        btn_toggle.setObjectName("Ghost")
        btn_toggle.setToolTip(
            "只启停选中的这一条。\n"
            "账户的连接还没起来时，会**只**把它拉起来（不等「启动全部」）；\n"
            "判断依据是它此刻在不在跑，不是存盘的开关键。")
        btn_toggle.clicked.connect(self._toggle_selected)
        head.addWidget(btn_toggle)

        btn_del = QPushButton("删除")
        btn_del.setObjectName("Ghost")
        btn_del.setToolTip("只把它从**当前工作区**拿掉。别的分页还在用它时，策略池里留着")
        btn_del.clicked.connect(self._del_selected)
        head.addWidget(btn_del)

        # 工作区分页 + 资金分配。放在策略表**上面**：先选是哪个组合，再看组合里
        # 有哪几条 —— 顺序反过来的话，切一次分页就要在上面和下面之间来回找
        self.ws_bar = WorkspaceBar()
        self.ws_bar.switched.connect(self._ws_switch)
        self.ws_bar.create.connect(self._ws_create)
        self.ws_bar.rename.connect(self._ws_rename)
        self.ws_bar.remove.connect(self._ws_remove)
        self.ws_bar.export_workspace.connect(self._ws_export)
        self.ws_bar.import_workspace.connect(self._ws_import)
        self.ws_bar.open_workspace.connect(self._ws_open)
        self.ws_bar.save_workspace.connect(self._ws_save)
        # 「关闭工作区」= 从页签收起、配置留本地（用户 2026-12-14：和停止运行
        # 不是一回事）。「打开工作区」子菜单负责把它们放回来。
        self.ws_bar.close_workspace.connect(self._ws_close)
        self.ws_bar.reopen_workspace.connect(self._ws_reopen)
        self.ws_bar.measure.connect(self._measure_usages)
        self.ws_bar.preview.connect(self._alloc_preview)
        self.ws_bar.total_changed.connect(self._ws_total)
        self.ws_bar.mode_changed.connect(self._ws_mode)
        self.ws_bar.basis_changed.connect(self._ws_basis)
        self.ws_bar.knob_changed.connect(self._ws_knob)
        lay.addWidget(self.ws_bar)

        self.tbl_strat = self._table(
            ["名称", "标的", "策略", "仓位", "账户", "理论", "状态",
             "品种价格", "当日盈亏", "持仓盈亏",
             "平均开仓占用", "峰值占用", "利用率"]
        )
        # 多选是为了组合报告。双击原来是「启动 / 停止」，但那个动作有同名按钮，
        # 而「看一眼这条策略的历史表现」没有别的入口 —— 双击给后者更值。
        self.tbl_strat.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.tbl_strat.doubleClicked.connect(self._on_row_double)
        # 多品种 / 截面策略：点一下名称展开成「一个品种一行」，再点收起。
        # 注意 `cellClicked` 是 (row, col) 两个 int，**不是** QModelIndex ——
        # 早先按 QModelIndex 写，单击时 `index.column()` 抛 AttributeError，
        # 被 PySide 吞掉，表现成「点一下没反应」（2026-11-19 用户反馈）
        self.tbl_strat.cellClicked.connect(self._on_cell_clicked)
        self.tbl_strat.itemSelectionChanged.connect(self._sync_buttons)
        lay.addWidget(self.tbl_strat, 1)

        # 说明文字 2026-12-09 用户要求收进弹窗：原来十几行 Hint 把策略表格
        # 挤掉半屏，而它一年看不了两次。改成一行按钮放在原处，要看再点。
        self.btn_help = QPushButton("策略交易和组合功能说明")
        self.btn_help.setObjectName("Ghost")
        self.btn_help.setCursor(Qt.PointingHandCursor)
        self.btn_help.setToolTip("表格里每个数怎么来的、哪些按理论仓算")
        self.btn_help.clicked.connect(self._show_help)
        help_row = QHBoxLayout()
        help_row.addWidget(self.btn_help)
        help_row.addStretch(1)
        lay.addLayout(help_row)
        return card

    def _sync_buttons(self) -> None:
        """选中几条就改一次按钮：只有一条时「组合报告」没有意义。"""
        cfgs = self._selected_cfgs()
        n = len(cfgs)
        self.btn_combo.setEnabled(n >= 2)
        self.btn_combo.setText(f"组合报告（{n}）" if n >= 2 else "组合报告")
        self.btn_view.setEnabled(n >= 1)
        # 「训练模型」只对机器学习策略有意义。规则策略没有模型可训，
        # 按钮亮着只会让人以为点一下有用
        is_ml = bool(cfgs) and (cfgs[0].factor_mode or "") == "ml" \
            and ((cfgs[0].family or "") == "factor"
                 or (cfgs[0].family or "") == "cross")
        self.btn_train.setEnabled(is_ml and n >= 1)
        self.btn_train.setVisible(is_ml or n == 0)
        if is_ml:
            n_sym = len(cfgs[0].symbols or []) if cfgs[0].family == "cross" \
                else len(cfgs[0].multi_symbols or [])
            # 已经训过的品种数标在按钮上 —— 用户一眼能看出「还差几个没训」，
            # 不用点进去才发现
            done = self._trained_count(cfgs[0])
            if done and n_sym >= 2:
                self.btn_train.setText(f"训练模型（{done}/{n_sym} 已训）")
            elif n_sym >= 2:
                self.btn_train.setText(f"训练模型（{n_sym} 个品种）")
            else:
                self.btn_train.setText("训练模型")

    @staticmethod
    def _trained_count(cfg) -> int:
        """这条策略里已经有训练产物的品种数。截面 ML 只有一份（父 sid）。"""
        try:
            from ttrade import ml_artifact as MLA

            if str(getattr(cfg, "family", "") or "") == "cross":
                from ttrade import cross_ml

                return 1 if os.path.exists(cross_ml.artifact_path(cfg.sid)) else 0
            syms = list(cfg.multi_symbols or [])
            if len(syms) < 2:
                syms = [cfg.key()]
            n = 0
            for k in syms:
                sym, ex = _split_key(k, cfg.market)
                sid = (f"{cfg.sid}#{sym}_{ex}" if len(cfg.multi_symbols or []) >= 2
                       else cfg.sid)
                if os.path.exists(MLA.artifact_path(sid)):
                    n += 1
            return n
        except Exception:  # noqa: BLE001
            return 0

    def _build_monitor_card(self) -> QWidget:
        card, lay, head = self._card("监控器")

        btn_align = QPushButton("一键对齐")
        btn_align.setToolTip("让账户持仓与策略列表完全一致：托管合约补到理论持仓，\n"
                             "没有策略在管的仓位平掉（会先弹确认框）")
        btn_align.clicked.connect(self._align)
        head.addWidget(btn_align)

        # 🔴 刷新（2026-11-23 用户要求）：比对结果缓存 5 秒、持仓引用 2 秒才重挂一次，
        # 成交之后想马上确认「齐没齐」，等缓存过期太难受。这个按钮把那两个节拍
        # 一起清零，再让引擎重读一遍持仓。
        btn_refresh = QPushButton("刷新")
        btn_refresh.setToolTip("重新读一遍账户持仓、立刻重算「哪些合约需要对」\n"
                              "（只在监控范围内的账户；不动任何仓位）")
        btn_refresh.clicked.connect(self._refresh_monitor)
        head.addWidget(btn_refresh)

        # 监控账户：只盯着勾选的那几个。没勾的账户不进这张表、也不参与一键对齐
        btn_watch = QPushButton("监控账户")
        btn_watch.setToolTip("选要监控哪几个账户。没勾的账户：不进监控器、\n"
                             "也不被「一键对齐」动（默认全选）")
        btn_watch.clicked.connect(self._pick_watch)
        head.addWidget(btn_watch)

        # 监控设置：账户多久重读一次（用户 2026-11-23 要求）。
        # 原话「一键对齐的刷新时间改为每 5 秒刷新一次……目前 1-2 秒太少」——
        # 太快会和报单抢「每秒一个查询」的名额，见 `MonitorConfig`。
        btn_mon = QPushButton("监控设置")
        btn_mon.setToolTip("设置监控器 / 一键对齐**多久重读一次账户**（1~60 秒）。\n"
                           "太快会和报单抢柜台的查询名额，默认 5 秒。\n"
                           "要「此刻就准」请点「刷新」，它不受这个周期限制")
        btn_mon.clicked.connect(self._pick_monitor)
        head.addWidget(btn_mon)

        # 多账户时同一个合约会在两张连接里各出现一次，必须带上账户才分得清
        self.tbl_mon = self._table(
            ["账户", "合约", "策略理论", "账户实际", "差额", "说明"], stretch=5
        )
        lay.addWidget(self.tbl_mon, 1)

        self.lbl_mon = QLabel("一致")
        self.lbl_mon.setObjectName("Hint")
        self.lbl_mon.setWordWrap(True)
        lay.addWidget(self.lbl_mon)

        # 当前的重读周期。用户调过之后必须看得见，否则「怎么还是 5 秒」
        self.lbl_mon_sec = QLabel("")
        self.lbl_mon_sec.setObjectName("Hint")
        self.lbl_mon_sec.setWordWrap(True)
        lay.addWidget(self.lbl_mon_sec)
        return card

    def _build_chase_card(self) -> QWidget:
        card = QWidget()
        card.setObjectName("Card")
        lay = QHBoxLayout(card)
        lay.setContentsMargins(12, 10, 12, 10)
        lay.setSpacing(8)

        t = QLabel("追单设置")
        t.setObjectName("SectionTitle")
        lay.addWidget(t)

        self.chk_chase = QCheckBox("启用")
        self.chk_chase.setToolTip("关掉之后策略发出的委托就一直挂着，不撤不追")
        lay.addWidget(self.chk_chase)

        lay.addWidget(QLabel("等"))
        self.sp_wait = QSpinBox()
        self.sp_wait.setRange(1, 600)
        self.sp_wait.setSuffix(" 秒")
        self.sp_wait.setMinimumWidth(78)
        self.sp_wait.setToolTip("委托挂多久没成交就撤掉重报")
        lay.addWidget(self.sp_wait)

        lay.addWidget(QLabel("未成交则撤单重报，最多追"))
        self.sp_retry = QSpinBox()
        self.sp_retry.setRange(0, 50)
        self.sp_retry.setSuffix(" 次")
        self.sp_retry.setMinimumWidth(78)
        lay.addWidget(self.sp_retry)

        lay.addWidget(QLabel("每次追"))
        self.sp_ticks = QSpinBox()
        self.sp_ticks.setRange(0, 200)
        self.sp_ticks.setSuffix(" 跳")
        self.sp_ticks.setMinimumWidth(78)
        self.sp_ticks.setToolTip("按盘口对价，每次往成交方向多让几跳")
        lay.addWidget(self.sp_ticks)

        self.chk_market = QCheckBox("最后一次用市价")
        lay.addWidget(self.chk_market)

        # 日内额度（每个账户 × 每个交易所的报单 / 撤单用量）：2026-12-09 用户
        # 要求从顶部工具栏挪到这里、跟在「最后一次用市价」后面。文案和配色仍由
        # `_refresh_limits` 每份快照刷（用满时红底白字）。
        lay.addWidget(self.btn_limit)

        lay.addStretch(1)
        self.lbl_chase = QLabel("")
        self.lbl_chase.setObjectName("Hint")
        lay.addWidget(self.lbl_chase)

        for w in (self.chk_chase, self.chk_market):
            w.toggled.connect(self._save_chase)
        for w in (self.sp_wait, self.sp_retry, self.sp_ticks):
            w.valueChanged.connect(self._save_chase)
        return card

    # ---------------------------------------------------------- 数据

    def reload(self) -> None:
        """从磁盘重读组合与账户。切回本页时调，能看到「策略研究」里刚加的那条。

        已关闭的工作区**不进 `_wss`**：页签、渲染、`启动全部` 的遍历都只看
        `_wss`，把它们混进去就会「关掉了还在跑」。但写盘时必须带上（否则关闭
        一次等于删掉），所以单独存在 `_closed` 里。
        """
        self._pool = SStore.load_portfolio()
        all_ws = WS.load_workspaces(self._pool)
        self._wss = [w for w in all_ws if not getattr(w, "closed", False)]
        self._closed = [w for w in all_ws if getattr(w, "closed", False)]
        self._ws = self._active_ws()
        self._sync_ws()
        self._accounts = tqlive.load_accounts()
        self._reload_accounts()
        self._fill_strategies()
        self._render()

    # ---------------------------------------------------------- 工作区

    def _active_ws(self):
        """当前分页对应的那个工作区。文件里记的那个 id 找不到就退回第一个。

        `active` 指的如果是个已关闭的工作区（比如刚把它关掉），就退回第一个
        还开着的 —— 不然重开程序会停在一个看不见的分页上。
        """
        if not self._wss:
            # 全关掉了：给一个空的新分页。它没有成员，`load_workspaces` 会把它
            # 过滤掉，所以就算落了盘也不会变成「默认组合」幽灵页
            self._wss = [WS.new_workspace(WS.DEFAULT_NAME)]
        cur = WS.active_id()
        for w in self._wss:
            if w.id and w.id == cur:
                return w
        return self._wss[0]

    def _ws_index(self) -> int:
        for i, w in enumerate(self._wss):
            if w is self._ws:
                return i
        return 0

    def _sync_ws(self) -> None:
        """把「当前工作区」摊成 `_items`，并刷新工具条。

        `_items` 是**解析出来的副本**：`principal` 用工作区给的那份，不是策略池
        里那份。后面所有渲染 / 回放 / 启动读的都是它，所以「这个工作区分了多少钱」
        全页只有一个来源。
        """
        if self._ws is None:
            self._ws = self._active_ws()
        cfgs, missing = WS.resolve(self._ws, self._pool)
        # 本工作区是否参与运行 = 策略自己的开关 ∧ 成员的开关
        for c in cfgs:
            m = self._ws.find(str(getattr(c, "sid", "") or ""))
            if m is not None:
                c.enabled = bool(c.enabled and m.enabled)
        self._items = cfgs
        if missing:
            self._on_log(f"有 {len(missing)} 条策略已不在策略池里，本工作区跳过")
        self._rebase_usages()
        bar = getattr(self, "ws_bar", None)
        if bar is not None:
            bar.set_workspaces([w.name or "未命名" for w in self._wss], self._ws_index())
            bar.set_closed([(str(w.id), w.name or "未命名")
                            for w in getattr(self, "_closed", [])])
            bar.set_state(self._ws.live_total(self._pool), self._ws.mode,
                          self._ws.basis, getattr(self._ws, "knob", "split"))

    def _save_ws(self) -> None:
        # 🔴 必须把 `_closed` 一起写回去。只写 `_wss` 的话，「关闭」就等于
        # 「删除」—— 文件里那一条被整份重写冲掉了，再点「打开工作区」什么
        # 都找不到。这是这套「关闭」实现的唯一致命点。
        WS.save_workspaces(list(self._wss) + list(getattr(self, "_closed", [])),
                           self._ws.id if self._ws else "")

    def _rebase_usages(self) -> None:
        """把内存里的实测占用折算到**当前配置**（本金 / 占用百分比）。

        为什么要单列一步：`_usages` 是「量占用」那一刻的快照，里面记的
        `principal` / `capital_pct` 是**当时**的配置。应用分配之后配置变了，
        快照不会自己变 —— 直接拿它算预览，「本金(前)」永远是应用前的值，用户
        看到的就是「点了应用没保存、下次又回到原来的」。

        `PL.rebase()` 幂等（折算完会把基准更新成当前值），所以这里可以放心地
        在 `_sync_ws()` 里反复调用：切工作区、改本金、应用分配之后都会走到。
        """
        us = getattr(self, "_usages", None)
        if not us:
            return
        for c in self._items:
            sid = str(getattr(c, "sid", "") or "")
            u = us.get(sid)
            if u is None:
                continue
            us[sid] = PL.rebase(
                u, float(getattr(c, "principal", 0) or 0),
                float(getattr(c, "capital_pct", 0) or 0),
                capital=float(getattr(c, "capital", 0) or 0),
                sizing=str(getattr(c, "sizing", "") or "capital"))

    def _ws_switch(self, i: int) -> None:
        if not (0 <= i < len(self._wss)):
            return
        if self._wss[i] is self._ws:
            return
        self._ws = self._wss[i]
        # 只记「停在哪个分页」，不重写整个文件 —— 二十几条本金为了一个 id
        # 整份重写一遍，写一半崩了就是配置全丢
        WS.set_active(self._ws.id)
        self._sync_ws()
        self._fill_strategies()
        self._render()
        # 引擎不跟着切：运行是**按账户**合并所有工作区的，切页签只是换个视角。
        # 这里提醒一句，免得用户以为「切走了就等于停了」
        if self.ctl.running:
            self._on_log(f"已切到「{self._ws.name}」。运行中的策略不受影响 —— "
                         "启动是跨工作区按账户合并的")

    def _ws_create(self) -> None:
        name, ok = QInputDialog.getText(self, "新建工作区", "名字", text="新组合")
        if not ok:
            return
        w = WS.new_workspace((name or "").strip() or "新组合",
                             total=float(self._ws.live_total(self._pool)) if self._ws else 0.0)
        self._wss.append(w)
        self._ws = w
        self._save_ws()
        self._sync_ws()
        self._fill_strategies()
        self._render()
        self._on_log(f"已新建工作区「{w.name}」。切换分页后用「从策略库添加」往里加策略")

    def _ws_rename(self) -> None:
        if self._ws is None:
            return
        name, ok = QInputDialog.getText(self, "工作区改名", "名字",
                                        text=self._ws.name or "")
        if not ok or not (name or "").strip():
            return
        self._ws.name = name.strip()
        self._save_ws()
        self._sync_ws()

    def _ws_dirty(self) -> bool:
        """内存里的工作区配置和磁盘上的不一致？

        存在意义：关闭 = 把这一页从列表里收起来，**配置必须已经落盘**才安全。
        现在每条改动（总资金 / 分配方式 / 校准 / 调整 / 增删成员）都立刻
        `_save_ws()`，所以正常情况恒 False；留这道检查是给以后新加编辑入口兜底
        —— 万一哪天有人加了「改完不保存」的控件，关闭时会先提醒一句，
        而不是把那一页收起来、下次打开发现改动没了。
        """
        try:
            disk = {str(d.get("id") or ""): d for d in (WS._raw().get("items") or [])
                    if isinstance(d, dict)}
        except Exception:                    # noqa: BLE001
            return False
        for w in list(self._wss) + list(getattr(self, "_closed", [])):
            d = disk.get(str(w.id))
            if d is None:
                return True                  # 磁盘上根本没有这条
            cur = w.to_dict()
            for k in ("name", "mode", "basis", "knob", "account", "note"):
                if str(d.get(k, "") or "") != str(cur.get(k, "") or ""):
                    return True
            try:
                if abs(float(d.get("total") or 0) - float(cur.get("total") or 0)) > 1e-6:
                    return True
            except (TypeError, ValueError):
                return True
            # 成员：sid + 本金 + 开关，逐条比（顺序不敏感才可靠，先排序）
            a = sorted((str(m.get("sid")), round(float(m.get("principal") or 0), 6),
                        bool(m.get("enabled", True)))
                       for m in (d.get("members") or []) if isinstance(m, dict))
            b = sorted((str(m.get("sid")), round(float(m.get("principal") or 0), 6),
                        bool(m.get("enabled", True)))
                       for m in (cur.get("members") or []) if isinstance(m, dict))
            if a != b:
                return True
        return False

    def _ws_close(self) -> None:
        """关闭工作区：从页签里收起来，**配置留在本地**，随时能再打开。

        用户 2026-12-14 明确的三件事：
          · 「关闭是把工作区从目前列表里头删除，但配置在本地还保留着」；
          · 「打开工作区又可以打开了」—— 所以「打开工作区」是个子菜单，
            里面列着已关闭的那些；
          · 「如果关闭的工作区没有保存，要提醒下保存」。

        和「停止运行」的区别：停止是**运行时**状态（策略不跑了，页签还在，
        配置一个字不改）；关闭是**配置**状态（页签消失，落盘保存）。
        关闭时顺手把它停掉 —— 页签都看不见了，还让它悄悄跑是最坏的情况。
        """
        if self._ws is None:
            return
        w = self._ws
        title = w.name or "未命名"
        if self._ws_dirty():
            r = QMessageBox.question(
                self, "有改动还没保存",
                f"工作区「{title}」有改动还没写到本地。\n\n"
                "关闭会把它从页签里收起来（配置保留，之后可从「打开工作区」再打开）。\n"
                "要先把改动保存下来吗？",
                QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel,
                QMessageBox.Save)
            if r == QMessageBox.Cancel:
                return
            if r == QMessageBox.Save:
                self._save_ws()
        # 页签要没了，就别让它还在后台跑
        self._stop_ws(w)
        WS.set_closed(w.id, True)
        self.reload()
        self._on_log(f"已关闭工作区「{title}」：从页签收起，配置仍在本地"
                     "（「工作区管理 → 打开工作区」可以再打开）")

    def _ws_reopen(self, wid: str) -> None:
        """把已关闭的工作区重新打开，并切到它。"""
        wid = str(wid or "")
        if not wid:
            return
        name = ""
        for w in getattr(self, "_closed", []):
            if str(w.id) == wid:
                name = w.name or "未命名"
                break
        WS.set_closed(wid, False)
        try:
            WS.set_active(wid)           # 打开之后直接停在它上面，省一次点击
        except Exception:                # noqa: BLE001
            pass
        self.reload()
        self._on_log(f"已重新打开工作区「{name or wid}」")

    def _ws_remove(self) -> None:
        if self._ws is None:
            return
        if len(self._wss) <= 1:
            self._on_failed("至少留一个工作区")
            return
        n = len(self._ws.members)
        msg = (f"删除工作区「{self._ws.name}」？\n"
               f"里面有 {n} 条策略的本金分配。\n"
               "策略本身还在策略池里：如果别的分页也在用它，那边不受影响；"
               "没有任何分页再用它时才会从池子里清掉。")
        if QMessageBox.question(self, "删除工作区", msg) != QMessageBox.Yes:
            return
        dead = self._ws
        self._wss = [w for w in self._wss if w is not dead]
        self._ws = self._wss[0]
        # 被删工作区独占的策略，从池子里一并清掉（没人用了）。
        # 🔴 这里必须把**已关闭**的分页也算进「还在用」—— 否则删掉 A 会顺手
        # 把只有已关闭的 B 引用的策略从池子里清掉，B 一打开全是空的。
        used = set()
        for w in list(self._wss) + list(getattr(self, "_closed", [])):
            used.update(w.sids())
        for sid in dead.sids():
            if sid and sid not in used:
                SStore.remove_from_portfolio(sid)
        self._save_ws()
        self.reload()
        self._on_log(f"已删除工作区「{dead.name}」")

    def _ws_export(self) -> None:
        """把全部工作区连同依赖存成 .cqw。

        只导当前分页没用：运行是跨工作区按账户合并的，导出去少了别的分页，
        在另一台机器上就不是原来那个组合了。
        """
        from ttrade import portable as PORT
        from ttrade.paths import user_dir

        if not self._wss and not getattr(self, "_closed", []):
            self._on_failed("没有工作区可导出")
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "导出工作区", os.path.join(user_dir(), "组合工作区.cqw"),
            "工作区包 (*.cqw)")
        if not path:
            return
        if not path.lower().endswith(".cqw"):
            path += ".cqw"
        # 已关闭的分页也要进包：导出是**备份**，收起来的那几页同样是用户配的，
        # 漏掉的话换台机器就找不回来了
        try:
            n, missing = PORT.export_workspaces(
                list(self._wss) + list(getattr(self, "_closed", [])), path)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self, "导出失败", str(exc))
            return
        msg = f"已导出 {n} 个工作区（连同策略配置与自定义因子）到 {path}"
        if missing:
            msg += (f"\n\n注意：有 {len(missing)} 条成员的 sid 在策略池里找不到配置，"
                    "导出的包里也补不上，导入后需要重新绑定。")
        QMessageBox.information(self, "导出工作区", msg)
        self._on_log(msg)

    def _ws_save(self) -> None:
        """只保存**当前**工作区（「导出全部」是另一件事）。

        为什么要有这个：整机迁移用「导出全部」，但日常更常见的是「把手上这一套
        配资方案单独存一份」—— 比如拿给同事试、或者改参数之前先备份。以前只能
        导出全部再手动删别的分页，等于让人手工做一遍减法。
        """
        from ttrade import portable as PORT
        from ttrade.paths import user_dir

        if self._ws is None:
            self._on_failed("没有工作区可保存")
            return
        # 默认文件名取工作区名，去掉 Windows 不允许出现在路径里的字符 ——
        # 名字里有「/」或「：」时 `getSaveFileName` 会静默跳到别的目录
        safe = (self._ws.name or "工作区").translate(
            {ord(c): "_" for c in '\\/:*?"<>|'})
        path, _ = QFileDialog.getSaveFileName(
            self, "保存当前工作区",
            os.path.join(user_dir(), f"{safe}.cqw"), "工作区包 (*.cqw)")
        if not path:
            return
        if not path.lower().endswith(".cqw"):
            path += ".cqw"
        try:
            n, missing = PORT.export_workspaces([self._ws], path)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self, "保存失败", str(exc))
            return
        msg = (f"已保存工作区「{self._ws.name}」（{len(self._ws.members)} 条成员，"
               f"本金合计 {self._ws.live_total(self._pool) / 10000:,.1f} 万）到 {path}")
        if missing:
            msg += (f"\n\n注意：有 {len(missing)} 条成员在策略池里找不到配置，"
                    "包里补不上，打开后需要重新绑定。")
        QMessageBox.information(self, "保存工作区", msg)
        self._on_log(msg)

    def _ws_load(self, path: str, switch: bool) -> None:
        """载入 .cqw 的公共部分。

        `switch=True` 是「打开」：停在包里那个工作区；`switch=False` 是「导入」：
        把 active 按回原处，页签不动。两者的**唯一**差别就是这一句，其余（落地
        依赖、reload、报结果）完全一样 —— 所以不写两份，写两份迟早只改一处。
        """
        from ttrade import portable as PORT

        old = WS.active_id()
        try:
            rep = PORT.import_workspaces(path)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self, "打开失败" if switch else "导入失败", str(exc))
            return
        if not switch and old:
            # `import_workspaces` 内部会把 active 改成包里最后一个工作区
            # （见 `portable._import_workspaces`）。点的是「导入」不是「切换」，
            # 所以按回去；按不回去（原 id 被覆盖掉了）就留在包里那个，反正
            # 用户马上会看到页签，不会以为数据丢了。
            try:
                WS.set_active(old)
            except Exception:            # noqa: BLE001
                pass
        self.reload()
        name = self._ws.name if self._ws is not None else ""
        head = "打开工作区" if switch else "导入工作区"
        msg = f"{head}：{rep.summary()}"
        if switch and name:
            msg += f"\n\n已切到「{name}」。"
        msg += "\n\n已经启动的策略仍在跑旧配置，要让导入的参数生效请停止后重新启动。"
        QMessageBox.information(self, head, msg)
        self._on_log(msg)

    def _ws_open(self) -> None:
        """打开 .cqw：载入并切到包里那个工作区。"""
        from ttrade.paths import user_dir

        path, _ = QFileDialog.getOpenFileName(
            self, "打开工作区", user_dir(), "工作区包 (*.cqw)")
        if not path:
            return
        self._ws_load(path, switch=True)

    def _ws_import(self) -> None:
        """导入 .cqw：依赖先落地，再合工作区；sid 原样保留；**不换页签**。"""
        from ttrade.paths import user_dir

        path, _ = QFileDialog.getOpenFileName(
            self, "导入工作区", user_dir(), "工作区包 (*.cqw)")
        if not path:
            return
        self._ws_load(path, switch=False)

    def _ws_total(self, v: float) -> None:
        if self._ws is None:
            return
        self._ws.total = float(v or 0)
        self._save_ws()
        self._ws_hint()

    def _ws_mode(self, mode: str) -> None:
        if self._ws is None:
            return
        self._ws.mode = str(mode or "equal")
        self._save_ws()
        self._ws_hint()

    def _ws_basis(self, basis: str) -> None:
        if self._ws is None:
            return
        self._ws.basis = str(basis or "principal")
        self._save_ws()
        self._ws_hint()

    def _ws_knob(self, knob: str) -> None:
        """校准倍数记在哪个参数上（本金 / 占用百分比 / 两者分摊）。"""
        if self._ws is None:
            return
        self._ws.knob = str(knob or "split")
        self._save_ws()
        self._ws_hint()

    def _ws_hint(self) -> None:
        """工具条右边那句提示：本金合计 / 已量几条 / 校准口径是否可用。"""
        bar = getattr(self, "ws_bar", None)
        if bar is None or self._ws is None:
            return
        tot = self._ws.live_total(self._pool)
        n = len(self._items)
        prin = sum(float(getattr(c, "principal", 0) or 0) for c in self._items)
        bits = [f"{n} 条", f"本金合计 {prin / 10000:,.1f} 万"]
        if tot > 0 and prin > 0:
            bits.append(f"= 总资金的 {prin / tot:.2f} 倍")
        if self._usages:
            bits.append(f"已量 {len(self._usages)} 条占用")
        bad = str(self._ws.basis) != "principal" and not self._usages
        if bad:
            bits.append("⚠ 没量占用，校准会退回按分配额")
        if self._measure_bad:
            bits.append(f"⚠ {len(self._measure_bad)} 条没量出来")
        bar.hint("　·　".join(bits), bad=bad)

    # ---------------------------------------------------------- 资金分配

    def _warn_stale_terms(self, jobs: list) -> None:
        """回测用的乘数/保证金率如果还是「分类默认值」，提醒去刷一次。

        实盘下几手读的是天勤合约上的实时值，回测读的是品种信息表 —— 两张口径
        分开是**故意**的（研究页要可复现）。代价是表一旦没刷过，回测手数和实盘
        就差一倍（实测白银 22.7% vs 默认 10% ⇒ 2.3 倍）。

        这里不替用户改表（静默改配置比数字不准更糟），只在日志里点名。判断依据是
        `margin_src`：空 = 从没刷过，`live` = 刷过，`user` = 手填。
        """
        try:
            stale = []
            for cfg, _kind, _payload in jobs:
                sym = str(getattr(cfg, "symbol", "") or "")
                if not sym or (getattr(cfg, "sizing", "") or "") != "capital":
                    continue
                if str(SI.info(sym, getattr(cfg, "exchange", "")).get("margin_src") or ""):
                    continue
                if sym not in stale:
                    stale.append(sym)
            if stale:
                self._on_log(
                    f"注意：{len(stale)} 个品种的保证金率还是分类默认值"
                    f"（{'、'.join(stale[:6])}{'…' if len(stale) > 6 else ''}），"
                    "回测手数会和实盘不一致 —— 去「数据管理 → 品种信息 → "
                    "从天勤刷新」刷一次即可")
        except Exception:  # noqa: BLE001
            pass

    def _measure_usages(self) -> None:
        """把当前工作区的策略逐条跑一遍历史回测，量出实际占用。

        和「组合报告」共用 `_prepare` / `run_replay_job` —— 同一份行情、同一套
        成本档，量出来的占用才是这条策略真实会压的钱，而不是另算一套。

        取数在主线程（`DataStore` 是主线程的缓存），计算放后台线程：几十条策略
        各自一遍回测，同步跑窗口会「未响应」。
        """
        if getattr(self, "_ms_thread", None) is not None:
            self._on_failed("上一次「量占用」还在跑，等它结束")
            return
        cfgs = list(self._items)
        if not cfgs:
            self._on_failed("这个工作区还没有策略")
            return
        jobs, bad = [], []
        for cfg in cfgs:
            try:
                kind, payload, why = self._prepare(cfg)
            except Exception as exc:               # noqa: BLE001
                kind, payload, why = "single", None, f"{type(exc).__name__}: {exc}"
            if payload is None:
                bad.append(f"{cfg.title()}（{why}）")
                continue
            jobs.append((cfg, kind, payload))
        if not jobs:
            self._on_failed("一条都取不到行情：" + "；".join(bad[:3]))
            return
        self._measure_bad = bad
        self._warn_stale_terms(jobs)
        self._on_log(f"开始量占用：{len(jobs)} 条"
                     + (f"（{len(bad)} 条取不到数据，跳过）" if bad else ""))
        if hasattr(self, "ws_bar"):
            self.ws_bar.btn_measure.setEnabled(False)
        self._ms_thread = QThread(self)
        self._ms_worker = MeasureWorker(jobs)
        self._ms_worker.moveToThread(self._ms_thread)
        self._ms_thread.started.connect(self._ms_worker.run)
        self._ms_worker.progress.connect(self._on_measure_progress)
        self._ms_worker.done.connect(self._on_measure_done)
        self._ms_worker.failed.connect(self._on_measure_failed)
        self._ms_thread.start()

    def _on_measure_progress(self, i: int, n: int, label: str) -> None:
        self.lbl_msg.setText(f"量占用 {i}/{n}：{label}")

    def _on_measure_failed(self, msg: str) -> None:
        self._close_measure()
        self._on_failed(f"量占用失败：{msg}")

    def _close_measure(self) -> None:
        th, wk = getattr(self, "_ms_thread", None), getattr(self, "_ms_worker", None)
        self._ms_thread = self._ms_worker = None
        if hasattr(self, "ws_bar"):
            self.ws_bar.btn_measure.setEnabled(True)
        if wk is not None:
            wk.deleteLater()
        if th is not None:
            th.quit()
            th.wait(3000)
            th.deleteLater()
        self.lbl_msg.setText("")

    def _on_measure_done(self, payload) -> None:
        usages, bad = payload
        self._close_measure()
        self._usages.update({u.sid: u for u in usages})
        self._measure_bad = list(bad)
        empty = [u.name for u in usages if u.avg_margin <= 0]
        msg = f"量完 {len(usages)} 条占用"
        if empty:
            msg += f"（其中 {len(empty)} 条一笔都没开过，量不出占用）"
        if bad:
            msg += f"；{len(bad)} 条没量出来：{'；'.join(bad[:2])}"
        self._on_log(msg)
        self._fill_strategies()
        self._render()
        self._ws_hint()

    def _alloc_preview(self) -> None:
        """按当前分配方式算一遍，弹预览。点「应用分配」才写回工作区。"""
        if self._ws is None:
            return
        shares = WS.allocate_workspace(self._ws, self._pool, self._usages or None)
        if not shares:
            self._on_failed("这个工作区还没有策略，或者总资金是 0")
            return
        dlg = AllocDialog(shares, self._ws.live_total(self._pool),
                          basis=self._ws.basis, measured=bool(self._usages), parent=self,
                          knob=getattr(self._ws, "knob", "split"))
        if dlg.exec() != QDialog.Accepted:
            return
        n = WS.apply_shares(self._ws, dlg.shares)
        # 占用百分比是**策略自己的**属性（按 sid 存，不按工作区隔离），所以要写回
        # 策略库那份配置。不写的话：工作区本金改了、百分比还是旧的，回测和实盘
        # 读到的口径就不一样 —— 而预览表上写着「已调到 90%」，实际压根没生效。
        pct_ch = 0
        bysid = {s.sid: s for s in dlg.shares}
        for c in self._pool:
            s = bysid.get(str(getattr(c, "sid", "") or ""))
            if s is None:
                continue
            old = float(getattr(c, "capital_pct", 0) or 0)
            new = float(s.new_pct or 0)
            if (PL._pct_effective(getattr(c, "sizing", "capital"))      # noqa: SLF001
                    and new > 0 and abs(new - old) > 1e-9):
                c.capital_pct = round(min(new, PL.PCT_CAP), 4)
                SStore.update_portfolio(c.clone() if hasattr(c, "clone") else c)
                pct_ch += 1
        # 手动口径下把这次的金额记下来，下次打开还是同一套比例
        if str(self._ws.mode) == "manual":
            self._ws.manual = {s.sid: float(s.new_principal) for s in dlg.shares
                               if s.new_principal > 0}
        self._save_ws()
        self._sync_ws()
        self._fill_strategies()
        self._render()
        after = sum(float(getattr(c, "principal", 0) or 0) for c in self._items)
        # 本金保底抬出来的钱是**额外本金**：总资金必须跟着涨，否则「本金合计 >
        # 总资金」这条恒等式会一直红着，用户每次打开都要重新判断到底哪个错了。
        # 只在真的抬过、且抬完超过原总资金时才改，避免无谓地覆盖用户手填的数。
        lift = sum(float(getattr(s, "lift_extra", 0) or 0) for s in dlg.shares)
        raised = 0.0
        if lift > 1e-6:
            was = float(self._ws.live_total(self._pool) or 0)
            # 只加「本金保底那一份」，不是把总资金改成 Σ本金：按占用校准本来
            # 就会让本金合计大于总资金（那是口径的正常结果），一次保底不该把
            # 它一并抹平 —— 否则用户下次看到「本金合计 = 总资金」会以为校准失效了
            self._ws.total = round(was + lift, 2)
            raised = lift
            self._save_ws()
        tot = self._ws.live_total(self._pool)
        self._on_log(
            f"已应用分配：{n} 条策略本金已更新"
            + (f"、{pct_ch} 条占用百分比已更新" if pct_ch else "")
            + f"，合计 {after / 10000:,.1f} 万"
            + (f"（总资金的 {after / tot:.2f} 倍）" if tot > 0 and raised <= 0 else "")
            + (f"；其中本金保底 +{lift / 10000:,.1f} 万，总资金已同步上调 "
               f"+{raised / 10000:,.1f} 万 至 {tot / 10000:,.1f} 万"
               if raised > 0 else "")
            + "。正在跑的连接不会自动改用新本金，需停止后重新启动")

    def _reload_accounts(self) -> None:
        cur = self.cb_acct.currentData()
        self.cb_acct.blockSignals(True)
        self.cb_acct.clear()
        for s in self._accounts:
            # 名字只显示纯账号名（2026-11-30 用户），说明挪到 tooltip：
            # 柜台账户历史行情读本地天勤 —— 这一页能跑柜台，但历史不是柜台给的
            i = self.cb_acct.count()
            self.cb_acct.addItem(account_label(s), s.name)
            if not auto_ok(s):
                tip = "柜台只做期货，跑不了股票策略"
            elif getattr(s, "backend", "tq") != "tq":
                tip = BROKER_HINT
            else:
                tip = "天勤账户：历史与实时行情都走天勤"
            self.cb_acct.setItemData(i, tip, Qt.ToolTipRole)
        if cur:
            idx = self.cb_acct.findData(cur)
            if idx >= 0:
                self.cb_acct.setCurrentIndex(idx)
        self.cb_acct.blockSignals(False)

    def _spec(self, name: str):
        for s in self._accounts:
            if s.name == name:
                return s
        return None

    def _account_of(self, cfg) -> str:
        """这条策略实际用哪个账户。空 = 跟随默认账户。"""
        return cfg.account or (self.cb_acct.currentData() or "")

    def _accounts_of(self, cfg) -> list[str]:
        """这条策略要跑的全部账户（多账户在这里展开）。"""
        return cfg.account_list(self.cb_acct.currentData() or "")

    def _save_cfg(self, cfg) -> None:
        """把一条策略写回磁盘。**参数和本金分两处写**。

        `principal` 是**工作区**的东西，不是策略的：同一条策略在「实盘组合」里
        分 50 万、在「新策略试跑」里分 5 万，两个都对。所以：

        - 参数（规则 / 因子 / 品种 / 仓位口径 / 账户 / 开关）→ `portfolio.json`
        - 本金 → 当前工作区的成员（`workspaces.json`）

        只写参数那份时，要把 `principal` 换回池子里那条的原值，否则会被当前
        工作区的钱覆盖 —— 换个分页看，默认本金就变了。
        """
        sid = str(getattr(cfg, "sid", "") or "")
        ws_p = float(getattr(cfg, "principal", 0) or 0)
        pool_p = 0.0
        for c in self._pool:
            if str(getattr(c, "sid", "") or "") == sid:
                pool_p = float(getattr(c, "principal", 0) or 0)
                break
        save = cfg.clone() if hasattr(cfg, "clone") else cfg
        save.sid = sid                      # clone 会换 sid，写回要认原 sid
        save.principal = pool_p or ws_p
        SStore.update_portfolio(save)
        if self._ws is not None and sid:
            self._ws.set_principal(sid, ws_p)
            m = self._ws.find(sid)
            if m is not None:
                m.enabled = bool(getattr(cfg, "enabled", True))
            self._save_ws()
        self._pool = SStore.load_portfolio()

    def _universe_of(self, cfg) -> list[dict]:
        """这条策略能挑的品种清单。

        拿不到（没接数据源、市场还没扫完）就给空表 —— 设置框里的品种面板随之
        不出现，品种保持原样。这里**不能**抛：开一个设置框把整页带崩是最糟的
        """
        if self._universe is None:
            return []
        try:
            return list(self._universe(cfg.market) or [])
        except Exception:  # noqa: BLE001
            return []

    # ---------------------------------------------------------- 渲染

    @uitrace.timed(name="_fill_strategies")
    def _fill_strategies(self) -> None:
        """重建策略表。选中行按 sid 找回，不然每次刷新都会跳回第一行。

        多品种策略展开后，每个品种**单独占一行**（缩进 + `└`）。数据来自引擎的
        子槽位快照（sid = `父sid#品种键`）：父行还是原来那一行，「理论」列照旧
        写「—」，逐个品种的目标仓在这一行里才看得到。
        """
        keep = set(self._selected_sids())
        t = self.tbl_strat
        rows: list[dict] = []
        for cfg in self._items:
            multi = _is_multi_cfg(cfg)
            rows.append({"kind": "parent", "cfg": cfg, "key": "", "multi": multi})
            if multi and str(cfg.sid) in self._expanded:
                for k in (cfg.symbols or []):
                    rows.append({"kind": "child", "cfg": cfg, "key": str(k),
                                 "multi": True})
        self._rows = rows
        # 🔴 建表期间关掉重绘（2026-12-14）：84 条策略 × 13 列上千次 setItem，
        # 每格都触发一次重绘/布局，实测**主线程冻结 1.07 秒**（`uitrace` 日志：
        # `_fill_strategies` 1068ms，栈停在 `t.setItem`）。关掉之后整体只在
        # `finally` 里画一次。
        t.blockSignals(True)
        t.setUpdatesEnabled(False)
        try:
            # 末尾多留一行「合计」（用户 2026-11-20：「策略列表下面增加一行统计
            # 行，主要统计总的『当日盈亏』和『持仓盈亏』」）。这一行**不进**
            # `self._rows` —— 所有「按行号取配置」的地方（展开、选中、双击）
            # 取到 `len(rows)` 就越界返回 None / 空 sid，天然不会误伤它。
            # 数字由 `_render_total` 每秒填，这里只搭骨架。
            t.setRowCount(len(rows) + 1)
            for i, row in enumerate(rows):
                cfg = row["cfg"]
                child = row["kind"] == "child"
                accs = cfg.account_list(self.cb_acct.currentData() or "")
                acc_txt = ("默认" if not accs else
                           (accs[0] if len(accs) == 1 else
                            f"{accs[0]} 等 {len(accs)} 个"))
                if child:
                    name = f"　　└ {row['key']}"
                    sym_txt = row["key"]
                    strat_txt = "同一策略"
                    is_cross = str(getattr(cfg, "family", "") or "") == "cross"
                    size_txt = (_cross_child_size_text(cfg) if is_cross
                                else _child_size_text(cfg))
                else:
                    mark = ("▾ " if str(cfg.sid) in self._expanded else "▸ ") \
                        if row["multi"] else ""
                    name = mark + (cfg.name.strip() or cfg.title())
                    sym_txt = _sym_text(cfg)
                    strat_txt = cfg.strategy_label()
                    size_txt = cfg.size_text()
                vals = [name, sym_txt, strat_txt, size_txt, acc_txt]
                for j, v in enumerate(vals):
                    item = QTableWidgetItem(v)
                    # 子行的 sid 也写父 sid：选中子行等于选中这条策略，
                    # 「启动 / 停止」「组合报告」都还能用
                    item.setData(Qt.UserRole, cfg.sid)
                    if j == 3:
                        item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                    if child:
                        item.setForeground(QColor(C_MUTED))
                    t.setItem(i, j, item)
                if child:
                    it0 = t.item(i, 0)
                    if it0 is not None:
                        if str(getattr(cfg, "family", "") or "") == "cross":
                            tip = (f"这条截面策略里的 {row['key']}\n"
                                   f"权重 / 名义额：{size_txt}\n"
                                   "截面按一篮子权重折手数，不按品种数折本金；"
                                   "右侧的「理论 / 状态」是这一腿自己的")
                        else:
                            tip = (f"这条多品种策略里的 {row['key']}\n"
                                   f"预算 {size_txt}（总本金 ÷ 品种数）\n"
                                   "右侧的「理论 / 状态」是它自己的，"
                                   "不是整条策略的合计")
                        it0.setToolTip(tip)
                    for j in (5, 6, 7, 8, 9, 10, 11, 12):
                        t.setItem(i, j, QTableWidgetItem("—"))
                    continue
                it = t.item(i, 1)
                if it is not None:
                    it.setToolTip(_sym_tip(cfg))
                if row["multi"]:
                    it0 = t.item(i, 0)
                    if it0 is not None:
                        kind = ("截面策略" if str(getattr(cfg, "family", "") or "")
                                == "cross" else "多品种策略")
                        it0.setToolTip(
                            f"{kind}，共 {len(cfg.symbols or [])} 个品种。\n"
                            "点一下名称展开成「一个品种一行」，再点收起 —— "
                            "逐个品种看权重 / 理论手数和运行状态")
                if len(accs) > 1:
                    it4 = t.item(i, 4)
                    if it4 is not None:
                        it4.setToolTip(
                            "同一条策略挂在这些账户上：\n　" + "\n　".join(accs)
                            + "\n每个账户各算各的手数（各自的本金和保证金），"
                              "策略参数只有一份")
                for j in (5, 6, 7, 8, 9, 10, 11, 12):
                    t.setItem(i, j, QTableWidgetItem("—"))
            self._build_total_row(t, len(rows))
            if keep:
                # 只扫数据行：最后那一行是「合计」，不在 `self._rows` 里
                for i in range(min(t.rowCount(), len(self._rows))):
                    # 只选父行：子行带着同一个 sid，一起选中会整片变蓝
                    if self._rows[i]["kind"] != "parent":
                        continue
                    it = t.item(i, 0)
                    if it is not None and it.data(Qt.UserRole) in keep:
                        t.selectRow(i)
        finally:
            t.blockSignals(False)
            t.setUpdatesEnabled(True)      # 一次性重绘（见函数开头的说明）
        self._sync_buttons()
        self._ws_hint()

    def _multi_row_at(self, row: int):
        """这一行是不是「多品种父行」；不是就返回 None。"""
        if row < 0 or row >= len(self._rows):
            return None
        r = self._rows[row]
        if r.get("kind") != "parent" or not r.get("multi"):
            return None
        return r

    def _on_cell_clicked(self, row: int, col: int) -> None:
        """点「名称」列展开 / 收起多品种策略。

        `cellClicked(row, col)` 给的是两个整数（不是 QModelIndex）。
        """
        if int(col) != 0:
            return
        if time.monotonic() < self._no_toggle_ts:
            return          # 双击的第二下，交给 `_on_row_double` 处理
        r = self._multi_row_at(int(row))
        if r is None:
            return
        sid = str(r["cfg"].sid)
        if sid in self._expanded:
            self._expanded.discard(sid)
        else:
            self._expanded.add(sid)
        self._fill_strategies()
        # 表格重画会把「理论 / 状态」清成「—」，立刻补回来
        self._render()

    def _on_row_double(self, index) -> None:
        """双击：多品种的**名称**列 = 展开（用户直觉就是双击展开），别的照旧开 K 线。

        双击的两次 release 各发一次 `clicked`，会先展开再收起；这里打个时间戳，
        让那两下 `clicked` 直接失效，展开由本函数一次做到位。

        最后一行的「合计」不是策略：双击什么也不做（不然会打开上一条策略的
        回测，看着像点错了）。
        """
        if index is not None and int(index.row()) >= len(self._rows):
            return
        if index is not None and int(index.column()) == 0:
            r = self._multi_row_at(int(index.row()))
            if r is not None:
                sid = str(r["cfg"].sid)
                self._no_toggle_ts = time.monotonic() + 0.8
                if sid not in self._expanded:
                    self._expanded.add(sid)
                    self._fill_strategies()
                    self._render()
                return
        self._open_single()

    def _selected_sids(self) -> list[str]:
        model = self.tbl_strat.selectionModel()
        if model is None:
            return []
        out = []
        seen = set()
        for i in sorted({i.row() for i in model.selectedRows()}):
            it = self.tbl_strat.item(i, 0)
            sid = "" if it is None else str(it.data(Qt.UserRole) or "")
            # 展开后父行和它的子行都带着同一个 sid，全选时会重复 ——
            # 组合报告按 sid 取配置，重复了会把同一条策略算两遍
            if sid and sid not in seen:
                seen.add(sid)
                out.append(sid)
        return out

    def _selected_cfgs(self) -> list:
        """当前选中的所有配置，按表格顺序。组合报告要这个。"""
        sids = self._selected_sids()
        out = []
        for sid in sids:
            for cfg in self._items:
                if cfg.sid == sid:
                    out.append(cfg)
                    break
        return out

    # ---------------------------------------------------------- 结果视图

    def _load(self, cfg):
        """取这个配置的行情。返回 (df, 出错原因)。"""
        if self._loader is None:
            return None, "没有接上行情数据源"
        mk = replay.market_of(cfg)
        key = cfg.key()
        try:
            df = self._loader(mk, key, cfg.period or "1d")
        except Exception as exc:  # noqa: BLE001
            return None, f"{key} 读取失败：{exc}"
        if df is None or df.empty:
            return None, f"{key} 没有 {cfg.period} 的行情数据"
        return df, ""

    # ---- 把**实时段**拼进来再回测（2026-11-29 用户）----
    #
    # 用户原话：「查看回测的其中一个目的是为了检验用实时数据回测的效果和实盘效果
    # 是否一致，用实时数据重跑一遍回测才是最合理的」。
    #
    # 之前的毛病：`_prepare` 只读本地库，而库里那一根 bar 还没落（白糖 11-27
    # 夜盘 21:00 平了仓，库里止于 11-27 日盘）⇒ 回测停在「仍持仓」，和账户对不上。
    # 引擎每份快照都会推**实时段**（就是策略自己算信号用的那几根），把它拼到库
    # 历史后面再跑，回测和实盘就是同一份输入 —— 这才是「检验一致性」该有的样子。

    def _live_seg(self, sid: str):
        """引擎推过来的实时段（这个槽位的）。没启动 / 没推过就 None。"""
        sid = str(sid or "")
        if not sid:
            return None
        for snap in (self._snaps or {}).values():
            one = (snap.get("bars") or {}).get(sid)
            if one is not None and len(one):
                return one
        return None

    def _attach_seg_aux(self, base, live, key: str, period: str, title: str = ""):
        """给补数段挂衍生列（展期 / 期权），口径和 `DataStore._with_live_tail` 一致。

        做法：**接在库尾后面一起挂，再拆回来**（2026-12-11）。
        正段只有 1~6 根时单独 `attach_for_period` 不行 —— `attach_intraday`
        要用「前一根 / 前几天」做 asof 定位，样本太少时那几列整列 NaN。
        拼上库尾最后 300 根一起挂，挂完只取回补数段那几行；多算的 300 行只是
        内存里的视图，不影响库。
        """
        try:
            sym, _, ex = str(key or "").rpartition("_")
            if not sym or not ex or not period:
                return live
            from ttrade.auxdata import attach_for_period, curve_source_of
            from ttrade.paths import data_dir as _data_dir
            aux_dir = _data_dir("aux")

            pre = base.tail(300)
            both = pd.concat([pre, live])
            both = both[~both.index.duplicated(keep="last")].sort_index()
            both.attrs = dict(getattr(base, "attrs", {}) or {})
            att = attach_for_period(both, sym, ex, period, aux_dir,
                                    curve_source=curve_source_of(period))
            out = att[att.index.isin(live.index)]
            if len(out):
                # `both.attrs` 借的是 base 的（可能带 `roll_merged`）—— 补数段
                # 本身是原始价实时段，不能继承「已复权合并帧」的标记，否则
                # 后面 `merge_live_rolled()` 会把它的新增段当已复权处理
                out.attrs = dict(getattr(live, "attrs", {}) or {})
            return out if len(out) else live
        except Exception as exc:                    # noqa: BLE001
            # 不静默：挂不上就会让补数段的展期/期权因子整列 NaN，分数和实盘分叉
            try:
                self._on_log(f"{title} {key} {period}：补数段挂衍生列失败"
                             f"（{type(exc).__name__}: {exc}）")
            except Exception:                       # noqa: BLE001
                pass
            return live

    @staticmethod
    def _rolled_merge(base, live, key: str = "", period: str = ""):
        """实时段拼到历史后面：换月按切换表复权（与实盘引擎 `_roll_merge` 同口径）。

        2026-12-17：统一走 `frame_build.merge_for_signal`（引擎那套
        `aligned_switch_table` + `factor_at` + 同一锚，不是 `tqlive.merge_live_rolled`
        的 `price_scale` 分支）。
        """
        if not key:
            return merge_live(base, live)
        sym, _, ex = str(key).rpartition("_")
        if not (sym and ex):
            return merge_live(base, live)
        return frame_build.merge_for_signal(base, live, sym, ex,
                                            str(period or ""))

    def _merge_seg(self, base, live, title: str = "", key: str = "",
                   period: str = "", prefix_cache=None, cfg=None):
        """把实时段拼到本地历史上，再挂衍生列（和实盘引擎同函数同顺序）。

        顺序固定为（同 `strategy_runner._signal_frame` + `_with_aux`）：
        ① `frame_build.merge_for_signal`：纯本地 qfq + 原始实时段 → 换月按切换表
           复权合并（`roll_merge`）/ 普通 `merge_live`；
        ② `hole_days` 判缺交易日 —— 断了就不拼（和引擎同一条判据）；
        ③ `frame_build.fill_trading_day` 补 `trading_day`；
        ④ `frame_build.attach_aux` 挂天勤源衍生列。
        没有实时段时也会挂 aux（loader 交来的是纯本地 OHLCV）。

        用户 2026-12-17：实盘引擎不动，查看回测 / 研究页对齐引擎 —— 以前这里
        先 `_attach_seg_aux`（挂 aux）再 `_rolled_merge`，顺序反了（#410）。
        """
        if base is None or not len(base):
            return base
        sym, _, ex = str(key or "").rpartition("_")
        _per = str(period or "")
        if not (sym and ex):
            return base

        def _aux_only(frame):
            try:
                return frame_build.attach_aux(frame, sym, ex, _per)
            except Exception:                    # noqa: BLE001
                return frame

        if live is None or not len(live):
            return _aux_only(base)
        try:
            merged = frame_build.merge_for_signal(
                base, live, sym, ex, _per, prefix_cache=prefix_cache,
                cfg=cfg, check_gaps=hole_days)
        except Exception as exc:      # noqa: BLE001
            self._on_log(f"{title}：实时段拼不上（{type(exc).__name__}: {exc}），"
                         "回测只用本地历史")
            return _aux_only(base)
        if merged is None or merged.empty:
            return _aux_only(base)
        # 中间缺交易日就**不许拼**：断口处会出现假跳空，算出来的信号是假的。
        # 和策略侧 `_signal_frame()` 用同一条判据（`hole_days`）。
        try:
            miss = hole_days(merged)
        except Exception:             # noqa: BLE001
            miss = []
        if miss:
            self._on_log(
                f"{title}：本地历史缺 {len(miss)} 个交易日"
                f"（{miss[0]:%m-%d}~{miss[-1]:%m-%d}），实时段不拼进来 —— "
                "先把历史补齐，否则回测是两截数据拼出来的假走势")
            return _aux_only(base)
        merged = frame_build.fill_trading_day(merged)
        return _aux_only(merged)

    def _with_live(self, cfg, df):
        """单品种：库里那份 + 这个 sid 的实时段。"""
        return self._merge_seg(df, self._live_seg(getattr(cfg, "sid", "")),
                               cfg.title(),
                               key=f"{getattr(cfg, 'symbol', '')}_"
                                   f"{getattr(cfg, 'exchange', '')}",
                               period=getattr(cfg, "period", ""))

    def _with_live_frames(self, cfg, frames):
        """多品种 / 截面：逐品种拼。子槽位 sid 规则和 `children_of` 一致。"""
        parent = str(getattr(cfg, "sid", "") or "")
        out = {}
        for key, one in (frames or {}).items():
            sid = f"{parent}#{key}" if parent else ""
            out[key] = self._merge_seg(one, self._live_seg(sid),
                                       f"{cfg.title()} {key}",
                                       key=key, period=getattr(cfg, "period", ""))
        return out

    def _load_frames(self, cfg, need: int = 0) -> tuple[dict, str]:
        """一批品种的行情。返回 (frames, 出错原因)。

        截面策略要 ≥ `MIN_CROSS` 个；规则 / 因子的**多品种**要 ≥ 2 个。两条路
        取数一样，只是下限不同 —— 以前这里写死截面，于是多品种策略在组合页
        只会按 `cfg.key()` 取一个品种，回测出来的曲线和列表上写的不一样。
        """
        keys = list(getattr(cfg, "symbols", None) or [])
        need = int(need or (cross_engine.MIN_CROSS
                            if getattr(cfg, "family", "") == "cross" else 2))
        if len(keys) < need:
            return {}, (f"只记了 {len(keys)} 个品种，"
                        + ("截面策略" if getattr(cfg, "family", "") == "cross"
                           else "多品种策略") + f"至少要 {need} 个")
        if self._loader is None:
            return {}, "没有接上行情数据源"
        mk = replay.market_of(cfg)
        frames: dict = {}
        missing: list[str] = []
        for key in keys:
            try:
                df = self._loader(mk, key, cfg.period or "1d")
            except Exception as exc:  # noqa: BLE001
                missing.append(f"{key}（{exc}）")
                continue
            if df is None or df.empty:
                missing.append(key)
                continue
            frames[key] = df
        if len(frames) < need:
            return {}, ("取不到足够的行情：" + "、".join(missing)
                        if missing else "行情为空")
        return frames, ""

    def _ctx(self, cfg, rp, period: str = "") -> ViewCtx:
        return ViewCtx(
            symbol=cfg.symbol,
            name=cn_name(cfg.symbol) or "",
            exchange=cfg.exchange,
            period=period or cfg.period,
            market=replay.market_of(cfg),
            label=rp.label,
            legend=("▲紫＝开多　▼紫＝平多" if rp.long_only
                    else "▲紫＝开多　▼紫＝平多　▼琥珀＝开空　▲琥珀＝平空"),
            price_note="价格（后复权）" if not cfg.exchange else "价格（前复权·主力连续）",
            # 配置里存了回测区间就只画这一段。`replay.run` 已经按区间切过数据，
            # 前面多留的 250 根预热段在这里被裁掉 —— 指标是全区间算的，图上只显示
            # 用户选的那几年，两边看到的是同一段行情
            range_years=(float(cfg.range_years) or None),
            bt_start=(getattr(cfg, "bt_start", "") or ""),
            bt_end=(getattr(cfg, "bt_end", "") or ""),
            rule_key=cfg.rule_key,
            overlay=True,
            long_only=rp.long_only,
            bars_per_year=rp.bars_per_year,
            factor_cfg=rp.factor_cfg,
            filter_active=rp.filter_active,
            selected_keys=rp.keys,
            outcome=rp.outcome,
        )

    def _open_single(self) -> None:
        cfgs = self._selected_cfgs()
        if not cfgs:
            self._on_failed("先选中一条策略")
            return
        if len(cfgs) > 1:
            self._on_log(f"选中了 {len(cfgs)} 条，先显示第一条；要看整体请点「组合报告」")
        self._start_view(cfgs[:1], "single")

    def _open_combo(self) -> None:
        cfgs = self._selected_cfgs()
        if len(cfgs) < 2:
            self._on_failed("按住 Ctrl 至少选两条策略，才谈得上组合")
            return
        self._start_view(cfgs, "combo")

    # ---- 回放：取数在主线程，计算在后台线程 ----
    #
    # 多品种 / 截面回放一次是 N 个品种的策略计算，机器学习还要各训几十折 ——
    # 19 个品种 / 5m 十年实测十几分钟。以前整段同步跑，窗口「未响应」，连
    # 「停止」都点不动，用户只能强杀进程。
    #
    # 取数留在主线程：`DataStore` 是主线程的缓存，后台线程同时读同一个 DuckDB
    # 连接不安全（研究页那条多品种也是先取数再进线程的）。
    #
    # `show_config` / `show_combo` 保留同步版本（脚本、自检、Agent 用得上），
    # 和按钮那条路共用 `_prepare` / `run_replay_job` / `_present_*`，不会跑出
    # 两套口径。

    def _prepare(self, cfg) -> tuple[str, object, str]:
        """主线程取数。返回 (kind, payload, 出错原因)。"""
        is_cross = getattr(cfg, "family", "") == "cross"
        keys = list(getattr(cfg, "symbols", None) or [])
        if is_cross:
            frames, why = self._load_frames(cfg)
            if not frames:
                return ("cross", None, why)
            # 🔴 先拼实时段再算后面那两份（`_extra_periods_multi` /
            # `_step_period_frames` 都按 frames 的索引去切周期，必须在拼好的
            # 那份上切，否则跨周期因子和筛池周期都少最后一根）
            frames = self._with_live_frames(cfg, frames)
            # 三元组：行情、跨周期因子行情、第一步/第二步专用周期的行情。
            # 第三项以前**根本没取**，于是「第一步用日线成交额筛池」的 5 分钟
            # 策略在组合页里悄悄按 5 分钟算 —— 和研究页两条曲线（#216）
            return ("cross",
                    (frames, self._extra_periods_multi(cfg, frames),
                     self._step_period_frames(cfg)),
                    why)
        if len(keys) >= 2:
            frames, why = self._load_frames(cfg, need=2)
            if not frames:
                return ("multi", None, why)
            frames = self._with_live_frames(cfg, frames)
            return ("multi", (frames, self._extra_periods_multi(cfg, frames)), why)
        df, why = self._load(cfg)
        if df is None:
            return ("single", None, why)
        # 有实时段就拼上去 —— 「用实时数据重跑一遍回测」才谈得上和实盘对账
        merged = self._with_live(cfg, df)
        if merged is not df and len(merged) > len(df):
            step = barclock.rt_sec(cfg.period) or 0
            self._on_log(
                f"{cfg.title()}：回测拼上实时段 "
                f"（库里止于 {df.index[-1]:%m-%d %H:%M}，"
                f"实时到 {merged.index[-1]:%m-%d %H:%M}"
                + (f"，多 {int((merged.index[-1] - df.index[-1]).total_seconds() // step)} 根"
                   if step else "") + "）")
        return ("single", (merged, self._extra_periods(cfg)), why)

    def _load_period_aux(self, mk: str, key: str, period: str):
        """别的周期的行情：loader（`DataStore.local`）给纯本地历史，这里按
        实盘引擎 `_period_extra` 的口径挂衍生列（attach_for_period / tq 源）。

        以前 `_loader` 就是 `store.get`，返回时自带 aux；现在 loader 统一交
        「纯本地 OHLCV」，跨周期因子要吃 aux 必须在这里挂上，否则那几列整列
        NaN、因子被静默剔除，三处分数又分叉。"""
        if self._loader is None:
            return None
        df = self._loader(mk, key, period)
        if df is None or (hasattr(df, "empty") and df.empty):
            return df
        sym, _, ex = str(key or "").rpartition("_")
        if not (sym and ex):
            return df
        return frame_build.attach_aux(df, sym, ex, str(period or ""))

    def _step_period_frames(self, cfg) -> tuple[dict | None, dict | None]:
        """截面两步各自的**专用周期**行情：`(step1_frames, step2_frames)`。

        规则和研究页 `_run_cross()` 一个字不差：
        - 配了周期**且**和策略周期不同 → 另取一份；
        - 取不到（品种数不够）→ 返回 None，让引擎退回策略周期。
          这里**不抛也不报错**：组合页是批量跑的，一条策略缺一档分钟线不该
          把整个「组合报告」拦下来 —— 研究页会在状态栏说清楚，组合页只在
          行情缺失里记一笔（见 `_load_frames` 的 missing）。

        🔴 以前这个方法是**不存在**的：`replay.run_cross` 从来没收到过
        `step1_frames` / `step2_frames`，`CrossConfig.step1_period` 也就一直是
        空 ⇒ 库里 `cross_step1_period='1d_tq'` 的「HL-point截面对冲」在组合页
        跑的是「5 分钟/策略周期筛池」，和研究页的结果对不上（#216 的另一半）。
        """
        from ttrade import cross as cross_engine

        out: list[dict | None] = []
        base = getattr(cfg, "period", "") or "1d"
        keys = list(getattr(cfg, "symbols", None) or [])
        for name in ("cross_step1_period", "cross_step2_period"):
            p = str(getattr(cfg, name, "") or "")
            if not p or p == base or self._loader is None:
                out.append(None)
                continue
            mk = replay.market_of(cfg)
            got: dict = {}
            for key in keys:
                try:
                    df = self._load_period_aux(mk, key, p)
                except Exception:                 # noqa: BLE001
                    continue
                if df is not None and not df.empty:
                    got[key] = df
            out.append(got if len(got) >= cross_engine.MIN_CROSS else None)
        return out[0], out[1]

    def _extra_periods(self, cfg) -> dict:
        """跨周期因子要用的别的周期行情（主线程取数）。

        取数走的是同一个 `self._loader` —— 组合页和主窗口的数据源是同一个，
        没必要各写一套。没配跨周期因子时返回空 dict，一次多余的读都不做。
        """
        fc = replay.factor_config(getattr(cfg, "factor_cfg", {}) or {})
        # 不能拿 `fc.factor_periods` 当闸门：周期编在因子实例 id 里
        # （`mom_60@1d_tq`），那个映射在新配置里是空的
        if self._loader is None:
            return {}
        from ttrade import factor_strategy as fstrat

        mk = replay.market_of(cfg)
        key = cfg.key()
        base = getattr(cfg, "period", "") or "1d"
        return fstrat.period_frames(
            fc, list(getattr(cfg, "factor_keys", []) or []), base,
            lambda p: self._load_period_aux(mk, key, p),
            extra_keys=list(getattr(fc, "trigger_keys", None) or []),
        )

    def _extra_periods_multi(self, cfg, frames: dict) -> dict:
        """多品种 / 截面：**逐品种**一份跨周期行情 `{品种: {周期: 行情}}`。

        每个品种各自去读：有的品种有 5 分钟、有的只有日线，共用一份等于
        按「第一个品种能读到什么」决定其余品种怎么算。
        """
        fc = replay.factor_config(getattr(cfg, "factor_cfg", {}) or {})
        if self._loader is None:
            return {}
        from ttrade import factor_strategy as fstrat

        mk = replay.market_of(cfg)
        base = getattr(cfg, "period", "") or "1d"
        keys = list(getattr(cfg, "factor_keys", []) or [])
        # 截面策略的因子在 `factor_keys`，时序腿的在 `timing_factor_keys` ——
        # 两条腿都可能被指到别的周期上
        tkeys = list(getattr(cfg, "timing_factor_keys", []) or [])
        out: dict[str, dict] = {}
        for k in frames:
            ex = fstrat.period_frames(
                fc, keys + tkeys, base,
                lambda p, _k=k: self._load_period_aux(mk, _k, p),
                extra_keys=list(getattr(fc, "trigger_keys", None) or []),
            )
            if ex:
                out[k] = ex
        return out

    def _view_hint(self, jobs: list, mode: str) -> str:
        """点下去立刻显示的那句话。用户得知道「在跑、跑什么、要多久」。"""
        if mode == "combo":
            return (f"正在回测 {len(jobs)} 条策略并合成组合…"
                    f"（后台运行，界面可以继续用）")
        cfg, kind, payload = jobs[0]
        # 多品种 / 截面的 payload 可能是 `(行情, 跨周期行情)`，这里只关心条数
        if isinstance(payload, tuple):
            payload = payload[0]
        if kind == "cross":
            return f"正在回测截面策略（{len(payload)} 个品种）…（后台运行）"
        if kind == "multi":
            fc = getattr(cfg, "factor_cfg", {}) or {}
            ml = ((getattr(cfg, "family", "") or "") == "factor"
                  and (getattr(cfg, "factor_mode", "") or "") == "ml")
            if ml:
                return (f"正在回测 {len(payload)} 个品种"
                        + ("（合并训练：一个模型训完再各自回测）"
                           if fc.get("pooled") else "（每个品种各训一遍）")
                        + "…机器学习要训几十折，可能要一两分钟"
                          "（后台运行，可以接着看别的）")
            return f"正在回测 {len(payload)} 个品种…（后台运行）"
        return f"正在回测 {cfg.title()}…（后台运行）"

    def _start_view(self, cfgs: list, mode: str) -> None:
        if self._view_thread is not None:
            self._on_log("上一次回测还在跑，等它算完再来")
            return
        jobs, missing = [], []
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            for i, cfg in enumerate(cfgs, 1):
                if len(cfgs) > 1:
                    # 取数本身也要几十秒（19 个品种 × 5m 十年），一条条报出来，
                    # 不然点完「组合报告」还是什么都没发生
                    self._on_log(f"读取行情 {i}/{len(cfgs)}：{cfg.title()}")
                    QApplication.processEvents()
                kind, payload, why = self._prepare(cfg)
                if payload is None:
                    missing.append(f"{cfg.title()}：{why}")
                    continue
                jobs.append((cfg, kind, payload))
        finally:
            QApplication.restoreOverrideCursor()
        if not jobs:
            self._on_failed("回测失败：" + "；".join(missing or ["没有可用的行情"]))
            return

        self._view_mode, self._view_missing = mode, missing
        # 单品种那条路出图时要用这份原始行情当「实时段往上拼」的底
        self._view_payload = jobs[0][2] if mode == "single" else None
        self.btn_view.setEnabled(False)
        self.btn_combo.setEnabled(False)
        self._on_log(self._view_hint(jobs, mode))
        QApplication.processEvents()

        thread = QThread(self)
        worker = ReplayWorker(jobs)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.progress.connect(self._on_view_progress)
        worker.done.connect(self._on_view_done)
        worker.failed.connect(self._on_view_failed)
        worker.done.connect(thread.quit)
        worker.failed.connect(thread.quit)
        thread.finished.connect(thread.deleteLater)
        self._view_thread, self._view_worker = thread, worker
        thread.start()

    def _on_view_progress(self, done: int, total: int, label: str) -> None:
        if total > 1:
            self._on_log(f"正在回测 {done}/{total}：{label}…")

    def _finish_view(self) -> None:
        self._view_thread = None
        self._view_worker = None
        self._view_mode = ""
        self._view_missing = []
        self._view_payload = None
        self._sync_buttons()

    def _on_view_done(self, pairs) -> None:
        mode, missing = self._view_mode, list(self._view_missing)
        raw = self._view_payload
        self._finish_view()
        try:
            if mode == "combo":
                self._present_combo(pairs, missing)
                return
            cfg, rp = pairs[0]
            if not rp.ok:
                self._on_failed(f"回测失败：{rp.error}")
                return
            # 单品种要留着这份原始行情做「实时段往上拼」的底（见 `_present_single`）
            self._present_single(cfg, rp, "", raw=raw)
        except Exception as exc:  # noqa: BLE001 - 出图炸了也要说清楚
            self._on_failed(f"出图失败：{type(exc).__name__}: {exc}")

    def _on_view_failed(self, msg: str) -> None:
        self._finish_view()
        self._on_failed(f"回测失败：{msg}")

    def show_config(self, cfg, note: str = "") -> str:
        """回放一份配置并展示（同步）。返回一段纯文本结论（失败时是原因）。

        按钮那条路走 `_start_view`（后台线程）；这个同步版本留给脚本 / 自检 /
        需要「跑完拿字符串」的调用方。失败也要返回原因，不能只弹个红字。
        """
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            kind, payload, why = self._prepare(cfg)
        finally:
            QApplication.restoreOverrideCursor()
        if payload is None:
            return f"回测失败：{why}"
        self._on_log(self._view_hint([(cfg, kind, payload)], "single"))
        QApplication.processEvents()
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            rp = run_replay_job(cfg, kind, payload)
        finally:
            QApplication.restoreOverrideCursor()
        if not rp.ok:
            return f"回测失败：{rp.error}"
        return self._present_single(cfg, rp, note, raw=payload)

    def _present_single(self, cfg, rp, note: str = "", raw=None) -> str:
        """把一份回放结果画出来。返回一段纯文本结论。"""
        is_cross = getattr(cfg, "family", "") == "cross"
        keys = list(getattr(cfg, "symbols", None) or [])
        is_multi = (not is_cross) and len(keys) >= 2
        period = PERIOD_LABEL.get(cfg.period, cfg.period)
        if is_cross or is_multi:
            # 组合净值是一篮子，不能画成「某一条策略的 K 线」；但用户 2026-11-25
            # 要按品种单独看 K 线与信号，于是组合视图里加那一页，每条腿各有
            # 一份含 signal 的行情（`Replay.leg_frames`）。
            tabs, view = self._ensure_view("portfolio")
            frames = dict(getattr(rp, "leg_frames", None) or {})
            set_tab_visible(tabs, "截面因子分析", is_cross)
            set_tab_visible(tabs, "K线与信号", bool(frames))
            ctx = ViewCtx(
                symbol="", name=f"{len(keys)} 个品种",
                exchange="", period=cfg.period, market=replay.market_of(cfg),
                label=rp.label, price_note="净值",
                range_years=float(cfg.range_years or 0) or None,
                bt_start=(getattr(cfg, "bt_start", "") or ""),
                bt_end=(getattr(cfg, "bt_end", "") or ""),
                long_only=rp.long_only, bars_per_year=rp.bars_per_year,
                overlay=False, selected_keys=[],
                cross=getattr(rp, "cross", None) if is_cross else None,
                leg_frames=frames,
            )
            view.show_result(
                None, None, rp.res, None, ctx,
                trades=[(t.symbol or rp.label, t) for t in rp.res.trades],
            )
            # 默认就接实时：历史底 + 逐品种实时 K 线（用户 2026-11-25）
            live_payload = frames
            if is_cross and isinstance(raw, tuple):
                live_payload = (frames, raw[1])
                if len(raw) == 3:
                    stages = tuple({k: replay.window_of(v, cfg) for k, v in stage.items()}
                                   if stage else None for stage in raw[2])
                    live_payload = (frames, raw[1], stages)
            self._start_live(cfg, "cross" if is_cross else "multi",
                             None, payload=live_payload)
            self._show_view("portfolio", f"{cfg.title()}｜{period}"
                                         + (f"｜{note}" if note else ""))
            if is_multi:
                self._on_log(f"回测完成：{len(keys)} 个品种 · {rp.label}")
            return replay.summary(rp, cfg.title(), period)

        _tabs, view = self._ensure_view("single")
        view.show_result(rp.df, rp.raw, rp.res, rp.bh, self._ctx(cfg, rp))
        # 记下本地历史这份「底」，实时段每 5 秒往上拼一次。存 df 而不是重读库：
        # 库里那份要解码几万行，5 秒重读一次等于白烧
        #
        # 🔴 `raw` 可能是 `_prepare` 的原始 payload，也就是 `(行情, 跨周期行情)`
        # 这种**两元组**（配了跨周期因子时才有第二份，但为了形状统一，没配也是
        # 两元组）。直接把它当 DataFrame 存下去，`merge_live` 里 `local.empty`
        # 就会抛 `AttributeError: 'tuple' object has no attribute 'empty'` ——
        # 界面顶部那行「实时 K 线刷新失败」红字，5 秒刷一次，图永远不动。
        # 拆包交给 `_start_live`，和 `run_replay_job` 同一处处理。
        self._start_live(cfg, "single", raw)
        # cfg.title() 已经含「品种 · 策略」，别再拼一遍 key 和策略名
        self._show_view("single", f"{cfg.title()}｜{period}"
                                 + (f"｜{note}" if note else ""))
        return replay.summary(rp, cfg.key(), period)

    def show_combo(self, cfgs: list) -> str:
        """多策略等权组合报告（同步）。返回结论文本（失败时是原因）。"""
        reps: list = []
        missing: list[str] = []
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            for cfg in cfgs:
                kind, payload, why = self._prepare(cfg)
                if payload is None:
                    missing.append(f"{cfg.title()}：{why}")
                    continue
                rp = run_replay_job(cfg, kind, payload, with_bh=False)
                if not rp.ok:
                    missing.append(f"{cfg.title()}：{rp.error}")
                    continue
                reps.append((cfg, rp))
        finally:
            QApplication.restoreOverrideCursor()
        return self._present_combo(reps, missing)

    def _present_combo(self, reps: list, missing: list) -> str:
        """把几条策略的等权组合画出来。`reps` 是 [(cfg, Replay), ...]。"""
        missing = list(missing or [])
        # 后台那条路把失败的也一起递回来了（失败原因要写进结论），这里筛掉
        ok = []
        for cfg, rp in reps:
            if rp.ok:
                ok.append((cfg, rp))
            else:
                missing.append(f"{cfg.title()}：{rp.error}")
        reps = ok

        if not reps:
            return "组合报告失败：" + "；".join(missing or ["没有可用的策略"])
        if len(reps) < 2:
            # 一条都算不出来时「组合」没有意义，直接说清楚少了谁
            return ("组合报告需要至少 2 条能算出结果的策略。"
                    + ("　" + "；".join(missing) if missing else ""))

        # 周期一致就照抄，混着就留空：留空时交易记录会带上时分（分钟级策略
        # 的交易时间差几十分钟是有意义的），持仓长度也改用「根（约 N 天）」
        periods = {c.period for c, _r in reps}
        period = periods.pop() if len(periods) == 1 else ""
        # 🔴 组合的「本金」= 各策略本金之和 —— 真要把这几条一起跑，掏的就是这些钱。
        # 以前这里吃 `combine` 的默认 100,000：27 条策略的组合在绩效页上写「本金
        # 10 万」，而成员本金合计 100.9 万。本金是单利口径下**所有比例的分母**
        # （累计收益 / 年化 / 最大回撤 / 平均每笔成本 / 资金利用率都除它），
        # 它错了，右半边那张表里每一个数都跟着错。
        base = sum(float((rp.res.metrics or {}).get("initial_cash") or 0.0)
                   for _c, rp in reps)
        res = combine([rp.res for _c, rp in reps], label="组合",
                      initial_cash=base or 100_000.0)
        # 绩效页那个下拉框读 `legs`：组合是几条策略的净值取均值，不给腿就只能看
        # 合计，分不清「每条都赚一点」还是「一条赚翻、其余全亏」。
        # 键用**策略名**（同一个品种上经常挂着好几条，用品种名会撞成一格）
        res.legs = _combo_legs(reps)
        # 这里的 bars_per_year 是给 `hold_text` 换算「平均持仓 N 根」用的，取的是
        # **策略自己的** bar 频率（交易记录里的 bars 就是它）。组合曲线本身落在
        # 日频上，那个频率在 `combine` 内部算指标时用，别混用
        bpy = reps[0][1].bars_per_year
        # 交易记录按开仓时间混排：分组拼接的话，表格看起来像「先跑完 A 再跑 B」
        trades = combine_trades([(c.title(), rp.res) for c, rp in reps])
        ctx = ViewCtx(
            symbol="", name="", exchange="", period=period,
            market=replay.market_of(reps[0][0]), label="组合",
            price_note="净值", long_only=False, bars_per_year=bpy,
            selected_keys=[], overlay=False,
            # 下拉框列的是策略名（见 `_combo_legs`），表头别写「品种」
            leg_noun="策略",
        )
        # 组合是几条策略的净值合成，没有「这一条策略的实时 K 线」可言
        self._stop_live()
        tabs, view = self._ensure_view("portfolio")
        set_tab_visible(tabs, "截面因子分析", False)
        set_tab_visible(tabs, "K线与信号", False)
        view.show_result(None, None, res, None, ctx, trades=trades)
        names = "、".join(c.title() for c, _r in reps)
        self._show_view("portfolio", f"组合报告｜{len(reps)} 条策略等权｜{names}")

        head = f"组合（{len(reps)} 条策略）"
        rp = replay.Replay(res=res, bh=None, period=period,
                           bars_per_year=bpy)
        text = replay.summary(rp, head, "等权")
        if not period:
            # 混了日线和分钟线时「平均持仓 40 根」没法换算成天数：一根 30 分钟
            # 和一根日线不是同一个单位。与其给个错的天数，不如直说
            text += "\n注意：组合里混了不同周期，平均持仓的根数不可比"
        if missing:
            text += "\n未能加入组合：" + "；".join(missing)
        return text

    # 引擎 0.4 秒推一次快照。每次都把两张表全量重画，合约一多主线程就被占满，
    # 界面上看着就是「一切到这页就卡」。1 秒一次足够看清，也不耽误看数。
    RENDER_GAP = 1.0

    @uitrace.timed(name="_on_snapshot")
    def _on_snapshot(self, key: str, snap: dict) -> None:
        self._snaps[key] = snap
        plan = getattr(self, "_scheduled_plan", None)
        if plan and key in plan:
            active = {str(s.get("sid") or "").split(GROUP_SEP, 1)[0]
                      for s in snap.get("slots", []) if s.get("running")}
            self._scheduled_counts[key] = len(active & plan[key])
        for slot in snap.get("slots", []):
            sid = str(slot.get("sid") or "")
            self._slot_view[sid] = slot
            if sid:
                self._slot_multi.setdefault(sid, {})[key] = slot
        bars = snap.get("bars") or {}
        if bars:
            self._apply_live(bars)
        if time.monotonic() - self._render_ts < self.RENDER_GAP:
            return
        self._render()

    def _stop_live(self) -> None:
        refresh = getattr(self, "_cross_refresh", None)
        if refresh is not None:
            refresh.stop()
        self._view_analysis_cache = None
        self._live_timer.stop()
        # 作废还没跑完的「逐腿补数」时间片：换了策略 / 关了页面还接着跑旧的那份，
        # 会往新视图里塞旧品种的 K 线
        self._catch_seq = int(getattr(self, "_catch_seq", 0)) + 1
        self._catch_job = None
        self._live_cfg = self._live_base = None
        self._live_sid = ""
        self._live_busy = False
        self._live_kind = "single"
        self._live_syms = {}
        self._live_sid_sym = {}
        self._live_last_bar = None

    def _view_cache(self):
        cache = getattr(self, "_view_analysis_cache", None)
        if cache is None:
            from ttrade.live_analysis_cache import LiveAnalysisCache
            cache = self._view_analysis_cache = LiveAnalysisCache()
        return cache

    def _view_replay(self, cfg, frame, key, period):
        cache = self._view_cache().signal(key, period, cfg)
        return replay.run(cfg, frame, with_bh=False, signal_cache=cache)

    def _start_live(self, cfg, kind: str, base, payload=None) -> None:
        """给「查看回测」的结果页挂上实时数据。

        单品种：`base` 是一份 DataFrame，沿用 `_live_sid` 那条老路。
        多品种 / 截面：`base` 是 `{品种: 行情}`（`payload[0]`），逐品种找正在
        跑的子策略 sid 要 K 线；没启动时也不报错，图就停在库里最后一根。

        🔴 **没启动也必须把历史补到最新**（用户 2026-12-07：「多品种和截面对冲
        的 K 线与信号不见了，交易记录和 K 线也没有补历史到最新；单品种有」）。

        原来这里只在 `ctl.running` 时才去要 K 线 —— 而策略没启动时，多品种 /
        截面的图就停在**库里最后一根**上（分钟库经常是几天前的），单品种却还有
        `_poll_live` 之外的那条补数路。同一个页面上「净值更新到最新、K 线停在
        上周」，看起来就像 K 线页坏了。所以启动计时器前先主动补一次；补不到
        （没登录 / 没库尾）就安静留着，和以前一样。
        """
        old = getattr(self, "_cross_refresh", None)
        if old is not None:
            old.stop()
        self._view_analysis_cache = None
        self._live_timer.stop()
        self._live_cfg = cfg
        self._live_kind = kind
        self._live_busy, self._live_req = False, 0.0
        self._live_syms, self._live_sid_sym = {}, {}
        if kind == "single":
            self._live_base = base[0] if isinstance(base, tuple) else base
            self._live_sid = str(getattr(cfg, "sid", "") or "")
            # 屏上此刻画到哪一根 —— `_apply_live` 拿它判「是不是来了新 bar」，
            # 新 bar 才整份重跑（见那里的注释）
            self._live_last_bar = (self._live_base.index[-1]
                                  if getattr(self._live_base, "index", None)
                                  is not None and len(self._live_base) else None)
        else:
            frames = payload[0] if isinstance(payload, tuple) else payload
            self._live_base = dict(frames or {})
            self._live_sid = ""
            # 子策略 sid 用父 sid + 品种拼成（和 `children_of` 一致）
            parent = str(getattr(cfg, "sid", "") or "")
            for key in self._live_base:
                sid = f"{parent}#{key}" if parent else ""
                self._live_syms[key] = sid
                self._live_sid_sym[sid] = key
            self._live_sid = parent
            self._catch_up_frames()
        self._live_timer.start()
        if kind == "cross":
            self._start_cross_refresh(cfg, payload)

    def _start_cross_refresh(self, cfg, payload):
        from gui.cross_refresh import CrossRefresh
        if getattr(self, "_cross_refresh", None) is None:
            self._cross_refresh = CrossRefresh(self)
            self._cross_refresh.ready.connect(self._cross_view_ready)
            self._cross_refresh.failed.connect(
                lambda msg: self._on_log(f"截面实时刷新失败：{msg}"))
        extra = None
        s1 = s2 = None
        frames = payload
        if isinstance(payload, tuple):
            frames, extra = payload[:2]
            if len(payload) == 3:
                s1, s2 = payload[2]
        try:
            market = replay.market_of(cfg)
            bt = replay.make_bt(market, replay.resolve_allow_short(cfg), cfg)
            bt.bars_per_year = replay.bars_per_year(cross_engine.close_panel(frames).index)
            ccfg = replay.cross_config(cfg, bt, period=cfg.period,
                                       step1_frames=s1, step2_frames=s2)
            self._view_cross_context = (ccfg, bt)
            self._cross_refresh.start(
                ccfg, bt, frames, lambda key, period: self._loader(market, key, period),
                market, step1=s1, step2=s2, factor_extra=extra, timing_extra=extra)
        except Exception as exc:
            self._on_log(f"截面实时准备失败：{exc}")

    def _cross_view_ready(self, value):
        if self._live_kind != "cross" or self._live_cfg is None:
            return
        out, frames, s1, s2 = value
        ccfg, bt = self._view_cross_context
        _, view = self._ensure_view("portfolio")
        res = cross_engine.to_result(out, label=view.ctx.label, step=out.step,
                                     bpy=bt.bars_per_year, initial_cash=bt.initial_cash)
        ctx = copy.copy(view.ctx)
        ctx.cross = (s2 or frames, ccfg, out.score_step1
                     if out.score_step1 is not None else out.score)
        ctx.leg_frames = frames
        view.show_result(None, None, res, None, ctx, keep_window=True,
                         trades=[(t.symbol or ctx.label, t) for t in res.trades])

    #: 逐腿补数 / 重算的**时间片**（秒）。见 `_catch_up_frames` 的注释：
    #: 几十条腿一口气跑完，主线程会僵住几十秒（2026-12-08 用户「点查看回测像卡死」）。
    CATCH_SLICE = 0.12
    #: 腿数不超过这个数就一次做完 —— 两三条腿切成片只是徒增复杂度，
    #: 自检也是走这个分支（`processEvents()` 一次就得看到终态）。
    CATCH_INLINE_MAX = 3

    def _catch_up_frames(self) -> None:
        """多品种 / 截面：把每一腿的行情补到**当下**，并重算那一腿的信号。

        两条来源，谁给得长用谁：
          ① `self._tail`（`DataStore.fetch_tail`，借已有会话取最新 K 线）——
             和单品种回测同一条路，走 `_merge_seg` 的「缺交易日就不拼」判据；
          ② 引擎已经推过的实时段（`_live_seg(子sid)`）。
        都拿不到就保留本地历史，图停在库尾，不报错。

        🔴 **切成时间片**（2026-12-08）：一条腿要「补数 + 重放一遍单品种回测 +
        重画 K 线」，几十条腿就是几十秒。原来这里是一条 `for` 跑到底，主线程
        被占满 —— 界面上就是「点了查看回测，整个窗口卡死，几十秒后才一起出来」。
        现在每片最多 `CATCH_SLICE` 秒，做完一片就用 0ms 定时器把控制权交回
        事件循环：图一片一片地出来，还能中途切页 / 再点一次（新的一轮会作废旧
        的那一轮，见 `_catch_seq`）。
        """
        cfg = self._live_cfg
        if cfg is None or not isinstance(self._live_base, dict) or not self._live_base:
            return
        self._catch_seq = int(getattr(self, "_catch_seq", 0)) + 1
        job = {
            "seq": self._catch_seq,
            "mk": replay.market_of(cfg),
            "period": cfg.period or "1d",
            "queue": list(self._live_base.keys()),
            "moved": 0,
            "tail_ok": False,
            "fresh": {},
            "budget": (1e9 if len(self._live_base) <= self.CATCH_INLINE_MAX
                       else self.CATCH_SLICE),
        }
        self._catch_job = job
        self._catch_step()

    def _catch_step(self) -> None:
        """跑一片；没跑完就 `QTimer.singleShot(0, ...)` 接着跑。"""
        job = getattr(self, "_catch_job", None)
        cfg = self._live_cfg
        if job is None or job["seq"] != getattr(self, "_catch_seq", 0) \
                or cfg is None or not isinstance(self._live_base, dict):
            # 被新的一轮 / `_stop_live` 作废了：安静退出，别再碰视图
            if job is not None and job["seq"] != getattr(self, "_catch_seq", 0):
                self._catch_job = None
            return
        _tabs, view = self._ensure_view("portfolio")
        t0 = time.monotonic()
        while job["queue"] and time.monotonic() - t0 < job["budget"]:
            key = job["queue"].pop(0)
            # 每次从 loader 拿**纯本地历史**重新拼（不在上一轮已合并帧上继续叠）
            base = None
            if self._loader is not None:
                try:
                    base = self._loader(job["mk"], key, job["period"])
                except Exception:              # noqa: BLE001
                    base = None
            if base is None or not len(base):
                base = (self._live_base or {}).get(key)
            live = None
            if callable(self._tail):
                try:
                    live = self._tail(job["mk"], key, job["period"], base)
                except Exception:              # noqa: BLE001
                    live = None
            if live is not None and len(live):
                job["tail_ok"] = True
            if live is None or not len(live):
                live = self._live_seg((self._live_syms or {}).get(key, ""))
            merged = self._merge_seg(base, live, f"{cfg.title()} {key}",
                                     key=key, period=job["period"],
                                     prefix_cache=self._view_cache().frame(key, job["period"]))
            if merged is not base and len(merged) > len(base):
                self._live_base[key] = merged
                job["moved"] += 1
            # 逐腿重算信号（截面腿不自己算：净值由父级一篮子权重给）
            if merged is None or not len(merged):
                continue
            try:
                if self._live_kind == "cross":
                    df_show = merged
                else:
                    rp = self._view_replay(self._leg_cfg(cfg, key), merged, key, job["period"])
                    df_show = rp.df if rp.ok else merged
                    if rp.ok:
                        job["fresh"][key] = rp
                view.update_leg_kline(key, df_show)
            except Exception as exc:           # noqa: BLE001
                self._on_log(f"{key} K 线重算失败：{type(exc).__name__}: {exc}")
        if job["queue"]:
            QTimer.singleShot(0, self._catch_step)
            return
        self._catch_job = None
        if job["moved"]:
            last = max(v.index[-1] for v in self._live_base.values()
                       if v is not None and len(v))
            self._on_log(
                f"{cfg.title()}：{job['moved']} 个品种的 K 线已补到 {last:%m-%d %H:%M}"
                + ("（借用已有会话的实时 K 线）" if job["tail_ok"] else "（来自引擎已推的实时段）"))
        # 交易记录跟着那一腿的新信号重建（多品种）：只换 K 线的话，补到最新之后
        # 图上已经平仓、表里最后一笔还停在几天前。截面腿不算自己的信号
        # （净值由父级一篮子权重给），没有「逐腿交易」可换
        view.update_leg_trades(job["fresh"])
        # 补过之后确定有行情了，**再把「K线与信号」页签摆出来**：
        # `show_result()` 里 `_hide_chart_if_no_frames()` 是按「当时有没有
        # leg_frames」判的，多品种 / 截面在补数之前可能是空的；不补这一下，
        # 页签就一直藏着，用户看到的是「这一页不见了」。
        if any(v is not None and len(v) for v in self._live_base.values()):
            set_tab_visible(_tabs, "K线与信号", True)

    def _leg_cfg(self, cfg, key: str):
        """多品种里单独一条腿的配置，口径与 `replay.run_multi` 一致。"""
        sym, ex = replay.split_key(key, replay.market_of(cfg))
        one = cfg.clone(symbol=sym, exchange=ex, multi_symbols=[],
                        cross_symbols=[])
        return one

    def _poll_live(self) -> None:
        """5 秒一趟：问引擎要一次当前这条策略的实时 K 线。

        引擎 0.4 秒推一次快照，但那里面不带 K 线（3000 行，每份都带太贵），
        这里按需点名要。找不到在跑的账户就安静等着 —— 策略没启动时也有图看，
        只是它停在库里最后一根。
        """
        # 不在结果页就别问了：切回列表还每 5 秒转一遍 3000 行，纯浪费
        if self.stack.currentIndex() != 1:
            return
        if self._live_cfg is None or not self.ctl.running:
            return
        # 请求发出去了却一直没回来（账户线程在重连之类），别把自己锁死
        if self._live_busy and time.monotonic() - self._live_req < 10:
            return
        if self._live_kind != "single":
            # 多品种 / 截面：一次把这一组正在跑的子策略 sid 都要过来。
            # 子 sid 是 `父sid#品种`（`children_of` 的 GROUP_SEP），没启动时
            # `_live_syms` 仍然是空的 —— 图停在库里最后一根，不报错。
            want = [s for s in (self._live_syms or {}).values() if s]
            if not want:
                return
            for key, snap in self._snaps.items():
                live = {str(s.get("sid") or "") for s in (snap.get("slots") or [])}
                hit = [s for s in want if s in live]
                if hit:
                    self._live_busy = True
                    self._live_req = time.monotonic()
                    self.ctl.req_bars(key, hit)
                    return
            return
        sid = self._live_sid
        for key, snap in self._snaps.items():
            if any(s.get("sid") == sid for s in (snap.get("slots") or [])):
                self._live_busy = True
                self._live_req = time.monotonic()
                self.ctl.req_bars(key, [sid])
                return

    def _apply_live(self, bars: dict) -> None:
        """把实时段拼到本地历史后面，重跑一遍再画。"""
        self._live_busy = False
        if self._live_kind != "single":
            self._apply_live_multi(bars)
            return
        cfg = self._live_cfg
        live = bars.get(self._live_sid)
        if cfg is None or live is None or live.empty:
            return
        try:
            # 统一口径（2026-12-17，实盘引擎不动、查看回测对齐它）：
            # 每次从 loader 取**纯本地历史**，经 `_merge_seg`（frame_build：换月
            # 按切换表复权合并 → 缺日守卫 → 补 trading_day → 挂天勤源 aux）重建，
            # 不再在 `_live_base` 这份已合并帧上反复叠加。`bars_of()` 回来的是
            # 原始实时段（纯 OHLCV、原始价），先合并后挂 aux —— 顺序与引擎一致，
            # 也避免 #410（先挂 aux 把因子列变成整列 NaN）。
            kk = cfg.key()
            period = str(getattr(cfg, "period", "") or "1d")
            local = None
            if self._loader is not None:
                try:
                    local = self._loader(replay.market_of(cfg), kk, period)
                except Exception:          # noqa: BLE001
                    local = None
            if local is None or not len(local):
                local = self._live_base
            df = self._merge_seg(local, live, cfg.title(), key=kk,
                                 period=period,
                                 prefix_cache=self._view_cache().frame(kk, period), cfg=cfg)
            if df is None or df.empty:
                return
            # 图上不能把「中间缺了几天」画成连续走势：本地历史停在 11-10、实时段
            # 从当天接上，看着是连贯的，其实中间五个交易日凭空消失了。策略那边
            # 按同一条判据拒绝算信号（`hole_days`），这里把原因说在日志里。
            miss = hole_days(df)
            seam = (miss[0], miss[-1]) if miss else None
            if seam != self._live_seam:
                self._live_seam = seam
                if miss:
                    self._on_log(
                        f"K 线缺 {len(miss)} 个交易日（{miss[0]:%m-%d}~{miss[-1]:%m-%d}）："
                        "本地历史没补齐，实时段直接贴在旧数据后面。"
                        "策略此时不会交易，请先在「数据管理」补该品种历史")
            rp = replay.run(cfg, df, extra=self._extra_periods(cfg),
                            signal_cache=self._view_cache().signal(kk, period, cfg))
        except Exception as exc:  # noqa: BLE001
            # 红字只显示一行、几秒后就被别的消息盖掉；堆栈同时写进错误日志
            # （`logs/error_*.log`），下次报「实时 K 线刷新失败」能直接查
            import traceback as _tb
            _msg = f"实时 K 线刷新失败：{type(exc).__name__}: {exc}"
            try:
                from ttrade import eventlog
                eventlog.emit("error", _msg + "\n" + _tb.format_exc())
            except Exception:      # noqa: BLE001
                pass
            self._on_failed(_msg)
            return
        if not rp.ok:
            return
        _tabs, view = self._ensure_view("single")
        # 🔴 来了**新 bar** ⇒ 整份重跑（2026-11-29 用户）。
        #
        # 用户原话：「查看回测的其中一个目的是为了检验用实时数据回测的效果和实盘
        # 效果是否一致，用实时数据重跑一遍回测才是最合理的」。
        #
        # 只重画 K 线的话，交易记录 / 因子分析 / 阶段分析 / 绩效全停在打开那一刻
        # 的旧结论上：实盘在夜盘那根 bar 的**开盘**平了仓（回测口径本来也是
        # `position(t)=signal(t-1)` ⇒ 上一根的信号在这一根开盘成交），可页面还写着
        # 「样本结束，仍持仓」。把多出来的这根 bar 一起跑，平仓记录、K 线上的
        # 平仓标记、四个统计页就一起对上了 —— 同一份输入，才谈得上「对账」。
        #
        # 同一根 bar 内的价格跳动仍然只重画 K 线：一根一次的全量重建可以接受，
        # 每 5 秒一次会把主线程拖成「未响应」（三万点的净值曲线一次几百毫秒）。
        last = df.index[-1]
        if self._live_last_bar is not None and last != self._live_last_bar:
            step = barclock.rt_sec(cfg.period) or 0
            self._live_last_bar = last
            self._live_base = df
            self._present_single(
                cfg, rp, "含实时段",
                raw=(df, self._extra_periods(cfg)))
            self._on_log(
                f"{cfg.title()}：新 bar {last:%m-%d %H:%M}"
                + (f"（{cfg.period}）" if step else "")
                + "，回测**整份重跑** —— 交易记录 / 因子分析 / 阶段分析 / 绩效"
                  "都按这份含实时段的行情更新")
            return
        view.update_kline(rp.df)

    def _apply_live_multi(self, bars: dict) -> None:
        """多品种 / 截面的实时刷新：逐品种拼 K 线，只重画那一块。

        不整份重跑 `run_multi` / `run_cross`：那是 N 条腿各一遍回测（还有几十折
        机器学习），5 秒一趟主线程直接废掉。这里只给**当前选中那条腿**重跑一遍
        单品种回放，其余腿把拼好的底存着，切过去时再用。组合净值/绩效停在打开
        那一刻 —— 要最新的重开一次「查看回测」即可。
        """
        cfg = self._live_cfg
        base = self._live_base
        if cfg is None or not isinstance(base, dict) or not bars:
            return
        rev = self._live_sid_sym or {}
        _tabs, view = self._ensure_view("portfolio")
        for sid, live in bars.items():
            key = rev.get(str(sid))
            if not key or key not in base or live is None or live.empty:
                continue
            period = str(getattr(cfg, "period", "") or "1d")
            try:
                # 同单品种：从 loader 取纯本地历史重建，不在已合并帧上叠加
                local = None
                if self._loader is not None:
                    try:
                        local = self._loader(replay.market_of(cfg), key, period)
                    except Exception:      # noqa: BLE001
                        local = None
                if local is None or not len(local):
                    local = base[key]
                merged = self._merge_seg(local, live, f"{cfg.title()} {key}",
                                         key=key, period=period,
                                         prefix_cache=self._view_cache().frame(key, period), cfg=cfg)
                if merged is None or merged.empty:
                    continue
                base[key] = merged
                if self._live_kind == "cross":
                    # 截面腿不自己算信号，净值由父级一篮子权重给；这里只更新
                    # 价格，避免拿腿自己的规则算出另一个信号画上去
                    df_show = merged
                else:
                    one = self._leg_cfg(cfg, key)
                    rp = self._view_replay(one, merged, key, period)
                    df_show = rp.df if rp.ok else merged
                view.update_leg_kline(key, df_show)
            except Exception as exc:  # noqa: BLE001
                import traceback as _tb
                _msg = f"{key} 实时 K 线刷新失败：{type(exc).__name__}: {exc}"
                try:
                    from ttrade import eventlog
                    eventlog.emit("error", _msg + "\n" + _tb.format_exc())
                except Exception:      # noqa: BLE001
                    pass
                self._on_log(_msg)

    def _render_diag(self, t, i: int, cfg) -> None:
        """三列资金占用：平均开仓占用 / 峰值保证金占用 / 利用率。

        **平均 = 每笔交易开仓时压的钱**，取均值。不是逐根 bar 的均值 ——
        逐根会把空仓时间算进分母（日内策略一天只有两三根有仓），算出来只有
        本金的 1~2%，量的是「摊到每根 bar 用多少」而不是「出手一次用多少」。
        要跟「组合给它分了多少钱」比，必须用后者。

        峰值是逐根最大值（持仓期间保证金跟结算价走），和平均不是同一口径。

        没量过写「—」不写 0：0 会被读成「这条策略不用钱」。
        """
        u = self._usages.get(str(cfg.sid))
        if u is None:
            for j in (10, 11, 12):
                self._set_cell(t, i, j, "—", C_MUTED)
            it = t.item(i, 10)
            if it is not None:
                it.setToolTip("还没量。点上面的「量一下占用」跑一遍历史回测")
            return
        if u.avg_margin <= 0:
            for j in (10, 11, 12):
                self._set_cell(t, i, j, "—", C_MUTED)
            it = t.item(i, 10)
            if it is not None:
                it.setToolTip(
                    "量不出来：" + (u.note or "回测里一笔都没开过，没有占用可算"))
            return
        # 金额一律用「万」：26 条策略的占用从几千到几十万，写元位没人读得出量级
        self._set_cell(t, i, 10, f"{u.avg_margin / 10000:,.2f} 万", C_TEXT)
        self._set_cell(t, i, 11, f"{u.peak_margin / 10000:,.2f} 万", C_TEXT)
        self._set_cell(t, i, 12, f"{u.util * 100:.2f}%",
                       C_BAD if u.util > 0.9 else C_TEXT)
        it = t.item(i, 10)
        if it is not None:
            it.setToolTip(
                f"每笔开仓时平均压 {u.avg_margin / 10000:,.2f} 万"
                f"（名义敞口 {u.avg_notional / 10000:,.2f} 万 × 保证金率）\n"
                "口径：|手数| × 开仓价 × 乘数 × 保证金率，**逐笔取均值**\n"
                "（不是逐根 bar 的均值 —— 那个会被空仓时间稀释成 1~2%）\n"
                f"本金 {u.principal / 10000:,.1f} 万，"
                f"开仓预算 {u.capital / 10000:,.1f} 万，"
                f"共 {u.bars} 笔")
        it = t.item(i, 11)
        if it is not None:
            it.setToolTip(
                f"持仓期间压过的最高占用 {u.peak_margin / 10000:,.2f} 万"
                f"（逐根最大值，含持仓浮动；名义峰值 "
                f"{u.peak_notional / 10000:,.2f} 万）"
                + (f"\n= 本金的 {u.peak_margin / u.principal * 100:.1f}%"
                   if u.principal > 0 else ""))
        it = t.item(i, 12)
        if it is not None:
            it.setToolTip(
                "平均开仓占用 ÷ 本金 = **出手时用了分配额的几成**。\n"
                "`仓位` 那列写的 capital_pct% 就是这个数的上限：\n"
                "30% 仓位 + 利用率 28% → 它每次都几乎用满；\n"
                "利用率只有 8% 说明大部分开仓是被止损/风险口径卡住了手数。")

    @staticmethod
    def _child_status(cfg, slot: dict) -> tuple[str, str, str]:
        """子行的「状态」：只挑和「这个品种自己」有关的几个分支。

        父行那套状态逻辑还管着多账户、仅回测、重训原因等等，子槽位没有这些
        花样（它就是一个品种一路信号），用同一套只会多出几段永远进不去的分支。
        """
        if not slot:
            if getattr(cfg, "enabled", True):
                return ("接入中", C_MUTED,
                        "这条组合策略的子槽位快照还没到（刚启动时等几秒）")
            return "未启用", C_IDLE, "点「启动 / 停止」把它打开"
        if slot.get("error"):
            return "错误", C_BAD, str(slot["error"])
        if slot.get("ml_wait"):
            return "计算中", C_MUTED, "机器学习信号还没算出来，这段时间不动仓"
        if slot.get("running"):
            return "运行中", C_OK, str(slot.get("action") or "")
        return "已停止", C_MUTED, "启动开关是开的，但这一轮没跑起来"

    def _render_child(self, t, i: int, cfg, key: str) -> None:
        """展开出来的子行：这个品种自己的手数 / 目标仓 / 状态。

        数据来自引擎给每个品种建的子槽位（sid = `父sid#品种键`）—— 不是从父行
        推算的。父槽位的 `target` 是 `—`（27 个目标仓加起来没有意义），子槽位
        才有「这个品种该拿几手」。
        """
        sid = f"{cfg.sid}{GROUP_SEP}{key}"
        slot = self._slot_view.get(sid) or {}
        if not slot:
            # 多账户时子槽位也按账户分开存，取第一个账户那份
            by = self._slot_multi.get(sid) or {}
            slot = next(iter(by.values()), {}) if by else {}
        lots = _int(slot.get("lots"))
        is_cross = str(getattr(cfg, "family", "") or "") == "cross"
        # 品种名同样按「这个品种当天最后一笔是开还是平」上色（2026-12-11 用户：
        # 「多品种策略的话，除了策略名标志颜色，品种的行，也在品种名字标志颜色，
        # 也是该策略的某个品种的当交易日开平仓来决定颜色」）。
        # 截面对冲策略的子行**照样分开放**（用户：「品种名同样按照开仓平仓
        # 标记颜色」）—— 只有它那一行策略名不分。
        self._paint_trade_kind(t, i, slot)
        theo = _int(slot.get("theo", slot.get("target")))
        size = (_cross_child_size_text(cfg, slot) if is_cross
                else _child_size_text(cfg)) + _lots_label(lots, theo)
        self._set_cell(t, i, 3, size, C_TEXT)
        it3 = t.item(i, 3)
        if it3 is not None:
            if is_cross:
                # 截面腿的「仓位」是父级一篮子给的权重，不是「本金 ÷ 品种数」。
                # 两者放一起对账会差 N 倍，必须说清楚。
                w = 0.0
                try:
                    w = float(slot.get("cross_w", 0.0) or 0.0)
                except (TypeError, ValueError):
                    pass
                it3.setToolTip(
                    f"截面权重 {w:+.3f}（占整份本金，正多负空）\n"
                    f"名义额 = 本金 × |权重| = "
                    f"{float(getattr(cfg, 'principal', 0) or 0) * abs(w) / 10000:,.1f} 万\n"
                    "手数 = 名义额 ÷ (真实价 × 合约乘数)，按调仓日四舍五入\n"
                    + (f"这一腿现在是 {lots} 手\n" if lots else
                       "\n引擎还没算出实际手数（需要行情）"))
            else:
                # 「仓位」列括号里的手数是**现在这根 K 线**下「如果开新仓会下几手」；
                # 「理论」列是**这一笔开仓时定下的手数**。波动变了这两个数就会不一样
                # （用户 2026-11-23 就是拿这两列对的账，得说清楚）。
                it3.setToolTip(
                    f"这个品种分到的钱 = 总本金 ÷ 品种数"
                    + ("，再乘仓位比例" if "·" in size else "")
                    + (f"\n按现在这根 K 线的波动，**现在开新仓**会是 {lots} 手\n"
                       "（「理论」列给的是这一笔开仓时定下的手数 —— 波动一变，"
                       "这两个数就会不同，属正常）" if lots > 0 else
                       "\n引擎还没算出实际手数（需要行情）"))
        # 🔴 理论持仓读引擎的 `theo`，不是 `target`。K 线内那一族（`sbbox_ib`
        # 等）的 `target` 是**下单目标**，盘中价格没碰到触发价就是 0；`theo` 才是
        # 策略口径该持多少（= 方向 × 开仓手数，和回测同一口径）。2026-11-23 用户报
        # 「sbbox多品种波段1h 的 34 个品种理论持仓全是 +0，回测里 29 个品种有仓」
        # —— 就是这里读了 target，而那 29 个正好是状态机给出非零信号的品种数。
        #
        # 🔴 手数这一半的判据（用户 2026-11-23 第二次纠正）：「理论列需要按照开仓
        # 的手数来算，不能根据当前 k 线来算，实际上应该就从开仓那边获取，而不是
        # 自己擅自计算」。所以 `theo_lots` 是**开仓那一根**算出来就锁死的，
        # 与回测交易记录里那一笔的「手数」逐位相等 —— 提示语必须这么说，不能再
        # 写「通常不会相等，那是另一根 K 线算的」（那是在替 bug 圆场）。
        # 上面已经算过一次，复用（同一个表达式，别再取一遍）
        if slot.get("running"):
            self._set_cell(t, i, 5, f"{theo:+d}", C_TEXT)
            it5 = t.item(i, 5)
            if it5 is not None:
                if is_cross:
                    w = 0.0
                    try:
                        w = float(slot.get("cross_w", 0.0) or 0.0)
                    except (TypeError, ValueError):
                        pass
                    it5.setToolTip(
                        f"{key} 的理论净仓 {theo:+d} 手\n\n"
                        "冷启动把回测最后一笔仍持仓的手数落成 based_target，"
                        "和交易记录末笔一致；不再按当前权重 × 现价 × 合约乘数现算。\n"
                        "下次调仓发 target−based_target 的差额，发完再把 target 赋回 based_target。\n"
                        f"父级当前权重 {w:+.3f} 只用于下一次真调仓；这一腿自己不算信号")
                elif slot.get("intrabar"):
                    it5.setToolTip(
                        f"{key} 的理论净仓 {theo:+d} 手\n\n"
                        "手数**是开仓那一根定下来的**，之后整笔持有期间不再变\n"
                        "（和回测交易记录里那一笔的「手数」是同一个数）：\n"
                        "　　手数 = 每笔止损金额 ÷ (开仓那根止损距离 × 合约乘数)\n"
                        "止损金额见左「仓位」列（本金 ÷ 品种数 × 止损百分比）。\n"
                        "波动变小、止损距离变窄，手数会变多 —— 但那只会体现在\n"
                        "**下一笔**开仓上，不会把这笔的持仓改来改去。\n\n"
                        "K 线内策略：实际下单要等盘中价格碰到触发价，"
                        "所以账户里可能还没有这笔仓")
                else:
                    it5.setToolTip(f"{key} 的目标净仓 {theo:+d} 手")
        else:
            self._set_cell(t, i, 5, "—", C_MUTED)
        text, color, tip = self._child_status(cfg, slot)
        self._set_cell(t, i, 6, text, color)
        it6 = t.item(i, 6)
        if it6 is not None and it6.toolTip() != tip:
            it6.setToolTip(tip)
        # 这三列**每个品种自己算**（引擎按子槽位的持仓和成本算好推过来）
        self._render_pnl(t, i, slot)
        # 占用那三列是「整条策略」量出来的，摊不到单个品种头上
        for j in (10, 11, 12):
            self._set_cell(t, i, j, "—", C_MUTED)

    @staticmethod
    def _money_text(v) -> str:
        """盈亏那两格的字。带符号的元，千分位。

        `None` 是「算不出来」（缺价 / 缺乘数），写「—」；写 0 会被读成
        「不赚不亏」，那是另一回事。空仓时是真 0，就写 `+0`。
        """
        if v is None:
            return "—"
        try:
            return f"{float(v):+,.0f}"
        except (TypeError, ValueError):
            return "—"

    @staticmethod
    def _merge_pnl(slots: dict) -> dict:
        """多账户：各账户的盈亏相加，价格取第一个有值的。

        金额可加（每个账户已经按自己的手数 × 乘数折成元），所以合计有意义；
        价格不可加，也不需要 —— 同一条策略在各账户上盯的是同一个品种。
        任何一个账户算不出来就整体写 `None`：半个和比「—」更容易被误读。

        🔴 当日盈亏**只加同一个交易日**的（2026-11-29 用户）：夜盘品种周五夜里
        那根属于下周一、无夜盘品种那根属于周五，混在一起加就是两天的钱。基准取
        最晚那天（`day_td`），更早的账户不计入当日（持仓盈亏照加）。

        这一步之后还会再过一道 `day_on_market()`：把整条策略摆到**整个市场最新
        交易日**上（用户 2026-12-02）。两道的分工是「账户之间对齐」和「品种之间
        对齐」—— 这里只管前者，别把它当成最终显示值。
        """
        px = None
        note = ""
        days = []
        for one in (slots or {}).values():
            d, p = one.get("day_pnl"), one.get("pos_pnl")
            if d is None or p is None:
                return {"price": px, "day_pnl": None, "pos_pnl": None,
                        "day_td": "", "pnl_note": note
                        or str(one.get("pnl_note") or ""),
                        "underlying": next(
                            (v.get("underlying") for v in (slots or {}).values()
                             if v.get("underlying")), "")}
            days.append((str(one.get("day_td") or ""), float(d), float(p)))
            if px is None and one.get("price") is not None:
                px = one["price"]
            note = note or str(one.get("pnl_note") or "")
        day_td = max((t for t, _d, _p in days), default="")
        day = sum(d for t, d, _p in days if not day_td or not t or t == day_td)
        pos = sum(p for _t, _d, p in days)
        return {"price": px, "day_pnl": day, "pos_pnl": pos, "day_td": day_td,
                "pnl_note": note,
                "underlying": next((v.get("underlying") for v in (slots or {}).values()
                                    if v.get("underlying")), "")}

    def _render_pnl(self, t, i: int, slot: dict) -> None:
        """「品种价格 / 当日盈亏 / 持仓盈亏」三格。

        两个数都要有 tooltip 说口径，否则用户一定会问「当日盈亏为什么和我
        在交易页看到的对不上」—— 交易页那一列是**账户**的，这里是**这条策略
        自己账本**算的；账户里还混着别的策略和手工单。

        🔴 当日盈亏一律先过 `day_on_market()`（用户 2026-12-02）：摆到**整个
        市场最新交易日**上，这个品种还没交易到那天就写 0。原来那一格是「这条
        策略最后一根 K 线所属交易日」的盈亏 —— 夜盘 21:00 一开，有夜盘的品种
        已经跑到次日，股指那类没有夜盘的还停在当天，一张表里并排放着两天的钱。
        """
        # 父行（多账户合并）/ 子行都走这里，所以裁剪放在这一处就够
        slot = day_on_market(slot, self._mtd or "")
        px = slot.get("price")
        day = slot.get("day_pnl")
        pos = slot.get("pos_pnl")
        note = str(slot.get("pnl_note") or "")
        up = slot.get("underlying") or ""
        gap = str(slot.get("day_gap") or "")

        if px is None:
            self._set_cell(t, i, 7, "—", C_MUTED)
            tip7 = "还没有行情（策略没启动，或者这个合约没订上盘口）"
            if slot.get("multi"):
                tip7 = ("组合策略没有「一个」价格 —— N 个品种各是各的价，"
                        "点名称展开，逐品种看")
            it = t.item(i, 7)
            if it is not None and it.toolTip() != tip7:
                it.setToolTip(tip7)
        else:
            # 小数位跟着这个合约的最小变动价位走（用户 2026-11-20）：
            # 铜 90,040、棉花 5,056、国债 118.115 —— 一律 `:.2f` 是假精度
            self._set_cell(t, i, 7, SI.price_text(px, up), C_TEXT)
            it = t.item(i, 7)
            if it is not None and it.toolTip() != (f"{up or '当前合约'} 最新价"):
                it.setToolTip(f"{up or '当前合约'} 最新价")

        for j, v, why in ((8, day, "day"), (9, pos, "pos")):
            text = self._money_text(v)
            if v is None:
                color = C_MUTED
            else:
                f = float(v)
                color = C_UP if f > 0 else (C_DOWN if f < 0 else C_MUTED)
            self._set_cell(t, i, j, text, color)
            it = t.item(i, j)
            if it is None:
                continue
            if why == "day":
                tip = ("当日盈亏 = 本**交易日**的盯市盈亏（夜盘归下一个交易日，不是自然日）：\n"
                       "　· 持仓浮动　 = (最新价 − 基准) × 理论手数 × 乘数；\n"
                       "　　　　基准分两档：**当日建的仓取建仓价**（于是和持仓盈亏相等）；\n"
                       "　　　　　　　　　**隔夜仓取昨交易日收盘**（昨日的**日盘**那根，"
                       "不是昨结算；夜盘那根属于次日）。\n"
                       "　· 已平仓　　 = Σ(平仓价 − 昨收) × 手数 × 乘数 × 方向，\n"
                       "　　　　　　 取回测交易记录里**本交易日**平掉的那几笔。\n"
                       + (f"🔴 这一格现在是 0：这个品种最新只有 **{gap}** 的行情，"
                          f"而整个市场已经走到 **{self._mtd}** ——\n"
                          "　它还没有市场最新交易日的行情，这半天不赚不亏。\n"
                          "　夜盘没有夜盘的品种、09:30 前金融期货都属于这种。\n"
                          if gap else
                          f"🔴「当日」= **整个市场最新交易日**（{self._mtd or '—'}），"
                          "不是这条策略最后一根 K 线那天：\n"
                          "　夜盘 21:00 一开，有夜盘的品种就已经跑到次日；没夜盘的"
                          "品种还停在当天，\n　它那一格的 0 表示「市场走到这天了，"
                          "它还没开盘」，不是「不赚不亏」的巧合。\n")
                       + "🔴 两个数都是**策略理论上的** —— 理论仓 = 方向 × 开仓手数\n"
                       "（开仓那根定下来就锁死，不随当前 K 线的波动重算），\n"
                       "不读台账、不读账户成交。实际下没下、成交价多少都不影响它。")
            else:
                tip = ("持仓盈亏 = (最新价 − 理论建仓价) × 理论手数 × 乘数。\n"
                       "理论建仓价**由策略自己给出**：\n"
                       "　· 正常调仓 ⇒ 这一笔**实际下发**的限价（对手价，已含滑点）；\n"
                       "　· K 线内进出场 ⇒ 策略算出的**触发价**（叠加每边成本）；\n"
                       "　· 还没发过委托 ⇒ 按信号翻向那根的下一根开盘倒推（兜底，\n"
                       "　　　　　　　　　　　和回测 position(t)=signal(t-1) 同一个假设）。\n"
                       "🔴 不读台账均价、不读账户成交。")
            if note:
                tip += "\n" + note
            if it.toolTip() != tip:
                it.setToolTip(tip)

    def _build_total_row(self, t, i: int) -> None:
        """「合计」行的骨架：整行浅底 + 首格写「合计」。

        只搭壳不填数 —— 数字每秒变一次，走 `_render_total`；这里只在重建
        表格时跑一遍（切账户、加删策略、展开/收起）。
        """
        bg = QColor(C_TOTAL_BG)
        for j in range(t.columnCount()):
            item = QTableWidgetItem("合计" if j == 0 else "")
            item.setBackground(bg)
            item.setForeground(QColor(C_TEXT))
            if j >= 3:
                item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            if j in (0, 8, 9):
                # 名称和两个金额加粗：一眼能看出这是汇总，不是又一条策略
                f = item.font()
                f.setBold(True)
                item.setFont(f)
            t.setItem(i, j, item)

    def _render_total(self, t, rows: list, i: int) -> None:
        """最后一行「合计」：所有策略的**当日盈亏 / 持仓盈亏**加起来。

        🔴 只加**父行**（一条策略算一次）。展开出来的品种行是那一条策略内部的
        拆分，不是额外的钱 —— 一起加，展开的那几条就被算了两遍。
        🔴 口径和上面每一行**一模一样**（理论仓 × 价格差 × 乘数），不读台账、
        不读账户成交。它只是各行相加，不是另算一套。
        🔴 有策略算不出来（`None`：没行情 / 乘数没维护）时，合计只加算得出来
        的那部分，并在这两格后面打一个 `*`、tooltip 里写清「N 条未计入」。
        写「—」会让整行失去意义，按 0 算又是在撒谎。

        🔴 **当日盈亏按「整个市场最新交易日」统一**（2026-12-02 用户）：每一行先过
        `day_on_market()`，这个品种还没交易到市场最新那天的当日盈亏记 0。所以
        合计就是**这些已经同日的数直接相加** —— 以前那套「只挑最晚那一天加、
        更早的腿不计入」的筛法随之取消：裁剪之后它们本来就是 0，早就等价了，
        留两套逻辑迟早会分叉。
        """
        if i < 0 or i >= t.rowCount() or i != t.rowCount() - 1:
            return
        pos = 0.0
        n = missing = 0
        picks = []
        for row in rows:
            if row.get("kind") != "parent":
                continue
            slots = self._slots_of(row["cfg"])
            n += 1
            # 多账户：各账户的盈亏相加（和 `_render` 里那一行同一套合并规则）
            slot = (self._merge_pnl(slots) if len(slots) > 1
                    else next(iter(slots.values()), {}))
            # 🔴 和上面每一行同一套口径：先摆到整个市场最新交易日（用户 2026-12-02）。
            # 裁剪过的行当日盈亏已经是 0，这里直接加就行 —— 不再需要「只挑最晚
            # 那一天」的筛选，因为所有行现在说的都是同一天。
            slot = day_on_market(slot, self._mtd or "")
            d, p = slot.get("day_pnl"), slot.get("pos_pnl")
            if d is None or p is None:
                missing += 1
                continue
            picks.append(slot)
        day = sum(float(s["day_pnl"]) for s in picks)
        pos = sum(float(s["pos_pnl"]) for s in picks)
        # 那些「还没有市场最新交易日行情」的行：当日记 0，tooltip 里点名
        off = [f"{s.get('title') or s.get('sid')}（{s.get('day_gap')}）"
               for s in picks if s.get("day_gap")]
        star = "*" if missing else ""
        for j, v in ((8, day), (9, pos)):
            f = float(v)
            color = C_UP if f > 0 else (C_DOWN if f < 0 else C_MUTED)
            # 只有「当日」那格需要为「按天筛过」打星；持仓是全员相加
            self._set_cell(t, i, j, self._money_text(v) + (star if j == 8 else
                                                          ("*" if missing else "")),
                           color)
            it = t.item(i, j)
            if it is not None:
                fnt = it.font()
                fnt.setBold(True)
                it.setFont(fnt)
                it.setBackground(QColor(C_TOTAL_BG))
                tip = (f"全部 {n} 条策略的理论盈亏合计"
                       f"（{'当日' if j == 8 else '持仓'}视角）。\n"
                       "只加父行 —— 展开出来的品种行是那条策略内部的拆分，"
                       "不是额外的钱。\n"
                       + (f"⚠ 有 {missing} 条算不出来（没行情 / 乘数没维护），"
                          "未计入，所以标了 *。\n" if missing else "")
                       + ((f"🔴 全部摆到**整个市场最新交易日**（{self._mtd or '—'}）上："
                           "这个品种还没交易到那天的，当日盈亏记 0（它今天还没开盘，"
                           "不是不赚不亏的巧合）。\n"
                           f"现在有 {len(off)} 条属于这种，原「当日」分别是：\n　　"
                           + "、".join(off[:8]) + ("…\n" if len(off) > 8 else "\n"))
                          if (j == 8 and off) else "")
                       + ("🔴 合计的当日盈亏全部是**同一个交易日**"
                          f"（{self._mtd or '—'}）的数，可以直接相加。\n"
                          if (j == 8 and not off) else "")
                       + "口径和上面每一行完全一样：理论仓 × 价格差 × 乘数，\n"
                         "不读台账、不读账户成交。")
                if it.toolTip() != tip:
                    it.setToolTip(tip)
        it0 = t.item(i, 0)
        if it0 is not None:
            txt = f"合计（{n} 条策略）"
            if it0.text() != txt:
                it0.setText(txt)
            tip0 = (f"{n} 条策略的理论盈亏汇总。\n"
                    "双击 / 展开那一套在这里不生效 —— 它不是一条策略。")
            if it0.toolTip() != tip0:
                it0.setToolTip(tip0)

    @uitrace.timed(name="paint_trade_kind")
    def _paint_trade_kind(self, t, row: int, slot: dict) -> None:
        """把策略名称（第 0 列）按当日最后一笔交易着色。

        `slot["last_trade"]` 是引擎给的 `"open"` / `"close"` / `""`。
        子行（多品种展开）也照父策略的状态上色 —— 它本来就是同一条策略。
        """
        kind = str((slot or {}).get("last_trade") or "")
        if kind not in ("open", "close"):
            kind = ""
        it = t.item(row, 0)
        if it is None:
            return
        want = C_TRADE_OPEN if kind == "open" else C_TRADE_CLOSE
        # 已是对的就不再 set：秒刷每轮都设一次会让表格重绘，白白闪
        prev = getattr(it, "_trade_kind", "")
        if prev == kind and prev:
            return
        if not kind:
            # 换交易日 / 这条策略今天没动 ⇒ 把颜色还回去。
            # 不还的话，昨天绿着的名字会一直绿到今天（秒刷只改不还原）。
            if prev:
                it.setForeground(QColor(C_TEXT))
                try:
                    it._trade_kind = ""
                except Exception:                # noqa: BLE001
                    pass
            return
        it.setForeground(QColor(want))
        try:
            it._trade_kind = kind
        except Exception:                        # noqa: BLE001
            pass
        # tooltip 里也写一句，鼠标悬停能确认颜色含义。
        # 先剥掉上一次写的那句，避免「开仓」「平仓」两句叠在一起。
        base = it.toolTip() or ""
        for old_note in ("今天最后一笔是开仓", "今天最后一笔是平仓"):
            base = base.replace(old_note, "").replace("\n\n", "\n").strip("\n")
        note = ("今天最后一笔是开仓" if kind == "open"
                else "今天最后一笔是平仓")
        it.setToolTip((base + "\n" if base else "") + note)

    @uitrace.timed(name="_render")
    def _render(self) -> None:
        self._render_ts = time.monotonic()
        # 「整个市场最新交易日」这一轮只算一次：每行都调一次会把 27 个品种的
        # 槽位扫 27 遍，而它是全页共享的一个数。
        self._mtd = self._market_day()
        t = self.tbl_strat
        # 行 → 策略的映射由 `_fill_strategies` 建（展开时一个策略占多行）。
        # 还没建过（第一次渲染早于填表）就退回「一条策略一行」
        rows = self._rows or [{"kind": "parent", "cfg": c, "key": "",
                               "multi": False} for c in self._items]
        for i, row in enumerate(rows):
            cfg = row["cfg"]
            # 最后一行是「合计」（`rowCount() - 1`），数据行只到它上面一行。
            # 用 `i + 1` 而不是 `i`：表格还没按当前行数建好时（退回上面那个
            # 兜底列表），宁可一行都不画，也不许把策略数据写进合计行。
            if i + 1 >= t.rowCount():
                break
            if row["kind"] == "child":
                self._render_child(t, i, cfg, row["key"])
                continue
            slots = self._slots_of(cfg)
            # 多账户时「这条策略的目标仓」不是唯一的一个数（每个账户一个），
            # 塞其中一个进这一列就是错的 —— 交给右下监控器逐合约列出
            many = len(slots) > 1
            slot = {} if many else next(iter(slots.values()), {})
            self._render_diag(t, i, cfg)
            # 价格 / 当日盈亏 / 持仓盈亏。多账户时各账户的盈亏相加（钱是可加的），
            # 价格取第一个有价的那个（同一条策略盯的还是同一个品种）
            self._render_pnl(t, i, self._merge_pnl(slots) if many else slot)
            # 理论持仓读 `theo`（普通策略它等于 target；K 线内那一族是
            # signal × lots，见 `_render_child` 上的注释）
            # 名称按「当日最后一笔交易」上色（2026-12-11 用户）：
            #   最后开仓 → 绿，最后平仓 → 橙，当天没动 → 保持默认色。
            # 放在秒刷里而不是一次性填表里：`real_legs` 会随发单实时变化，
            # 填表只跑一次，颜色就永远停在打开那一刻。
            # 多账户时 `slot` 是空 dict（目标仓不唯一），颜色从任一账户取
            # —— 同一条策略的 `real_legs` 在每个账户快照里是同一份
            _sl = slot or next(iter(slots.values()), {}) or {}
            if str(getattr(cfg, "family", "") or "") == "cross":
                # 🔴 截面对冲策略是**同时多空调仓**，「开/平」没有单一含义
                # （2026-12-11 用户：「只要当天有交易，策略名称就标志绿色，
                # 不用区分开仓平仓」）。所以把 open/close 都折成「有交易」。
                _sl = dict(_sl)
                if _sl.get("last_trade"):
                    _sl["last_trade"] = "open"
            self._paint_trade_kind(t, i, _sl)
            theo = _int(slot.get("theo", slot.get("target")))
            multi = _int(slot.get("multi"))
            # 仓位列写「口径 → 手数」，手数的两种口径见 `_lots_label`
            lots = _int(slot.get("lots"))
            size = cfg.size_text() + _lots_label(lots, theo)
            self._set_cell(t, i, 3, size, C_TEXT)
            it3 = t.item(i, 3)
            if it3 is not None:
                if multi:
                    it3.setToolTip(
                        f"{multi} 个品种各按自己的保证金算手数，逐合约见右下监控器。\n"
                        f"资金按品种数均分：每个品种 {cfg.principal / multi / 10000:g} 万"
                    )
                else:
                    it3.setToolTip(
                        f"每手保证金按品种自己的比例算（商品/股指约 10 倍，国债 30~50 倍）。"
                        f"\n当前价下满仓 {lots} 手" if lots > 0 else
                        "引擎还没算出实际手数（需要行情）"
                    )
            # 「理论」只对**正在运行**的策略显示。停机（报单到顶 / 出错）不会清零
            # target，继续显示 -11 会让人以为它还在管这 -11 手；而监控器按 running
            # 汇总，那边是 0 /「未托管」—— 同一页两处就打架了。停机时显示「—」，
            # 把残值放进 tooltip。
            if many:
                # 多账户：每个账户一个槽位，目标仓不唯一
                self._set_cell(t, i, 5, "—", C_MUTED)
                it5 = t.item(i, 5)
                if it5 is not None:
                    bits = [f"{k or '默认'}：目标 {_int(v.get('target')):+d} 手"
                            + ("" if v.get("running") else "（未运行）")
                            for k, v in slots.items()]
                    it5.setToolTip(
                        f"这条策略挂在 {len(slots)} 个账户上，各算各的手数：\n　"
                        + "\n　".join(bits)
                        + "\n逐合约的持仓在右下监控器里")
            elif slot.get("running") and multi:
                # 多品种没有「一个」目标仓：19 个品种各有一个，加起来是 19 个
                # 不同合约的手数之和，没有任何意义。逐合约的去监控器看
                self._set_cell(t, i, 5, "—", C_MUTED)
                it5 = t.item(i, 5)
                if it5 is not None:
                    it5.setToolTip(
                        f"{multi} 个品种各自的目标仓在右下监控器里逐合约列出"
                    )
            elif slot.get("running"):
                self._set_cell(t, i, 5, f"{theo:+d}", C_TEXT)
                it5 = t.item(i, 5)
                if it5 is not None:
                    if slot.get("intrabar"):
                        it5.setToolTip(
                            f"策略的理论净仓 {theo:+d} 手（按已收盘那根 K 线算，"
                            "与回测同一口径）\n"
                            "K 线内策略：实际下单要等盘中价格碰到触发价，"
                            "所以账户里可能还没有这笔仓")
                    else:
                        it5.setToolTip(
                            f"策略当前目标净仓 {theo:+d} 手\n"
                            "🔴 这就是「现在该持有的仓」：最新一根已收盘 K 线算出的"
                            "信号要等**下一根开盘**才生效，理论仓与发单同一时刻变。\n"
                            "所以收盘后看到的仍是当天持有的那个仓 —— 夜盘 21:00 一开、"
                            "或次日 09:00 一开，才会翻成新方向。")
            else:
                self._set_cell(t, i, 5, "—", C_MUTED)
                it5 = t.item(i, 5)
                if it5 is not None:
                    it5.setToolTip(
                        (f"策略未运行。停机前最后目标 {theo:+d} 手，不再参与托管；"
                         "实际持仓在右下监控器里记为「未托管」。")
                        if slot else "还没启动"
                    )

            # 这里**不再有「实际」列**。账户净仓是所有策略 + 手工单 + 别的平台的
            # 和，单条策略的「实际」根本不存在，拿账户去比只会显示成一片红。
            # 要核对账户，看右下监控器（策略理论 / 账户实际 / 差额），对齐也只在
            # 那里的一键对齐里做。

            # 状态列只放短标签，「买了 2 手 @ 3046」这种细节放 tooltip ——
            # 塞进表格会把列挤成一团，横向滚动条一起来就没人看了。
            if not slot:
                if cfg.enabled and self.ctl.is_running(self._account_of(cfg)):
                    # 账户连接在跑、但引擎还没推来这一条的快照。两种可能：刚点完
                    # 启动正在连（几秒），或者从别处加进来后一直没推给引擎。
                    # 只说「未接入」会让人以为按钮没生效，去连点第二下
                    text, color = "接入中", C_MUTED
                    tip = ("账户连接在跑，这条的首份快照还没到。\n"
                           "刚点过启动的话等几秒；一直这样就是没接上，"
                           "再点一次「启动 / 停止」")
                else:
                    text, color, tip = "未连接", C_IDLE, "还没启动"
            elif slot.get("error") and "暂不支持实盘" in str(slot["error"]):
                # 截面这一类「引擎结构上跑不了」的，不该显示成红字「错误」——
                # 那不是故障，是这一条本来就只能回测。原因留在 tooltip 里
                text, color, tip = "仅回测", C_MUTED, slot["error"]
            elif slot.get("error") and (
                    "还没有训练产物" in str(slot["error"])
                    or "训练产物" in str(slot["error"])):
                # 截面 ML / 因子 ML 缺产物：**不是故障**，是还没训练。显示成红色
                # 「错误」会让人以为程序坏了（用户 2026-11-25 报「ML 截面加载
                # 显示错误」）。改成「待训练」并说清楚去哪训，tooltip 留在原消息
                _why = str(slot["error"])
                text, color = "待训练", C_MUTED
                tip = _why + ("\n在组合页选中这条策略点「训练模型」，训完重新启动。"
                              if "训练" in _why else "")
            elif slot.get("error"):
                text, color, tip = "错误", C_BAD, slot["error"]
            elif slot.get("ml_wait"):
                # 机器学习还没出信号。这段时间**不动仓**，显示成「运行中」会让人
                # 以为它在按 0 信号平仓。
                #
                # 三种等待长得一样，等待时间差 10 倍，必须分开说：
                #   retrain —— 没有可用产物，退回后台重训（几十秒到十几分钟）
                #   其他   —— 算不出来的**真实原因**（永远等不到）
                #   空     —— 还在算（快路径，几秒）
                why = str(slot.get("ml_why") or "")
                if why == "retrain":
                    text, color = "重训中", C_MUTED
                    tip = ("没有可用的训练产物，正在后台重新训练模型。\n"
                           "这一步很慢（每个品种几十秒，19 个品种十几分钟），"
                           "算出来之前不动仓。\n"
                           "建议先点「训练模型」把模型训好，再启动实盘。")
                elif why:
                    text, color = "信号异常", C_BAD
                    tip = (f"机器学习信号算不出来：{why}\n"
                           "算出来之前不动仓。\n"
                           "细节看日志：%LOCALAPPDATA%\\ChanQuant\\logs\\live.log")
                else:
                    text, color = "计算中", C_MUTED
                    tip = ("机器学习正在算信号（用训练好的模型，只预测不重训），"
                           "算出来之前不动仓。\n品种多 / 历史长时第一次要等几十秒")
            elif slot.get("running"):
                text, color = "运行中", C_OK
                tip = slot.get("action") or ""
            elif cfg.enabled:
                text, color = "已停止", C_MUTED
                tip = "启动开关是开的，但这一轮没跑起来 —— 看看顶部连接状态和日志"
            else:
                text, color, tip = "未启用", C_IDLE, "点「启动 / 停止」把它打开"
            self._set_cell(t, i, 6, text, color)
            it = t.item(i, 6)
            if it is not None and it.toolTip() != tip:
                it.setToolTip(tip)

        # 最后一行「合计」—— 和上面各行同一轮渲染，数字才会同步
        self._render_total(t, rows, len(rows))

        # 🔴 变量名不能复用（2026-12-11 现场：每 0.4 秒一次
        # `ValueError: too many values to unpack (expected 2, got 6)`，日志刷了
        # 6769 行、界面卡死）。上面那段为了算「日内额度」用过 `rows`，里面装的是
        # `limit_rows` 的六元组 `(account, exchange, orders, …, cancels, …)`；
        # 这里再拿它当「不一致列表」解包 `for _k, r in rows` 必然炸。
        # 和 #320「`row` 被 Timestamp 覆盖」是同一类事故 —— 名字要区分开。
        mis_rows = []
        for key, snap in self._snaps.items():
            if not self._in_watch(key):
                continue                     # 没勾的账户不监控（见「监控账户」）
            for r in snap.get("mismatch") or []:
                mis_rows.append((key, r))
        mis_rows.sort(key=lambda kr: (not kr[1].get("managed"), kr[0],
                                      kr[1]["symbol"]))
        m = self.tbl_mon
        # 内容没变就不重建。重建一次要给每格新建 QTableWidgetItem，
        # 几十个合约不一致的时候这活儿一秒干一次，主线程就废了
        sig = tuple((k, r["symbol"], r["target"], r["actual"], r["delta"],
                     bool(r.get("managed")), int(r.get("a_long") or 0),
                     int(r.get("a_short") or 0),
                     # 「回测口径 / 实盘没触发过」进签名：说明列的文字靠它区分
                     bool(r.get("theo_only")),
                     bool(self._snaps.get(k, {}).get("account_ready", True)),
                     # 持仓有没有真读回来也要进签名：它是「账户实际」这一格的
                     # 画法之一（读不到要画「—」），不进签名就不会重绘
                     bool(self._snaps.get(k, {}).get("pos_synced", True)),
                     # 「用户主动登出」和「压根没接上」说明文字不一样，同样要进
                     bool(self._snaps.get(k, {}).get("user_detached", False)))
                    for k, r in mis_rows)
        if sig != self._mon_sig:
            # 🔴 逐格 setItem 期间关重绘（2026-12-14 实测 `_render` 最长 **2391ms**，
            # uitrace 的栈就停在 `m.setItem`）。这张表是「账户 × 合约」的差额，
            # 几十行 × 6 列，每格一个 QTableWidgetItem，开着重绘等于每格都算一遍
            # 布局。签名最后才更新：中途抛异常就当没填过，下一轮重来。
            m.setUpdatesEnabled(False)
            m.setRowCount(len(mis_rows))
            for i, (key, r) in enumerate(mis_rows):
                managed = bool(r.get("managed"))
                locked = bool(r.get("locked"))
                snap = self._snaps.get(key, {})
                logged_in = bool(snap.get("account_ready", True))
                # 🔴 「读不到」和「读到了、是 0」必须长得不一样（2026-11-23 融航
                # SA701：柜台一条持仓回包都没给，`_pos` 是空字典，这里就写了个
                # 「账户实际 0」，看着像账户真的平了）。读不到一律画「—」。
                synced = bool(snap.get("pos_synced", True))
                have = str(r["actual"])
                if locked:
                    # 净 0 但两条腿都有仓。只写 0 等于什么都没说
                    have = (f"{r['actual']}（多{r['a_long']} 空{r['a_short']}）")
                delta_txt = _delta_text(r)
                note = "策略持仓" if managed else "未托管（策略已停或手工开仓）"
                if r.get("theo_only"):
                    # 理论仓来自回测口径、实盘这一轮从没触发过入场 ——
                    # 不说清楚的话，用户会以为账户里已经有这笔仓、对齐只是「调一调」
                    note += " · 回测口径（实盘还没触发过入场，对齐会市价补开）"
                if locked:
                    note += " · 锁仓，两条腿都要平"
                if not logged_in:
                    # 账户登出时持仓是上次的旧数，而且对齐发不出去。必须让人一眼
                    # 看出「这行现在动不了」，否则点确认后一笔不发，像按钮坏了。
                    # 🔴 两种「没有账户」要分开说（2026-11-23）：用户自己点了登出
                    # 是一个意思，这条连接压根没接上（启动失败 / 在交易页重新登录
                    # 过）是另一个意思 —— 后者点「刷新」就能接回来，不说清楚用户
                    # 只会反复点刷新然后觉得按钮坏了。
                    if snap.get("user_detached"):
                        note = ("已手动登出账户（点上面的「登录 / 登出账户」接回来），"
                                "对齐会跳过 · ") + note
                    else:
                        note = ("这条连接没接上账户（不是「账户没仓」，也不是持仓没"
                                "读回来）；点「刷新」会按账户配置重新登录，对齐会跳过 · "
                                ) + note
                    have = delta_txt = "—"
                elif not synced:
                    note = ("持仓还没从柜台读回来（这一格不是 0，是还不知道） · "
                            + note)
                    have = delta_txt = "—"
                vals = [
                    key, r["symbol"], str(r["target"]), have,
                    delta_txt, note,
                ]
                for j, v in enumerate(vals):
                    # 🔴 **复用 item、只在变了才写**（2026-12-14 稳态实测 `_render`
                    # 最长 2205ms，栈停在 `m.setItem`）：原来每秒把 6 格全部新建一遍，
                    # 旧 item 被丢、每格都发一次 dataChanged。QTableWidget 的
                    # `setText` 只有文字真变了才发信号，所以「先比再写」才真省重绘。
                    item = m.item(i, j)
                    if item is None:
                        item = QTableWidgetItem()
                        m.setItem(i, j, item)
                    if item.text() != v:
                        item.setText(v)
                    if j in (2, 3, 4):
                        al = Qt.AlignRight | Qt.AlignVCenter
                        if int(item.textAlignment()) != int(al):
                            item.setTextAlignment(al)
                    fg = None
                    if j == 4:
                        # 差额是「—」（持仓没读到 / 没登录）时不能染成红色：
                        # 红字的意思是「这一行真的差这么多」，读不到时没这个结论
                        loud = managed and delta_txt != "—"
                        fg = QColor(C_BAD if loud else C_MUTED)
                    elif j == 5 and (not managed or not synced or not logged_in):
                        fg = QColor(C_MUTED)
                    if fg is not None and item.foreground().color() != fg:
                        item.setForeground(fg)

            m.setUpdatesEnabled(True)      # 一次性重绘（见上面关重绘处）
            self._mon_sig = sig            # 只有整表填完才算「这一版画过了」

        self._refresh_limit_btn()

        aligning = sum(int(v.get("aligning") or 0) for k, v in self._snaps.items()
                       if self._in_watch(k))
        # 跑起来的账户（有策略绑在它上面）才有连接、才看得到持仓。剩下的账户
        # 无论有没有仓，这里都是**瞎的** —— 不能笼统说「一致」
        idle = [s.name for s in self._accounts
                if s.name not in self._snaps and self._in_watch(s.name)]
        idle_txt = ""
        if idle and (self.ctl.running or self._snaps):
            idle_txt = ("\n" + "、".join(idle)
                        + " 没有策略在跑，它们的持仓不在比对范围（先给该账户挂一条策略）。")
        # 监控范围收窄过就要**说出来**：不然用户看到「一致」会以为所有账户都对了，
        # 实际他只勾了一个（2026-11-23 加的「监控账户」）
        off = [k for k in self._snaps if not self._in_watch(k)]
        scope_txt = ""
        if self._watch:
            scope_txt = ("\n只监控：" + "、".join(self._watch)
                         + ("（另有 " + "、".join(off) + " 不在监控范围，它们的不一致"
                            "不会出现在上表，也不会被一键对齐动）" if off else ""))
        # 持仓没读到（或还没拉回来）时 `mismatch()` 必定为空。那不是一致，
        # 是还不知道 —— 用 `pos_synced` 判，别用 `pos_ready`：
        # `pos_ready` 只代表「账户接口挂上了」，它同时被用来判断账户在不在线。
        # 2026-11-23 融航就是这样报的「一致」：柜台一条持仓回调都没回来，
        # `_pos` 是空字典，而账户里实际有 6 个合约的仓。
        blind = [k for k, v in self._snaps.items() if not v.get("pos_synced", True)]
        if not self.ctl.running:
            self.lbl_mon.setText("未启动。策略跑起来之后这里才会比对。")
            self.lbl_mon.setStyleSheet(f"color: {C_MUTED}; font-size: 11px;")
        elif blind and not mis_rows:
            # 只有「一条不一致都列不出来、而且确实没读到」时才整条拦住。
            # 有别的账户算出了真正的不一致时，那些行比这句话有用得多 ——
            # 一个柜台不吐持仓，不该把另一个账户的问题一起盖掉
            self.lbl_mon.setText(
                "、".join(blind) + " 的账户持仓还没读回来，这会儿的比对结果不作数"
                "（不是「一致」，是还不知道）。等几秒；一直这样就去「账户透视和交易」页"
                "看持仓表有没有数，那页读到了这边才有得比。" + scope_txt
            )
            self.lbl_mon.setStyleSheet(f"color: {C_MUTED}; font-size: 11px;")
        elif aligning:
            self.lbl_mon.setText(
                f"对齐执行中：{aligning} 笔委托在途，等它们成交或撤掉。"
                "这期间策略不调仓，也不用再点。"
            )
            self.lbl_mon.setStyleSheet(f"color: {C_MUTED}; font-size: 11px;")
        elif not mis_rows:
            self.lbl_mon.setText("账户仓位与策略理论持仓一致。" + idle_txt + scope_txt)
            self.lbl_mon.setStyleSheet(f"color: {C_OK}; font-size: 11px;")
        else:
            n_managed = sum(1 for _k, r in mis_rows if r.get("managed"))
            n_orphan = len(mis_rows) - n_managed
            n_lock = sum(1 for _k, r in mis_rows if r.get("locked"))
            bits = []
            if n_managed:
                bits.append(f"{n_managed} 个合约与策略理论持仓不一致")
            if n_orphan:
                bits.append(f"{n_orphan} 个合约没有策略在管")
            if n_lock:
                bits.append(f"{n_lock} 个是锁仓（多空双开、净额 0，只按净额看是看不见的）")
            blind_txt = ""
            if blind:
                # 这几个账户根本没读到持仓，它们的不一致**一条都列不出来** ——
                # 不点名的话，用户会以为「列表里没有就是一致」
                blind_txt = ("\n" + "、".join(blind) + " 的持仓还没读回来，"
                             "它们的合约不在上面这份列表里，不是「一致」。")
            self.lbl_mon.setText(
                "，".join(bits) + "。「一键对齐」会把账户摆成和策略列表一致，\n"
                "未托管的仓位也会被平掉（会先列出来让你确认）。"
                + blind_txt + idle_txt + scope_txt
            )
            self.lbl_mon.setStyleSheet(f"color: {C_BAD}; font-size: 11px;")

    @staticmethod
    def _set_cell(t: QTableWidget, row: int, col: int, text: str, color: str) -> None:
        item = t.item(row, col)
        if item is None:
            item = QTableWidgetItem()
            if col in (5, 6, 7, 8, 9):
                item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            t.setItem(row, col, item)
        if item.text() != text:
            item.setText(text)
        item.setForeground(QColor(color))

    # ---------------------------------------------------------- 起停

    def _market_day(self) -> str:
        """**整个市场最新交易日** —— 页面这一轮按哪一天看当日盈亏。

        用户 2026-12-02：「显示整个市场的最新交易日的当日盈亏，比如夜盘的时候
        没有夜盘的品种，在夜盘时刻当日盈亏就显示为 0；或者 9:30 金融期货开盘
        之前，当期盈亏也都显示为 0，因为该品种还没有整个市场最新交易日的行情。」

        取的是**当前工作区这些策略的槽位**里最晚的 as-of 交易日（`asof_td`，
        老快照没有这个字段时退回 `day_td`），口径见
        `strategy_runner.market_day()`。只看工作区：别的分页正在跑的品种
        不该把这一页的「今天」拽到前面去。

        子槽位（`sid = 父sid#品种键`）的 `group` 指向父 sid，靠它认归属 ——
        多品种策略只要有一条腿走到了新的交易日，整页的「今天」就跟着走。
        """
        owned = {str(getattr(c, "sid", "") or "") for c in (self._items or [])}
        if not owned:
            return ""

        def mine(sid: str, one: dict) -> bool:
            root = str(one.get("group") or "") or str(sid)
            return root in owned or str(sid) in owned

        out = []
        for sid, one in (self._slot_view or {}).items():
            if isinstance(one, dict) and mine(sid, one):
                out.append(one)
        # 多账户那份单独存（`_slot_view` 只留最后一个账户的），也要一起看
        for sid, by in (self._slot_multi or {}).items():
            for one in (by or {}).values():
                if isinstance(one, dict) and mine(sid, one):
                    out.append(one)
        return market_day(out)

    def _slots_of(self, cfg) -> dict:
        """这条策略在各账户上的槽位（键 = 账户名）。

        多账户策略在每个账户上各有一个槽位（各算各的手数），所以「这条策略的
        目标仓」不是唯一的一个数。单账户时这里只有一个元素，行为和以前一样。
        """
        by = self._slot_multi.get(str(getattr(cfg, "sid", "") or "")) or {}
        if by:
            return by
        one = self._slot_view.get(str(getattr(cfg, "sid", "") or ""))
        return {"": one} if one else {}

    @uitrace.timed(name="_live_plan")
    def _live_plan(self, only_current: bool = False) -> tuple[dict, list]:
        """启用的成员 → `{账户: [配置]}`。默认**所有工作区**，`only_current=True`
        时只要当前分页（「启动工作区」按钮）。

        运行不按工作区分，按**账户**合并：一个账户一条天勤连接，跑该账户下所有
        工作区里启用的策略。两个工作区用同一个账户时不会开两条连接去抢同一个仓。

        同一条策略在两个工作区里都被分到同一个账户、本金却不一样时，一个槽位
        没法同时满足两个数 —— 取先遇到的那个，并回一句告警（不静默）。
        """
        plan: dict[str, list] = {}
        seen: dict[tuple[str, str], float] = {}
        warn: list[str] = []
        default = self.cb_acct.currentData() or ""
        # 截面策略也进计划：引擎里一台 `CrossLive` 一篮子算权重，各腿只负责自己
        # 的下单（见 `PortfolioRunner._cross_refresh`）。以前在这里剔掉是为了躲开
        # `enable()` 的硬拒绝，但那是「连了账户才拒绝」—— 白连一轮柜台，还会
        # 在登录失败的收尾里踩到 CTP 的 0xc0000005。真正该做的是让截面能跑。
        wss = ([self._ws] if only_current and self._ws is not None
               else self._wss)
        for w in wss:
            cfgs, _missing = WS.resolve(w, self._pool)
            for c in cfgs:
                m = w.find(str(getattr(c, "sid", "") or ""))
                if m is not None and not m.enabled:
                    continue
                if not getattr(c, "enabled", False):
                    continue
                p = float(getattr(c, "principal", 0) or 0)
                # 没绑账户、也没有默认账户 ⇒ 归到「未接账户」那一组。以前这里是
                # 空清单，策略直接被跳过：界面上「启用」打着勾却什么都没跑
                for acct in (c.account_list(default) or [NO_ACCOUNT_KEY]):
                    k = (acct, str(c.sid))
                    if k in seen:
                        if abs(seen[k] - p) > 1.0:
                            warn.append(
                                f"「{c.title()}」在账户 {acct} 上被多个工作区分了"
                                f"不同的本金（{seen[k] / 10000:g} 万 / {p / 10000:g} 万），"
                                "取先遇到的那个")
                        continue
                    seen[k] = p
                    plan.setdefault(acct, []).append(c)
        # 柜台账户（CTP / 融航）在这一页**能跑**：历史行情读本地天勤数据，
        # 实时行情和下单走柜台（`ttrade/broker_api.py`）。只有「柜台 + 股票策略」
        # 跑不了 —— 柜台没有 A 股可报。留在计划里等到启动那一刻才抛，同批的
        # 其他账户也跟着白启一轮，所以这里先剔掉并说清楚。
        for acct in list(plan):
            if acct == NO_ACCOUNT_KEY:
                continue          # 没接账户的那组不走柜台体检
            sp = self._spec(acct)
            if sp is not None and not auto_ok(sp):
                be = tqlive.BACKEND_LABELS.get(getattr(sp, "backend", ""), "")
                warn.append(
                    f"账户「{acct}」是{be}柜台，只做期货，"
                    f"已跳过它上面的 {len(plan[acct])} 条股票策略"
                    f"（{be}账户的期货策略可以在这页跑）")
                plan.pop(acct)
        return plan, warn

    def _check_plan(self, groups: dict, warn: list, empty_note: str) -> bool:
        """两种启动入口共用的体检。返回 False 就别往下走。"""
        for msg in warn:
            self._on_log(f"注意：{msg}")
        if not groups:
            # 两种「空」，得分开说，否则用户会去翻策略列表找不存在的问题：
            # ① 真的没有启用策略；② 启用着的都挂在跑不了的账户上（柜台 + 股票）
            if warn:
                self._on_failed(
                    "没有可以启动的账户：启用的策略都挂在只做期货的柜台账户上，"
                    "股票策略请把交易账户改成天勤账户")
            else:
                self._on_failed(empty_note)
            return False
        for name in list(groups):
            if not name:
                self._on_failed("有策略没有可用账户（既没绑账户，也没有默认账户）")
                return False
            if name != NO_ACCOUNT_KEY and self._spec(name) is None:
                self._on_failed(f"账户「{name}」已不存在，请重新绑定")
                return False
        return True

    @uitrace.timed(name="_start_all")
    def _start_all(self) -> dict | None:
        if not self._pool:
            self._on_failed("还没有策略，先在某个工作区里「从策略库添加」")
            return
        groups, warn = self._live_plan()
        if not self._check_plan(groups, warn, "所有工作区里都没有启用的策略"):
            return
        # 当天还没更新过宏观 / 基本面就顺手补一次（不挡启动）
        self._ensure_macro_fresh_hook()
        self._apply_plan(groups)
        return groups

    def _track_scheduled_start(self, groups):
        """按账户和父策略计数，实际运行状态只认本次启动后的新快照。"""
        from ttrade import eventlog
        plan = {key: {str(c.sid) for c in cfgs} for key, cfgs in groups.items()}
        self._scheduled_plan = plan
        self._scheduled_counts = {}
        total = sum(map(len, plan.values()))
        eventlog.emit("system", f"账户定时：已提交 {len(plan)} 组，共 {total} 条策略")

        def report(final=False):
            if self._scheduled_plan is not plan:
                return
            counts = self._scheduled_counts
            running = sum(counts.values())
            missing = len(plan) - len(counts)
            eventlog.emit("system", f"账户定时：快照确认运行 {running}/{total} 条策略，"
                          f"{missing} 组尚未返回快照")
            if final or running == total:
                self._scheduled_plan = None

        for delay in (10_000, 60_000, 300_000):
            QTimer.singleShot(delay, lambda last=delay == 300_000: report(last))

    @uitrace.timed(name="_start_workspace")
    def _start_workspace(self) -> None:
        """只启动当前工作区：**别的分页一概不动**（不停，也不启动）。

        和「启动全部」的区别只在计划范围（当前分页 vs 所有分页）。用户 2026-11-27
        报「启动全部要十几二十分钟」—— 114 条策略里往往只想先看当前这一个工作区，
        全量排队首屏要等很久。

        🔴 2026-11-29 用户纠正：**不许顺手停掉其他工作区**。原话「启动工作区的功能
        就是启动当前工作区 …… 不需要停止原来的或者别的工作区」。以前这里把不在本
        工作区的槽位 `enable(False)`，于是「先起 A、再起 B」会把 A 掐掉 —— 多开几个
        分页各跑一组（A 只跑股指、B 只跑化工）根本用不了。要停哪一页，用户自己点
        那一页的「停止工作区」。
        """
        if not self._pool:
            self._on_failed("还没有策略，先在某个工作区里「从策略库添加」")
            return
        if self._ws is None:
            self._on_failed("还没有工作区")
            return
        groups, warn = self._live_plan(only_current=True)
        title = self._ws.name or "未命名"
        if not self._check_plan(groups, warn, f"工作区「{title}」里没有启用的策略"):
            return

        # 同上：工作区启动也算「今天开工」，同样检查一次
        self._ensure_macro_fresh_hook()
        self._apply_plan(groups)
        n = sum(len(v) for v in groups.values())
        self._on_log(f"工作区「{title}」：启动本工作区的 {n} 条策略"
                     "（其他工作区照原样继续跑，不受影响）")

    def _stop_workspace(self) -> None:
        """只停当前工作区：其他工作区继续跑、账户连接也不动。

        和「停止全部」的分界：`ctl.stop()` 是停 worker（账户连接一起断），这里
        只按策略 sid 调 `enable(False)`（引擎撤在途单、保留理论仓与账本）。用户
        2026-11-27 要的「工作区级开关」—— 多开几个分页各跑一组时，切到某一页
        只想停这一页，不能把别页的策略也一起停掉。

        「关闭工作区」复用这一个（见 `_ws_close`）：关闭前要先把这一页停掉，
        两处不能各写一份停法。
        """
        self._stop_ws(self._ws)

    def _stop_ws(self, ws) -> None:
        """停掉**指定**工作区的策略（不传就什么都不做）。"""
        if ws is None:
            self._on_failed("还没有工作区")
            return
        title = ws.name or "未命名"
        # 该工作区成员的 sid（含已禁用的成员 —— 「停止工作区」就该把它们
        # 也停掉；`_live_plan` 只给启用的，不够用）
        cfgs, _missing = WS.resolve(ws, self._pool or [])
        owned = {str(c.sid) for c in cfgs}
        default = self.cb_acct.currentData() or ""
        stop: set[tuple[str, str]] = set()
        for c in cfgs:
            for acct in (c.account_list(default) or [NO_ACCOUNT_KEY]):
                stop.add((acct, str(c.sid)))
        # 快照补：已经拆腿的多品种 / 截面，子槽位用 `group`（父 sid）判断归属。
        # 按父 sid 调一次 enable 就会把所有腿一起停，不能逐腿发。
        for sid, by in list(self._slot_multi.items()):
            for acct, slot in list(by.items()):
                parent = str(slot.get("group") or "")
                root = parent or sid
                if root in owned:
                    stop.add((acct, root))

        stopped = 0
        for acct, sid in sorted(stop):
            if self.ctl.enable(acct, sid, False):
                stopped += 1
        if stopped:
            self._on_log(f"工作区「{title}」：已停止 {stopped} 条策略"
                         "（撤在途单、保留理论仓；其他分页与账户连接不受影响）")
        else:
            # 「关闭」是安全动作，但点了没反应会让人以为按钮坏了 —— 说清楚
            # 「本来就没在跑」，而不是打一行「已停止 0 条」
            self._on_log(f"工作区「{title}」：本来就没有在跑的策略"
                         "（配置和成员一个都没动）")
        self._refresh_conn_label()

    def _ensure_macro_fresh(self) -> None:
        """当天还没更新过宏观 / 基本面 ⇒ 顺手补一次（2026-12-11 用户要求）。

        用户原话：「如果当天还没有更新过宏观和基本面，则在点击启动全部或者启动
        工作区的时候更新下宏观和基本面；如果已经更新过一次了，则点击这两个地方，
        不再重复更新，这个用来保证宏观和基本面数据的实时更新。」

        🔴 **不阻塞启动**：策略该启还是立刻启。宏观/基本面更新那条链要跑十几秒
        （Tushare + 东财 + EDB），卡在这里等于「点启动半天没反应」，比数据旧更糟。
        所以这里只判一次、起一个后台线程，然后立刻返回。

        🔴 **两条判据分别看**：宏观和基本面是同一条链的两步，但可能只跑成功一步
        （比如宏观跑完 EDB 断网了）。某一条当天已更新、另一条没有时，仍然要补 ——
        只看宏观那条会让基本面永久停在旧数据上。

        🔴 已经在跑（`_macro_thread` 活着）就不重复起，否则连点两次启动会起两个
        线程同时写同一个 duckdb。
        """
        try:
            from ttrade import edb as EDB
            from ttrade import macro as MAC

            need_macro = not MAC.updated_today()
            need_edb = not EDB.updated_today()
        except Exception as exc:            # noqa: BLE001 - 判不出来就别拦启动
            self._on_log(f"检查宏观/基本面是否当天已更新失败（不影响启动）：{exc}")
            return
        if not (need_macro or need_edb):
            return                          # 今天都跑过了，不重复
        th = getattr(self, "_macro_thread", None)
        if th is not None and th.isRunning():
            self._on_log("宏观 / 基本面正在更新中，这次不重复发起")
            return
        what = "、".join(x for x, n in (("宏观", need_macro),
                                        ("基本面", need_edb)) if n)
        self._on_log(f"今天还没更新{what}，后台补一次（不挡启动）")
        # 🔴 本页**不自己起线程**：宏观/基本面那条链的 worker、取消、进度、
        # 失败弹窗全在 `DataPage` 里（`MacroWorker` / `_start_macro`）。
        # 在这边再造一套就是两份判据 —— 用户在数据管理页点了取消，这边还在跑。
        # 发个信号让主窗口转给 DataPage，同一条链、同一个状态机。
        self.macro_refresh_requested.emit(bool(need_edb))

    @uitrace.timed(name="_ensure_macro_fresh_hook")
    def _ensure_macro_fresh_hook(self) -> None:
        """给启动入口用的**一次性当日**闸门，防止同一天反复触发。

        真正的「今天跑过没有」由库里的 `macro_last_update` / `last_update` 回答；
        这里只挡「同一次程序会话里连点」的情况 —— 后台线程还没写库、或者写完
        又被用户点了第二次。按 `当日` 记一个内存标记就够，重启后自然重置。
        """
        today = __import__("datetime").date.today().isoformat()
        if getattr(self, "_macro_fresh_day", "") == today:
            return
        self._macro_fresh_day = today
        self._ensure_macro_fresh()

    @uitrace.timed(name="_apply_plan")
    def _apply_plan(self, groups: dict) -> None:
        # 允许在「已经单独启动过某一条」的情况下再点：把其余补齐，不逼用户先停止全部
        newly = 0
        for name, cfgs in groups.items():
            if self.ctl.is_running(name):
                for cfg in cfgs:
                    if str(cfg.sid) not in self._slot_view:
                        self.ctl.add_or_update(name, cfg)
                    self.ctl.enable(name, cfg.sid, True)
                continue
            # 没绑账户的那组传 None：runner 照常算信号，只是不报单
            spec = None if name == NO_ACCOUNT_KEY else self._spec(name)
            self.ctl.start(spec, cfgs, self._chase, self._monitor)
            newly += 1
        if newly:
            self._on_log(f"启动 {newly} 个账户的连接，共 "
                         f"{sum(len(v) for v in groups.values())} 条策略")
        else:
            self._on_log("连接本来就在跑，已把其余启用的策略补进来")
        self._refresh_conn_label()

    def _toggle_accounts(self) -> None:
        """登录 / 登出账户，**策略不停**。

        判据看引擎里现在有没有任何一个账户在线（不是看按钮文字，也不看磁盘上
        的什么开关）：有就全部登出，一个都没有就按各组记着的账户接回去。
        """
        keys = [k for k in self.ctl.keys() if k != NO_ACCOUNT_KEY]
        if not keys:
            self._on_failed("现在没有在跑的策略，先「启动全部」")
            return
        online = [k for k in keys
                  if (self._snaps.get(k) or {}).get("pos_ready")]
        if online:
            for k in online:
                self.ctl.detach(k)
            self._on_log(f"已登出 {len(online)} 个账户：策略继续运行，只算信号")
            return
        n = 0
        for k in keys:
            sp = self._spec(k)
            if sp is None:
                self._on_log(f"账户「{k}」已不存在，跳过")
                continue
            self.ctl.attach(k, sp)
            n += 1
        self._on_log(f"正在接入 {n} 个账户（登录成功后即开始按理论仓位下单）")

    def _stop_all(self) -> None:
        self._scheduled_plan = None
        if not self.ctl.running:
            return
        self.ctl.stop()
        # 这里不重画：线程还没真退，`ctl.running` 仍是 True，重画会走到
        # 「仓位一致」那个分支，看着像是刚对齐过。等 `_on_stopped` 再刷。
        self.btn_start.setEnabled(False)
        self.btn_start_ws.setEnabled(False)
        self.btn_stop_ws.setEnabled(False)
        self.btn_stop.setEnabled(False)
        self.lbl_conn.setText("正在停止…")
        self.lbl_conn.setStyleSheet(f"color: {C_MUTED}; font-size: 11px;")
        self.lbl_dot.setStyleSheet(f"color: {C_IDLE}; font-size: 15px;")
        self._on_log("正在停止…")

    def _on_stopped(self) -> None:
        self.btn_start.setEnabled(True)
        self.btn_start_ws.setEnabled(True)
        self.btn_stop_ws.setEnabled(False)
        self.btn_stop.setEnabled(False)
        self.lbl_dot.setStyleSheet(f"color: {C_IDLE}; font-size: 15px;")
        self.lbl_conn.setText("已停止")
        self.lbl_conn.setStyleSheet(f"color: {C_MUTED}; font-size: 11px;")
        # 顶栏右侧那行日志要一起收尾：`_stop_all` 写的「正在停止…」不覆盖的话，
        # 线程退干净了它也一直挂在那儿，看着像永远没停完。
        self._on_log("已停止")
        self._slot_view.clear()
        self._slot_multi.clear()
        self._snaps.clear()
        self._render()

    def _single_or_warn(self) -> object | None:
        """这几个动作一次只能作用在一条策略上。多选时先劝一句，别闷头改第一条。"""
        cfgs = self._selected_cfgs()
        if not cfgs:
            self._on_failed("先选中一条策略")
            return None
        if len(cfgs) > 1:
            self._on_failed(f"选中了 {len(cfgs)} 条。这个动作一次只作用于一条，先只选一条")
            return None
        return cfgs[0]

    @staticmethod
    def _want_on(slot: dict) -> bool:
        """「启动 / 停止」此刻该往哪个方向走 —— 看引擎里在不在跑。

        不能看存盘的 `cfg.enabled`：停止全部只断连接、不清这个开关，于是
        「开关是开的但什么都没跑」是最常见的一态，按 `not enabled` 取反第一下
        点出来就是「关」（提示「标记为停止，启动后生效」），要连点两下。
        """
        return not bool((slot or {}).get("running"))

    def _toggle_selected(self) -> None:
        cfg = self._single_or_warn()
        if cfg is None:
            return
        accts = self._accounts_of(cfg)
        if not accts:
            self._on_failed("这条策略没有可用账户（既没绑账户，也没有默认账户）")
            return
        # 柜台账户（CTP / 融航）能跑期货策略：实时行情和下单走柜台、历史行情读
        # 本地天勤数据。只有「柜台 + 股票」不行。这里先摘掉并说清原因，别让它把
        # 同一条策略上天勤账户那份也拖死
        bad = [a for a in accts
               if (self._spec(a) is not None and not auto_ok(self._spec(a)))]
        if bad:
            for a in bad:
                be = tqlive.BACKEND_LABELS.get(
                    getattr(self._spec(a), "backend", ""), "")
                self._on_log(f"注意：账户「{a}」是{be}柜台，只做期货，"
                             "已跳过这条股票策略")
            accts = [a for a in accts if a not in bad]
            if not accts:
                self._on_failed(
                    "这条策略只绑了 CTP / 融航账户，而柜台只做期货；"
                    "股票策略请把交易账户改成天勤账户")
                return
        slots = self._slots_of(cfg)
        # 🔴 判据是「引擎里真实在不在跑」，不是存盘的 `enabled` 开关。
        # 多账户时只要有一个账户在跑，这一下就是「停」——全部停下来才叫停
        live = [a for a in accts if (slots.get(a) or {}).get("running")]
        on = not live
        sid = str(cfg.sid)

        if on:
            cfg.enabled = True
            self._save_cfg(cfg)
            for key in accts:
                if not self.ctl.is_running(key):
                    # 这个账户的连接还没起来 —— **只把这一个策略拉起来**，不是「启动全部」
                    spec = self._spec(key)
                    if spec is None:
                        cfg.enabled = False
                        self._save_cfg(cfg)
                        self._on_failed(f"账户「{key}」已不存在，请重新绑定")
                        return
                    self.ctl.start(spec, [cfg], self._chase, self._monitor)
                    self._on_log(f"已单独启动「{cfg.title()}」（账户 {key}）")
                    self._warn_solo_start(key, cfg)
                    continue
                # 连接在跑，但引擎可能根本不认识这一条：从「策略研究」页勾「加入
                # 策略交易」、组合页「导入策略」、或 ChanAgent 送过来的策略，加进
                # 组合时只写了磁盘，没有推给正在跑的连接。这时 `enable()` 会一路走到
                # `PortfolioRunner.enable()` 的 `self._slots.get(sid) is None` 然后
                # **静默 return** —— 点了没反应，也不报错。
                #
                # 不能无条件 `add()`：它重建槽位，正在跑的那条会被抹掉 running 和挂单。
                if sid not in (self._slot_multi.get(sid) or {}):
                    self.ctl.add_or_update(key, cfg)
                if not self.ctl.enable(key, sid, True):
                    self._on_failed(f"账户「{key}」的连接没了，请再点一次")
                    return
                self._on_log(f"「{cfg.title()}」已启动（账户 {key}）")
        else:
            cfg.enabled = False
            self._save_cfg(cfg)
            for key in (live or accts):
                if not self.ctl.enable(key, sid, False):
                    self._on_failed(f"账户「{key}」没在运行，没有可停的策略")
                    return
                self._on_log(f"「{cfg.title()}」已停止（账户 {key}）"
                             + ("，这个账户上已经没有策略在跑，连接还留着"
                                if self._no_enabled_left(key) else ""))
        self._refresh_conn_label()
        self._fill_strategies()
        self._render()

    def _no_enabled_left(self, key: str) -> bool:
        """这个账户上还有没有别的已启用策略（跨所有工作区）。

        `_live_plan` 里已经只有启用的，所以直接看清单空不空 —— 刚停掉的那条
        此刻已经从池子里读成 `enabled=False` 了。
        """
        plan, _warn = self._live_plan()
        return not (plan.get(key) or [])

    def _warn_solo_start(self, key: str, cfg) -> None:
        """单独只启动一条时提醒一下：其它策略没进引擎，一键对齐会把它们的仓平掉。"""
        plan, _warn = self._live_plan()
        others = [c for c in plan.get(key, [])
                  if str(getattr(c, "sid", "")) != str(getattr(cfg, "sid", ""))]
        if not others:
            return
        self._on_log(
            f"注意：账户「{key}」上还有 {len(others)} 条已启用的策略没进引擎，"
            "它们的持仓会被「一键对齐」当成无主仓位。要全部跑起来点「启动全部」。")

    def _refresh_conn_label(self) -> None:
        """按真实连接状态重刷顶部状态灯 —— 单条启停之后也要跟着变。"""
        keys = self.ctl.keys()
        if not keys:
            self.lbl_dot.setStyleSheet(f"color: {C_IDLE}; font-size: 15px;")
            self.lbl_conn.setText("已停止")
            self.lbl_conn.setStyleSheet(f"color: {C_MUTED}; font-size: 11px;")
            self.btn_start.setEnabled(True)
            self.btn_start_ws.setEnabled(True)
            self.btn_stop_ws.setEnabled(False)
            self.btn_stop.setEnabled(False)
            return
        # 账户在线与否和策略在不在跑是两件事：策略跑了但账户全登出，是**正常**
        # 状态（收盘后、日终登出），状态灯不能因此变红
        online = [k for k in keys
                  if k != NO_ACCOUNT_KEY
                  and (self._snaps.get(k) or {}).get("pos_ready")]
        n = sum(1 for _a, cs in self._live_plan()[0].items() if _a in keys
                for c in cs)
        self.lbl_dot.setStyleSheet(f"color: {C_OK}; font-size: 15px;")
        acct = (f"{len(online)} 个账户已接入" if online
                else "未接账户（只算信号）")
        self.lbl_conn.setText(f"运行中 · {len(keys)} 组 / {n} 条策略 · {acct}")
        self.lbl_conn.setStyleSheet(f"color: {C_OK}; font-size: 11px;")
        # 只单独启动过一条时，「启动全部」还要能用 —— 它会把剩下的补齐
        self.btn_start.setEnabled(True)
        self.btn_start_ws.setEnabled(True)
        self.btn_stop_ws.setEnabled(True)
        self.btn_stop.setEnabled(True)

    # ---------------------------------------------------------- 增删改

    def _add_from_library(self) -> None:
        # 内置模板也算「库里的东西」：新用户的库是空的，只给「我的」等于
        # 让他在这一步无路可走
        lib = SStore.library_view()
        if not lib:
            self._on_failed("策略库是空的。到「策略研究」页点「存入策略库」")
            return
        dlg = LibraryDialog(lib, self)
        if dlg.exec() != QDialog.Accepted:
            return
        sid = dlg.sid()
        src = next((c for c in lib if c.sid == sid), None)
        if src is None:
            return
        item = SStore.add_to_portfolio(src)
        item.account = self.cb_acct.currentData() or ""
        SStore.update_portfolio(item)
        # 加进**当前工作区**，本金按工作区的等分给（总资金 ÷ 人数），不照抄
        # 模板里那份 —— 模板的本金是「单独跑这条策略时」的规模，和工作区无关
        total = self._ws.live_total(self._pool) if self._ws else 0.0
        n = len(self._ws.members) + 1 if self._ws else 1
        self._ws.add(item.sid, (total / n) if total > 0 else item.principal)
        self._save_ws()
        self.reload()
        # 连接在跑就让引擎先接上（默认不开仓，`enabled` 仍是 False）。不推的话
        # 状态列显示「未连接」，用户点「启动 / 停止」还得靠 `_toggle_selected`
        # 补挂一次 —— 能补上，但少一个来回总是好的。
        if self.ctl.running:
            for acct in self._accounts_of(item):
                self.ctl.add_or_update(acct, item)
        self._on_log(f"已加入工作区「{self._ws.name}」：{item.title()}")

    def _edit_selected(self) -> None:
        cfg = self._single_or_warn()
        if cfg is None:
            return
        dlg = EditDialog(cfg, [s.name for s in self._accounts], self,
                         universe=self._universe_of(cfg))
        if dlg.exec() != QDialog.Accepted:
            return
        old_acct = self._account_of(cfg)
        old_syms = list(cfg.symbols or [])
        dlg.apply_to(cfg)
        self._save_cfg(cfg)
        self._fill_strategies()
        self._render()          # 重建表格会把理论/实际重置成「—」，立刻补回来
        if self.ctl.running and self._account_of(cfg) != old_acct:
            self._on_failed("账户已改。运行中的连接不会自动迁移，请停止后重新启动")
        else:
            if self.ctl.running:
                # 手数 / 参数 / 品种改了都要让引擎立刻知道：`update` 会按新的
                # 品种清单重建槽位（多品种就是 N 个子槽位），不然要等重启
                self.ctl.update_cfg(self._account_of(cfg), cfg)
                if list(cfg.symbols or []) != old_syms:
                    self._on_log(f"{cfg.title()}：品种清单已改，引擎正在重建订阅")
            n = len(cfg.symbols or [])
            self._on_log(f"{cfg.title()}：{cfg.size_text()}"
                         + (f"｜{n} 个品种等权" if n >= 2 and cfg.family != "cross"
                            else ""))

    def accept(self, cfg) -> str:
        """从「ChanAgent」页送来的策略：加进组合，正在跑就直接挂上去。

        返回一句给人看的结果，调用方拿去显示。**不自动开新连接** —— 连接是用户
        在「启动全部」时明确点出来的，一个对话不该顺手把账户连上。
        """
        item = SStore.add_to_portfolio(cfg)
        item.account = self.cb_acct.currentData() or ""
        item.enabled = True
        SStore.update_portfolio(item)
        if self._ws is not None:
            total = self._ws.live_total(self._pool)
            n = len(self._ws.members) + 1
            self._ws.add(item.sid, (total / n) if total > 0 else item.principal)
            self._save_ws()
        self.reload()
        if not self.ctl.running:
            msg = f"已加入组合：{item.title()}。点「启动全部」开始交易"
        else:
            key = self._account_of(item)
            if self.ctl.add(key, item) and self.ctl.enable(key, item.sid, True):
                msg = f"已加入组合并启动：{item.title()}"
            else:
                msg = f"已加入组合，但账户「{key}」的连接不在运行，启动后才会交易"
        self._on_log(msg)
        return msg

    def _del_selected(self) -> None:
        cfg = self._single_or_warn()
        if cfg is None:
            return
        others = [w.name for w in self._wss
                  if w is not self._ws and str(cfg.sid) in w.sids()]
        msg = f"把「{cfg.title()}」从工作区「{self._ws.name}」里拿掉？\n策略库里的模板不受影响。"
        if others:
            msg += ("\n\n它还在这 %d 个工作区里：%s\n那些分页不受影响。"
                    % (len(others), "、".join(others)))
        else:
            msg += "\n没有别的分页用它，策略池里那份也一并清掉。"
        if QMessageBox.question(self, "删除策略", msg) != QMessageBox.Yes:
            return
        for acct in self._accounts_of(cfg):
            if self.ctl.running:
                self.ctl.remove(acct, cfg.sid)
        self._ws.drop(cfg.sid)
        if not others:
            SStore.remove_from_portfolio(cfg.sid)
        self._save_ws()
        self.reload()
        self._on_log(f"已从「{self._ws.name}」移除：{cfg.title()}")

    # ---------------------------------------------------------- 监控范围 / 刷新

    #: `strategy_store.ui_state` 里的键：要监控哪几个账户（空 = 全监控）
    WATCH_KEY = "monitor_accounts"

    @classmethod
    def _load_watch(cls) -> list[str]:
        """上次勾的监控账户。空列表 = 全监控（也是默认值）。"""
        try:
            v = SStore.ui_state(cls.WATCH_KEY, [])
        except Exception:  # noqa: BLE001 - 记不住偏好不该把界面弄崩
            return []
        if not isinstance(v, (list, tuple)):
            return []
        return [str(x) for x in v if str(x or "").strip()]

    @uitrace.timed(name="_refresh_limit_btn")
    def _refresh_limit_btn(self) -> None:
        """「日内额度」按钮的文字 / 颜色 / 提示。

        🔴 **永远显示**（2026-12-14 用户：「设置为总是显示，不是在启动策略之后
        才显示」）。以前没拿到快照就 `setVisible(False)` —— 刚开界面、还没挂
        策略时这枚按钮是消失的，用户根本发现不了这个功能。

        数据也不再只取运行中的快照：直接读计数文件里的**全部账户**
        （`daylimit.all_rows`），所以手动下过单、或者一笔都还没下的账户都在。
        """
        if not hasattr(self, "btn_limit"):
            return
        accs = [s.label() for s in getattr(self, "_accounts", [])]
        # 🔴 没变就不读（2026-12-14）：这个函数被 3 秒的 QTimer 叫着，而
        # `all_rows()` 每次都要 open+parse 一份 json —— 实测主线程 30~536ms
        # （`uitrace` 抓到 494ms，栈停在 `daylimit._read` 的 open）。
        # 判据用「文件戳 + 账户名单」：计数没动、账户表也没动，按钮上的字和颜色
        # 都不会变，读一遍纯属白给。
        try:
            _stamp = (daylimit.stamp(), tuple(accs))
        except Exception:                # noqa: BLE001
            _stamp = None
        if _stamp is not None and _stamp == getattr(self, "_limit_stamp", None) \
                and getattr(self, "_limit_rows", None):
            if not self.btn_limit.isVisible():
                self.btn_limit.setVisible(True)
            return
        try:
            rows = daylimit.all_rows(accs) if accs else list(self._limit_rows or [])
        except Exception:                # noqa: BLE001 - 读不到就用上一次的
            rows = list(self._limit_rows or [])
        self._limit_rows = rows
        self._limit_stamp = _stamp
        text, used = limit_rows_text(rows)
        # 全零的时候别写成「GFEX 报单 0/1000」：一句「日内额度」就够，
        # 有用量了才把「用得最满」的那条摆出来
        busy = any(int(r.get("orders") or 0) or int(r.get("cancels") or 0)
                   for r in rows)
        self.btn_limit.setText(text if (text and busy) else "日内额度")
        self.btn_limit.setStyleSheet(
            f"background: {C_BAD if (used and busy) else '#2563eb'}; "
            "color: #ffffff; font-size: 11px;")
        detail = "\n".join(
            f"{r.get('account', '')} · {r.get('exchange') or '未知'}："
            f"报单 {r.get('orders', 0)}/{r.get('order_limit', 0)}，"
            f"撤单 {r.get('cancels', 0)}/{r.get('cancel_limit', 0)}"
            for r in rows) or "今天还没有报单 / 撤单记录。"
        self.btn_limit.setToolTip(detail + "\n（点开看明细，也能改阈值）")
        self.btn_limit.setVisible(True)

    def _in_watch(self, key: str) -> bool:
        """这个账户在不在监控范围里。空名单 = 全监控。"""
        return (not self._watch) or (key in self._watch)

    def _watch_candidates(self) -> list[str]:
        """可勾选的账户：账户表里的 + 现在有连接的。按出现顺序去重。"""
        out: list[str] = []
        for name in ([s.name for s in self._accounts]
                     + list(self._snaps) + list(self.ctl.keys())):
            name = str(name or "")
            # 「（未接账户）」那一组只算信号，没有持仓可监控 —— 不进名单
            if not name or name == NO_ACCOUNT_KEY or name in out:
                continue
            out.append(name)
        return out

    def _refresh_monitor(self) -> None:
        """「刷新」：重读持仓 + 立刻重算比对。**不动任何仓位**。

        比对结果缓存 5 秒（`MISMATCH_GAP`）、持仓引用 2 秒才重挂一次
        （`POS_ANCHOR_SEC`）。成交之后想马上确认「齐没齐」，等这两个节拍太难受，
        所以给个按钮把两个都清零，再让引擎重读一遍账户。

        🔴 这条连接**根本没接上账户**时，`refresh()` 只是把空引用再挂一遍，
        什么东西都不会变 —— 用户点了刷新、界面还是「账户未登录」，看起来就是
        按钮坏了（2026-11-23：在交易页把融航登出再登录之后就是这样）。所以这里
        分两种：

          - 用户自己点「登录/登出账户」登出的 ⇒ 尊重，不去偷偷登回来；
          - 压根没接上（启动时接入失败、账户在交易页重新登录过）⇒ **这次真的
            按磁盘上的账户配置去接一次**，这才是用户点刷新想要的结果。
        """
        if not self.ctl.running:
            self._render()
            self._on_failed("还没启动，没有账户连接可以刷新")
            return
        keys = [k for k in self.ctl.keys() if self._in_watch(k)]
        if not keys:
            self._render()
            self._on_failed("监控范围里没有正在跑的账户（点「监控账户」改一下）")
            return
        n = 0
        relogin: list[str] = []
        for k in keys:
            snap = self._snaps.get(k) or {}
            if (k != NO_ACCOUNT_KEY and snap
                    and not snap.get("account_ready", True)
                    and not snap.get("user_detached", False)):
                sp = self._spec(k)
                if sp is not None and self.ctl.attach(k, sp):
                    relogin.append(k)
                    n += 1
                    continue
            if self.ctl.refresh(k):
                n += 1
        # 下一份快照（0.4 秒内）就重画，不用再等 `RENDER_GAP` 那 1 秒
        self._render_ts = 0.0
        if relogin:
            self._on_log("已刷新 " + str(n) + " 个账户；其中 "
                         + "、".join(relogin) + " 之前没有接上账户，正在重新登录"
                         "（登录成功后监控器才会有「账户实际」）")
        else:
            self._on_log(f"已刷新 {n} 个账户的持仓，重新算了一遍差额")

    def _pick_watch(self) -> None:
        """「监控账户」：勾要盯着哪几个。没勾的不进监控器、也不被一键对齐动。"""
        names = self._watch_candidates()
        if not names:
            self._on_failed("现在没有可监控的账户（先在「账户透视和交易」页加账户，"
                            "或者启动一次策略）")
            return
        cur = [n for n in names if self._in_watch(n)] or list(names)
        dlg = WatchDialog(names, cur, self)
        if dlg.exec() != QDialog.Accepted:
            return
        picked = dlg.picked()
        if not picked:
            # 一个都不勾等于「什么都监控不到」，那这个按钮就成了陷阱。退回全选
            self._on_failed("至少要勾一个账户；一个都不勾等于关掉监控器，已保持原样")
            return
        # 全选时存空列表：以后新加的账户自动进监控范围，不用再来勾一次
        self._watch = [] if set(picked) == set(names) else picked
        try:
            SStore.put_ui_state(self.WATCH_KEY, self._watch)
        except Exception:  # noqa: BLE001
            pass
        self._render_ts = 0.0
        self._render()
        self._on_log("监控账户：" + ("全部账户" if not self._watch else "、".join(self._watch)))

    # ---------------------------------------------------------- 对齐

    def _show_help(self) -> None:
        """「策略交易和组合功能说明」：原来摊在策略表格下面那十几行。

        2026-12-09 用户要求收进弹窗 —— 那段文字把表格挤掉半屏，而它一年看不了
        两次。用 `QTextBrowser` 而不是 `QLabel`：能滚、能选中复制，`setPlainText`
        保留原文（里面的 `**` 是字面强调，不做 markdown 解析，和原来一样）。
        """
        dlg = QDialog(self)
        dlg.setWindowTitle("策略交易和组合功能说明")
        dlg.resize(860, 560)
        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(12, 12, 12, 12)
        lay.setSpacing(8)
        view = QTextBrowser(dlg)
        view.setPlainText(HELP_TEXT)
        view.setOpenExternalLinks(False)
        lay.addWidget(view, 1)
        row = QHBoxLayout()
        row.addStretch(1)
        ok = QPushButton("关闭")
        ok.setObjectName("Primary")
        ok.clicked.connect(dlg.accept)
        row.addWidget(ok)
        lay.addLayout(row)
        dlg.exec()

    def _show_limits(self) -> None:
        """「日内额度」弹窗：每个账户 × 每个交易所的报单 / 撤单用量 + 阈值设置。

        🔴 数据**从计数文件读全量**，不只取运行中的快照（2026-12-14 中信评测
        报的 bug）：只手动下单、或刚登录还没挂策略的账户，以前在弹窗里根本
        没有行 —— 用户锁了账户下了单，却找不到「这个账户的额度」。
        """
        accs = [s.label() for s in getattr(self, "_accounts", [])]
        if not accs:                     # 账户表还没读出来：退回快照里的账户名
            accs = [str(r.get("account") or "") for r in (self._limit_rows or [])]
        rows = daylimit.all_rows(accs)
        note = ("额度按交易日清零：夜盘 20:00 起算下一个交易日。"
                "重启程序不清零 —— 交易所记的是账户当天真正发出去的笔数。\n"
                "「未知」行是合约认不出交易所（或升级前的老计数）落下的兜底桶，"
                "它不是某个交易所的额度；「—」行是今天还没报单的账户。\n"
                "手动下单和策略下单**都算**在同一份额度里。")
        LimitDialog(rows, note=note, parent=self).exec()

    def _pick_monitor(self) -> None:
        """「监控设置」：设置监控器多久重读一次账户（= 一键对齐算差额的频率）。

        改完**立刻生效**，不用重启策略：`ctl.set_monitor()` 会把新配置塞进每条
        正在跑的 runner，`PortfolioRunner.monitor` 的 setter 同时换掉节流用的
        `_acct_sec`（只存文件不换节奏的话，用户改完看不到任何变化）。
        """
        dlg = MonitorDialog(self._monitor, self)
        if dlg.exec() != QDialog.Accepted:
            return
        sec = dlg.refresh_sec()
        old = int(getattr(self._monitor, "refresh_sec", 5) or 5)
        self._monitor = SStore.MonitorConfig(refresh_sec=sec)
        try:
            SStore.save_monitor(self._monitor)
        except Exception as exc:  # noqa: BLE001
            self._on_failed(f"监控设置没存下来：{type(exc).__name__}: {exc}")
        self.ctl.set_monitor(self._monitor)
        self._monitor_hint()
        if sec == old:
            self._on_log(f"监控设置没变：账户仍每 {sec} 秒重读一次")
        else:
            self._on_log(f"监控设置已改成每 {sec} 秒重读一次账户（立刻生效，"
                         f"之前是 {old} 秒）")

    def _monitor_hint(self) -> None:
        """把周期写进监控器底下那行提示，省得用户忘了自己调过。"""
        lbl = getattr(self, "lbl_mon_sec", None)
        if lbl is None:
            return
        sec = int(getattr(self._monitor, "refresh_sec", 5) or 5)
        lbl.setText(f"账户每 {sec} 秒重读一次（「监控设置」可改；要立刻看准数点「刷新」）")

    def _align(self) -> None:
        """把账户仓位摆成和策略列表完全一致。**会平掉没有策略在管的仓位**。"""
        if not self.ctl.running:
            self._on_failed("还没启动，无法对齐")
            return
        if any(int(snap.get("aligning") or 0) for snap in self._snaps.values()):
            # 上一轮还在路上。仓位没变不等于没对齐 —— 单子还在排队 / 追价。
            # 这时候再发一轮就是「平了又开、开了又平」。
            # 这里**不按监控范围过滤**：监控范围只管「看哪些」，在途单是真的在
            # 发钱，任何一路还在追都得等它落地
            self._on_failed("上一轮对齐还在执行（等成交或撤单），稍后再点")
            return
        # 监控范围之外（或没录进来）的账户一概不动：它们的行根本没显示，
        # 动它们等于背着用户下单。名单见「监控账户」按钮
        watched = {k: v for k, v in self._snaps.items() if self._in_watch(k)}
        skipped_acct = [k for k in self._snaps if not self._in_watch(k)]
        # ① 账户没登录的，根本没法对齐：`api is None` 时 `align()` 只会空转；
        #    而且登出时 `_pos` 一并清掉了 —— 连「差多少」都算不出来。
        # ② 登录了但持仓还没同步的，等几秒再点（拿「账户是空的」算差额会把仓位
        #    重开一遍）。这两类必须分开说，否则登出账户会一直被提示「等几秒再点」。
        no_login = [k for k, v in watched.items()
                    if not v.get("account_ready", True)]
        # 判据用 `pos_synced`（持仓真从柜台读回来过）：`pos_ready` 只代表账户
        # 接口挂上了，而柜台可能一条持仓回调都没回 —— 那时 `_pos` 是空字典，
        # 拿它算差额就是「把整个理论仓位重新开一遍」。
        #
        # 只把**这一路账户**剔出去，不整轮打回：两个账户连着，一个的柜台不吐
        # 持仓，不该连累另一个明明能对齐的账户（那会变成「按钮永久失效」）。
        blind = [k for k, v in watched.items()
                 if v.get("account_ready", True) and not v.get("pos_synced", True)]
        ready, blocked = split_alignable(watched)
        for k in blind:
            # 持仓没读到 → 它那几行 mismatch 不能当真（半份快照算出来的差额
            # 会把仓位补错量），整个账户这一轮一笔都不动
            ready.pop(k, None)
            if not any(b.startswith(k) for b in blocked):
                blocked.append(f"{k}（持仓还没从柜台读回来，没法核对，一笔都不动）")
        # 没登录的账户即使没有 mismatch 行也要点名：登出后 `_pos` 被清掉，
        # `mismatch()` 恒为空 —— 不点名的话，这些账户的仓永远没人管，还看不出来
        for k in no_login:
            if not any(b.startswith(k) for b in blocked):
                blocked.append(f"{k}（未登录，无法核对持仓）")
        if not ready:
            if blocked:
                self._on_failed("没有可对齐的账户：先到「账户透视和交易」页登录 —— "
                                + "；".join(blocked))
            else:
                self._on_log("账户仓位与策略理论持仓已经一致，不用对齐")
            return
        rows = [r for rs in ready.values() for r in rs]
        managed = [r for r in rows if r.get("managed")]
        orphans = [r for r in rows if not r.get("managed")]

        # 平别人的仓是真金白银，不能点一下就干。把「动哪些、动多少」摆出来，
        # 用户点确认才发单
        lines = []
        if managed:
            lines.append(f"按策略理论持仓调整 {len(managed)} 个合约：")
            for r in managed[:20]:
                lines.append(f"　{r['symbol']}　{_pos_text(r['actual'], r)} → "
                             f"{r['target']}（{_delta_text(r)}）")
            if len(managed) > 20:
                # 剩下的**一样会被调整**，只是框里不逐条列了 —— 所以要把这句话
                # 写出来，不能让人以为「还有 N 个」是不动
                lines.append(f"　…… 还有 {len(managed) - 20} 个，同样按理论持仓调整")
        # 「理论有仓、实盘还没触发过」的那批单独说：这是**开仓**，不是调仓。
        # 不说清楚，用户会把「市价补 8 手空」当成「把手里那 8 手挪一挪」
        pend = [r for r in managed if r.get("theo_only")]
        if pend:
            lines.append("")
            lines.append(f"其中 {len(pend)} 个是**回测口径的仓、实盘这一轮从没进场过**"
                         "（K 线内策略要等盘中价格碰到触发价）：")
            for r in pend[:10]:
                lines.append(f"　{r['symbol']}　现在 {_pos_text(r['actual'], r)} → "
                             f"{r['target']}（按市价**新开**，不是调仓）")
            if len(pend) > 10:
                lines.append(f"　…… 还有 {len(pend) - 10} 个，同样按市价新开")
            lines.append("补上之后账本就按这个数接着走；建仓价是此刻的市价，"
                         "不是策略当初那个触发价 —— 这几笔的盈亏从今天算起。")
        if orphans:
            lines.append("")
            lines.append(f"平掉 {len(orphans)} 个没有策略在管的合约：")
            for r in orphans[:20]:
                lines.append(f"　{r['symbol']}　持有 {_pos_text(r['actual'], r)} "
                             f"→ 0（{_delta_text(r)}）")
            if len(orphans) > 20:
                lines.append(f"　…… 还有 {len(orphans) - 20} 个，同样平到 0")
            lines.append("")
            lines.append("这些仓位多半是策略停掉之后留下的，或者手工开的。"
                         "平掉之后无法撤销。")
        n_lock = sum(1 for r in rows if r.get("locked"))
        if n_lock:
            lines.append("")
            lines.append(f"其中 {n_lock} 个是锁仓（多空双开）：净额是 0，但两条腿都占着"
                         "保证金，会拆成「卖平多 + 买平空」两笔一起发。")
        if blocked:
            lines.append("")
            lines.append("这几个账户**核对不了**（没登录 / 持仓还没读回来），"
                         "它们的仓位一笔都不动：")
            for b in blocked:
                lines.append(f"　{b}")
            lines.append("没登录的先到「账户透视和交易」页把账户登上去；"
                         "持仓读不回来的先看那页的持仓表有没有数。")
        if skipped_acct:
            lines.append("")
            lines.append("这几个账户不在监控范围（「监控账户」里没勾），一笔都不动："
                         + "、".join(skipped_acct))
        lines.append("")
        lines.append("只动上面列出的这几个合约。点确认之后持仓又变了的合约会跳过，"
                     "不会拿新基数去算成开仓。")

        ans = QMessageBox.question(
            self, "一键对齐", "\n".join(lines) + "\n\n继续下发委托？",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if ans != QMessageBox.Yes:
            return

        n = 0
        for key, want_rows in ready.items():
            # 🔴 变量别叫 `rows` —— 外面那个 `rows` 是确认框的内容，同名会把它
            # 盖掉。真出过一次事故就是「执行的不是确认过的那批」。
            if not want_rows:
                continue
            # 把确认框里这几行原样传下去。`align()` 会在同样的合约上按当下持仓
            # 重算差额，但**只在这几个合约上**动作，而且持仓基数变了就跳过 ——
            # 框里没有的（比如刚冒出来的未托管仓）一律不碰。
            self.ctl.align(key, rows=want_rows)
            n += len(want_rows)
        extra = f"；{len(blocked)} 个账户没登录，已跳过" if blocked else ""
        self._on_log(f"已下发对齐委托，覆盖 {n} 个合约{extra}；剩下交给追单，成交前不用再点")

    # ---------------------------------------------------------- 追单设置

    def _load_chase_widgets(self) -> None:
        c = self._chase
        for w in (self.chk_chase, self.chk_market):
            w.blockSignals(True)
        for w in (self.sp_wait, self.sp_retry, self.sp_ticks):
            w.blockSignals(True)
        self.chk_chase.setChecked(c.enabled)
        self.chk_market.setChecked(c.use_market)
        self.sp_wait.setValue(max(1, _int(c.wait_sec) or 5))
        self.sp_retry.setValue(max(0, _int(c.retries)))
        self.sp_ticks.setValue(max(0, _int(c.ticks)))
        for w in (self.chk_chase, self.chk_market,
                  self.sp_wait, self.sp_retry, self.sp_ticks):
            w.blockSignals(False)

    def _save_chase(self, *_a) -> None:
        cfg = SStore.ChaseConfig(
            enabled=self.chk_chase.isChecked(),
            wait_sec=self.sp_wait.value(),
            retries=self.sp_retry.value(),
            ticks=self.sp_ticks.value(),
            use_market=self.chk_market.isChecked(),
        )
        self._chase = cfg
        SStore.save_chase(cfg)
        self.ctl.set_chase(cfg)
        self._chase_hint(cfg)

    def _chase_hint(self, cfg) -> None:
        """把设置翻成一句人话。数字好填，但「到底会怎么追」不好脑补。"""
        if not cfg.enabled:
            text = "已关闭：委托不撤不追"
        elif cfg.retries <= 0:
            text = f"等 {cfg.wait_sec} 秒不成交就撤单，不重报"
        else:
            tail = "，最后一次用市价" if cfg.use_market else ""
            text = (
                f"等 {cfg.wait_sec} 秒不成交就撤单重报，"
                f"最多 {cfg.retries} 次，每次让 {cfg.ticks} 跳{tail}"
            )
        self.lbl_chase.setText(text)

    # ---------------------------------------------------------- 消息

    def _on_log(self, msg: str) -> None:
        self.lbl_msg.setText(msg)
        self.lbl_msg.setStyleSheet(f"color: {C_MUTED}; font-size: 11px;")

    # ---------------------------------------------------------- 补数据
    def _supplement_data(self) -> None:
        """就地补一次行情，进度写在这一页的日志条上。"""
        if self._data_thread is not None:
            self._on_log("补数据还在跑，等它跑完")
            return
        if QMessageBox.question(
                self, "补数据",
                "补期货主力日线 + 展期 / 期权衍生数据（近一年）。\n"
                "只补本地缺的部分，可能要几十秒到几分钟。继续？",
        ) != QMessageBox.Yes:
            return
        self.btn_data.setEnabled(False)
        self._on_log("开始补数据…")
        thread = QThread(self)
        worker = DataWorker("1y")
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.log.connect(self._on_log)
        worker.done.connect(self._on_data_done)
        self._data_thread, self._data_worker = thread, worker
        thread.start()

    def _on_data_done(self, ok: bool, msg: str) -> None:
        self._on_log(("✓ " if ok else "✗ ") + msg)
        thread, worker = self._data_thread, self._data_worker
        self._data_thread, self._data_worker = None, None
        if thread is not None:
            thread.quit()
            thread.wait(3000)
        self.btn_data.setEnabled(True)
        if ok:
            # 主窗口要把 DataStore 缓存丢掉 —— 否则这一页还在画补之前那份
            self.data_updated.emit()

    def _train_selected(self) -> None:
        """离线训练选中的机器学习策略，把模型存成 .pkl。

        实盘启动时会自动加载这些产物 —— 走「只预测」快路径，每根 bar 几秒，
        不再重训。没有产物也能跑，只是慢到追不上 bar 周期。
        """
        if self._train_thread is not None:
            self._on_log("训练还在跑，等它跑完")
            return
        cfgs = self._selected_cfgs()
        if not cfgs:
            self._on_log("先在下面选中一条策略")
            return
        cfg = cfgs[0]
        is_ml = (cfg.factor_mode or "") == "ml" and (
            (cfg.family or "") in ("factor", "cross"))
        if not is_ml:
            self._on_log("只有机器学习策略需要训练模型（当前这条不是）")
            return

        # 品种清单：多品种策略训全部，单品种策略就训它自己。
        # 截面 ML 不用这份清单（TrainWorker 自己按 cfg.symbols 读整篮子），
        # 但确认框仍要显示品种数。
        is_cross = (cfg.family or "") == "cross"
        syms = []
        if is_cross:
            for k in (cfg.symbols or []):
                sym, ex = _split_key(k, cfg.market)
                syms.append((sym, ex))
        elif len(cfg.multi_symbols or []) >= 2:
            for k in cfg.multi_symbols:
                sym, ex = _split_key(k, cfg.market)
                syms.append((sym, ex))
        else:
            syms.append((cfg.symbol, cfg.exchange))

        n = len(syms)
        est = n * 40
        how = ("整篮子一起训一个相对强弱模型，训完存一份 .pkl"
               if is_cross else
               f"每个品种大约 30~40 秒，全部大概 {est // 60} 分 {est % 60} 秒")
        if QMessageBox.question(
                self, "训练模型",
                f"训练「{cfg.name or cfg.sid}」的机器学习模型。\n\n"
                f"品种 {n} 个，{len(cfg.factor_keys or [])} 个因子。\n"
                f"{how}。\n"
                f"训完存成 .pkl，实盘启动时直接用（只预测，不重训）。\n\n继续？",
        ) != QMessageBox.Yes:
            return

        self.btn_train.setEnabled(False)
        self._on_log(f"开始训练 {n} 个品种…")
        thread = QThread(self)
        worker = TrainWorker(cfg, syms)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.log.connect(self._on_log)
        worker.done.connect(self._on_train_done)
        self._train_thread, self._train_worker = thread, worker
        thread.start()

    def _on_train_done(self, ok: bool, msg: str) -> None:
        self._on_log(("✓ " if ok else "✗ ") + msg)
        thread, worker = self._train_thread, self._train_worker
        self._train_thread, self._train_worker = None, None
        if thread is not None:
            thread.quit()
            thread.wait(3000)
        self.btn_train.setEnabled(True)

    def _on_failed(self, msg: str) -> None:
        if getattr(self, "_scheduled_plan", None):
            from ttrade import eventlog
            eventlog.emit("error", f"账户定时：策略运行异常，{msg}")
        self.lbl_msg.setText(msg)
        self.lbl_msg.setStyleSheet(f"color: {C_BAD}; font-size: 11px;")

    # ---------------------------------------------------------- 生命周期

    def shutdown(self) -> None:
        """窗口关闭时调，等线程真的退出再返回，避免解释器退出时崩在 TqApi 上。"""
        self.ctl.stop(wait=True)
        if self._data_thread is not None:
            # 补数据是 HTTP + 写 CSV，杀掉线程会留半截文件。让它在后台跑完
            # 不现实（用户已经关窗了），所以只等一小会儿，超时就放弃 ——
            # 下次补的时候增量会把它接上
            self._data_thread.quit()
            self._data_thread.wait(3000)
        if self._train_thread is not None:
            # 训练同理：杀掉会留半截 .pkl。不过训练产物是**先写临时文件再改名**
            # 的，半截的那个不会顶掉好的那份
            self._train_thread.quit()
            self._train_thread.wait(3000)
        if self._view_thread is not None:
            # 回放是纯计算，杀掉不留垃圾。但线程还活着时窗口析构，Qt 会报
            # "QThread: Destroyed while thread is still running" 然后进程崩在
            # 退出码上 —— 和 v2.6.3 那次自检翻车同一个坑
            self._view_thread.quit()
            self._view_thread.wait(3000)
        if getattr(self, "_ms_thread", None) is not None:
            # 量占用同样是纯计算，同一条理由
            self._ms_thread.quit()
            self._ms_thread.wait(3000)
