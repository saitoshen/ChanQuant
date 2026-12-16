"""天勤 EDB 基本面指标（DuckDB）。

EDB（`edb.shinnytech.com`）是基本面指标库 —— 现货价、仓单、库存、交割量、
加工利润。指标只有数字 ID，中文名和分类只存在于网页上，所以指标清单是**随包
的一份 JSON**（`ttrade/edb_indicators.json`，243 个 ID），不在运行时抓网页。

**为什么单独一个库**：EDB 和 K 线没有任何共用的键，塞进 `tq.duckdb` 只会让那个
11GB 的库再大一块，而它要随包分发、整库下载，用户可能只想下行情。

表分成「指标定义」和「数值」两张：

    edb_meta    edb_id 主键 + 中文名 / 品种 / 分类 / 单位 / 频率
    edb_series  (edb_id, dt) 主键 + value

分开的理由：数值每天变，指标定义一年变不了两次。分表之后刷新定义不用重写
几百万行数值，按品种取数也只需要 join 一次 meta。

**频率不是统一的**：现货价是日频，仓单和库存多为周频，交割量按月。`edb_series`
里只存「有值的日子」，不做自然日补齐 —— 补齐该在读取层按需做（前向填充到
交易日），存进来会凭空多出几十万行 NaN。

**踩过的坑**（来自 future_quant 那套 MySQL 版本）：

- `query_edb_data` 返回的 index 是**字符串**（`'2026-09-04'`），不是 Timestamp。
  直接和 `datetime.date` 比永远不相等，增量过滤会 100% 失效 —— 这里统一在
  入口 `pd.to_datetime` 一次。
- 内部有 30 秒超时，长区间 × 100 个 ID 会偶发 `TqTimeoutError`。所以按 100 个
  一批，失败退避重试，不让一个批次打断整轮。
- `variety` 大小写不统一（`SC` 和 `sc` 并存）。这里统一 `lower()`，原始拼写留在
  `edb_meta.variety_raw` 里备查。
"""

from __future__ import annotations

import json
import os
import time
from contextlib import contextmanager
from datetime import date, timedelta

import pandas as pd

from .paths import data_dir

SCHEMA_VERSION = "1"

DB_NAME = "edb.duckdb"

# 天勤对单个品种的指标回溯深度不一致，2010 是「能取到就取到」的起点。
# 更早的日子接口会给空，不会报错。
DEFAULT_START = date(2010, 1, 1)

# 单次 `query_edb_data` 的 ID 上限。超过会直接报参数错误，不是慢一点的问题。
MAX_IDS = 100

# 增量重算的回看天数。周频指标（仓单）在两次运行之间可能有修订，
# 往前多查几天覆盖住，代价可以忽略（整批查询本来就只有一两秒）
OVERLAP_DAYS = 30

CATEGORY_LABEL = {
    "spot_price": "现货价",
    "warehouse": "仓单数量",
    "inventory": "期货库存",
    "delivery": "交割量",
    "profit": "加工利润",
    # 2026-12-14 用户：钢联（我的钢铁网）的有色库存单独成一类，**不和原来的
    # 「期货库存」混在一起** —— 后者是交易所口径（含未注册仓单），钢联是
    # 社会/厂内库存口径，两套放一个类别里，`_fund()` 挑序列时会串台。
    "inv_ml": "库存（钢联）",
    "inv_ml_sub": "库存（钢联·分项）",
    # 没有数据接口、只能靠文件/手工维护的序列（LPR 这种），给一个专门的类别
    "manual": "手工录入",
}

DDL = [
    """
    CREATE TABLE IF NOT EXISTS edb_meta (
        edb_id      INTEGER PRIMARY KEY,
        name        VARCHAR,
        variety     VARCHAR,
        variety_raw VARCHAR,
        category    VARCHAR,
        unit        VARCHAR,
        freq        VARCHAR
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS edb_series (
        edb_id  INTEGER NOT NULL,
        dt      DATE    NOT NULL,
        value   DOUBLE,
        PRIMARY KEY (edb_id, dt)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS edb_meta_kv (
        k VARCHAR PRIMARY KEY,
        v VARCHAR
    )
    """,
]


