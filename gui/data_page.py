"""数据管理页：两条补齐通道，各管各的周期。

- **Tushare**：日线。美股是 20 年后复权，期货是主力连续 + 复权因子；期货还能
  顺带补真实合约（期限结构）和期权（隐含波动率）。
- **天勤 TqSdk**：日线 / 1 小时 / 5 分钟。只对国内期货有意义 —— 美股没有这条
  通道，所以当前市场是美股时整块禁用。可以顺带下真实合约，并用它们构建展期
  因子要的期限结构（`data_tq/curve/`）。

两条路都是「先看本地缺哪段、只补缺口」，重复点是安全的；区别只在于数据源、
限速和耗时。

## 市场由本页自己选

以前这一页跟着「策略研究」页的市场走。补数据其实是独立动作 —— 常见的是
「研究页看着期货，顺手把美股日线补一下」，跟着走反而碍事。现在页顶有单选，
点过之后主窗口再切市场也不会把它改回去（`_user_picked`）。

## 周期不再兼作数据源开关

老版本里「日线」等于 Tushare、「分钟」等于天勤，所以周期下拉能顺带切源。
天勤也能下日线之后，一个「日线」对应两个源，再让周期去猜就会把用户想下的
那份悄悄换掉 —— 所以周期只对天勤那一路生效，源由下拉明确选。
"""

from __future__ import annotations

import json
import os
import re
import sys
from datetime import date, datetime, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from PySide6.QtCore import QEvent, QObject, Qt, QThread, QTime, QTimer, Signal
from PySide6.QtGui import QKeySequence
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QSizePolicy,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QTimeEdit,
    QVBoxLayout,
    QWidget,
)

from ttrade import barclock, smartsheet, tqdata, updater

SRC_TUSHARE = "tushare"
SRC_TQ = "tq"

TQ_PERIODS = [("1d", "日线"), ("1h", "1 小时"), ("5m", "5 分钟")]

# 天勤**要补哪几个周期**（用户 2026-11-17 定死的口径）：
#   · 期权只要日线 —— IV 是日频估值，分钟 IV 既稀疏又没有预测力，而且 5m 的
#     期权只有中金所 IO/MO/HO，跟着界面选 5m 跑一轮，别的品种一条都补不到；
#   · **其余全部三个周期**：主连、真实合约都按 1d + 1h + 5m 补。
#     少 1d ⇒ 交易日历（`tqstore.calendar()` 从 1d 表推）跟着停，洞检测和策略端
#     的缺口闸一起失灵；少 5m/1h ⇒ 策略跑的周期没人续，库安静地停在某一天，
#     展期族（分钟级唯一不衰减的因子家族）整列「无数据」。
# 顺序固定 1d 打头：它先把日历刷新掉，后面补分钟线时对账才是按新日历算的。
TQ_SOURCE_PERIODS = ["1d", "1h", "5m"]
TQ_OPT_PERIODS = ["1d"]


def due_slot(times: list[str], now: str, last: str, today: str) -> str | None:
    """这条日程此刻该跑哪个时刻 —— 返回 token（`YYYY-MM-DD@HH:mm`），不用跑就 None。

    `times` 是时刻清单（`"HH:mm"`），一条日程可以有多个（宏观 + 基本面那条是
    08:45 与 20:45）。挑**已经到点的最晚那个**：程序 21:00 才打开时两个都过了，
    只该跑一轮、记在 20:45 名下，不该连跑两遍。

    `last` 是上次跑过的 token。`last == today` 是**老格式**（只有日期，分不出
    哪一场），当作今天所有时刻都跑过 —— 升级当天不重复补。

    抽成纯函数是因为这条判据错了很难看出来：少跑一场只是数据旧半天，没有任何
    报错。自检里逐条钉住（见 `_auto_two_slots`）。
    """
    def _m(v: str) -> int:
        h, mm = [int(x) for x in str(v).split(":")[:2]]
        return h * 60 + mm

    try:
        cur = _m(now)
    except (ValueError, AttributeError):
        return None
    slot = None
    for t in times:
        try:
            if cur >= _m(t):
                slot = str(t)
        except (ValueError, AttributeError):
            continue
    if slot is None:
        return None
    token = f"{today}@{slot}"
    if last in (token, today):
        return None
    return token

# 天勤的回溯区间。用**天数**而不是年数：用户要的是「近 1 天 / 近 1 周」，年表达
# 不了。20 年那档等于「全部」—— 天勤日线能给到二十几年，5m 只有十年出头，
# 取不到的更早部分不报错，只是历史更短。
TQ_RANGES = [
    (1, "近 1 天"),
    (7, "近 1 周"),
    (30, "近 1 个月"),
    (92, "近 3 个月"),
    (183, "近半年"),
    (7300, "近 20 年"),
]


# ------------------------------------------------------------------ 线程


class UpdateWorker(QObject):
    """在后台线程里跑 Tushare 更新，避免界面假死。

    下载是纯网络 IO，几十个标的顺序请求，放在主线程会让窗口完全卡住
    （连「取消」都点不动）。这里用 QThread + 信号把进度送回主线程。
    """

    progress = Signal(int, int, str)   # done, total, message
    done = Signal(object)              # UpdateResult
    failed = Signal(str)

    def __init__(self, market: str, data_dir: str, range_key: str,
                 source: str = "auto", min_interval: float = 60.0,
                 aux_contracts: bool = False, aux_options: bool = False,
                 wait_today: float = 0.0):
        super().__init__()
        self.market = market
        self.data_dir = data_dir
        self.range_key = range_key
        self.source = source
        self.min_interval = min_interval
        self.aux_contracts = aux_contracts
        self.aux_options = aux_options
        # 盘后补数要「补到最新日」：Tushare 当日日线比收盘晚半小时到一个半小时
        # 才发布，只跑一次就永远停在 T-1（见 `updater.WAIT_TODAY_SEC`）。
        # 手动和定时**都传预算**（`_start_tushare` / `_start_auto_next`）：统一
        # 判据下，用户点了「开始补充」也要看到库尾到最新交易日，而不是停在昨天。
        self.wait_today = float(wait_today or 0.0)
        self._cancel = False

    def cancel(self) -> None:
        self._cancel = True

    def run(self) -> None:
        cb = lambda d, t, m: self.progress.emit(d, t, m)  # noqa: E731
        try:
            if self.market == "us":
                if self.wait_today > 0:
                    res = updater.update_us_wait_latest(
                        self.data_dir, self.range_key,
                        wait_sec=self.wait_today, progress=cb,
                        cancel=lambda: self._cancel,
                        source=self.source, min_interval=self.min_interval,
                    )
                else:
                    res = updater.update_us(
                        self.data_dir, self.range_key, progress=cb,
                        cancel=lambda: self._cancel,
                        source=self.source, min_interval=self.min_interval,
                    )
            else:
                if self.wait_today > 0:
                    res = updater.update_futures_wait_today(
                        self.data_dir, self.range_key,
                        wait_sec=self.wait_today, progress=cb,
                        cancel=lambda: self._cancel,
                    )
                else:
                    res = updater.update_futures(
                        self.data_dir, self.range_key, progress=cb,
                        cancel=lambda: self._cancel,
                    )
                if self.aux_contracts or self.aux_options:
                    # 衍生数据放在主力连续之后跑：即使它失败，主行情也已经落盘了
                    try:
                        res.aux = updater.update_aux(
                            range_key=self.range_key,
                            want_contracts=self.aux_contracts,
                            want_options=self.aux_options,
                            progress=cb,
                            cancel=lambda: self._cancel,
                        )
                    except Exception as exc:  # noqa: BLE001
                        res.aux = None
                        res.aux_error = str(exc)[:200]
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(f"{type(exc).__name__}: {exc}")
            return
        self.done.emit(res)


class MacroWorker(QObject):
    """后台线程里跑 `ttrade.macro.update()`。

    单独一个 worker 而不是塞进 `TqWorker`：宏观走 Tushare + 东方财富，
    **和天勤账户毫无关系**。塞进 TqWorker 会有两个副作用 —— 免费账户被
    `free_mode` 分支带着走一遍、A 股市场下整张卡被藏起来就再也点不到。
    三个市场（美股 / 期货 / A 股）的宏观完全一样，做成页面级的独立入口。

    打包后的 exe 里没有 .py 文件，`python download_macro.py` 那条命令行走不通，
    这里是成品里唯一的更新入口。
    """

    progress = Signal(int, int, str)
    done = Signal(dict)
    failed = Signal(str)

    def __init__(self, full: bool = False, only: list[str] | None = None) -> None:
        super().__init__()
        self.full = full
        self.only = only
        self._cancel = False

    def cancel(self) -> None:
        self._cancel = True

    def run(self) -> None:
        try:
            from ttrade import macro as MAC

            self.progress.emit(0, 0, "宏观因子：读取本地库…")
            st = MAC.update(
                codes=self.only,
                incremental=not self.full,
                progress=lambda a, b, m: self.progress.emit(a, b, m),
                cancel=lambda: self._cancel,
            )
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(f"{type(exc).__name__}: {exc}")
            return
        self.done.emit(st)


class EdbWorker(QObject):
    """后台线程里跑 `ttrade.edb.update()`：天勤 EDB 的 243 个基本面指标。

    为什么单开一个 worker，而不是挂在别的更新上：

    - **不能挂 `UpdateWorker`**（日线 / 衍生那条，走 Tushare）：EDB 是天勤独有的
      「非价量数据」接口，必须有天勤会话，两个数据源、两个账号、失败原因也不一样。
    - **不能挂 `TqWorker`**（天勤补齐）：那个 worker 会顺带把 K 线下一遍，
      5m 真实合约能跑两小时。只想补基本面的定时任务不该被它拖着。

    免费账户没有这个功能位，`update()` 会返回 `denied` 并立刻停手 —— 这时按
    「跳过」处理，不当失败：行情照常，只是没有基本面，定时任务也不该天天报红。
    """

    progress = Signal(int, int, str)
    done = Signal(str)
    failed = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self._cancel = False

    def cancel(self) -> None:
        self._cancel = True

    def run(self) -> None:
        from ttrade import edb as EDB
        from ttrade import tqfetch as TQ

        try:
            self.progress.emit(0, 0, "连接天勤（基本面 EDB）…")
            sess = TQ.Session()
            try:
                api = sess.get()
                st = EDB.update(
                    api,
                    progress=lambda a, b, m: self.progress.emit(a, b, m),
                    cancel=lambda: self._cancel,
                )
            finally:
                sess.close()
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(f"{type(exc).__name__}: {exc}")
            return

        if st.get("denied"):
            self.done.emit(f"基本面（EDB）跳过：{st['denied']}")
            return
        ids = int(st.get("ids") or 0)
        rows = int(st.get("rows") or 0)
        head = "已取消" if self._cancel else "完成"
        if not rows:
            # 增量口径下日常大量时候就是这一句：库里已经是最新
            self.done.emit(f"基本面（EDB）{head}：{ids} 个指标已是最新，没有新日期")
            return
        self.done.emit(
            f"基本面（EDB）{head}：{ids} 个指标 / {int(st.get('batches') or 0)} 批，"
            f"本次写入 {rows:,} 行（{st.get('start')} → {st.get('end')}）"
        )


class TqWorker(QObject):
    """在后台线程里跑天勤补行情。

    一次会话补全部品种：每个品种单独 `TqApi()` 等于登录 78 次，光是握手就要
    十几分钟。断线不在这里重试 —— 增量是按库里的最后时间算的，用户再点一次
    就是断点续传，比在这里猜重试策略可靠。

    四件事按顺序做：**主力切换表 → 主连 → 真实合约 → 期限结构**（展期因子要用的
    那份）。切换表排第一，因为主连写库时就要拿它算复权因子 —— 表要是停在旧口径，
    写进去的 `adj_factor` 就是错的，得再刷一遍历史才修得回来。后两步可以关掉：
    真实合约十年 5m 是 8.4 GB，只想跑主连的人没必要下。
    """

    progress = Signal(int, int, str)
    done = Signal(str)
    failed = Signal(str)

    def __init__(self, period: str, days: int,
                 pairs: list[tuple[str, str]] | None = None,
                 contracts: bool = True,
                 edb: bool = False,
                 options: bool = False,
                 force_switch: bool = False,
                 periods: list[str] | None = None,
                 contract_days: int = 0) -> None:
        super().__init__()
        # 老的「单周期」参数，只为不破坏既有调用（自检里 `TqWorker("1d", 1)`）。
        # 真正决定补什么的是下面的 `periods`，别再拿它当「这一轮的周期」用 ——
        # 期权固定日线，主连和真实合约固定三个周期。
        self.period = period
        # **主连/真实合约要补哪些周期**。默认就一个（=参数给的），界面那条现在
        # 一律传 `TQ_SOURCE_PERIODS`（1d + 1h + 5m）：策略跑的周期未必是界面上
        # 选着的那个 —— 只续 1h 的话 5m 库会安静地停在某一天，而每天日志都在报
        # 「+N 行」（11-17 的 IF 就是这样）。15m/30m 由 5m 合并、2h/4h 由 1h 合并；
        # 日线除了自己有用，还是**交易日历**的来源（`tqstore.calendar()`）。
        self.periods = [p for p in (periods or [period]) if p] or [period]
        self.days = int(days or 7300)
        # 真实合约单独的回溯天数：0 = 跟 `days`（手动那条「近 1 周 / 近 1 年」
        # 对主连和合约是同一个区间）。定时那条传 30 —— 主连只要 1 天（库尾往前
        # 3 天足够接上），但新挂牌合约得往前多拿一点，不然它一辈子只有一根。
        self.contract_days = int(contract_days or 0)
        self.pairs = pairs
        self.contracts = contracts
        self.edb = edb
        self.options = options
        # 切换表**每轮都真刷**（`force_switch=True`，手动和定时同一套）。留着「今天
        # 算过就跳过」是按品种记日期的：上午手动补过一次，下午那条定时就整轮不问，
        # 而换月可能发生在盘中（JD 11-17 就是 09:00 之后才暴露）—— 那一根 −10%
        # 的假跳空要等到第二天才修。代价很小：`update_switch` 只给表里没有的换月
        # 取价，日常几秒。
        self.force_switch = force_switch
        self._cancel = False

    def cancel(self) -> None:
        self._cancel = True

    def range_start(self) -> "date":
        """界面上的「回溯区间」→ 起点日期。

        **期权、真实合约、主连共用这一个区间** —— 用户看到「近 1 天」，那这一轮
        就该只碰最近一天的数据，而不是「主连 1 天、期权 20 年」。

        起点不早于天勤数据的最早年份（`OPT.DEFAULT_START`，2016-01-01）：
        「近 20 年」算出来是 2006 年，直接用会把 `_chain_start` 的「到期前 400
        天」口径整体往前挪，白白多下几段取不到的空区间。
        """
        from ttrade import optfetch as OPT

        raw = date.today() - timedelta(days=int(self.days or 7300))
        return max(OPT.DEFAULT_START, raw)

    def run(self) -> None:
        try:
            from ttrade import tqcurve
            from ttrade import tqfetch as TQ
            from ttrade import tqstore as S

            pairs = self.pairs or list(S.switch_symbols())
            if not pairs:
                self.failed.emit("本地还没有品种池，先用 Tushare 补一遍日线")
                return

            self.progress.emit(0, 0, "连接天勤…")
            sess = TQ.Session()
            try:
                api = sess.get()
                # 免费账户没有 `tq_dl`（历史数据下载）功能位，建 DataDownloader 会
                # 直接抛「您的账户不支持下载历史数据功能」。这跟请求的时间区间无关 ——
                # 只补一天也一样被拦，很容易被误判成「回溯设得太长」。
                free_mode = not TQ.can_download(api)
                if free_mode:
                    # 免费账户只有 `get_kline_serial`，单次上限 RECENT_BARS 根。
                    # 这句话必须写清「深度被账户等级限住」，否则用户看到后面的
                    # 「真实合约 0 个」会以为程序还在走专业版接口。
                    # 深度按库里实测（5m 64 根/日、1h 6.6 根/日）折算。
                    self.progress.emit(
                        0, 0,
                        "账户等级：免费版（无 tq_dl）→ 改用 get_kline_serial，"
                        "单次上限 %d 根（日线全量 / 1h 约 6 年 / 5m 约 7 个月）"
                        % TQ.RECENT_BARS)
                else:
                    self.progress.emit(0, 0, "账户等级：专业版（可下完整历史）")

                # 基本面先跑：只要几秒，而且和 K 线完全独立。放在后面的话，
                # 用户中途取消（或者 5m 真实合约跑两小时）就白等了
                n_edb = 0
                if self.edb:
                    self.progress.emit(0, 0, "更新基本面（EDB）…")
                    try:
                        from ttrade import edb as EDB
                        st_edb = EDB.update(
                            api,
                            progress=lambda a, b, m: self.progress.emit(a, b, m),
                            cancel=lambda: self._cancel,
                        )
                        n_edb = st_edb["rows"]
                        if st_edb.get("denied"):
                            # 免费账户：EDB 是付费的「非价量数据」接口，一批都下不来。
                            # 说清楚原因，别让人以为是自己网络或库坏了
                            self.progress.emit(0, 0, st_edb["denied"])
                    except Exception as exc:  # noqa: BLE001
                        # 基本面失败不该拖累行情 —— 两件事的数据源都不一样
                        self.progress.emit(0, 0,
                                           f"基本面（EDB）失败：{str(exc)[:60]}，继续补行情")
                if self._cancel:
                    self.done.emit("已取消（基本面已更新，行情未补）")
                    return

                # 期权放在行情之前：它自己会反复重建会话，混在补行情中间做
                # 会把主连那轮的连接状态搅乱
                n_opt = 0
                opt_note = ""
                if self.options:
                    self.progress.emit(0, 0, "更新期权（隐含波动率）…")
                    try:
                        from ttrade import optfetch as OPT
                        # **免费账户不再跳过期权**。没有 `tq_dl` 就走逐合约
                        # `get_kline_serial`（`OPT.update` 自己判断走哪条路）：
                        # 已摘牌合约照样有数据，1d 一个合约一次请求就覆盖它的
                        # 整个挂牌期。代价是串行 —— 实测 0.45 秒/合约。
                        #
                        # 起点跟**界面上的回溯区间**走（不再是写死的「全部历史」）：
                        # 选「近 1 天」就只补最近一天，整条链在窗口之前的老链
                        # （库里七成）会被直接筛掉，不再白跑两千多条
                        #
                        # 🔴 周期**固定日线**，不跟界面那个下拉（用户 11-17 定的
                        # 口径：期权只补日线，其余都是 1d + 1h + 5m）。IV 是日频
                        # 估值，分钟 IV 既稀疏又没用；而 5m 只有中金所 IO/MO/HO，
                        # 跟着界面选 5m 跑一轮，别的品种一条都补不到还看不出来。
                        if free_mode:
                            hint = "全量约 27 小时"
                            if self.days <= 92:
                                hint = "只补窗口内的链，通常几分钟"
                            self.progress.emit(
                                0, 0,
                                f"期权：免费账户 → 逐合约 get_kline_serial，"
                                f"{hint}；可随时取消，再点一次续传")
                        o = OPT.update(
                            sess, periods=tuple(TQ_OPT_PERIODS),
                            start=self.range_start(),
                            progress=lambda a, b, m: self.progress.emit(a, b, m),
                            cancel=lambda: self._cancel,
                        ).get("1d", {})
                        n_opt = int(o.get("rows") or 0)
                        if free_mode:
                            opt_note = ("　【期权】免费账户：逐合约取最近 %d 根"
                                        % TQ.RECENT_BARS)
                            if o.get("too_old"):
                                opt_note += f"，窗口外老链跳过 {o['too_old']} 条"
                            if o.get("skipped"):
                                opt_note += f"，已是最新跳过 {o['skipped']} 条链"
                    except Exception as exc:      # noqa: BLE001
                        self.progress.emit(0, 0,
                                           f"期权更新失败：{str(exc)[:60]}，继续补行情")

                # 🔴 期权那一步传的是 `sess`，它内部可能 `sess.reset()` 重建会话
                # （长任务断连保护）。上面的局部 `api` 仍指向已经 close 掉的旧
                # 对象，后面继续用就会抛 `RuntimeError: Event loop is closed`。
                # 每个可能重建会话的阶段之后都重新取一次，取不到就自然报错。
                api = sess.get()

                self.progress.emit(0, 0, "从天勤更新主力切换表…")
                # **每次都真的去天勤取一遍**（`update_switch`），不是「表空的才补」
                # —— JD 2026-11-17 从 jd2612 换到 jd2701 就是这么漏掉的：表里停在
                # 10-12，`adj_factor` 不认这次换月，前复权图上当天 09:00 一根 −10%。
                #
                # 贵的只有取换月价那一步，而它只算**表里没有的**记录，日常几秒；
                # 所以手动这条不用给开关，全量刷一遍也不心疼。
                n_switch = 0
                switch_note = ""
                try:
                    st_sw = TQ.update_switch(
                        api, pairs, force=self.force_switch,
                        on_row=lambda key, n: self.progress.emit(
                            0, 0, f"切换表 {key}：新增 {n} 次换月"),
                    )
                    n_switch = int(st_sw["added"])
                    switch_note = (
                        f"，切换表新增 {n_switch} 次换月（{st_sw['touched']} 个品种）"
                        if n_switch else "，切换表无新换月"
                    )
                    if st_sw["empty"]:
                        switch_note += f"，{len(st_sw['empty'])} 个品种天勤无主力映射"
                    if st_sw["failed"]:
                        switch_note += (f"，{len(st_sw['failed'])} 个品种取不到换月价"
                                        "（复权会在那里断一截）")
                except Exception as exc:      # noqa: BLE001
                    # 切换表拿不到不该拦住补行情：库里那张（哪怕是旧的）照样能算
                    # 复权因子，补完这一轮再点一次就自愈
                    switch_note = (f"，切换表更新失败（{type(exc).__name__}: "
                                   f"{str(exc)[:40]}），本轮按旧表算复权")
                    self.progress.emit(0, 0, "切换表更新失败，继续补行情")
                if self._cancel:
                    self.done.emit("已取消（切换表已更新，行情未补）")
                    return

                done = 0
                total = len(pairs) * len(self.periods)
                got: dict[str, int] = {}

                def on_row(key: str, rows: int, first, label: str = "") -> None:
                    nonlocal done
                    done += 1
                    tail = f"+{rows} 行（{first:%Y-%m-%d} 起）" if rows else "无新数据"
                    self.progress.emit(done, total, f"{label} {done}/{total}　{key}　{tail}")

                # 主连按 `periods` 逐个补。**不止界面选的那个周期**：定时任务要是
                # 只续「界面上选着的 1h」，策略跑的 5m 就永远没人补 —— 库会安静地
                # 停在某一天，而每天日志都在报「+N 行」
                for per in self.periods:
                    if self._cancel:
                        break
                    lab = dict(TQ_PERIODS).get(per, per)

                    def on_note(text: str, lab: str = lab) -> None:
                        self.progress.emit(0, 0, f"{lab}：{text}")

                    # 上一轮 / 期权可能重建过会话，重新取活着的 api
                    api = sess.get()
                    g = TQ.write_main_many(
                        api, pairs, per, 0,
                        on_row=lambda k, r, f, lab=lab: on_row(k, r, f, lab),
                        cancel=lambda: self._cancel, days=self.days,
                        # 对账：补完拿日线日历比一遍。行数只说明「写了多少」，
                        # 说明不了「全了没有」—— 11-17 那次 IF 的 5m 停在 11-10，
                        # 每天日志都显示「+14 行」，看着像正常增量
                        on_note=on_note,
                    )
                    for k, v in (g or {}).items():
                        got[f"{per}:{k}"] = int(v or 0)

                # ---- 真实合约 + 期限结构
                n_contracts = 0
                bad: list[str] = []
                if self.contracts and not self._cancel:
                    # 真实合约也是**三个周期全补**（用户 11-17 定的口径：期权只要
                    # 日线，其余都是 1d + 1h + 5m）。只下日线的话 `contract_bars`
                    # 里只剩 1d，而展期族是分钟级唯一不衰减的因子家族 ——
                    # 5m/1h 的 `roll_*` 会整列「无数据」，且不报任何错。
                    for per in self.periods:
                        if self._cancel:
                            break
                        lab = dict(TQ_PERIODS).get(per, per)
                        dead = 0        # 「连着几个品种没下到」按周期重新数
                        for i, (sym, ex) in enumerate(pairs, 1):
                            if self._cancel:
                                break
                            self.progress.emit(
                                i, len(pairs),
                                f"真实合约 {lab} {i}/{len(pairs)}　{sym}_{ex}…")
                            try:
                                # 上一个周期可能触发过断线重建，重新取活着的 api
                                api = sess.get()
                                r = TQ.write_contracts(api, sym, ex, per, 0,
                                                       days=self.contract_days or self.days,
                                                       cancel=lambda: self._cancel)
                            except Exception as exc:  # noqa: BLE001
                                # 一个品种的合约失败不该把整轮打断 —— 主连已经落库了
                                bad.append(f"{sym}_{ex}@{per}：{type(exc).__name__}")
                                self.progress.emit(
                                    i, len(pairs),
                                    f"真实合约 {lab} {sym}_{ex} 失败：{str(exc)[:60]}")
                                continue
                            if r.get("cancelled"):
                                break     # 用户点了取消，后面的品种一个都别再起
                            # **不抛异常不等于全下到了**：卡死保护会把没下完的合约记成
                            # 「等待超时」放进 failed，然后正常返回；「查合约失败」更是
                            # 直接 early return。这里必须看返回值，否则用户看到「真实
                            # 合约 78 个品种」以为齐了，展期因子却是断的（CLI 那边一直
                            # 是看 failed 的）。
                            if r.get("status") in ("ok", "无数据"):
                                n_contracts += 1
                            else:
                                note = str(r.get("status") or "")[:40]
                                bad.append(f"{sym}_{ex}@{per}：{note}")
                                self.progress.emit(
                                    i, len(pairs),
                                    f"真实合约 {lab} {sym}_{ex} 未下全：{note}")
                            # 连着几个品种一行都没下到，多半是连接已经死了：重建会话再
                            # 继续。不重建的话剩下每个品种都要白等一轮看门狗（3 分钟）。
                            # 免费账户例外：本来就常常「无新数据」，重建会话只会白花
                            # 十几秒的握手，78 个品种能白重建二十多次。
                            if r.get("rows") or free_mode:
                                dead = 0
                            else:
                                dead += 1
                                if dead >= 3:
                                    self.progress.emit(
                                        i, len(pairs),
                                        f"真实合约 {lab}：连接似乎已断，重建会话…")
                                    sess.reset()
                                    api = sess.get()
                                    dead = 0
            finally:
                sess.close()

            moved, touched = TQ.refresh_all(pairs)

            n_curve = 0
            if self.contracts:
                self.progress.emit(0, 0, "构建期限结构（展期因子）…")
                # 期限结构一个品种只有一个文件（日频），`build_all` 自己会优先
                # 挑 1d，别再按周期循环把它覆盖成低精度的版本
                built = tqcurve.build_all(pairs, period="1d")
                n_curve = sum(1 for v in built.values() if v)

            rows = sum(int(v or 0) for v in got.values())
            head = "已取消" if self._cancel else "完成"
            extra = ""
            if self.contracts:
                # 计数是「品种 × 周期」：三个周期各算一次，写「个品种」会让人
                # 以为是 3 倍的品种数
                extra = (f"；真实合约 {n_contracts} 个品种周期，"
                         f"期限结构 {n_curve} 个品种")
                if bad:
                    shown = "、".join(bad[:4]) + ("…" if len(bad) > 4 else "")
                    extra += f"；{len(bad)} 处有合约没下全（{shown}），再点一次会续传"
            note = ""
            if free_mode:
                note = (f"　【免费账户】单次只能取 {TQ.RECENT_BARS} 根 K 线：日线是完整的，"
                        "1h 约 6 年、5m 只拿得到每个合约最后约 7 个月。")
                if any(p in ("5m", "15m", "30m") for p in self.periods):
                    note += " 展期因子在早期合约上会退回日线口径。"
            if self.edb and n_edb:
                note += f"　【基本面】本次写入 {n_edb:,} 行（data_tq/edb.duckdb）"
            elif self.edb:
                note += "　【基本面】EDB 已是最新（没有新日期）"
            if self.options and n_opt:
                note += f"　【期权】本次写入 {n_opt:,} 行（data_tq/option.duckdb）"
            elif self.options:
                note += "　【期权】本次没有新数据（已下完的合约会跳过）"
            note += opt_note
            # `period_label` 这个变量**从来没被定义过**（`self.period` 现在固定
            # "1d"，也不再是「这一轮的唯一周期」）。以前每次补完天勤都会在这里
            # 抛 NameError，被外层 except 接住 ⇒ 明明补成功了，界面弹的却是
            # 「NameError: name 'period_label' is not defined」。
            span_lab = " + ".join(dict(TQ_PERIODS).get(p, p) for p in self.periods)
            self.done.emit(
                f"天勤 {span_lab} {head}：{len(pairs)} 个品种，本次写入 {rows:,} 行{extra}"
                f"{switch_note}；校正换月日 {moved} 处，刷新复权 {touched} 个品种周期"
                + note
            )
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(f"{type(exc).__name__}: {exc}")


