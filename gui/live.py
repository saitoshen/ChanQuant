"""把实时会话接到 Qt 上。

分工：

- `LiveWorker` 跑在**独立线程**里，独占一条连接：天勤 `LiveHub`（一条 TqApi）、
  CTP `CtpHub`、融航 `RohonHub`。
- `LiveController` 活在主线程，负责起停线程、把界面操作**排队**丢给 worker，
  再把 worker 的信号转出来。

**一条会话一个账户，而且这条会话是进程内共享的**（`ttrade/hubreg.py`）。
早先是「一条会话装所有勾选的账户」：天勤走 `TqMultiAccount` 一次登录，多个
账户共用一条 TqApi。那样省连接，但账户列表里**没法单独登录 / 登出某一个账户**
—— 而用户要的就是每行一个按钮。所以改成按账户分会话：一个账户一条连接。

会话本身由 `hubreg` 按账户发：组合页（`BrokerApi` / `PortfolioRunner`）和
交易页（`LiveWorker`）拿到的可能是**同一个 hub 对象**。天勤 2026-11-24 起也
一样（此前被排除，因为 `TqApi` 单线程语义；现在 `LiveHub` 自带泵线程，见
`ttrade/tqlive.py`）。一条会话的意义是：委托回报、持仓、成交只有一份 ——
否则「交易页下的单，组合页的监控器上永远看不见」。

为什么下单要排队而不是直接调：一，`insert_order()` 只是入队，报文由
`wait_update()` 在**下一次**发出（天勤那边是 hub 的泵线程在推），排队才能保证
「下单顺序 = 报文顺序 = 回报顺序」；二，`TqApi` 不是线程安全的，跨线程直接调
会写坏内部订阅状态（表现是「单子偶尔丢、偶尔重复」，还不报错）—— `LiveHub`
里靠会话锁串行化，`LiveWorker` 靠这条队列，两层都在。CTP / 融航的
`ReqOrderInsert` 倒是线程安全，但三家走同一条队列才好统一观察和重放。

**行情源**：多个柜台同时登录时，K 线和盘口只能来自一个柜台（两家的 tick 拼在
一条 K 线上会来回跳）。选哪一个由 `feed` 参数决定，界面上是「行情源」下拉框；
不指定就按 天勤 → CTP → 融航 的顺序挑第一个连上的。账户不受影响：所有柜台的
持仓、委托、成交照样合并显示。
"""

from __future__ import annotations

import queue
import time

from PySide6.QtCore import QObject, QThread, QTimer, Signal, Slot

from ttrade import hubreg
from ttrade.tqlive import BACKENDS, BACKEND_LABELS, LiveHub, LiveState, merge_states


def group_specs(spec) -> dict:
    """把账户按柜台分组，返回 `{后端: [spec]}`，只保留非空的组。

    `spec` 可能是 None（纯行情会话）、单个 AccountSpec，或一组。判断走
    `AccountSpec.backend`（唯一判据），不在这里再写一遍 kind 映射。
    """
    if spec is None:
        items = []
    elif isinstance(spec, (list, tuple)):
        items = list(spec)
    else:
        items = [spec]
    out: dict[str, list] = {}
    for s in items:
        key = getattr(s, "backend", "tq") or "tq"
        out.setdefault(key, []).append(s)
    # 固定顺序：账户表和资金合计的排列要稳定，不然勾选一变行序就跳
    return {k: out[k] for k in BACKENDS if k in out}


def make_hub(backend: str, specs: list):
    """按柜台造一个 hub。三家的对外接口完全一致（start/subscribe/wait/bars/
    state/place/cancel/set_target），worker 循环不需要知道底下是谁。

    🔴 **三家都走进程内注册表**（`ttrade/hubreg.py`）：同一个账户如果组合页已经
    在用，这里拿到的就是**同一条连接**，`hub.start()` 会直接短路返回。一个账户
    在柜台那边只能有一条会话 —— 两条会话的委托回报互不相通、查询额度各抢一份，
    界面表现就是「交易页有仓、监控器说不一致」。

    天勤（2026-11-24 起）也一样。它原本被排除在外，理由是 `TqApi` 单线程语义；
    现在 `LiveHub` 自带一条泵线程独占 `wait_update`（见 `ttrade/tqlive.py`），
    共用一条会话是安全的，而且天勤本来也是**按会话推送**持仓 / 委托 / 成交的，
    不共用就永远是「一边下单一动不动」。
    """
    if backend == "ctp":
        from ttrade.ctp_live import CtpHub

        return hubreg.acquire("ctp", specs, lambda: CtpHub(specs))
    if backend == "rohon":
        from ttrade.ctp_live import RohonHub

        return hubreg.acquire("rohon", specs, lambda: RohonHub(specs))
    return hubreg.acquire("tq", specs, lambda: LiveHub(specs))


def _hub_online(hub) -> bool:
    """这条借到的会话是不是**真的连着** —— 只用于日志措辞，不参与连接决策。

    借用数 >1 只说明「别人也持有一条引用」，不等于「别人已经登录成功」：
    登录失败的会话残留时，`refs` 照样 >1。日志必须据实说，否则用户对着
    「复用已连会话」却怎么也连不上（2026-11-26 的反馈）。
    """
    try:
        probe = getattr(hub, "_alive", None)
        if callable(probe):
            return bool(probe())
    except Exception:                                    # noqa: BLE001
        return False
    return bool(getattr(hub, "_started", False))


def _account_log(name, message):
    if not name or name == MARKET_KEY:
        return
    from ttrade import eventlog
    eventlog.emit("system", f"账户「{name}」{message}")