# ------------------------------------------------------------------ 路径


def db_path() -> str:
    """EDB 库路径。`TRENDDESK_EDB_DB` 可以指到别处（测试用临时库）。"""
    env = os.environ.get("TRENDDESK_EDB_DB")
    if env:
        return env
    return os.path.join(
        os.path.dirname(data_dir("cn").rstrip("/\\")), "data_tq", DB_NAME
    )


def exists() -> bool:
    return os.path.isfile(db_path())


@contextmanager
def connect(read_only: bool = False):
    """打开 EDB 库。

    🔴 DuckDB 同一进程**不允许同一文件的 read_only / read_write 混开**：一边
    持有写连接（EDB 更新整批下载），另一边因子线程开只读连接（`edb.meta()` /
    `edb.load()`），其中一边就会抛
    `ConnectionException: can't open a connection to same database file with
    a different configuration than existing connections`。

    实测 rw + rw 可以并存，rw + ro 必炸。所以这里统一以 read_write 打开；
    `read_only=True` 只保留「库不存在就报错、不建库」的语义，不再真的换配置。
    短暂撞上别的进程占用时也重试，和原来一样。
    """
    import duckdb

    p = db_path()
    if read_only and not os.path.isfile(p):
        raise FileNotFoundError(p)
    os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
    last = None
    for attempt in range(3):
        try:
            con = duckdb.connect(p, read_only=False)
            break
        except Exception as exc:  # noqa: BLE001
            last = exc
            if attempt < 2:
                time.sleep(0.4)
            else:
                raise
    else:  # pragma: no cover
        raise last
    try:
        if not read_only:
            for ddl in DDL:
                con.execute(ddl)
            con.execute(
                "INSERT OR REPLACE INTO edb_meta_kv VALUES ('schema_version', ?)",
                [SCHEMA_VERSION],
            )
        yield con
    finally:
        con.close()


# ------------------------------------------------------------------ 指标清单


def indicators_path() -> str:
    """随包的指标清单路径。

    打包后 `__file__` 落在 PYZ 里，指向一个不存在的 `.pyc` 路径 —— 所以先看
    `__file__` 旁边，找不到再退回 `bundle_root()/ttrade/`。两个都找不到就直接
    报错：静默返回空清单会让「更新基本面」变成一次什么都不做的空跑。
    """
    here = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "edb_indicators.json")
    if os.path.isfile(here):
        return here
    from .paths import bundle_root

    alt = os.path.join(bundle_root(), "ttrade", "edb_indicators.json")
    if os.path.isfile(alt):
        return alt
    return here          # 交给调用方抛 FileNotFoundError，带上真实路径


def load_indicators(path: str | None = None) -> dict[int, dict]:
    """读随包的指标清单，返回 `{edb_id: meta}`。

    清单的键是 `品种_ID`（如 `OI_6980`），品种从键里取，取不到才退回 meta 里
    的 `variety` 字段 —— 老版本清单有几条没写这个字段。
    """
    p = path or indicators_path()
    with open(p, "r", encoding="utf-8") as fh:
        cfg = json.load(fh)

    out: dict[int, dict] = {}
    for cat, items in cfg.items():
        if not isinstance(items, dict):
            continue
        for key, meta in items.items():
            try:
                eid = int(meta.get("id"))
            except (TypeError, ValueError):
                continue
            raw = str(meta.get("variety") or "")
            if not raw and "_" in str(key):
                raw = str(key).split("_")[0]
            out[eid] = {
                "name": str(meta.get("name") or ""),
                "variety": raw.lower(),
                "variety_raw": raw,
                "category": cat,
                "unit": str(meta.get("unit") or ""),
                "freq": str(meta.get("freq") or ""),
            }
    return out


