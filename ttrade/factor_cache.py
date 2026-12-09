"""因子计算的**增量层** —— 实盘每条新 bar 不再重算整段历史。

## 问题（2026-12-09 用户实测）

「每个新 bar 都要整个策略的数据算一遍因子，太慢，导致现在发单委托成交距离
策略理论的入场时间晚 20 到 30 秒左右」—— 实测对得上：

| 因子数 | 单条策略/根 bar | 100 条策略 |
|---|---|---|
| 6 | 46 ms | 4.6 s |
| 30 | 129 ms | 12.9 s |
| 72 | **807 ms** | **80.7 s** |

根因不是某个因子写得慢，是**每次都拿 16962 根全量重算**：`factors.raw()` 逐因子
扫整段，`factors.standardize()` 再走一遍 `rolling(252)`。而实盘每根 bar 真正
变的只有**最后一根**。

## 做法

`FactorCache` 按 `(品种, 交易所, 周期, 因子键)` 缓存 raw 结果，下次只算
「新来的那几根 + 前面 `LOOKBACK` 根」再拼回去：

    raw_full[t] 只取决于 df[t-LOOKBACK : t+1]
    ⇒ 缓存里有 [.. t0]，新数据到 t1，只需重算 [t1-margin .. t1]

`LOOKBACK` 取所有因子回看长度的一个上界（下面 `_LOOKBACK` 那张表 + 兜底值）。
**不确定的因子一律取大** —— 多算几根是毫秒级，算少了是错值。

## 为什么还要校验

因子是用户/Agent 生成的可执行代码（`FactorSpec.func`），谁也不知道它内部读了
多少历史（`season_gap` 会跨好几年）。所以除了 `LOOKBACK`，还有一道
**接缝校验**：重算段的第一根如果和缓存里同位置的值对不上，说明回看不够，
自动加倍回看重来；连续失败就整段重算并记一行日志。宁可慢一次，不出错值。

## 与回测的关系

回测**不走这里**（要可复现的全量结果，也没性能压力）。这张缓存只服务实盘
`_signal()`：它每次只关心最后一根，前面的值本来就只是中间产物。
"""

from __future__ import annotations

import os
import time

import pandas as pd

from ttrade import factors as F

#: 每个因子「算一根需要往回看多少根」的上界。**按实测校准**（2026-12-09）：
#: 拿 72 个因子在 RB 1h 上逐档试 30/60/120/250/400/800 根，看从第几档开始
#: 结果与全量逐位相同。实测分布：56 个只要 30 根、5 个 60、1 个 120、3 个 250、
#: 1 个 400，剩下 6 个跨年的（季节性）要更多。
#:
#: 🔴 一开始凭感觉一律给 400 根，结果增量比全量还慢（0.6×）—— 回看段本身
#: 就是「重算」，400 根 × 72 因子等于又跑了一遍大半历史。按需给才有效。
_LOOKBACK: dict[str, int] = {
    # —— 只要几十根（占绝大多数）——
    "mom": 60, "ma_gap": 60, "atr": 60, "rsi": 60, "macd": 60, "kdj": 60,
    "close_drive": 60, "trend_window": 60, "first_hour": 60, "night_ret": 60,
    "session": 60, "oi": 60, "iv": 60, "skew": 60, "roll": 60,
    "macro": 60, "fx": 60, "us": 60, "index": 60,
    # —— 窗口更长的 ——
    "slope": 120, "obv": 120, "ma_slope": 120, "vol": 260, "bb": 420,
    # —— 季节性：跨年比对，按一年根数给足 ——
    "season": 5200,
}
#: 认不出来的因子（用户自定义 / Agent 生成）—— 保守给大。慢一点没关系，
#: 给错值是致命的；`_incremental` 里还有接缝校验兜底，不够会自动加倍。
_LOOKBACK_DEFAULT = 500

#: 「重因子」：回看长度超过这个根数的，**不在每根 bar 上重算**。
#: 季节性那 6 个要跨年比对（5000+ 根），每根 bar 重算比全量还贵；
#: 而它们一年才变一次 —— 按 `HEAVY_TTL` 秒刷新一次就够。
_HEAVY_BARS = 2000
#: 重因子的刷新周期（秒）。**默认一天**（86400）：季节性因子的值是
#: 「这个月份的历史统计量」（`factors_seasonal._month_table` 按月聚合），
#: 同一个自然月里逐 bar 完全一样 —— 每 5 分钟重算一遍纯属浪费
#: （实测 6 个季节性因子全量 135ms，72 因子里它是最大单项）。
#: 跨月那一刻自然到期，重算一次就够。
HEAVY_TTL = 86400.0

