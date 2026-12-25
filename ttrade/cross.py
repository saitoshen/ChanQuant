"""截面策略：把「谁强谁弱」当成信号，而不是「这一根该不该买」。

时序策略问的是「这个品种现在该不该持有」，截面策略问的是「这几个品种里谁最强、
谁最弱」。两个问题不一样，回测也不能共用一个引擎 —— 时序引擎一次只持有一个
品种的仓位，截面引擎每根 bar 要同时持有一篮子，多空两侧各一半。

两种玩法：

- **截面对冲**（`mode="hedge"`）：按截面分数排序，多最强的 top X%、空最弱的
  bottom X%，定期调仓。选中的多空品种**合在一起**按 `weight` 分钱，赚的是
  「强弱差」。（2026-11-23 之前是多空各占 50% 名义额、净敞口 ≈ 0；改成合并
  分钱之后两边不必等值，净敞口由两边的分数 / 波动和腿数天然决定。）
- **截面选品种 + 时序交易**（`mode="select"`）：**池内所有品种**都交给各自的
  时序策略（规则或因子），由时序信号决定这一腿是多是空还是空仓。截面不负责
  「挑几只」—— 挑几只由第一步的筛池决定，截面分数在这里只决定**池内谁多分点
  钱**（`weight="score"` / `"tier"`）。时序负责「什么时候」，截面负责「分多少」。

  两种模式对 `top_pct` / `bot_pct` 的用法不一样：对冲模式拿它定腿数，选品种
  模式**根本不看** —— 时序腿是逐品种独立开平的，先按截面砍掉一半品种等于替
  时序策略做了一半决定，而且「多最强的 X%、空最弱的 Y%」在只有一条腿的语境下
  也说不通（谁强谁弱已经由时序信号定了方向）。

分数怎么来：每个因子先算**时序**原值（复用 `factors.raw`），再在每根 bar 上做
**横截面** Z-score —— 这就是和时序因子策略最本质的区别。时序 Z-score 是「跟
自己的历史比」，截面 Z-score 是「跟同期的其他品种比」，后者才消得掉「整个板块
一起涨」这种共同因子。

成本按「换手 × 单边成本」扣：换手是权重变化的绝对值之和，单边成本按品种查
（`symbols_info` + `costs`）。不按笔数扣是因为截面策略天天在调仓，按笔算会把
成本算成 0。
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace

import math

import numpy as np
import pandas as pd

from ttrade import costs, daylimit, factors, symbols_info
from ttrade import factor_strategy as fstrat
from ttrade.backtest import BacktestConfig, Trade
from ttrade.strategies import STRATEGIES, run_strategy

# 横截面上至少几个品种有值，才算得出一组强弱。
# 2026-11-24 用户要求 3 → 2：两个品种已经能分出「一强一弱」，对冲模式正好
# 一边持一个；再少（1 个）就只是单边，不是横截面。所有截面入口（回测、研究
# 页、实盘 check_support、筛池）都读这一处，别再写死 3。
MIN_CROSS = 2


def round_lots(raw: float, prev: int = 0) -> int:
    """名义额折出来的手数 → **四舍五入取整**（用户 2026-11-24 明确口径）。

    🔴 不能用 Python 内建 `round()`：它是银行家舍入（round(2.5)=2），和
    「四舍五入」不是一回事。按绝对值 `floor(|x| + 0.5)` 再带回符号：
    1.5→2、2.5→3、−1.5→−2。

    回测（`to_result` 折手数）和实盘（`cross_live.targets_from_weights`）必须用
    同一份实现 —— 所以函数放在这里（无依赖），`cross_live` 直接引用，别各写一份
    迟早分叉。`prev` 只在 `raw` 是 NaN（没价 / 没乘数）时用来保持原仓。
    """
    try:
        raw = float(raw)
    except (TypeError, ValueError):
        return int(prev or 0)
    if not math.isfinite(raw):
        return int(prev or 0)
    if raw == 0:
        return 0
    sign = 1 if raw > 0 else -1
    return sign * int(math.floor(abs(raw) + 0.5))

# 风险平价用的波动率窗口（根）。60 根日线约三个月，5 分钟 48 根一天的话是
# 一天多一点 —— 都不至于慢到追不上波动率的变化，也不至于快到被一两根异常
# K 线带偏。少于 20 根算不出标准差时退回等权，别让新上市品种拿到 0 权重。
VOL_WINDOW = 60
VOL_MIN_OBS = 20

# 每折最多喂多少行给模型。截面是「品种 × 时间」堆起来的长表，6 个品种 × 十年
# 5 分钟就是 100 万行，一折要十几秒；几十折下来是几十分钟。树模型不缺这几百万
# 行里的重复信息，按等间隔抽到 2 万行，一折 0.5 秒左右，排序结论几乎不变。
ML_MAX_TRAIN_ROWS = 20_000


@dataclass
class CrossConfig:
    """截面策略的配置。`mode` 决定后面哪一组字段有效，无效的保留着不删。"""

    mode: str = "hedge"                 # hedge / select
    # 调仓间隔。`rebalance` 是**数量**，`rebalance_unit` 是单位：
    #   bar   —— 根（对冲模式用；5m 上 48 根约一天）
    #   day   —— 交易日
    #   month —— 自然月（按 21 个交易日折算）
    #
    # 为什么选品种模式按天 / 月给：那条路是「一篮子按权重整体换仓」，换一次等于
    # 把整篮子的仓位按新权重重下一遍，成本按换手吃。按「根」给的话 5 分钟周期上
    # 默认 5 根 = 25 分钟换一次，换手能把收益全吃掉 —— 而选品种本来就不该频繁。
    # 换算成根数要**按数据的实际密度**来（`bars_per_day`），不能写死 48：不同
    # 品种的夜盘时长不同，同一周期一天可能是 48 根也可能是 68 根。
    rebalance: int = 5
    rebalance_unit: str = "bar"         # bar / day / month
    # 日线篮子的固定调仓时刻 "HH:MM"；空 = 按品种自动定（见 cross_live）。
    # 配了它就用 5m 那根的价格做成交价（见 `_exec_close_panel`）。
    rebalance_time: str = ""
    # 腿数**只对冲模式用**。选品种模式下池内品种全进时序腿，这两个值不参与计算
    # （界面上也不显示）—— 见模块说明里那一段
    top_pct: float = 10.0               # 多头：选最强的百分之几
    bot_pct: float = 10.0               # 空头：选最弱的百分之几（可以和多头不同）
    long_only: bool = False             # 不允许做空（只做多）
    short_only: bool = False            # 禁止做多（只做空）；和上面互斥
    # risk = 风险平价（按波动率倒数分配，默认）；equal = 等权；score = 按分数加权
    # tier = 按分数分档给份数（见 tiers / tier_units）
    weight: str = "risk"

    # 资金分配的**范围**（只对冲模式用）：
    #
    #   pooled —— 多 + 空合在一张表里归一化（默认，2026-11-23 起的口径）。
    #             Σ|w| = 1×杠杆，**两边不必等值、净敞口不再钉 0**。
    #   legs   —— 多空各分一半，各自腿内归一化。Σ|w| 仍是 1，但多头合计
    #             恒等于空头合计，净敞口恒为 0。
    #
    # 为什么留 `legs` 这个口子：`pooled` 是用户明确要的新口径，但**外部策略
    # 复现需要老语义**。future_quant 的 HL point 截面对冲，组合日收益写的是
    # `Σ(w·r)/2` —— 多腿内 w 归一、空腿内 w 归一、各占半仓，那是「对冲」的
    # 定义式（净敞口恒 0）。用 pooled 跑它，多头波动低于空头时净敞口会自己
    # 变成多头，曲线和原策略不是一回事。
    #
    # 默认必须是 `pooled`：这是用户要的行为，不能让老语义偷偷回来。
    weight_scope: str = "pooled"        # pooled / legs

    # ---- 资金分档（`weight="tier"` 时生效，参考 HL-trend 的 4/2/1 份）
    #
    # 选出来的几只不该一样重：排第一的比排第三的确定性高得多。做法是把选中的
    # 那一批按分数降序切成 `tiers` 等份，第 i 份拿 `tier_units[i]` 份钱。
    tiers: int = 0                      # 0/1 = 不分档
    tier_units: list = field(default_factory=list)   # 空则按 2^(n-1) 递减

    # ---- 第一步：选品种池（可选）
    #
    # 两步走的意义：**过滤**和**排序**用的不是同一套因子。金额 / 持仓这类
    # 「能不能交易」的因子适合筛池，动量 / 基差这类「谁强谁弱」的因子适合排序。
    # 混在一张分数里，金额大的品种会因为「金额因子 z 值高」被排到前面，
    # 但它涨不涨是另一回事 —— 两件事搅在一起，权重就被流动性带偏了。
    pool_mode: str = "off"              # off / single / multi / ml
    pool_keys: list = field(default_factory=list)
    pool_reverse: dict = field(default_factory=dict)
    pool_top_pct: float = 60.0          # 池里保留分数最高的百分之几
    pool_min: int = 0                   # 池子至少留几个（不够就全留）
    # 多久重排一次池：数量 + 单位（day / month）。1 = 每个交易日重排，
    # 两次重排之间**沿用上一次的池**（判好的布尔蒙版 ffill 下去）。
    # 为什么要有这个：筛池因子是慢变量（成交额 20 日、持仓），每根 bar 重排
    # 一次不但是白算，盘中的抖动还会让边界品种进进出出、换手凭空变高。
    pool_reb: int = 1
    pool_reb_unit: str = "day"

    # 第一步（截面排名 + 筛池）用**哪个周期**的因子算。空 = 跟随策略周期。
    #
    # 为什么需要：5 分钟策略选品种，靠的往往是「日线成交额」这种慢变量 ——
    # 流动性是几天、几周的量级，用 5 分钟成交额去排名只会被当天的消息面带着
    # 走。反过来，5 分钟因子做排名等于让噪声决定买谁。
    #
    # 对齐规则见 `align_to_clock()`：源周期的分数整体 `shift(1)` 再 as-of 前向
    # 填充，**绝不让当天还没收完的那根参与排名**。
    step1_period: str = ""

    # 第二步（截面因子 / 排名 / 分强弱）用**哪个周期**的因子算。空 = 跟随策略周期。
    #
    # 和 `step1_period` **各自独立**（用户 2026-11-23 明确要求）：第一步拿日线
    # 成交额筛流动性，第二步完全可以拿 1 小时动量排强弱 —— 这两件事没有理由
    # 必须同一个周期。以前只有 `step1_period` 一个口子，第二步被迫跟着它走：
    # 为了「用日线筛池」不得不把「谁强谁弱」也换成日线，等于顺手换了一条策略。
    #
    # 因子表里那些带周期的实例（`mom_60@1w`）是**绝对周期**，不随这一项变；
    # 这一项只改「本周期」指的是哪一档。
    step2_period: str = ""

    # 策略本身的周期（`frames` 是哪一档）。跨周期因子要靠它算「基准时刻」——
    # 周线 bar 的数据要到那周最后一个交易日收盘才齐，日线 bar 要等到当天 15:00。
    # 空 = 不知道，按「时间戳就是决策时刻」处理（分钟级本来就该这样）
    period: str = ""

    # 查看回测的精确起止日（空 = 不设）。行情进来时前面留了 WARMUP_BARS 根
    # 给指标预热，但这些预热根**不能**进净值、权重和交易记录 —— 否则用户设
    # 2025-12-01，交易记录却从 2024-11-20（= 起点前 250 根）开始。判据统一在
    # 这里，和 replay.range_of() 的日期口径一致（含结束当日）。
    bt_start: str = ""
    bt_end: str = ""

    # 截面因子。三种模式和时序那边一样：single / multi / ml
    factor_mode: str = "multi"
    factor_keys: list = field(default_factory=list)
    factor_reverse: dict = field(default_factory=dict)
    factor_cfg: dict = field(default_factory=dict)   # 窗口 / 模型 / 训练窗口 …
    # 机器学习标签：excess = 收益 − 截面均值（老口径）
    #              volret = 收益 ÷ 波动 − 截面均值
    #              rank / volret_rank = 再转成截面分位
    label_mode: str = "volret"
    # 截面 ML 产物的策略 id。查回测时样本短到跑不了滚动训练，就用这份 id
    # 找到**已经训练好的 pkl** 直接打分（cross_ml.predict_panel）。空 = 不用产物。
    # 只有 replay.cross_config 会填它（从 StrategyConfig.sid），研究页没存过策略
    # 时为空 —— 那时短样本仍照原样报「样本太短」，不会静默拿别的策略的模型。
    ml_artifact_sid: str = ""

    # 选品种之后怎么交易（只对 select 生效）
    timing_family: str = "rule"         # rule / factor
    timing_rule_key: str = ""
    timing_rule_params: dict = field(default_factory=dict)
    timing_factor_mode: str = ""
    timing_factor_keys: list = field(default_factory=list)
    timing_factor_reverse: dict = field(default_factory=dict)
    timing_factor_cfg: dict = field(default_factory=dict)

    def n_legs(self, n_valid: int) -> int:
        """多头持几个品种（**只对冲模式有意义**）。至少 1 个，最多不超过有效
        品种数的一半。选品种模式不走这里 —— 池内品种全进时序腿。"""
        return _legs(n_valid, self.top_pct)

    def n_short_legs(self, n_valid: int) -> int:
        """空头持几个品种（只对冲模式有意义）。默认和多头一样，但可以单独调。"""
        return _legs(n_valid, self.bot_pct)

    def step(self, bars_per_day: float | None = None) -> int:
        """调仓间隔换算成**根数**。

        `bar` 单位直接返回；`day` / `month` 要乘「一天几根」。密度没给时按日线
        处理（1 根/天）—— 调用方几乎都是先拿到行情面板再算，只有标签、日志这类
        纯文字的地方可能不带密度。
        """
        n = max(1, int(self.rebalance or 1))
        unit = str(self.rebalance_unit or "bar").lower()
        if unit == "bar":
            return n
        days = n * (21 if unit == "month" else 1)
        bpd = float(bars_per_day or 1.0)
        return max(1, int(round(days * bpd)))

    def step_text(self, bars_per_day: float | None = None) -> str:
        """给人看的调仓间隔：`每 5 根` / `每 5 天` / `每 1 个月`。"""
        n = max(1, int(self.rebalance or 1))
        unit = str(self.rebalance_unit or "bar").lower()
        if unit == "month":
            return f"每 {n} 个月"
        if unit == "day":
            return f"每 {n} 天"
        return f"每 {n} 根"


def _legs(n_valid: int, pct: float) -> int:
    k = int(round(n_valid * float(pct or 0) / 100.0))
    return max(1, min(k, max(1, n_valid // 2)))


@dataclass
class CrossResult:
    equity: pd.Series
    weights: pd.DataFrame
    metrics: dict = field(default_factory=dict)
    label: str = ""
    legs: int = 0                       # 最近一次调仓持了几个品种
    n_rebalance: int = 0
    # 这次实际用的调仓间隔（**根数**，已按数据密度换算过）和密度。界面的绩效
    # 表按「调仓区间」切收益，得用同一个数；自己再调一次 `cfg.step()` 会因为
    # 拿不到密度而退回 1 根/天，区间数直接翻几十倍
    step: int = 1
    bars_per_day: float = 1.0
    error: str = ""
    # 逐笔交易（每腿「同向连续持仓」算一笔）。绩效页的「调仓 N 次」说的是调仓
    # 动作，交易记录说的是持仓段 —— 两个数本来就不一样
    trades: list = field(default_factory=list)
    # 截面分数面板。画「截面因子分析」要用，`score_panel` 已经算过一遍，丢掉
    # 就得重算十几秒
    score: pd.DataFrame | None = None
    # 第一步用**别的周期**时，那份还没搬到策略时钟上的分数（原周期）。因子分析
    # 要在它自己的周期上算 —— 把日线分数铺到 5 分钟每根 bar 上再算 IC，等于把
    # 同一个观测重复几十遍，t 值会被吹起来
    score_step1: pd.DataFrame | None = None
    # 逐品种拆账：键是品种代码，值是 {equity, trades, cost_pct, notional_pct}。
    # 绩效页的「品种」下拉框读它 —— 组合赚了 30% 不等于每个品种都赚，
    # 得能点进去看是哪个在赚、哪个在拖
    per_symbol: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.error and self.equity is not None and len(self.equity) > 1


# ------------------------------------------------------------------ 面板


def close_panel(frames: dict[str, pd.DataFrame]) -> pd.DataFrame:
    """收盘价面板（index × 品种）。缺口前向填充：一个品种停牌不该让整行作废。"""
    cols = {k: df["close"] for k, df in frames.items() if df is not None and len(df)}
    if not cols:
        return pd.DataFrame()
    return pd.concat(cols, axis=1).sort_index().ffill()


def open_panel(frames: dict[str, pd.DataFrame]) -> pd.DataFrame:
    cols = {k: df["open"] for k, df in frames.items() if df is not None and len(df)}
    if not cols:
        return pd.DataFrame()
    return pd.concat(cols, axis=1).sort_index().ffill()


def align_to_clock(panel: pd.DataFrame, index) -> pd.DataFrame:
    """把**别的周期**算出来的面板搬到策略的时钟上，只用已经收完的那一根。

    为什么不直接 `reindex(method="ffill")`：日线那根 K 线标的是**当天**，它的
    收盘价要到 15:00 才知道。5 分钟策略在当天 09:35 拿「当天的日线因子」排名，
    等于把收盘结果提前灌进上午的 bar —— IC 会被吹起来，实盘一上就露馅。

    所以先整体 `shift(1)`（丢掉当前这根，它还没收完），再按时间 as-of 前向填充。
    源周期比目标周期细的时候这条规则同样成立：1 小时 bar 标 10:00、11:00 才收完，
    10:35 那根 5 分钟 bar 只能看到 09:00 那根的结果。代价是窗口最前面一段没有
    分数（源周期第一根之前），那几根不参与排名，属于正常损耗。

    **和 `factor_strategy.align_to_base` 的关系**：日线级的结论完全一致（都是
    「当天收盘后才可用」）。分钟级源这边 `shift(1)` 会**多滞后一根** —— 5m 源
    下 10:05 拿到 09:55 那根（其实 10:00 那根本身已经收完），而 `align_to_base`
    准时换。多滞后属于保守方向（不会引入未来数据），所以这里不动：改它会让板块
    级 / 截面的既有回测数字整体变动，而收益只是一根 bar 的时效。
    """
    if panel is None or panel.empty:
        return pd.DataFrame(index=pd.Index(index))
    p = panel.sort_index()
    idx = pd.DatetimeIndex(index)
    out = p.shift(1).reindex(idx, method="ffill")
    out.index = pd.Index(index)
    return out


def _row_z(row: pd.Series) -> pd.Series:
    """一根 bar 上的横截面 Z-score。样本不足就整行 NaN（不硬算）。"""
    v = row.dropna()
    if len(v) < MIN_CROSS:
        return pd.Series(np.nan, index=row.index)
    sd = float(v.std(ddof=0))
    if not sd or sd != sd:
        return pd.Series(0.0, index=row.index)
    return (row - float(v.mean())) / sd


def _cross_z(panel: pd.DataFrame) -> pd.DataFrame:
    """整块面板一次算完横截面 Z-score。

    和逐行调 `_row_z` 等价，但快两个数量级：`DataFrame.apply(axis=1)` 要走
    Python 层，6 个品种 × 8 个因子 × 3 万根就是 150 万次函数调用，一次回测
    要七十秒 —— 拖一下「调仓间隔」就卡住。pandas 的 `mean/std(axis=1)` 是
    按列向量化的，同样的数学，毫秒级。

    口径必须和 `_row_z` 完全一致：`ddof=0`、缺值跳过、有效样本不足 `MIN_CROSS`
    整行 NaN、横截面全一样（std=0）时记 0（没有强弱可分，不是 NaN）。
    """
    n = panel.notna().sum(axis=1)
    mean = panel.mean(axis=1)
    sd = panel.std(axis=1, ddof=0)
    z = panel.sub(mean, axis=0).div(sd.replace(0.0, np.nan), axis=0)
    z = z.mask(sd.eq(0.0), 0.0)
    return z.mask(n < MIN_CROSS)


def _factor_cfg(cfg: "CrossConfig"):
    """截面因子那一套参数（窗口 / 模型 / 训练窗口 …）转成 `FactorConfig`。

    和 `replay.factor_config` 同一条兼容规则：存档里没有 `window_unit` 的
    （3.9.12 之前存的）一律按 **bar 根数** 读，见那里那段说明。
    """
    d = dict(getattr(cfg, "factor_cfg", None) or {})
    kw = {k: v for k, v in d.items()
          if k in fstrat.FactorConfig.__dataclass_fields__}
    if "window_unit" not in kw:
        kw["window_unit"] = "bar"
    return fstrat.FactorConfig(**kw)


def _rev_of(spec, rev) -> bool:
    """这个因子实例要不要反着用。

    「反」是按因子行勾的，存的是纯键；实例 id（`mom_60@1w`）是同一个因子的
    另一份。两处都认，才不会出现「勾了反转但周线那一份没反」。
    """
    return str(spec) in rev or factors.split_spec(spec)[0] in rev


def _inst_period(spec: str, fcfg) -> str:
    """因子实例的周期。实例 id 里带了就用它，否则查老配置的 `factor_periods`。"""
    _b, p = factors.split_spec(spec)
    if p:
        return p
    if isinstance(fcfg, dict):
        d = fcfg
    else:
        d = dict(getattr(fcfg, "factor_periods", None) or {})
    return str((d or {}).get(str(spec), "") or "")


def score_panel(frames: dict[str, pd.DataFrame], keys: list[str],
                reverse: dict | None = None, mode: str = "multi",
                fcfg=None, progress=None, cancel=None,
                label_mode: str = "volret",
                factor_extra: dict[str, dict] | None = None,
                base_period: str = "",
                ml_collect: dict | None = None, incremental=None,
                cache_key="rank") -> pd.DataFrame:
    """截面合成分数。三种模式和时序那边对齐：单因子 / 多因子 / 机器学习。

    - `single`：取第一个因子，横截面 Z-score
    - `multi`：每个因子先横截面 Z-score，再按方向取号、等权平均
    - `ml`：把所有品种的样本堆成一张长表，滚动训练一个「相对强弱」模型

    因子在某个品种上没数据（美股没持仓量、新品种没有展期）就留 NaN，合成分数
    会自动跳过 —— 一个品种缺一个因子不该让整组排名作废。

    `label_mode` 只对 ml 生效，口径见 `ml_score_panel`。

    `keys` 可以是因子实例（`mom_60@1w`）：同一个因子在几个周期上各算一份、
    各占一列。    `factor_extra` 是这些实例要用的别的周期行情
    `{品种: {周期: 行情}}`，`base_period` 是 `frames` 是哪一档 —— 两者都不给
    时按「时间戳就是决策时刻」处理，和以前一样。

    `ml_collect` 只给离线训练截面 ML 产物用：把每一折的模型 / 特征列 / 折边界
    收进这个 dict。实盘不传，行为逐位不变。
    """
    keys = [k for k in (keys or []) if factors.is_factor(k)]
    if not keys:
        raise ValueError("没有选中任何可用因子")
    rev = set(k for k, v in (reverse or {}).items() if v)

    if mode == "ml":
        # 截面 ML 的特征矩阵要逐品种同构，跨周期实例得给每个品种各配一套行情
        # 再拼列名，那是另一件事。拦住，别让它按基准周期悄悄算一份对不上的特征
        bp = str(base_period or "")
        cross = [k for k in keys if _inst_period(k, fcfg) not in ("", bp)]
        if cross:
            raise ValueError(
                "截面机器学习暂不支持跨周期因子（"
                + "、".join(factors.spec_label(k) for k in cross)
                + "）：把周期改回「本周期」，或者用单因子 / 多因子"
            )
        return ml_score_panel(frames, keys, fcfg, progress=progress, cancel=cancel,
                              label_mode=label_mode, collect=ml_collect, base_period=base_period,
                              incremental=incremental)

    parts = []
    groups, computed = {}, {}
    if incremental is not None and mode != "single":
        for spec in keys:
            base, p = factors.split_spec(spec)
            period = p or _inst_period(spec, fcfg) or base_period
            groups.setdefault(period, []).append(base)
    # 跨周期实例要用的行情没给全时**报缺行情**，不要退化成「这些因子都没有
    # 数据」—— 后者会让人去换因子，而真正缺的是另一档周期的行情
    lack: list[str] = []
    for spec in keys:
        p = _inst_period(spec, fcfg)
        if not p or p == str(base_period or ""):
            continue
        got = sum(1 for sym in frames
                  if (((factor_extra or {}).get(sym) or {}).get(p) is not None))
        if got < MIN_CROSS:
            lack.append(f"{factors.spec_label(spec)}（{got} 个品种有该周期）")
    if lack:
        raise ValueError("跨周期因子缺行情：" + "、".join(lack)
                         + " —— 换成已有周期，或者先去「数据管理」补一次")
    for spec in keys:
        base, p = factors.split_spec(spec)
        p = p or _inst_period(spec, fcfg)
        cross = bool(p) and p != str(base_period or "")
        raw = {}
        for sym, df in frames.items():
            src = df
            if cross:
                src = ((factor_extra or {}).get(sym) or {}).get(p)
                if src is None or src.empty:
                    continue
            try:
                period = p or base_period
                symbol, _, exchange = str(sym).rpartition("_")
                src = fstrat.with_period(src, period, symbol, exchange)
                token = (sym, period)
                if incremental is not None and period in groups:
                    if token not in computed:
                        try:
                            computed[token] = incremental.factor_group(sym, period, src, groups[period])
                        except Exception:  # A failing factor must not hide the other factors.
                            computed[token] = {}
                    s = computed[token].get(base)
                    if s is None:
                        s = incremental.factor(sym, spec, period, src, base)
                else:
                    s = (incremental.factor(sym, spec, period, src, base)
                         if incremental is not None else factors.raw(src, base))
            except Exception:  # noqa: BLE001
                continue
            if cross:
                # 大周期的 bar 只在收完之后才允许被小周期看到；多给的尾巴不会
                # 被用到（见 `factor_strategy.align_to_base`）
                s = fstrat.align_to_base(s, df.index, base_period, p)
            raw[sym] = s
        if len(raw) < MIN_CROSS:
            continue
        panel = pd.concat(raw, axis=1).sort_index().ffill()
        if not panel.notna().any().any():
            # 这个因子在这批品种上一个值都没有（日线库里没有展期 / 期权列）。
            # 留着它会**毒掉整个平均**：NaN + x 还是 NaN，十几个因子里只要有一个
            # 全空，合成分数就全空，界面上显示「截面分数全空」却查不出是谁
            continue
        z = (incremental.normalize((cache_key, spec), panel, _cross_z)
             if incremental is not None else _cross_z(panel))
        if _rev_of(spec, rev):
            z = -z
        parts.append(z)
        if mode == "single":
            # 单因子就取**第一个真能算出数的**因子：勾了十几个因子时排在最前的
            # 往往是日线库里没数据的展期 / 期权因子，盲取 keys[0] 会直接报
            # 「这些因子在当前品种池上都没有足够数据」
            break
    if not parts:
        raise ValueError("这些因子在当前品种池上都没有足够数据")
    # 按时间取各因子的均值，**跳过缺值**：某个品种缺一个因子时不该让整行作废
    stacked = pd.concat(parts, axis=1, keys=list(range(len(parts))))
    out = stacked.T.groupby(level=1).mean().T
    return out.dropna(how="all")


def ml_score_panel(frames: dict[str, pd.DataFrame], keys: list[str], fcfg,
                   progress=None, cancel=None, label_mode: str = "volret",
                   collect: dict | None = None, incremental=None, base_period="") -> pd.DataFrame:
    """横截面机器学习打分：把所有品种的样本堆成一张长表，滚动训练。

    和时序 ML 的区别在**标签**。这里预测的是「同期比别的品种强多少」：每根 bar
    上先把各品种的未来收益减去当期截面均值，模型学的才是排序。用绝对收益当
    标签的话，模型会先学会「这段行情整体在涨」—— 而截面策略做多空对冲，那个
    beta 一分钱也拿不到，学得再准也没用。

    `label_mode` 决定「强多少」怎么度量：

    - `excess`：未来收益 − 截面均值。**老口径**，有量纲问题 —— 铁矿的日常波动
      是玉米的两三倍，同一套权重下去，模型会不自觉地偏爱高波动品种
    - `volret`（默认）：未来收益 ÷ 自身波动率 − 截面均值。把「涨了 3%」换算成
      「涨了 1.2 个标准差」，高波动品种不再天然占优
    - `rank`：未来收益的**截面分位**减 0.5。最抗极端值，代价是丢掉幅度信息
    - `volret_rank`：先除以波动再取分位

    训练样本按时间正序切折，训练集只取到 `b - horizon`：第 i 行的标签要等到
    i+h 才成立，混进训练集就是未来函数。

    `collect` 只给离线训练截面 ML 产物用（见 `cross_ml`）：把每折模型、特征列、
    折边界收出来。不传时和以前逐位一样。
    """
    from ttrade import factor_strategy as fstrat
    from ttrade import mlmodels as ML
    from ttrade.factor_metrics import forward_return

    keys = [k for k in (keys or []) if factors.is_factor(k)]
    if len(keys) < 2:
        raise ValueError("机器学习至少需要 2 个因子")

    # 特征矩阵必须同构：某个品种缺这一列，整个模型就对不齐。取交集而不是各自
    # 补 0 —— 补 0 在标准化后的因子空间里是「中位数」，会让该品种凭空多出一个
    # 中性观测，排名被稀释
    avail = None
    for df in frames.values():
        got = set(factors.filter_available(df, keys))
        avail = got if avail is None else (avail & got)
    use = [k for k in keys if k in (avail or set())]
    if len(use) < 2:
        raise ValueError("这批品种上没有共同可用的 2 个因子（各自缺的数据不一样）")

    fcfg = fcfg or fstrat.FactorConfig()
    fcfg = fstrat.bind_panel_window(fcfg, frames, base_period)
    horizon = max(1, int(fcfg.horizon or 1))

    blocks = []
    lm = str(label_mode or "volret").lower()
    for sym, df in frames.items():
        symbol, _, exchange = str(sym).rpartition("_")
        df = fstrat.with_period(df, base_period, symbol, exchange)
        fm = (incremental.feature(sym, df, use, fcfg.window, fcfg.method)
              if incremental is not None else
              factors.factor_frame(df, use, window=fcfg.window, method=fcfg.method))
        if fm.empty:
            continue
        d = fm.copy()
        d["__fwd"] = forward_return(df, horizon).reindex(fm.index)
        if lm in ("volret", "volret_rank"):
            # 波动率用**同一根 bar 之前**的收益算，`shift` 不需要：rolling 本身就
            # 只回头看。窗口和风险平价那条路一致，两处口径不要分叉
            r = pd.Series(df["close"]).pct_change()
            v = r.rolling(VOL_WINDOW, min_periods=VOL_MIN_OBS).std()
            d["__vol"] = v.reindex(fm.index)
        d["__sym"] = sym
        blocks.append(d)
    if not blocks:
        raise ValueError("这批品种算不出因子矩阵")
    long = pd.concat(blocks).sort_index()
    long.index = pd.MultiIndex.from_arrays([long.index, long["__sym"]])
    long = long.sort_index()
    # 截面去均值：留下的是「相对强弱」，共同的市场 beta 被减掉了
    if lm in ("volret", "volret_rank"):
        vol = long["__vol"].where(long["__vol"] > 1e-12)
        # 波动率为 0 / 缺失的品种，用**同一根 bar 上其它品种的中位数**顶上。
        # 直接留 NaN 会让这个品种的标签整段作废；整行都算不出来（合成数据里
        # 恒定漂移的序列，波动率恰好是 0）时退回 1.0 —— 那等价于老口径，
        # 是「降级」不是「猜」
        vol = vol.fillna(vol.groupby(level=0).transform("median")).fillna(1.0)
        long["__rel"] = long["__fwd"] / vol
    else:
        long["__rel"] = long["__fwd"]
    long["__y"] = long["__rel"] - long.groupby(level=0)["__rel"].transform("mean")
    if lm in ("rank", "volret_rank"):
        # 分位化之后标签落在 [-0.5, 0.5]，和品种数无关。截面只有 5 个品种时
        # 分位是 0.1 一档，信息量比原始幅度少，但不会再被一个涨停带跑
        long["__y"] = long.groupby(level=0)["__y"].rank(pct=True) - 0.5

    X = long[use].to_numpy(dtype=float)
    X = np.where(np.isfinite(X), X, 0.0)
    Y = long["__y"].to_numpy(dtype=float)
    ts = long.index.get_level_values(0).unique()
    pos = np.searchsorted(ts, long.index.get_level_values(0).to_numpy())
    n = len(ts)

    bpd = fcfg._density or fstrat.panel_density(frames, base_period, pd.DatetimeIndex(ts))
    train_bars = fstrat._to_bars(fcfg.train_window, bpd)
    step_bars = fstrat._to_bars(fcfg.step, bpd)
    min_bars = min(int(fcfg.min_train), train_bars)
    if n <= min_bars + horizon + 10:
        raise ValueError("样本太短，跑不了机器学习的滚动训练")

    bounds = []
    t = min_bars
    while t < n:
        bounds.append((max(0, t - train_bars), t, min(n, t + step_bars)))
        t += step_bars

    if collect is not None:
        # 截面 ML 离线产物要用的三件事：模型实际用的特征列、折边界、训练配置。
        # 放在这里而不是产物模块里再抄一遍，是为了让「训练」和回测打分走同一段
        # 代码 —— 抄一遍迟早会分叉，界面上却看不出来。
        collect.clear()
        collect.update({
            "keys": list(use),
            "label_mode": lm,
            "fcfg": fcfg,
            "bounds": list(bounds),
            "ts": ts,
            "models": [],
        })

    pred = np.full(len(long), np.nan)
    done = 0
    for a, b, c in bounds:
        if cancel and cancel():
            raise fstrat.Cancelled()
        tr = (pos >= a) & (pos < b - horizon) & np.isfinite(Y)
        rows = np.nonzero(tr)[0]
        if len(rows) < 60:
            continue
        stride = max(1, len(rows) // ML_MAX_TRAIN_ROWS)
        rows = rows[::stride]
        try:
            if incremental is not None and collect is None:
                model = incremental.fitted_model((str(fcfg.model), tuple(use)), X[rows], Y[rows],
                                                 lambda: ML.build(fcfg.model))
            else:
                model = ML.build(fcfg.model)
                model.fit(X[rows], Y[rows])
        except Exception:  # noqa: BLE001
            continue
        if collect is not None:
            collect["models"].append((model, a, b, c, int(len(rows))))
        want = (pos >= b) & (pos < c)
        try:
            pred[want] = model.predict(X[want])
        except Exception:  # noqa: BLE001
            continue
        done += 1
        if progress:
            progress(done, len(bounds), f"第 {done}/{len(bounds)} 折训练完成")

    if cancel and cancel():
        raise fstrat.Cancelled()

    ser = pd.Series(pred, index=long.index, name="pred").dropna()
    if ser.empty:
        raise ValueError("机器学习一折都没训出来（样本或因子不足）")
    panel = ser.unstack().sort_index()
    # 预测值本身已经同尺度，再做一次横截面标准化是为了和单/多因子那条路的
    # 「分数」口径一致（按分数加权时两者才可比）。排序不变
    z = (incremental.normalize(("ml", tuple(use)), panel, _cross_z)
         if incremental is not None else _cross_z(panel))
    return z.dropna(how="all")


def leverage_vector(frames: dict[str, pd.DataFrame], bt: BacktestConfig) -> pd.Series:
    """每个品种的名义敞口是权益的几倍 —— 和单品种那条路用**同一个仓位口径**。

    截面组合原来恒按 1 倍名义额算（每个品种 1/N），而「多品种回测」按
    「资金分配 ÷ 每手保证金」开仓：资金分配 30%、保证金 10% 就是 3 倍名义额。
    两条路各按各的杠杆跑，结果差一大截，界面上却一个字都没提 —— 用户把截面
    的「选 100% / 100 个月调仓」调成等于没选，还是对不上，就是这个原因。

    `unit`（名义敞口 = 权益）就是 1 倍；`capital` 是「资金分配比例 ÷ 保证金率」；
    `fixed` / `risk` 定不出「占权益多少」（手数取决于 ATR / 固定值），按 1 倍算。
    """
    keys = list(frames)
    mode = str(getattr(bt, "sizing", "unit") or "unit").lower()
    if mode != "capital":
        return pd.Series(1.0, index=keys, dtype=float)
    base = float(getattr(bt, "initial_cash", 0.0) or 0.0)
    budget = float(getattr(bt, "capital", 0.0) or 0.0) or base
    if base <= 0 or budget <= 0:
        return pd.Series(1.0, index=keys, dtype=float)
    pct = budget / base
    out = {}
    for key in keys:
        sym, _, ex = key.rpartition("_")
        margin = float(symbols_info.info(sym, ex).get("margin") or 0.0) or 0.1
        out[key] = pct / margin
    return pd.Series(out, dtype=float)


def mult_vector(frames: dict[str, pd.DataFrame]) -> pd.Series:
    """每个品种的**合约乘数**（一手 = 乘数 × 价格 元）。

    🔴 必须查品种信息，不能用 `BacktestConfig().multiplier`：那个默认值是 1，
    拿来折算「元/手」手续费会把螺纹（10）算小 10 倍，折算手数会把沥青（10）
    算成 10 倍手数。`symbols_info` 里没有的品种退回 1。
    """
    out = {}
    for sym in frames:
        sym_code, _, ex = sym.rpartition("_")
        out[sym] = float(symbols_info.info(sym_code, ex).get("mult") or 1.0)
    return pd.Series(out, dtype=float)


def cost_vector(frames: dict[str, pd.DataFrame], bt: BacktestConfig,
                profile: str | None = None) -> pd.Series:
    """每个品种「单边成本占名义额的比例」，用来乘换手。

    按手收的手续费要折成比例才能和权重相乘：`元/手 ÷ (价格 × 乘数)`。用中位价
    折，不用最新价 —— 最新价可能是个跳空，会把成本算歪。

    滑点要按**中位复权因子**换一次（`price_scale` 列）：一跳是真实世界里的固定
    金额，前复权价整体被缩放过，不换算的话历史越久远成本越便宜。这里只取一个
    比例给整段用，所以取中位数 —— 权重矩阵是逐根的，成本向量是一个数，用中位数
    和「按价格中位数折手续费」是同一个口径。
    """
    mults = mult_vector(frames)
    out = {}
    for sym, df in frames.items():
        if df is None or not len(df):
            continue
        sym_code, _, ex = sym.rpartition("_")
        c = BacktestConfig()
        costs.apply(c, sym_code, ex, profile)
        price = float(pd.Series(df["close"]).median() or 0.0)
        scale = 1.0
        if "price_scale" in df.columns:
            s = pd.to_numeric(df["price_scale"], errors="coerce").median()
            scale = float(s) if s == s and s > 0 else 1.0
        # 乘数要查品种信息：`BacktestConfig()` 的默认值是 1，拿它去折算「元/手」
        # 会把螺纹（乘数 10）的手续费算小 10 倍
        mult = float(mults.get(sym, 1.0) or 1.0)
        if price <= 0:
            continue
        if c.fee_per_lot > 0:
            fee = c.fee_per_lot / (price * max(mult, 1e-9))
        else:
            fee = c.fee_rate
        slip = c.slip_amount(price, scale) / price
        out[sym] = fee + slip
    return pd.Series(out, dtype=float)


# ------------------------------------------------------------------ 回测


def _metrics(equity: pd.Series, bpy: float) -> dict:
    """截面组合的绩效，口径和 `backtest._metrics` 一致：**累计与年化走单利**。

    传进来的 `equity` 是「归一化到 1.0」的净值曲线，所以 `base = 1.0` 就是本金：
    年化 = 累计收益 ÷ 年数，逐根收益 = 当日净值变化 ÷ 1.0，回撤 = (净值 − 峰值) ÷ 1.0。
    """
    eq = equity.dropna()
    if len(eq) < 2:
        return {"total_return": 0.0, "cagr": 0.0, "initial_cash": 0.0, "ann_vol": 0.0,
                "sharpe": 0.0, "max_dd": 0.0, "calmar": 0.0}
    base = float(eq.iloc[0])
    total = float((float(eq.iloc[-1]) - base) / base) if base > 0 else 0.0
    years = max(len(eq) / max(bpy, 1.0), 1e-9)
    # 单利年化：累计收益 ÷ 年数（不取 1/年数 次方）
    cagr = float(total / years) if years > 0 else 0.0
    # 逐根收益 = 当日净值变化 ÷ 本金（单利）。净值是归一化的，本金就是 1.0
    ret = (eq.diff().fillna(0.0) / base) if base > 0 else eq * 0.0
    vol = float(ret.std(ddof=1) * np.sqrt(bpy)) if ret.std(ddof=1) > 0 else 0.0
    sharpe = float(ret.mean() * bpy / vol) if vol > 0 else 0.0
    # 回撤同样以本金为分母（不是相对历史峰值），和 `backtest._metrics` 一致
    dd = float(((eq - eq.cummax()) / base).min()) if base > 0 else 0.0
    calmar = float(cagr / abs(dd)) if dd < 0 else 0.0
    return {"total_return": total, "cagr": cagr, "initial_cash": float(base),
            "ann_vol": vol, "sharpe": sharpe, "max_dd": dd, "calmar": calmar}


def trades_from_weights(weights: pd.DataFrame,
                        close: pd.DataFrame,
                        rets: pd.DataFrame | None = None,
                        cvec: pd.Series | None = None,
                        eq_prev: pd.Series | None = None,
                        mults: pd.Series | None = None,
                        scales: pd.DataFrame | None = None,
                        dates: pd.DataFrame | None = None) -> list[Trade]:
    """把权重矩阵翻成逐笔交易：每个品种「同向连续持仓」算一笔。

    截面策略没有「一次开一手、一次平一手」的成交，仓位是按权重挂着的。要给出
    交易记录，只能按**持仓段**切：符号从 0 变成 +1 是开多，从 +1 变成 -1 是
    平多同时开空（两笔），回到 0 是平仓。

    成交时点按 `run()` 里的口径：第 t 根的权重赚的是 t→t+1 的收益，所以第 t 根
    收盘建仓、第 t+1 根收盘平仓。持仓段的最后一根如果一直没平，标成「持仓中」，
    平仓价取最后一根的收盘。

    权重**大小**变了不算新的一笔：风险平价每次调仓都会改大小，按大小切会把一笔
    三年的多头拆成上百笔，那不是交易记录，那是调仓日志。

    `rets` / `cvec` / `eq_prev` 三个一起给，才会填出**金额**（`gross` / `cost`）：

        gross = Σ 上根净值 × 上根权重 × 这根收益
        cost  = Σ 换手 |Δw| × 单边成本率 × 当时净值

    截面净值是「归一化到 1.0」的曲线，所以这里算出来的是**占初始本金的比例**，
    由 `to_result` 乘回本金。不给这三个参数（老调用）就是全 0，界面上写「—」。

    段首 / 段尾那一根的换手费要按「谁开的、谁平的」拆：`|Δw|` 里平旧仓那
    一半归上一段，开新仓那一半归这一段。所以这里记的是 `|w[i]|`（开仓）和
    `|w[j]|`（平仓），不是 `0.5 × |Δw|` —— 空仓开仓、平回空仓时对面没有段，
    取一半的话逐笔成本合计会只有总成本的一半。

    ## 手数（2026-11-23 补）

    原来这里写死 `lots=0.0`（「截面是权重不是手数，界面上显示 —」）。用户报
    「截面对冲策略的交易记录没有手数」—— 权重**能**折成手数，只是要给它一个
    本金：

        名义额 = 本金 × |权重|            （权重本身就是本金的比例，见 run()）
        手数   = 名义额 ÷ (开仓价 × 合约乘数)

    这里算出来的是「**每 1 元本金**对应几手」，和 `gross` / `cost` 完全同一套
    口径（那两个也是占本金的比例），由 `to_result` 乘回本金。所以真实手数
    = `Trade.lots × initial_cash`。

    开仓价用**复权价**（`close` 是前复权序列），乘数查 `symbols_info`。前复权
    价被整体缩放过，一比「真实盘面价」就要换回来：`P_adj = P_raw × scale`，
    而一手的名义额是 `乘数 × P_raw` ⇒ 手数要**乘** scale。`scales` 不给就按 1
    （不复权口径，股票指数那条路就是 1）。

    取「开仓那一根」的权重和价格，不是段内平均值 —— 用户要的是「这笔开了多少
    手」，段内调仓会让名义额变，那属于加仓，不是这一笔的开仓量（同一个判据
    见 MEMORY #203）。

    `dates` 是可选的「按品种的成交时刻面板」。日线截面配了固定调仓时刻后，
    价格来自那根 5m，交易记录也该写 21:05 / 09:05 而不是日线的 00:00。
    不给就沿权重索引（老口径，逐位不变）。
    """
    out: list[Trade] = []
    if weights is None or weights.empty:
        return out
    idx = weights.index
    n = len(idx)
    money = rets is not None and cvec is not None and eq_prev is not None
    for sym in weights.columns:
        if sym not in close:
            continue
        w = weights[sym].to_numpy(dtype=float)
        px = close[sym].to_numpy(dtype=float)
        # 成交时刻：日线截面用 5m 调仓那根的真实时间（21:05 等），不是 00:00
        out_idx = (dates[sym].reindex(idx)
                   if dates is not None and sym in getattr(dates, "columns", ())
                   else idx)

        def _at(seq, j):
            return seq.iloc[j] if hasattr(seq, "iloc") else seq[j]
        # 这个品种的合约乘数 / 逐根复权因子（手数用，见上面「手数」那段）
        mt = float((mults.get(sym, 1.0) if mults is not None else 1.0) or 1.0)
        if mt <= 0:
            mt = 1.0
        sc = None
        if scales is not None and sym in getattr(scales, "columns", ()):
            sc = pd.to_numeric(scales[sym], errors="coerce").to_numpy(dtype=float)
        if money:
            r = (rets[sym].to_numpy(dtype=float) if sym in rets
                 else np.zeros(n, dtype=float))
            e = eq_prev.to_numpy(dtype=float)
            cv = float(cvec.get(sym, 0.0) or 0.0)
            # 每一根的换手：w[t] − w[t−1]，第一根的上一根当 0
            dw = np.abs(np.diff(w, prepend=0.0))
        sign = np.where(np.isfinite(w), np.sign(w), 0.0)
        i = 0
        while i < n:
            s = sign[i]
            if s == 0:
                i += 1
                continue
            j = i
            while j + 1 < n and sign[j + 1] == s:
                j += 1
            # 平仓落在「这一段之后的下一根」：第 j 根的权重赚的是 j→j+1 的收益
            end = j + 1
            opened = end >= n
            k = min(end, n - 1)
            p0, p1 = float(px[i]), float(px[k])
            ret = (p1 / p0 - 1.0) * s if p0 > 0 else 0.0
            gross = cost = 0.0
            if money:
                for t in range(i + 1, k + 1):
                    if np.isfinite(e[t]) and np.isfinite(r[t]):
                        gross += e[t] * w[t - 1] * r[t]
                # 成本按「这一根的换手」拆成两半：平旧仓那一半归上一段，
                # 开新仓那一半归这一段。直接对 |Δw| 取 0.5 是错的 —— 空仓
                # 开仓 / 平回空仓时对面没有段，那一半就丢了，逐笔成本合计会
                # 只有总成本的一半。
                #
                # 第一根除外：`run()` 里 `weights.diff()` 在第一行是 NaN（当作
                # 0 换手），而且 `equity.iloc[0]` 被钉成 1.0，那一根本来就没扣
                # 钱。这里跟着不记，逐笔合计才对得上「总成本」
                if i > 0 and np.isfinite(e[i]):
                    cost += abs(w[i]) * e[i] * cv          # 开仓
                for t in range(i + 1, min(end, n)):
                    if np.isfinite(e[t]):
                        cost += dw[t] * e[t] * cv          # 段内调仓
                if end < n and np.isfinite(e[end]):
                    cost += abs(w[j]) * e[end] * cv        # 平仓
            # 备注列：进场看权重多大，出场看权重是归零还是反向。截面策略没有
            # ATR 出场规则，这两种就是全部的离场方式
            w0 = float(w[i]) if np.isfinite(w[i]) else 0.0
            # 手数（每 1 元本金几手）：开仓那一根的名义额 ÷ 一手的名义额。
            # `p0` 是前复权价，乘数按真实盘面价算 ⇒ 要乘回复权因子
            f0 = 1.0
            if sc is not None:
                try:
                    v = float(sc[i])
                    f0 = v if np.isfinite(v) and v > 0 else 1.0
                except (IndexError, TypeError, ValueError):
                    f0 = 1.0
            lots = abs(w0) * f0 / (p0 * mt) if (p0 > 0 and abs(w0) > 0) else 0.0
            if opened:
                why = "样本结束，仍持仓"
            elif end < n and np.isfinite(w[end]) and np.sign(w[end]) == -s:
                why = "权重反向"
            else:
                why = "权重归零"
            out.append(Trade(
                entry_date=_at(out_idx, i), exit_date=_at(out_idx, k),
                entry_price=p0, exit_price=p1, ret=float(ret),
                bars=int(k - i), direction=int(s), open_position=bool(opened),
                lots=float(lots),   # 占本金的比例，`to_result` 乘回本金（同 gross/cost）
                gross=float(gross), cost=float(cost),
                symbol=str(sym),
                entry_note=f"截面权重 {w0:+.2f} 进场",
                exit_note=why,
            ))
            i = j + 1
    out.sort(key=lambda t: (t.entry_date, t.exit_date))
    return out


def _score_from_artifact(cfg: CrossConfig, frames: dict[str, pd.DataFrame],
                         exc: Exception, progress=None, cancel=None):
    """截面 ML 短样本回测：用已训练的 pkl 给整段历史打分。

    只在 `score_panel` 明确报「样本太短」时启用 —— 别的错误（因子算不出来、
    没选因子、跨周期不支持）照原样抛回去，不能拿产物把真问题糊过去。
    再者要有 sid、产物在、配置/品种池和产物对得上（cross_ml.check_artifact
    那套指纹），否则仍报原错：绝不拿 A 配置的模型去跑 B 策略的回测。

    返回 None 表示「不该用产物」，调用方继续报原错；返回面板表示走产物路径。
    """
    if str(getattr(cfg, "factor_mode", "") or "") != "ml":
        return None
    msg = str(exc)
    if "样本太短" not in msg and "一折都没训出来" not in msg:
        return None
    sid = str(getattr(cfg, "ml_artifact_sid", "") or "")
    if not sid:
        return None
    try:
        from ttrade import cross_ml as XML

        shell = _sid_cfg(cfg, sid, list(frames))
        why = XML.check_artifact(shell)
        if why:
            return None
        pred = XML.load_for_live(shell)[0]
        if pred is None:
            return None
        return pred.predict_panel(frames, progress=progress, cancel=cancel)
    except fstrat.Cancelled:
        raise
    except Exception:  # noqa: BLE001 - 产物路径失败就退回原错，不让回测整个挂掉
        return None


def _sid_cfg(cfg: CrossConfig, sid: str, symbols: list[str]):
    """造一个「只多了 sid」的最小壳给 cross_ml.check_artifact 用。

    cross_ml 的指纹要比 factor_keys / label_mode / symbols / factor_cfg，前几项
    都在 `cfg` 上、symbols 从这份行情的键取（它就是产物训练时的品种池）；产物
    路径按 sid 找文件，所以补一个 sid 属性就够，不必把 CrossConfig 硬塞进
    StrategyConfig 的字段模具里。
    """
    from types import SimpleNamespace

    return SimpleNamespace(
        sid=sid, factor_mode="ml",
        factor_keys=list(cfg.factor_keys or []),
        label_mode=getattr(cfg, "label_mode", "volret"),
        symbols=list(symbols),
        factor_cfg=dict(cfg.factor_cfg or {}),
    )


def _day_of(v) -> pd.Timestamp | None:
    """和 replay._as_day 同一口径：整日、空/坏值返回 None。"""
    if v is None or v == "":
        return None
    try:
        t = pd.Timestamp(str(v))
    except (ValueError, TypeError):
        return None
    return None if pd.isna(t) else t.normalize()


def _bt_bounds(cfg) -> tuple[pd.Timestamp | None, pd.Timestamp | None]:
    """返回 `(start, end_exclusive)`；结束日含当日，所以右界是次日零点。"""
    start = _day_of(getattr(cfg, "bt_start", ""))
    end = _day_of(getattr(cfg, "bt_end", ""))
    return start, (end + pd.Timedelta(days=1)) if end is not None else None


def _clip_to_bt(obj, cfg):
    """把有 DatetimeIndex 的面板裁到用户选的回测区间。

    预热段留在 `frames` 里给因子/波动率用，但**不进结果** —— 净值、权重、
    交易记录、截面分数都必须从 `bt_start` 开始；否则短样本走产物路径时，
    预测从预热第一根就有，交易记录会跑到开始日之前一整年。
    """
    if obj is None:
        return obj
    idx = getattr(obj, "index", None)
    if not isinstance(idx, pd.DatetimeIndex) or len(idx) == 0:
        return obj
    start, end = _bt_bounds(cfg)
    if start is None and end is None:
        return obj
    mask = pd.Series(True, index=idx)
    if start is not None:
        mask &= idx >= start
    if end is not None:
        mask &= idx < end
    return obj.loc[mask.to_numpy()]


def _exec_close_panel(frames: dict[str, pd.DataFrame], cfg: CrossConfig,
                      idx: pd.DatetimeIndex,
                      return_times: bool = False):
    """日线截面：用**调仓时刻那根 5m** 的价格代替日线收盘作为成交价。

    2026-11-30 用户要求：实盘固定时刻调仓（21:05 / 09:05 / 09:35），
    回测不能还按 15:00 日线收盘成交。只配了 `rebalance_time` 才启用；
    没配、不是日线、或某个品种没有 5m 库时保持原口径，不静默造价。

    `return_times=True` 时同时返回「每个交易日对应的**真实 5m 时间戳**」面板，
    供交易记录显示 21:05 这类具体时刻（夜盘 21:05 归属下一交易日，所以不能
    拿交易日日期 + 调仓时分拼一个假时间）。默认仍只返回价格面板，老调用不变。
    """
    def _none():
        return (None, None) if return_times else None

    raw = str(getattr(cfg, "rebalance_time", "") or "").strip()
    if not raw or not isinstance(idx, pd.DatetimeIndex) or len(idx) == 0:
        return _none()
    try:
        hh, mm = (int(x) for x in raw.replace("：", ":").split(":")[:2])
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            return _none()
    except (TypeError, ValueError):
        return _none()
    from ttrade import barclock, tqdata

    try:
        if int(barclock.rt_sec(str(getattr(cfg, "period", "") or ""))) < 86400:
            return _none()
    except Exception:  # noqa: BLE001
        return _none()
    want = (hh, mm)
    out: dict[str, pd.Series] = {}
    tout: dict[str, pd.Series] = {}
    for key, df in frames.items():
        sym, _, exn = str(key).rpartition("_")
        if not sym:
            sym, exn = str(key), ""
        try:
            m5 = tqdata.load_main(sym, exn.upper(), "5m", adjust="qfq")
        except Exception:  # noqa: BLE001 - 没 5m 库就沿用日线价
            continue
        if m5 is None or m5.empty or "close" not in m5.columns:
            continue
        times = m5.index.time
        hit = np.array([(t.hour, t.minute) == want for t in times], dtype=bool)
        if not hit.any():
            continue
        sub = m5.loc[hit]
        # 🔴 sub 里全是要找的那个时刻（21:05 就是一根根 21:05），
        # tqdata.trading_days() 靠同批输入里的日盘时间戳找下一交易日，
        # 这里 day_session 必为空 ⇒ 夜盘永远落回当日，5m 价对不上日线索引，
        # 于是悄悄退回日线收盘（2026-12-01 用户问「价格真从 5m 取吗」）。
        # 直接用全系统统一的 daylimit 口径：21:05 归下一交易日、周末顺延。
        td = pd.Series(
            pd.to_datetime([daylimit.trading_day(t.to_pydatetime())
                            for t in sub.index]),
            index=sub.index)
        px = pd.to_numeric(sub["close"], errors="coerce").groupby(td.to_numpy()).last()
        ser = px.reindex(idx)
        if not ser.notna().any():
            continue
        out[key] = ser
        if return_times:
            # 同一交易日可能对应前一夜的 21:05；取那根的真实时间戳，不自己拼
            tm = pd.Series(sub.index, index=td.to_numpy()).groupby(level=0).last()
            tout[key] = tm.reindex(idx)
    if not out:
        return (None, None) if return_times else None
    panel = pd.DataFrame(out).reindex(idx)
    tpanel = pd.DataFrame(tout).reindex(idx) if return_times else None
    # 缺的那一两根沿用同列日线收盘 / 原索引：宁可局部旧口径，也不能凭空造价
    daily_close = close_panel(frames)
    for key in panel.columns:
        if key in daily_close.columns:
            panel[key] = panel[key].fillna(daily_close[key])
    if tpanel is not None:
        fallback = pd.Series(idx, index=idx)
        for key in tpanel.columns:
            tpanel[key] = tpanel[key].where(tpanel[key].notna(), fallback)
    return (panel, tpanel) if return_times else panel


def run(frames: dict[str, pd.DataFrame], cfg: CrossConfig, bt: BacktestConfig,
        profile: str | None = None, label: str = "",
        progress=None, cancel=None,
        step1_frames: dict[str, pd.DataFrame] | None = None,
        timing_extra: dict[str, dict] | None = None,
        factor_extra: dict[str, dict] | None = None,
        step2_frames: dict[str, pd.DataFrame] | None = None,
        incremental=None) -> CrossResult:
    """跑一遍截面策略。出错写进 `CrossResult.error`，不抛异常。

    `progress` / `cancel` 只给机器学习模式用：walk-forward 要跑几十折，界面
    那边靠它显示进度、也靠它中途叫停。

    `step1_frames` 是**第一步（筛池）专用的行情**，周期可以和策略不同
    （典型：5 分钟策略用日线成交额筛池）。

    `step2_frames` 是**第二步（截面因子排名）专用的行情**，和第一步各管各的。
    两者的分数都会按 `align_to_clock()` 搬到策略的时钟上，只用已经收完的那一根。
    传 None 就是「跟随策略周期」，老行为 —— 两个都为 None 时和以前逐位相同。

    `timing_extra` 是时序腿的**跨周期因子行情**：`{品种: {周期: 行情}}`，
    由调用方在主线程里读好（见 `factor_strategy.period_frames`）。

    `factor_extra` 是**截面因子腿**的同款行情：`{品种: {周期: 行情}}`。因子
    实例（`mom_60@1w`）要用的别的周期，从这里取。
    """
    if not frames or len(frames) < MIN_CROSS:
        return CrossResult(pd.Series(dtype=float), pd.DataFrame(),
                           error=f"截面策略至少要 {MIN_CROSS} 个品种，现在只有 {len(frames)} 个")
    # 第一步用哪份行情：配了周期且真的拿到了另一份才换，否则还是自己的
    src = step1_frames if (cfg.step1_period and step1_frames) else frames
    # 第二步同理，**和第一步互不影响**。两条腿以前共用一个 `src`，于是「用日线
    # 筛池」会顺手把「谁强谁弱」也换成日线 —— 那是另一条策略
    src2 = step2_frames if (cfg.step2_period and step2_frames) else frames
    # 截面 ML 回测分数：默认照常 walk-forward；短样本（比如查看回测只选了
    # 最近两周）攒不齐训练折时，若这条策略有匹配产物，直接用 pkl 给整段历史
    # 打分 —— 模型早在大样本上训好了，不该因为"看一段"就重训（用户 2026-11-30）。
    # 只在真正失败时才回退，正常样本逐位走原路径，不会静默换口径。
    try:
        score_src = score_panel(src2, list(cfg.factor_keys or []),
                                cfg.factor_reverse, mode=cfg.factor_mode or "multi",
                                fcfg=_factor_cfg(cfg), progress=progress, cancel=cancel,
                                label_mode=cfg.label_mode,
                                factor_extra=factor_extra,
                                base_period=(cfg.step2_period or cfg.period),
                                incremental=incremental)
    except fstrat.Cancelled:
        raise                     # 用户点的「取消」，不是回测失败
    except Exception as exc:  # noqa: BLE001
        score_src = _score_from_artifact(
            cfg, src2, exc, progress=progress, cancel=cancel)
        if score_src is None:
            return CrossResult(pd.Series(dtype=float), pd.DataFrame(), error=str(exc))
    if score_src.empty:
        return CrossResult(pd.Series(dtype=float), pd.DataFrame(),
                           error="截面分数全空：选中的因子在这批品种上没有数据")

    # ---- 第一步：选品种池（可选）
    #
    # 放在这里而不是「先跑一遍再过滤结果」：池外品种一旦进了 `_rank`，腿数
    # 就会按全体品种算，多空各 10% 里有一半是流动性差的品种，等权之后它们的
    # 权重被放大，换手和滑点全上去了。
    if str(cfg.pool_mode or "off").lower() != "off" and cfg.pool_keys:
        try:
            pool_src = score_panel(src, list(cfg.pool_keys), cfg.pool_reverse,
                                   mode=cfg.pool_mode, fcfg=_factor_cfg(cfg),
                                   progress=progress, cancel=cancel,
                                   label_mode=cfg.label_mode, incremental=incremental,
                                   cache_key="pool")
        except fstrat.Cancelled:
            raise
        except Exception as exc:  # noqa: BLE001
            return CrossResult(pd.Series(dtype=float), pd.DataFrame(),
                               error=f"第一步选品种失败：{exc}")
        # 池子分数在**第一步**的时钟上，排名分数在**第二步**的时钟上。不同周期
        # 时先搬过来（`align_to_clock` 会 shift(1)，只用已经收完的那根）——
        # 直接 `reindex().ffill()` 会把还没收盘的那根池子判据提前用上
        if src2 is not src:
            pool_src = align_to_clock(pool_src, score_src.index)
        score_src = _apply_pool(score_src, pool_src, cfg.pool_top_pct, cfg.pool_min,
                                reb=getattr(cfg, "pool_reb", 1) or 1,
                                reb_unit=getattr(cfg, "pool_reb_unit", "day") or "day")
        if score_src.dropna(how="all").empty:
            return CrossResult(pd.Series(dtype=float), pd.DataFrame(),
                               error="第一步筛完之后池子是空的 —— 把保留比例调大")

    # 分数从第一步的时钟搬到策略的时钟。**同周期不搬** —— `align_to_clock` 会
    # 整体 shift(1)，同一份数据上那样做等于凭空多滞后一根
    close = close_panel(frames)
    score = score_src if src2 is frames else align_to_clock(score_src, close.index)
    score = score.dropna(how="all")
    if score.empty:
        return CrossResult(pd.Series(dtype=float), pd.DataFrame(),
                           error="第一步的分数搬不到策略的时钟上（两边日期不重叠？）")
    # 预热根只用来把因子算热，不能进结果。短样本走 pkl 路径时分数从预热第一根
    # 就有值；不裁掉的话用户设 2025-12-01、交易记录却从 2024-11-20 开始。
    score = _clip_to_bt(score, cfg)
    if score.empty:
        return CrossResult(pd.Series(dtype=float), pd.DataFrame(),
                           error="截面策略在所选回测区间里没有分数（开始日太晚？）")

    # 截面回测现在整条路都在后台线程里跑（`gui.app.CrossWorker`）。用户拖一下
    # 滑杆就会重排一次，旧的那次得能自己退出，否则几次下来几个线程抢 CPU。
    # 分数面板那一步已经把 `cancel` 传下去了，这里只在几段「一口气算完」的
    # 大块之间补检查点 —— 再细就得进 numpy 循环，不值得
    def _bail() -> None:
        if cancel is not None and cancel():
            raise fstrat.Cancelled

    # 收益要用**裁剪前**的收盘算第一根：开始日那根的收益是「前一根 → 开始日」，
    # 前一根就在预热段里。先裁再 pct_change 会把这根白白丢成 0，曲线差一点。
    close_all = close
    # 日线截面配了固定调仓时刻：收益和成交都按那根 5m 的价算，
    # 否则日线收盘（15:00）和实盘 21:05/09:05 成交对不上
    exec_close, exec_dates = _exec_close_panel(
        frames, cfg, close.index, return_times=True)
    if exec_close is not None:
        close_all = close.copy()
        for _c in exec_close.columns:
            if _c in close_all.columns:
                close_all[_c] = exec_close[_c].reindex(close_all.index)
    rets = close_all.pct_change().reindex(score.index).fillna(0.0)
    close = close_all.reindex(score.index).ffill()
    cvec = cost_vector(frames, bt, profile).reindex(score.columns).fillna(0.0)

    # 风险平价要各品种的波动率；等权 / 按分数用不上，不算它（滚动标准差在 5 分钟
    # 全历史上也要几百毫秒）
    vol = vol_panel(frames, score.index, incremental) if cfg.weight == "risk" else None
    _bail()
    # 调仓间隔要换算成**根数**：选品种模式按天 / 月给，得靠数据的实际密度落地。
    # 所有品种交易时刻的并集与实盘调仓共用。
    bpd = fstrat.panel_density(frames, cfg.period, score.index)
    step = cfg.step(bpd)
    if cfg.mode == "select":
        weights = _select_weights(frames, score, cfg, vol, step=step,
                                  timing_extra=timing_extra, incremental=incremental)
    else:
        weights = (incremental.hedge_weights(score, vol, cfg, step, _hedge_weights)
                   if incremental is not None else _hedge_weights(score, cfg, vol, step=step))

    _bail()

    # 两个权重构造器都返回**稠密**矩阵（每一根 bar 都有值）：调仓日之间保持
    # 上一组的仓位，调仓日整体换一次。不要在这里再 ffill —— 那会把「主动平掉」
    # 和「还没调仓」混成同一个 NaN。
    weights = weights.reindex(columns=score.columns).fillna(0.0)
    # 杠杆：和单品种那条路同一个仓位口径。截面原来恒按 1 倍名义额算，
    # 而「多品种回测」按「资金分配 ÷ 保证金」开仓（默认 30% / 10% = 3 倍），
    # 两条路因此天然差一大截。放在这里统一乘，权重、换手、成本一起跟着走
    lev = leverage_vector(frames, bt).reindex(weights.columns).fillna(1.0)
    if float(lev.min()) != 1.0 or float(lev.max()) != 1.0:
        weights = weights * lev
    # 手数要用「乘数」和「逐根复权因子」。放在这里一次算好，逐品种和组合两条
    # 拆账路径共用同一份（两处各算一遍必然会在某个品种上分叉）
    mults = mult_vector(frames)
    scols = {}
    for sym, df in frames.items():
        if df is None or not len(df) or "price_scale" not in df.columns:
            continue
        s = pd.to_numeric(df["price_scale"], errors="coerce")
        scols[sym] = s.reindex(weights.index)
    scales = pd.DataFrame(scols) if scols else None
    port_ret = (weights.shift(1) * rets).sum(axis=1)
    fee = (weights.diff().abs() * cvec).sum(axis=1).fillna(0.0)
    net = port_ret - fee

    # **单利**：本金固定，每根盈亏直接加在账户上 —— 权重本身就是**本金**的比例
    # （不是当时权益的比例），所以净值 = 1 + Σ净收益。原来是
    # `(1+net).cumprod()`，那是把每根收益按当时权益复利滚一遍：本金涨上去之后
    # 同样的盈亏会被算成更小的百分比，期末资金、成本、夏普、卡玛跟着全偏，
    # 和单品种那条「固定手数」的口径也对不上
    equity = 1.0 + net.cumsum()
    # 亏穿本金就钉在 0：负数净值没有意义，还会把回撤 / 夏普一起算崩
    equity = equity.clip(lower=0.0)
    equity.iloc[0] = 1.0
    bpy = bt.bars_per_year or 252.0
    n_reb = len(range(0, len(score), step))
    # 成本占**本金**的比例。单利下本金恒定，`fee`（当根换手 × 单边成本率）
    # 本身就已经是「占本金多少」，不用再乘当时净值
    m = _metrics(equity, bpy)
    m["cost_pct"] = float(fee.sum())
    # 成交额（同样是占本金的比例）：成本率 = 成本 ÷ 成交额，绩效页那一行
    # 显示的是它。换手 Σ|Δw| 就是「这一根买卖了本金的多少倍」
    turnover = weights.diff().abs().sum(axis=1).fillna(0.0)
    m["notional_pct"] = float(turnover.sum())

    # 逐品种拆账。Σ 各品种的贡献 = `net`，所以各腿净值加总就是组合净值 ——
    # 绩效页切到单品种时看的是这一条，不是「组合净值 × 权重」那种近似
    per_symbol: dict = {}
    ones = pd.Series(1.0, index=weights.index)
    for sym in weights.columns:
        if sym not in rets or sym not in close:
            continue
        wv = weights[sym]
        cv = float(cvec.get(sym, 0.0) or 0.0)
        lfee = wv.diff().abs().fillna(0.0) * cv
        lnet = wv.shift(1).fillna(0.0) * rets[sym].fillna(0.0) - lfee
        leq = (1.0 + lnet.cumsum()).clip(lower=0.0)
        leq.iloc[0] = 1.0
        per_symbol[sym] = {
            "equity": leq,
            "cost_pct": float(lfee.sum()),
            "notional_pct": float(wv.diff().abs().fillna(0.0).sum()),
            "trades": trades_from_weights(
                weights[[sym]], close[[sym]], rets=rets[[sym]],
                cvec=pd.Series({sym: cv}, dtype=float), eq_prev=ones,
                mults=mults, scales=scales,
                dates=exec_dates[[sym]] if exec_dates is not None else None),
        }
    return CrossResult(
        equity=equity, weights=weights, metrics=m,
        label=label, legs=int(weights.abs().gt(0).sum(axis=1).max() or 0),
        n_rebalance=n_reb,
        step=step, bars_per_day=bpd,
        # `eq_prev` 给常数 1.0（= 本金）：单利下每根的盈亏都按本金算，
        # 不是按当时权益算
        trades=trades_from_weights(weights, close, rets=rets, cvec=cvec,
                                   eq_prev=ones, mults=mults, scales=scales,
                                   dates=exec_dates),
        per_symbol=per_symbol,
        score=score,
        # 第二步自己的时钟（因子分析页要用它算横截面 IC）。以前这里只有第一步
        # 的周期可选，所以叫 `score_step1`；现在第二步独立了，它就是「排名那份
        # 分数在它自己时钟上的样子」
        score_step1=_clip_to_bt(score_src if src2 is not frames else None, cfg),
    )


def to_result(out: "CrossResult", label: str = "", step: int = 0,
              bpy: float = 252.0, initial_cash: float = 100_000.0):
    """把 `CrossResult` 包成 `backtest.Result`，好让现成的绩效页直接吃得下。

    绩效表里的「交易」还是按**调仓区间**算的（区间收益为正算赢）：截面策略的
    仓位是按权重挂着的，按成交笔数算胜率会全是 0。交易记录那一页用的是
    `trades_from_weights` 切出来的持仓段，两者口径不同，各管一处。

    `step` 不给就用 `out.step` —— 那个是引擎按数据密度换算好的**根数**。
    调用方自己拿 `cfg.step()` 传进来的话，选品种模式（按天 / 月）会因为手上
    没有密度而退回 1 根/天，区间数凭空多出几十倍，胜率、盈亏比全跟着错。
    """
    from ttrade.backtest import Result, _metrics

    eq = out.equity.dropna()
    w = out.weights.reindex(eq.index).fillna(0.0)
    has_long = (w > 0).any(axis=1)
    has_short = (w < 0).any(axis=1)
    pos = pd.Series(0.0, index=eq.index)
    pos[has_long.to_numpy()] = 1.0
    pos[(has_short & ~has_long).to_numpy()] = -1.0

    m = dict(_metrics(eq, pos, [], bpy, base=1.0))
    # 归一化净值的「本金」是 1.0，绩效表「本金」那行要的是真钱
    m["initial_cash"] = float(initial_cash or 0.0)
    ret = eq.pct_change().fillna(0.0)
    step = max(1, int(step or out.step or 1))
    seg: list[float] = []
    for i in range(0, len(ret), step):
        chunk = ret.iloc[i:i + step]
        if len(chunk):
            seg.append(float((1.0 + chunk).prod() - 1.0))
    n = len(seg)
    wins = [x for x in seg if x > 0]
    losses = [x for x in seg if x <= 0]
    gross_win = sum(wins)
    gross_loss = abs(sum(losses))
    m["n_trades"] = n
    m["n_long"] = n if bool(has_long.any()) else 0
    m["n_short"] = n if bool(has_short.any()) else 0
    m["win_rate"] = (len(wins) / n) if n else 0.0
    m["avg_trade"] = (sum(seg) / n) if n else 0.0
    m["profit_factor"] = ((gross_win / gross_loss) if gross_loss > 0
                          else (999.0 if gross_win > 0 else 0.0))
    # 平均盈亏比：和 `backtest._metrics` 同一个口径（平均盈利 ÷ 平均亏损），
    # 盈利因子 = 胜率/(1−胜率) × 它。截面这里「一笔」= 一个调仓区间
    m["avg_win"] = (sum(wins) / len(wins)) if wins else 0.0
    m["avg_loss"] = (sum(losses) / len(losses)) if losses else 0.0
    m["payoff"] = ((m["avg_win"] / abs(m["avg_loss"])) if m["avg_loss"] < 0
                   else (999.0 if m["avg_win"] > 0 else 0.0))
    m["avg_bars"] = float(step)
    m["best_trade"] = max(seg) if seg else 0.0
    m["worst_trade"] = min(seg) if seg else 0.0
    # 绩效表里「期末资金」这一行读的是 `final_equity`，`backtest._metrics` 不算
    # 它（那是 `run_backtest` 事后补的），这里得自己补上。
    # **要乘回本金**：截面净值是「归一化到 1.0」的曲线，`eq.iloc[-1]` 是倍数
    # （2.5 倍），直接写进去绩效表就成了「期末资金 $2」
    m["final_equity"] = float(eq.iloc[-1]) * float(initial_cash or 0.0)
    # 成本：截面净值是归一化曲线，金额只能按本金折回去。换手是逐根扣的，
    # 所以「总成本」在这里是「如果本金是 initial_cash，这一路换了多少次手」
    cost_pct = float(out.metrics.get("cost_pct") or 0.0)
    m["total_cost"] = cost_pct * float(initial_cash or 0.0)
    m["avg_cost"] = float(m["total_cost"] / n) if n else 0.0
    # 成本率：两个比例相除，本金直接约掉（乘回金额只是为了让「成交额」这一列
    # 和 `total_cost` 同单位，界面上真要显示也能用）
    notional_pct = float(out.metrics.get("notional_pct") or 0.0)
    m["notional"] = notional_pct * float(initial_cash or 0.0)
    m["cost_rate"] = float(cost_pct / notional_pct) if notional_pct > 0 else 0.0
    # 逐笔金额：`trades_from_weights` 算出来的是「占初始本金的比例」，这里乘回
    # 本金。用 `replace` 生成新对象，别原地改 `out.trades` —— 同一个 `CrossResult`
    # 被包两次（主窗口 + 组合页）时，原地改会乘两遍本金
    #
    # 手数同理：那边算的是「每 1 元本金对应几手」，乘回本金才是真手数。不乘的话
    # 界面上会显示 0.0000029 手（用户 2026-11-23 报「交易记录没有手数」的后半段）
    cash = float(initial_cash or 0.0)
    # 手数按**四舍五入取整**（用户 2026-11-25：「回测手数也需要取整」）：
    # 实盘 targets_from_weights 用同一个 round_lots，回测不取整就会出现
    # 「实盘下 458 手、回测交易记录写 458.46 手」的对不上。取整后多空名义额
    # 不再精确等于本金×权重（用户 2026-11-25：「多空不必精确一致，运行存在
    # 误差」），gross/cost 仍按连续权重算（净值口径不变）。
    trades = [replace(t, gross=float(t.gross) * cash, cost=float(t.cost) * cash,
                      lots=float(round_lots(float(t.lots) * cash)))
              for t in out.trades]

    # ---- 逐品种：每条腿单独成一份 Result，绩效页的「品种」下拉框直接换过去
    #
    # 腿的净值也是归一化的（1.0 = 本金），所以指标同样按 `base=1.0` 算，
    # 金额项乘回本金。成本按**这个品种自己**的换手算 —— 组合的总成本是各腿
    # 成本相加，切到单品种时不能拿组合的总成本去摊
    legs: dict = {}
    for sym, leg in (getattr(out, "per_symbol", None) or {}).items():
        leq = leg["equity"]
        lpos = pd.Series(np.sign(out.weights[sym].reindex(leq.index).fillna(0.0)),
                         index=leq.index, name="position")
        ltrades = [replace(t, gross=float(t.gross) * cash, cost=float(t.cost) * cash,
                           lots=float(round_lots(float(t.lots) * cash)))
                   for t in leg["trades"]]
        lm = dict(_metrics(leq, lpos, ltrades, bpy, base=1.0))
        lm["initial_cash"] = cash
        lm["final_equity"] = float(leq.iloc[-1]) * cash
        lm["total_cost"] = float(leg["cost_pct"]) * cash
        lm["notional"] = float(leg["notional_pct"]) * cash
        lm["avg_cost"] = float(lm["total_cost"] / lm["n_trades"]) if lm["n_trades"] else 0.0
        lm["cost_rate"] = (float(lm["total_cost"] / lm["notional"])
                           if lm["notional"] > 0 else 0.0)
        legs[str(sym)] = Result(equity=leq * cash, position=lpos, trades=ltrades,
                                metrics=lm, label=str(sym))

    # 🔴 **主结果的 equity 必须乘回本金**（2026-11-25）：上面 `m` 是按归一化
    # 净值（base=1.0）算的，指标本身是比例不受量纲影响；但 `Result.equity`
    # 是对外接口 —— 阶段分析 `stage_table(eq, base=initial_cash)`、回撤
    # `drawdown_series(eq, initial_cash)`、组合 `combine()` 的 `base=eq.iloc[0]`
    # 全拿它当**真金**。以前这里返回归一化的 eq（首值 1.0），分母却是真金
    # 100000 ⇒ 阶段分析首年 (1−100000)/100000 = −100%、其余年份 ±0.0，
    # 组合报告里 `cost_pct=total_cost/eq.iloc[0]` 也把成本放大 10 万倍。
    # 各腿上面已经 `equity=leq * cash`，这里统一量纲，主与腿才对得上。
    return Result(equity=eq * cash, position=pos, trades=trades,
                  metrics=m, label=label, legs=legs)


@dataclass
class CrossReport:
    """截面因子分析的结论。表格给数字，三条曲线给形状。"""

    table: pd.DataFrame                 # index=因子键（含 "__score__"），列见 `_REP_COLS`
    ic: pd.Series                       # 合成分数的逐期截面 IC
    quantile: pd.Series                 # 分位组的平均前向相对收益（index=1..q）
    spread: pd.Series                   # 多空价差累计净值
    horizon: int = 5
    n_bars: int = 0
    error: str = ""
    #: 每个因子**各自**的逐期截面 IC（键同 `table.index`，含 `__score__`）。
    #: 给「双击因子表某一行看它自己的 IC 曲线」用（用户 2026-12-07）。
    #: 算 `table` 的时候本来就逐因子算过一遍 `_row_ic`，这里一并留下来 ——
    #: 不留的话界面要为了画一条线把整个截面再算一遍。
    ic_series: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.error and self.table is not None and not self.table.empty


_REP_COLS = ("label", "ic", "ic_mean", "ir", "ic_pos", "t", "cover")


def _row_ic(panel: pd.DataFrame, fwd: pd.DataFrame, min_n: int = MIN_CROSS) -> pd.Series:
    """逐行（每根 bar）的横截面 Spearman 秩相关。

    秩相关而不是 Pearson：截面只有 6 个品种，Pearson 被一个极端值带偏得太厉害。
    `rank(axis=1)` 一次排完整张表，比逐行调 `spearman()` 快两个数量级。
    """
    rz = panel.rank(axis=1)
    rf = fwd.rank(axis=1)
    both = rz.notna() & rf.notna()
    n = both.sum(axis=1)
    zc = rz.where(both).sub(rz.where(both).mean(axis=1), axis=0)
    fc = rf.where(both).sub(rf.where(both).mean(axis=1), axis=0)
    num = (zc * fc).sum(axis=1)
    den = np.sqrt((zc ** 2).sum(axis=1) * (fc ** 2).sum(axis=1))
    ic = num / den.replace(0.0, np.nan)
    return ic.where(n >= max(2, min_n))


def _rel_fwd(frames: dict[str, pd.DataFrame], index, horizon: int) -> pd.DataFrame:
    """截面相对的前向收益：每根 bar 减去当期的横截面均值。

    和机器学习那边的标签是同一个口径 —— 多空对冲拿不到「整个板块一起涨」的
    beta，因子要解释的是「谁比谁强」，不是「大家一起涨了多少」。
    """
    from ttrade.factor_metrics import forward_return

    cols = {}
    for sym, df in frames.items():
        if df is None or df.empty:
            continue
        cols[sym] = forward_return(df, horizon).reindex(index)
    if not cols:
        return pd.DataFrame(index=index)
    fwd = pd.concat(cols, axis=1).reindex(index)
    return fwd.sub(fwd.mean(axis=1), axis=0)


def factor_report(frames: dict[str, pd.DataFrame], keys: list[str],
                  score: pd.DataFrame, fcfg=None, reverse: dict | None = None,
                  quantiles: int = 5,
                  factor_extra: dict[str, dict] | None = None,
                  base_period: str = "") -> CrossReport:
    """截面因子分析：每个因子在这批品种上「排得准不准」。

    和时序那套因子分析的差别就在**口径**：时序算的是「这个因子跟自己历史比，
    高低能不能预测自己的涨跌」；这里算的是「每根 bar 上，因子给这批品种排的
    名次，和它们下一段相对涨跌的名次对不对得上」。同一个因子两边的 IC 可以
    差很远 —— 动量在时序上常常是负的（追涨杀跌），在截面上经常是正的（强的
    继续强）。
    """
    from ttrade.factor_metrics import newey_west_t

    if score is None or score.empty:
        return CrossReport(pd.DataFrame(), pd.Series(dtype=float),
                           pd.Series(dtype=float), pd.Series(dtype=float),
                           error="没有截面分数")
    # `fcfg` 既可能是 FactorConfig（脚本里直接调），也可能是 CrossConfig 里那个
    # 序列化过的 dict（GUI 走的是这条路）
    if isinstance(fcfg, dict):
        horizon = max(1, int(fcfg.get("horizon", 5) or 5))
    else:
        horizon = max(1, int(getattr(fcfg, "horizon", 5) or 5))
    rev = {k for k, v in (reverse or {}).items() if v}
    index = score.index
    fwd = _rel_fwd(frames, index, horizon)

    rows = []
    panels: dict[str, pd.DataFrame] = {}
    #: 逐因子的截面 IC 序列（`table` 的每一行都留一份，含 `__score__`）。
    #: 算 `table` 时本来就调过 `_row_ic`，顺手存下来给界面画曲线用
    ics: dict = {}
    for spec in keys or []:
        if not factors.is_factor(spec):
            continue
        base, p = factors.split_spec(spec)
        p = p or _inst_period(spec, fcfg)
        cross = bool(p) and p != str(base_period or "")
        raw = {}
        for sym, df in frames.items():
            src = df
            if cross:
                # 评估表用的是 `frames`（基准周期）+ 调用方给的别的周期行情。
                # 没给就跳过这一行 —— 按基准周期算一份、标上「周线」，比缺一行更糟
                src = ((factor_extra or {}).get(sym) or {}).get(p)
                if src is None or src.empty:
                    continue
            try:
                s = factors.raw(src, base)
            except Exception:  # noqa: BLE001
                continue
            if cross:
                s = fstrat.align_to_base(s, df.index, base_period, p)
            raw[sym] = s
        if len(raw) < MIN_CROSS:
            continue
        panel = pd.concat(raw, axis=1).sort_index().ffill().reindex(index)
        if not panel.notna().any().any():
            continue
        z = _cross_z(panel)
        if _rev_of(spec, rev):
            z = -z
        panels[spec] = z
        rows.append((spec, factors.spec_label(spec), z))

    # 合成分数也占一行：它是「这一堆因子合起来」的实际排序依据
    rows.append(("__score__", "合成分数（实际用于排序）", score))

    table = []
    for key, label, panel in rows:
        ic = _row_ic(panel, fwd)
        ics[key] = ic
        valid = ic.dropna()
        n = int(panel.notna().sum().sum())
        tot = int(panel.shape[0] * max(1, panel.shape[1]))
        rec = {"key": key, "label": label, "n": int(len(valid)),
               "cover": (n / tot) if tot else 0.0,
               "ic": float(valid.mean()) if len(valid) else float("nan"),
               "ic_mean": float(valid.mean()) if len(valid) else float("nan"),
               "ic_std": float(valid.std(ddof=1)) if len(valid) > 1 else float("nan"),
               "ic_pos": float((valid > 0).mean()) if len(valid) else float("nan"),
               "t": float(newey_west_t(valid.to_numpy())) if len(valid) > 12
                    else float("nan")}
        sd = rec["ic_std"]
        rec["ir"] = (rec["ic_mean"] / sd) if sd and np.isfinite(sd) and sd > 0 \
            else float("nan")
        table.append(rec)

    rep = pd.DataFrame(table).set_index("key") if table else pd.DataFrame()

    # 分位收益 + 多空价差：用合成分数分组，看单调性和「两头差多少」
    qret = pd.Series(dtype=float)
    spread = pd.Series(dtype=float)
    ic_score = pd.Series(dtype=float)
    if "__score__" in rep.index:
        ic_score = _row_ic(score, fwd)
        q = max(2, int(quantiles))
        pct = score.rank(axis=1, pct=True)
        bucket = np.ceil(pct.to_numpy() * q)
        means = {}
        for b in range(1, q + 1):
            mask = np.isfinite(bucket) & (bucket == b)
            means[b] = fwd.where(mask).mean(axis=1)
        qdf = pd.DataFrame(means, index=index)
        qret = qdf.mean().rename_axis("bucket")
        top, bot = qdf[q], qdf[1]
        spread = (1.0 + (top - bot).fillna(0.0)).cumprod()

    return CrossReport(table=rep, ic=ic_score, quantile=qret, spread=spread,
                       horizon=horizon, n_bars=int(len(score)),
                       ic_series=ics)


def vol_panel(frames: dict[str, pd.DataFrame], index, incremental=None) -> pd.DataFrame:
    """各品种的滚动波动率（收益率的滚动标准差），对齐到截面面板的索引上。

    用**收益率**而不是价格：铜一手 7 万、玉米一手 3 千，价格量级差 20 倍，拿价格
    标准差当风险，玉米会永远拿到最大权重。收益率才可比。

    `shift(1)` 不是为了防未来函数（`run()` 里权重本来就 `shift(1)` 才成交），
    而是让第 t 根的权重只用 t 之前已经收完的收益 —— 否则同一根 bar 的收盘价
    既决定波动率又决定仓位，回测会比实盘乐观。
    """
    close = close_panel(frames).reindex(index).ffill()
    if incremental is not None:
        return incremental.volatility(close, VOL_WINDOW, VOL_MIN_OBS)
    rets = close.pct_change()
    vol = rets.rolling(VOL_WINDOW, min_periods=VOL_MIN_OBS).std()
    return vol.reindex(index).ffill()


def _rp_share(vol_row: np.ndarray, mask: np.ndarray, total: float) -> np.ndarray:
    """风险平价的权重：选中的那几只里，波动率越低分到的钱越多。

    严格的风险平价要解一个优化（让每只的风险贡献相等），这里用**逆波动率**：
    `w_i ∝ 1/σ_i`。它在「各品种相关性相同」时就是精确解，相关系数不一致时是
    业界最常用的近似 —— 比等权好得多，而且一行公式，看得懂也跑得快。

    波动率算不出来（新品种还没攒够 60 根）时退回等权：给 0 权重等于把它踢出
    组合，可它明明是刚被截面选中的强者。
    """
    out = np.zeros(len(vol_row), dtype=float)
    idx = np.nonzero(mask)[0]
    if not len(idx):
        return out
    v = vol_row[idx]
    inv = np.where(np.isfinite(v) & (v > 1e-12), 1.0 / np.maximum(v, 1e-12), np.nan)
    if not np.isfinite(inv).any():
        out[idx] = total / len(idx)
        return out
    # 缺一个就用这一腿的中位数顶上：既不让它变成 0 权重，也不让它因为「分母小」
    # 反而拿到最大权重
    inv = np.where(np.isfinite(inv), inv, np.nanmedian(inv))
    out[idx] = total * inv / inv.sum()
    return out


def _tier_units(cfg: CrossConfig) -> list[float]:
    """每档的份数。没配就按 2^(n-1) 递减：3 档是 4/2/1，4 档是 8/4/2/1。

    为什么默认**指数**递减而不是等差（3/2/1）：排第一的那只和排第三的那只，
    确定性差得不是「一倍」，是一个数量级。HL-trend 用的是 4/2/1，同一个道理。
    """
    units = [float(u) for u in (cfg.tier_units or []) if float(u) > 0]
    if not units:
        n = max(2, int(cfg.tiers or 2))
        units = [2.0 ** (n - 1 - i) for i in range(n)]
    return units


def _tier_share(mat_row: np.ndarray, mask_row: np.ndarray, tiers: int,
                units: list[float], ascending: bool = False) -> np.ndarray:
    """把一行里选中的几只按分数切成 `tiers` 段，各段拿 `units[i]` 份，归一化到 1。

    `ascending=True` 给空头用：空头要的是「最弱的那几个」，按分数升序排，
    否则第一档会分给空头里**最强**的那只 —— 正好反了。
    """
    out = np.zeros(len(mat_row), dtype=float)
    idx = np.nonzero(mask_row)[0]
    if not len(idx):
        return out
    v = np.nan_to_num(mat_row[idx], nan=(np.inf if ascending else -np.inf))
    order = idx[np.argsort(v if ascending else -v, kind="stable")]
    chunks = np.array_split(order, min(max(1, int(tiers)), len(order)))
    for ci, ch in enumerate(chunks):
        if not len(ch):
            continue
        u = units[ci] if ci < len(units) else units[-1]
        out[ch] = float(u)
    total = out.sum()
    return out / total if total > 0 else out


def _pool_tick_rows(index: pd.Index, every: int, unit: str) -> pd.Series:
    """哪些行是「重排品种池」的时点。

    `unit="day"`：每个交易日的第一根；`=1` 就是天天重排，`=3` 是每 3 个
    交易日一次。`unit="month"`：每个自然月的第一根。

    **不能按「第 N 根」算**：一天的根数在不同品种上差别很大（夜盘到 02:30 的
    品种一天 68 根，股指只有 48 根），按根数写死会让「每 3 个交易日」在短
    交易日的品种上变成「每 1.5 天」。
    """
    every = max(1, int(every or 1))
    idx = pd.DatetimeIndex(index)
    if len(idx) == 0:
        return pd.Series(dtype=bool, index=index)
    if str(unit or "day").lower() == "month":
        lab = idx.to_period("M")
    else:
        lab = idx.normalize()          # 交易日（含夜盘归属：天勤的 bar 已归到交易日）
    codes = pd.factorize(lab, use_na_sentinel=False)[0]
    # 每个周期的**第一根**才是候选采样点。不能用 `codes % every == 0` ——
    # codes 是周期序号，`every=1` 时它对每一行都成立，等于没采样（第一版就是
    # 这么写的，「按月」实测月内照样变）
    first = np.r_[True, codes[1:] != codes[:-1]]
    seq = np.cumsum(first) - 1         # 周期的序号 0,1,2,…
    pick = first & ((seq % every) == 0)
    return pd.Series(pick, index=index)


def _apply_pool(score: pd.DataFrame, pool: pd.DataFrame,
                top_pct: float, min_keep: int = 0,
                reb: int = 1, reb_unit: str = "day") -> pd.DataFrame:
    """第一步：把池外的品种打成 NaN，后面那一步就只看池内。

    用**逐 bar 的横截面分位**判池，不是「整段一次算完再定池」：金额因子每天
    都在变，拿全样本的排名定池等于用了未来信息。`rank(pct=True)` 是逐行的，
    天然 PIT。

    池因子那天整行没值（新品种上市前、数据缺口）时**不筛**，原样放行 ——
    宁可在缺数据的那几天少一层过滤，也不要凭空整组空仓。

    `reb / reb_unit` = 多久重排一次池。判好的布尔蒙版只在重排时点采样一次，
    其余行沿用上一次的结果（ffill）—— 这就是「每 N 个交易日筛一次」的落地：
    间隔内池子不动，池外的品种哪怕这几天变强也进不来。
    """
    p = pool.reindex(index=score.index, columns=score.columns).ffill()
    if p.empty or not p.notna().any().any():
        return score
    # **升序**排名：分数越高（越该留在池里）名次越大，1.0 是最强。
    # 用降序的话 `rank=1.0` 会落在最弱的那只身上，`<= pct` 就变成「留下最弱的
    # 一半」—— 金额因子下这正好是「只留最不流动的品种」，完全反了
    r = p.rank(axis=1, ascending=True, pct=True)
    thr = pd.Series(1.0 - float(top_pct) / 100.0, index=p.index)
    if min_keep:
        n = p.notna().sum(axis=1).replace(0, np.nan)
        thr = np.minimum(thr, (1.0 - float(min_keep) / n).fillna(0.0))
    keep = r.gt(thr, axis=0) & p.notna()
    blank = p.notna().sum(axis=1) < MIN_CROSS
    keep = keep | np.repeat(blank.to_numpy()[:, None], p.shape[1], axis=1)
    # 采样只在「重排时点」上取值，其余行沿用上一次的结果。
    # 日线数据上每一个时点都是它自己的采样点，所以这一段对日线等价于逐 bar；
    # 分钟线上才会真正把池子「钉住」到下一次重排（这正是这个参数要的效果）。
    tick = _pool_tick_rows(keep.index, int(reb or 1), str(reb_unit or "day"))
    if tick.any():
        staged = keep.astype(float).where(tick, np.nan).ffill()
        keep = staged.fillna(1.0).astype(bool)
    return score.where(keep)


def _hedge_weights(score: pd.DataFrame, cfg: CrossConfig,
                   vol: pd.DataFrame | None = None,
                   step: int | None = None) -> pd.DataFrame:
    """多强空弱。**多空合在一起分钱**，净敞口不再钉在 0（见下面那段）。

    多空腿数可以不一样（`top_pct` / `bot_pct`）：多 10% 空 10% 是常见的对称
    写法，但「多最强的 10%、空最弱的 20%」也讲得通（下跌时弱者更弱）。

    ## 资金分配：**多空合在一起算**（2026-11-23 改）

    用户原话：「多空腿不必等值，所有多的和空的品种合在一起做资金分配，比如风险
    平价（等权、按分数加权、分档）等」。

    原来是「多头腿分 0.5、空头腿分 0.5，各自腿内再平分」，好处是净敞口恒为 0，
    代价是**腿内怎么分完全不管两边谁更该多拿钱**：多头这边是 5 只低波动品种、
    空头那边是 1 只高波动妖票，两条腿照样各拿一半 —— 按风险平价的本意，这时候
    应该给多头更多钱。

    现在改成：选中的**全部品种（多 + 空）放在一张表里**归一化，`weight` 决定每只
    拿多少份，符号跟着它是多头还是空头。于是 Σ|w| 仍然 = 1（×杠杆），但
    **多头合计不必等于空头合计，净敞口不再是 0** —— 这是这个口径的代价，
    界面上写在摘要里，不能让用户以为还是对冲：

    - 等权：每只 1/N（N = 多头数 + 空头数）
    - 按分数：`w ∝ |分数|`
    - 风险平价：`w ∝ 1/σ`（波动越小给越多，同一个意思：让每只的风险贡献接近）
    - 分档：按 |分数| 降序切 N 档，第 1 档拿最多份

    分档用 **|分数|** 排序而不是「多头降序、空头升序」：合并之后只有一个队列，
    强弱是「信号有多确定」，多空两侧对称 —— 空头里最弱的那只 |分数| 最大，照样
    进第一档。

    ## `weight_scope="legs"`：回到「多空各半仓」

    合并分配是用户 2026-11-23 明确要的口径，但它**不是**对冲的定义式。
    需要净敞口恒为 0 的场合（复现 future_quant 的 HL point，或者就是要一条
    严格市场中性的曲线）把 `weight_scope` 设成 `"legs"`，走 `_legs_share`：
    多头腿内归一、空头腿内归一、两边各 0.5。默认仍是 `pooled`。
    """
    rows, top, bot, k_long, k_short, ok = _rank(score, cfg, step=step)
    mat = score.to_numpy(dtype=float)[rows]
    w = np.zeros(mat.shape, dtype=float)
    scope = str(getattr(cfg, "weight_scope", "pooled") or "pooled").strip().lower()
    if scope not in ("pooled", "legs"):
        scope = "pooled"
    use_tier = cfg.weight == "tier" and int(cfg.tiers or 0) >= 2
    use_risk = cfg.weight == "risk" and vol is not None
    if use_tier:
        units = _tier_units(cfg)
    if use_risk:
        vmat = vol.to_numpy(dtype=float)[rows]
    for i in range(len(rows)):
        if not ok[i]:
            continue
        sel = top[i] | bot[i]
        if not sel.any():
            continue
        if use_tier:
            raw = _tier_row(mat[i], sel, int(cfg.tiers), units)
        elif use_risk:
            v = vmat[i]
            raw = np.where(np.isfinite(v) & (v > 1e-12),
                           1.0 / np.maximum(v, 1e-12), np.nan)
        elif cfg.weight == "score":
            raw = np.abs(np.nan_to_num(mat[i], nan=0.0))
        else:
            raw = np.ones(mat.shape[1], dtype=float)
        if scope == "legs":
            w[i] = _legs_share(raw, top[i], bot[i])
        else:
            w[i] = _pooled_share(raw, top[i], bot[i])
    return _place(score, rows, w, ok)


def _tier_row(mat_row: np.ndarray, sel_row: np.ndarray, tiers: int,
              units: list[float]) -> np.ndarray:
    """一行的分档份数（**不归一化**，交给 `_pooled_share` 统一归一）。

    按 `|分数|` 降序切档：合并之后多空是同一个队列，|分数| 大 = 信号确定。
    """
    out = np.zeros(len(mat_row), dtype=float)
    idx = np.nonzero(sel_row)[0]
    if not len(idx):
        return out
    v = np.abs(np.nan_to_num(mat_row[idx], nan=0.0))
    order = idx[np.argsort(-v, kind="stable")]
    chunks = np.array_split(order, min(max(1, int(tiers)), len(order)))
    for ci, ch in enumerate(chunks):
        if not len(ch):
            continue
        out[ch] = float(units[ci]) if ci < len(units) else float(units[-1])
    return out


def _pooled_share(raw: np.ndarray, top: np.ndarray, bot: np.ndarray,
                  total: float = 1.0) -> np.ndarray:
    """多空混在一起按 `raw` 分 `total` 的名义额，符号跟着多空走。

    `raw` 是「每只该拿多少份」的正数（等权全 1 / |分数| / 1/σ / 分档份数），
    归一化到 Σ|w| = total。缺值的用**同组中位数**顶上 —— 既不让它变 0 权重
    （它明明是刚被选中的），也不让它因为「分母小」反而拿最大一份。

    一个品种同时落在 top 和 bot 里时按多头算（`_rank` 的 `n_valid // 2` 上限
    本来就不该让两边相交，这里是兜底）。
    """
    out = np.zeros(len(raw), dtype=float)
    sel = top | bot
    idx = np.nonzero(sel)[0]
    if not len(idx):
        return out
    v = np.asarray(raw, dtype=float)[idx]
    v = np.where(np.isfinite(v) & (v > 0), v, np.nan)
    if not np.isfinite(v).any():
        v = np.ones(len(idx), dtype=float)
    v = np.where(np.isfinite(v), v, np.nanmedian(v))
    out[idx] = total * v / v.sum()
    out[bot & ~top] *= -1.0
    return out


def _legs_share(raw: np.ndarray, top: np.ndarray, bot: np.ndarray,
                total: float = 1.0) -> np.ndarray:
    """多空**各自**归一：两边各拿 `total/2`，符号跟着多空走。

    这是 `weight_scope="legs"` 用的老语义，也是「对冲」的定义式：多头合计
    恒等于空头合计 ⇒ 净敞口恒为 0。future_quant 的 HL point 就按这个算
    （组合日收益写 `Σ(w·r)/2`，等价于两边各 0.5）。

    和 `_pooled_share` 的差别只在**分母**：这里的 Σ 是「这条腿内的 Σ」，
    那边是「多 + 空合起来的 Σ」。所以选出来的多空只数不等、或者两边波动
    水平系统性不同时，两者结果不一样 —— 这不是精度差异，是两条不同的策略。

    **只有一边有持仓时**，把全部 `total` 给这一边：否则「只做多」的策略会
    凭空变成半仓，敞口砍掉一半还不报错（和 `_pooled_share` 的兜底一致）。
    """
    out = np.zeros(len(raw), dtype=float)
    bot_only = bot & ~top
    both = bool(top.any()) and bool(bot_only.any())
    each = (total * 0.5) if both else total
    for mask, sign in ((top, 1.0), (bot_only, -1.0)):
        idx = np.nonzero(mask)[0]
        if not len(idx):
            continue
        v = np.asarray(raw, dtype=float)[idx]
        v = np.where(np.isfinite(v) & (v > 0), v, np.nan)
        if not np.isfinite(v).any():
            v = np.ones(len(idx), dtype=float)
        v = np.where(np.isfinite(v), v, np.nanmedian(v))
        out[idx] = sign * each * v / v.sum()
    return out


def _rank(score: pd.DataFrame, cfg: CrossConfig, all_in: bool = False,
          step: int | None = None):
    """调仓日上「谁在前、谁在后」一次性排完。

    返回 `(行号, 多头掩码, 空头掩码, 多头几个, 空头几个, 有效行掩码)`。
    逐行 `nlargest` 在 5 分钟全历史上是 4 万多次 pandas 调用、七十秒；这里按轴
    排序一次就够 —— 拖一下「调仓间隔」不至于卡住半分钟。

    `all_in=True` 是给「选品种 + 时序」那条路用的：**不按 top_pct 截断**，有分数
    的品种全进（`k_long` 直接取有效数）。选品种模式没有「多几个空几个」这回事，
    腿数由时序信号逐品种决定；这里只负责把「有分数的」挑出来，排序仍然有用
    （`weight="score"` / `"tier"` 要靠它分钱）。

    NaN 必须排到两端之外：多头侧按 `-inf` 参与排序，空头侧按 `+inf`，这样
    「有效品种不足」的品种永远不会被选中，和 `dropna()` 之后再排等价。
    """
    step = max(1, int(step or cfg.step()))
    rows = np.arange(0, len(score), step)
    mat = score.to_numpy(dtype=float)[rows] if len(rows) else np.zeros((0, score.shape[1]))
    n_valid = np.sum(~np.isnan(mat), axis=1)
    ok = n_valid >= MIN_CROSS

    def _n(pct: float) -> np.ndarray:
        k = np.round(n_valid * float(pct or 0) / 100.0).astype(int)
        k = np.maximum(1, np.minimum(k, np.maximum(1, n_valid // 2)))
        return np.where(ok, k, 0)

    if all_in:
        # 全进：k 就是有效数，不受 `n_valid // 2` 那个上限约束（那是给对冲
        # 留的 —— 多空各占一半名义，一边吃掉全部品种就变成单边了）
        k_long = np.where(ok, n_valid, 0)
        k_short = np.zeros(len(rows), dtype=int)
    else:
        k_long = (np.zeros(len(rows), dtype=int) if cfg.short_only
                  else _n(cfg.top_pct))
        k_short = (np.zeros(len(rows), dtype=int) if cfg.long_only
                   else _n(cfg.bot_pct))
    top = np.zeros(mat.shape, dtype=bool)
    bot = np.zeros(mat.shape, dtype=bool)
    width = int(max(k_long.max() if len(k_long) else 0,
                    k_short.max() if len(k_short) else 0))
    if width:
        hi = np.argsort(-np.where(np.isnan(mat), -np.inf, mat), axis=1, kind="stable")
        lo = np.argsort(np.where(np.isnan(mat), np.inf, mat), axis=1, kind="stable")
        for j in range(width):
            sel = np.nonzero(k_long > j)[0]
            if len(sel):
                top[sel, hi[sel, j]] = True
            sel = np.nonzero(k_short > j)[0]
            if len(sel):
                bot[sel, lo[sel, j]] = True
    return rows, top, bot, k_long, k_short, ok


def _place(score: pd.DataFrame, rows, w: np.ndarray, ok) -> pd.DataFrame:
    """把调仓日的权重放回整条时间轴，中间那段沿用上一组。

    有效品种不足的行**留空**而不是清零：`ffill` 之后就是「还没到下一个调仓日，
    先按上一组持仓挂着」，和逐行那版 `continue` 的语义一致。清零等于凭空平仓，
    会在净值和换手上多出一批假动作。
    """
    dense = np.full((len(score), score.shape[1]), np.nan)
    if len(rows):
        dense[rows[ok]] = w[ok]
    return pd.DataFrame(dense, index=score.index,
                        columns=score.columns).ffill().fillna(0.0)


def _select_weights(frames: dict[str, pd.DataFrame], score: pd.DataFrame,
                    cfg: CrossConfig, vol: pd.DataFrame | None = None,
                    step: int | None = None,
                    timing_extra: dict[str, dict] | None = None,
                    incremental=None) -> pd.DataFrame:
    """选品种 + 时序：**池内每个品种**各拿一份钱，由自己的时序信号决定方向。

    时序信号在**各自的行情表**上算（`strategies.run_strategy` / 因子策略），算完
    再对齐到截面面板的索引上。这样 5 分钟周期里各品种交易时段不同也不会串。

    这里**不看 `top_pct` / `bot_pct`**（`all_in=True`）：选品种模式没有「多几个
    空几个」这回事 —— 方向由时序信号逐品种给，先按截面砍掉一半品种等于替时序
    策略做了一半决定。要缩品种池就用第一步的筛池（`pool_top_pct`），那是按
    「能不能交易」筛的，语义清楚得多。

    钱怎么分看 `weight`：等权 / 按分数 / 风险平价（默认）/ 分档。分的是**整个
    池子**的 1.0 名义额，所以没出信号的那几只，那部分钱就空着（现金）。**不把
    空出来的份额转给有信号的品种** —— 那样信号越稀仓位越集中，等于偷偷加杠杆，
    回测和实盘都会对不上。

    分档（`weight="tier"`）在这条路尤其对路：池里第 1 名和第 40 名的确定性差得
    远，等权等于把最没把握的那只和最有把握的那只当成一回事。
    """
    sigs: dict[str, pd.Series] = {}
    for sym, df in frames.items():
        extra = (timing_extra or {}).get(sym)
        sigs[sym] = (incremental.timing_signal(sym, df, cfg, extra, _timing_signal)
                     if incremental is not None else _timing_signal(df, cfg, extra))
    sig_panel = pd.concat(sigs, axis=1).sort_index().reindex(score.index).ffill().fillna(0.0)

    rows, top, _bot, k_long, _k_short, ok = _rank(score, cfg, all_in=True,
                                                  step=step)
    if cfg.weight == "tier" and int(cfg.tiers or 0) >= 2:
        mat = score.to_numpy(dtype=float)[rows]
        units = _tier_units(cfg)
        w = np.zeros(mat.shape, dtype=float)
        for i in range(len(rows)):
            if ok[i]:
                w[i] = _tier_share(mat[i], top[i], int(cfg.tiers), units)
    elif cfg.weight == "risk" and vol is not None:
        vmat = vol.to_numpy(dtype=float)[rows]
        w = np.zeros(vmat.shape, dtype=float)
        for i in range(len(rows)):
            if ok[i]:
                w[i] = _rp_share(vmat[i], top[i], 1.0)
    elif cfg.weight == "score":
        # 按分数加权：只取正的分数当权重（截面 z-score 有一半是负数，负分给
        # 负权重等于让「最弱的那只」反向占钱，那是另一个策略了）。整行都是
        # 负分时退回等权 —— 那天没有任何一只「强」，不该因此整组空仓
        mat = score.to_numpy(dtype=float)[rows]
        pos = np.where(top, np.clip(np.nan_to_num(mat), 0.0, None), 0.0)
        s = pos.sum(axis=1)
        good = s > 0
        share = np.zeros_like(pos)
        share[good] = pos[good] / s[good, None]
        inv = 1.0 / np.maximum(k_long, 1)
        w = np.where(good[:, None], share, top * inv[:, None])
    else:
        inv = 1.0 / np.maximum(k_long, 1)
        w = top * inv[:, None]
    held = _place(score, rows, w, ok)

    # 选中的那一段里，按时序信号决定持有方向；没选中就是 0。
    # 不允许做空的市场（美股）要把负信号砍掉 —— 对冲模式早就在 `_hedge_weights`
    # 里处理了，这条路以前漏了，美股截面上照样在做空
    sig = sig_panel.to_numpy(dtype=float)
    if cfg.long_only:
        sig = np.clip(sig, 0.0, None)
    elif cfg.short_only:
        # 禁止做多：+1 砍成 0，只留 -1 / 0。权重那份钱还在（`held` 是绝对额），
        # 方向由信号的符号决定 —— 空头就是负敞口
        sig = np.clip(sig, None, 0.0)
    return held * pd.DataFrame(sig, index=held.index, columns=held.columns)


def _timing_factor_cache(state):
    if state is None:
        return None
    from ttrade.factor_strategy import FactorSignalCache
    if "factor" not in state:
        state["factor"] = FactorSignalCache()
    return state["factor"]


def _timing_signal(df: pd.DataFrame, cfg: CrossConfig,
                   extra: dict | None = None, state=None) -> pd.Series:
    """单个品种的时序信号（-1/0/1）。`extra` 是它的跨周期因子行情。"""
    if cfg.timing_family == "rule":
        key = cfg.timing_rule_key
        if key not in STRATEGIES:
            return pd.Series(0.0, index=df.index)
        try:
            params = dict(cfg.timing_rule_params or {})
            if state is not None:
                from ttrade.rule_incremental import RuleCache
                out = state.setdefault("rule", RuleCache()).compute(df, key, params)
            else:
                out = run_strategy(df, key, params)
            return pd.Series(out["signal"], index=df.index).astype(float).fillna(0.0)
        except Exception:  # noqa: BLE001
            return pd.Series(0.0, index=df.index)
    keys = [k for k in (cfg.timing_factor_keys or []) if factors.is_factor(k)]
    if not keys:
        return pd.Series(0.0, index=df.index)
    try:
        from ttrade import factor_strategy as fstrat

        _td = {k: v for k, v in (cfg.timing_factor_cfg or {}).items()
               if k in fstrat.FactorConfig.__dataclass_fields__}
        # 老存档没有 `window_unit` ⇒ window 是 bar 根数（见 `replay.factor_config`）
        _td.setdefault("window_unit", "bar")
        fc = fstrat.FactorConfig(**_td)
        fc.reverse = dict(cfg.timing_factor_reverse or {})
        out = fstrat.run_factor_strategy(
            df, cfg.timing_factor_mode or "single", keys, fc,
            extra=extra, base_period=cfg.period or "",
            signal_cache=_timing_factor_cache(state))
        return pd.Series(out.df["signal"], index=out.df.index).astype(float).fillna(0.0)
    except Exception:  # noqa: BLE001
        return pd.Series(0.0, index=df.index)