def _insert_df(con, table: str, df: pd.DataFrame) -> None:
    """把 DataFrame 整块灌进表里，冲突就覆盖。

    **不能用 `executemany`**：DuckDB 那个是逐行执行预处理语句，5 万行要跑几分钟
    （实测 52,874 行 100 秒还没完）。`register` 之后走的是列存批量写入，同样
    的数据不到一秒。这是 DuckDB 和 sqlite 最不一样的地方。
    """
    if df is None or len(df) == 0:
        return
    con.register("_edb_batch", df)
    try:
        cols = ", ".join(df.columns)
        con.execute(f"INSERT OR REPLACE INTO {table} SELECT {cols} FROM _edb_batch")
    finally:
        con.unregister("_edb_batch")


def upsert_meta(con, indicators: dict[int, dict]) -> int:
    if not indicators:
        return 0
    df = pd.DataFrame(
        [(int(eid), m["name"], m["variety"], m["variety_raw"],
          m["category"], m["unit"], m["freq"]) for eid, m in indicators.items()],
        columns=COLS_META,
    )
    _insert_df(con, "edb_meta", df)
    return len(df)


# ------------------------------------------------------------------ 手工 / 文件导入


def _next_id(con) -> int:
    # 🔴 必须用完就把 cursor 关掉：DuckDB 的连接上只要还有没读完的结果集，
    # 后面 `register()` 就会抛 `ResourceInUseException: unfinished result`。
    # 2026-12-14 导入钢联库存时就是这么炸的（第一次跑）。
    cur = con.cursor()
    try:
        rows = cur.execute(
            "SELECT coalesce(max(edb_id), 0) FROM edb_meta").fetchall()
    finally:
        cur.close()
    return int((rows[0][0] if rows else 0) or 0) + 1


def find_series(name: str, category: str = "", variety: str = "") -> int | None:
    """按「名字（+ 类别/品种）」找已有的 edb_id；没有返回 None。

    手工录入靠它做「同名就续写」：同一个名字录第二次是**追加/覆盖某一天**，
    不是再建一条新序列 —— 否则录十次就有十条同名序列，因子里挑哪条全看运气。
    """
    if not exists():
        return None
    sql = "SELECT edb_id FROM edb_meta WHERE name = ?"
    args: list = [str(name)]
    if category:
        sql += " AND category = ?"
        args.append(str(category))
    if variety:
        sql += " AND lower(variety) = ?"
        args.append(str(variety).lower())
    sql += " ORDER BY edb_id LIMIT 1"
    try:
        with connect(read_only=True) as con:
            row = con.execute(sql, args).fetchone()
    except Exception:                        # noqa: BLE001
        return None
    return int(row[0]) if row else None


def add_series(name: str, values, *, variety: str = "", category: str = "manual",
               unit: str = "", freq: str = "", edb_id: int | None = None) -> int:
    """写入一条序列：**手工录入和文件导入共用**这一条路。

    `values` 可以是 `Series`（index 是日期）或 `{日期: 值}` 的 dict；同一天给了
    两次就取后一个。返回 `edb_id`。

    为什么单独一个函数而不是让调用方直接 `_insert_df`：
      · 新建序列要分配 `edb_id`、同时写 `edb_meta` 和 `edb_series`，两步必须在
        同一个连接里，否则中途失败会留下一条「有 meta 没数据」的空序列；
      · 写完要把 `factors_ext` 的缓存清掉，不然界面上因子还是补数据之前那一段
        （`_edb_cache` 是进程级的，见它的注释）。
    """
    s = pd.Series(values, dtype="float64") if not isinstance(values, pd.Series) \
        else values.copy()
    if not isinstance(s.index, pd.DatetimeIndex):
        s.index = pd.to_datetime(s.index)
    s = pd.to_numeric(s, errors="coerce").dropna()
    if s.empty:
        raise ValueError("没有可写入的数值")
    # 同一天多条：后面那条覆盖前面（手工录入是「改今天这个数」，不是追加两行）
    s = s[~s.index.duplicated(keep="last")].sort_index()

    cat = str(category or "manual")
    if edb_id is None:
        edb_id = find_series(name, cat, variety)
    with connect() as con:
        if edb_id is None:
            edb_id = _next_id(con)
        upsert_meta(con, {int(edb_id): {
            "name": str(name) or f"手工序列 {edb_id}",
            "variety": str(variety or ""),
            "variety_raw": str(variety or ""),
            "category": cat,
            "unit": str(unit or ""),
            "freq": str(freq or ""),
        }})
        df = pd.DataFrame({
            "edb_id": int(edb_id),
            "dt": [x.date() if hasattr(x, "date") else x for x in s.index],
            "value": s.to_numpy(dtype=float),
        })
        _insert_df(con, "edb_series", df)
        con.execute(
            "INSERT OR REPLACE INTO edb_meta_kv VALUES ('last_update', ?)",
            [pd.Timestamp.now().strftime("%Y-%m-%d %H:%M:%S")],
        )
    try:
        from ttrade import factors_ext

        factors_ext.clear_cache()
    except Exception:                        # noqa: BLE001 - 缓存清不掉不影响入库
        pass
    return int(edb_id)


