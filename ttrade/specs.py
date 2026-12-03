"""合约规格：合约乘数、保证金率。

回测和实盘都要回答「一手值多少钱、占多少保证金」，否则「50 万资金」没法折算成
手数。两个数都不写死在代码里：

- **乘数**从主力连续的成交额 / 成交量反推：`data_futures/*.csv` 里本来就有
  `volume`（手）和 `amount`（万元），成交额 ÷（手数 × 价格）就是每手多少单位。
  实测螺纹 10、铜 5、黄金 1000、股指 300、国债 10000，和交易所公布的一致。
- **保证金率**没有本地数据，按品种类别给默认值（商品 10%、股指 12%、国债 3%）。
  正常路径读「数据管理 → 品种信息」表（实盘和回测同源）；这里的默认值只在
  表里那一格是空/0 时兜底，`quote.margin` 只在「从天勤刷新」时用来填表。

本模块只依赖 pandas 和标准库，不联网。
"""

from __future__ import annotations

import os

import pandas as pd

from .paths import data_dir, resolve_in_dir

# 国债期货的保证金率明显低于商品：T/TF/TS/TL 大约 2%~5%，折 20~50 倍杠杆
_BOND = ("T", "TF", "TS", "TL")
_INDEX = ("IF", "IH", "IC", "IM")

_mult_cache: dict[str, float] = {}

#: 期货合约乘数只会是这些整数（见 `multiplier()` 末尾的就近吸附）。
#: 覆盖 1（郑商所部分品种）/ 5 / 10 / 15 / 20 / 25 / 30 / 50 / 60 / 100 / 120 /
#: 200 / 250 / 300 / 500 / 1000（黄金）/ 1500 / 3000 / 5000 / 10000。
_MULT_NICE: tuple[float, ...] = (
    1.0, 2.0, 5.0, 10.0, 15.0, 20.0, 25.0, 30.0, 50.0, 60.0, 80.0,
    100.0, 120.0, 200.0, 250.0, 300.0, 500.0, 1000.0, 1500.0, 3000.0,
    5000.0, 10000.0,
)

#: 品种 → 交易所（`exchange` 缺失时按目录扫出来的结果）
_ex_cache: dict[str, str] = {}


def _exchange_of(symbol: str, root: str) -> str:
    """品种 → 交易所。**`exchange` 传空时**从 `{SYMBOL}_{EXCHANGE}.csv` 的文件名认。

    🔴 为什么必须能容错（2026-11-29 用户：「白糖的平仓盈亏显示 28，不对，是不是
    少算了乘数?」）：28 = (5221−5217)×7×**1**，正是乘数退成了 1 的样子。
    天勤有些回报里的 `instrument_id` 是光秃秃的 `SR701`，拆出来品种 `SR`、
    交易所 `""`，文件名拼成 `SR_.csv`（不存在）⇒ 乘数兜底 1.0 ⇒ 手数×价格
    整整少算一个数量级（白糖 10 吨/手）。

    仓库里这些文件的命名本身就是「品种_交易所」，扫一眼就精确了；认不出来
    返回空串，调用方照旧兜底。
    """
    if symbol in _ex_cache:
        return _ex_cache[symbol]
    # 🔴 用 `paths.resolve_in_dir` 而不是 `glob`：仓库里的日线文件叫
    # `RB_SHFE.csv`（大写），`glob` 在 macOS/Linux 上是**纯字符串比较**，
    # 小写通配一次都匹配不到 ⇒ 交易所认不出 ⇒ 乘数退成 1.0。Windows 与 macOS
    # 默认文件系统不区分大小写，本地 `open()` 打得开，所以这个 bug 本地看不见
    # （2026-11-30 v4.0.5 的 CI 就是这么红的）。
    path = resolve_in_dir(root, symbol)
    ex = ""
    if path:
        tail = os.path.basename(path)[len(symbol) + 1:-4]
        if tail and tail.replace("_", "").isalpha():
            ex = tail.upper()
    _ex_cache[symbol] = ex
    return ex