# ------------------------------------------------------------------ 页面


class StockWorker(QObject):
    """A 股股票库（Tushare）：列表 → 日线 + 复权 → 基本面 → 资金流 → 概念。

    逻辑在 `ttrade/stockdl.py`，这里只做线程包装。**不能**用 subprocess 调
    `download_stock_ts.py`：打包后的 exe 里没有 .py 文件，那条路只在源码环境
    下能跑，装到用户机器上就是一个静默失败。
    """

    progress = Signal(int, int, str)
    done = Signal(object)          # {键: 结果}
    failed = Signal(str)

    def __init__(self, parts: list[str], start: str | None = None,
                 end: str | None = None) -> None:
        super().__init__()
        self.parts = parts
        self.start = start
        self.end = end
        self._cancel = False

    def cancel(self) -> None:
        self._cancel = True

    def run(self) -> None:
        try:
            from ttrade import stockdl as DL

            res = DL.run(
                self.parts, start=self.start, end=self.end,
                progress=lambda d, t, m: self.progress.emit(d, t, m),
                cancel=lambda: self._cancel,
            )
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(f"{type(exc).__name__}: {exc}")
            return
        self.done.emit(res)


class StockTqWorker(QObject):
    """A 股分钟线（天勤）。要专业版才有历史下载权限。

    免费账户走 `get_kline_serial` 逐只拉，5000 多只 × 8000 根，一条 5m 跑下来
    是小时级 —— 所以默认不跑，界面上是个显式的勾选框。
    """

    progress = Signal(int, int, str)
    done = Signal(str)
    failed = Signal(str)

    def __init__(self, periods: list[str], start=None, end=None) -> None:
        super().__init__()
        self.periods = periods
        self.start = start
        self.end = end
        self._cancel = False

    def cancel(self) -> None:
        self._cancel = True

    def run(self) -> None:
        try:
            from ttrade import stockfetch as SF
            from ttrade import tqfetch as TQ

            sess = TQ.Session()
            try:
                api = sess.get()
                total = len(self.periods)
                for i, period in enumerate(self.periods):
                    if self._cancel:
                        self.done.emit("已取消")
                        return
                    self.progress.emit(i, total, f"天勤 {period}：枚举股票…")
                    st = SF.run(
                        api, period=period,
                        start=self.start, end=self.end,
                        cancel=lambda: self._cancel,
                        progress=lambda a, b, m, _i=i, _p=period: self.progress.emit(
                            _i, total, f"天勤 {_p}　{a}/{b}"),
                    )
                    errs = st.get("errors") or []
                    self.progress.emit(
                        i + 1, total,
                        f"天勤 {period} 完成：{st.get('done', 0)} 只"
                        + (f"，错误 {len(errs)} 条" if errs else ""))
            finally:
                sess.close()
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(f"{type(exc).__name__}: {exc}")
            return
        self.done.emit("天勤分钟线已更新")


class _CredDialog(QDialog):
    """填凭据的小弹窗：Tushare 一个 token，天勤是用户名 + 密码。

    共用一个类而不是写两个：字段数由 `fields` 决定，布局只有一份，改样式时
    不会只改到一半。
    """

    def __init__(self, title: str, fields: list[tuple], hint: str = "",
                 parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumWidth(460)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 12)
        lay.setSpacing(10)

        if hint:
            lb = QLabel(hint)
            lb.setObjectName("Hint")
            lb.setWordWrap(True)
            lay.addWidget(lb)

        form = QFormLayout()
        form.setSpacing(8)
        self._edits: dict[str, QLineEdit] = {}
        for key, label, placeholder, secret in fields:
            ed = QLineEdit()
            ed.setPlaceholderText(placeholder)
            if secret:
                # 密码框：能改不能看。token 也用密码框 —— 旁边会提示「已配置」
                ed.setEchoMode(QLineEdit.Password)
            form.addRow(label, ed)
            self._edits[key] = ed
        lay.addLayout(form)

        row = QHBoxLayout()
        row.addStretch(1)
        btn_cancel = QPushButton("取消")
        btn_cancel.clicked.connect(self.reject)
        btn_ok = QPushButton("保存")
        btn_ok.setObjectName("Primary")
        btn_ok.setDefault(True)
        btn_ok.clicked.connect(self.accept)
        row.addWidget(btn_cancel)
        row.addWidget(btn_ok)
        lay.addLayout(row)

    def set_values(self, values: dict) -> None:
        for key, val in (values or {}).items():
            ed = self._edits.get(key)
            if ed is not None:
                ed.setText(str(val or ""))

    def values(self) -> dict[str, str]:
        return {k: e.text().strip() for k, e in self._edits.items()}


class _SmartSheetDialog(QDialog):
    """「企业微信智能表格设置」弹框（2026-12-15 用户要求）。

    原来启用 / 账户 / 间隔 / 立即推送 / 打开配置 全铺在数据页一条横条上。
    加多账户后一条横条放不下（每个账户都要一个启用勾选框），所以整条设置收进
    这个弹框，数据页只留标题 + 设置按钮 + 状态行。

    弹框里的改动**立即生效并落盘**（和原横条一致，没有「确定/取消」的歧义）：
    勾选/取消账户、改间隔、开关启用都马上写 `smartsheet.json` 并作用于定时器。
    """

    def __init__(self, page, parent=None) -> None:
        super().__init__(parent or page)
        self._page = page
        self.setWindowTitle("企业微信智能表格设置")
        self.setMinimumWidth(480)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 12)
        lay.setSpacing(10)

        hint = QLabel(
            "把实盘持仓 / 逐笔成交 / 当日盈亏推到企业微信智能表格。"
            "数据来自<b>交易页已经连着的那条会话</b>，不另开登录。\n"
            "只在 09:00–15:15 与 21:00–02:30 自动推；手动「立即推送」照推，"
            "但时段外数值按 0。"
        )
        hint.setObjectName("Hint")
        hint.setWordWrap(True)
        lay.addWidget(hint)

        cfg = page._sheet_cfg

        self.chk_enabled = QCheckBox("启用自动推送")
        self.chk_enabled.setChecked(bool(cfg.get("enabled")))
        self.chk_enabled.setToolTip(
            "把实盘持仓 / 逐笔成交 / 当日盈亏推到企业微信智能表格。\n"
            "只在 09:00–15:15 与 21:00–02:30 推（其余时段跳过）：非交易时段反复\n"
            "读账户会把 SimNow 的登录挤掉 —— 同一投资者只让先来的会话查持仓。\n"
            "账户没登录 / 权益还没回来时也不推，两条一起当保险。\n"
            "手动点「立即推送」在时段外照推，但数值按 0。")
        self.chk_enabled.toggled.connect(page._set_sheet_enabled)
        lay.addWidget(self.chk_enabled)

        row_iv = QHBoxLayout()
        row_iv.setSpacing(8)
        row_iv.addWidget(QLabel("间隔"))
        self.sp_interval = QSpinBox()
        self.sp_interval.setRange(10, 600)
        self.sp_interval.setSuffix(" 秒")
        self.sp_interval.setValue(int(cfg.get("interval") or 60))
        self.sp_interval.setToolTip("自动推送的间隔（秒），10–600")
        self.sp_interval.valueChanged.connect(page._set_sheet_interval)
        row_iv.addWidget(self.sp_interval)
        row_iv.addStretch(1)
        lay.addLayout(row_iv)

        lbl_acct = QLabel("推送账户（勾选的账户每轮各推一次）")
        lbl_acct.setObjectName("CardTitle")
        lay.addWidget(lbl_acct)

        names = page._sheet_account_names()
        chosen = set(smartsheet.enabled_accounts(cfg))
        self._acct_boxes: dict[str, QCheckBox] = {}
        if not names:
            none_lb = QLabel("还没有配置交易账户：先到交易页的账户表里添加账户，"
                             "再回来勾选要推送的账户。")
            none_lb.setObjectName("Hint")
            none_lb.setWordWrap(True)
            lay.addWidget(none_lb)
        else:
            box = QFrame()
            box.setObjectName("Card")
            bl = QVBoxLayout(box)
            bl.setContentsMargins(10, 6, 10, 6)
            bl.setSpacing(5)
            for name in names:
                cb = QCheckBox(name)
                cb.setChecked(name in chosen)
                tip = f"勾上后每轮把「{name}」的持仓 / 成交 / 盈亏推到智能表格"
                # 这个账户实际推到哪三张表（4 个账户各有自己一段配置；
                # Simnow091435 恢复为原先的截面对冲 HL-cross 三张表）
                _ent = smartsheet.account_entry(cfg, name) or {}
                _what = str(_ent.get("_comment") or "").strip()
                tip += ("\n表格：" + _what) if _what else (
                    "\n表格：顶层默认（HL-cross 截面对冲）")
                cb.setToolTip(tip)
                cb.toggled.connect(
                    lambda on, n=name: page._set_sheet_account(n, on))
                bl.addWidget(cb)
                self._acct_boxes[name] = cb
            lay.addWidget(box)

        self.lbl_status = QLabel(page.lbl_sheet.text())
        self.lbl_status.setObjectName("AppSub")
        self.lbl_status.setWordWrap(True)
        lay.addWidget(self.lbl_status)

        btns = QHBoxLayout()
        btns.setSpacing(8)
        self.btn_push = QPushButton("立即推送")
        self.btn_push.setToolTip("立即推一次（勾选的账户各推一次），不改配置")
        self.btn_push.clicked.connect(lambda: page._sheet_push(manual=True))
        btns.addWidget(self.btn_push)
        self.btn_open = QPushButton("打开配置")
        self.btn_open.setToolTip("用系统默认程序打开 smartsheet.json")
        self.btn_open.clicked.connect(page._on_sheet_open)
        btns.addWidget(self.btn_open)
        btns.addStretch(1)
        btn_close = QPushButton("关闭")
        btn_close.clicked.connect(self.accept)
        btns.addWidget(btn_close)
        lay.addLayout(btns)