class HubSet:
    """多条柜台连接的门面。

    对 worker 循环暴露的接口和单个 hub 一模一样，内部：
    - 行情（`bars` / `quote` / `key`）只取 `feed` 那一路；
    - 账户（`state`）合并所有柜台；
    - 下单 / 撤单按**账户名**路由到所属柜台。
    """

    def __init__(self, hubs: dict, feed: str = "") -> None:
        self.hubs = dict(hubs)          # 后端 → hub（断线时会被移掉）
        # 台账：收尾时要放手的**全部**连接。`hubs` 会因为断线被 pop，只按它
        # 收尾的话，被摘掉那条的引用永远不还（`hubreg` 里 refs 卡在 2），
        # 组合页那条会话再也关不掉。
        self._opened = list(self.hubs.values())
        # 🔴 行情源只有一份（2026-12-04 用户「整个系统应该只有一个统一的行情源」）：
        # 传进来的键优先，但**不能**在缺省时退回「第一个 hub」—— 那等于按登录
        # 顺序随机挑一家柜台（现场：只登了融航 ⇒ 图用融航，而策略引擎走
        # `MarketFeed` 的天勤，两边对不上）。缺省时跟 `MarketFeed` 走。
        self.feed = feed if feed in self.hubs else ""
        if not self.feed:
            try:
                from ttrade.market_feed import MarketFeed

                glob = MarketFeed.get().source
            except Exception:                    # noqa: BLE001
                glob = ""
            self.feed = glob if glob in self.hubs else ""
            # 🔴 **找不到就留空，不许挑一个兜底**（2026-12-11 用户现场）：
            # 界面设的是「行情源 天勤」，角标却写「行情源 融航」。
            # 原因就是这里原来是 `next(iter(self.hubs), "")` —— 只登了融航一家的
            # 时候，它就把「登录的那家」当成了「行情源」。
            #
            # 这两件事本来就不是一回事：
            #   · `MarketFeed`（`ttrade/market_feed.py`）= 全局唯一行情源，
            #     **策略引擎 / K 线 / 研究页读的都是它**，界面上那个「行情源」下拉
            #     设的也是它；
            #   · `HubSet.feed` = 「这组登录会话里，报价 / 成交这些账户侧数据
            #     读哪家柜台」。`bars()` 也早就优先读 `MarketFeed` 了，所以它
            #     **根本不影响 K 线**。
            # 把一个「唯一登录的柜台」冒充成「行情源」，只会让人以为设置没生效。
            # 留空 ⇒ 角标写「柜台侧未指定」，`quote()` 那边的回落逻辑照常工作。
        self.period = ""
        self.key = ""
        self.underlying = ""

    # ---- 生命周期 ----

    @property
    def alive(self) -> bool:
        return bool(self.hubs)

    @property
    def last_error(self) -> str:
        hub = self.hubs.get(self.feed)
        if hub is not None:
            return getattr(hub, "last_error", "")
        return "；".join(f"[{BACKEND_LABELS.get(n, n)}] {getattr(h, 'last_error', '')}"
                        for n, h in self.hubs.items())

    def subscribe(self, symbol: str, exchange: str, period: str) -> list[str]:
        """每个柜台各订一次。返回订阅失败的柜台名（界面拿去写日志）。

        🔴 **按 hub 记住订过什么**（2026-12-04）：柜台 hub 的 `subscribe()` 会
        重置 `_builder`（见 `ctp_live.CtpHub.subscribe`），重复订同一个品种会把
        正在攒的那根 bar 丢掉。所以「切源后补订阅」必须幂等 —— 参数没变就跳过。
        """
        self._cur = (symbol, exchange, period)
        # 同时让 MarketFeed 订一份（幂等）。图上的 bar 从它取，所以必须真的订上；
        # 只读 `peek()` 的话没连上时图会一直空着。
        try:
            from ttrade.barclock import rt_sec
            from ttrade.market_feed import MarketFeed
            from ttrade.tqdata import PERIODS
            from ttrade.tqsdk_symbols import trade_symbol

            mf = MarketFeed.peek()
            if mf is not None:
                src, _n = PERIODS.get(period, (period, 1))
                mf.request(trade_symbol(symbol, exchange), int(rt_sec(src)), 3000)
        except Exception:                        # noqa: BLE001 - 订不上就退回 hub
            pass
        seen = getattr(self, "_subbed", None)
        if seen is None:
            seen = self._subbed = {}
        bad = []
        for name, hub in self.hubs.items():
            if seen.get(name) == (symbol, exchange, period):
                continue          # 已经按这套参数订过，别重置 builder
            try:
                hub.subscribe(symbol, exchange, period)
                seen[name] = (symbol, exchange, period)
            except Exception:  # noqa: BLE001 - 一个柜台订不到不该拖死整条会话
                bad.append(name)
        feed = self.hubs.get(self.feed)
        if feed is not None:
            self.key = getattr(feed, "key", "")
            self.period = getattr(feed, "period", period)
            self.underlying = getattr(feed, "underlying", "")
        return bad

    def resubscribe(self) -> list[str]:
        """按**当前**品种 / 周期，给还没订过的 hub 补一次订阅（不重连账户）。

        切源之后新源那条 hub 可能从没订过这个品种 —— 图会是空的。补订阅就够，
        不需要重新登录（`CtpHub.subscribe` 只是加一条订阅 + 重置构造器）。
        返回订阅失败的柜台名。
        """
        cur = getattr(self, "_cur", None)
        if not cur:
            return []
        return self.subscribe(*cur)

    def set_feed(self, key: str) -> bool:
        """就地换「K 线读哪条 hub」，**不登录、不断开任何连接**。

        用户 2026-12-04：切换行情源只影响行情，不能影响账户登录。原来 app 那边
        是「停掉整条会话再重连」，一停就把天勤账户会话的引用放掉了（refs 归零
        ⇒ close），现场表现就是「切到融航，快期模拟被登出」。

        新源没有已登录的 hub 时返回 False，**保持原样**（图继续用老源），
        宁可显示不完美，也不去踢账户。
        """
        k = str(key or "")
        if k and k in self.hubs:
            self.feed = k
            return True
        return False

    def bars(self):
        """K 线：**优先从 `MarketFeed` 取**（全系统唯一行情源）。

        用户 2026-12-04：「K 线的 bar 也从 MarketFeed 取」。这样图上那根 bar 和
        策略算信号用的是同一份序列 —— 以前各订一份，柜台源和天勤源的 OHLC 本来
        就不逐根相同，图与理论仓对不上账时根本说不清是谁错。

        `MarketFeed` 还没回填（或没连上）时退回 hub 自己那份，图不会突然空白。
        """
        cur = getattr(self, "_cur", None)
        if cur:
            try:
                from ttrade.market_feed import MarketFeed

                mf = MarketFeed.peek()
                if mf is not None:
                    df = mf.bars(cur[0], cur[1], cur[2])
                    if df is not None and len(df):
                        return df
            except Exception:                    # noqa: BLE001 - 退回 hub
                pass
        hub = self.hubs.get(self.feed)
        if hub is None:
            import pandas as pd

            return pd.DataFrame()
        return hub.bars()

    def state(self) -> LiveState:
        return merge_states([(n, h.state()) for n, h in self.hubs.items()],
                            self.feed)

    def close(self) -> None:
        """放手。**只有最后一个使用者才真的关连接**（见 `ttrade/hubreg.py`）。

        组合页可能正在用同一条 CTP 会话跑策略 —— 这里无脑 `hub.close()` 会把
        它的持仓和委托回报一起掐掉，而组合页那边看着只是「数据不更新了」。
        `release()` 还对天勤的 hub 返回 True（它不进注册表），行为不变。
        """
        for hub in self._opened:
            name = getattr(self, "account_name", "")
            try:
                if hubreg.release(hub):
                    hub.close()
                    _account_log(name, "已执行连接关闭")
                else:
                    _account_log(name, f"账户页已断开，共享连接仍保留（剩余引用 {hubreg.refs(hub)}）")
            except Exception as exc:
                _account_log(name, f"关闭连接失败：{exc}")
        self._opened = []
        self.hubs.clear()

    # ---- 写：按账户路由 ----

    def _owner(self, account: str = ""):
        """账户名 → 它所在柜台的 hub。

        找不到（或没指定）时退回行情源那一路 —— 界面单选一个账户时 `account`
        一定在，自动交易那条链路可能不传，用它兜底比直接报错好。

        🔴 `feed` 现在**允许为空**（2026-12-11：找不到指定源时不再拿「唯一登录的
        那家」冒充行情源，见 `HubSet.__init__`）。所以这里要再兜一层：
        没指定账户、`feed` 也空 ⇒ 用**唯一的那家**柜台。**只有一家**才敢这么挑
        （挑错了就是发到别人账户上）；两家以上必须由调用方指明账户，否则报错。
        """
        name = str(account or "")
        if name:
            for hub in self.hubs.values():
                for spec in getattr(hub, "specs", []) or []:
                    if getattr(spec, "name", "") == name:
                        return hub
        hub = self.hubs.get(self.feed)
        if hub is None:
            # 没指定行情源：唯一一家柜台就直接用（多柜台时不猜）
            if len(self.hubs) == 1:
                return next(iter(self.hubs.values()))
            raise RuntimeError("没有可用的柜台连接")
        return hub

    def place(self, symbol: str, direction: str, offset: str, volume: int,
              limit_price: float | None = None, account: str = "",
              source: str = "手动下单") -> str:
        return self._owner(account).place(symbol, direction, offset, volume,
                                         limit_price, account=account,
                                         source=source)

    def cancel(self, order_id: str, account: str = "") -> None:
        self._owner(account).cancel(order_id, account=account)

    def set_target(self, symbol: str, volume: int, account: str = "") -> None:
        self._owner(account).set_target(symbol, volume, account=account)

    def quote_of(self, symbol: str, account: str = "",
                 timeout: float = 3.0) -> dict:
        """按账户路由到它那条连接去取最新盘口（下单面板「填最新价」）。"""
        return self._owner(account).quote_of(symbol, timeout=timeout)

    def watched_quotes(self) -> dict:
        """行情源那一路订阅到的报价，给日内衍生因子现算用。"""
        hub = self.hubs.get(self.feed)
        if hub is None:
            return {}
        try:
            return dict(hub.watched_quotes())
        except Exception:                               # noqa: BLE001
            return {}

    def watch(self, symbols) -> None:
        """每个柜台各订一遍「报价」框要盯的合约。

        **全订而不是只订行情源**：报价框显示的是行情源的价格，但行情源掉线时
        会在剩下的柜台里换一路，事先只订一家的话换过去就全是「—」。订阅本身
        幂等，多订十几行合约的代价可以忽略。
        """
        for hub in self.hubs.values():
            try:
                hub.watch(symbols)
            except Exception:  # noqa: BLE001 - 一个柜台订不上不该拖死整条会话
                pass