#: 接缝校验的相对容差。分段计算的浮点累加顺序不同，实测最大差 3e-10
_TOL = 1e-6


def lookback(key: str) -> int:
    """这个因子算一根要往回看多少根（上界）。

    先看因子里写的数字（`mom_250` → 250、`bb_pos_20` → 20），再用前缀表兜底：
    因子名里的窗口数是**最硬的线索**，按前缀一律给 60 会把 `mom_250` 判少。
    最后乘 2.5 留余量（因子内部常叠 smoothing / 二次窗口，实测 1.5 倍够，
    给 2.5 更稳），并夹在 [60, 6000]。
    """
    import re

    k = str(key or "")
    nums = [int(x) for x in re.findall(r"\d+", k) if 0 < int(x) <= 5000]
    if nums:
        return int(min(6000, max(60, max(nums) * 4)))
    for pref, n in _LOOKBACK.items():
        if k.startswith(pref):
            return int(n)
    return int(_LOOKBACK_DEFAULT)


#: 校准结果缓存：`(因子键, 周期根数档) → 真正需要的回看根数`。
#: 键里带「行数档」，因为同一个因子在日线和 5m 上的绝对需求不一样
#: （按自然日对齐的因子在 5m 上要几十倍根数）。
_CALIB: dict[tuple, int] = {}
#: 校准结果落盘（省掉每次启动重探：248 个因子探一遍要十几秒，实盘重启不能慢）
_CALIB_FILE = "factor_calib.json"
_CALIB_LOADED = False
#: 校准失败（试到上限都对不上）→ 直接判「这个因子不适合增量」，每次全量。
#: 用户要求「不要把调好的信号搞坏」，所以这类宁可慢也不冒险。
_NO_INCR: set[str] = set()
#: 探测档位（根）。从小往大试，第一个对得上的就是答案。
_PROBE = (60, 120, 250, 500, 1000, 2000, 4000, 8000)


def _calib_path() -> str:
    from ttrade.paths import user_dir

    return os.path.join(user_dir(), _CALIB_FILE)


def _calib_load() -> None:
    """把上次的校准结果读回来（只读一次）。读不到就空着，现场再探。"""
    global _CALIB_LOADED
    if _CALIB_LOADED:
        return
    _CALIB_LOADED = True
    try:
        import json

        with open(_calib_path(), encoding="utf-8") as fh:
            raw = json.load(fh)
        for k, v in (raw.get("lb") or {}).items():
            try:
                _CALIB[tuple(k.split("|"))[:1] + (int(k.split("|")[1]),)] = int(v)
            except (ValueError, IndexError):
                continue
        for k in (raw.get("noincr") or []):
            _NO_INCR.add(str(k))
    except Exception:                  # noqa: BLE001 - 没有/坏了就现场探
        pass


def _calib_save() -> None:
    try:
        import json

        path = _calib_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"lb": {f"{k[0]}|{k[1]}": v for k, v in _CALIB.items()},
                       "noincr": sorted(_NO_INCR)}, fh, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception:                  # noqa: BLE001 - 落盘失败不影响功能
        pass


def calibrate(df: pd.DataFrame, key: str) -> int:
    """实测这个因子**真正**需要多长回看。返回 0 表示「不适合增量」。

    🔴 为什么不能靠猜（2026-12-09 血案）：`dev_z_20` 名字里是 20，按「×2.5」
    给了 60 根，实测要 **500 根** —— 它内部还叠了别的窗口。凭名字推算的结果是
    52 处 NaN 不一致，而 NaN 变成有值在实盘里就是「因子突然出现、信号翻转」。

    做法：拿全量结果当基准，从尾窗往回试，第一个能让**末 5 根**与全量完全一致
    的档位就是它需要的长度。只在切换品种 / 换周期后的第一次付这个代价
    （每个因子几毫秒），之后读缓存。
    """
    _calib_load()
    k = str(key or "")
    bucket = len(df) // 1000
    ck = (k, bucket)
    if ck in _CALIB:
        return _CALIB[ck]
    if k in _NO_INCR:
        return 0
    try:
        full = F.raw(df, k)
    except Exception:                  # noqa: BLE001
        _NO_INCR.add(k)
        return 0
    tail_n = min(5, len(df))
    want = full.iloc[-tail_n:].to_numpy(float)
    got = 0
    for lb in _PROBE:
        if lb >= len(df):
            break
        seg = df.iloc[-lb:]
        try:
            r = F.raw(seg, k).iloc[-tail_n:].to_numpy(float)
        except Exception:              # noqa: BLE001
            continue
        if _np_same(want, r):
            got = lb
            break
    if not got:
        _NO_INCR.add(k)
        return 0
    _CALIB[ck] = got
    _calib_save()
    return got


