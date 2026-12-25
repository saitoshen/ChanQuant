"""离线回放：拿一份保存好的配置，不碰界面，直接算出回测结果。

三处需要它：

- 「策略交易和组合」里双击一条策略，看它的 K 线 / 绩效 / 因子；
- 选中多条策略，出一份组合报告；
- ChanAgent 说「用双均线回测 RB」，结果要落在组合页而不是研究页。

这三件事都不该去动「策略研究」页那排控件 —— 那会把手上的配置冲掉，而且
用户切回来会发现界面莫名其妙变成了另一套参数。

所以这里把 `MainWindow.run_analysis` 里「选策略 → 跑因子 → 回测」那一段抽成
纯函数：输入只有行情表和 `StrategyConfig`，输出一个 `Replay`。视图层拿到
`Replay` 之后自己拼 `ViewCtx`（那是 GUI 的对象，`ttrade` 不该反向依赖 `gui`）。

## 和研究页的差别

- 机器学习模式同步算完，不起线程。研究页要线程是因为拖滑杆会反复重算，
  这里是一次性操作，阻塞几百毫秒可以接受，代码也少一半。
- 不处理实时行情。回放就是回放。
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace

import pandas as pd

from ttrade import costs
from ttrade import factor_strategy as fstrat
from ttrade import specs, strategy_filter as sfilter, symbols_info
from ttrade.backtest import BacktestConfig, bars_per_year, buy_and_hold, run_backtest
from ttrade.strategies import STRATEGIES, available_text, run_strategy

# 各市场的成本假设。`gui/app.py` 的 MARKETS 直接用这三项，保证「研究页算出来
# 的数」和「组合页回放出来的数」用同一套假设 —— 两边不一致的话，同一条策略在
# 两个页面显示不同收益，用户只会认为程序算错了。
MARKET_COST = {
    "us": {"fee": 0.0005, "slippage": 0.0005, "allow_short": False},
    "cn": {"fee": 0.0001, "slippage": 0.0002, "allow_short": True},
    "cn_stock": {"fee": 0.0008, "slippage": 0.001, "allow_short": False},
}

# A 股的交易所代号。期货的交易所是 SHFE / DCE / CZCE / INE / CFFEX / GFEX，
# 和这三个不重叠，所以「交易所名」足以判断市场，不必额外存一个 market 字段。
# 北交所（BSE）也是 A 股 —— 漏掉它会让 920xxx 这批票被当成期货去算手续费。
STOCK_EXCHANGES = ("SSE", "SZSE", "BSE")


def _ex_of_key(key: str) -> str:
    """从品种键反解交易所。

    `DataStore` 的键有两种写法，两种都要认：
    - 期货：`RB_SHFE`（下划线后缀）
    - A 股：`SSE.600000`（**点前缀**，代码本身就带交易所）
    - 美股：`AAPL`（没有交易所，返回空）
    """
    k = str(key or "").strip()
    if not k:
        return ""
    if "." in k:
        return k.split(".", 1)[0].upper()
    if "_" in k:
        return k.rsplit("_", 1)[-1].upper()
    return ""


def _market_of_ex(ex: str) -> str:
    ex = str(ex or "").upper()
    if ex in STOCK_EXCHANGES:
        return "cn_stock"
    return "cn" if ex else "us"


def market_of(cfg) -> str:
    """配置属于哪个市场。

    A 股和期货都带交易所，靠交易所名区分：`SSE` / `SZSE` 是 A 股，其余
    （SHFE / DCE / CZCE / INE / CFFEX / GFEX）是期货；交易所为空是美股。
    这个判据和「策略研究」页的 `self.market` 保持一致 —— 两边不一致的话，
    组合页会用期货的手续费去回放一条 A 股策略。

    🔴 多品种策略（板块级）没有 `symbol` / `exchange`，只有 `multi_symbols`。
    2026-11-16 之前这里只看 `exchange`，于是 **340 条板块级策略全被判成 `us`**：
    `key()` 也返回空串，界面按市场重建品种列表后一个都匹配不上，多品种勾选被
    清空 —— 用户看到的就是「注册时没存多品种信息，加载回来没了」。
    数据明明在 `multi_symbols` 里，错的是判据。所以交易所为空时**退到品种池
    第一个成员的交易所**，只有连品种池都没有才算美股。
    """
    ex = str(getattr(cfg, "exchange", "") or "").upper()
    if ex:
        return _market_of_ex(ex)
    for k in (getattr(cfg, "multi_symbols", None) or []):
        ex = _ex_of_key(k)
        if ex:
            return _market_of_ex(ex)
    return "us"


def default_allow_short(cfg) -> bool:
    """「允许做空」的默认值：**期货勾上，A 股 / 美股不勾**。

    这是唯一判据，别再在每个入口各写一份。以前是三处各写各的：
    研究页读 `MARKETS[市场]["allow_short"]`、策略库读 `note == "short"`、
    内置模板在 `to_config()` 里直接把 `note` 清空 —— 结果同一条期货策略换个
    入口进来，勾选状态就不一样：**34 条内置模板全部默认不勾**，而期货策略
    绝大多数是多空双向的（双均线、唐奇安、MACD 都要做空），不勾等于只剩半个
    策略，回测收益直接对不上策略说明。

    A 股不勾是因为融券做空对散户基本不成立（`cn_stock` 的 `allow_short` 本来
    就是 False）；美股同理（`MARKET_COST` 里也是 False）。
    """
    return bool(MARKET_COST.get(market_of(cfg), {}).get("allow_short", False))


def resolve_allow_short(cfg) -> bool:
    """这条配置**能不能做空** —— 全平台唯一判据（三态）。

    🔴 2026-11-16 之前这里有两个判据各说各话：
    - 回测 `make_bt()` / 实盘 `strategy_runner`：读 `note == "short"`；
    - 界面「允许做空」复选框：读 `note == "short" or default_allow_short(cfg)`。

    期货市场默认允许做空 ⇒ 界面勾着、回测里 `long_only=True`，**显示与执行
    不一致且不报错**。而 `note` 又被批量扫描脚本当成「批次标签」写进去
    （`sector-pack-v3` / `-q33` / `-m5b` / `-m5` / `-v2` / 无后缀），于是
    930 条扫出来的策略全部静默只剩多头：实测 417 条抽样里 86% 空头笔数=0、
    合计空头只占 7%，多头盈亏 1.31 亿 vs 空头 1.26 千万。

    `note` 三态（它是**备注**，但现在承担方向标记）：
    - `"short"`：显式允许做空；
    - `"long"`：显式只做多（界面取消勾选时写这个值）；
    - 其他（批次标签 / 空）：**按市场默认** —— 期货允许、A 股与美股不允许。

    关键在最后一档：批次标签不再有方向语义，所以「扫出来的策略」自动跟着市场
    默认走；而用户手动取消勾选仍然有效（写 `long`）。`short_only`（只做空）
    本身当然要允许做空，否则「只做空」会被 `long_only` 二次砍成不做。
    """
    if bool(getattr(cfg, "short_only", False)):
        return True
    note = str(getattr(cfg, "note", "") or "").strip()
    if note == "short":
        return True
    if note == "long":
        return False
    return default_allow_short(cfg)


def split_key(key: str, market: str = "") -> tuple[str, str]:
    """`StrategyConfig.key()` 的逆运算：把 `RB_SHFE` / `SSE.600000` / `AAPL`
    拆回 (代号, 交易所)。

    多品种配置里存的是**键**（`DataStore` 用的那个），要跑单品种回放就得拆开
    再拼一份只跑这一个品种的配置。A 股的键自带交易所前缀、美股根本没有交易所，
    一律按 `_` 拆会把 `SSE.600000` 拆成 ("SSE.600000", "")。
    """
    k = str(key or "")
    mk = market or ("cn_stock" if "." in k and k.split(".", 1)[0].upper()
                    in STOCK_EXCHANGES else "cn")
    if mk == "cn_stock":
        head, _, tail = k.partition(".")
        return (tail, head.upper()) if tail else (k, "")
    if mk == "us":
        return k, ""
    sym, _, ex = k.rpartition("_")
    return (sym, ex) if sym else (k, "")


def make_bt(market: str, allow_short: bool = False,
            cfg=None) -> BacktestConfig:
    """按市场成本建一份回测配置。`allow_short` 请传 `resolve_allow_short(cfg)`
    —— 别再自己写 `note == "short"`：`note` 只是备注，被批量脚本当成批次标签
    用过，照它判方向会让整批策略静默变成只做多（#145）。

    传了 `cfg`（`StrategyConfig`）就把仓位口径一起带过来：不传的话这里默认
    `sizing="unit"`，也就是「名义敞口 = 本金」，而研究页和实盘都是「资金 ÷
    每手保证金」—— 同一条策略在三个地方给出三个收益曲线，用户只会认为程序算错。
    """
    c = MARKET_COST.get(market) or MARKET_COST["us"]
    bt = BacktestConfig(
        fee_rate=c["fee"],
        slippage=c["slippage"],
        long_only=not (c["allow_short"] and allow_short),
    )
    if market == "cn":
        # 期货走「交易所手续费 + N 跳滑点」，按品种查 tick 和费率。
        # 没有 cfg（批量脚本自己造配置）时保持老口径，交给调用方覆盖。
        costs.apply(bt, getattr(cfg, "symbol", "") or "",
                    getattr(cfg, "exchange", "") or "",
                    getattr(cfg, "cost_profile", "") or None, market="cn")
    if cfg is None:
        return bt
    # 交易记录页要按品种分开看。品种只有一个来源：这次回测跑的是谁。
    # 放在这里是因为「策略交易 / 查看回测 / 研究页」三条路都经过 `make_bt`
    try:
        bt.symbol = str(cfg.key() or "")
    except Exception:  # noqa: BLE001 - 批量脚本自造的配置可能没有 key()
        bt.symbol = ""
    # 方向：`resolve_allow_short()` 是唯一判据（市场默认 + 兼容老 note），
    # `short_only` 是「禁止做多」。后者只有在允许做空的前提下才有意义
    bt.short_only = bool(getattr(cfg, "short_only", False)) and bt.long_only is False
    bt.sizing = getattr(cfg, "sizing", "") or "capital"
    bt.capital = float(getattr(cfg, "capital", 0) or 0)
    bt.risk_amount = float(getattr(cfg, "risk_amount", 0) or 20_000)
    bt.stop_atr_n = int(getattr(cfg, "stop_atr_n", 0) or 14)
    bt.stop_mult = float(getattr(cfg, "stop_mult", 0) or 5.0)
    bt.volume = int(getattr(cfg, "volume", 0) or 1)
    if market == "cn":
        # 合约乘数和保证金比例走「品种信息」：**实盘和回测现在共用这一张表**
        # （见 `strategy_runner._terms`）。表里没维护才退回 `specs` 的默认值 ——
        # 兜底率也必须和实盘那一侧一模一样，否则「漏填一格」就又变成两套手数。
        si = symbols_info.info(getattr(cfg, "symbol", "") or "",
                               getattr(cfg, "exchange", "") or "")
        bt.multiplier = float(si.get("mult") or 0) or 1.0
        bt.margin_rate = (float(si.get("margin") or 0)
                          or specs.margin_rate(getattr(cfg, "symbol", "") or ""))
    else:
        # 美股没有保证金这一说，全额买入。漏了这行就是拿 10% 保证金率
        # 给股票上 10 倍杠杆，收益曲线会离谱到一眼看出不对
        bt.multiplier, bt.margin_rate = 1.0, 1.0
    # 本金：净值曲线的起点。**不是** capital —— capital 只是「拿多少本金去开仓」，
    # 30% 的 100 万本金，曲线要从 100 万起步、按 30 万开仓，不能两个都写 30 万
    principal = float(getattr(cfg, "principal", 0) or 0)
    if principal > 0:
        bt.initial_cash = principal
    elif bt.capital > 0:
        # 老配置没有本金字段：退回老口径，曲线从分配资金起步
        bt.initial_cash = bt.capital
    return bt


def factor_config(d: dict) -> fstrat.FactorConfig:
    """把存下来的 dict 还原成 FactorConfig。

    过滤掉不认识的键：配置文件是跨版本存的，新版本删掉的字段留在 json 里
    会让 `FactorConfig(**d)` 直接 TypeError，而用户只是打开一个旧策略看看图。

    🔴 **没有 `window_unit` 的一律当「根」处理**（`window_unit="bar"`）。
    3.9.12 之前 window 存的是 bar 根数：库里有 778 条策略，1h 的 1764、
    30m 的 2822，都是「252 个交易日 × 每天根数」算出来的。按交易日读的话
    1h 上就变成 12348 根 ≈ 七年，`min_periods` 都凑不满 ⇒ 因子整条全空 ⇒
    策略静默空仓，而界面上只能看到「没信号」，查不到根上。老配置照旧按根用，
    一个数字都不动；新建的策略默认交易日。
    """
    known = fstrat.FactorConfig.__dataclass_fields__
    kw = {k: v for k, v in (d or {}).items() if k in known}
    if "window_unit" not in kw:
        kw["window_unit"] = "bar"
    return fstrat.FactorConfig(**kw)


def hold_text(bars: float, period: str, bars_per_year: float = 252.0) -> str:
    """平均持仓长度的可读写法。

    `avg_bars` 的单位是「根」，日线一根就是一天，分钟级一根只有几十分钟。
    统一写「天」会把 1 小时的 160 根说成 160 天（实际约 32 个交易日）。
    """
    if period in ("1d", "1d_tq"):
        return f"{bars:.0f} 天"
    bpy = float(bars_per_year or 252)
    days = bars / bpy * 365.25 if bpy > 0 else 0.0
    return f"{bars:.0f} 根（约 {days:.0f} 天）"


def _num(x) -> str:
    """两位小数；NaN / 缺失写「—」，除数为 0 的哨兵值（999）写「∞」。

    权益被亏穿时夏普 / 卡玛是 NaN（见 `backtest._metrics`），直接格式化会写出
    「nan」，模型读到也莫名其妙。盈利因子 / 平均盈亏比在没有亏损笔时给的是
    999，写 999.00 会被当成真算出来的倍数。
    """
    try:
        if x is None or x != x:
            return "—"
        v = float(x)
    except (TypeError, ValueError):
        return "—"
    return "∞" if v >= 999 else f"{v:.2f}"


def _pct(x) -> str:
    """百分比；None / NaN 写「—」。老结果里没有成本率这一项。"""
    try:
        if x is None or x != x:
            return "—"
    except TypeError:
        return "—"
    return f"{float(x) * 100:.2f}%"


def _money(x) -> str:
    """金额。老结果 / 还没接成本口径的路径没有这一项，写「—」。"""
    try:
        if x is None or x != x:
            return "—"
    except TypeError:
        return "—"
    return f"${float(x):,.0f}"


def summary(rp: "Replay", head: str, period: str) -> str:
    """把一次回放摊成一段纯文本。

    两个用处：Agent 页右下角的「运行输出」，以及模型自己发起回测时喂回去的
    那段结果。所以写的是**数字**，不是「回测完成」这种话 —— 模型要的就是数字，
    少一行它就要反过来问用户，而用户手上只有这张图。

    没有基准（组合报告）时省掉「基准 / 超额」两行：那两行写「—」只会让模型
    以为算失败，不如不写。
    """
    if rp.res is None:
        return ""
    # 组合报告没有「原始行情」这一说（几条曲线拼出来的），样本跨度就看资金
    # 曲线自己 —— 拿某一条成分的行情去报跨度，会少算或多算一截。
    idx = rp.raw.index if rp.raw is not None and len(rp.raw) else rp.res.equity.index
    if idx is None or not len(idx):
        return ""
    m = rp.res.metrics
    b = rp.bh.metrics if rp.bh is not None else None
    span = f"样本 {len(idx)} 根（{idx[0]:%Y-%m-%d} → {idx[-1]:%Y-%m-%d}）"

    title = f"{head} · {period}"
    if rp.label:
        title += f" · {rp.label}"
    lines = [title, span]
    lines.append(
        f"策略  本金 {m.get('initial_cash', 0):,.0f}"
        f"｜总收益 {m['total_return'] * 100:+.1f}%｜年化 {m['cagr'] * 100:+.2f}%"
        f"｜最大回撤 {m['max_dd'] * 100:.1f}%｜夏普 {_num(m['sharpe'])}"
        f"｜卡玛 {_num(m['calmar'])}"
    )
    if b is not None:
        lines.append(
            f"基准  本金 {b.get('initial_cash', 0):,.0f}"
            f"｜总收益 {b['total_return'] * 100:+.1f}%｜年化 {b['cagr'] * 100:+.2f}%"
            f"｜最大回撤 {b['max_dd'] * 100:.1f}%｜夏普 {_num(b['sharpe'])}"
        )
        lines.append(f"超额  {(m['cagr'] - b['cagr']) * 100:+.2f}%/年")
    lines.append(
        f"交易  {m['n_trades']} 笔｜胜率 {m['win_rate'] * 100:.0f}%"
        f"｜盈利因子 {_num(m.get('profit_factor'))}"
        f"｜平均盈亏比 {_num(m.get('payoff'))}"
        f"｜仓位时间 {m['exposure'] * 100:.0f}%"
        f"｜平均持仓 {hold_text(m['avg_bars'], rp.period, rp.bars_per_year)}"
    )
    # 成本单列：它已经从权益里扣掉了，但「花在哪」得能回答。每笔成本率用百分比
    # （成本 ÷ 成交额）而不是金额 —— 金额随本金和手数变，比例才是成本本身，
    # 也能直接对着成本档位看（3‱ 滑点 ≈ 0.03%）
    lines.append(
        f"成本  合计 {_money(m.get('total_cost'))}"
        f"｜每笔成本率 {_pct(m.get('cost_rate'))}"
        + (f"｜基准 {_money(b.get('total_cost'))}" if b is not None else "")
    )
    if getattr(rp, "short_only", False):
        lines.append(
            f"方向  只做空（禁止做多）｜空头 {m['n_short']} 笔"
            f"｜仓位时间 {m['exposure'] * 100:.0f}%"
        )
    elif not rp.long_only and m.get("n_short"):
        lines.append(
            f"方向  多头 {m['long_exposure'] * 100:.0f}% / 空头 {m['short_exposure'] * 100:.0f}%"
            f"｜空头 {m['n_short']} 笔"
        )
    return "\n".join(lines)


@dataclass
class Replay:
    """一次离线回放的全部产物。视图层要什么这里就有什么。"""

    df: pd.DataFrame | None = None          # 含 signal 列，画 K 线用
    raw: pd.DataFrame | None = None         # 原始行情，算因子评估用
    res: object | None = None               # backtest.Result
    bh: object | None = None                # 买入持有基准；组合没有
    label: str = ""
    family: str = "rule"
    rule_key: str = ""
    period: str = "1d"                      # 原始周期键（1d / 5m …），不是中文标签
    factor_cfg: object | None = None
    outcome: object | None = None           # fstrat.FactorOutcome
    keys: list = field(default_factory=list)
    filter_active: bool = False
    long_only: bool = False
    short_only: bool = False
    bars_per_year: float = 252.0
    error: str = ""
    # 截面策略的 (品种行情, CrossConfig, 分数面板)。「截面因子分析」要拿品种池
    # 重算横截面 IC，光有净值曲线画不出来
    cross: object | None = None
    # 多品种逐条的「含 signal 的行情」。组合页「K线与信号」页要按品种单独看，
    # 只给 `res.legs`（净值）画不出 K 线；重跑一遍回测又太贵，`run_multi` 手里
    # 本来就有每条的 df，顺手留一份（2026-11-25）
    leg_frames: dict[str, pd.DataFrame] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.res is not None and not self.error


WARMUP_BARS = 250      # 回测窗口前面多留几根，让均线一进入窗口就是暖的


def _as_day(v) -> pd.Timestamp | None:
    """把 `YYYY-MM-DD` / Timestamp / 空 收成「整日」。空和认不出来都返回 None。

    整日的理由和下面 `window()` 里那段话是同一个：窗口起点必须可比。带时间
    的 `end` 会漏掉当天的后半段（用户填 2025-06-30 想看的就是最后一整根）。
    """
    if v is None or v == "":
        return None
    if isinstance(v, pd.Timestamp):
        return None if pd.isna(v) else v.normalize()
    try:
        t = pd.Timestamp(str(v))
    except (ValueError, TypeError):
        return None
    if pd.isna(t):
        return None
    return t.normalize()


def range_of(cfg, live: bool = False) -> tuple[float, str, str]:
    """从配置里读区间三件套，返回 `(years, start, end)`。

    **判据只写在这里**，别在调用点各写一份 —— 实盘漏掉 `live` 那一句，`bt_end`
    设在过去就会把实盘算成「一根 K 线都没有」，界面上表现为策略突然全空仓，
    而配置看上去毫无问题。
    """
    years = getattr(cfg, "range_years", 0) or 0
    start = str(getattr(cfg, "bt_start", "") or "")
    end = str(getattr(cfg, "bt_end", "") or "")
    if start:
        years = 0.0      # 自定义起点优先，「近 N 年」作废（两者都生效会互相打）
    if live:
        end = ""         # 实盘永远到最新
    return years, start, end


def warmup_spec(cfg) -> tuple[int, int]:
    """原始指标预热根数 + 标准化历史。返回 (根数, 完整交易日数)。

    未启用因子的规则保留原来的预热。因子先生成原始序列，再做滚动标准化，
    两段串行依赖，不能只取较大的一个。老策略缺单位按根解释。
    """
    if cfg is None:
        return WARMUP_BARS, 0
    family = getattr(cfg, "family", "")
    if family not in ("factor", "cross") and not getattr(cfg, "factor_mode", ""):
        return WARMUP_BARS, 0
    raw = getattr(cfg, "factor_cfg", None) or {}
    fc = factor_config(raw) if isinstance(raw, dict) else raw
    try:
        n = max(1, int(fc.window))
    except (ValueError, TypeError, OverflowError):
        n = 252
    if getattr(fc, "_window_resolved", False) or str(fc.window_unit).strip().lower() == "bar":
        return WARMUP_BARS + max(60, n), 0
    return WARMUP_BARS, n


def _warm_start(df, i, spec):
    bars, days = spec
    if days and i:
        from ttrade.tqdata import trading_days

        # 只数窗口前已经结束的交易日。若首日的夜盘落在切点左边，
        # 它也属于首日，不能占用一个预热交易日的名额。
        td = df.get("trading_day")
        if td is not None:
            td = pd.to_datetime(td, errors="coerce")
        if td is None or td.isna().any():
            inferred = trading_days(df.index)
            inferred.index = df.index
            td = inferred if td is None else td.fillna(inferred)
        td = td.dt.normalize()
        if not td.is_monotonic_increasing:
            return 0  # 异常交易日标签时保留原始历史
        prior = td.iloc[:i]
        if i < len(df):
            prior = prior.iloc[:int(prior.searchsorted(td.iloc[i]))]
        unique = prior.unique()
        if len(unique) < days:
            return 0
        i = int(prior.searchsorted(unique[-days]))
    return max(0, i - bars)


def window_of(df: pd.DataFrame | None, cfg, live: bool = False):
    """`window()` 的配置版：一条策略从配置到区间只走这一个入口。"""
    years, start, end = range_of(cfg, live=live)
    return window(df, years, start=start, end=end, live=live, cfg=cfg)


def window(df: pd.DataFrame | None, years: float = 0,
           start=None, end=None, live: bool = False, *, cfg=None) -> pd.DataFrame | None:
    """截一段行情。三档区间，按优先级：

    1. `start` 给了就用它（`years` 作废）—— 用户在界面上填了精确日期；
    2. 否则 `years > 0` 按「最近 N 年」从末根往回推；
    3. 都没有 = 全部历史，原样返回（仍会按 `end` 砍尾巴）。

    `end` 空 = 到最新一根（**默认就是这样**，也是绝大多数人的用法）；给了就
    **含当日**（当天 5 分钟的所有 bar 都算）。`live=True` 时忽略 `end`。

    基础预热留 `WARMUP_BARS` 根，因子再按标准化单位向前扩展：直接从窗口起点开始算，MA200 之类要空转 200 根，
    日线近一年就只剩 40 根有信号 —— 图上看起来像「策略一直空仓」。
    留出预热段之后，窗口内的每一根都是有信号的；代价是窗口前那一段也进了
    指标计算，收益从预热段开始累计（预热段不开仓，对总收益几乎没有影响）。

    🔴 **起点必须落在整日上，不能落在「末根那一刻减 N 年」**（2026-11-23 用户
    三次强调「实盘引擎的开始时间要和回测的一致」）。按末根时刻算的话，回测的
    末根是 15:00 收盘、实盘的末根是盘中 14:37 那根，两个 `start` 差几个小时，
    `searchsorted` 就可能落在**相邻两根**上 ⇒ 进窗口的第一根不一样 ⇒ 后面
    整条状态机（谁先开的仓、开到第几根）全都跟着错开一根，手数自然对不上。
    折成整日之后，同一天跑的回测和实盘切出来的是**同一根**起始 bar。
    """
    if df is None or df.empty:
        return df
    try:
        years = float(years or 0)
    except (TypeError, ValueError):
        years = 0.0
    anchor = pd.Timestamp(df.index[-1]).normalize()
    st = _as_day(start)
    en = None if live else _as_day(end)
    if st is None and years > 0:
        st = anchor - pd.DateOffset(days=int(round(years * 365.25)))

    out = df
    if st is not None and st > pd.Timestamp(df.index[0]):
        i = int(df.index.searchsorted(st))
        out = df.iloc[_warm_start(df, i, warmup_spec(cfg)):]
    if en is not None:
        # 含当日：切到 `end` 的**次日零点之前**。直接拿 `end` 去 searchsorted
        # 会把当天第一根之后的全砍掉（日线上等于一根都不剩）
        j = int(out.index.searchsorted(en + pd.Timedelta(days=1)))
        if j < len(out):
            out = out.iloc[:j]
    return out



def _offline_frame_loader(key: str, market: str = ""):
    """离线回放读别的周期行情：本地主连（前复权）+ 衍生列，和研究页同口径。"""
    sym, ex = split_key(key, market)

    def _load(p: str):
        from ttrade import frame_build, tqdata
        d = tqdata.load_main(sym, ex, p, adjust="qfq")
        if d is not None and len(d) and sym and ex:
            try:
                d = frame_build.attach_aux(d, sym, ex, p)
            except Exception:                       # noqa: BLE001
                pass
        return d
    return _load


def run(cfg, df: pd.DataFrame | None, market: str = "",
        with_bh: bool = True, extra: dict | None = None,
        strategy_filter: dict | None = None, signal_cache=None) -> Replay:
    """按 `cfg` 跑一遍回测。出错不抛异常，写进 `Replay.error`。

    不抛异常是有意的：调用方是「双击一行看个图」，报错该显示在页面上，而不是
    变成一个没人接的 traceback。
    """
    mk = market or market_of(cfg)
    if df is None or df.empty:
        return Replay(error=f"{cfg.key()} 没有行情数据")

    # 配置里限定了回测区间就只算这一段。5 分钟十年 26 万根，跑因子评估 /
    # 机器学习要几十秒，而用户通常只想看最近两年。三档区间（年数 / 精确起止）
    # 的判据统一在 `range_of()` 里
    df = window_of(df, cfg)
    if df is None or len(df) < 2:
        return Replay(error=f"{cfg.key()} 在所选区间里没有足够的行情")

    period = getattr(cfg, "period", "") or "1d"
    bt = make_bt(mk, resolve_allow_short(cfg), cfg)
    # 年化口径跟着周期走：5 分钟一年一万多根，按 252 算夏普会虚高一个数量级
    bt.bars_per_year = bars_per_year(df.index)
    bpy = bt.bars_per_year

    family = getattr(cfg, "family", "rule") or "rule"
    rule_signal = None
    base = df
    label = ""
    rule_key = getattr(cfg, "rule_key", "") or ""

    if family == "rule":
        if rule_key not in STRATEGIES:
            # 配置是别处（Agent 动作块、手改 JSON）造出来的，`rule_key` 可能填成了
            # 显示名或者策略库模板名。报错带上可用代号，下一轮能自己改对
            return Replay(error=(f"平台没有这个策略：{rule_key or '（空）'}。"
                                 f"可用的代号有：{available_text()}"))
        rev = bool(getattr(cfg, "rule_reverse", False))
        try:
            params = dict(getattr(cfg, "rule_params", {}) or {})
            if signal_cache is not None:
                from ttrade.rule_incremental import RuleCache
                if signal_cache.rule_cache is None:
                    signal_cache.rule_cache = RuleCache()
                base = signal_cache.rule_cache.compute(df, rule_key, params, rev)
            else:
                base = run_strategy(df, rule_key, params, reverse=rev)
        except Exception as exc:  # noqa: BLE001
            return Replay(error=f"策略计算失败：{exc}")
        rule_signal = base["signal"].to_numpy(int)
        label = STRATEGIES[rule_key].label + ("（反向）" if rev else "")

    # 规则策略 + 按策略过滤：sid 非空就从策略库解析参考策略并校验品种/周期。
    # 调用方（界面 / 实盘）可以在主线程里把参考行情备好通过 `strategy_filter`
    # 传进来；没备就直接按同口径读本地 / 主连行情，保证离线回放独立可用。
    sf_payload = strategy_filter
    if sf_payload is None and family == "rule" \
            and getattr(cfg, "strategy_filter_sid", ""):
        key = getattr(cfg, "key", lambda: "")()
        try:
            sf_payload = sfilter.prepare(
                cfg, key, period, base_df=df,
                frame_loader=_offline_frame_loader(key, mk))
        except Exception as exc:  # noqa: BLE001
            return Replay(error=str(exc))
    if sf_payload is not None and rule_signal is not None:
        if not sf_payload or sf_payload.get("ref_df") is None \
                or sf_payload["ref_df"].empty:
            return Replay(error="按策略过滤：没有可用的参考策略或参考行情")
        try:
            out = sfilter.run_rule_with_strategy_filter(
                df, rule_signal, signal_cache=signal_cache, **dict(sf_payload))
        except Exception as exc:  # noqa: BLE001
            return Replay(error=f"按策略过滤计算失败：{exc}")
        flabel = f"{label} + 策略过滤（{out.label}）"
        try:
            res = run_backtest(out.df, bt, label=flabel)
        except Exception as exc:  # noqa: BLE001
            return Replay(error=f"回测失败：{exc}")
        bh = buy_and_hold(df, bt, short=bt.short_only) if with_bh else None
        return Replay(
            df=out.df, raw=df, res=res, bh=bh, label=flabel, family=family,
            rule_key=rule_key, period=period, outcome=out,
            filter_active=True, long_only=bt.long_only,
            short_only=bt.short_only, bars_per_year=bpy)

    # 规则策略 + 因子过滤：`factor_mode` 非空就说明这份配置带着过滤条件。
    # 因子策略本身当然也走这一段。
    mode = getattr(cfg, "factor_mode", "") or ""
    filter_active = family == "rule" and bool(mode)
    keys = list(getattr(cfg, "factor_keys", []) or [])
    if family == "rule" and not filter_active:
        try:
            res = run_backtest(base, bt, label=label)
        except Exception as exc:  # noqa: BLE001
            return Replay(error=f"回测失败：{exc}")
        bh = buy_and_hold(df, bt, short=bt.short_only) if with_bh else None
        return Replay(df=base, raw=df, res=res, bh=bh, label=label, family=family,
                      rule_key=rule_key, period=period, long_only=bt.long_only,
                      short_only=bt.short_only, bars_per_year=bpy)

    if not keys:
        return Replay(error=f"{cfg.title()} 没有选中因子，无法回放")
    if mode == "ml" and len(keys) < 2:
        return Replay(error="机器学习多因子至少需要 2 个因子")

    fc = factor_config(getattr(cfg, "factor_cfg", {}) or {})
    # 跨周期因子：调用方在主线程里把别的周期的行情读好（见 `period_frames`），
    # 这里只负责往下传。没配跨周期因子时 `extra` 是空的，行为与以前一致
    _extra = dict(extra or {})
    try:
        if rule_signal is None:
            out = fstrat.run_factor_strategy(df, mode or "single", keys, fc,
                                             extra=_extra, base_period=period,
                                             signal_cache=signal_cache)
        else:
            out = fstrat.run_rule_with_filter(df, rule_signal, mode or "single",
                                              keys, fc,
                                              extra=_extra, base_period=period,
                                              signal_cache=signal_cache)
    except Exception as exc:  # noqa: BLE001
        return Replay(error=f"因子计算失败：{exc}")

    if family == "factor":
        label = out.label
    else:
        label = f"{label} + 因子过滤（{out.pack.label}）"
    try:
        res = run_backtest(out.df, bt, label=label)
    except Exception as exc:  # noqa: BLE001
        return Replay(error=f"回测失败：{exc}")
    bh = buy_and_hold(df, bt, short=bt.short_only) if with_bh else None
    return Replay(
        df=out.df, raw=df, res=res, bh=bh, label=label, family=family,
        rule_key=rule_key, period=period, factor_cfg=fc, outcome=out, keys=keys,
        filter_active=filter_active, long_only=bt.long_only,
        short_only=bt.short_only, bars_per_year=bpy,
    )


def run_multi(cfg, frames: dict[str, pd.DataFrame], market: str = "",
              extras: dict[str, dict] | None = None,
              allow_partial: bool = False,
              strategy_filters: dict[str, dict] | None = None) -> Replay:
    """多品种等权回放的离线版本。组合页双击一条多品种策略走这里。

    和研究页的「多品种回测」是同一个口径：**每个品种各跑一遍**（各自的成本、
    乘数、保证金），再把归一化后的净值曲线取平均（`backtest.combine`）。
    不是「一个账户里按权重持有一篮子」—— 那是截面策略，两者别混。

    机器学习多一个分岔：配置里勾了「合并训练」（`factor_cfg["pooled"]`）时，
    和研究页一样**只训一个模型**（`run_pooled_strategy`），再拿同一个模型给
    每个品种出分数。以前这里不看 `pooled`，一律逐品种各训一遍 —— 于是同一份
    配置在两个页面跑出两条不同的净值，而且 19 个品种要多训 18 遍。

    返回的 `Replay` 里 `df` / `raw` 是空的：多品种没有「某一条策略的 K 线」，
    画 K 线会误导。视图那边用组合视图（绩效 / 交易记录 / 阶段）。
    """
    from ttrade.backtest import combine

    keys = [k for k in (frames or {}) if frames[k] is not None and len(frames[k]) > 1]
    if len(keys) < 2:
        return Replay(error=f"多品种至少要 2 个品种的行情，现在只有 {len(keys)} 个")
    mk = market or market_of(cfg)
    period = getattr(cfg, "period", "") or "1d"
    fc = factor_config(getattr(cfg, "factor_cfg", {}) or {})
    fkeys = [str(k) for k in (getattr(cfg, "factor_keys", []) or []) if k]
    pooled = (
        str(getattr(cfg, "family", "") or "") == "factor"
        and (getattr(cfg, "factor_mode", "") or "") == "ml"
        and bool(getattr(fc, "pooled", False))
        and len(fkeys) >= 2
    )
    results, named, failed = [], [], []
    leg_frames: dict[str, pd.DataFrame] = {}
    # 每个品种分到的本金 = 总本金 ÷ 品种数，和实盘 `children_of` 同一个口径。
    # 分母取**配置里勾的品种数**，不是「这次成功读到行情的品种数」—— 有品种
    # 读不到数据时整批会报错返回，不该因为少一个就悄悄把别人的钱分多。
    n_sym = len(getattr(cfg, "symbols", None) or keys) or len(keys)
    per_sym_principal = cfg.per_symbol_principal(n_sym)
    if pooled:
        # 区间要先裁：`run_pooled_strategy` 不认区间，喂进去多少就学多少。
        # 逐品种那条路是 `run()` 里裁的，这里得自己来（同一把尺子 `window_of`）
        win = {}
        for key in keys:
            w = window_of(frames[key], cfg)
            if w is not None and len(w) > 1:
                win[key] = w
        if len(win) < 2:
            return Replay(error="多品种在所选区间里没有足够的行情")
        try:
            outs = fstrat.run_pooled_strategy(win, fkeys, fc,
                                              extras=extras, base_period=period)
        except Exception as exc:  # noqa: BLE001 - 和 `run()` 一样，错误进 Replay
            return Replay(error=f"合并训练失败：{exc}")
        for key, df in win.items():
            out = outs.get(key)
            if out is None:
                failed.append(f"{key}：合并训练没有给出这个品种的预测")
                continue
            sym, ex = split_key(key, mk)
            one = cfg.clone(symbol=sym, exchange=ex, multi_symbols=[],
                            cross_symbols=[])
            one.principal = per_sym_principal
            bt = make_bt(mk, resolve_allow_short(one), one)
            bt.bars_per_year = bars_per_year(out.df.index)
            try:
                results.append(run_backtest(out.df, bt, label=out.label))
                named.append((key, results[-1]))
                leg_frames[key] = out.df
            except Exception as exc:  # noqa: BLE001
                failed.append(f"{key}：{exc}")
    else:
        for key in keys:
            sym, ex = split_key(key, mk)
            # 每个品种单独一份配置：成本、乘数、保证金都按它自己的算。共用一份会把
            # 上一个品种的 tick 带到下一个头上（研究页那边踩过同一个坑）
            one = cfg.clone(symbol=sym, exchange=ex, multi_symbols=[],
                            cross_symbols=[])
            one.principal = per_sym_principal
            sf = (strategy_filters or {}).get(key)
            if sf is None and getattr(cfg, "strategy_filter_sid", ""):
                try:
                    sf = sfilter.prepare(
                        cfg, key, period, base_df=frames[key],
                        frame_loader=_offline_frame_loader(key, mk))
                except Exception as exc:  # noqa: BLE001
                    failed.append(f"{key}：{exc}")
                    continue
            rp = run(one, frames[key], market=market, with_bh=False,
                     extra=(extras or {}).get(key), strategy_filter=sf)
            if not rp.ok:
                failed.append(f"{key}：{rp.error}")
                continue
            results.append(rp.res)
            named.append((key, rp.res))
            leg_frames[key] = rp.df
    if not results:
        return Replay(error="多品种一个都没跑出来：" + "；".join(failed[:4]))
    # 🔴 掉了腿就必须报错，不能「有几个算几个」（2026-11-16 补）。
    # 以前只有「一条都没跑出来」才报错，跑出 1~N-1 条就**静默返回残缺组合** ——
    # 而多品种等权的分母是腿数，少一条腿就是另一条净值曲线：实测 9 品种 5m 那条
    # 在内存吃紧时只剩 1 条腿，笔数 3649 → 151、卡玛 0.56 → 0.29，界面上看不出
    # 任何异常，只会觉得「这策略最近变差了」。这类失败多数是 OOM（5m 单帧 60~81MB，
    # 9 个品种连 replay 的工作副本一起要 1GB 以上）。
    # 真的要「有就画」，显式传 `allow_partial=True`，别让默认路径出错答案。
    if failed and not allow_partial:
        return Replay(
            error="多品种掉了 %d/%d 条腿（结果不可比，已拒绝返回）：%s"
                  % (len(failed), len(keys), "；".join(failed[:4]))
                  + "　—— 常见原因是内存不足或该品种行情太短")
    # 🔴 组合的「本金」是**一个账户**的钱，不是各品种之和。多品种等权是「同一个
    # 策略在 N 个品种上各跑一遍、净值取均值」；每条腿只带 1/N 的本金（见上面
    # `per_sym_principal`），归一化后再乘回**全额**本金，组合的金额才等于
    # 「一个 540 万的账户同时铺 27 个品种」的真实盈亏。
    # 拿 `results[0].initial_cash` 当基数会只剩 1/N —— 2026-11-19 之前这里就是这么错的
    base = float(getattr(cfg, "principal", 0) or 0) \
        or float((results[0].metrics or {}).get("initial_cash") or 0.0)
    res = combine(results, label=f"多品种等权 · {len(results)} 个",
                  initial_cash=base or 100_000.0)
    # 逐品种留给绩效页的「品种」下拉框：组合是等权的，切进去看单个品种才分得清
    # 是「每个都赚一点」还是「一个赚翻、其余全亏」。标签换成品种名 —— 每条腿
    # 原本的 label 是策略名（「唐奇安」），切过去图例上写着策略名会认不出是谁
    res.legs = {str(k): replace(r, label=str(k)) for k, r in named}
    bpy = bars_per_year(res.equity.index)
    # 方向标记同样走 `resolve_allow_short()` —— 这里是 #145 的漏网之鱼：上面每条
    # 腿都是逐品种 `run()`（判据已是三态），回填 Replay 的标记却还写着
    # `note == "short"`。后果是**执行双向、界面显示只做多**：批次标签
    # （`sector-pack-*`）在界面上被当成「只做多」，同一份配置两个答案。
    _bt = make_bt(mk, resolve_allow_short(cfg), cfg)
    return Replay(res=res, bh=None, label=res.label,
                  family=getattr(cfg, "family", "rule"),
                  period=period,
                  long_only=_bt.long_only, short_only=_bt.short_only,
                  bars_per_year=bpy, keys=keys, leg_frames=leg_frames)


#: `StrategyConfig` 的截面字段 → `CrossConfig` 的字段。**唯一一份映射表**。
#:
#: 🔴 为什么单独立一张表（2026-11-24）：这个映射以前散在 `run_cross()` 的一段
#: 二十多行构造函数里，漏一个不会报错、不会崩，只会跑出另一条曲线 —— 而界面
#: 上「同一份配置，组合页和研究页两个结果」是用户唯一能看到的症状，谁也说不清
#: 丢了哪一个。实测漏掉 `cross_pool_reb`（存 200 个交易日重排）时，池子变成
#: 每天重排，年化 128.98% → 71.90%、最大回撤 -209% → -514%，而交易次数一模一样。
#:
#: 自检 `_cross_cfg_passthrough` 就是照这张表逐字段比的，所以「又漏一个」会红。
CROSS_FIELDS: list[tuple[str, str]] = [
    ("mode", "cross_mode"),
    ("rebalance", "cross_rebalance"),
    ("rebalance_unit", "cross_rebalance_unit"),
    ("rebalance_time", "cross_rebalance_time"),
    ("top_pct", "cross_top_pct"),
    ("bot_pct", "cross_bot_pct"),
    ("weight", "cross_weight"),
    ("weight_scope", "cross_weight_scope"),
    ("tiers", "cross_tiers"),
    ("tier_units", "cross_tier_units"),
    ("pool_mode", "cross_pool_mode"),
    ("pool_keys", "cross_pool_keys"),
    ("pool_reverse", "cross_pool_reverse"),
    ("pool_top_pct", "cross_pool_pct"),
    # 🔴 筛池重排频率：`CrossConfig.pool_reb` 的默认值是 1（每个交易日重排），
    # 而策略库里存的是 127 / 200。漏这两行就是「每天重排 vs 半年重排」
    ("pool_reb", "cross_pool_reb"),
    ("pool_reb_unit", "cross_pool_reb_unit"),
    ("label_mode", "cross_label_mode"),
    ("factor_mode", "factor_mode"),
    ("factor_keys", "factor_keys"),
    ("factor_reverse", "factor_reverse"),
    ("factor_cfg", "factor_cfg"),
    ("timing_family", "timing_family"),
    ("timing_rule_key", "timing_rule_key"),
    ("timing_rule_params", "timing_rule_params"),
    ("timing_factor_mode", "timing_factor_mode"),
    ("timing_factor_keys", "timing_factor_keys"),
    ("timing_factor_reverse", "timing_factor_reverse"),
    ("timing_factor_cfg", "timing_factor_cfg"),
]


def cross_config(cfg, bt: BacktestConfig, period: str = "",
                 step1_frames=None, step2_frames=None):
    """`StrategyConfig` → `cross.CrossConfig`。**组合页和研究页共用这一处。**

    `long_only` / `short_only` 从 `bt` 取：它们已经过
    `resolve_allow_short()` 和「市场是否允许做空」两道判断，是唯一真源。

    `step1_period` / `step2_period` **只在这一份行情真拿到时才算数**，和
    `cross.run()` 里 `src = step1_frames if (cfg.step1_period and step1_frames)
    else frames` 是同一个判据。配了周期却没取到行情，就老老实实退回策略周期
    —— 留一个 `step1_period` 而不给行情，等于让引擎以为「第一步换周期了」却
    仍然用同一份数据。
    """
    from ttrade import cross as cross_engine

    vals = {}
    for dst, src in CROSS_FIELDS:
        vals[dst] = getattr(cfg, src, None)
    # 逐类清洗：跨版本存下来的 json 里可能有 None / 字符串化的列表
    def _lst(k, default):
        v = vals.get(k)
        return list(v) if isinstance(v, (list, tuple)) else list(default)

    def _dct(k):
        v = vals.get(k)
        return dict(v) if isinstance(v, dict) else {}

    def _num(k, default, cast=float):
        try:
            v = vals.get(k)
            return cast(v) if v not in (None, "") else cast(default)
        except (TypeError, ValueError):
            return cast(default)

    def _txt(k, default):
        v = vals.get(k)
        return (str(v) if v not in (None, "") else default) or default

    return cross_engine.CrossConfig(
        mode=_txt("mode", "hedge"),
        rebalance=max(1, _num("rebalance", 5, int) or 5),
        rebalance_unit=_txt("rebalance_unit", "bar"),
        rebalance_time=_txt("rebalance_time", ""),
        step1_period=str(getattr(cfg, "cross_step1_period", "") or "")
        if step1_frames else "",
        step2_period=str(getattr(cfg, "cross_step2_period", "") or "")
        if step2_frames else "",
        top_pct=_num("top_pct", 10.0),
        bot_pct=_num("bot_pct", 10.0),
        long_only=bool(bt.long_only),
        short_only=bool(bt.short_only),
        weight=_txt("weight", "risk"),
        weight_scope=_txt("weight_scope", "pooled"),
        tiers=max(0, _num("tiers", 0, int)),
        tier_units=[float(x) for x in _lst("tier_units", [])],
        pool_mode=_txt("pool_mode", "off"),
        pool_keys=_lst("pool_keys", []),
        pool_reverse=_dct("pool_reverse"),
        pool_top_pct=_num("pool_top_pct", 60.0),
        pool_reb=max(1, _num("pool_reb", 1, int) or 1),
        pool_reb_unit=_txt("pool_reb_unit", "day"),
        label_mode=_txt("label_mode", "volret"),
        # 查回测样本太短时，用这份 sid 找已训练好的截面 ML pkl 直接打分；
        # 研究页还没存成策略时 sid 为空，走原来的滚动训练/报错路径。
        ml_artifact_sid=str(getattr(cfg, "sid", "") or ""),
        # 自定义起止日要一路传给引擎：预热段只给因子暖机，不能进净值/交易记录
        bt_start=str(getattr(cfg, "bt_start", "") or ""),
        bt_end=str(getattr(cfg, "bt_end", "") or ""),
        period=period,
        factor_mode=_txt("factor_mode", "multi"),
        factor_keys=_lst("factor_keys", []),
        factor_reverse=_dct("factor_reverse"),
        factor_cfg=_dct("factor_cfg"),
        timing_family=_txt("timing_family", "rule"),
        timing_rule_key=str(vals.get("timing_rule_key") or ""),
        timing_rule_params=_dct("timing_rule_params"),
        timing_factor_mode=_txt("timing_factor_mode", "single"),
        timing_factor_keys=_lst("timing_factor_keys", []),
        timing_factor_reverse=_dct("timing_factor_reverse"),
        timing_factor_cfg=_dct("timing_factor_cfg"),
    )


def run_cross(cfg, frames: dict[str, pd.DataFrame], market: str = "",
              timing_extra: dict[str, dict] | None = None,
              factor_extra: dict[str, dict] | None = None,
              step1_frames: dict[str, pd.DataFrame] | None = None,
              step2_frames: dict[str, pd.DataFrame] | None = None,
              signal_cache=None) -> Replay:
    """截面策略的离线回放。组合页双击一条截面策略走这里。

    截面要的是**一批**品种的行情，调用方按 `cfg.cross_symbols` 各自取好再递进来
    —— 回放这一层不碰数据源，和研究页 / 批量脚本各用各的取数方式。

    🔴 **这里必须把 `cross_*` 字段一个不漏地搬进 `CrossConfig`**（2026-11-24）：
    漏一个不会报错，只会跑出另一条曲线，而用户看到的是「同一份配置，组合页
    和研究页两个结果」。实测「全品种截面对冲」：漏了 `cross_pool_reb`（存的是
    每 200 个交易日重排一次），默认落到 `pool_reb=1`（每天重排），于是
    年化 128.98% → 71.90%、最大回撤 -209% → -514%、夏普 0.85 → 0.45，
    交易次数却一模一样（245）—— 只看次数根本发现不了。

    `step1_frames` / `step2_frames` 是第一步（筛池）/ 第二步（排名）**专用周期**
    的行情，由调用方按 `cfg.cross_step1_period` / `cross_step2_period` 另外取好。
    传了才启用跨周期：没取到就别假装配上了，那会让两步都按策略周期算。

    返回的 `Replay` 里 `df` / `raw` 都是空的：截面策略没有「某一条策略的 K 线」，
    仓位是一篮子权重，画 K 线会误导。视图那边要用组合视图（绩效 / 阶段）。
    """
    from ttrade import cross as cross_engine
    from ttrade import tqdata

    mk = market or market_of(cfg)
    period = getattr(cfg, "period", "") or "1d"
    # 三套帧（主周期 / 第一步 / 第二步）都按同一段区间裁 —— 只裁主帧的话，
    # 自定义 `bt_end` 就只管住了 K 线，筛池和排名还在用区间外的因子值
    frames = {k: window_of(v, cfg) for k, v in (frames or {}).items()}
    frames = {k: v for k, v in frames.items() if v is not None and len(v) > 1}
    if step1_frames:
        step1_frames = {k: window_of(v, cfg) for k, v in step1_frames.items()}
    if step2_frames:
        step2_frames = {k: window_of(v, cfg) for k, v in step2_frames.items()}
    if len(frames) < cross_engine.MIN_CROSS:
        return Replay(error=(f"截面策略至少要 {cross_engine.MIN_CROSS} 个品种的行情，"
                             f"现在只有 {len(frames)} 个"))

    panel = cross_engine.close_panel(frames)
    if panel.empty:
        return Replay(error="这批品种没有可用的收盘价")
    bt = make_bt(mk, resolve_allow_short(cfg), cfg)
    bt.bars_per_year = bars_per_year(panel.index)

    ccfg = cross_config(cfg, bt, period=period,
                        step1_frames=step1_frames,
                        step2_frames=step2_frames)
    mode_cn = "截面对冲" if ccfg.mode == "hedge" else "截面选品种"
    fcn = {"single": "单因子", "multi": "多因子", "ml": "机器学习"}.get(
        ccfg.factor_mode, ccfg.factor_mode)
    label = (f"{mode_cn} · {fcn} · {len(frames)} 品种 · "
             f"{ccfg.step_text(fstrat.panel_density(frames, ccfg.period, panel.index))}调仓")
    # 下面这几段和研究页一个字不差地拼一遍。**不写出来就没法解释同一个策略
    # 为什么两条曲线差一倍**：以前这里只写到「每 10 天调仓」，先筛池 / 跨周期 /
    # 杠杆三件事全看不见，用户只能怀疑程序算错
    if ccfg.pool_keys:
        _pu = "月" if str(ccfg.pool_reb_unit) == "month" else "交易日"
        label += (f" · 先筛池 {ccfg.pool_top_pct:g}%"
                  f"/每{int(ccfg.pool_reb)}{_pu}")
    if ccfg.step1_period:
        label += f" · 第一步因子用{tqdata.PERIOD_LABEL.get(ccfg.step1_period, ccfg.step1_period)}"
    if ccfg.step2_period:
        label += f" · 第二步因子用{tqdata.PERIOD_LABEL.get(ccfg.step2_period, ccfg.step2_period)}"
    if ccfg.weight == "tier" and ccfg.tiers >= 2:
        label += f" · {ccfg.tiers} 档"
    try:
        _lev = float(cross_engine.leverage_vector(frames, bt).mean() or 1.0)
    except Exception:                        # noqa: BLE001 - 标签不能因它报错
        _lev = 1.0
    if abs(_lev - 1.0) > 1e-9:
        label += f" · ×{_lev:.1f} 杠杆"
    if signal_cache is not None and signal_cache.cross_cache is None:
        from ttrade.cross_incremental import CrossScoreCache
        signal_cache.cross_cache = CrossScoreCache()
    out = cross_engine.run(frames, ccfg, bt,
                           incremental=signal_cache.cross_cache if signal_cache else None,
                           profile=getattr(cfg, "cost_profile", "") or None,
                           label=label, timing_extra=timing_extra,
                           factor_extra=factor_extra,
                           step1_frames=step1_frames, step2_frames=step2_frames)
    if not out.ok:
        return Replay(error=out.error or "截面回测没有算出净值")
    res = cross_engine.to_result(out, label=label, step=out.step,
                                 bpy=bt.bars_per_year,
                                 initial_cash=bt.initial_cash)
    return Replay(res=res, bh=None, label=label, family="cross", period=period,
                  long_only=bt.long_only, short_only=bt.short_only,
                  bars_per_year=bt.bars_per_year,
                  leg_frames={k: v for k, v in (frames or {}).items()
                              if v is not None and len(v)},
                  cross=(frames, ccfg, out.score))