class LiveWorker(QObject):
    """跑在实时线程里：（可选）补历史 → 连接各柜台 → 订阅 → 循环推进。

    `need_history` 只在要画 K 线时才需要（研究页要把实时推送拼到本地历史上）。
    纯看账户的页面传 False —— 补历史一个品种十年 5m 要几十秒到几分钟，而账户
    信息在 `hub.start()` 之后就有了，没必要让用户干等。
    """

    ready = Signal(str)          # 订阅就绪，参数是「品种_交易所」
    bars = Signal(object)        # 实时 K 线 DataFrame（含未走完的最后一根）
    aux_snapshot = Signal(object)  # 日内现算的展期 / IV 摘要（dict）
    state = Signal(object)       # LiveState
    failed = Signal(str)
    log = Signal(str)
    order_sent = Signal(str)     # 下单成功，参数是 order_id

    def __init__(self, spec, symbol: str, exchange: str, period: str,
                 need_history: bool = True, feed: str = "",
                 aux_keys=None) -> None:
        super().__init__()
        # `spec` 可以是一个 AccountSpec，也可以是列表（多账户 / 多柜台）
        self.spec = spec
        self.symbol = symbol
        self.exchange = exchange
        self.period = period
        self.need_history = need_history
        self.feed = feed
        # 研究页当前选的因子键：判定要不要订真实合约 / 期权、盘中现算哪些列。
        # 由主线程在 start() 时传进来；worker 线程只读。
        self.aux_keys = list(aux_keys or [])
        self._stop = False
        self._queue: queue.Queue = queue.Queue()

    # ---- 主线程投递的操作 ----

    def submit(self, fn) -> None:
        """把一个 `fn(hubset)` 丢给 worker 线程执行。"""
        self._queue.put(fn)

    def stop(self) -> None:
        """请求停止。**立刻**生效，不等当前这轮 `wait()` 自然返回。

        🔴 2026-12-11 用户：「关闭实时后，其实就没有必要去等待订阅的返回结果了」。
        原来只置 `_stop`，主循环卡在 `hub.wait(0.8)` 里就要再等最多 0.8 秒；
        订了期权因子时 hub 有 2 路，最坏 1.6 秒才退出。配合主循环里
        「进 wait 之前先判 `_stop`」，点击到退出最多还差当前这一轮 wait。
        """
        self._stop = True

    def _feed_note(self, hs) -> str:
        """角标尾部那句「行情源 …」。

        🔴 2026-12-11 用户现场：界面设的是「行情源 天勤」，角标却写「行情源 融航」。
        根因是 `HubSet` 在找不到指定源时**静默挑了唯一登录的那家柜台**（已修）。
        但光修根因不够 —— 这两件事要看得出区别，用户才不会以为设置没生效：

        · **全局行情源**（`MarketFeed`）= 策略引擎 / K 线 / 研究页读的那份；
          界面上那个下拉框设的就是它。
        · **柜台侧**（`HubSet.feed`）= 这组登录会话里，报价 / 成交这些账户侧
          数据读哪家柜台。**不影响 K 线**（`bars()` 优先读 `MarketFeed`）。

        所以这里把全局源写成主语，柜台侧只在**确实指定了**时才补一句。
        """
        try:
            from ttrade.market_feed import MarketFeed

            glob = str(MarketFeed.get().source or "")
        except Exception:                        # noqa: BLE001
            glob = ""
        gname = BACKEND_LABELS.get(glob, glob) if glob else ""
        if hs.feed:
            # 全局源就是这个柜台：一句话说完，别啰嗦
            if hs.feed == glob:
                return f"；行情源 {gname or BACKEND_LABELS.get(hs.feed, hs.feed)}"
            # 两者不同：分开写，谁是谁一目了然
            return (f"；行情源 {gname or '未设'}"
                    f"（柜台侧报价读 {BACKEND_LABELS.get(hs.feed, hs.feed)}）")
        # 柜台侧没指定（没登录全局源那家 / 只登了别家）—— 别拿别家冒充行情源
        if gname:
            return f"；行情源 {gname}（柜台侧未指定，K 线不受影响）"
        return "；行情源未设"    # ---- 线程内 ----

    def run(self) -> None:
        """线程入口。**无论如何都要让这条线程自己退出**（见 `_run` 的 finally）。

        `run()` 是挂在 `QThread.started` 上的槽：它返回之后，QThread 默认的
        `run()` 才去跑 `exec()`。而 `failed` 信号是**排队**投递给主线程的，
        主线程那句 `thread.quit()` 往往在 `exec()` 起来之前就到了 —— Qt 在这种
        情况下会把这次 quit 丢掉，于是 `finished` 永不发：
        `_sessions` 里就留着一条「僵尸会话」，账户行显示「登出」（点它等于断开，
        而不是重登），登录结算还把它算成「已连接」（2026-12-09 现场：
        只登上天勤两户，却报 4/5 已连接）。在本线程里收尾最稳。
        """
        try:
            self._run()
        finally:
            try:
                QThread.currentThread().quit()
            except Exception:              # noqa: BLE001 - 线程收尾不能抛
                pass

    def _run(self) -> None:
        groups = group_specs(self.spec)
        # 纯行情会话（specs 为空）：只有天勤那一路。
        #
        # 🔴 **不能真的传空 specs**（2026-12-10 用户：研究页启动实时还出现
        # 「连接天勤」，不该再开一条）。`hubreg.acquire()` 第 112 行写着
        # `if spec is None: return factory()` —— 空 specs 直接**绕过会话注册表**
        # 造一条新的 `LiveHub`，于是研究页每点一次「启动实时」就多登一条天勤，
        # 和 `MarketFeed` / 组合页那条完全不相干。
        #
        # 改成先问 `MarketFeed` 用的是哪个账户（`pick_account`，同一套挑法），
        # 拿着这个 spec 走注册表：那条会话已经在跑就直接加引用复用，
        # 没在跑才真登录 —— 和交易页、组合页是同一条。
        if not groups:
            spec = None
            try:
                # 🔴 和 `MarketFeed` **取同一个账户**：它建通道时走的是
                # `pick_account(key, settings["accounts"][key])`（见
                # `market_feed.py` 第 604 / 687 行）。这里少传那个账户名的话，
                # 用户在「行情源配置」里显式指定了账户时两边会挑到不同的人
                # ⇒ `hubreg` 键不同 ⇒ 还是两条连接，等于没修
                from ttrade.market_feed import load_settings, pick_account

                src = "tq"
                try:
                    want = load_settings()
                    src = str(want.get("source") or "tq")
                    if src not in ("tq",):
                        src = "tq"         # 纯行情会话只走天勤（柜台没历史）
                    names = dict(want.get("accounts") or {})
                except Exception:          # noqa: BLE001
                    names = {}
                spec = pick_account(src, names.get(src, ""))
            except Exception:            # noqa: BLE001 - 挑不出来就退回老路
                spec = None
            groups = {"tq": [spec] if spec is not None else []}
            self._pure_feed = True
        else:
            self._pure_feed = False

        if self.need_history:
            # 🔴 补历史**永远走天勤**（2026-11-30 用户）：行情源选 CTP / 融航
            # 只决定「实时 K 线从哪来」，柜台根本没有历史可下。`update_main`
            # 自己开一条天勤下载会话，和 `self.feed` / `groups` 无关 —— 以前
            # 这里加了个 `"tq" in groups`，选柜台源时历史就再也不补了。
            # 失败不能拖累连接：账户能登上去比历史补齐重要得多，而且天勤运维
            # 窗口（19:00-19:30）里 update_main 会一直等到 19:31。
            try:
                from ttrade.tqfetch import update_main

                self.log.emit("正在补齐本地历史…")
                n = update_main(self.symbol, self.exchange, self.period,
                                who="live")
                self.log.emit(f"本地历史已补齐（本次写入 {n:,} 行）")
            except Exception as exc:  # noqa: BLE001
                self.log.emit(f"补历史失败（{type(exc).__name__}: {exc}），继续连接")

            # 研究页「启动实时」还要补衍生数据：展期 / 期权 IV 落后时，挂到
            # 因子帧上的就是旧快照（看着有值、其实是几天前的期限结构）。和实盘
            # 引擎走同一条 SupplementThread（后台、去重、失败不阻断连接）。
            # 🔴 按当前周期的数据源分流：Tushare 周期（1d/2d/1w）只补 Tushare
            # 那份，天勤周期（1d_tq/2d_tq/1w_tq/分钟）只补天勤那份，两套不混。
            try:
                from ttrade import auxdata as AD, live_data as LD

                src = AD.curve_source_of(self.period)
                need = {"curve": True, "opt": True}
                fr = LD.freshness(self.symbol, self.exchange, need, source=src)
                stale_aux = [k for k in ("curve", "opt") if k in fr["stale"]]
                if stale_aux:
                    LD.SupplementThread.get().submit(
                        self.symbol, self.exchange,
                        {"price": False, "curve": "curve" in stale_aux,
                         "opt": "opt" in stale_aux, "source": src},
                        log=lambda s: self.log.emit(s))
                    self.log.emit(
                        f"{src} 展期/期权数据落后（缺 {'/'.join(stale_aux)}，"
                        f"要 {fr['want']}），已转后台补齐，补好自动生效")
            except Exception as exc:  # noqa: BLE001
                self.log.emit(f"衍生数据补数启动失败（{type(exc).__name__}: {exc}）")

        # ---- 连各柜台。一个失败不影响其它：这就是「同时登录」的意义 ----
        hubs: dict = {}
        errors: dict = {}
        for name, specs in groups.items():
            label = BACKEND_LABELS.get(name, name)
            pure = bool(getattr(self, "_pure_feed", False))
            hub = None
            try:
                hub = make_hub(name, specs)
                if hubreg.refs(hub) > 1 and _hub_online(hub):
                    # 组合页已为这个账户登录成功：拿的是同一条连接。直说，省得
                    # 用户以为这里又登了一次（账户表上的「已连接」也不会重复）。
                    # 🔴 必须真的 _alive 才这么说 —— 借用数 >1 也可能是一条
                    # 登录失败的僵尸会话，那样只会误导用户（11-26 反馈）。
                    if pure:
                        # 纯行情（研究页 / 查看回测）：用户 2026-12-10 明确说
                        # 「应该不需要再开一条天勤的连接了」。说清楚是共用，
                        # 别让人以为又登了一次
                        self.log.emit(f"{label} 共用既有行情连接（不新建登录）")
                    else:
                        self.log.emit(f"{label} 复用组合页已连的会话，不再重复登录")
                elif hubreg.refs(hub) > 1:
                    # 同一账户被另一页借过，但那条会话没登上：这次 start() 会
                    # 真正去连（或撞失败冷却后给出「N 秒后可再试」）。
                    self.log.emit(f"{label} 已有引用但未登录，这次重新登录")
                elif pure:
                    # 第一条纯行情会话：全系统还没有可借的，只能真连一次。
                    # 之后就归注册表管，其他页复用这一条
                    self.log.emit(f"{label} 建立行情连接（全局唯一，之后共用）…")
                else:
                    self.log.emit(f"正在连接{label}…")
                if not pure and hasattr(type(hub), "start_account"):
                    hub.start_account(lambda: self._stop)
                else:
                    hub.start()
            except Exception as exc:  # noqa: BLE001
                errors[name] = f"{type(exc).__name__}: {exc}"
                self.log.emit(f"{label} 连接失败：{errors[name]}")
                if hub is not None:
                    # 借到手却没连上：把引用还回去，否则注册表里永远多一个
                    # 「refs 卡着不降」的僵尸，组合页那条会话再也关不掉
                    try:
                        if hubreg.release(hub):
                            hub.close()
                    except Exception:  # noqa: BLE001
                        pass
                continue
            hubs[name] = hub

        if not hubs:
            detail = "；".join(f"{BACKEND_LABELS.get(n, n)} {m}"
                              for n, m in errors.items())
            self.failed.emit(detail or "没有可连接的账户")
            return

        hs = HubSet(hubs, self.feed)
        hs.account_name = getattr(self.spec, "name", "")
        if self._stop:
            hs.close()
            return
        bad = hs.subscribe(self.symbol, self.exchange, self.period)
        for name in bad:
            label = BACKEND_LABELS.get(name, name)
            self.log.emit(f"{label} 订阅 {self.symbol} 失败，行情不来自它")
        if hs.feed in bad or hs.feed not in hubs:
            # 选定的行情源订不上：说清楚，别让用户对着空图猜
            self.log.emit(
                f"行情源（{BACKEND_LABELS.get(hs.feed, hs.feed)}）没有订阅成功，"
                "K 线会是空的；账户和下单不受影响")
        self.log.emit(
            "已连接：" + "、".join(
                f"{BACKEND_LABELS.get(n, n)}（{len(getattr(h, 'specs', []) or [])} 户）"
                for n, h in hubs.items())
            + self._feed_note(hs))
        self.ready.emit(f"{self.symbol}_{self.exchange}")

        # ---- 日内衍生因子：订真实合约 / 期权报价，盘中现算后推给界面 ----
        # 只有「比日线更细 + 选中了展期/期权族因子」才订；日线和合成周期用的是
        # 上一交易日快照，不看 tick，订阅了只会白烧额度。实盘 / 研究页行情都
        # 来自天勤库，所以订阅清单也只读天勤那份展期表。
        aux_state = None
        try:
            from ttrade import auxdata as AD, live_data as LD

            need = LD.needed_aux(self.period, self.aux_keys)
            # 🔴 展期族里**只有** `roll_intraday` 需要盘中真实合约报价，其余
            # 展期因子读日频快照就够（D-1 那一行已经在库里）。以前只要因子名以
            # `roll_` 开头就订 c1/c2 —— 策略研究页「启动实时」时每个带展期因子
            # 的策略都订一遍，白烧订阅名额和 CPU（2026-12-11 用户原文：
            # 「展期因子日频够用了，但是这个策略还是去订阅真实合约，这是浪费了
            # ……只有一个展期日内漂移的因子用到日内展期数据，这个要区分下」）。
            want_curve = LD.need_live_curve(self.period, self.aux_keys)
            if need.get("curve") and not want_curve:
                need = dict(need)
                need["curve"] = False
            # 🔴 期权同理（2026-12-11 用户）：只有「不粗于 1h（含 1h）+ 1h 档没断更」才订。
            # 日线级别的期权因子只下载重算；1h 档停更（退到 1d）也只下载。
            want_opt = need.get("opt") and LD.need_live_opt_tier(
                self.period, self.symbol, self.aux_keys)
            if need.get("opt") and not want_opt:
                need = dict(need)
                need["opt"] = False
            if (LD.is_intraday(self.period) and AD.curve_source_of(self.period) == "tq"
                    and (need.get("curve") or need.get("opt"))):
                watch = LD.watch_symbols(self.symbol, self.exchange, need,
                                         self.period, source="tq")
                syms = (watch["curve"] if want_curve else []) + \
                       (list(watch["opt"]) if want_opt else [])
                if syms:
                    hs.watch(syms)
                    live_aux = LD.LiveAux()
                    live_aux.set_watch(syms, watch["curve"] if want_curve else [])
                    aux_state = (live_aux, need)
                    self.log.emit(
                        f"已订阅 {len(watch['curve']) if want_curve else 0} 个真实合约 / "
                        f"{len(watch['opt']) if want_opt else 0} 个期权合约，"
                        "用于日内展期 / IV 现算")
        except Exception as exc:                        # noqa: BLE001
            self.log.emit(f"日内衍生行情订阅失败（{type(exc).__name__}: {exc}）")

        last_bar = None
        last_state = 0.0
        last_snap = None
        _bars_val, _bars_at = None, 0.0
        last_aux = 0.0
        try:
            while not self._stop:
                # 🔴 停止标志**进 wait 之前**再判一次（2026-12-11 用户：
                # 「关闭实时后，其实就没有必要去等待订阅的返回结果了」）。
                # 原来只在 wait 之后判 `if self._stop: break`，点了「关闭实时」
                # 还得等这一轮 wait 返回（最多 0.8 秒 × hub 数）才退 —— 订阅多
                # 的时候 wait 反而更快返回，但账户那一路没 tick 时就是干等。
                if self._stop:
                    break
                for name in list(hs.hubs):
                    hub = hs.hubs.get(name)
                    if hub is None:
                        continue
                    try:
                        hub.wait(max(0.15, 0.8 / max(1, len(hs.hubs))))
                    except Exception as exc:  # noqa: BLE001
                        label = BACKEND_LABELS.get(name, name)
                        if name == hs.feed:
                            # 行情源断了，图就画不下去了 —— 整条会话收尾
                            self.failed.emit(f"{label}行情连接中断：{exc}")
                            self._stop = True
                        else:
                            # 账户柜台断了先摘掉，剩下的继续跑（持仓还在别的户里）
                            self.log.emit(f"{label}连接中断：{exc}，已从本次会话摘除")
                            hs.hubs.pop(name, None)
                            if not hs.hubs:
                                self.failed.emit(f"所有柜台都已断开，{label}：{exc}")
                                self._stop = True
                        break
                if self._stop:
                    break

                # 排队的界面操作：下单/撤单必须在这个线程里执行
                while True:
                    try:
                        fn = self._queue.get_nowait()
                    except queue.Empty:
                        break
                    try:
                        fn(hs)
                    except Exception as exc:  # noqa: BLE001
                        self.failed.emit(f"操作失败：{type(exc).__name__}: {exc}")

                # 🔴 `hs.bars()` 有 TTL 缓存（2026-12-11「切到研究页就卡」）：
                # 订了期权因子的策略会额外订阅 **2 展期 + 24 期权 = 26 个合约**，
                # 26 路 tick 每秒推几十上百条 ⇒ `hub.wait(0.8)` 几乎立刻返回，
                # 这个 while 每秒转几十圈。而 `hs.bars()` 每次都要「源周期 serial
                # → bars_from_serial → resample」整段拼一遍，K 线本身却不可能
                # 每 10ms 变一次。0.3 秒内直接复用上一份。
                _now_b = time.monotonic()
                if (_bars_at and _now_b - _bars_at < 0.3):
                    df = _bars_val
                else:
                    df = hs.bars()
                    _bars_val, _bars_at = df, _now_b
                sig = None if df is None or df.empty else (
                    df.index[-1], float(df["close"].iloc[-1]), len(df)
                )
                if sig != last_bar:
                    last_bar = sig
                    self.bars.emit(df)

                # 🔴 现算 IV 也要限频（2026-12-11）：26 个期权合约的 tick 每秒
                # 上百条，这个 while 转几十圈；`la.snapshot()` 要做 BS 反解 + 汇总，
                # 每圈算一遍纯属白烧。0.5 秒一轮足够 —— IV 不会在 500ms 内变成
                # 另一个数，而界面上人眼也看不出更快。
                _now_a = time.monotonic()
                if aux_state is not None and _now_a - last_aux >= 0.5:
                    last_aux = _now_a
                    la, la_need = aux_state
                    quotes = hs.watched_quotes()
                    if quotes:
                        spot = 0.0
                        try:
                            if df is not None and not df.empty and "close" in df:
                                spot = float(df["close"].iloc[-1])
                        except Exception:                 # noqa: BLE001
                            spot = 0.0
                        snap = la.snapshot(quotes, self.symbol, self.exchange,
                                           la_need, spot=spot)
                        # 只在值真的变了时推：0.8 秒一轮，tick 不动就别刷界面
                        if snap and snap != last_snap:
                            last_snap = snap
                            self.aux_snapshot.emit(dict(snap))

                now = time.monotonic()
                if now - last_state > 0.4:
                    last_state = now
                    self.state.emit(hs.state())
        finally:
            # 🔴 **先退订、再关连接**（2026-12-11 用户：「关闭实时后，其实就没有
            # 必要去等待订阅的返回结果了」）。
            #
            # `hs.watch()` 给每个柜台各订一遍，期权因子策略一次订 **26 个合约**
            # （2 展期 + 24 期权）。原来这里只 `hs.close()`：hub 在 `hubreg` 里
            # 还有别的使用者（组合页 / 交易页）时**不会被真正关掉**，那 26 路
            # 订阅就一直挂着 —— 每次 wait_update 都要为这几十个没人看的合约
            # 走一遍回调，界面照样卡。
            #
            # `watch([])` 是幂等的：`want` 为空 ⇒ 把 `_watch` 里不在 want 的
            # 全部 pop 掉，天勤那边随之退订。退订之后再 close，顺序不能反。
            try:
                hs.watch([])
            except Exception:                           # noqa: BLE001
                pass
            hs.close()