def _csv_of(symbol: str, exchange: str, root: str) -> str:
    """`{品种}_{交易所}.csv` 的**真实**路径（大小写不敏感地找一遍）。

    `daily_csv_path()` 只负责拼名字，拼出来大小写对不对要看文件系统：Linux 上
    拼错就是「没有这个品种」。这里对着 `listdir()` 的真实文件名匹配，找不到返回空串。
    """
    return resolve_in_dir(root or data_dir("cn"), symbol, exchange)


def multiplier(symbol: str, exchange: str, root: str | None = None) -> float:
    """合约乘数（每手多少单位）。查不到时返回 1.0。

    取最近 500 根的中位数：单根会被停板、结算价、成交额单位误差影响，中位数
    不受个别异常值干扰。成交额单位是**万元**（Tushare `fut_daily` 口径）。

    `exchange` 为空时按**目录里的文件名**认交易所，见 `_exchange_of` ——
    天勤 / CTP 有些回报只给裸合约代码（`SR701`），不认这一步乘数会退成 1.0。
    """
    root = root or data_dir("cn")
    if not exchange:
        exchange = _exchange_of(symbol, root)
    key = f"{symbol}_{exchange}"
    if key in _mult_cache:
        return _mult_cache[key]
    # 🔴 不能用 `os.path.join(root, f"{key}.csv")` 直接判存在：`symbol` 小写而盘上
    # 文件是大写时，Linux 上这里就返回 1.0（乘数整整少一个数量级）。
    path = _csv_of(symbol, exchange, root)
    if not path:
        return 1.0
    try:
        df = pd.read_csv(path, usecols=["close", "volume", "amount"])
    except Exception:  # noqa: BLE001
        return 1.0
    df = df.dropna()
    df = df[(df["volume"] > 0) & (df["close"] > 0) & (df["amount"] > 0)]
    if df.empty:
        return 1.0
    ratio = (df["amount"] * 10000.0 / (df["volume"] * df["close"])).tail(500)
    val = float(ratio.median())
    if not (0.1 < val < 1e6):
        return 1.0
    # 乘数都是整数（10 / 5 / 300 / 10000），反推值在 0.1% 内浮动，四舍五入到整数
    val = float(round(val))
    # 🔴 再吸附一次到「真实存在的整乘数」：成交额在 CSV 里只保留 2 位小数（万元），
    # 黄金这种「一手 55 万元」的品种，0.01 万的量化误差就是 ±0.09%，中位数实测
    # 999.4905 ⇒ `round()` 得 **999**，而真实乘数是 1000。
    # 本地有品种信息覆盖表（`symbols_info`）时看不出来，CI 没有覆盖表就直接踩到
    # —— v4.0.13 三个平台全挂在这一条（`AU_SHFE 的合约乘数拿到 999.0`）。
    # 期货乘数只会落在下面这些整数上，0.6% 内就近吸附。
    for nice in _MULT_NICE:
        tol = max(0.5, 0.006 * nice)
        if abs(val - nice) <= tol:
            val = float(nice)
            break
    _mult_cache[key] = val
    return val


def margin_rate(symbol: str) -> float:
    """默认保证金率。杠杆 = 1 / 保证金率。"""
    s = (symbol or "").upper()
    if s in _BOND:
        return 0.03            # 国债：约 33 倍
    if s in _INDEX:
        return 0.12            # 股指：约 8 倍
    return 0.10                # 商品：约 10 倍


def per_lot_margin(symbol: str, exchange: str, price: float, mult: float = 0.0) -> float:
    """每手保证金 = 价格 × 乘数 × 保证金率。"""
    m = float(mult or 0) or multiplier(symbol, exchange)
    if price <= 0 or m <= 0:
        return 0.0
    return float(price) * m * margin_rate(symbol)


def clear_cache() -> None:
    _mult_cache.clear()
    _ex_cache.clear()