class ManualSeriesDialog(QDialog):
    """手工 / 剪贴板录入一条 EDB 序列。

    给「**没有数据接口**、只能靠文件或手工维护」的指标用：LPR 1 年/5 年（中国
    货币网那个接口已下线）、没买接口的第三方库存、公司内部口径的产量/开工率。
    这类数据没有合法来源自动抓，硬造一条「猜的曲线」比空着更坏，所以只在用户
    亲手给数的时候写。

    写进 `category="manual"` —— **不塞进 inv_ml / inventory 这些类别**。理由和
    钢联那条一样：`_fund()` 按类别挑序列（观测数最多的那条），手工序列混进去
    会跟真接口数据抢位置，而且哪天接口恢复了两套数字会互相覆盖。

    录入方式给三种，因为实际用法就是这三种：
      · 一行一行填（临时补一个数）；
      · 从 Excel 复制两列「日期 / 值」直接 Ctrl+V（**最常用**，几十行一次贴完）；
      · 先点「已有序列」把名字带出来，再往后追加（月度数据每月加一行）。
    """

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("手工录入序列")
        self.setMinimumWidth(560)
        self.setMinimumHeight(520)
        #: 保存成功后填：`{"edb_id": int, "name": str, "rows": int, "merged": bool}`
        self.info: dict = {}

        from ttrade import edb as EDB

        self._edb = EDB
        # 一次性把**全部类别**的清单读进来：后面每次改名都在内存里比，不再开库。
        # 弹窗期间别人不会写库（同一个进程），所以不用考虑失效。
        #
        # 🔴 原来只读 `manual` 一类，结果「已有序列」里除了「（新建）」什么都
        # 选不到 —— 用户 2026-12-14 报的就是这个：钢联那 9 条在 `inv_ml` /
        # `inv_ml_sub` 里，自然看不见。而手工补数最常见的场景**恰恰是**「钢联
        # 接口没买全，先手工补几天」，选不到就只能重打一遍名字，一不小心还
        # 录成一条平行的新序列。
        try:
            self._existing = EDB.list_series()
        except Exception:                    # noqa: BLE001 - 读不到就当空的
            self._existing = None
        #: 从下拉里点中的那条（dict）。`None` = 新建。
        #: 保存时按它决定**写回哪个类别**：钢联的序列要留在钢联类别里，
        #: 写进 manual 等于凭空多一条同名的平行序列。
        self._sel: dict | None = None

        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 12)
        lay.setSpacing(10)

        hint = QLabel(
            "给没有数据接口的指标用（LPR、第三方库存、内部产量…）。"
            "新序列写进 <b>手工录入</b> 类别；从「已有序列」里挑一条则是<b>原地补数</b>，"
            "留在它原来的类别（钢联归钢联，天勤归天勤）。\n"
            "可以从 Excel 复制「日期 + 值」两列，在本表里直接 Ctrl+V。"
        )
        hint.setObjectName("Hint")
        hint.setWordWrap(True)
        lay.addWidget(hint)

        # ---- 已有序列：选一条就把它整份带出来（名字/品种/单位/频率/类别） ----
        row_exist = QHBoxLayout()
        row_exist.setSpacing(8)
        row_exist.addWidget(QLabel("已有序列"))
        self.cmb_exist = QComboBox()
        self.cmb_exist.setMinimumWidth(300)
        # 252 条全列出来：下拉一拉就铺满整屏，限制最多显示 18 行（可滚）
        self.cmb_exist.setMaxVisibleItems(18)
        self.cmb_exist.addItem("（新建序列）", None)
        if self._existing is not None and len(self._existing):
            # 排序：手工录入 → 钢联主口径 → 钢联分项 → 其余按类别。
            # 按类别字母序的话，列表头 95 行全是「交割量」（那是最没人手工补的
            # 一类），要补的那条得往下翻半天。
            prio = {"manual": 0, "inv_ml": 1, "inv_ml_sub": 2}
            ordered = self._existing.assign(
                _p=self._existing["category"].astype(str).map(
                    lambda c: prio.get(c, 9))
            ).sort_values(["_p", "category", "edb_id"], kind="stable")
            for _, r in ordered.iterrows():
                eid = int(r["edb_id"])
                cat = str(r["category"] or "")
                cat_cn = self._edb.CATEGORY_LABEL.get(cat, cat)
                tag = f"[{cat_cn}] {r['name']}"
                if str(r["variety"] or ""):
                    tag += f" · {r['variety']}"
                n_rows = int(r["rows"] or 0)
                tag += f" · {n_rows} 行" if n_rows else " · 无数据"
                self.cmb_exist.addItem(tag, eid)
        self.cmb_exist.setToolTip(
            "所有类别的序列都在这里（手工录入 / 钢联库存 / 天勤 EDB 的现货价·仓单·"
            "库存·利润…）。\n"
            "选中一条 = 往它里面补数：类别、单位、频率都沿用原来的，同一天的旧值"
            "会被覆盖。\n"
            "想另起一条，选「（新建序列）」自己填名字。")
        self.cmb_exist.currentIndexChanged.connect(self._on_pick_existing)
        row_exist.addWidget(self.cmb_exist, 1)
        lay.addLayout(row_exist)

        # ---- 元信息 ----
        form = QFormLayout()
        form.setSpacing(8)
        self.ed_name = QLineEdit()
        self.ed_name.setPlaceholderText("例：LPR 1 年（中国货币网已下线，手工维护）")
        self.ed_name.textChanged.connect(self._sync_existing_tip)
        form.addRow("数据名称", self.ed_name)

        self.cmb_variety = QComboBox()
        self.cmb_variety.setEditable(True)      # 品种可以自己写（宏观类没品种）
        self.cmb_variety.addItem("")
        try:
            for v in EDB.varieties():
                self.cmb_variety.addItem(v)
        except Exception:                    # noqa: BLE001
            pass
        self.cmb_variety.setToolTip(
            "留空 = 宏观/跨品种序列。填品种代码（cu、rb、IF…）后，"
            "该品种的因子面板才会把它当成这个品种的基本面。")
        self.cmb_variety.currentTextChanged.connect(self._sync_existing_tip)
        form.addRow("品种", self.cmb_variety)

        row_unit = QHBoxLayout()
        row_unit.setSpacing(8)
        self.ed_unit = QLineEdit()
        self.ed_unit.setPlaceholderText("例：万吨 / 元 / %")
        row_unit.addWidget(self.ed_unit, 1)
        row_unit.addWidget(QLabel("频率"))
        self.cmb_freq = QComboBox()
        self.cmb_freq.setEditable(True)
        for x in ("日", "周", "月", "季", "年", "不定期"):
            self.cmb_freq.addItem(x)
        self.cmb_freq.setCurrentText("月")
        row_unit.addWidget(self.cmb_freq)
        form.addRow("单位", row_unit)
        lay.addLayout(form)

        self.lbl_merge = QLabel("")
        self.lbl_merge.setObjectName("Hint")
        self.lbl_merge.setWordWrap(True)
        lay.addWidget(self.lbl_merge)

        # ---- 数据表：日期 / 值 ----
        self.tbl = QTableWidget(0, 2)
        self.tbl.setHorizontalHeaderLabels(["日期", "值"])
        self.tbl.verticalHeader().setVisible(False)
        self.tbl.setSelectionBehavior(QAbstractItemView.SelectRows)
        # 🔴 `EditTrigger` 里**没有** `Paste` 这一项（Qt 的枚举只有
        # NoEditTriggers / CurrentChanged / DoubleClicked / SelectedClicked /
        # EditKeyPressed / AnyKeyPressed / AllEditTriggers）。写错会在**构造时**
        # 抛 AttributeError，弹窗直接打不开 —— 粘贴是下面那个按钮自己实现的，
        # QTableWidget 不会替我们处理 Ctrl+V。
        self.tbl.setEditTriggers(
            QAbstractItemView.DoubleClicked | QAbstractItemView.EditKeyPressed
            | QAbstractItemView.AnyKeyPressed)
        hh = self.tbl.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.Stretch)
        hh.setSectionResizeMode(1, QHeaderView.Stretch)
        # Ctrl+V 批量粘贴走事件过滤器（见 `eventFilter` 的说明）
        self.tbl.installEventFilter(self)
        lay.addWidget(self.tbl, 1)

        row_btn = QHBoxLayout()
        row_btn.setSpacing(8)
        btn_add = QPushButton("加一行")
        btn_add.setToolTip("在末尾加一行，日期默认今天")
        btn_add.clicked.connect(lambda: self._add_row("", ""))
        btn_del = QPushButton("删掉选中")
        btn_del.clicked.connect(self._del_selected)
        btn_paste = QPushButton("从剪贴板粘贴")
        btn_paste.setToolTip(
            "把剪贴板里的两列文本贴进来：第一列日期（2026-12-01 / 2026/12/01 / "
            "20261201 都行），第二列数值。以 Tab / 逗号 / 空格分隔。\n"
            "直接从 Excel 选两列复制就行，表头行会自动跳过。\n\n"
            "表格有焦点时按 Ctrl+V 也是这个动作；正在编辑某个单元格时\n"
            "Ctrl+V 只往那个格子里贴 —— 两个不冲突。")
        btn_paste.clicked.connect(self._paste)
        for b in (btn_add, btn_del, btn_paste):
            # 三个都是次要动作：不挂 Ghost 的话全局 QSS 会给它们上**主操作蓝**，
            # 和右下角真正的主按钮「保存」抢眼（实测截图里一排四个蓝按钮，
            # 分不出哪个是提交）
            b.setObjectName("Ghost")
            row_btn.addWidget(b)
        row_btn.addStretch(1)
        lay.addLayout(row_btn)

        # ---- 底部 ----
        row_ok = QHBoxLayout()
        row_ok.addStretch(1)
        btn_cancel = QPushButton("取消")
        btn_cancel.clicked.connect(self.reject)
        self.btn_ok = QPushButton("保存")
        self.btn_ok.setObjectName("Primary")
        self.btn_ok.setDefault(True)
        self.btn_ok.clicked.connect(self._save)
        row_ok.addWidget(btn_cancel)
        row_ok.addWidget(self.btn_ok)
        lay.addLayout(row_ok)

        self._add_row(date.today().isoformat(), "")
        self._sync_existing_tip()

    # ---- 表操作 ----

    def eventFilter(self, obj, ev) -> bool:    # noqa: N802 - Qt 命名
        """表格上的 Ctrl+V = 批量粘贴行。

        QTableWidget 自己**不会**多格粘贴：在单元格上按 Ctrl+V 只往那一个格子
        里塞一整段文本（日期和值挤在一个格里，存的时候全成坏行）。

        为什么用 `eventFilter` 而不是重写 `keyPressEvent`：子控件处理完键盘事件
        **不会**往上冒泡，表格有焦点时对话框的 `keyPressEvent` 根本收不到 ——
        写了也永远不触发。事件过滤器在表格自己处理**之前**跑，才抢得下来。

        正在编辑某个格（编辑器开着）时焦点在编辑器的 QLineEdit 上，这里不会被
        调用，那边照常是「把这串文本贴进当前格」。两个不冲突。
        """
        if (obj is self.tbl and ev.type() == QEvent.KeyPress
                and ev.matches(QKeySequence.Paste)):
            self._paste()
            return True
        return super().eventFilter(obj, ev)

    def _add_row(self, d: str, v: str) -> None:
        r = self.tbl.rowCount()
        self.tbl.insertRow(r)
        self.tbl.setItem(r, 0, QTableWidgetItem(str(d)))
        self.tbl.setItem(r, 1, QTableWidgetItem(str(v)))

    def _del_selected(self) -> None:
        rows = sorted({i.row() for i in self.tbl.selectedIndexes()}, reverse=True)
        for r in rows:
            self.tbl.removeRow(r)

    @staticmethod
    def _parse_date(txt: str):
        """`2026-12-01` / `2026/12/01` / `20261201` / `2026.12.01` / `2026年12月1日`。

        用「四个数字 + 两个 1~2 位数字」的正则，而不是「把分隔符统一替换成 -，
        再 `fromisoformat`」：后者对**一位数的月/日**会失败（`2026-12-1` 不是
        合法的 ISO 串，`fromisoformat` 直接抛），而 Excel 里拖出来的日期经常是
        `2026/12/1`。认不出来返回 None，由调用方报「第几行」—— 静默丢掉会让
        用户以为写进去了。
        """
        s = str(txt or "").strip()
        if not s:
            return None
        m = re.match(r"^(\d{4})\D?(\d{1,2})\D?(\d{1,2})", s)
        if not m:
            return None
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:                   # 2026-13-45 这种
            return None

    @staticmethod
    def _split_pair(line: str):
        """把一行切成 `(日期文本, 值文本)`，切不开返回 None。

        **不能无脑按「逗号 / 分号 / Tab」全切**：`1,234.5` 是数字里的千分位，
        按逗号切会把 1234.5 切成 `1` 和 `234.5`，然后拿 `1` 当值写进库 —— 静默
        错值，比报错更坏（2026-12-14 实测就是这么被 `1,234.5` 咬到的）。

        所以按优先级：
          1. 有 Tab → Tab 才是分隔符，右边整段是值（Excel 复制粘贴就是这种）；
          2. 行首是日期 → 日期后面剩下的整段是值（允许逗号出现在值里）；
          3. 只有逗号/分号 → 第一个逗号当分隔符，后面的逗号留在值里；
          4. 只剩空格 → 前两段。
        """
        if "\t" in line:
            a, b = line.split("\t", 1)
            return a.strip(), b.strip()
        m = re.match(r"^\s*(\d{4}\D?\d{1,2}\D?\d{1,2}\s*日?|\d{8})\s*[,;:]?\s+(.*)$",
                     line)
        if m:
            return m.group(1).strip(), m.group(2).strip()
        if re.match(r"^\s*\d{4}\D?\d{1,2}\D?\d{1,2}", line):
            # 日期打头、后面紧跟逗号（`2026-12-01,1234.5`）
            head = re.match(r"^\s*(\d{4}\D?\d{1,2}\D?\d{1,2}\s*日?)", line).group(1)
            rest = line[len(head):].lstrip(" ,;:\t")
            if rest:
                return head.strip(), rest.strip()
        parts = [p for p in re.split(r"[,;]", line) if p.strip()]
        if len(parts) >= 2:
            return parts[0].strip(), ",".join(parts[1:]).strip()
        parts = line.split()
        if len(parts) >= 2:
            return parts[0], parts[1]
        return None

    def _paste(self) -> None:
        txt = QApplication.clipboard().text() or ""
        if not txt.strip():
            QMessageBox.information(self, "剪贴板是空的", "先复制两列「日期 / 值」再点这里。")
            return

        n0 = self.tbl.rowCount()
        bad: list[str] = []
        added = 0
        for raw in txt.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
            line = raw.strip()
            if not line:
                continue
            pair = self._split_pair(line)
            if pair is None:
                bad.append(line)
                continue
            d = self._parse_date(pair[0])
            if d is None:
                # 表头行（"日期 值"）不报错，直接跳过
                if not any(ch.isdigit() for ch in pair[0]):
                    continue
                bad.append(line)
                continue
            try:
                v = float(pair[1].replace(",", "").replace(" ", ""))
            except ValueError:
                bad.append(line)
                continue
            self._add_row(d.isoformat(), f"{v:g}")
            added += 1
        if not added:
            self.tbl.setRowCount(n0)
            QMessageBox.warning(self, "没认出数据",
                                "两列格式应为「日期 / 值」，比如 2026-12-01<Tab>3.45。\n"
                                "第一行认不出的原样如下：\n" + "\n".join(bad[:5]))
            return
        if bad:
            QMessageBox.information(
                self, "部分行跳过",
                f"贴进来 {added} 行，另有 {len(bad)} 行认不出日期或数值：\n"
                + "\n".join(bad[:5]))
        self.tbl.scrollToBottom()

    # ---- 已有序列联动 ----

    def _on_pick_existing(self) -> None:
        """从下拉里点中一条：把它的元信息带出来，并记下「要写回哪个类别」。"""
        eid = self.cmb_exist.currentData()
        if eid is None or self._existing is None:
            self._sel = None
            self.lbl_merge.setText("🆕 新序列，写进「手工录入」类别。")
            return
        rows = self._existing[self._existing["edb_id"].astype(int) == int(eid)]
        if rows.empty:
            self._sel = None
            return
        r = rows.iloc[0]
        # 先记快照再 setText：`setText` 会触发 `textChanged → _sync_existing_tip`，
        # 那里面按 `_sel` 判断要不要沿用原类别，顺序反了就会被当成「新建」
        self._sel = {
            "edb_id": int(r["edb_id"]),
            "name": str(r["name"]),
            "variety": str(r["variety"] or ""),
            "category": str(r["category"] or "manual"),
        }
        self.ed_name.setText(str(r["name"]))
        self.cmb_variety.setCurrentText(str(r["variety"] or ""))
        self.ed_unit.setText(str(r["unit"] or ""))
        if str(r["freq"] or ""):
            self.cmb_freq.setCurrentText(str(r["freq"]))
        cat_cn = self._edb.CATEGORY_LABEL.get(self._sel["category"],
                                              self._sel["category"])
        tail = "该序列还没有数据行。"
        last = str(r["last"] or "")
        if last and not last.startswith("NaT"):
            tail = (f"现有 {int(r['rows'] or 0)} 行，{str(r['first'])[:10]} → "
                    f"{last[:10]}。保存时并入它，同一天的旧值会被覆盖。")
        self.lbl_merge.setText(
            f"↩ 写入「{cat_cn}」类别的 edb_id={self._sel['edb_id']}，{tail}")

    def _sync_existing_tip(self) -> None:
        """名字（+品种）对上一条序列时提前说明「会并进去」，别等保存才发现。

        两条判据分开：
          · 名字/品种和下拉里选的那条一致 → 沿用它的**类别**（钢联归钢联）；
          · 名字被改过 → 就是新建，回 `manual`。这时候如果别的类别里恰好有同名
            序列，只提示「它在 X 类别里」，**不**自动跳过去 —— 同名不同类别很
            正常（比如两条都叫「库存」），猜错就是覆盖别人的数据。
        """
        name = self.ed_name.text().strip()
        var = self.cmb_variety.currentText().strip()
        if not name:
            self.lbl_merge.setText("")
            return
        if self._existing is None or not len(self._existing):
            self.lbl_merge.setText("")
            return
        df = self._existing
        # ① 还挂在选中的那条上（名字、品种都没改）
        if (self._sel is not None and name == self._sel["name"]
                and var.lower() == self._sel["variety"].lower()):
            cat_cn = self._edb.CATEGORY_LABEL.get(self._sel["category"],
                                                  self._sel["category"])
            self.lbl_merge.setText(
                f"↩ 并入「{cat_cn}」类别的 edb_id={self._sel['edb_id']}，"
                "同一天的旧值会被覆盖。改名字就会变成新建。")
            return

        # ② 名字变了 → 新建。先看 manual 里有没有同名的（那才是「续写」）
        m = (df["name"].astype(str) == name) & (df["category"].astype(str) == "manual")
        if var:
            m &= df["variety"].astype(str).str.lower() == var.lower()
        hit = df[m]
        if len(hit):
            r = hit.iloc[0]
            self.lbl_merge.setText(
                f"↩ 「手工录入」里已有同名序列 edb_id={int(r['edb_id'])}"
                f"（{int(r['rows'] or 0)} 行），保存时并入它。")
            return

        # ③ 别的类别里有同名 → 只提示，不自动切（避免猜错类别覆盖数据）
        m2 = (df["name"].astype(str) == name) & (df["category"].astype(str) != "manual")
        if var:
            m2 &= df["variety"].astype(str).str.lower() == var.lower()
        other = df[m2]
        if len(other):
            cats = "、".join(
                self._edb.CATEGORY_LABEL.get(str(c), str(c))
                for c in other["category"].astype(str).unique()[:3])
            self.lbl_merge.setText(
                f"🆕 会新建一条「手工录入」序列。注意：{cats} 类别里已有同名序列，"
                "要补的是那一条就请从上面的下拉里选它。")
            return
        self.lbl_merge.setText("🆕 新序列，写进「手工录入」类别。")

    # ---- 保存 ----

    def _collect(self) -> tuple[dict, list[int]]:
        out: dict = {}
        bad: list[int] = []
        for r in range(self.tbl.rowCount()):
            it_d = self.tbl.item(r, 0)
            it_v = self.tbl.item(r, 1)
            ds = it_d.text().strip() if it_d else ""
            vs = it_v.text().strip() if it_v else ""
            if not ds and not vs:
                continue                     # 空行直接忽略
            d = self._parse_date(ds)
            if d is None:
                bad.append(r + 1)
                continue
            try:
                v = float(vs.replace(",", ""))
            except ValueError:
                bad.append(r + 1)
                continue
            out[d] = v                       # 同一天给两次取后一个（和 add_series 一致）
        return out, bad

    def _save(self) -> None:
        name = self.ed_name.text().strip()
        if not name:
            QMessageBox.warning(self, "缺数据名称", "数据名称不能空 —— 因子里就是按它认序列的。")
            self.ed_name.setFocus()
            return
        vals, bad = self._collect()
        if bad:
            QMessageBox.warning(
                self, "有行填错了",
                "第 " + "、".join(str(x) for x in bad)
                + " 行的日期或值认不出来。日期写成 2026-12-01，值只填数字。")
            return
        if not vals:
            QMessageBox.warning(self, "没有数据", "表里还没有任何日期 + 值。")
            return

        var = self.cmb_variety.currentText().strip().lower()
        # 从「已有序列」里选中、且名字/品种没改过 → **原地补数**：写回它原来的
        # 类别和 edb_id。钢联那 9 条在 `inv_ml`，要留在这个类别里；写进 manual
        # 就等于凭空多一条同名的平行序列（`_fund()` 只会挑中其中一条）。
        # 改过名字 = 新序列，落 manual。
        sel = self._sel
        reuse = bool(sel and name == sel["name"]
                     and var == str(sel["variety"]).lower())
        cat = sel["category"] if reuse else "manual"
        try:
            eid = int(self._edb.add_series(
                name, vals, variety=var, category=cat,
                unit=self.ed_unit.text().strip(),
                freq=self.cmb_freq.currentText().strip(),
                edb_id=(sel["edb_id"] if reuse else None),
            ))
        except Exception as exc:             # noqa: BLE001
            QMessageBox.critical(self, "写入失败", f"{type(exc).__name__}: {exc}")
            return

        merged = False
        if self._existing is not None and len(self._existing):
            merged = bool((self._existing["edb_id"].astype(int) == eid).any())
        self.info = {"edb_id": eid, "name": name, "rows": len(vals), "merged": merged}
        self.accept()