class _Session:
    """一条会话：一个账户 + 一个线程 + 一个 worker + 它最近一次的账户快照。

    `state` 存最近一份快照：合并多会话时要用，而且某个账户断开之后，别的账户
    的快照还在（不能因为这一条没了就把整页清空）。
    """

    __slots__ = ("name", "spec", "backend", "worker", "thread",
                 "symbol", "period", "state", "ready")

    def __init__(self, name: str, spec, backend: str) -> None:
        self.name = name
        self.spec = spec
        self.backend = backend
        self.worker: LiveWorker | None = None
        self.thread: QThread | None = None
        self.symbol = ""
        self.period = ""
        self.state = None
        #: 真的连上了（worker 发了 `ready`）。**不能用「会话对象存在」当判据**：
        #: 登录失败 / 还在登录时对象也在，那样界面上会显示「登出」、登录结算还会
        #: 把它算成已连接（2026-12-09 现场：只登上两户却报 4/5）
        self.ready = False


# 纯行情会话（`spec=None`，研究页的「启动实时」）在注册表里用的键。用 `\x00`
# 打头是为了不可能撞上任何一个真账户名。
MARKET_KEY = "\x00market"


def _session_key(spec) -> str:
    """账户名就是会话键。`spec=None` 是纯行情会话。"""
    if spec is None:
        return MARKET_KEY
    return str(getattr(spec, "name", "") or MARKET_KEY)