# ------------------------------------------------------------------ 取数


def _to_date(x) -> date | None:
    """天勤返回的日期是字符串，也可能是 Timestamp —— 统一成 `date`。"""
    if x is None:
        return None
    if isinstance(x, pd.Timestamp):
        return x.date()
    if isinstance(x, date):
        return x
    s = str(x).strip().replace("/", "-")
    if len(s) < 10:
        return None
    try:
        return date.fromisoformat(s[:10])
    except ValueError:
        return None


def fetch(api, ids: list[int], start: date, end: date,
          retries: int = 3, base_delay: float = 4.0) -> pd.DataFrame:
    """带退避重试的 `query_edb_data`。

    内部有 30 秒超时，全区间 × 100 个 ID 偶发会撞上。这里退避 4s / 8s 重试，
    仍失败就把异常抛给调用方 —— 由上层决定「跳过这一批继续」还是整轮失败。
    """
    last: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            return api.query_edb_data(ids=list(ids), start_dt=start, end_dt=end)
        except Exception as exc:  # noqa: BLE001
            last = exc
            if attempt < retries:
                time.sleep(base_delay * attempt)
    raise RuntimeError(f"EDB 查询失败（已重试 {retries} 次）：{last}")


def _long(df: pd.DataFrame, indicators: dict[int, dict]) -> pd.DataFrame:
    """宽表（index=日期字符串，columns=ID）→ `[edb_id, dt, value]` 长表。"""
    empty = pd.DataFrame(columns=["edb_id", "dt", "value"])
    if df is None or len(df) == 0:
        return empty

    # 天勤给的 index 是**字符串**。`pd.isna` 对 Index 返回的是 ndarray，
    # 所以下面一律用布尔数组而不是 pandas 的布尔 Series —— 两者的 `.to_numpy`
    # 行为不一样，混着写会得到「ndarray 没有 to_numpy」这种莫名其妙的错。
    idx = pd.to_datetime(pd.Index(df.index), errors="coerce")
    mask = ~pd.isna(idx).astype(bool)
    if not mask.any():
        return empty
    body = df.copy()
    body.index = idx
    body = body[mask]

    out: list[pd.DataFrame] = []
    for col in body.columns:
        try:
            eid = int(col)
        except (TypeError, ValueError):
            continue
        if eid not in indicators:
            continue          # 接口会顺手返回几个没要的 ID，别写进来
        s = pd.to_numeric(body[col], errors="coerce")
        s = s[~pd.isna(s)]
        if s.empty:
            continue
        out.append(pd.DataFrame({
            "edb_id": eid,
            "dt": [d.date() for d in s.index],
            "value": s.to_numpy(dtype=float),
        }))
    if not out:
        return empty
    return pd.concat(out, ignore_index=True)