class DataPage(QWidget):
    """数据管理。与「策略研究」等四个页面平级。"""

    data_changed = Signal(str)     # 市场键：补完之后主窗口要重读标的池
    # 成本档位 / 品种信息改过。**和 data_changed 分开**：那个会让主窗口重建
    # DataStore 清缓存，为了换个成本档位重读几十万根 K 线不值当
    cost_changed = Signal()
    #: 事件日志行（交易 / 系统 / 监测 / 错误）。**必须走 Signal**：emit 它的是
    #: CTP 的回调线程，直接改 QPlainTextEdit 会崩；Qt 的 queued connection 会
    #: 自动排队到主线程（见 `ttrade/eventlog.py`）。
    event_line = Signal(str, str)

    def __init__(self, markets: dict | None = None, parent=None) -> None:
        super().__init__(parent)
        self.event_line.connect(self._append_log)
        # 市场由**本页自己的单选**决定，不再跟着「策略研究」页走：补数据是独立
        # 动作，经常是「研究页看着期货、顺手把美股日线补一下」。`markets` 由主窗口
        # 传进来（label / dir），避免这一页反过来 import gui.app 造成循环。
        self._markets = dict(markets or {})
        self.market = "us"
        self.market_label = "美股"
        self.market_dir = ""
        self._user_picked = False
        # 数据源是否由用户亲手选过（`_apply_market` 据此决定要不要按市场切默认值）
        self._src_picked = False
        self._upd_worker: UpdateWorker | None = None
        self._upd_thread: QThread | None = None
        self._tq_worker: TqWorker | None = None
        self._tq_thread: QThread | None = None
        self._macro_worker: MacroWorker | None = None
        self._macro_thread: QThread | None = None
        self._edb_worker: EdbWorker | None = None
        self._edb_thread: QThread | None = None
        self._auto_run = False          # 这一轮是不是定时任务起的（决定弹不弹窗）
        # 每条日程上次跑的是**哪个时段**（`YYYY-MM-DD@HH:mm`）。只记日期的话，
        # 「一天两个时刻」那条第二次到点就会被当成「今天已经跑过」而跳过。
        self._auto_last: dict[str, str] = {}
        self._auto_queue: list[str] = []       # 定时任务还要跑的市场
        # 市场 → 行情源。定时那条里期货固定 Tushare、美股固定东方财富
        # （`us_daily` 只有 5 次/天，跑不完这条日程）。每轮 `_start_auto` 重设。
        self._auto_src: dict[str, str] = {}
        # 同一条日程里还要接着跑的步骤（宏观 → 基本面）。`_on_thread_done` 里取。
        self._auto_chain: list[str] = []
        self._auto_key = ""             # 当前跑的是哪条日程（aux / daily / macro）
        self._auto_range = "1d"
        self._auto_aux = False
        # 盘后那条要「等 Tushare 发布当日日线」再收尾（见 `updater.WAIT_TODAY_SEC`）
        self._auto_wait = False
        # 这次启动有没有把 `daily` 从「关着」打开（一次性迁移），用于在日志里说明
        self._migrated_daily = False
        self._build()
        self._apply_auto_cfg()
        # 30 秒查一次就够了：定时精度到分钟，没必要每秒唤醒
        self._auto_timer = QTimer(self)
        self._auto_timer.setInterval(30_000)
        self._auto_timer.timeout.connect(self._check_auto)
        self._auto_timer.start()

    # ---- 外部 ----

    def set_market(self, market: str, label: str, data_dir: str) -> None:
        """主窗口切市场时给的**默认值**。

        用户在本页点过单选之后就不再覆盖（`_user_picked`）—— 否则在数据页选了
        「美股」、回研究页点一下期货，这里的选项会被悄悄改回去。
        """
        if self._user_picked:
            return
        self._apply_market(market, label, data_dir)
        btn = self._market_btns.get(market)
        if btn is not None:
            btn.setChecked(True)

    def _apply_market(self, market: str, label: str, data_dir: str) -> None:
        self.market = market
        self.market_label = label
        self.market_dir = data_dir
        self.lbl_market.setText(f"当前市场：{label}")
        # 默认数据源跟着市场走（用户 2026-12-03 要求的「打开默认选项」）：
        # 国内期货 / A 股的日常补数走天勤（日线 + 分钟线），美股只有 Tushare ——
        # 天勤那条路根本没有美股，写死任何一个都会在另一半场景里被 `_sync_controls`
        # 当场切回去，还留一句莫名其妙的话。
        # 🔴 只在**用户没亲手选过**的时候切：他选 Tushare 补过一次期货之后，
        # 切一下市场就被改回天勤，那叫抢方向盘。
        if hasattr(self, "cb_source") and not self._src_picked:
            want = SRC_TUSHARE if market == "us" else SRC_TQ
            i = self.cb_source.findData(want)
            if i >= 0 and self.cb_source.currentIndex() != i:
                self.cb_source.blockSignals(True)
                self.cb_source.setCurrentIndex(i)
                self.cb_source.blockSignals(False)
        self._sync_controls()
        self._sync_stock_card()

    def _on_src_picked(self, *_args) -> None:
        """用户亲手选过数据源：之后不再按市场自动切。"""
        self._src_picked = True

    def _on_market_radio(self, market: str) -> None:
        info = self._markets.get(market) or {}
        self._user_picked = True
        self._apply_market(market, info.get("label", market), info.get("dir", ""))
        self._log(f"—— 市场切到{info.get('label', market)}")

    def busy(self) -> bool:
        return (self._upd_thread is not None or self._tq_thread is not None
                or self._macro_thread is not None or self._edb_thread is not None)

    # ---- 构建 ----

    def _section(self, text: str) -> QLabel:
        lbl = QLabel(text)
        lbl.setObjectName("SectionTitle")
        return lbl

    def _build(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(12, 10, 12, 12)
        outer.setSpacing(10)

        head = QLabel("数据管理")
        head.setObjectName("AppTitle")
        outer.addWidget(head)

        # 市场单选：本页自己选，和「策略研究」页解耦。补数据是独立动作，
        # 不该因为研究页停在期货就把美股日线补不了。
        row = QHBoxLayout()
        row.setSpacing(14)
        self._market_btns: dict[str, QRadioButton] = {}
        self._market_group = QButtonGroup(self)
        for key, label in (("us", "美股"), ("cn", "国内期货"), ("cn_stock", "A 股")):
            btn = QRadioButton(label)
            btn.setChecked(key == self.market)
            # 用 clicked 而不是 toggled：`setChecked()` 是程序调用，也会发 toggled，
            # 那样一构造就把 `_user_picked` 置真，主窗口给的默认市场再也设不进来
            btn.clicked.connect(lambda _=False, k=key: self._on_market_radio(k))
            self._market_group.addButton(btn)
            self._market_btns[key] = btn
            row.addWidget(btn)
        row.addStretch(1)
        outer.addLayout(row)

        self.lbl_market = QLabel("当前市场：美股")
        self.lbl_market.setObjectName("AppSub")
        outer.addWidget(self.lbl_market)

        # 账号 / 密钥单独一条横条，横跨整页：A 股那条路走的是股票库面板，
        # 数据源卡是藏起来的 —— 凭据要是跟着数据源卡一起藏，下 A 股的时候
        # 就找不到「配置 Tushare token」了，而那正是它最需要的场景。
        outer.addWidget(self._build_cred_bar())
        # 宏观因子也是全市场共用的一条独立链路（Tushare + 东方财富），
        # 和凭据横条同理：放在页级而不是塞进某张卡，三个市场下都点得到。
        # 企业微信智能表格的设置按钮并进这条横条的右边（用户 2026-12-15：
        # 「和宏观因子这个行并成一行，左边宏观设置，右边智能表格设置按钮」）。
        outer.addWidget(self._build_macro_bar())

        body = QHBoxLayout()
        body.setSpacing(12)
        # 三栏并列：数据源 / 参数（成本 + 定时）/ 日志。
        # 以前是「数据源 + 日志」两栏，成本和定时全塞在数据源那张卡的下半截，
        # 于是「开始补充」按钮夹在定时设置和成本设置中间 —— 看着像它们的一部分。
        # 现在下载相关（含按钮）全在左栏，成本与定时单独一张卡，日志靠右。
        # 日志不再吃满剩余宽度：它只需要看几行字，撑到 1000 多像素纯属浪费，
        # 反而把左边那些下拉挤窄。三栏等分，日志自然短一截。
        self.form_card = self._build_form()
        self.stock_card = self._build_stock_card()
        self.cfg_card = self._build_config_card()
        self.log_card = self._build_log()
        body.addWidget(self.form_card, 1)
        body.addWidget(self.stock_card, 1)
        body.addWidget(self.cfg_card, 1)
        body.addWidget(self.log_card, 1)
        outer.addLayout(body, 1)
        self._sync_db_label()
        self._sync_stock_card()

    # ---------------------------------------------------- 企业微信智能表格
    def set_live_provider(self, fn) -> None:
        """注入「拿最新 LiveState 的函数」（由主窗口接到交易页）。

        数据来自交易页**已经在跑的那条会话** —— 不再另开一条 CTP 登录：
        SimNow 对同一投资者只让先来的会话查持仓/资金，第二条会话登录成功但
        持仓和资金永远是空的（2026-12-03 实测 091435）。
        """
        self._live_provider = fn
        self._sync_sheet_label()

    def _init_sheet_controls(self) -> None:
        """建企业微信智能表格的控件（不单独占一行）。

        设置按钮并进宏观因子横条的右边（用户 2026-12-15）；弹框、定时器、
        状态这里的成员跟原来 `_build_sheet_bar` 一样，只是不再返回一条横条。
        """
        self._sheet_cfg = smartsheet.load()
        self._live_provider = None
        self._sheet_dialog = None

        self.btn_sheet_setup = QPushButton("企业微信智能表格设置")
        self.btn_sheet_setup.setToolTip(
            "打开设置：启用 / 间隔 / 推送账户（可多选）/ 立即推送 / 打开配置文件")
        self.btn_sheet_setup.clicked.connect(self._open_sheet_settings)

        # 状态行保留成员（弹框同步、set_live_provider 刷新都读它），但不占布局 ——
        # 横条上只留按钮，状态放进按钮的 tooltip
        self.lbl_sheet = QLabel("—")
        self.lbl_sheet.setObjectName("AppSub")
        self.lbl_sheet.setVisible(False)

        self._sheet_timer = QTimer(self)
        self._sheet_timer.setInterval(int(self._sheet_cfg.get("interval") or 60) * 1000)
        self._sheet_timer.timeout.connect(lambda: self._sheet_push(manual=False))
        if self._sheet_cfg.get("enabled"):
            self._sheet_timer.start()
        self._sync_sheet_label()

    def _open_sheet_settings(self) -> None:
        dlg = _SmartSheetDialog(self)
        self._sheet_dialog = dlg
        try:
            dlg.exec()
        finally:
            self._sheet_dialog = None

    def _sheet_account_names(self) -> list[str]:
        """所有「已有的账户」：账户配置 + 配置里勾过的 + 当前在线会话里的。"""
        names: list[str] = []
        try:
            from ttrade import tqlive
            for spec in tqlive.load_accounts() or []:
                n = str(getattr(spec, "name", "") or "").strip()
                if n and n not in names:
                    names.append(n)
        except Exception:                              # noqa: BLE001
            pass
        # 已经勾过、但现在读不到定义（改过账户名 / 手改配置）的也留着 ——
        # 不然打开弹框会把人的勾选悄悄弄没
        for n in smartsheet.enabled_accounts(self._sheet_cfg):
            if n not in names:
                names.append(n)
        # 在线快照里的账户（临时登录 / 还没落盘）也要能勾
        if self._live_provider is not None:
            try:
                st = self._live_provider()
                for n in (getattr(st, "by_account", None) or {}):
                    n = str(n or "").strip()
                    if n and n not in names:
                        names.append(n)
            except Exception:                          # noqa: BLE001
                pass
        return names

    def _sheet_set_status(self, text: str) -> None:
        """状态：弹框一起刷新，数据页上挂在设置按钮的 tooltip 里。"""
        if hasattr(self, "lbl_sheet"):
            self.lbl_sheet.setText(text)
        if hasattr(self, "btn_sheet_setup"):
            self.btn_sheet_setup.setToolTip(
                "打开设置：启用 / 间隔 / 推送账户（可多选）/ 立即推送 / 打开配置文件\n"
                f"当前状态：{text}")
        dlg = getattr(self, "_sheet_dialog", None)
        if dlg is not None:
            try:
                dlg.lbl_status.setText(text)
            except Exception:                          # noqa: BLE001
                pass

    def _set_sheet_enabled(self, on: bool) -> None:
        self._sheet_cfg["enabled"] = bool(on)
        smartsheet.save(self._sheet_cfg)
        if on:
            self._sheet_timer.start()
            self._sheet_push(manual=False)
        else:
            self._sheet_timer.stop()
        self._sync_sheet_label()

    def _set_sheet_interval(self, val: int) -> None:
        self._sheet_cfg["interval"] = int(val)
        smartsheet.save(self._sheet_cfg)
        self._sheet_timer.setInterval(int(val) * 1000)
        self._sync_sheet_label()

    def _set_sheet_account(self, name: str, on: bool) -> None:
        accts = list(self._sheet_cfg.get("accounts") or [])
        if on:
            if name not in accts:
                accts.append(name)
        elif name in accts:
            accts.remove(name)
        self._sheet_cfg["accounts"] = accts
        # 旧字段只为老版本读配置兼容：恰好只勾一个时同步成它
        self._sheet_cfg["account"] = accts[0] if len(accts) == 1 else ""
        smartsheet.save(self._sheet_cfg)
        self._sync_sheet_label()

    def _on_sheet_open(self) -> None:
        path = smartsheet.config_path()
        if not os.path.exists(path):                   # 第一次：先把默认值落盘
            smartsheet.save(self._sheet_cfg)
        try:
            if sys.platform == "win32":
                os.startfile(path)                    # noqa: S606
            elif sys.platform == "darwin":
                os.system(f'open "{path}"')           # noqa: S605
            else:
                os.system(f'xdg-open "{path}"')       # noqa: S605
        except Exception as exc:                       # noqa: BLE001
            self._log(f"打不开配置文件：{exc}（路径：{path}）")

    def _sheet_push(self, manual: bool = False) -> None:
        """推一轮：配置里勾选的每个账户各推一次（多账户）。

        不抛异常（失败只写状态行/日志，别把界面打挂）。两道保险不变：
        1. **时段**：自动那条只在 09:00–15:15 与 21:00–02:30 跑；手动在人
           跟前，照推，但数值按 0（不把几小时前的仓位/盈亏当成现在）。
        2. **登录**：账户没登录 / 权益还没回来（NaN）不推，免得拿旧快照冒充。
        """
        if self._live_provider is None:
            if manual:
                self._log("智能表格：主窗口还没接上交易页的数据源")
            return
        in_win = smartsheet.in_push_window()
        if not manual and not in_win:
            self._sheet_set_status(
                f"非推送时段（{smartsheet.push_window_text()}），本轮跳过")
            return
        try:
            state = self._live_provider()
            names = smartsheet.enabled_accounts(self._sheet_cfg)
            if not names:
                self._sheet_set_status("未勾选推送账户（点「企业微信智能表格设置」勾选）")
                if manual:
                    self._log("智能表格：未勾选推送账户，本轮不推")
                return
            if state is None or not getattr(state, "connected", True):
                self._sheet_set_status("交易会话未连接，本轮不推")
                if manual:
                    self._log("智能表格：交易会话未连接，本轮不推")
                return
            parts: list[str] = []
            problems: list[str] = []
            for want in names:
                name, by = smartsheet.pick_account(state, want)
                ready, why = smartsheet.account_ready(by)
                if not ready:
                    msg = f"{want}：{why}"
                    parts.append(msg)
                    problems.append(msg)
                    continue
                res = smartsheet.push(by, self._sheet_cfg,
                                      zero_numbers=not in_win, account=name,
                                      account_row=smartsheet.find_account_row(state, name))
                line = smartsheet.summary_line(res)
                parts.append(f"{name}：{line}")
                if res.get("error"):
                    problems.append(f"{name}：{res['error']}")
            stamp = datetime.now().strftime("%H:%M:%S")
            tail = "（非推送时段，数值按 0）" if not in_win else ""
            text = f"{stamp} · " + "；".join(parts) + tail
            self._sheet_set_status(text)
            if manual or problems:
                self._log(f"智能表格 {stamp}：{text}")
        except Exception as exc:                       # noqa: BLE001
            self._sheet_set_status(f"推送失败：{type(exc).__name__}: {exc}")
            self._log(f"智能表格推送失败：{type(exc).__name__}: {exc}")

    def _sync_auto_labels(self, *_args) -> None:
        """两条日程的勾选文字跟着各自的时刻框刷新（见上面接线的注释）。"""
        t1 = self.time_auto.time().toString("HH:mm")
        t2 = self.time_daily.time().toString("HH:mm")
        self.chk_auto.setText(f"每天 {t1} 补天勤：主连日/时/5分→合约→EDB→期权")
        self.chk_daily.setText(f"每天 {t2} 补期货日线 + 衍生，美股走东方财富")

    def _sync_sheet_label(self) -> None:
        cfg = self._sheet_cfg
        if not hasattr(self, "lbl_sheet"):
            return
        if not cfg.get("enabled"):
            self._sheet_set_status("未启用")
            return
        accts = smartsheet.enabled_accounts(cfg)
        if not accts:
            self._sheet_set_status("已启用 · 还没勾选推送账户")
            return
        if self._live_provider is None:
            self._sheet_set_status("等交易页连上账户…")
            return
        # 时段外要明说「在休息」：否则状态行一直停在上一轮的时刻（比如 17:06），
        # 用户会以为它还在每分钟推，实际已经被拦住了。
        if not smartsheet.in_push_window():
            self._sheet_set_status(
                f"已启用 · {len(accts)} 个账户 · "
                f"非推送时段（{smartsheet.push_window_text()}），跳过推送")
            return
        self._sheet_set_status(
            f"已启用 · {len(accts)} 个账户 · 每 {int(cfg.get('interval') or 60)} 秒 · "
            "等待下一轮推送…")

    def _build_cred_bar(self) -> QWidget:
        """账号 / 密钥横条：两条通道各一行状态 + 一个配置按钮。

        以前只能手写 `token.txt` / `tq_account.txt`，界面上只有一句「去项目根
        建个文件」。做成一条横条而不是塞进数据源卡，是因为它在三个市场下都得
        在：A 股那条路的数据源卡是藏着的，而下 A 股恰恰最需要 Tushare token。
        """
        bar = QFrame()
        bar.setObjectName("Card")
        lay = QHBoxLayout(bar)
        lay.setContentsMargins(12, 8, 12, 8)
        lay.setSpacing(10)

        title = QLabel("账号 / 密钥")
        title.setObjectName("SectionTitle")
        lay.addWidget(title)

        self.lbl_token = QLabel("Tushare token：读取中…")
        self.lbl_token.setObjectName("Hint")
        self.lbl_token.setToolTip(
            "Tushare 的接口凭据。日线 / 复权因子 / 美股 / A 股股票库都要它，\n"
            "缺了就只能用本地已有的数据。\n"
            "获取地址：https://tushare.pro/user/token"
        )
        lay.addWidget(self.lbl_token)
        self.btn_token = QPushButton("配置…")
        self.btn_token.setFixedWidth(72)
        self.btn_token.setToolTip(
            "写入用户配置目录的 token.txt，不写进项目、不进 git。\n"
            "环境变量 TUSHARE_TOKEN 优先级更高，设了就以它为准。"
        )
        self.btn_token.clicked.connect(self._open_token_dialog)
        lay.addWidget(self.btn_token)

        sep = QFrame()
        sep.setFrameShape(QFrame.VLine)
        sep.setObjectName("VSep")
        lay.addWidget(sep)

        self.lbl_tq_acct = QLabel("天勤账号：读取中…")
        self.lbl_tq_acct.setObjectName("Hint")
        self.lbl_tq_acct.setToolTip(
            "天勤（快期）行情账号。分钟线下载、真实合约、EDB、期权、\n"
            "以及实盘行情都要它。"
        )
        lay.addWidget(self.lbl_tq_acct)
        self.btn_tq_acct = QPushButton("配置…")
        self.btn_tq_acct.setFixedWidth(72)
        self.btn_tq_acct.setToolTip(
            "写入用户配置目录的 tq_account.txt（明文两行：用户名、密码）。\n"
            "环境变量 TQ_USER / TQ_PASS 优先级更高。"
        )
        self.btn_tq_acct.clicked.connect(self._open_tq_account_dialog)
        lay.addWidget(self.btn_tq_acct)
        # 全部靠左，剩余宽度甩到右边：`stretch` 加在标签上会把两个按钮推到
        # 屏幕两端，按钮离自己的状态文字一臂远，看着像两个不相干的开关
        lay.addStretch(1)

        self._sync_cred_labels()
        return bar

    def _build_macro_bar(self) -> QWidget:
        """宏观因子横条：状态 + 更新按钮。

        `macro_<code>` 这类因子（美元指数、USDCNH、SHIBOR、美债、CPI…）在策略里
        是按「发布日」对齐的日频数据。它跟三个市场都有关，跟天勤账户无关，
        所以做成页级入口：任何市场下都在，也不受免费账户影响。

        状态文字里必须带**序列条数 / 起止 / 上次更新**：这三样是判断「宏观因子
        为什么是空」的第一现场。给策略加宏观因子后信号没变化，八成是库里没数据。
        """
        bar = QFrame()
        bar.setObjectName("Card")
        # 两行：上行是状态 + 手动更新，下行是定时开关。定时放在这里而不是
        # 塞进右下角那张「每日自动补充」卡，是因为宏观是页级数据、跟市场无关，
        # 用户看到「上次更新」的同一眼就能顺手把自动更新打开。
        outer = QVBoxLayout(bar)
        outer.setContentsMargins(12, 8, 12, 8)
        outer.setSpacing(6)
        lay = QHBoxLayout()
        lay.setSpacing(10)

        title = QLabel("宏观因子")
        title.setObjectName("SectionTitle")
        lay.addWidget(title)

        self.lbl_macro_stats = QLabel("")
        self.lbl_macro_stats.setObjectName("Hint")
        self.lbl_macro_stats.setWordWrap(True)
        self.lbl_macro_stats.setToolTip(
            "25 条宏观序列，写 data_tq/edb.duckdb 的 macro_series 表。\n\n"
            "数据源：Tushare（SHIBOR / 美债收益率 / 外汇 / 全球指数 / CPI·PPI·M / 社融 / GDP）\n"
            "＋ 东方财富（制造业 PMI；以及美元兑离岸人民币、美元指数的**独立口径**，\n"
            "   与 Tushare 那两条并存，用来核对标签偏移）。\n"
            "美元指数按 ICE 官方公式用六种货币合成。\n"
            "**LPR 1 年 / 5 年没有数据源**（中国货币网接口已下线），只保留定义，不造假数据。\n\n"
            "频率：日频 17 条、月频 7 条、季频 1 条。日频每交易日盘后更新一次即可，\n"
            "月频/季频在公布日更新。增量会从库里最后一天往前推 400 天重抓，\n"
            "覆盖 GDP 初值/终值、社融这类会被修订的指标。\n\n"
            "**不会用到未来数据**：入库时间 = 发布日，因子层再按「发布时刻 + 标签错位」滞后\n"
            "（多数退 1 个日历日；Tushare 外汇表的标签比真实交易日早一天，退 2 天；\n"
            "汇率、美债、美股指要 08:00 之后才可用），5m / 1h 的每根 bar 只看到已发布的那一行。"
        )
        lay.addWidget(self.lbl_macro_stats, 1)

        self.btn_macro = QPushButton("更新宏观 + 基本面")
        self.btn_macro.setToolTip(
            "和下面那条定时任务做同一件事：先抓宏观 25 条序列（Tushare + 东方财富），\n"
            "跑完接着抓基本面（EDB）。都是增量 —— 只补库里最后一天之后的部分，\n"
            "宏观会回看 400 天覆盖 GDP 初值/终值这类修订。第一次全量约十几秒 + 几秒。"
        )
        # 显式包一层：`clicked` 会带一个 `checked` 布尔，直接连会被当成 `auto`
        self.btn_macro.clicked.connect(lambda: self._start_macro(with_edb=True))
        lay.addWidget(self.btn_macro)

        # 手工录入：走**同一张** edb_meta / edb_series，只是类别记成 manual。
        # 放在这里而不是另开一张「数据管理」卡，是因为它维护的正是这一栏下面
        # 那一堆序列（宏观 + 基本面），用户看到「上次更新」的同一眼就能补数。
        self.btn_manual = QPushButton("手工录入…")
        # 次要动作：主按钮是「更新宏观 + 基本面」，这里挂 Ghost 免得两个蓝按钮
        # 并排抢眼（和弹窗里「加一行 / 删掉选中 / 粘贴」同一处理）
        self.btn_manual.setObjectName("Ghost")
        self.btn_manual.setToolTip(
            "录入没有数据接口、只能靠文件或手工维护的指标（LPR、第三方库存、内部产量）。\n\n"
            "写入 data_tq/edb.duckdb，类别 =「手工录入」，与天勤 EDB、钢联库存分开，\n"
            "不会被自动更新覆盖。支持从 Excel 复制两列「日期 / 值」直接粘贴。")
        self.btn_manual.clicked.connect(self._manual_entry)
        lay.addWidget(self.btn_manual)

        # 企业微信智能表格：设置弹框按钮并到这一行最右边（用户 2026-12-15）
        self._init_sheet_controls()
        lay.addWidget(self.btn_sheet_setup)
        outer.addLayout(lay)

        # 第二行：定时开关。宏观序列和基本面（EDB）**共用一条日程**（用户 11-17
        # 17:01 要求合在一起）—— 两者都是「抓一批序列写 edb.duckdb」，一个十几秒、
        # 一个几秒，各占一条日程、各配一个时刻只是让界面更乱；而且它们的数据都是
        # 盘后/盘前各需要一次。
        #
        # 两个时刻 = 「盘前 + 盘后」：
        #   · 08:45 赶在 09:00 开盘前，把隔夜落地的日频宏观补齐；
        #   · 20:45 紧跟夜盘开盘，EDB 的当日值也落地了。
        # 放这一行还有个好处：用户在「上次更新」的同一眼就能顺手把自动更新打开。
        row_macro = QHBoxLayout()
        row_macro.setSpacing(8)
        self.chk_macro_auto = QCheckBox("每天自动更新宏观 + 基本面")
        self.chk_macro_auto.setToolTip(
            "到点自动跑两件事，**一条日程两个时刻**：宏观增量（Tushare + 东方财富，\n"
            "十几秒）→ 基本面 EDB（243 个指标，天勤，几秒到几分钟）。\n\n"
            "08:45 盘前：日频宏观（SHIBOR / 美债 / 外汇 / 全球指数）的当日值要等前一个\n"
            "交易日晚间才落地，这时昨天那根已经齐了，也不跟开盘抢时间。\n"
            "20:45 盘后：夜盘已开、EDB 的当日值（现货价 / 仓单 / 库存）也落地了。\n\n"
            "EDB 需要天勤账号；没有账号时这一步会报一句「没有账号」然后跳过，\n"
            "不影响宏观那一半。\n\n"
            "只在本程序开着时生效；到点如果正在更新别的数据，就等这一轮跑完再补。"
        )
        row_macro.addWidget(self.chk_macro_auto)
        _tip = (
            "一天跑两次：「盘前 + 盘后」。两个时刻都跑一整轮（宏观 → 基本面），\n"
            "不是「早上只跑宏观、晚上只跑基本面」—— 两边的数据落地时间都不固定，\n"
            "分开判断只会让某一半永远慢半天。\n\n"
            "到点时如果程序没开，这一轮就跳过（不会攒着一次补好几轮）。"
        )
        self.time_macro_auto = QTimeEdit()
        self.time_macro_auto.setDisplayFormat("HH:mm")
        self.time_macro_auto.setTime(QTime(8, 45))
        self.time_macro_auto.setToolTip(_tip)
        row_macro.addWidget(self.time_macro_auto)
        sep = QLabel("和")          # 「起止」会被读成区间，写个「和」表明是两个时刻
        sep.setObjectName("Hint")
        row_macro.addWidget(sep)
        self.time_macro_auto2 = QTimeEdit()
        self.time_macro_auto2.setDisplayFormat("HH:mm")
        self.time_macro_auto2.setTime(QTime(20, 45))
        self.time_macro_auto2.setToolTip(_tip)
        row_macro.addWidget(self.time_macro_auto2)
        # 三个控件都钉成固定宽度。默认 `Policy.Minimum` 允许「比 sizeHint 更宽」，
        # 而这一行在 1280 宽的页面上，Qt 会把多出来的空间**按比例摊给每个能长的
        # 控件** —— 结果是勾选框和两个时刻被拉得隔了半个屏幕，看着像三件不相干
        # 的东西。剩下的空间全交给末尾那个 stretch。
        for _w in (self.chk_macro_auto, self.time_macro_auto,
                   self.time_macro_auto2, sep):
            _w.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        row_macro.addStretch(1)
        outer.addLayout(row_macro)

        self._refresh_macro_stats()
        return bar

    def _refresh_macro_stats(self) -> None:
        if not hasattr(self, "lbl_macro_stats"):
            return
        try:
            from ttrade import macro as MAC

            st = MAC.stats()
            if not st.get("exists") or not st.get("codes"):
                self.lbl_macro_stats.setText(
                    "本地还没有宏观数据 —— 点右边「更新宏观 + 基本面」补一遍（十几秒）")
                return
            last_up = MAC.last_update_text() if hasattr(MAC, "last_update_text") else ""
            txt = (f"{st['codes']} 条序列 · {st['rows']:,} 行 · "
                   f"{st['first']} → {st['last']}"
                   + (f" · 上次更新 {last_up}" if last_up else ""))
            # 顺手报一下 EDB 那一半（含手工序列条数）。手工录入保存后要有个回执，
            # 否则用户点完「保存」看不到任何变化，会以为没写进去。
            edb_txt = self._edb_brief()
            if edb_txt:
                txt += " ｜ " + edb_txt
            self.lbl_macro_stats.setText(txt)
        except Exception as exc:  # noqa: BLE001
            self.lbl_macro_stats.setText(f"读取失败：{type(exc).__name__}: {exc}")

    def _edb_brief(self) -> str:
        """EDB 一行概要：指标数 / 区间 / 其中手工序列几条。读不到就返回空串。"""
        try:
            from ttrade import edb as EDB

            st = EDB.stats()
            if not st.get("exists") or not st.get("ids"):
                return "基本面 EDB 还是空的"
            n_manual = 0
            try:
                df = EDB.list_series(["manual"])
                n_manual = 0 if df is None else len(df)
            except Exception:            # noqa: BLE001
                pass
            tail = f"，手工 {n_manual} 条" if n_manual else ""
            return (f"基本面 EDB {st['ids']} 条 / {st['rows']:,} 行"
                    f" · {st['first']} → {st['last']}{tail}")
        except Exception:                # noqa: BLE001
            return ""

    def _manual_entry(self) -> None:
        """手工录入序列（无接口的那类指标）。"""
        dlg = ManualSeriesDialog(self)
        if dlg.exec() != QDialog.Accepted:
            return
        info = dlg.info or {}
        verb = "并入" if info.get("merged") else "新建"
        self._log(f"手工录入：{verb}序列「{info.get('name', '')}」"
                  f"（edb_id={info.get('edb_id')}，{info.get('rows', 0)} 个数据点）")
        self._refresh_macro_stats()
        # 因子面板 / 研究页手里的 EDB 缓存已经在 `add_series` 里清过了，
        # 但界面还画着旧曲线 —— 发一次 data_changed 让外层重读。
        self.data_changed.emit("cn")

    def _start_macro(self, auto: bool = False, with_edb: bool = False) -> None:
        """起宏观增量更新。

        `with_edb=True` 是**手动**点按钮那条：跑完宏观接着跑基本面（EDB），
        和定时那条「宏观 + 基本面」完全一致（2026-12-04 用户）。定时那边不用它
        —— 它自己会在 `_auto_chain` 里排 `edb` 第二步。

        `auto=True` 是定时任务叫起来的：置上 `_auto_run` 让失败不弹模态框
        （08:00 多半没人守着屏幕，模态框会一直挂着），并让 `_on_thread_done`
        照常打出「定时补充结束」。宏观不排市场队列，`_auto_queue` 留空，
        `_on_thread_done` 就不会去起 `_start_auto_next()`。
        """
        if self.busy():
            self._log("还有任务在跑，先等它结束或点「取消」")
            return
        if auto:
            self._auto_run = True
            self._auto_key = "macro"
            self._auto_queue = []
        self._macro_with_edb = bool(with_edb)
        self._macro_worker = MacroWorker()
        self._macro_thread = QThread(self)
        self._macro_worker.moveToThread(self._macro_thread)
        self._macro_thread.started.connect(self._macro_worker.run)
        self._macro_worker.progress.connect(self._on_progress)
        self._macro_worker.done.connect(self._on_macro_done)
        self._macro_worker.failed.connect(self._on_update_failed)
        self._macro_worker.done.connect(self._macro_thread.quit)
        self._macro_worker.failed.connect(self._macro_thread.quit)
        self._macro_thread.finished.connect(self._on_thread_done)

        self.prog_update.setRange(0, 0)
        self.prog_update.setVisible(True)
        self.lbl_upd.setVisible(True)
        self.lbl_upd.setText("准备更新宏观 + 基本面…")
        self.btn_macro.setEnabled(False)
        # 主按钮切成「取消」：`_cancel()` 现在也会置宏观的取消位，不把按钮
        # 摆出来的话，用户看着「开始补充」其实是在取消，等于没有出口
        self.btn_update.setText("取消")
        self.btn_update.setEnabled(True)
        try:
            from ttrade import macro as _MAC

            _n = len(_MAC.SERIES)
        except Exception:  # noqa: BLE001
            _n = 0
        self._log(f"—— 更新宏观 + 基本面：先宏观（{_n or '全部'} 条序列，Tushare + 东方财富），"
                  "再基本面（EDB）")
        self._macro_thread.start()

    def _on_macro_done(self, st: dict) -> None:
        self.btn_macro.setEnabled(True)
        rows = int(st.get("rows") or 0)
        ok = int(st.get("ok") or 0)
        codes = int(st.get("codes") or 0)
        detail = st.get("detail") or {}
        # `empty` / `failed` 是**计数**，具体是哪几条在 `detail` 里。按计数拼字符串
        # 会在 `"、".join(int)` 上崩掉，所以这里一律从 detail 里挑 code。
        empty = [c for c, v in detail.items() if v == "无数据"]
        bad = [c for c, v in detail.items() if str(v).startswith("失败")]

        text = f"宏观因子完成：{ok}/{codes} 条序列，写入 {rows:,} 行"
        if empty:
            # LPR 两条本来就没有源（中国货币网接口已下线）。点名比让用户猜
            # 「为什么只有 21 条」好得多，也顺便说明这里不造假数据。
            text += "；无数据源：" + "、".join(empty)
        if bad:
            text += "；抓取失败：" + "、".join(bad)
        if not rows and ok:
            text += "（增量：库里已是最新，没有新日期）"
        self.lbl_upd.setText(text)
        self._log(text)
        self._refresh_macro_stats()


    def _start_edb(self, auto: bool = False, keep_key: bool = False) -> None:
        """起基本面（EDB）更新。

        与 `_start_macro` 同一套编排：`auto=True` 时置 `_auto_run` 让失败不弹模态框，
        `_auto_queue` 留空以免 `_on_thread_done` 去起市场队列。

        `keep_key=True` 是「宏观 → 基本面」这条链的第二步：`_auto_key` 要留着
        合并后的日程键（`macro`），否则收尾时会去日程表里找一个已经不存在的
        `edb` 键，日志里只能打出内部键名。

        天勤会话是**独占**的：`busy()` 里已经算了 `_edb_thread`，所以到点时若
        15:30 那条衍生还在跑，这里会直接返回（心跳下一轮再补），不会两个任务
        同时连天勤把会话搅乱。
        """
        if self.busy():
            self._log("还有任务在跑，先等它结束或点「取消」")
            return
        if auto:
            self._auto_run = True
            if not keep_key:
                self._auto_key = "macro"
            self._auto_queue = []
        self._edb_worker = EdbWorker()
        self._edb_thread = QThread(self)
        self._edb_worker.moveToThread(self._edb_thread)
        self._edb_thread.started.connect(self._edb_worker.run)
        self._edb_worker.progress.connect(self._on_progress)
        self._edb_worker.done.connect(self._on_edb_done)
        self._edb_worker.failed.connect(self._on_update_failed)
        self._edb_worker.done.connect(self._edb_thread.quit)
        self._edb_worker.failed.connect(self._edb_thread.quit)
        self._edb_thread.finished.connect(self._on_thread_done)

        self.prog_update.setRange(0, 0)
        self.prog_update.setVisible(True)
        self.lbl_upd.setVisible(True)
        self.lbl_upd.setText("准备更新基本面（EDB）…")
        self._log("—— 更新基本面（EDB：243 个指标，天勤）")
        # 和其它三条一样把主按钮切成「取消」：243 个指标分 3 批、每批一次 EDB
        # 请求，慢的时候要几分钟，得留个出口
        self.btn_update.setText("取消")
        self.btn_update.setEnabled(True)
        self._edb_thread.start()

    def _on_edb_done(self, text: str) -> None:
        self.lbl_upd.setVisible(True)
        self.lbl_upd.setText(text)
        self._log(text)

    def _build_form(self) -> QWidget:
        card = QFrame()
        card.setObjectName("Card")
        card.setMinimumWidth(320)
        lay = QVBoxLayout(card)
        lay.setContentsMargins(12, 10, 12, 10)
        lay.setSpacing(7)

        lay.addWidget(self._section("数据源"))
        self.cb_source = QComboBox()
        self.cb_source.addItem("Tushare · 日线", SRC_TUSHARE)
        self.cb_source.addItem("天勤 TqSdk · 日线 / 分钟线", SRC_TQ)
        self.cb_source.currentIndexChanged.connect(self._sync_controls)
        # 只有**用户亲手选**才算「他选过了」。`currentIndexChanged` 程序调用也会发，
        # 用它当判据的话一次 `_apply_market` 就锁死，之后再切市场也不跟着换了。
        self.cb_source.activated.connect(self._on_src_picked)
        lay.addWidget(self.cb_source)

        # 现在装的是哪个天勤库。轻量库只含主连，用户看不到这句就会以为
        # 「真实合约」那项下载失败 —— 而它其实是要另外下 8GB 的完整库。
        self.lbl_db = QLabel("")
        self.lbl_db.setObjectName("Hint")
        self.lbl_db.setWordWrap(True)
        lay.addWidget(self.lbl_db)

        # 周期只属于天勤通道：Tushare 那边只有日线，没有可选的。
        # 标题单独存一份：控件藏起来时标题必须跟着藏，否则会留下一行
        # 「周期」下面空着 —— 看着像加载失败
        self.lbl_sec_period = self._section("周期（天勤）")
        lay.addWidget(self.lbl_sec_period)
        # **三个周期各一个勾**（用户 2026-12-03 要求「可独立补也可一起补」）。
        # 以前是一个下拉，里面只有「三个一起补」一项 —— 想只补日线（快，几十秒）
        # 也得把 5m 的几小时拖着一起跑；想补 5m 又怕漏了日线，只能全选。
        # 顺序固定 1d → 1h → 5m：日线打头是因为`tqstore.calendar()` 的交易日历
        # 是从 1d 表推的，补分钟线之前先把它刷新掉，对账才按新日历算。
        self.chk_periods: dict[str, QCheckBox] = {}
        row_per = QHBoxLayout()
        row_per.setSpacing(10)
        # 默认只勾日线（用户 2026-12-03 指定的打开默认值）：日线几十秒就跑完，
        # 是每天都要的那一份；1h / 5m 按需再勾。定时那条不看这里，它固定补三个。
        for _p, _lab in TQ_PERIODS:
            cb = QCheckBox(_lab)
            cb.setChecked(_p == "1d")
            cb.setToolTip(
                f"补{_lab}的主连（勾了「真实合约」的话，真实合约也只补这几个周期）。\n"
                + ("日线还兼作**交易日历**的来源：不补它，缺天检测和策略端的缺口闸"
                   "都会失灵，分钟线少一天也看不出来。\n" if _p == "1d" else "")
                + "15m/30m 由 5m 合并、2h/4h 由 1h 合并，不用单独下。\n"
                "期权例外：只补日线，跟这里的勾选无关。")
            self.chk_periods[_p] = cb
            row_per.addWidget(cb)
        row_per.addStretch(1)
        lay.addLayout(row_per)
        self.lbl_period_hint = QLabel("")
        self.lbl_period_hint.setObjectName("Hint")
        self.lbl_period_hint.setWordWrap(True)
        self.lbl_period_hint.setVisible(False)
        lay.addWidget(self.lbl_period_hint)
        for _cb in self.chk_periods.values():
            _cb.toggled.connect(self._sync_period_hint)

        # Tushare 通道叫「区间」，天勤通道叫「回溯区间」，同一个位置放一个标题
        lay.addWidget(self._section("区间 / 回溯"))
        self.cb_upd_range = QComboBox()
        for key, label, _days in updater.RANGES:
            self.cb_upd_range.addItem(label, key)
        self.cb_upd_range.setToolTip(
            "只补这一段，不重下 20 年。\n"
            "「全部 20 年」会对每个标的整段重下，耗时较长。"
        )
        lay.addWidget(self.cb_upd_range)

        self.cb_tq_range = QComboBox()
        for days, label in TQ_RANGES:
            self.cb_tq_range.addItem(label, days)
        # 默认「近 1 周」（用户 2026-12-03）：日常补的是增量，库尾往前一周足够
        # 接上「漏跑几天」的缺口。「近 20 年」是首次回填用的，别当默认。
        self.cb_tq_range.setCurrentIndex(self.cb_tq_range.findData(7))
        self.cb_tq_range.setToolTip(
            "只补这一段，库里已有的部分不会重下。\n"
            "主连、真实合约、**期权**共用这一个区间 —— 选「近 1 天」，期权也只补\n"
            "最近一天，整条链都在窗口之前的已摘牌合约直接跳过。\n"
            "「近 20 年」对 5 分钟等于全部历史（天勤 5m 最早约 2016 年），\n"
            "期权也就是全量回填。"
        )
        lay.addWidget(self.cb_tq_range)

        # 天勤的真实合约 + 期限结构。默认勾上：展期那十几个因子全靠它，
        # 不勾的话界面上那些因子永远是「无数据」，很容易被当成 bug。
        self.chk_tq_contracts = QCheckBox("一并下载真实合约，并构建展期因子")
        self.chk_tq_contracts.setChecked(True)
        self.chk_tq_contracts.setToolTip(
            "下载每个品种的全部真实合约，再用它们算近/次近/第三近的期限结构，\n"
            "写到 data_tq/curve/，展期收益率/年化/曲率/变化都读这份。\n\n"
            "体积：日线全品种约 300 MB；5 分钟十年约 8.4 GB，第一次会很慢。\n"
            "已经下过的合约会按最后时间增量跳过，重跑不会从头再来。"
        )
        lay.addWidget(self.chk_tq_contracts)

        # 基本面指标（EDB）。和周期无关 —— 现货价 / 仓单 / 库存 / 交割量 / 加工
        # 利润都是按品种走的，补 5m 的时候顺带刷一遍也只需要几秒，所以放在
        # 周期选择器外面，任何周期下都能勾。
        self.chk_tq_edb = QCheckBox("一并更新基本面（EDB：现货价 / 仓单 / 库存 / 交割量 / 利润）")
        # 默认不勾（用户 2026-12-03 的打开默认值）：EDB 有独立的 08:30 / 20:45
        # 那条日程在跑，手动补行情时没必要顺带刷一遍。
        self.chk_tq_edb.setChecked(False)
        self.chk_tq_edb.setToolTip(
            "天勤 EDB 的 243 个基本面指标，写 data_tq/edb.duckdb（和行情库分开）。\n\n"
            "全量约 26 万行、8 MB，第一次 5 秒左右；之后只补最近 30 天的重叠区。\n"
            "频率不统一：现货价是日频，仓单 / 库存多为周频，交割量按月 —— 只存有值的\n"
            "日子，要按日对齐在读取时做。"
        )
        lay.addWidget(self.chk_tq_edb)


        # 期权。5m 只有中金所三个股指期权（IO/MO/HO）—— 商品期权 5m 十年
        # 是几百 GB，而 5m 期权的用途只有股指日内，没必要全下。
        self.chk_tq_options = QCheckBox("一并更新期权（隐含波动率）")
        # 默认勾上（用户 2026-12-03 的打开默认值）。默认区间只有近 1 周，期权
        # 那条链也就几十秒；IV / 偏度 / 曲率那几个因子断了很难一眼看出来。
        self.chk_tq_options.setChecked(True)
        self.chk_tq_options.setToolTip(
            "从天勤下全部期货期权（商品期权 + 中金所股指期权；ETF 期权不收）的 K 线，\n"
            "算平值 IV / 偏度 / 曲率 / 看跌看涨比，写 data_tq/option.duckdb\n"
            "（和行情库分开），并导出 data_tq/option_iv/tq_iv_<周期>.csv。\n\n"
            "口径与 Tushare 那条不同：天勤只有收盘价、没有结算价，两套 IV 不能混用。\n\n"
            "**取数区间跟上面的「回溯区间」走**：\n"
            "  · 近 1 天 / 近 1 周：只补窗口内的链，通常几分钟；\n"
            "  · 近 20 年：等于全量回填，免费账户约 27 小时（1d）、19 小时（1h）。\n"
            "整条链都在窗口之前的已摘牌合约会被直接跳过，不会空跑。\n\n"
            "免费账户也能下：没有 tq_dl 就退到逐合约 get_kline_serial\n"
            "（已摘牌合约照样有数据），只是串行取数。\n"
            "专业账户走 DataDownloader 批量。两条路都支持中断续传。"
        )
        lay.addWidget(self.chk_tq_options)

        self.cb_upd_source = QComboBox()
        for key, label in updater.SOURCE_LABELS.items():
            self.cb_upd_source.addItem(label, key)
        # 默认就选「仅东方财富」而不是「自动」。自动的兜底是 Tushare 的未复权价，
        # 一旦某只票东财临时取不到，它就会整段重下成未复权 —— 文件本身自洽，
        # 但和别的票差几十倍基准（AAPL 就这么被换过一次口径）。
        # 宁可这一只更新失败、下次再补，也不要悄悄混进来一批不同基准的价格。
        _i = self.cb_upd_source.findData(updater.SOURCE_EASTMONEY)
        if _i >= 0:
            self.cb_upd_source.setCurrentIndex(_i)
        self.cb_upd_source.setToolTip(
            "仅对美股生效。东财给的是后复权价，与本地历史同口径；\n"
            "Tushare us_daily 是未复权且额度极紧 —— 选「自动」时它只作兜底，\n"
            "兜底成功会把该标的整段重下成未复权，和其它票的基准差几十倍。"
        )
        lay.addWidget(self.cb_upd_source)

        # 期货只有一个数据源，用一行静态说明顶替下拉框。
        # 下拉框里那些「东方财富」「自动」选项对期货毫无意义，
        # 摆在那里只会让人以为可以选，所以直接不显示。
        self.lbl_upd_src = QLabel("数据源：Tushare（日线与复权因子同步更新）")
        self.lbl_upd_src.setObjectName("Hint")
        self.lbl_upd_src.setWordWrap(True)
        self.lbl_upd_src.setVisible(False)
        lay.addWidget(self.lbl_upd_src)

        self.cb_upd_rate = QComboBox()
        for sec, label in [(60.0, "Tushare 限速：60 秒/次"),
                           (30.0, "Tushare 限速：30 秒/次"),
                           (10.0, "Tushare 限速：10 秒/次"),
                           (0.0, "Tushare 限速：不限")]:
            self.cb_upd_rate.addItem(label, sec)
        self.cb_upd_rate.setToolTip("只约束 Tushare 美股接口；东财与期货不受影响")
        lay.addWidget(self.cb_upd_rate)

        # 合约 / 期权衍生数据。这两项要按「每个交易日一次全市场横截面」取数，
        # 比主力连续的增量更新慢一个量级，所以做成显式勾选，默认不跟。
        self.lbl_upd_aux = QLabel("衍生数据（展期 / 期权因子用）")
        self.lbl_upd_aux.setObjectName("Hint")
        lay.addWidget(self.lbl_upd_aux)

        self.chk_upd_contracts = QCheckBox("一并更新真实合约（期限结构）")
        self.chk_upd_contracts.setToolTip(
            "下载全部真实合约的日线，生成近/次近/第三近合约的期限结构。\n"
            "展期收益率、展期年化、展期曲率、展期变化依赖它。\n"
            "每个交易日一次全市场请求，比主力连续慢很多（20 年全量约 40 分钟）。"
        )
        lay.addWidget(self.chk_upd_contracts)

        self.chk_upd_options = QCheckBox("一并更新期权（隐含波动率）")
        self.chk_upd_options.setToolTip(
            "下载商品期权日线，反解平值 IV、偏度、期限结构与看跌看涨持仓比。\n"
            "只保留聚合结果（原始期权明细约 1.5GB，默认不落盘）。\n"
            "商品期权 2017 年才上市，更早的日期会自动跳过。"
        )
        lay.addWidget(self.chk_upd_options)

        # 「开始补充」紧跟在下载项后面，和成本 / 定时彻底分开。
        # 以前它在整张卡的最底下，上面压着「每日自动补充」和「交易成本」两段，
        # 看着像是「把定时和成本一起提交」，点下去却只补数据。
        lay.addSpacing(4)
        self.btn_update = QPushButton("开始补充")
        self.btn_update.setToolTip(
            "按上面的数据源和勾选补一轮，**补到当下这一刻**。\n\n"
            "天勤：库尾那根还没走完的 bar 也会写进去（不写库尾就停在上一根，"
            "看着像没更新）。\n"
            "它只是「到现在为止」的快照，所以写库时打了标记，读取端（信号 / "
            "回测 / 因子）一律切掉它，只有画图看盘才显示。下一轮补数会把它刷成"
            "完整值。\n\n"
            "Tushare：当日日线要收盘后 40~70 分钟才发布。这一条不等待，跑完库尾"
            "没到今天会明写「库尾停在 X」；盘后那条定时会在预算内重试。"
        )
        self.btn_update.clicked.connect(self._on_clicked)
        lay.addWidget(self.btn_update)

        self.prog_update = QProgressBar()
        self.prog_update.setTextVisible(False)
        self.prog_update.setFixedHeight(6)
        self.prog_update.setVisible(False)
        lay.addWidget(self.prog_update)

        self.lbl_upd = QLabel("")
        self.lbl_upd.setObjectName("Hint")
        self.lbl_upd.setWordWrap(True)
        self.lbl_upd.setVisible(False)
        lay.addWidget(self.lbl_upd)

        # ---- 合成方式 / 实时补数天数（用户 2026-12-03 要求搬到按钮下方）----
        # 这两项**不改「这一轮补什么」**：合成方式是读取端的口径（15m/2h 怎么从
        # 5m/1h 拼），实时补数天数是实盘订多长的实时段。以前它们夹在「周期」和
        # 「区间」中间，看着像补数参数 —— 用户改完点「开始补充」也不会有任何
        # 变化（都要重启才生效），很容易被当成 bug。挪到按钮下面，做成一块
        # 独立的「本地设置」，和上面「点一下就跑」的下载项彻底分开。
        lay.addSpacing(8)
        self.lbl_sec_resample = self._section("本地设置（改完重启生效）")
        lay.addWidget(self.lbl_sec_resample)
        self.cb_resample = QComboBox()
        for _key, _label in tqdata.RESAMPLE_MODES.items():
            # 下拉里带上「合成方式：」前缀：这两项现在没有各自的标题（都归
            # 「本地设置」那块），不写前缀就看不出哪个是合成方式、哪个是天数
            self.cb_resample.addItem(f"合成方式：{_label}", _key)
        _i = self.cb_resample.findData(tqdata.resample_mode())
        if _i >= 0:
            self.cb_resample.setCurrentIndex(_i)
        self.cb_resample.setToolTip(
            "合成方式：15m / 30m / 2h / 4h 是把 5m / 1h **本地合并**出来的，这里选怎么切：\n"
            "　· 自然时间：同一交易日内每 N 根源周期 bar 切一根（老行为）。\n"
            "　　休市那段时间不占 bar，所以「11:00 那根只有半小时」会和\n"
            "　　「13:00 那根」拼成一根，跨过午休；夜盘开盘后也常常只有一根。\n"
            "　· 有效交易时段：休市就重新起头 —— 夜盘 21:00、下午 13:30 各自\n"
            "　　是新的一段，段内再每 N 根切一根。不会出现「14:00 的日盘尾巴\n"
            "　　和 21:00 的夜盘开头拼进同一根 2h」。\n"
            "每段末尾不足 N 根的仍保留成一根（不丢数据）。\n"
            "🔴 改完要**重启**才生效：已加载的 K 线和正在跑的策略不会回头重算。"
        )
        self.cb_resample.currentIndexChanged.connect(self._on_resample_mode)
        lay.addWidget(self.cb_resample)

        # 实时补数天数：实盘帧 =「本地库几千根 + 实时段几百根」，实时段只补
        # 「库尾 → 此刻」。这个数决定实时段订多长（`barclock.live_len()`
        # 再按周期换算成根数）。
        self.cb_live_days = QComboBox()
        for _d in barclock.LIVE_DAYS_CHOICES:
            self.cb_live_days.addItem(f"实时补数：{_d} 个交易日", _d)
        _cur = barclock.live_days()
        _i = self.cb_live_days.findData(_cur)
        if _i < 0:                    # 手改过文件、不在预设档里也要能显示出来
            self.cb_live_days.addItem(f"实时补数：{_cur} 个交易日", _cur)
            _i = self.cb_live_days.count() - 1
        self.cb_live_days.setCurrentIndex(_i)
        self.cb_live_days.setToolTip(
            "实时补数天数：实盘 / 组合启动时，实时行情段向天勤要**多少个交易日**\n"
            "的历史。它只负责把「本地库尾 → 此刻」补齐，指标历史仍然走本地库，\n"
            "所以不需要几千根：5m 10 天约 690 根（以前固定 3000 根 ≈ 40 天）。\n"
            "换算：每交易日根数 = 该品种一天的真实交易分钟 ÷ 源周期分钟，\n"
            "再乘以天数，并夹在 [400, 10000] 根之间 —— 400 是下限，\n"
            "因为因子策略至少要 300 根才有分数，再加预热。\n"
            "🔴 天数调太小：本地库落后超过这个量时，帧会走「接不上」降级，\n"
            "这时该先用上面的「开始补充」把库补上。\n"
            "🔴 改完要**重启**才生效：已经订好的序列不会自己重订。"
        )
        self.cb_live_days.currentIndexChanged.connect(self._on_live_days)
        lay.addWidget(self.cb_live_days)

        lay.addStretch(1)
        self._sync_controls()
        return card

    def _build_config_card(self) -> QWidget:
        """参数卡：交易成本与品种信息 + 每日自动补充。

        这两块和「补数据」没有关系，只是恰好也放在这一页 —— 单独一张卡，
        就不会和左边的下载按钮混在一起。
        """
        card = QFrame()
        card.setObjectName("Card")
        card.setMinimumWidth(300)
        lay = QVBoxLayout(card)
        lay.setContentsMargins(12, 10, 12, 10)
        lay.setSpacing(7)

        # ---- 交易成本 / 品种信息 ----
        # 这两块是**回测口径**，不是补数据。放在这一页是因为「成本、tick、乘数、
        # 保证金、交易时段」都属于「这个市场长什么样」，和行情库放在一起比塞进
        # 研究页合理 —— 研究页那列已经很挤了。
        self.lbl_cost = self._section("交易成本与品种信息")
        lay.addWidget(self.lbl_cost)

        self.cb_cost = QComboBox()
        self._fill_cost_combo()
        self.cb_cost.setToolTip(
            "国内期货回测用的成本档位。单边成本 = 交易所手续费 × 倍数 + 滑点。\n"
            "滑点两种口径：按跳（× 最小变动价位）或按 ‱（× 价格，不看 tick）。\n"
            "按跳的滑点会乘当日复权因子：前复权把历史价格整体缩小过，一跳是真实世界\n"
            "里的固定金额，不换算的话越往前成本越便宜。\n"
            "改档位之后，研究页 / 组合页 / 回放都会用新的口径重算。"
        )
        self.cb_cost.currentIndexChanged.connect(self._on_cost_pick)
        lay.addWidget(self.cb_cost)

        row_cost = QHBoxLayout()
        row_cost.setSpacing(6)
        self.btn_cost = QPushButton("成本参数…")
        self.btn_cost.setToolTip("改四档的手续费倍数和滑点（跳 / ‱ 两种口径）")
        self.btn_cost.clicked.connect(self._open_cost_dialog)
        row_cost.addWidget(self.btn_cost)
        self.btn_sym = QPushButton("品种信息…")
        self.btn_sym.setToolTip(
            "最小跳动、合约乘数、保证金率、手续费、交易时段。\n\n"
            "**实盘和回测都按这张表算手数**——乘数、保证金率只在这一处维护。\n"
            "手数 = 本金×占用% ÷ (价格 × 乘数 × 保证金率)，所以改了比例，\n"
            "回测的历史手数和实盘下一次调仓的手数会同时变。\n"
            "表里没填的格子才退回按品种类别的默认值（商品 10% / 股指 12% / 国债 3%）。\n"
            "「从天勤刷新」把天勤那边的真实值一次写进来（会覆盖手填值，刷新后会点名）。\n\n"
            "⚠ 保证金率要填**实盘真实冻结**的比例（含经纪商加收），不是交易所裸标准，\n"
            "否则按它算出来的手数实盘会因保证金不足被拒单。")
        self.btn_sym.clicked.connect(self._open_symbol_dialog)
        row_cost.addWidget(self.btn_sym)
        lay.addLayout(row_cost)

        self.lbl_cost_hint = QLabel("")
        self.lbl_cost_hint.setObjectName("Hint")
        self.lbl_cost_hint.setWordWrap(True)
        lay.addWidget(self.lbl_cost_hint)
        # `_fill_cost_combo()` 在上面就已经跑过一次，那时这个标签还不存在，
        # `_sync_cost_hint()` 直接返回了 —— 不补这一句的话开机是空行
        self._sync_cost_hint()

        # ---- 每日自动补充 ----
        # 每天盘后自动补两次。手动补很容易忘，而展期 / IV 的快照只要断一天，
        # 实盘就只能拿更旧的期限结构算信号。做成可关的定时器而不是常驻服务：
        # 程序关了就停，不会在用户不知情的时候跑一次几十分钟的下载。
        #
        # 两条的边界（用户 2026-12-03 16:49 定的口径）：
        #   - 15:30 那条**只补天勤**：切换表 → 主连 1d/1h/5m → 真实合约 →
        #     期权 → 复权，写 data_tq。天勤 15:15 之后当日 bar 就齐了，跑完
        #     即是完整的今天。
        #   - 17:00 那条补 Tushare 的三件事：期货日线 CSV、美股日线、期货衍生
        #     （期限结构 / IV）。Tushare 的当日日线要 15:40~16:10 才发布，
        #     摆在 15:30 只会白等或停在 T-1（实测 12-03：15:30 跑完 96 个 CSV
        #     全停 12-02，16:20 才查到当天）。17:00 时它早就有今天那一行了。
        # 以前是 15:30 只管 Tushare 衍生、15:50 另一条管天勤主连：同一件盘后
        # 任务拆两半，谁断了都只有一半新，用户得自己对着时间猜库到哪天了。
        self.lbl_auto = self._section("每日自动补充")
        lay.addWidget(self.lbl_auto)

        # 文字要短：勾选框不会自动换行，长于卡片宽度就被硬切（实拍 2026-12-03
        # 截到「真实合约 →」就没了）。完整顺序放 tooltip 和下面那行提示里。
        self.chk_auto = QCheckBox("每天 15:30 补天勤：主连日/时/5分→合约→EDB→期权")
        self.chk_auto.setToolTip(
            "到点只补**天勤**这一路，写 data_tq：\n"
            "　基本面 EDB → 期权（IV，只日线）→ 主力切换表 → 主连（日线 / 1 小时 / 5 分钟）→\n"
            "　真实合约（日线 / 1 小时 / 5 分钟，展期用）→ 复权因子。\n\n"
            "🔴 这一段**不看左边周期/真实合约/期权那几个勾**（用户 12-03 要求）：\n"
            "定时任务必须补全三个周期、真实合约、EDB 和期权。以前它跟着界面走，\n"
            "用户勾掉「真实合约」跑一次，展期族因子就整列「无数据」，日志却正常。\n\n"
            "为什么 15:30：日盘 15:00 收盘（国债 15:15），那时天勤的当日 bar 已经\n"
            "齐了，跑完就是完整的今天；收盘后的 EDB 读数也一并补到最新日。\n\n"
            "Tushare 的日线 / 期限结构 / 期权 IV **不在这条**，它排在下面那条日程：\n"
            "Tushare 的当日日线要 15:40~16:10 才发布，摆在 15:30 只会白等或停在昨天。\n\n"
            "区间下拉（近 1 天 / 近 1 周）对这条意味着「往前多补几天」：\n"
            "隔几天才开一次程序时选「近 1 周」。终点永远是**最新交易日**。"
        )
        lay.addWidget(self.chk_auto)

        row_auto = QHBoxLayout()
        row_auto.setSpacing(6)
        self.time_auto = QTimeEdit()
        self.time_auto.setDisplayFormat("HH:mm")
        self.time_auto.setTime(QTime(15, 30))
        self.time_auto.setToolTip(
            "默认 15:30。日盘 15:00 收盘（国债 15:15，股指 15:00），15:30 时\n"
            "商品当根 bar 已经齐了；国债那几根会等到 15:15 之后才完。\n"
            "定得比收盘早（如 14:50）也能跑：库里那根没走完的 bar 会照写并打标记，\n"
            "读取端（信号 / 回测 / 因子）会把它切掉，下一轮补数刷成完整值。\n"
            "所以不会再出现「设早了就等于少一根」这种事。"
        )
        row_auto.addWidget(self.time_auto)
        self.cb_auto_range = QComboBox()
        for key, label in (("1d", "近 1 天"), ("1w", "近 1 周")):
            self.cb_auto_range.addItem(label, key)
        self.cb_auto_range.setToolTip(
            "这条日程的**回溯天数**：近 1 天 = 只从库尾往前 3 天接上；\n"
            "近 1 周 = 主连从 7 天前、期权的链窗口也放宽到 7 天前。\n"
            "日常选「近 1 天」；隔几天才开一次程序就选「近 1 周」。"
        )
        row_auto.addWidget(self.cb_auto_range, 1)
        lay.addLayout(row_auto)

        self.chk_daily = QCheckBox("每天 17:00 补期货日线 + 衍生，美股走东方财富")
        self.chk_daily.setToolTip(
            "到点先补国内期货主力连续日线，再补**期货衍生**（真实合约期限结构 +\n"
            "期权 IV，写 data_futures_aux/），最后补美股日线 —— 美股**走东方财富**。\n\n"
            "为什么排在盘后：美东 16:00 收盘折成北京时间次日 04:00/05:00；而且\n"
            "Tushare 的期货当日日线 15:40~16:10 才发布 —— 放在它们之后，衍生数据\n"
            "靠日线的日期当交易日历才能跟着到最新日。\n\n"
            "为什么美股不用 Tushare：`us_daily` 实测只有 **5 次/天**，17:30 那轮\n"
            "连续 3 个标的全挂在「频率超频」上（2026-12-03 日志）。东财不限速，\n"
            "而且是后复权，与本地美股历史同口径。\n\n"
            "衍生数据原本在 15:30 那条（那时常常拿到的是昨天的日历，库尾永远差一天），\n"
            "12-03 挪到这里；15:30 那条只补天勤。跑完统一核对到**最新交易日**：期货\n"
            "Tushare 当日日线没发布、美股当日还没收完，都在 15 分钟预算内退避重试，\n"
            "只重下落后的那几个品种 / 标的。"
        )
        lay.addWidget(self.chk_daily)

        row_daily = QHBoxLayout()
        row_daily.setSpacing(6)
        self.time_daily = QTimeEdit()
        self.time_daily.setDisplayFormat("HH:mm")
        self.time_daily.setTime(QTime(17, 0))
        row_daily.addWidget(self.time_daily)
        self.cb_daily_range = QComboBox()
        for key, label in (("1d", "近 1 天"), ("1w", "近 1 周")):
            self.cb_daily_range.addItem(label, key)
        row_daily.addWidget(self.cb_daily_range, 1)
        lay.addLayout(row_daily)
        # 勾选文字里的时刻**跟着时刻框走**：写死 17:00 的话，用户改成 17:30 之后
        # 标签还写着 17:00，两处不一致，分不清哪个在生效（他盘上存的就是 17:30）。
        for _e in (self.time_auto, self.time_daily):
            _e.timeChanged.connect(self._sync_auto_labels)
        self._sync_auto_labels()

        # 基本面（EDB）现在有**两个入口**：上方宏观卡的「每天自动更新宏观 +
        # 基本面」（08:00 / 20:30）仍然跑；「每日自动补充」里 15:30 那条现在也
        # 一起补 EDB（用户 12-15 要求）。两边都是增量、重复跑无害；控件仍只留
        # 在顶部宏观卡那一处，不再各放一个开关。
        self.lbl_edb_hint = QLabel(
            "基本面（EDB）：15:30 的每日自动补充会一并更新；上方「每天自动更新"
            "宏观 + 基本面」也会在每天两个时刻各跑一遍。"
        )
        self.lbl_edb_hint.setObjectName("Hint")
        self.lbl_edb_hint.setWordWrap(True)
        self.lbl_edb_hint.setToolTip(
            "天勤 EDB 的 243 个基本面指标，写 data_tq/edb.duckdb（和行情库分开）。\n"
            "免费账户没有这个功能位，会直接跳过，行情不受影响。\n"
            "终点统一到最新交易日（收盘前退回上一交易日）。\n"
            "手动补：勾上天勤那张卡的「一并更新基本面（EDB…）」，再点「开始补充」。"
        )
        lay.addWidget(self.lbl_edb_hint)

        # 原来这里还有一条独立的「每天 15:50 从天勤补：切换表 → 主连 → 复权」。
        # 它和 15:30 那条做的是同一件事，谁先谁后全靠用户自己记时间。12-03 合并成
        # 一条：**15:30 只补天勤**（切换表 → 主连 → 真实合约 → 期权 → 复权），
        # Tushare 的日线/衍生挪到 17:00。切换表**只在这个 TqWorker 里刷**，
        # 所以搬过来而不是删掉。
        # 不写死时刻：时刻是可改的（盘上存的是 17:30），提示里写「17:00」就会
        # 和下面那行的时刻框对不上，用户分不清哪个在生效。
        self.lbl_tq_hint = QLabel(
            "天勤那条已并进上面那条：主连（日/时/5分）+ 真实合约 + EDB + 期权（日线）"
            "→ 复权因子，终点都是最新交易日；Tushare 的期货日线 / 衍生和美股在下面那条。"
        )
        self.lbl_tq_hint.setObjectName("Hint")
        self.lbl_tq_hint.setWordWrap(True)
        self.lbl_tq_hint.setToolTip(
            "切换表每轮都真刷（不认「今天算过」），换月发生在盘中也能当天修掉；\n"
            "主连固定补 1d + 1h + 5m（日线排第一，它刷新交易日历）。\n\n"
            "所有补数（手动 / 定时）起点可按区间不同，终点统一是**最新交易日**：\n"
            "天勤 K 线盘中补到当前这根，收盘后补到当天；日线类（Tushare / EDB）\n"
            "收盘前退回上一交易日、收盘后就是当天。\n\n"
            "当晚 21:00 起的夜盘归属下一个交易日，由次日这一轮一并补上；\n"
            "要在开盘前就有夜盘数据，把这条日程的时刻改到 08:50 左右即可。"
        )
        lay.addWidget(self.lbl_tq_hint)

        self.lbl_auto_hint = QLabel(
            "只在本程序开着时生效；到点如果正在更新，就等这一轮跑完再补。"
        )
        self.lbl_auto_hint.setObjectName("Hint")
        self.lbl_auto_hint.setWordWrap(True)
        lay.addWidget(self.lbl_auto_hint)

        lay.addStretch(1)
        # 成本那几行是按市场显隐的，而 `_build_form()` 里那次 `_sync_controls()`
        # 跑的时候它们还不存在。这里补一次，别等主窗口调 `set_market` 才对齐。
        self._sync_controls()
        return card

    def _build_stock_card(self) -> QWidget:
        """A 股股票库面板。

        和期货那张卡片的区别：A 股的数据源只有 Tushare（分钟线要天勤专业版），
        下载项是「整库五个接口」而不是「按区间补某个标的」，所以这里不摆区间
        下拉，摆的是**下载项勾选**和一份库现状。
        """
        card = QFrame()
        card.setObjectName("Card")
        card.setMinimumWidth(340)
        lay = QVBoxLayout(card)
        lay.setContentsMargins(12, 10, 12, 10)
        lay.setSpacing(7)

        lay.addWidget(self._section("A 股股票库"))
        self.lbl_stock_stats = QLabel("正在读取…")
        self.lbl_stock_stats.setObjectName("Hint")
        self.lbl_stock_stats.setWordWrap(True)
        lay.addWidget(self.lbl_stock_stats)

        lay.addWidget(self._section("下载项（Tushare）"))
        self.stock_checks: dict[str, QCheckBox] = {}
        for key, label in (("meta", "股票列表"), ("daily", "日线 + 复权因子"),
                           ("basic", "基本面（PE/PB/换手/市值）"),
                           ("moneyflow", "资金流"), ("concept", "概念板块")):
            cb = QCheckBox(label)
            cb.setChecked(key in ("meta", "daily", "basic", "moneyflow", "concept"))
            self.stock_checks[key] = cb
            lay.addWidget(cb)

        self.chk_stock_tq = QCheckBox("顺带下载天勤分钟线（1h / 5m，需专业版）")
        self.chk_stock_tq.setToolTip(
            "天勤的历史下载权限（tq_dl）只有专业版才有。免费账户走逐只接口，"
            "5000 多只股票跑一条 5m 是小时级，所以默认不勾。")
        lay.addWidget(self.chk_stock_tq)

        row = QHBoxLayout()
        row.setSpacing(8)
        self.btn_stock_run = QPushButton("更新数据")
        self.btn_stock_run.setObjectName("Primary")
        self.btn_stock_run.clicked.connect(self._start_stock)
        self.btn_stock_refresh = QPushButton("刷新统计")
        self.btn_stock_refresh.clicked.connect(self._refresh_stock_stats)
        row.addWidget(self.btn_stock_run, 1)
        row.addWidget(self.btn_stock_refresh, 0)
        lay.addLayout(row)

        self.prog_stock = QProgressBar()
        self.prog_stock.setTextVisible(False)
        self.prog_stock.setFixedHeight(6)
        self.prog_stock.setVisible(False)
        lay.addWidget(self.prog_stock)

        self.lbl_stock_msg = QLabel("")
        self.lbl_stock_msg.setObjectName("Hint")
        self.lbl_stock_msg.setWordWrap(True)
        lay.addWidget(self.lbl_stock_msg)

        lay.addStretch(1)
        return card

    def _sync_stock_card(self) -> None:
        """按市场切换左栏。A 股用股票面板，其余用期货/美股那张。"""
        stock = self.market == "cn_stock"
        if hasattr(self, "stock_card"):
            self.stock_card.setVisible(stock)
            self.form_card.setVisible(not stock)
        if stock:
            self._refresh_stock_stats()

    def _refresh_stock_stats(self) -> None:
        if not hasattr(self, "lbl_stock_stats"):
            return
        try:
            from ttrade import stockdl as DL

            self.lbl_stock_stats.setText(DL.stats_text())
        except Exception as exc:  # noqa: BLE001
            self.lbl_stock_stats.setText(f"读取失败：{type(exc).__name__}: {exc}")

    def _start_stock(self) -> None:
        if self.busy():
            self._log("还有任务在跑，先等它结束或点「取消」")
            return
        parts = [k for k, cb in self.stock_checks.items() if cb.isChecked()]
        want_tq = self.chk_stock_tq.isChecked()
        if not parts and not want_tq:
            self._log("先勾至少一个下载项")
            return

        self._log("—— 开始更新 A 股股票库")
        self.btn_stock_run.setEnabled(False)
        self.prog_stock.setVisible(True)
        self.prog_stock.setRange(0, 0)
        self.lbl_stock_msg.setText("准备中…")

        if parts:
            worker = StockWorker(parts)
            thread = QThread(self)
            worker.moveToThread(thread)
            thread.started.connect(worker.run)
            worker.progress.connect(self._on_stock_progress)
            worker.done.connect(self._on_stock_done)
            worker.failed.connect(self._on_update_failed)
            worker.failed.connect(thread.quit)
            thread.finished.connect(worker.deleteLater)
            thread.finished.connect(thread.deleteLater)
            thread.finished.connect(self._on_thread_done)
            self._upd_worker, self._upd_thread = worker, thread
            thread.start()
            self._stock_pending_tq = want_tq
            return
        self._stock_pending_tq = False
        self._start_stock_tq()

    def _start_stock_tq(self) -> None:
        periods = ["1h", "5m"]
        self._log("—— 开始下载天勤分钟线（1h / 5m）")
        worker = StockTqWorker(periods)
        thread = QThread(self)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.progress.connect(self._on_stock_progress)
        worker.done.connect(self._on_tq_done)
        worker.failed.connect(self._on_update_failed)
        worker.failed.connect(thread.quit)
        thread.finished.connect(worker.deleteLater)
        thread.finished.connect(thread.deleteLater)
        thread.finished.connect(self._on_thread_done)
        self._tq_worker, self._tq_thread = worker, thread
        thread.start()

    def _on_stock_progress(self, done: int, total: int, msg: str) -> None:
        if total > 0:
            self.prog_stock.setRange(0, total)
            self.prog_stock.setValue(done)
        self.lbl_stock_msg.setText(msg)

    def _on_stock_done(self, res) -> None:
        from ttrade import stockdl as DL

        label = dict(DL.PARTS)
        for key, st in (res or {}).items():
            errs = (st or {}).get("errors") or []
            self._log(f"{label.get(key, key)}：{(st or {}).get('rows', 0):,} 行"
                      + (f"，错误：{errs[0]}" if errs else ""))
        self._refresh_stock_stats()
        if getattr(self, "_stock_pending_tq", False):
            self._stock_pending_tq = False
            self._start_stock_tq()
            return
        self.prog_stock.setVisible(False)
        self.lbl_stock_msg.setText("Tushare 部分已完成")
        self.btn_stock_run.setEnabled(True)
        self.data_changed.emit("cn_stock")

    def _build_log(self) -> QWidget:
        card = QFrame()
        card.setObjectName("Card")
        # 定一个下限就够：日志只用来扫几行进度，宽度给到 300 已经能看全
        # 「品种 12/78 已补 340 根」这种行。剩下由布局等分，不再吃满右半边。
        card.setMinimumWidth(300)
        lay = QVBoxLayout(card)
        lay.setContentsMargins(12, 10, 12, 10)
        lay.setSpacing(6)

        head = QHBoxLayout()
        head.setSpacing(8)
        head.addWidget(self._section("日志"))
        head.addStretch(1)
        self.btn_log_dir = QPushButton("打开目录")
        self.btn_log_dir.setToolTip(
            "日志按四类分文件落在用户目录 logs/ 下：\n"
            "trade_YYYYMMDD.log 交易 / system_… 系统 / monitor_… 监测 / error_… 错误\n"
            "（穿透式登录留痕另有 ctp_login_audit.log，可直接发给期货公司）")
        self.btn_log_dir.clicked.connect(self._open_log_dir)
        head.addWidget(self.btn_log_dir)
        lay.addLayout(head)

        # 四类筛选（3.3.5：交易 / 系统运行 / 监测 / 错误提示 各要能截）
        self._log_filter: dict[str, QCheckBox] = {}
        flt = QHBoxLayout()
        flt.setSpacing(10)
        for kind, label in (("trade", "交易"), ("system", "系统"),
                            ("monitor", "监测"), ("error", "错误")):
            cb = QCheckBox(label)
            cb.setChecked(True)
            cb.setToolTip({
                "trade": "报单 / 撤单 / 成交",
                "system": "启动、补数据进度、停止等运行记录",
                "monitor": "连接 / 断开 / 重连 / 认证 / 结算 / 阈值触发",
                "error": "柜台拒单原因、认证失败、网络错误",
            }[kind])
            cb.toggled.connect(self._redraw_log)
            self._log_filter[kind] = cb
            flt.addWidget(cb)
        flt.addStretch(1)
        lay.addLayout(flt)

        self.txt_log = QPlainTextEdit()
        self.txt_log.setReadOnly(True)
        self.txt_log.setStyleSheet(
            "font-family: Consolas, 'Courier New', monospace; font-size: 11px;"
            "background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 6px;"
        )
        lay.addWidget(self.txt_log, 1)
        # 上次的留痕带出来：中信要的是「能查到的历史」，重开界面也该看得见
        try:
            from ttrade import eventlog

            self._log_rows: list[tuple[str, str]] = list(eventlog.tail(None, 200))
        except Exception:                    # noqa: BLE001
            self._log_rows = []
        self._redraw_log()
        return card

    def _open_log_dir(self) -> None:
        try:
            from ttrade import eventlog

            os.startfile(eventlog.log_dir())      # noqa: S606 - Windows 打开资源管理器
        except Exception as exc:                  # noqa: BLE001
            self._log(f"打不开日志目录：{exc}")

    def _kind_on(self, kind: str) -> bool:
        cb = getattr(self, "_log_filter", {}).get(kind)
        return True if cb is None else bool(cb.isChecked())

    def _redraw_log(self) -> None:
        """按勾选重画。切换筛选才走这里，平时只追加（不重绘 800 行）。"""
        if not hasattr(self, "txt_log"):
            return
        self.txt_log.clear()
        for kind, line in getattr(self, "_log_rows", []):
            if self._kind_on(kind):
                self.txt_log.appendPlainText(line)

    def _append_log(self, kind: str, line: str) -> None:
        if not hasattr(self, "txt_log"):
            return
        rows = getattr(self, "_log_rows", None)
        if rows is None:
            rows = self._log_rows = []
        rows.append((kind, line))
        if len(rows) > 800:                       # 只留最近 800 行
            del rows[:200]
        if self._kind_on(kind):
            self.txt_log.appendPlainText(line)

    # ---- 联动 ----

    def _source(self) -> str:
        return self.cb_source.currentData() or SRC_TUSHARE

    def _sync_db_label(self) -> None:
        """把「现在读的是哪个天勤库」写到界面上。

        三种状态说清楚，不然用户会以为功能坏了：完整库 11GB 有真实合约的分钟明细；
        随包轻量库 270MB 只有主连（外加真实合约的日线）；一个都没有时 5m/1h 用不了。
        """
        try:
            from ttrade import tqstore as S

            kind = S.source()
            if kind == "none":
                self.lbl_db.setText("天勤库：未安装 —— 5m / 1h 周期不可用")
                self.lbl_db.setStyleSheet("color: #b45309;")
                return
            st = S.stats()
            mb = float(st.get("size_mb") or 0)
            size = f"{mb / 1024:.1f} GB" if mb >= 1024 else f"{mb:.0f} MB"
            if kind == "lite":
                self.lbl_db.setText(
                    f"天勤库：随包轻量库 · {size}\n"
                    "主连 5m / 1h / 日线 + 真实合约日线。要真实合约的 5m/1h 明细，"
                    "需要另外下载完整库（约 11 GB）。"
                )
                self.lbl_db.setStyleSheet("color: #b45309;")
            else:
                self.lbl_db.setText(
                    f"天勤库：完整库 · {size} · 含真实合约 5m / 1h 明细"
                )
                self.lbl_db.setStyleSheet("color: #15803d;")
        except Exception as exc:  # noqa: BLE001
            self.lbl_db.setText(f"天勤库：读取失败（{type(exc).__name__}: {exc}）")
            self.lbl_db.setStyleSheet("color: #b91c1c;")

    # ---- 账号 / 密钥 ----

    def _sync_cred_labels(self) -> None:
        """把「有没有凭据」写在界面上。

        以前只能看日志里那句「未找到 Tushare token」，或者跑一次才知道缺。
        现在启动时就说清楚，而且区分「文件里配的」和「环境变量给的」——
        环境变量优先级最高，用户改完文件发现没生效，多半是环境变量盖着。
        """
        if not hasattr(self, "lbl_token"):
            return
        from ttrade import futures as FU

        env = os.environ.get(FU.TOKEN_ENV, "").strip()
        try:
            tok = FU.read_token()
        except Exception:  # noqa: BLE001
            tok = ""
        if env:
            self.lbl_token.setText(
                f"Tushare token：已配置（环境变量 {FU.TOKEN_ENV}，…{env[-4:]}）"
            )
            self.lbl_token.setStyleSheet("color: #15803d;")
        elif tok:
            self.lbl_token.setText(f"Tushare token：已配置（…{tok[-4:]}）")
            self.lbl_token.setStyleSheet("color: #15803d;")
        else:
            self.lbl_token.setText("Tushare token：未配置（日线 / 美股 / A 股都下不了）")
            self.lbl_token.setStyleSheet("color: #b45309;")

        from ttrade import tqsdk_symbols as TS

        env_u = os.environ.get("TQ_USER", "").strip()
        try:
            user, _pwd = TS.read_account()
        except Exception:  # noqa: BLE001
            user = ""
        if env_u:
            self.lbl_tq_acct.setText(f"天勤账号：{env_u}（环境变量 TQ_USER）")
            self.lbl_tq_acct.setStyleSheet("color: #15803d;")
        elif user:
            self.lbl_tq_acct.setText(f"天勤账号：{user}")
            self.lbl_tq_acct.setStyleSheet("color: #15803d;")
        else:
            self.lbl_tq_acct.setText("天勤账号：未配置（分钟线 / 实时行情下不了）")
            self.lbl_tq_acct.setStyleSheet("color: #b45309;")

    def _open_token_dialog(self) -> None:
        from ttrade import futures as FU

        try:
            cur = FU.read_token()
        except Exception:  # noqa: BLE001
            cur = ""
        dlg = _CredDialog(
            "配置 Tushare token",
            [("token", "Token", "粘贴 tushare.pro 用户页里的 token", True)],
            hint=(
                "写入：%s\n"
                "获取地址：https://tushare.pro/user/token\n"
                "如果设了环境变量 %s，它会盖掉这里的值。"
                % (FU.token_path(), FU.TOKEN_ENV)
            ),
            parent=self,
        )
        dlg.set_values({"token": cur})
        if dlg.exec() != QDialog.Accepted:
            return
        tok = dlg.values().get("token", "")
        try:
            path = FU.save_token(tok)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self, "保存失败", f"{type(exc).__name__}: {exc}")
            return
        self._sync_cred_labels()
        self._log(f"—— Tushare token 已保存到 {path}")
        self._log("下一轮下载会用新的 token；已经在跑的不会换。")

    def _open_tq_account_dialog(self) -> None:
        from ttrade import tqsdk_symbols as TS

        try:
            user, pwd = TS.read_account()
        except Exception:  # noqa: BLE001
            user, pwd = "", ""
        dlg = _CredDialog(
            "配置天勤行情账号",
            [("user", "用户名", "快期 / 天勤账号", False),
             ("pass", "密码", "", True)],
            hint=(
                "写入：%s（明文两行；类 Unix 下权限 600）\n"
                "这是天勤（快期）的行情账号，不是 Tushare 的。\n"
                "分钟线下载、真实合约、EDB、期权、实时行情都用它。\n"
                "19:00–19:30 是天勤运维窗口，这段时间会自动等待。"
                % TS.account_path()
            ),
            parent=self,
        )
        dlg.set_values({"user": user, "pass": pwd})
        if dlg.exec() != QDialog.Accepted:
            return
        vals = dlg.values()
        try:
            path = TS.save_account(vals.get("user", ""), vals.get("pass", ""))
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self, "保存失败", f"{type(exc).__name__}: {exc}")
            return
        self._sync_cred_labels()
        self._log(f"—— 天勤账号已保存到 {path}")
        self._log("下一轮下载会用新账号；已经在跑的不会换。")

    def _sync_opt_label(self) -> None:
        """期权那一行的文案。

        期权**只有日线**（`TQ_OPT_PERIODS`），不再跟着周期下拉变 —— 以前选 5m
        时这里会写「5m 只有中金所 IO / MO / HO」，然后真去补 5m 期权，别的品种
        一条都补不到。文案直接写死，省得再被周期牵着走。
        """
        if not hasattr(self, "chk_tq_options"):
            return
        self.chk_tq_options.setText("一并更新期权（隐含波动率，只补日线）")

    def _checked_periods(self) -> list[str]:
        """勾了哪几个源周期，**顺序固定 1d → 1h → 5m**。

        顺序不能跟着点击顺序走：日线必须先补（它刷新交易日历，后面 1h/5m 的
        对账按新日历算）。一个都没勾时返回空列表，由 `_start_tq` 拒绝启动 ——
        退回「全都补」会让「我明明只勾了 5m」变成跑了三个小时，比报错更糟。
        """
        if not hasattr(self, "chk_periods"):
            return list(TQ_SOURCE_PERIODS)
        return [p for p in TQ_SOURCE_PERIODS
                if self.chk_periods.get(p) is not None
                and self.chk_periods[p].isChecked()]

    def _sync_period_hint(self, *_args) -> None:
        """周期勾选旁边的实时提示：没勾日线 / 一个都没勾都要说清后果。"""
        if not hasattr(self, "lbl_period_hint") or not hasattr(self, "chk_periods"):
            return
        got = self._checked_periods()
        if not got:
            text = "⚠ 一个周期都没勾，点「开始补充」不会启动。"
        elif "1d" not in got:
            text = ("⚠ 没勾日线：交易日历（从 1d 表推）不会往后走，缺天检测和"
                    "策略端的缺口闸会失灵；分钟线少了哪一天也看不出来。")
        else:
            text = ""
        self.lbl_period_hint.setText(text)
        self.lbl_period_hint.setVisible(bool(text))

    def _on_resample_mode(self, _idx: int = 0) -> None:
        """切换 15m/30m/2h/4h 的合成方式。**下次启动生效**。

        不就地重算：已加载的帧、正在跑的策略、回测缓存全都指向旧边界，只换
        `load_main` 的返回值会让同一个页面里「老的 K 线 + 新的 K 线」并存
        —— 那比慢一拍危险得多。
        """
        mode = self.cb_resample.currentData()
        if not mode:
            return
        if mode == tqdata.resample_mode():
            return
        ok = tqdata.set_resample_mode(str(mode))
        self._log("合成方式已保存为「%s」，**重启 ChanQuant 后生效**（已加载的 K 线"
                  "和正在跑的策略不会回头重算）。" % tqdata.RESAMPLE_MODES.get(str(mode), mode)
                  if ok else "合成方式没写进配置（目录不可写？），这次变更不算数。")

    def _on_live_days(self, _idx: int = 0) -> None:
        """实时段补几天。**下次启动生效** —— 已经订好的序列不会自己重订。"""
        d = self.cb_live_days.currentData()
        if not d:
            return
        if int(d) == barclock.live_days():
            return
        ok = barclock.set_live_days(int(d))
        self._log(("实时补数天数已保存为 %s 个交易日，**重启 ChanQuant 后生效**"
                   "（已经订好的行情序列不会自己重订）。" % d)
                  if ok else "实时补数天数没写进配置（目录不可写？），这次变更不算数。")

    def _sync_controls(self, *_args) -> None:
        """按数据源 + 市场切换可见性。"""
        if not hasattr(self, "cb_upd_range"):
            return
        tq = self._source() == SRC_TQ
        is_us = self.market == "us"

        # 天勤通道只有国内期货。美股下选到它就切回去，不把下拉项置灰 ——
        # 置灰要靠 `QComboBox.model().item()`，那是对 QStandardItemModel 的
        # 实现细节下手，换掉默认模型就崩
        if tq and is_us:
            self._log("天勤通道只有国内期货，当前是美股，已切回 Tushare。")
            i = self.cb_source.findData(SRC_TUSHARE)
            if i >= 0:
                self.cb_source.blockSignals(True)
                self.cb_source.setCurrentIndex(i)
                self.cb_source.blockSignals(False)
            tq = False

        # 周期 / 回溯区间 / 真实合约都属于天勤那一路；Tushare 只有日线，
        # 只显示它自己的「区间」。
        self.lbl_sec_period.setVisible(tq)
        if hasattr(self, "chk_periods"):     # 构造顺序靠后，早调用时还没有它
            for _cb in self.chk_periods.values():
                _cb.setVisible(tq)
            self._sync_period_hint()
            # 提示语只在周期勾可见时才有意义（Tushare 通道没有周期可选）
            if not tq:
                self.lbl_period_hint.setVisible(False)
            # 合成方式 / 实时补数天数现在住在按钮下方、同一张卡里，仍然只对
            # 天勤那一路有意义（都是天勤口径的读取端设置）
            self.lbl_sec_resample.setVisible(tq)
            self.cb_resample.setVisible(tq)
            self.cb_live_days.setVisible(tq)
        self.cb_upd_range.setVisible(not tq)
        self.cb_tq_range.setVisible(tq)
        self.chk_tq_contracts.setVisible(tq)
        self.chk_tq_edb.setVisible(tq)
        self.chk_tq_options.setVisible(tq)
        self._sync_opt_label()
        self.cb_upd_source.setVisible(not tq and is_us)
        self.cb_upd_rate.setVisible(not tq and is_us)
        self.lbl_upd_src.setVisible(not tq and not is_us)
        for w in (self.lbl_upd_aux, self.chk_upd_contracts, self.chk_upd_options):
            w.setVisible(not tq and not is_us)
        # 成本 / 品种信息只对国内期货有意义：美股没有交易所手续费、没有最小
        # 变动价位、也没有保证金这一说；A 股那套回测口径里也没有这些项。
        # 这三块现在住在右边那张参数卡里，藏起来之后那张卡只剩定时补充。
        if hasattr(self, "lbl_cost"):
            show_cost = self.market == "cn"
            for w in (self.lbl_cost, self.cb_cost, self.btn_cost, self.btn_sym,
                      self.lbl_cost_hint):
                w.setVisible(show_cost)

        if self.busy():
            return
        self.btn_update.setEnabled(True)

    # ---- 交易成本 / 品种信息 ----

    def _fill_cost_combo(self) -> None:
        from ttrade import costs

        self.cb_cost.blockSignals(True)
        self.cb_cost.clear()
        # 用 `load()` 而不是 `PROFILES`：用户改过跳数之后，下拉里的说明要跟着变
        for key, p in costs.load()["profiles"].items():
            self.cb_cost.addItem(p["label"], key)
            self.cb_cost.setItemData(self.cb_cost.count() - 1,
                                     costs.short_text(p), Qt.ToolTipRole)
        i = self.cb_cost.findData(costs.current())
        self.cb_cost.setCurrentIndex(max(i, 0))
        self.cb_cost.blockSignals(False)
        self._sync_cost_hint()

    def _sync_cost_hint(self) -> None:
        from ttrade import costs

        if not hasattr(self, "lbl_cost_hint"):
            return
        p = costs.profile(self.cb_cost.currentData() or None)
        self.lbl_cost_hint.setText(
            f"当前用「{p['label']}」：{costs.short_text(p)}。"
            "tick、手续费、保证金在「品种信息」里改。"
        )

    def _on_cost_pick(self, *_a) -> None:
        from ttrade import costs

        costs.set_current(self.cb_cost.currentData() or "")
        self._sync_cost_hint()
        # 只通知「成本变了」，不冒充「数据变了」—— 后者会让主窗口重建 DataStore、
        # 清掉所有行情缓存，为了换个成本档位重读几十万根 K 线不值
        self.cost_changed.emit()

    def _open_cost_dialog(self) -> None:
        from gui.info_dialogs import CostDialog

        if CostDialog(self).exec():
            self._fill_cost_combo()
            self.cost_changed.emit()

    def _symbol_items(self) -> list[dict]:
        """期货品种清单。取本地清单；清单缺了就退到扫描 CSV。"""
        try:
            from ttrade.futures import list_local

            rows = list_local(self.market_dir)
        except Exception:  # noqa: BLE001
            rows = []
        if rows:
            return rows
        out = []
        try:
            for fn in sorted(os.listdir(self.market_dir)):
                if not fn.endswith(".csv") or fn.startswith("_"):
                    continue
                stem = fn[:-4]
                sym, _, ex = stem.rpartition("_")
                if not sym or not ex:
                    continue
                out.append({"symbol": sym, "exchange": ex, "name": ""})
        except OSError:
            pass
        return out

    def _open_symbol_dialog(self) -> None:
        from gui.info_dialogs import SymbolInfoDialog

        items = self._symbol_items()
        if not items:
            QMessageBox.information(
                self, "没有品种",
                "这个市场还没有本地品种清单。先把日线补一遍再来维护品种信息。",
            )
            return
        dlg = SymbolInfoDialog(items, self.market_dir, self)
        dlg.exec()
        # 改完 tick / 乘数 / 保证金，回测口径就变了，让主窗口重算一次
        self.cost_changed.emit()


    # ---- 执行 ----

    def _log(self, text: str) -> None:
        # 构造过程中也可能走到这里（`_sync_controls` 在 `_build_form` 末尾就会被调
        # 一次，那时最右栏的日志控件还没建）。写不进去就静默丢掉 —— 为了「天勤在
        # 美股下不可用」这一句话把启动搞崩，不值。
        #
        # 归到「系统」类：这里是补数据进度这类运行记录，和柜台事件同框但可筛掉。
        if not hasattr(self, "txt_log"):
            return
        self._append_log("system", text)

    # ---- 每日定时补充 ----

    AUTO_FILE = "auto_update.json"
    #: 「15:30 只天勤 / Tushare 挪 17:00」这次拆分的一次性迁移标记（存在同一个
    #: json 里）。没有它就无法区分「老配置（15:30 顺带跑 Tushare）」和「用户
    #: 亲手把 daily 关掉了」。
    MIGRATE_SPLIT = "split_2026_12_03"

    def _auto_path(self) -> str:
        from ttrade.paths import user_dir

        return os.path.join(user_dir(), self.AUTO_FILE)

    def _apply_auto_cfg(self) -> None:
        """把存下来的定时设置灌回控件，并把改动接上保存。

        老版本只有一条日程，存的是扁平结构（`enabled` / `time` / `range` /
        `last`）。读到这种就直接当成 `aux` 那条，别让升级过的用户发现自己
        的定时设置丢了。
        """
        cfg: dict = {}
        try:
            with open(self._auto_path(), encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict):
                cfg = d
        except Exception:  # noqa: BLE001
            pass
        if "aux" not in cfg and ("enabled" in cfg or "time" in cfg):
            cfg = {"aux": cfg}
        # 🔴 一次性迁移（2026-12-03）：15:30 那条以前**同时**跑天勤和 Tushare
        # （A 股 + 美股日线）。现在 Tushare 全挪到 17:00 那条，如果 `daily` 是关着
        # 的，等于把用户唯一一条 Tushare 自动补数删掉了 —— 而他机器上正是关着的
        # （`daily.enabled=false`，96 个 CSV 停在 T-1 就有这个原因）。
        # 所以迁移时把它打开，并清掉 token 让今天这轮就生效。
        # 用配置里自己的键记「迁移过了」，不写死版本号。
        if not cfg.get(self.MIGRATE_SPLIT):
            _d = dict(cfg.get("daily") or {})
            if not _d.get("enabled"):
                _d["enabled"] = True
                _d["last"] = ""
                cfg["daily"] = _d
                self._migrated_daily = True
            cfg[self.MIGRATE_SPLIT] = True
        # 合并前的两条日程（`macro` 08:00 / `edb` 15:45）→ 现在是一条。任一开着
        # 就继续开着，别让用户升级完发现「本来每天补基本面，现在悄悄不补了」。
        legacy_edb = cfg.get("edb") or {}
        # 同理：原来的「每天 15:50 天勤（切换表 → 主连 → 复权）」已并入 15:30
        # 那条（现只跑天勤，Tushare 在 17:00）。老的 `tq` 开着就保持开着 ——
        # 直接删掉这条日程会让用户的盘后补数从「每天两次」变成「每天一次」，
        # 而且切换表从此没人刷。
        legacy_tq = cfg.get("tq") or {}
        self._auto_last = {}
        for job in self._auto_jobs():
            one = dict(cfg.get(job["key"]) or {})
            if job["key"] == "aux" and legacy_tq:
                if legacy_tq.get("enabled"):
                    one["enabled"] = True
                if not one.get("time"):
                    one["time"] = legacy_tq.get("time")
                # **清掉上次 token**：老 `aux` 今天 15:30 已经跑过（只跑了 Tushare
                # 那一半），老 `tq` 还停在昨天。合并成一条之后，今天这一轮其实
                # 还缺天勤那半段 —— 留着 token 会让升级当天整轮跳过，库尾继续
                # 停在 T-1，看着像「合并把天勤补数弄丢了」。两个任务都是增量的，
                # 多跑一轮只是多几秒，漏一天要等明天。
                one["last"] = ""
            if job["key"] == "macro":
                if legacy_edb.get("enabled"):
                    one["enabled"] = True
                # `v` 是「这条日程已经是合并后的结构」的标记。没有它的（老配置：
                # 宏观 08:00 + EDB 15:45 两条）一律套新默认 **08:45 / 20:45** ——
                # 用户 11-17 定的就是这两点，继承老值等于没改。
                if int(one.get("v") or 1) < 2:
                    one.pop("time", None)
                    one.pop("time2", None)
                    # 老的 `last` 只有日期（分不出是哪一场跑的），清掉：升级后的
                    # 第一场照常跑一次。两个任务都是增量的，重复跑没有副作用，
                    # 而漏掉一整天要等明天。
                    one["last"] = ""
            self._auto_last[job["key"]] = str(one.get("last") or "")
            job["chk"].setChecked(bool(one.get("enabled", False)))
            for edit, raw in zip(job["times"], (one.get("time"), one.get("time2"))):
                t = QTime.fromString(str(raw or ""), "HH:mm")
                if t.isValid():
                    edit.setTime(t)
            # 宏观那条没有区间下拉（`range` 是 None），别对它调 findData
            if job.get("range") is not None:
                i = job["range"].findData(one.get("range") or "1d")
                if i >= 0:
                    job["range"].setCurrentIndex(i)
        # 全部灌完值再接线。边灌边接会出事：第一条日程的 `setChecked` 就会触发
        # `_save_auto_cfg`，而那时后面的日程还是默认值（未勾选），一次「打开
        # 程序」就把它们的勾选状态按默认值写回磁盘 —— 下次启动定时任务就丢了。
        for job in self._auto_jobs():
            job["chk"].toggled.connect(self._save_auto_cfg)
            for edit in job["times"]:
                edit.timeChanged.connect(self._save_auto_cfg)
            if job.get("range") is not None:
                job["range"].currentIndexChanged.connect(self._save_auto_cfg)
        # 结构迁移（macro + edb 合成一条、多个时刻）之后立刻落盘：不然磁盘上还是
        # 老结构，界面显示的和文件里存的对不上 —— 自检那条「界面 = 存盘」直接红，
        # 而且下次启动又会按老值覆盖回来。
        self._save_auto_cfg()
        if self._migrated_daily:
            self._log(
                "定时补充已按新口径拆开：15:30 那条只补天勤，Tushare 日线 + 衍生"
                "挪到 17:00 那条。**17:00 这条原本是关着的，已替你打开**"
                "（老版本 15:30 那条顺带跑 Tushare，关掉就等于没人补当日日线了）。"
                "不想要就在上面把它取消勾选。")

    def _save_auto_cfg(self, *_args) -> None:
        cfg = {}
        for job in self._auto_jobs():
            times = [e.time().toString("HH:mm") for e in job["times"]]
            one = {
                "enabled": job["chk"].isChecked(),
                # 第一个时刻沿用老键 `time`（老版本读得回来），第二个新加 `time2`
                "time": times[0],
                "range": (job["range"].currentData() or "1d")
                          if job.get("range") is not None else None,
                "last": self._auto_last.get(job["key"], ""),
            }
            if len(times) > 1:
                one["time2"] = times[1]
            if job["key"] == "macro":
                one["v"] = 2        # 已经是合并后的双时刻结构，迁移别再套默认
            cfg[job["key"]] = one
        # 迁移标记必须留着：`_apply_auto_cfg` 靠它判「这段迁移跑过了」。丢了的话，
        # 用户把 `daily` 关掉之后，下次启动又被「怕删掉他唯一的 Tushare 补数」
        # 这个理由打开 —— 那就成了抢方向盘。
        cfg[self.MIGRATE_SPLIT] = True
        try:
            path = self._auto_path()
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(cfg, f, ensure_ascii=False, indent=1)
            os.replace(tmp, path)
        except Exception:  # noqa: BLE001
            pass

    def _check_auto(self) -> None:
        """每 30 秒看一眼：到点、这个时段还没跑过、手上没活儿，就补一次。

        日期存盘而不是只放内存：半夜跑过一次之后用户重启程序，不该再补一遍。

        **一条日程可以有两个时刻**（宏观 + 基本面那条：08:45 与 20:45）。判据因此
        不是「今天跑过了」，而是「**今天这个时刻**跑过了」—— 存的 token 是
        `2026-11-17@20:45`。老配置里只有日期（`2026-11-17`）的，当作今天所有时刻
        都跑过，升级当天不重复补。

        三条日程（天勤 15:30 / 日线 + 期货衍生 17:00 / 宏观 + 基本面 08:45·20:45）
        共用这一个心跳，但各自记各自的 token —— 15:30 的天勤补完不该让 17:00
        的日线任务也跟着认为今天跑完了（Tushare 那条要等到发行日线才收尾）。
        天勤那条原本是第四条日程，12-03 并进 15:30 的 `chain`，令牌还记在 `aux` 名下。
        """
        from datetime import date

        today = date.today().isoformat()
        now = QTime.currentTime()
        for job in self._auto_jobs():
            if not job["chk"].isChecked():
                continue
            token = due_slot([e.time().toString("HH:mm") for e in job["times"]],
                             now.toString("HH:mm"),
                             self._auto_last.get(job["key"], ""), today)
            if token is None:
                continue
            if self.busy():
                return          # 正在更新，下一个 30 秒再看（几条都不抢）
            self._auto_last[job["key"]] = token
            self._save_auto_cfg()
            self._log(
                f"—— 定时补充开始：{job['label']}"
                f"（{token.split('@')[-1]}）"
            )
            if job.get("macro"):
                # 宏观不是「补某个市场的 CSV」，是抓序列写 edb.duckdb，走自己的
                # worker；不进 `_auto_queue`，否则 `_on_thread_done` 会去起下一个
                # 市场，把 `_start_auto_next()` 里的 UpdateWorker 也拉起来。
                #
                # 合并进来的基本面（EDB）排在宏观之后串行跑（见 `chain`）：两者
                # 都要连天勤/网络，并发只会互相抢，而 EDB 只要几秒。
                self._auto_chain = list(job.get("chain") or [])
                self._start_macro(auto=True)
            else:
                self._start_auto(job["key"])
            return              # 一次只起一条，另一条等下一轮心跳

    def _auto_jobs(self) -> list[dict]:
        """三条日程的控件与目标市场。

        `markets` 是这条日程要跑的市场，按顺序跑（现在只有期货）；`sources` 给
        每个市场配行情源，没配的按 Tushare。美股不在 `markets` 里 —— 它是链上的
        `us_em` 步骤（见下）。

        `times` 是**一条日程可以有的多个时刻**。只有宏观 + 基本面那条是两个
        （08:45 / 20:45），其余一个。两个时刻各跑一整轮，不是「早上跑一个、
        晚上跑另一个」。

        宏观 + 基本面那条是**两种活**合在一条日程里（用户 11-17 17:01 要求）：
        数据都是抓一批序列写 `edb.duckdb`，一个十几秒、一个几秒，各占一条日程
        只是让界面更乱。标 `macro: True` + `edb: True`，`chain: ["edb"]` 表示
        宏观跑完接着跑 EDB（串行，别两条线程同时抢天勤会话）。
        `range` 显式置 None：它们没有「近 1 天/1 周」的概念，增量范围由各自的
        `update()` 按库里最后一天算。

        **15:30 那条只补天勤**（用户 2026-12-03 16:49 明确）：`chain: ["tq"]` ——
        切换表 → 主连 1d/1h/5m → 真实合约 → 期权 → 复权，写 data_tq；**不碰
        Tushare**（CSV 与衍生数据都归 17:00 那条）。

        为什么能这么切：天勤 15:15 之后当日 bar 就齐了，改完立刻能补到今天；
        Tushare 的当日日线要等到 15:40~16:10 才发布，摆在 15:30 只会白等或者
        停在 T-1（见 `updater.WAIT_TODAY_SEC` 的实测）。17:00 时它早就有当天
        的行了，`wait_today` 在那里基本不会真的等。

        原来那条独立的「每天 15:50 天勤」已删除；切换表只有 `TqWorker` 会刷，
        所以是**并进来**而不是删掉。Tushare 的衍生数据（期限结构 / IV）也从
        15:30 挪到 17:00 那条（`aux: True`）—— 少了它展期族 / IV 因子整列
        「无数据」，所以不能跟着 15:30 一起砍掉。
        """
        return [
            {"key": "aux", "label": "天勤行情（切换表 + 主连 + 真实合约 + EDB + 期权 + 复权）",
             "chk": self.chk_auto, "times": [self.time_auto],
             "range": self.cb_auto_range, "markets": [],
             "aux": False, "chain": ["tq"]},
            {"key": "daily", "label": "日线（期货）+ 期货衍生 + 美股（东方财富）",
             "chk": self.chk_daily, "times": [self.time_daily],
             "range": self.cb_daily_range, "markets": ["cn"], "aux": True,
             "wait_today": True,
             # 美股放在链末尾、**走东方财富**：Tushare 的 `us_daily` 实测只有
             # 5 次/天，17:30 那轮连续 3 个标的全挂（日志里 us_daily 超频），
             # 而这条日程要能天天跑完。东财是后复权，与本地历史同口径。
             "chain": ["us_em"], "sources": {"us": updater.SOURCE_EASTMONEY}},
            {"key": "macro", "label": "宏观因子 + 基本面（EDB）",
             "chk": self.chk_macro_auto,
             "times": [self.time_macro_auto, self.time_macro_auto2],
             "range": None, "macro": True, "edb": True, "chain": ["edb"]},
        ]

    def _start_auto(self, key: str) -> None:
        """定时任务入口：把这条日程要跑的市场排进队列，逐个起。

        和手动更新走同一个 `UpdateWorker`，区别只有两个：市场按日程钉死、
        失败不弹模态框（半夜没人点确定，弹窗会一直挂着）。
        """
        job = next((j for j in self._auto_jobs() if j["key"] == key), None)
        if job is None:
            return
        self._auto_run = True
        self._auto_key = key
        self._auto_queue = list(job["markets"])
        self._auto_src = dict(job.get("sources") or {})
        self._auto_range = job["range"].currentData() or "1d"
        self._auto_aux = bool(job["aux"])
        self._auto_wait = bool(job.get("wait_today"))
        # 同一条日程里的后续步骤（盘后那条：天勤 → Tushare）。**在起第一段之前
        # 就摆好**：`_on_thread_done` 里判的是「`_auto_chain` 还剩什么」。
        self._auto_chain = list(job.get("chain") or [])
        if self._auto_queue:
            self._start_auto_next()
        else:
            self._auto_advance()        # 队列为空 = 第一步就是链上的那件事

    def _auto_advance(self) -> bool:
        """推进同一条日程的下一步；起了新的就返回 True。

        链上的步骤四种：`edb`（基本面）、`tq`（天勤全套）、`us_em`（美股走东方
        财富）、市场键（`cn`/`us`，进队列按 `_auto_src` 里配的源跑）。抽成一个
        函数是因为「下一步」有两个入口 —— 日程刚排好时（队列为空）和每一步跑完
        时（`_on_thread_done`），两边各写一遍必然会漂。
        """
        while self._auto_chain:
            step = self._auto_chain.pop(0)
            if step == "edb":
                self._start_edb(auto=True, keep_key=True)
                return True
            if step == "tq":
                # 天勤这一段不写 CSV：切换表 → 主连 1d/1h/5m → 真实合约 →
                # 期权 → 复权。`keep_key=True` 保住日程键（`aux`），收尾那行
                # 日志才会打 `_auto_jobs()` 里的中文标签，而不是内部键名。
                self._start_tq(auto=True, keep_key=True)
                return True
            if step == "us_em":
                # 美股改走**东方财富**（用户 2026-12-03 17:45）：Tushare 的
                # `us_daily` 实测只有 5 次/天，17:30 那轮连续 3 个标的全挂
                # （日志里的 us_daily 超频），而这条日程要的是「每天都能跑完」。
                # 东财是后复权，与本地历史同口径（见 `updater` 里那两条警告）。
                self._auto_src["us"] = updater.SOURCE_EASTMONEY
                self._auto_queue.append("us")
                self._start_auto_next()
                return True
            if step in self._markets:
                self._auto_queue.append(step)
                self._start_auto_next()
                return True
        return False

    def _start_auto_next(self) -> None:
        """起队列里的下一个市场。跑完一个由 `_on_thread_done` 叫下一个。"""
        if not self._auto_queue:
            return
        mk = self._auto_queue.pop(0)
        dir_mk = (self._markets.get(mk) or {}).get("dir") or self.market_dir
        if not dir_mk:
            self._start_auto_next()     # 这个市场没配目录，跳过
            return
        label = (self._markets.get(mk) or {}).get("label") or mk
        # 盘后等 Tushare 发布当日日线。只在定时 + 国内期货上开：美股那条的
        # 「今天」是美东日期，等也没用（东财/ Tushare us_daily 的口径不同）。
        # 正常 15:30 日盘已收盘；若某天晚开机 / 手动在盘后补，也等到当日收盘。
        wait = updater.WAIT_TODAY_SEC if self._auto_wait and mk in ("cn", "us") else 0.0
        # 源按市场取：期货固定 Tushare；美股由 `_auto_advance` 的 `us_em` 步骤
        # 配成东方财富（`us_daily` 只有 5 次/天，定时那条必须能跑完）。
        src = self._auto_src.get(mk) or updater.SOURCE_TUSHARE
        self._upd_worker = UpdateWorker(
            mk, dir_mk, self._auto_range, src,
            float(self.cb_upd_rate.currentData() or 60.0),
            aux_contracts=self._auto_aux, aux_options=self._auto_aux,
            wait_today=wait,
        )
        self._upd_thread = QThread(self)
        self._upd_worker.moveToThread(self._upd_thread)
        self._upd_thread.started.connect(self._upd_worker.run)
        self._upd_worker.progress.connect(self._on_progress)
        self._upd_worker.done.connect(self._on_update_done)
        self._upd_worker.failed.connect(self._on_update_failed)
        self._upd_worker.done.connect(self._upd_thread.quit)
        self._upd_worker.failed.connect(self._upd_thread.quit)
        self._upd_thread.finished.connect(self._on_thread_done)

        self.prog_update.setRange(0, 0)
        self.prog_update.setVisible(True)
        self.lbl_upd.setVisible(True)
        self.lbl_upd.setText(
            f"定时补充 · {label}（{updater.RANGE_LABELS.get(self._auto_range, self._auto_range)}）…"
        )
        self.btn_update.setText("取消")
        self.btn_update.setEnabled(True)
        self._upd_thread.start()

    def _on_clicked(self) -> None:
        if self.busy():
            self._cancel()
            return
        if self._source() == SRC_TQ:
            self._start_tq()
        else:
            self._start_tushare()

    def _cancel(self) -> None:
        if self._upd_worker is not None:
            self._upd_worker.cancel()
        if self._tq_worker is not None:
            self._tq_worker.cancel()
        # 宏观 / 基本面也要收：它们没有独立的取消按钮，用户能按到的就是这一个。
        # 原来这里只置前两个的取消位，08:00 的宏观或 15:45 的 EDB 一旦跑起来，
        # 按钮变「取消中」却什么也没停，243 个指标要一直查到调度器走完。
        if self._macro_worker is not None:
            self._macro_worker.cancel()
        if self._edb_worker is not None:
            self._edb_worker.cancel()
        # 取消也要掐断「同一日程里的下一步」：宏观被取消时，别接着起 EDB ——
        # 用户按的是「停」，不是「换下一件事做」。
        self._auto_chain = []
        if hasattr(self, "btn_stock_run"):
            self.btn_stock_run.setEnabled(False)
        self.btn_update.setEnabled(False)
        self.btn_update.setText("取消中")
        self.lbl_upd.setText("正在取消，等当前这一批跑完…")
        self._log("… 已请求取消")

    def _start_tushare(self) -> None:
        self._auto_run = False
        self._auto_queue = []       # 手动跑一趟就别再接着排定时的那几个市场
        mk = self.market
        key = self.cb_upd_range.currentData()
        # 期货没有第二个数据源，直接钉死 Tushare
        source = (
            self.cb_upd_source.currentData() if mk == "us" else updater.SOURCE_TUSHARE
        )
        rate = float(self.cb_upd_rate.currentData() or 0.0)
        aux_c = bool(mk == "cn" and self.chk_upd_contracts.isChecked())
        aux_o = bool(mk == "cn" and self.chk_upd_options.isChecked())

        self._upd_worker = UpdateWorker(
            mk, self.market_dir, key, source, rate,
            aux_contracts=aux_c, aux_options=aux_o,
            # 手动与定时同一口径：都等到最新交易日，不留 T-1 的库尾
            wait_today=updater.WAIT_TODAY_SEC,
        )
        self._upd_thread = QThread(self)
        self._upd_worker.moveToThread(self._upd_thread)
        self._upd_thread.started.connect(self._upd_worker.run)
        self._upd_worker.progress.connect(self._on_progress)
        self._upd_worker.done.connect(self._on_update_done)
        self._upd_worker.failed.connect(self._on_update_failed)
        # `started` 连普通函数，不显式 quit 就永远不发 finished（同 Agent 页的坑）
        self._upd_worker.done.connect(self._upd_thread.quit)
        self._upd_worker.failed.connect(self._upd_thread.quit)
        self._upd_thread.finished.connect(self._on_thread_done)

        self.prog_update.setRange(0, 0)      # 先转圈，等第一个进度再定总量
        self.prog_update.setVisible(True)
        self.lbl_upd.setVisible(True)
        self.lbl_upd.setText(f"准备更新{self.market_label}…")
        self._log(f"—— Tushare 更新{self.market_label}（{updater.RANGE_LABELS.get(key, key)}）")
        self.btn_update.setText("取消")
        self.btn_update.setEnabled(True)
        self._upd_thread.start()

    def _start_tq(self, auto: bool = False, keep_key: bool = False) -> None:
        """起天勤补行情。`auto=True` 是「每日定时补充」那条日程在用。

        **定时那条现在补全一整套盘后数据**（用户 2026-12-03 要求，原 15:50 那条
        独立日程已并进来）：切换表 → 主连（1d/1h/5m）→ 真实合约（展期）→
        期权（IV）→ 复权因子。以前定时只补主连，真实合约和期权要靠人记得手动补；
        断了几天之后展期族 / IV 因子整列「无数据」，回测和实盘拿的是同一份旧快照，
        谁也不报错。所以这里**强制**补，不看左边的勾选 —— 界面上那两个勾是给
        「手动补一次」用的，定时任务不该被它们的状态左右。

        周期也强制三个（`TQ_SOURCE_PERIODS`）：用户只勾了 5m 时，1d 表不刷新
        交易日历就跟着停，缺天检测和策略端缺口闸一起失灵，而日志照样报「+N 行」。

        `keep_key=True` 是「同一条日程里的一步」用的（宏观那条的 edb 腿）。
        `_auto_key` 要留着合并后的日程键，否则收尾打日志时会去找一个不存在的
        `tq` 键。

        手动那条仍按左边勾的周期走（周期三个勾、真实合约 / 期权两个勾），
        这是「可独立补」的入口。两条路径都会**补到当下这一刻**：库尾那根还没
        走完的 bar 也写进去（写入端打标记，读取端把它当未完成切掉，详见
        `tqstore.mark_partial` / `tqdata._cut_partial`）。
        """
        if auto:
            self._auto_run = True
            if not keep_key:
                self._auto_key = "tq"
                # 单独跑的日程（老配置里可能还有）要把市场队列清掉；作为链上
                # 的一步时不碰 —— 后面可能还有 `cn` 那段。
                self._auto_queue = []
            # 🔴 主连要补的周期**不能只跟界面勾的**（11-17 的 IF 就是这么停的）。
            # **三个周期全补，日线排第一**：
            #   · 1d 不补 ⇒ 交易日历（`tqstore.calendar()` 从 1d 表推）跟着停，
            #     洞检测和策略端的缺口闸全靠它；
            #   · 排第一是为了先刷日历，再拿新日历去对账 1h/5m；
            #   · 15m/30m 由 5m 合并、2h/4h 由 1h 合并，补三个源周期就全覆盖。
            # 17:00 那条「日线（期货 + 美股）」**不写这个库** —— 它走 Tushare
            # 落 `data_futures/*.csv`，是回测/因子用的另一份数据，别指望它。
            period = "1d"
            periods = list(TQ_SOURCE_PERIODS)
            # 回溯天数取**这条日程自己的区间下拉**（近 1 天 / 近 1 周）。
            # 15:30 那条现在只补天勤，那个下拉没有 Tushare 可管了 —— 拿它当
            # 天勤的回溯天数才有意义：隔了几天没开程序时选「近 1 周」，
            # 主连的前段和期权的链窗口都会跟着放宽。
            days = next((d for k, _l, d in updater.RANGES
                         if k == self._auto_range), 1) or 1
            contracts = True
            # 每日自动补充要带上基本面（EDB）：只补 K 线的话，仓单 / 库存 / 利润
            # 这些日频基本面会停在进入「每日自动补充」前的旧日期，截面因子和
            # 品种筛选拿的是旧快照。EDB 只要几秒，放在这轮最前面跑（失败也不
            # 拖累行情）。
            edb = True
            options = True
            # 新挂牌合约在 `write_contracts` 里从 `days` 起下（已有数据的按库尾
            # 续），定时用 1 天会让「今天刚上市」的合约只有一根，展期曲线当天
            # 就断。给 30 天：只影响 last 为空的那几个合约，代价很小。
            contract_days = 30
        else:
            self._auto_run = False
            self._auto_queue = []       # 手动跑一趟就别再接着排定时的那几个市场
            period = "1d"
            periods = self._checked_periods()
            if not periods:
                self._log("！一个周期都没勾（日线 / 1 小时 / 5 分钟至少选一个），没有启动。")
                return
            days = int(self.cb_tq_range.currentData() or 7300)
            contracts = self.chk_tq_contracts.isChecked()
            edb = self.chk_tq_edb.isChecked()
            options = self.chk_tq_options.isChecked()
            contract_days = 0           # 0 = 跟 `days`（手动那条用同一个回溯区间）
        self._tq_worker = TqWorker(period, days, contracts=contracts,
                                   edb=edb, options=options,
                                   # **切换表每轮都真刷**（手动、定时一样），不再按
                                   # 「今天算过就跳过」：跳过是按品种记日期的，
                                   # 上午手动补过一次，下午这条定时就整轮不问了 ——
                                   # 而换月完全可能发生在盘中（JD 11-17 就是当天
                                   # 09:00 之后才暴露），那一根 −10% 的假跳空就
                                   # 得等到第二天才修。`update_switch` 只给**表里
                                   # 没有的**换月取价，日常几秒，扛得住每天刷。
                                   force_switch=True, periods=periods,
                                   contract_days=contract_days)
        self._tq_thread = QThread(self)
        self._tq_worker.moveToThread(self._tq_thread)
        self._tq_thread.started.connect(self._tq_worker.run)
        self._tq_worker.progress.connect(self._on_progress)
        self._tq_worker.done.connect(self._on_tq_done)
        self._tq_worker.failed.connect(self._on_update_failed)
        self._tq_worker.done.connect(self._tq_thread.quit)
        self._tq_worker.failed.connect(self._tq_thread.quit)
        self._tq_thread.finished.connect(self._on_thread_done)

        span_lab = " + ".join(dict(TQ_PERIODS).get(p, p) for p in self._tq_worker.periods)
        self.prog_update.setRange(0, 0)
        self.prog_update.setVisible(True)
        self.lbl_upd.setVisible(True)
        self.lbl_upd.setText(f"准备从天勤补 {span_lab}…")
        if auto:
            self._log(f"—— 天勤 {span_lab}：切换表 → 主连（库尾 → 最新日）→ "
                      "真实合约 + EDB + 期权（强制）→ 复权因子")
        else:
            span = self.cb_tq_range.currentText()
            self._log(
                f"—— 天勤补齐 {span_lab}（{span}）"
                + ("，含真实合约与展期因子" if contracts else "，只补主连")
                + ("，期权按同一区间（只要日线）" if options else "")
            )
        self.btn_update.setText("取消")
        self.btn_update.setEnabled(True)
        self._tq_thread.start()

    def _on_progress(self, done: int, total: int, msg: str) -> None:
        if total > 0:
            self.prog_update.setRange(0, total)
            self.prog_update.setValue(done)
        self.lbl_upd.setText(msg)
        # 每个品种一行太吵，只在有进展时写日志；调用方给的消息里已经带了计数
        # 宏观例外：第一条序列（done=0）也开始写日志，否则界面一直停在 worker
        # 那句「读取本地库…」上，看起来像卡在读库（2026-12-15 用户）。
        if done > 0 or total == 0 or msg.startswith("宏观"):
            self._log(msg)

    def _on_update_done(self, res) -> None:
        self.lbl_upd.setVisible(True)
        text = res.summary()
        problems = list(res.errors) + list(res.notes)
        aux = getattr(res, "aux", None)
        if aux is not None:
            text += f"\n衍生数据：{aux.summary()}"
            # 衍生数据是逐日 try/except 的，失败只记在它自己的 errors 里。不并进
            # problems 的话，用户只能从「N 天失败」四个字里猜是哪几天 —— 而那几天
            # 恰好就是期限结构断掉的地方。
            problems += list(getattr(aux, "errors", []) or [])
        err = getattr(res, "aux_error", "")
        if err:
            text += f"\n衍生数据更新失败：{err}"
        self.lbl_upd.setText(text)
        self._log(text)

        self.data_changed.emit(res.market)

        if problems or err:
            if self._auto_run:
                # 定时任务多半在没人看着的时候跑，模态框会一直挂在屏幕上；
                # 但提示要逐条写进日志（否则「库尾停在 X」「仍在重试」全被吞掉）
                self._log("（定时补充：有提示 / 失败项，见下；下次到点会再试）")
                for p in problems[:12]:
                    self._log("  · " + str(p))
            else:
                more = f"\n… 另有 {len(problems) - 6} 条" if len(problems) > 6 else ""
                QMessageBox.information(
                    self, "数据更新",
                    text + ("\n\n" + "\n".join(problems[:6]) + more if problems else ""),
                )

    def _on_tq_done(self, text: str) -> None:
        self.lbl_upd.setVisible(True)
        self.lbl_upd.setText(text)
        self._log(text)
        # 天勤这条路只写国内期货。定时那条可能在用户停在美股页的时候跑起来，
        # 这时候 `self.market` 是 "us"，拿它去刷新只会白读一遍美股的标的池，
        # 而真正变了的 cn 反而没人管。
        self.data_changed.emit("cn")
        # 有品种没下全就弹一下：跑几小时的下载用户未必盯着 label 看，而缺的那几个
        # 合约正是展期因子断掉的地方。**定时那条不弹** —— 15:30 多半没人看着，
        # 模态框会一直挂在屏幕上（现在定时强制补真实合约，这一条更容易命中）。
        if "没下全" in text and not self._auto_run:
            QMessageBox.information(self, "天勤补齐", text)

    def _on_update_failed(self, message: str) -> None:
        self.lbl_upd.setVisible(True)
        self.lbl_upd.setText("更新失败")
        self._log(f"！失败：{message}")
        if self._auto_run:
            self._log("（定时补充失败，下次到点会再试）")
        else:
            QMessageBox.warning(self, "数据更新失败", message)

    def _on_thread_done(self) -> None:
        for attr in ("_upd_thread", "_tq_thread", "_macro_thread", "_edb_thread"):
            t = getattr(self, attr)
            if t is not None:
                t.deleteLater()
                setattr(self, attr, None)
        for attr in ("_upd_worker", "_tq_worker", "_macro_worker", "_edb_worker"):
            w = getattr(self, attr)
            if w is not None:
                w.deleteLater()
                setattr(self, attr, None)
        # 定时任务还有下一步：**同日程里串行的下一件事**（宏观 → 基本面、
        # 盘后 天勤 → Tushare）。放在市场队列之前判断 —— 两者不会同时存在，
        # 但先判链能少一次分支。
        if self._auto_run and self._auto_advance():
            return
        # 定时任务还有下一个市场（日线那条是期货 → 美股）：接着起，
        # 按钮和进度条保持「忙」的样子，别让用户以为跑完了又点一次
        if self._auto_run and self._auto_queue:
            self._start_auto_next()
            return
        # 手动链的第二步：宏观跑完接着基本面（和定时那条一致）。必须等线程真的
        # 收尾（上面把 `_macro_thread` 置 None、`busy()` 转 False）再起 —— 在
        # `_on_macro_done` 里起会被 `busy()` 拦下，界面只留一句「还有任务在跑」。
        if getattr(self, "_macro_with_edb", False):
            self._macro_with_edb = False
            self._start_edb()
            return
        self.btn_update.setText("开始补充")
        self.btn_update.setEnabled(True)
        if hasattr(self, "btn_macro"):
            self.btn_macro.setEnabled(True)
        self.prog_update.setVisible(False)
        if hasattr(self, "btn_stock_run"):
            self.btn_stock_run.setEnabled(True)
            self.prog_stock.setVisible(False)
            self._refresh_stock_stats()
        # 这一轮可能刚把轻量库换成完整库（体积、kind 都变了），重读一次
        self._sync_db_label()
        if self._auto_run:
            # 日志里打中文标签而不是 `aux` / `daily` / `macro` 这种键名 ——
            # 用户看日志时不该需要知道内部键叫什么
            key = self._auto_key
            label = next(
                (j["label"] for j in self._auto_jobs() if j["key"] == key), key)
            self._log(f"—— 定时补充结束：{label}")
        self._auto_run = False
        self._auto_queue = []
        self._auto_chain = []

    def shutdown(self) -> None:
        """关窗口时收尾：让后台线程别拖着进程。"""
        if getattr(self, "_auto_timer", None) is not None:
            self._auto_timer.stop()
        if self._upd_worker is not None:
            self._upd_worker.cancel()
        if self._tq_worker is not None:
            self._tq_worker.cancel()
        # 宏观也挂上：08:00 那条日程跑起来时用户很可能正关程序去开会，
        # `_macro_thread` 不一起收就会拖着进程不退出
        if self._macro_worker is not None:
            self._macro_worker.cancel()
        if self._edb_worker is not None:
            self._edb_worker.cancel()
        for attr in ("_upd_thread", "_tq_thread", "_macro_thread", "_edb_thread"):
            t = getattr(self, attr)
            if t is not None:
                t.quit()
                t.wait(3000)