def _as_list(spec) -> list:
    if spec is None:
        return [None]
    if isinstance(spec, (list, tuple)):
        return list(spec) or [None]
    return [spec]


#: 串行登录的顺序（用户 2026-12-03 17:57）：**先 CTP，再天勤，最后融航**。
#:
#: 以前是一批账户**同时**起线程：4 个账户几乎同一刻 `Init()` 连前置，11-27 就是
#: 这么挂的（CTP 前置并发受限，谁先谁后不确定）；天勤那条又要跑 Python 侧握手，
#: 和柜台挤在一起时「第一根 bar 收不到」的概率明显变高。一次连一个，前一户
#: 就绪（或失败）再起下一户，顺序也就固定了。
LOGIN_ORDER = {"ctp": 0, "tq": 1, "rohon": 2}


def _login_rank(spec) -> int:
    """这个账户在串行登录里排第几。认不出的后端排最后（不丢、不乱序）。"""
    back = str(getattr(spec, "backend", "tq") or "tq")
    return LOGIN_ORDER.get(back, len(LOGIN_ORDER))


def _merge_pend(cur: list, new: list, busy: set) -> list:
    """把新点的一批账户并进**还没跑完**的登录队列：去重 + 稳定排序。

    元素是 `(spec, name, ctx)`，`ctx` 是这户要连的 `(品种, 交易所, 周期, 要不要
    补历史)` —— 每户各带一份，才允许「先点连接连 5 户，中途又单独登录第 6 户」。

    `busy` 是「已经在队列里或正在连」的账户名，新来的同名直接丢掉：同一账户
    同一刻只允许一条登录线程（两条会各自 `Init()`，柜台按后登的为准，先登那条
    从此收不到任何回报）。

    排序按 `_login_rank`（柜台 → 天勤 → 融航），同一后端保持点选先后（`sort`
    是稳定的）。已经在队里的也一起重排 —— 用户的期望始终是「柜台先登」。
    """
    out = list(cur)
    seen = set(busy) | {n for _s, n, _c in out}
    for item in new:
        name = item[1]
        if name in seen:
            continue
        seen.add(name)
        out.append(item)
    out.sort(key=lambda it: _login_rank(it[0]))
    return out