def _last_dates(con) -> dict[int, date]:
    rows = con.execute("SELECT edb_id, max(dt) FROM edb_series GROUP BY 1").fetchall()
    out: dict[int, date] = {}
    for eid, dt in rows:
        d = _to_date(dt)
        if d is not None:
            out[eid] = d
    return out


# `query_edb_data` 取的是「**非价量**数据」（宏观 / 仓单 / 库存 / 利润…），
# 天勤按账户功能位收费。免费账户每一次请求都被同一句话挡回来。
# 这里按**服务端返回的字面量**匹配，不查功能位名 —— 功能位叫什么天勤没写文档，
# 而这句话是它原样返回的，反而稳。
_DENIED_MARKERS = (
    "不支持下载非价量数据",
    "非价量数据",
)


def _is_denied(exc: BaseException) -> bool:
    """这个异常是「没权限」，还是「这一批数据有问题」？

    区别很重要：没权限的话剩下每一批都会一样地失败，继续跑只是刷屏 + 白等退避。
    """
    text = str(exc)
    return any(m in text for m in _DENIED_MARKERS)


def _denied_reason(exc: BaseException) -> str:
    return ("免费账户没有「非价量数据」下载权限 —— EDB 基本面是付费功能"
            "（升级：tqsdk-buy），不影响 K 线与策略回测")


#: 单批 EDB 请求的超时秒数。一批 = 最多 `MAX_IDS` 个指标，正常 1~3 秒。
#: 60 秒还没回来基本可以认定挂了（天勤服务端半开 / 网络卡住）。
FETCH_TIMEOUT = 60.0


def _fetch_watchdog(api, batch, lo, end, timeout: float | None = None):
    """`fetch()` 的带超时版本。超时抛 `TimeoutError`（由调用方按「这批失败」处理）。

    ⚠️ 副作用：超时后那个线程还在后台跑（Python 杀不掉线程）。它是 daemon，
    跑完自己退出，进程退出时也不会阻塞。
    """
    import threading

    box: list = []
    err: list = []

    def _run():
        try:
            box.append(fetch(api, batch, lo, end))
        except Exception as exc:            # noqa: BLE001
            err.append(exc)

    th = threading.Thread(target=_run, name="edb-fetch", daemon=True)
    th.start()
    th.join(FETCH_TIMEOUT if timeout is None else float(timeout))
    if th.is_alive():
        raise TimeoutError(f"EDB 这批抓取超时（{FETCH_TIMEOUT:.0f}s）")
    if err:
        raise err[0]
    return box[0] if box else pd.DataFrame()


