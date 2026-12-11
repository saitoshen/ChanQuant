# 架构改动存档：state 统一 与 frame_build 装配器

> **状态：已回退（2026-12-11 10:15），代码恢复到 `0c4bf5b`（12-09 21:12）。**
> 本文档保存设计思路与踩过的坑，供将来**分步**重做时参考。
>
> 完整快照：`D:\ChanQuant-Dev-backup-20261211-1005`

---

## 一、为什么要做这两件事

### 1.1 state 统一

**老版的问题**：状态散落在 `PortfolioRunner` 的多个属性上

```
self._qfq_base      # 行情基底
self._fac_cache     # 因子缓存
self._bt_book       # 回测记录
st.rule_sig / rule_ts / rule_since   # 规则状态（散在 SlotState 上）
```

**后果**：
- 引擎、界面、对账各读一部分，容易分叉
- 四类策略（rule / factor / cross / ml）各有一套状态机制
- 重启重建、参数变更时不知道哪些该作废

**设计主张**（2026-12-10 定调）：
> **状态变量是系统级别的，不是策略级别的。**

### 1.2 frame_build 装配器

**老版的问题**：「同一份行情」有三条取数路径

| 路径 | 谁在用 | 特点 |
|---|---|---|
| `DataStore.get()` | 研究页 | 自己一套缓存（`CACHE_MAX=6`）+ 自己挂衍生列 |
| `_with_aux()` | 实盘 | 不分周期一律 `attach_intraday()` |
| `build_frame()` | （新引入） | 统一装配器 |

**后果**：同一个策略在「查看回测」和「实盘」拿到两份口径不同的帧 —— 这就是「三个地方三个结果」的结构性来源。

**设计主张**：
> 衍生列 + 拼帧 + 三道可信度闸 + 切窗口，**全系统只有一份实现**。

---

## 二、state 统一的设计

### 2.1 六个键

`SlotState.state` / `GroupState.state` 是普通 dict，装六类：

| 键 | 内容 | 归属 |
|---|---|---|
| `"rule"` | 规则策略持仓 dict（`pos / entry_ts / entry_px / entry_atr / entry_day / entry_lots`） | 槽位 |
| `"factor"` | 因子增量缓存 `FactorCache` | 槽位 |
| `"cross"` | 截面 `CrossLive` | **父级 `GroupState`**（子腿读不到） |
| `"ml"` | `{"hit": (...), "miss": "原因"}` | 槽位 |
| `"runner"` | 规则状态机执行器（只放向量化数组） | 槽位 |
| `"fp"` | 规则参数指纹（变了就作废 `"rule"`） | 槽位 |

### 2.2 访问约定

```python
# 读：一律走这两个，不直接 .get()
self._state_of(st, "rule")        # 槽位
self._cross_of(pid)               # 截面（父级）

# 创建：只走 add / update
self._state_of(st, "runner", factory=lambda: Cls(**prm))
```

🔴 **`_cross_of` 不许懒建**：空机器会算出全 0 权重。

🔴 **`remove()` 必须清父级容器**，否则同 id 重建会捡到旧篮子。

### 2.3 增量推进（这才是收益所在）

```python
# 老路：每次都从窗口第一根重跑状态机
out = run_full(sub, None)          # sbbox_mini LC 5m: 6500 根，265ms

# 新路：advance 只推最后一根
runner.advance(sub, state)         # 2.4ms（实测 12,000 根尾窗 10.8ms）
```

**前提**：`state` 里必须有 `pos` / `epx` / `stop` / `held`，窗口只需算指标，
**与持仓长度无关**。

---

## 三、frame_build 的设计

### 3.1 职责

```python
Frame = build_frame(FrameReq(
    symbol, exchange, period,
    live=None,          # 实时段（None = 只用库）
    live_mode=True,     # 实盘模式（启用心跳/残帧闸）
    need_feed=True,     # 柜台源要用 MarketFeed 补数
    aux_cols=None,      # 要哪些衍生列（None = 全挂）
    curve_source="tq",
))
```

**七步**：
1. `_load_history` —— 读库 + 前复权 + 挂衍生列（带缓存）
2. `_base_segment` —— 柜台源补「库尾 → T」
3. `_crossed_switch` —— 换月点检查
4. `_missing_inside` —— 帧内缺 bar
5. `window_of` —— 切区间
6. `_fill_trading_day`
7. 三道闸不过 ⇒ 返回 `status != OK`

### 3.2 踩过的五个坑（**重做时必须避开**）

#### 🔴 坑 1：`tail` 进缓存键 → 命中率掉到 30%

```python
# 错
key = (sym, ex, period, src, need_aux, tail)
# AG_SHFE 5m 就有 tail=600 和 tail=1286 两个键，各读一次库（各 450ms）
# 48 个 (品种,周期) 被拆成 58 个键
```

**正确**：`tail` 不进键。裁不裁由调用方 `.iloc[-n:]`（零拷贝视图）。

#### 🔴 坑 2：`aux_cols` 的具体集合进键 → `RB` 被拆 6 份

```python
# 错
ac_key = tuple(sorted(ac))
key = (..., ac_key)
# RB_SHFE 1d_tq → 6 份，PB → 3 份，IM 5m → 3 份
```

**正确**：键里只放 `want_aux` 一个 bit（两档），**具体列在返回时投影**：

```python
want_aux = ac is None or len(ac) > 0
key = (sym, ex, period, src, want_aux)
...
_HIST[key] = (stamp, full_df)          # 缓存存挂满那份
return _project_aux(full_df, ac), False  # 返回投影后的
```

#### 🔴 坑 3：`_release_full` 在库补数后不再触发