class _SessionEvents(QObject):
    """在控制器线程接收回调，旧会话迟到的通知不能影响同名新会话。"""
    def __init__(self, controller, session):
        super().__init__(controller)
        self.ctl, self.session = controller, session

    def current(self):
        return self.ctl._sessions.get(self.session.name) is self.session

    @Slot(str)
    def ready(self, key):
        if self.current():
            self.ctl._on_ready(self.session.name, key, self.session.worker)

    @Slot(str)
    def failed(self, msg):
        if self.current():
            self.ctl._on_failed(self.session.name, msg, self.session.worker)

    @Slot(object)
    def bars(self, df):
        if self.current():
            self.ctl._on_bars(self.session.name, df)

    @Slot(object)
    def aux(self, snap):
        if self.current():
            self.ctl._on_aux(self.session.name, snap)

    @Slot(object)
    def state(self, state):
        if self.current():
            self.ctl._on_state(self.session.name, state)

    @Slot()
    def finished(self):
        if self.current():
            self.ctl._on_thread_finished(self.session.name, self.session.thread)
        else:
            self.ctl._finish_close(self.session.name, self.session.thread)
        self.deleteLater()


class LiveController(QObject):
    """主线程这一侧：起停线程、转发信号、排队界面操作。

    内部是一张**会话注册表** `{账户名: _Session}`。`start()` 可以一次登录一批
    （「连接」按钮），也可以只登录一个（账户表每行的「登录」按钮），已经连着的
    账户一律不动 —— 这正是「逐账户独立登录 / 登出」的实现方式。
    """

    bars = Signal(object)
    aux_snapshot = Signal(object)   # 日内现算的展期 / IV 摘要
    state = Signal(object)
    log = Signal(str)
    failed = Signal(str)
    started = Signal(str)
    stopped = Signal()
    all_ready = Signal()            # 串行登录排完队（全部连上或失败）
    #: **天勤那一户**就绪（行情源可用）。定时登录后启策略等的是它，不是
    #: `all_ready`（2026-12-10 用户）：「只要天勤行情源的账户登录成功，就可以
    #: 启动全部策略了，因为策略可能要用到天勤的行情源来补数据」。
    #: 为什么不等 `all_ready`：CTP 三户串行登录能拖几分钟，而策略启动**不依赖**
    #: CTP 就绪 —— 它只是"之后要下单"才用得到。等全部连上，用户看到的就是
    #: 「账户都登录好了，策略却一条没起」。
    #: 只发一次（同一批里天勤可能被多个入口触发 ready）。
    feed_ready = Signal()
    order_sent = Signal(str)
    quote_got = Signal(object)      # 下单面板「填最新价」的回执（异步）
    sessions = Signal(object)       # 当前连着哪些账户（set[str]）

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._sessions: dict[str, _Session] = {}
        self.spec = None
        self.key = ""
        self.feed = ""
        # 这条会话实际用的周期。`_on_live_started` 里不能拿研究页当前选的周期
        # 去猜 —— 交易页连的时候可能按 5m 连，而研究页正停在日线上。
        self.period = ""
        # `started` 只在「第一个就绪的会话」上发一次：三条会话同一个品种，发三次
        # 会让上层把 K 线状态重置三遍（每遍都要重读一次本地历史）
        self._emitted_key = ""
        self._stop_notified = False
        # 串行登录：待登队列（每项带自己的品种/周期参数）、正在登的那个
        self._closing_threads = {}
        self._login_pend: list = []
        self._login_one = ""
        self._login_active = False
        #: 这一批里天勤是否已经报过就绪（`feed_ready` 只发一次）
        self._feed_ready_sent = False
        # 「这一批排完了」的延迟投递：这一拍里刚失败的会话可能还没摘掉，当场
        # 结算会把没连上的账户算成已连接。用**自家**的 QTimer（不是模块级
        # `QTimer.singleShot`）：控制器被回收时定时器跟着走，不会回调到野对象上
        self._all_ready_timer = QTimer(self)
        self._all_ready_timer.setSingleShot(True)
        self._all_ready_timer.timeout.connect(self._emit_all_ready)

    def live_api(self):
        """**已有会话**的天勤 api（只读；没有就 None）。

        给「查看回测」补那一段缺失行情用（第 ② 层）：连着的会话拿得到最新 K 线，
        就不该再新建一条登录 —— 用户 2026-12-03：「共用天勤已有的行情源会话
        不就可以了吗」。只读，不改任何会话状态。
        """
        for sess in self._sessions.values():
            worker = getattr(sess, "worker", None)
            hubs = getattr(worker, "hubs", None) or {}
            if not hubs:
                continue
            hub = hubs.get(getattr(worker, "feed", "")) or next(iter(hubs.values()))
            api = getattr(hub, "api", None)
            if api is not None:
                return api
        return None

    # ---- 注册表 ----

    @property
    def running(self) -> bool:
        """有没有任何一条会话在跑。上层只关心「连没连上」时用这个。"""
        return bool(self._sessions)

    @property
    def running_names(self) -> set:
        """连着哪些**账户**（纯行情会话不算账户）。"""
        return {n for n in self._sessions if n != MARKET_KEY}

    def is_running(self, name: str) -> bool:
        return str(name or "") in self._sessions

    def is_connected(self, name: str) -> bool:
        """这一户**真的连上了**（worker 报过 ready），不是「会话对象还在」。"""
        sess = self._sessions.get(str(name or ""))
        return bool(sess is not None and sess.ready)

    @property
    def ready_names(self) -> set:
        """真连上的账户名（纯行情会话不算账户）。"""
        return {n for n, s in self._sessions.items()
                if s.ready and n != MARKET_KEY}

    @property
    def login_busy(self):
        return self._login_active or bool(self._login_pend)

    @property
    def ready_tq_names(self):
        return {name for name in self.ready_names if self._sessions[name].backend == "tq"}

    def _primary(self) -> _Session | None:
        """K 线与盘口的来源。多柜台时认 `feed` 指定的那家，否则取第一条。"""
        if self.feed:
            for s in self._sessions.values():
                if s.backend == self.feed:
                    return s
        return next(iter(self._sessions.values()), None)

    def _session_for(self, account: str = "") -> _Session | None:
        """账户名 → 它那条会话。没指定（自动交易链路不传）就退回主会话。"""
        name = str(account or "")
        if name and name in self._sessions:
            return self._sessions[name]
        if name:
            for s in self._sessions.values():
                if getattr(s.spec, "name", "") == name:
                    return s
        return self._primary()

    def _merged(self):
        parts = [(s.backend, s.state) for s in self._sessions.values()
                 if s.state is not None]
        return merge_states(parts, self.feed)

    def _emit_state(self) -> None:
        self.state.emit(self._merged())

    def _emit_sessions(self) -> None:
        self.sessions.emit(self.running_names)

    # ---- 起停 ----

    def start(self, spec, symbol: str, exchange: str, period: str,
              need_history: bool = True, feed: str = "",
              aux_keys=None) -> None:
        """登录账户。`spec` 可以是一个、也可以是一批；**已经在跑的账户不动**。

        `feed` 是行情源（`tq` / `ctp` / `rohon`），多柜台同时登录时才需要传；
        空表示按固定顺序挑第一个连上的。**只传一次就记住** —— 单点某个账户登录
        时界面不会传 feed，不能把它清掉。

        🔴**一次只连一个账户**（用户 2026-12-03 17:57）：按 CTP → 天勤 → 融航
        排队，前一户就绪或失败之后才起下一户。见 `LOGIN_ORDER`。
        """
        if feed:
            self.feed = feed
        self.spec = spec
        self.period = period
        self.aux_keys = list(aux_keys or [])
        ctx = (symbol, exchange, period, need_history)
        items = []
        for s in _as_list(spec):
            name = _session_key(s)
            old = self._sessions.get(name)
            if old is not None:
                # 已经连着了：品种 / 周期没变就原样留着。重复 start 等于把用户
                # 刚点的那条会话掐掉再重开，盘口会闪一下、委托列表也会空一拍
                if old.symbol == symbol and old.period == period:
                    continue
                self.stop_one(name, wait=True)
            items.append((s, name, ctx))
        # 🔴 并进**正在跑的那条队列**，别覆盖（2026-12-09 用户）：
        # 原来这里是 `self._login_pend = pend`。5 个账户串行登录时，用户等急了
        # 随手点某一行的「登录」，队列当场被换成那一个 —— 剩下几个（现场正是
        # 「天勤18051802657」）连一行日志都没有就不再登了，界面上也看不出漏了谁。
        # 同一个账户已经在队里的直接丢掉：同一刻只许一条登录线程。
        busy = {n for _s, n, _c in self._login_pend}
        before = len(self._login_pend)
        self._login_pend = _merge_pend(self._login_pend, items, busy)
        added = len(self._login_pend) - before
        if self._login_pend:
            if self._login_active:
                # 已经有一户在登：新来的排到队尾，等它结束自然轮到
                if added > 0:
                    self.log.emit(f"登录队列里还有 {before} 个，这次追加 {added} 个"
                                  "（一次只登一户，排在后面）")
                else:
                    self.log.emit("这些账户已经连着、或者在排队 / 正在登录，不重复登录")
                return
            self._all_ready_timer.stop()
            self._feed_ready_sent = False
            self._login_active = True
            self._start_next_login()
            return
        self.log.emit("这些账户已经连着，不重复登录")

    def _start_next_login(self) -> None:
        """起待登队列里的下一个账户；队列空了就宣布这一批结束。"""
        while self._login_pend:
            name = self._login_pend[0][1]
            if name in self._closing_threads:
                _account_log(name, "等待上一条会话退出后再登录")
                return
            spec, name, ctx = self._login_pend.pop(0)
            if name in self._sessions:
                continue            # 排队期间被别的路径连上了，跳过
            self._login_one = name
            self.log.emit(f"登录排队：正在连「{name}」"
                          f"（还剩 {len(self._login_pend)} 个）"
                          if self._login_pend else f"登录排队：正在连「{name}」")
            self._start_one(spec, name, *ctx)
            return
        self._login_one = ""
        if self._login_active:
            self._login_active = False
            # 「全部排完」的时刻：定时登录要等这一刻再启动策略 —— 串行之后这个
            # 时刻是确定的，不用再像以前那样「第一个连上就当全连上了」。
            # 🔴 **延到下一拍再发**：这一拍里刚失败的那一户的会话可能还没从
            # `_sessions` 里摘掉（`_on_failed` 里 `_login_step_done` 先跑、
            # 失败的那条后摘），当场结算会把没连上的账户算成「已连接」
            # （2026-12-09：只登上天勤两户，却报 4/5）。
            self._all_ready_timer.start(0)

    def _emit_all_ready(self) -> None:
        """真的发 `all_ready`。队列里又排进新账户时不要发错的「全部就绪」。"""
        if self._login_active or self._login_pend:
            return
        self.all_ready.emit()

    def _login_step_done(self, name: str) -> None:
        """某一户登录结束（就绪 / 失败 / 线程退出），轮到下一户。

        三处回调都会调它（`_on_ready` / `_on_failed` / `_on_thread_finished`），
        所以必须按 `_login_one` 判重 —— 同一个账户失败之后线程还会退一次，
        不判就会把队列一次吃掉两个。
        """
        if name and name == self._login_one:
            self._login_one = ""
            self._start_next_login()

    def _start_one(self, spec, name: str, symbol: str, exchange: str,
                   period: str, need_history: bool) -> None:
        sess = _Session(name, spec, (getattr(spec, "backend", "tq") or "tq"))
        sess.symbol, sess.period = symbol, period
        worker = LiveWorker(spec, symbol, exchange, period, need_history,
                            self.feed, aux_keys=getattr(self, "aux_keys", []))
        thread = QThread(self)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        events = _SessionEvents(self, sess)
        worker.ready.connect(events.ready)
        worker.bars.connect(events.bars)
        worker.aux_snapshot.connect(events.aux)
        worker.state.connect(events.state)
        worker.log.connect(self.log)
        worker.failed.connect(events.failed)
        worker.order_sent.connect(self.order_sent)
        # `run()` 有两种提前返回：连接失败、行情中断。两种都不会回到 while 循环，
        # 而线程的事件循环还开着 —— 不显式 quit 的话 `finished` 永不发，
        # `stopped` 也就永远不发，界面会一直以为还连着。
        worker.failed.connect(thread.quit)
        # worker 循环结束就退线程，再让 Qt 回收
        thread.finished.connect(worker.deleteLater)
        thread.finished.connect(events.finished)
        thread.finished.connect(thread.deleteLater)
        sess.worker, sess.thread = worker, thread
        self._sessions[name] = sess
        self._stop_notified = False
        thread.start()
        self._emit_sessions()

    def stop(self, wait: bool = False) -> None:
        """断开**全部**账户。"""
        was_running = bool(self._sessions)
        self._login_pend.clear()
        self._login_active = False
        self._login_one = ""
        self._all_ready_timer.stop()
        for name in list(self._sessions):
            self.stop_one(name, wait=wait)
        if was_running and not self._stop_notified:
            self._stop_notified = True
            self._emitted_key = ""
            self.stopped.emit()

    @property
    def login_result_pending(self):
        return self._all_ready_timer.isActive()

    def _finish_close(self, name, thread):
        if self._closing_threads.get(name) is not thread:
            return
        del self._closing_threads[name]
        _account_log(name, "账户会话线程已退出")
        if self._login_active and not self._login_one:
            self._start_next_login()

    def stop_one(self, name: str, wait: bool = False) -> bool:
        """只断开这一个账户，其余会话照跑。返回是否真停了一条。"""
        queued = any(item[1] == name for item in self._login_pend)
        self._login_pend = [item for item in self._login_pend if item[1] != name]
        if queued and self._login_active and not self._login_one:
            self._start_next_login()
        sess = self._sessions.pop(str(name or ""), None)
        if sess is None or sess.worker is None:
            return False
        self._closing_threads[name] = sess.thread
        _account_log(name, "请求登出并断开连接" if sess.ready else "取消登录")
        sess.worker.stop()
        if wait:
            # 最多等 5 秒：worker 里可能正卡在 wait_update(0.8) 或一次下载里
            sess.thread.quit()
            if sess.thread.wait(5000):
                self._finish_close(name, sess.thread)
        else:
            sess.thread.quit()
        self._login_step_done(name)
        # 这一路的账户快照要立刻扔掉，不然界面上它还挂在那儿（数字不再更新，
        # 看着像「连着的账户不动了」）
        self._emit_state()
        self._emit_sessions()
        if not self._sessions and not self._stop_notified:
            self._stop_notified = True
            self._emitted_key = ""
            self.stopped.emit()
        return True

    # ---- worker 回传 ----

    def _on_ready(self, name: str, key: str, worker=None) -> None:
        sess = self._sessions.get(name)
        if sess is None:
            return
        if worker is not None and sess.worker is not worker:
            # 老线程迟到的 ready：同名账户已经重登过一条新会话，别拿它的 key
            return
        sess.ready = True
        # 天勤先就绪就先把策略拉起来（不等 CTP 串行登录排完）。
        # 判据是**这个账户自己的 backend**，不是「当前选中的行情源」——
        # 用户可能选 CTP 当行情源，但策略补历史仍然走天勤（见 `need_history`），
        # 所以只要有一户天勤连上就够启动了。
        try:
            if (str(getattr(sess, "backend", "") or "") == "tq"
                    and not self._feed_ready_sent):
                self._feed_ready_sent = True
                self.feed_ready.emit()
        except Exception:                    # noqa: BLE001 - 发信号不该影响登录
            pass
        self.key = key
        if key and key != self._emitted_key:
            self._emitted_key = key
            self.started.emit(key)
        self._emit_sessions()
        self._login_step_done(name)

    def _on_bars(self, name: str, df) -> None:
        """只转发**行情源**那一路的 K 线。

        两条会话各推一份同一品种的 bar，都往上画就是「一根 bar 反复重算」。
        """
        sess = self._primary()
        if sess is None or sess.name != name:
            return
        self.bars.emit(df)

    def _on_aux(self, name: str, snap) -> None:
        """日内现算值也只认行情源那一路，避免多会话互相覆盖。"""
        sess = self._primary()
        if sess is None or sess.name != name:
            return
        self.aux_snapshot.emit(dict(snap or {}))

    def _on_state(self, name: str, st) -> None:
        sess = self._sessions.get(name)
        if sess is None:
            return
        sess.state = st
        self._emit_state()

    def _on_failed(self, name: str, msg: str, worker=None) -> None:
        sess = self._sessions.get(name)
        if worker is not None and sess is not None and sess.worker is not worker:
            # 老线程迟到的失败：同名账户已经重登过一条新会话，别用它的错误去
            # 拆掉新会话（否则用户会看到「刚连上又显示未连接」）
            return
        _account_log(name, ("连接中断：" if sess and sess.ready else "登录失败：") + msg)
        # 只有一个账户时别加前缀（「天勤：还没连上柜台」读着别扭），多账户才加
        if len(self._sessions) > 1:
            msg = f"{name}：{msg}"
        self.failed.emit(msg)
        # 这一户失败了照样轮到下一户 —— 一个柜台连不上不该把整批登录卡住
        self._login_step_done(name)
        # worker 的 `failed` 只在**终止路径**发（没有可用的 hub / 行情源断了），
        # 所以这一户的会话当场就废了。**不能等 `finished`**：等它的话，登录结算
        # 和「登出」按钮都会把一条从没登上过的会话当成已连接（2026-12-09 现场：
        # 只登上天勤两户，界面却报 4/5 已连接，融航和 091435 的按钮还写着「登出」
        # —— 用户点它其实是断开，看着就像「手动点登录也没反应」）。
        if sess is not None and not sess.ready:
            self._drop_session(name, sess)

    def _drop_session(self, name: str, sess=None) -> None:
        """把一条会话从注册表里摘掉，并把界面/统计一起刷。

        `sess` 给了就只摘「还是这一条」的那个：连点登录时同名的新会话不能被
        老线程收尾时误删。
        """
        cur = self._sessions.get(name)
        if cur is None:
            return
        if sess is not None and cur is not sess:
            return
        self._sessions.pop(name, None)
        self._emit_state()
        self._emit_sessions()
        if self._sessions or self._stop_notified:
            return
        self._stop_notified = True
        self._emitted_key = ""
        self.stopped.emit()

    def _on_thread_finished(self, name: str, thread=None) -> None:
        cur = self._sessions.get(name)
        if thread is not None and cur is not None and cur.thread is not thread:
            # 这个名字已经换了一条新会话（连点「登录」/ 失败后马上重登）：
            # 老线程退出时不能把新的那条从表里删掉 —— 删了界面上就变成
            # 「明明连上了却显示未连接、下单说还没连柜台」
            return
        if cur is not None:
            _account_log(name, "账户会话已断开" if cur.ready else "登录线程已退出")
        # 先轮到下一户（串行登录）。`_start_one` 在返回前就把新会话登记进
        # `_sessions`，这样下面那句「全都断了」不会在「上一户刚退、下一户还没
        # 起来」的空档里误报一次 `stopped` —— `_on_stopped` 会清掉定时登录的
        # 「启动全部」标记，等于整批白跑。
        self._login_step_done(name)
        self._drop_session(name, cur)

    # ---- 界面操作：全部排队给 worker ----

    def place(self, symbol: str, direction: str, offset: str, volume: int,
              limit_price: float | None, account: str = "",
              source: str = "手动下单") -> bool:
        sess = self._session_for(account)
        if sess is None or sess.worker is None:
            self.failed.emit("还没连上柜台，无法下单")
            return False

        def job(hub):
            oid = hub.place(symbol, direction, offset, volume, limit_price,
                            account=account, source=source)
            self.order_sent.emit(oid)

        sess.worker.submit(job)
        return True

    def cancel(self, order_id: str, account: str = "") -> bool:
        sess = self._session_for(account)
        if sess is None or sess.worker is None:
            self.failed.emit("还没连上柜台，无法撤单")
            return False

        def job(hub):
            hub.cancel(order_id, account=account)

        sess.worker.submit(job)
        return True

    def set_target(self, symbol: str, volume: int, account: str = "") -> bool:
        """把某个合约的目标净仓交给 TargetPosTask（自动交易用）。"""
        sess = self._session_for(account)
        if sess is None or sess.worker is None:
            return False

        def job(hub):
            hub.set_target(symbol, volume, account=account)

        sess.worker.submit(job)
        return True

    def quote_of(self, symbol: str, account: str = "",
                 timeout: float = 3.0) -> bool:
        """取某个合约的最新价。**异步**：结果从 `quote_got` 回来。

        取价要等行情推一帧（天勤新订阅第一次是 NaN、CTP 要等柜台推 tick），
        放在主线程会把界面卡住 2~3 秒，所以排进 worker 队列。
        """
        sess = self._session_for(account)
        if sess is None or sess.worker is None:
            self.failed.emit("还没连上柜台，取不到最新价")
            return False

        def job(hub):
            try:
                info = hub.quote_of(symbol, account=account, timeout=timeout)
            except Exception as exc:  # noqa: BLE001 - 取价失败不该炸掉整条会话
                self.failed.emit(f"取最新价失败：{type(exc).__name__}: {exc}")
                return
            self.quote_got.emit(dict(info or {}, symbol=symbol))

        sess.worker.submit(job)
        return True

    def resubscribe(self) -> None:
        """让每条会话给「还没订当前品种」的 hub 补一次订阅（不重连账户）。"""
        for s in list(self._sessions.values()):
            try:
                s.submit(lambda hs: hs.resubscribe())
            except Exception:                    # noqa: BLE001
                pass

    def set_feed(self, key: str) -> bool:
        """把「K 线读哪条 hub」推给每个已连会话（后台线程执行）。

        返回是否有**至少一条**会话真的换过去了。全都没换（新源没有已登录账户）
        就返回 False，界面据此提示，而不是假装切成功。
        """
        k = str(key or "")
        if not k:
            return False
        try:
            sessions = list(self._sessions.values())
            # 「有没有该源的会话」由后端直接判，不必等后台线程回报（不阻塞界面）
            hit = any(str(getattr(s, "backend", "")) == k for s in sessions)
            self.feed = k
            if hit:
                for s in sessions:
                    s.submit(lambda hs, kk=k: hs.set_feed(kk))
            return bool(hit)
        except Exception:                        # noqa: BLE001
            return False

    def watch(self, symbols) -> bool:
        """让「报价」框盯一批合约（`SHFE.rb2601` 这种天勤写法）。

        **所有会话都订**，不按账户路由：报价框显示的是行情源那一路的价格，而
        行情源掉线时会在剩下的柜台里换一家 —— 只订当前选中账户那一路的话，换
        过去就全是「—」。`merge_states` 已经保证只把行情源那份画出来。

        **异步**：订上之后下一次 `state()` 才有数据（天勤要等第一帧 tick）。
        调用方负责去重 —— 本函数每次都真的排队，0.4 秒一次会刷满柜台日志。
        """
        syms = [str(s) for s in (symbols or ()) if str(s or "").strip()]
        if not syms:
            return False

        def job(hub):
            try:
                hub.watch(syms)
            except Exception as exc:  # noqa: BLE001 - 订不上只是那几行空着
                self.failed.emit(f"报价订阅失败：{type(exc).__name__}: {exc}")

        sent = 0
        for sess in list(self._sessions.values()):
            if sess.worker is None:
                continue
            sess.worker.submit(job)
            sent += 1
        return sent > 0