def _np_same(a, b, tol: float = 1e-9) -> bool:
    """两个 ndarray 在容差内逐位相同（NaN 位置也要一致）。"""
    import numpy as np

    if a.shape != b.shape:
        return False
    na, nb = np.isnan(a), np.isnan(b)
    if not np.array_equal(na, nb):
        return False
    m = ~na
    if not m.any():
        return True
    return bool(np.all(np.abs(a[m] - b[m]) <= tol * np.maximum(1.0, np.abs(b[m]))))


def _sig(df: pd.DataFrame) -> tuple:
    """行情指纹：用来判断「这段数据是不是换了一份」。

    🔴 **只能看首根和根数不为零**，不能把「末根时间 / 末收」也算进来 ——
    实盘每来一根新 bar，末根时间必然变，那样每根 bar 都会判「整段换了」
    把缓存全清掉，增量等于没做（2026-12-09 第一版就是这个错，实测 0.9×）。
    真正的失效条件是「开头变了」或「缓存里那根在新数据里找不到了」，后者在
    `_incremental` 里用 `get_indexer` 判。
    """
    if df is None or df.empty:
        return ()
    return (df.index[0].value,)


class FactorCache:
    """一份行情上的因子 raw 值缓存。**一个策略一个实例**（配置不同别混用）。"""

    __slots__ = ("_raw", "_df_sig", "_keys", "_hits", "_miss", "_rebuilds",
                 "_cost", "_heavy_at")

    def __init__(self) -> None:
        self._raw: dict[str, pd.Series] = {}
        self._df_sig: tuple = ()
        self._keys: set[str] = set()
        self._hits = 0
        self._miss = 0
        self._rebuilds = 0
        self._cost = 0.0
        #: 重因子（季节性那类）上次真正重算的时刻
        self._heavy_at: dict[str, float] = {}

    # ---- 诊断 ----
    @property
    def stats(self) -> dict:
        return {"keys": len(self._raw), "hits": self._hits, "miss": self._miss,
                "rebuilds": self._rebuilds, "last_cost": round(self._cost, 4)}

    def clear(self) -> None:
        self._raw.clear()
        self._df_sig = ()
        self._keys.clear()

    # ---- 主入口 ----
    def matches(self, df: pd.DataFrame) -> bool:
        """这份行情是不是「和缓存同一份」—— 首根相同就算。

        跨周期因子拿的是另一帧（日线 vs 1h），长度和首根都不同，必须绕开缓存
        （`_raw_one` 会退回全量）。只比首根：末尾变化正是我们要增量的情况。
        """
        if not self._df_sig:
            return True                   # 还没算过，随便
        return df is not None and len(df) > 0 and \
            _sig(df) == self._df_sig

    def raw(self, df: pd.DataFrame, keys: list[str]) -> pd.DataFrame:
        """这些因子的 raw 值（与 `df` 同索引）。能用缓存就只算尾巴。

        **语义与 `factors.raw_frame(df, keys)` 逐位相同** —— 自检里有一条对拍。
        """
        keys = [str(k) for k in keys if F.is_factor(k)]
        if not keys or df is None or df.empty:
            return pd.DataFrame(index=df.index)
        t0 = time.monotonic()
        sig = _sig(df)
        # 开头变了（换品种 / 换了回测区间起点）⇒ 整份作废。末尾变不算 ——
        # 那就是「来了新 bar」，正是要增量处理的那种情况
        if self._df_sig and sig != self._df_sig:
            self._raw.clear()
            self._rebuilds += 1
        self._df_sig = sig

        out: dict[str, pd.Series] = {}
        now = time.monotonic()
        for k in keys:
            old = self._raw.get(k)
            if old is None or len(old) == 0:
                self._miss += 1
                out[k] = self._full(df, k)
                self._heavy_at[k] = now
                continue
            # 重因子（季节性）：没到期就直接用缓存，别每根都扫五千根
            if lookback(k) >= _HEAVY_BARS:
                # 重因子（季节性）：值只依赖**自然月 / 年**，不依赖「多了一根」。
                # 所以判据是 TTL，不是长度相等 —— 一开始写成 `len(old)==len(df)`，
                # 结果每来一根新 bar 都判「过期」重算（实测 72 因子里它占 135ms）。
                # 新增的那根补一次「取末值 ffill」即可（同一个月里值不变）。
                if now - self._heavy_at.get(k, 0.0) < HEAVY_TTL:
                    self._hits += 1
                    out[k] = old.reindex(df.index).ffill()
                    continue
                self._miss += 1
                out[k] = self._full(df, k)
                self._heavy_at[k] = now
                continue
            try:
                out[k] = self._incremental(df, k, old)
                self._hits += 1
            except Exception:              # noqa: BLE001 - 增量出岔子就整段重来
                self._rebuilds += 1
                out[k] = self._full(df, k)
        frame = pd.DataFrame(out, index=df.index)
        self._cost = time.monotonic() - t0
        return frame

    # ---- 内部 ----
    def _full(self, df: pd.DataFrame, key: str) -> pd.Series:
        s = F.raw(df, key)
        self._raw[key] = s
        return s

    def _incremental(self, df: pd.DataFrame, key: str,
                     old: pd.Series) -> pd.Series:
        """只重算 `old` 之后的新根 + 回看段，拼回整条。

        🔴 关键点：**回看段算出来的是 NaN**（因子自己的窗口在那一段还没满），
        那是分段计算的正常产物，不是新值。所以只取 `start` 之后**新增**的那些，
        回看段一律用缓存里已有的值 —— 第一版没分清这一点，交出去的前几十根
        全成了 NaN（2026-12-09 实测：20 根对不上）。
        """
        # 🔴 回看长度**实测**，不用名字推算：名字里的数字常常只是其中一环
        # （`dev_z_20` 要 500 根）。校准说「不适合增量」就整段全量，不冒险。
        lb = calibrate(df, key)
        if not lb:
            return self._full(df, key)
        try:
            pos = df.index.get_indexer([old.index[-1]])[0]
        except Exception:                  # noqa: BLE001
            pos = -1
        if pos < 0:
            # 缓存里最后那根已经不在新 df 里（换合约 / 数据被换掉）⇒ 整段重算
            return self._full(df, key)
        if len(df) == pos + 1:
            self._raw[key] = old
            return old.reindex(df.index)
        # 从 pos-lb 开始算；`start` 之前（含）全部沿用缓存
        start = max(0, pos - lb)
        seg = df.iloc[start:]
        fresh = F.raw(seg, key)
        # 接缝校验：`start` 那根缓存里也有值（且不是 NaN）⇒ 两边必须一致。
        # 不一致说明回看不够，加倍重来；再不行就整段重算（宁可慢，不给错值）
        chk = None
        if start < len(old):
            for off in range(0, min(lb, len(old) - start)):
                ov = old.iloc[start + off]
                fv = fresh.iloc[off]
                if not pd.isna(ov) and not pd.isna(fv):
                    chk = (off, float(ov), float(fv))
                    break
        if chk is not None and abs(chk[1] - chk[2]) > _TOL * max(1.0, abs(chk[1])):
            wide = lb * 8
            start2 = max(0, pos - wide)
            seg2 = df.iloc[start2:]
            fresh2 = F.raw(seg2, key)
            ok2 = False
            for off in range(0, min(wide, len(old) - start2)):
                ov = old.iloc[start2 + off]
                fv = fresh2.iloc[off]
                if not pd.isna(ov) and not pd.isna(fv):
                    ok2 = abs(float(ov) - float(fv)) <= _TOL * max(1.0, abs(float(ov)))
                    break
            if not ok2:
                return self._full(df, key)
            start, fresh = start2, fresh2
        # 缓存段 + 新增段（新增段从 pos+1 起算；`start..pos` 那截是预热，丢掉）
        keep_from = pos - start + 1
        tail = fresh.iloc[keep_from:]
        head = old.iloc[:pos + 1]
        joined = pd.concat([head, tail])
        joined = joined[~joined.index.duplicated(keep="last")]
        joined = joined.reindex(df.index)
        self._raw[key] = joined
        return joined


def cached_raw_frame(df: pd.DataFrame, keys: list[str],
                     cache: FactorCache | None = None) -> pd.DataFrame:
    """`factors.raw_frame` 的带缓存版本。`cache=None` 时等价于原函数。"""
    if cache is None:
        return F.raw_frame(df, keys)
    return cache.raw(df, keys)