```python
# 挂在 if not st.based 块里 ⇒ 只执行一次
# 库 mtime 一变 ⇒ 缓存失效 ⇒ 重读全量 ⇒ 但 based 已 True ⇒ 不再释放
# ⇒ 内存永久涨回全量
```

**正确做法**：不放 `_release_full`，靠**缓存键收敛**（坑 1/2 修好后，同品种最多 2 份）。

#### 🔴 坑 4：截面子腿拿不到父级配置

```python
# 错
aux_cols = self._aux_cols(st.cfg)   # st.cfg 是【子腿】
# 子腿 factor_keys 是空的 ⇒ 返回空集 ⇒ 一列不挂
# ⇒ roll_yield / pcr / iv_skew 整列 NaN ⇒ 截面排序全空 ⇒ 整篮不建仓
```

**正确**：

```python
def _aux_cfg_of(self, st):
    pid = self._child_of.get(st.cfg.sid)
    return self._parents[pid] if pid else st.cfg
```

#### 🔴 坑 5：`_target_is_current` 差一根误杀 → **发单延迟 40 分钟**

```python
# 错：拿 target_bar 和「行情末根」比
same = (target_bar == kl_last_bar)
# 1h 策略：target_bar = 23:00（最后一根已收盘），kl_last_bar = 00:00（正在走）
# → 永远不等 → OLDBAR 挡掉（累计 152,652 条）
```

**正确**：差一根也放行，用**周期长度**判（不用下标，跨夜盘才不错）：

```python
step = barctock.rt_sec(period) * 1e9
if (cur - tb_ns) == step:
    return True
```

---

## 四、重做顺序（**关键教训**）

### 4.1 为什么这次失败

```
12-10 01:33   frame_build + 因子增量       ← 大改 1
12-10 全天    state 统一渗透（21 处）       ← 大改 2
```

**两个大改绑在一起上线。出问题无法归因，只能靠猜，越猜越乱。**

### 4.2 正确顺序

**每次只做一件事，两次之间必须有「已知正确」的验证点。**

```
第 1 步：state 统一（不动 frame_build）
  判据：自检全绿 + 实盘信号逐位一致 + 回测净值逐位一致
  验证点：跑一整个交易日，理论仓与回测完全对上

第 2 步：frame_build 统一取数
  判据：同一策略在「查看回测」和「实盘」拿到同一份帧
  验证点：抽 5 条策略，比对两条路径的 sig / lots / theo

第 3 步：按需挂列（aux_cols）
  判据：只挂因子真正读的列；宏观/基本面因子不挂列
  验证点：每个因子算出的值与全挂时逐位一致

第 4 步：性能优化
  判据：缓存命中率 ≥ 95%，单帧 < 100ms
```

### 4.3 每一步的验收清单

| 检查项 | 判据 |
|---|---|
| 自检 | 全绿 |
| 信号 | 与回测逐位一致（同一 bar 同一 signal） |
| 手数 | 与回测逐位一致 |
| 理论仓 | 与回测末态一致 |
| 内存 | 不随运行时长上涨 |
| 缓存 | 同 (品种,周期) 最多 2 份 |

---

## 五、aux_cols 设计（这部分是有价值的，可单独移植）

### 5.1 因子 → 列的映射

```python
AUX_COLUMNS = {
    "roll_yield":     ("c1_close", "c2_close", "c1_dte", "c2_dte"),
    "iv_rv":          ("iv_near",),
    "iv_term":        ("iv_near", "iv_next", "dte_near", "dte_next"),
    "pcr":            ("pcr",),
    "roll_yield_o6":  ("o6_1_close", "o6_2_close", "o6_1_dte", "o6_2_dte"),
    ...
}
```

### 5.2 三类区别对待

| 因子类别 | 待遇 |
|---|---|
| 展期 / 期权（登记在 `AUX_COLUMNS`） | 只挂它要的 1~6 列 |
| **宏观**（`macro_*`） | **一列都不挂**（自己从 `edb.duckdb` 取） |
| **基本面**（`war_*` / `spot_basis`） | **一列都不挂**（自己从 warehouse 取） |
| 纯 OHLCV（`mom_20`） | 不贡献列 |

### 5.3 实测收益

```
AU 5m 全量 264,475 行
  裸 11 列  →  24.2 MB
  47 列    →  96.9 MB     ← 全挂是 4 倍

按需后：大部分策略 11~16 列
```

---

## 六、其他有价值的改动（不在回退范围，已保留）

| 项 | 位置 | 状态 |
|---|---|---|
| 宏观因子（EDB） | `factors_macro.py` / `macro.py` | ✅ 保留 |
| 美债 10Y | `macro_treasury.py` | ✅ 保留 |
| 海外指数数据 | `data_futures_aux/*.csv` | ✅ 保留 |
| K 线光标框因子明细 | `result_view.py` `_k_factor_lines()` | ✅ 保留 |
| 透明框位置避开最新 K 线 | `result_view.py` `_place_tip()` | ✅ 保留 |
| 因子名缩短（保留周期） | `result_view.py` `_short_factor()` | ✅ 保留 |
| **研究页主线程闸门** | `app.py` `_fetch_tail` | ✅ 保留（手工移植） |

**主线程闸门**（唯一要在回退基础上加的）：

```python
if threading.current_thread() is threading.main_thread():
    self.last_error = "库尾补数已跳过（GUI 主线程不做阻塞式取数）"
    return None
```

---

## 七、教训

1. **两个大改不能一起上线** —— 坏了无法归因
2. **性能优化必须以「信号逐位一致」为前置**
3. **缓存键里只能放「稳定的、有限的」维度**，不能放「随策略变化的」
4. **公开接口（如 `loader(market, key, period)`）不能随便加形参** —— 自检桩会红
5. **改了因子口径 = 改策略行为** —— 没前视问题就不许动
6. **一次只动一处，改完立刻验证**