def update(api, start: date | None = None, end: date | None = None,
           incremental: bool = True, progress=None,
           cancel=None) -> dict:
    """把指标拉进库。

    增量口径：**按批**算起点，取这一批里最早的那个「最后一天」再往前推
    `OVERLAP_DAYS`。按批而不是按 ID 是因为一次请求能带 100 个 ID，逐个 ID 查
    等于把请求数乘 100 倍；而整批都从 2010 重查也只有一两秒，没必要精算。

    返回 `{ids, rows, batches, failed, start, end, denied, stopped}`。

    `denied` 非空表示账户没有这个功能位（免费账户），此时 `stopped=True`、
    已经立刻停下 —— 剩下的批次不会再试。
    """
    indicators = load_indicators()
    ids = sorted(indicators)
    start = start or DEFAULT_START
    if end is None:
        # 终点统一到最新交易日（日线类：收盘前当天读数还没出，目标日退回上一交易日）
        from .updater import latest_day

        end = latest_day(closed_only=True)

    stats = {"ids": len(ids), "rows": 0, "batches": 0,
             "failed": 0, "start": start, "end": end,
             "denied": "", "stopped": False}

    with connect() as con:
        upsert_meta(con, indicators)
        last = _last_dates(con) if incremental else {}
        total = (len(ids) + MAX_IDS - 1) // MAX_IDS

        for i in range(0, len(ids), MAX_IDS):
            if cancel is not None and cancel():
                break
            batch = ids[i:i + MAX_IDS]
            n = i // MAX_IDS + 1
            if progress is not None:
                progress(n - 1, total, f"EDB 第 {n}/{total} 批（{len(batch)} 个指标）")

            # 批内最早的最后一天 → 起点；全都没下过就从 start 开始
            known = [last[e] for e in batch if e in last]
            lo = min(known) - timedelta(days=OVERLAP_DAYS) if known else start
            if lo < start:
                lo = start
            if lo > end:
                lo = start          # 库里比 end 还新（改过系统时间），退回全量

            try:
                # 🔴 带超时抓取（2026-12-11）：天勤 `query_edb_data` 偶发挂住，
                # `fetch()` 里没有 timeout，一批挂死这轮就永远不退。参考
                # `macro.fetch_watchdog` 的做法 —— 超时判这一批失败，继续下一批。
                df = _fetch_watchdog(api, batch, lo, end)
            except Exception as exc:      # noqa: BLE001
                # 权限被拒 ≠ 这一批坏了：`query_edb_data` 是**付费**功能，免费账户
                # 每一批都会被同样的话挡回来。原来这里只 `failed += 1` 继续跑，
                # 结果是 3 批刷 3 行「第 n/m 批失败，跳过」，用户看不出是权限问题，
                # 还白等了一轮退避重试。识别到就**立刻停**，原因带回去给调用方。
                if _is_denied(exc):
                    stats["denied"] = _denied_reason(exc)
                    stats["stopped"] = True
                    if progress is not None:
                        progress(n, total, f"EDB 跳过：{stats['denied']}")
                    break
                stats["failed"] += 1
                if progress is not None:
                    progress(n, total, f"EDB 第 {n}/{total} 批失败，跳过")
                continue

            stats["batches"] += 1
            long = _long(df, indicators)
            if len(long):
                _insert_df(con, "edb_series", long)
                stats["rows"] += len(long)
            if progress is not None:
                progress(n, total,
                         f"EDB 第 {n}/{total} 批　+{len(long):,} 行")

        con.execute(
            "INSERT OR REPLACE INTO edb_meta_kv VALUES ('last_update', ?)",
            [pd.Timestamp.now().strftime("%Y-%m-%d %H:%M:%S")],
        )
    return stats


# ------------------------------------------------------------------ 读取


COLS_META = ["edb_id", "name", "variety", "variety_raw", "category", "unit", "freq"]


def updated_today() -> bool:
    """基本面（EDB）**今天**更新过没有（2026-12-11 用户要求）。

    和 `macro.updated_today()` 一对：它们是同一条链上的两步（宏观 → 基本面），
    「启动全部 / 启动工作区」时按这条判据决定要不要补，当天补过就不再跑。

    读不到库 / 首次运行返回 `False` ⇒ 当作没更新过，正好该补。
    """
    if not exists():
        return False
    try:
        with connect(read_only=True) as con:
            row = con.execute(
                "SELECT v FROM edb_meta_kv WHERE k='last_update'").fetchone()
    except Exception:                       # noqa: BLE001
        return False
    if not row or not row[0]:
        return False
    import datetime as _dt

    return str(row[0])[:10] == _dt.date.today().isoformat()


def meta() -> pd.DataFrame:
    """指标定义表。`category_label` 是中文分类，界面直接用。"""
    if not exists():
        return pd.DataFrame(columns=COLS_META + ["category_label"])
    with connect(read_only=True) as con:
        df = con.execute(
            "SELECT edb_id, name, variety, variety_raw, category, unit, freq"
            " FROM edb_meta ORDER BY category, edb_id"
        ).df()
    df["category_label"] = df["category"].map(
        lambda c: CATEGORY_LABEL.get(str(c), str(c))
    )
    return df


def load(ids: list[int] | None = None,
         varieties: list[str] | None = None,
         categories: list[str] | None = None,
         start: date | str | None = None,
         end: date | str | None = None,
         wide: bool = True) -> pd.DataFrame:
    """读指标数值。

    `wide=True` 返回 `index=dt, columns=edb_id` 的宽表 —— 和 `query_edb_data`
    同形，方便和原来的代码对齐；`wide=False` 返回 `[edb_id, dt, value]`。

    `varieties` / `categories` 都按小写比对（库里 `variety` 已经归一化过）。
    """
    if not exists():
        return pd.DataFrame()

    where, args = [], []
    if ids:
        where.append("edb_id IN (" + ",".join("?" * len(ids)) + ")")
        args += [int(x) for x in ids]
    if varieties:
        low = [str(v).lower() for v in varieties]
        where.append(
            "edb_id IN (SELECT edb_id FROM edb_meta WHERE lower(variety) IN ("
            + ",".join("?" * len(low)) + "))"
        )
        args += low
    if categories:
        where.append(
            "edb_id IN (SELECT edb_id FROM edb_meta WHERE category IN ("
            + ",".join("?" * len(categories)) + "))"
        )
        args += [str(c) for c in categories]
    if start is not None:
        where.append("dt >= ?")
        args.append(pd.Timestamp(start).date())
    if end is not None:
        where.append("dt <= ?")
        args.append(pd.Timestamp(end).date())

    sql = "SELECT edb_id, dt, value FROM edb_series"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY dt, edb_id"

    with connect(read_only=True) as con:
        df = con.execute(sql, args).df()
    if df.empty:
        return df
    df["dt"] = pd.to_datetime(df["dt"])
    if not wide:
        return df
    out = df.pivot_table(index="dt", columns="edb_id", values="value", aggfunc="last")
    out.columns.name = None
    return out.sort_index()


def stats() -> dict:
    """概览：指标数、行数、覆盖区间、库体积。"""
    if not exists():
        return {"exists": False, "ids": 0, "rows": 0,
                "first": None, "last": None, "size_mb": 0.0}
    with connect(read_only=True) as con:
        ids = con.execute("SELECT count(*) FROM edb_meta").fetchone()[0]
        rows, first, last = con.execute(
            "SELECT count(*), min(dt), max(dt) FROM edb_series"
        ).fetchone()
    size = os.path.getsize(db_path()) / 1024 / 1024
    return {"exists": True, "ids": int(ids or 0), "rows": int(rows or 0),
            "first": first, "last": last, "size_mb": round(size, 1)}


def list_series(categories: list[str] | None = None) -> pd.DataFrame:
    """列出序列清单：`[edb_id, name, category, variety, unit, freq, rows, first, last]`。

    给「手工录入」弹窗用：用户要先看见**已经录过哪些名字**，才不会同一个指标
    录成两条（录成两条之后 `_fund()` 按类别挑「观测数最多」的那条，另一条就
    静默失效）。也用于文件导入后核对条数。
    """
    empty = pd.DataFrame(columns=["edb_id", "name", "category", "variety",
                                  "unit", "freq", "rows", "first", "last"])
    if not exists():
        return empty
    sql = ("SELECT m.edb_id, m.name, m.category, m.variety, m.unit, m.freq, "
           "(SELECT count(*) FROM edb_series s WHERE s.edb_id = m.edb_id) AS rows, "
           "(SELECT min(dt) FROM edb_series s WHERE s.edb_id = m.edb_id) AS first, "
           "(SELECT max(dt) FROM edb_series s WHERE s.edb_id = m.edb_id) AS last "
           "FROM edb_meta m")
    args: list = []
    if categories:
        sql += " WHERE m.category IN (" + ",".join("?" * len(categories)) + ")"
        args += [str(c) for c in categories]
    sql += " ORDER BY m.category, m.edb_id"
    with connect(read_only=True) as con:
        df = con.execute(sql, args).df()
    return empty if df is None else df


def varieties() -> list[str]:
    """库里有哪些品种（小写）。"""
    if not exists():
        return []
    with connect(read_only=True) as con:
        rows = con.execute(
            "SELECT DISTINCT variety FROM edb_meta WHERE variety <> '' ORDER BY 1"
        ).fetchall()
    return [r[0] for r in rows]
