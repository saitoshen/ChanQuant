"""企业微信智能表格：把**实盘持仓 / 成交 / 当日盈亏**推到三张表。

从 `future_quant` 的 `scripts/tq_position_watch.py` + `utils/smartsheet_router.py`
搬过来（2026-12-03 用户：「把 tqwatch 写截面策略的功能转移到 ChanQuant，
这样就可以共用 ChanQuant 这边 CTP 的会话」）。

和原版的**唯一实质差别**：数据源
--------------------------------
原版自己再登一条 CTP 会话去查持仓/资金 —— 实测在 091435 上**查不到**：
SimNow 对同一投资者只让**先来的那条会话**做结算确认与查询，后来者只能查成交
（登录成功、成交有、持仓和资金全空）。而 ChanQuant 的组合页/交易页本来就握着
那条会话，`LiveState` 里 `account / positions / trades` 全是现成的。

所以这里只做「翻译 + 推送」，不连柜台：
    LiveState(某账户) ──► positions / signals / pnl 三张表

三张表的链接与字段 ID
--------------------
落在 `user_dir()/smartsheet.json`（第一次运行会把现在 xsec 那三张表的
URL 与字段 ID 种进去）。字段 ID 必须是 `fkPHMx` 这种，中文标题写进去会 2022004。

硬约束（实测，勿踩）
--------------------
* `date_time` 字段传**毫秒** unix 时间戳字符串；
* `single_select` 传 `[{"text": "多"}]`；
* webhook **只能 add / update，不能删** ⇒ 平掉的腿把手数置 0；
* `add_records` 每项必须是 `{"values": {...}}`，少这层包裹企微**静默建空行**；
* 批量是原子的：一个字段 ID 不存在整批全灭（2022004）、一个 record_id 失效整批
  全灭（2022003）⇒ 后者要自愈（丢掉失效 id，改走 add）。
"""
from __future__ import annotations

import json
import logging
import math
import os
import time
import urllib.request
from datetime import datetime
from datetime import time as dtime

from ttrade import specs, symbols_info

logger = logging.getLogger("ttrade.smartsheet")

#: 三张表的顺序（配置里的键）
SHEETS = ("positions", "signal", "pnl")

#: 方向 → 表格里的单选项文本
SIDE_LABEL = {"LONG": "多", "SHORT": "空"}
SIGNAL_LABEL = {
    ("BUY", "OPEN"): "买入开多",
    ("BUY", "CLOSE"): "买入平空",
    ("SELL", "OPEN"): "卖出开空",
    ("SELL", "CLOSE"): "卖出平多",
}

#: 第一次运行种进配置的默认值 —— 就是「期货量化截面对冲（HL-cross）」那三张表，
#: 与原 `future_quant/config/hl_smartsheet_webhook.json` 的 xsec 组同一份。
DEFAULT_CONFIG = {
    "_comment": "企业微信智能表格。字段 ID 必须是 fkPHMx 这种，不能写中文标题；"
                "三张表都可以留空（跳过）。由「数据管理 → 企业微信智能表格」维护。",
    "enabled": False,
    "account": "",              # 旧版单账户字段（兼容读取；新逻辑看 accounts）
    "accounts": [],             # 勾选推送的账户名列表（2026-12-15 多账户）
    "interval": 60,             # 自动推送间隔（秒）
    "strategy_label": "HL-cross",
    "closed_volume": 0,
    "timeout": 20,
    "retries": 3,
    "positions": {
        "_comment": "持仓表：合约 / 方向 / 手数 / 持仓盈亏 / 当日盈亏",
        "url": ("https://qyapi.weixin.qq.com/cgi-bin/wedoc/smartsheet/webhook?key="
                "5Jfvax0tFuISGfIZUeBXEgUHtEHxJvTUkZWpv7zts7gIMITQoYSrODmDJJO3azHtpG2b"
                "CifpeTexVTeye6CmuXTPcbQQ5UAbUjb7Uzd0cv3o"),
        "fields": {"symbol": "fkPHMx", "side": "foWm2j", "volume": "fVhX1A",
                   "hold_pnl": "fPlXXv", "day_pnl": "fWw96R"},
    },
    "signal": {
        "_comment": "交易信号表：品种 / 时间 / 方向 / 手数 / 价格 / 策略（逐笔成交）",
        "url": ("https://qyapi.weixin.qq.com/cgi-bin/wedoc/smartsheet/webhook?key="
                "7PzHFmpR2cM71w8PRYQpBbjp7AClKj3cRLiZ0HSwbkvQQdMri39lTj5oXSz5YN1amj0y"
                "LG5KeMafV5wvU6Nr14pDhTr3YeWKtytKvct6GDf9"),
        "fields": {"symbol": "fbMaei", "time": "fnjDxd", "side": "fSd5DV",
                   "volume": "fjupic", "price": "fZWRiS", "strategy": "f71aTw"},
    },
    "pnl": {
        "_comment": "盈亏汇总：按交易日 upsert，一天一行",
        # 🔴 2026-12-03：这里原先被我**截断**了（100 字符 vs 172），key 不全
        # ⇒ 当日盈亏一次都没推上去（用户报「盈亏汇总没推送」）。完整链接由用户给出。
        "url": ("https://qyapi.weixin.qq.com/cgi-bin/wedoc/smartsheet/webhook?key="
                "JdCinKPMzsxDdlW7UUgSySdCM7mUbQxP46l59gDC8U1YQAuPv4T12H3TNy1V6d4bwS7gMB76r0CLio4ZgnJDK8MOq25Y7qVN6CnsVaik8Gp"),
        "fields": {"date": "fKP88S", "total": "f4STVh"},
    },
}


# --------------------------------------------------------------------- 配置

def config_path() -> str:
    from ttrade.paths import user_dir
    return os.path.join(user_dir(), "smartsheet.json")


def state_path() -> str:
    from ttrade.paths import user_dir
    return os.path.join(user_dir(), "smartsheet_state.json")


def load(path: str | None = None) -> dict:
    """读配置。文件不存在时用 `DEFAULT_CONFIG`（不自动写盘，等用户点保存）。"""
    p = path or config_path()
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))     # 深拷贝，别让调用方改到常量
    raw: dict = {}
    try:
        with open(p, encoding="utf-8") as fh:
            raw = json.load(fh) or {}
        cfg.update(raw)
    except FileNotFoundError:
        pass
    except Exception as exc:                          # noqa: BLE001
        logger.warning("智能表格配置读不出来（%s），按默认值处理", exc)
    # 旧配置只有单账户 `account`：迁到多账户列表（只在文件里没有 accounts 时做，
    # 否则用户把勾选全取消会被旧字段又带回一个）
    if isinstance(raw, dict) and "accounts" not in raw and raw.get("account"):
        cfg["accounts"] = [str(raw.get("account") or "").strip()]
    before = json.dumps(cfg, ensure_ascii=False, sort_keys=True)
    cfg = _normalize(cfg)
    # 🔴 归一化改动了什么就**落盘**。只在内存里改的话，用户打开配置文件看到的
    # 还是旧值（2026-12-03 用户就是对着文件问「为什么还是截断的链接」）——
    # 明明运行期已经修好了，却让人怀疑没生效。
    try:
        if json.dumps(cfg, ensure_ascii=False, sort_keys=True) != before:
            save(cfg, p)
            logger.info("智能表格配置已就地更新：%s", p)
    except Exception:                                 # noqa: BLE001
        pass
    return cfg


def _normalize(cfg: dict) -> dict:
    # 🔴 旧默认值里 pnl 的 key 被截断了（`...M7mUbQxP46l`，只有 100 字符）。
    # 已经落盘的配置要么手改、要么永远推不上 —— 这里就地把那一个残缺值换掉。
    # 判据只认这个已知的坏尾巴，幂等，不会碰用户自己填的链接。
    _pnl = cfg.get("pnl")
    if isinstance(_pnl, dict) and str(_pnl.get("url") or "").endswith(
            "UgSySdCM7mUbQxP46l"):
        _pnl["url"] = DEFAULT_CONFIG["pnl"]["url"]
    for key in SHEETS:
        sect = cfg.get(key)
        if not isinstance(sect, dict):
            cfg[key] = {"url": "", "fields": {}}
            continue
        sect["url"] = str(sect.get("url") or "").strip()
        sect["fields"] = {k: str(v).strip() for k, v in (sect.get("fields") or {}).items()
                          if str(v or "").strip()}
    try:
        cfg["interval"] = max(10, int(cfg.get("interval") or 60))
    except (TypeError, ValueError):
        cfg["interval"] = 60
    cfg["enabled"] = bool(cfg.get("enabled"))
    cfg["account"] = str(cfg.get("account") or "")
    accts = cfg.get("accounts")
    if isinstance(accts, str):
        accts = [accts]
    if not isinstance(accts, (list, tuple)):
        accts = []
    cleaned: list[str] = []
    for a in accts:
        a = str(a or "").strip()
        if a and a not in cleaned:
            cleaned.append(a)
    cfg["accounts"] = cleaned
    cfg["strategy_label"] = str(cfg.get("strategy_label") or "HL-cross")
    return cfg


def enabled_accounts(cfg: dict | None) -> list[str]:
    """配置里勾选推送的账户名（去重保序）。

    没有 `accounts` 键的老配置退回旧字段 `account`（非空才算一个）；
    `accounts` 是空列表就是**明确一个都不勾**，不能拿旧 `account` 兜底。
    """
    cfg = cfg or {}
    if "accounts" in cfg:
        raw = cfg.get("accounts")
    else:
        legacy = str(cfg.get("account") or "").strip()
        raw = [legacy] if legacy else []
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[str] = []
    for a in raw:
        a = str(a or "").strip()
        if a and a not in out:
            out.append(a)
    return out


def save(cfg: dict, path: str | None = None) -> bool:
    """写配置（原子替换）。返回是否成功 —— 界面要拿它决定提示哪句。"""
    p = path or config_path()
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(_normalize(dict(cfg)), fh, ensure_ascii=False, indent=2)
        os.replace(tmp, p)
        return True
    except Exception as exc:                          # noqa: BLE001
        logger.error("智能表格配置写不进去：%s", exc)
        return False


# --------------------------------------------------------------------- 工具

def _f(v, default: float = 0.0) -> float:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return default
    return default if math.isnan(x) or math.isinf(x) else x


def _cell(text: str) -> list:
    return [{"text": text}]


def _ms(ts) -> str:
    """`"09:35:12"` / `datetime` / 毫秒 → 毫秒字符串（表格里的 date_time 要这个）。"""
    if isinstance(ts, (int, float)) and ts:
        return str(int(ts if ts > 1e11 else ts * 1000))
    s = str(ts or "").strip()
    if s.isdigit() and len(s) >= 12:
        return s
    # 盈亏表的「日期」列传的是**交易日字符串**（`2026-12-03`）：必须折算成
    # 当天 0 点，不能落到「现在几点」（那样同一天不同时刻写进去是不同时间戳，
    # 表里看着像两条、排序也乱）。2026-12-03 实测就是这样。
    for fmt in ("%Y-%m-%d", "%Y/%m/%d"):
        try:
            d = datetime.strptime(s, fmt)
            return str(int(d.timestamp() * 1000))
        except ValueError:
            continue
    today = datetime.now().date()
    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            t = datetime.strptime(s, fmt).time()
            return str(int(datetime.combine(today, t).timestamp() * 1000))
        except ValueError:
            continue
    return str(int(time.time() * 1000))


def full_symbol(symbol: str) -> str:
    """裸合约 → `GFEX.lc2701`（表里一直用带交易所的形式）。"""
    s = str(symbol or "")
    if "." in s:
        return s
    # 🔴 `_exchange_of` 吃的是**品种**（`lc`）而不是合约（`lc2701`），而且要给它
    # 数据目录 —— 直接扔合约进去会「认不出来 → 表里就少一截交易所前缀」。
    prod = "".join(c for c in s if c.isalpha()).upper()
    try:
        ex = specs._exchange_of(prod, specs.data_dir("cn")) or ""
    except Exception:                                 # noqa: BLE001
        ex = ""
    return f"{ex}.{s}" if ex else s


def _trading_day() -> str:
    try:
        from ttrade import daylimit
        return str(daylimit.trading_day())
    except Exception:                                 # noqa: BLE001
        return datetime.now().strftime("%Y-%m-%d")


# --------------------------------------------------------------------- 组行

def position_rows(by_acct: dict) -> list[dict]:
    """`LiveState.by_account[name]` → 持仓表的行（每个「合约×方向」一行）。"""
    rows = []
    for p in (by_acct or {}).get("positions") or []:
        sym = full_symbol(p.get("symbol"))
        long_q = int(_f(p.get("pos_long")))
        short_q = int(_f(p.get("pos_short")))
        if long_q > 0:
            rows.append({"key": f"{sym}|LONG", "symbol": sym, "side": "多",
                         "volume": long_q,
                         "hold_pnl": round(_f(p.get("float_profit_long")), 2),
                         "day_pnl": round(_f(p.get("position_profit")), 2)})
        if short_q > 0:
            rows.append({"key": f"{sym}|SHORT", "symbol": sym, "side": "空",
                         "volume": short_q,
                         "hold_pnl": round(_f(p.get("float_profit_short")), 2),
                         "day_pnl": round(_f(p.get("position_profit")), 2)})
    return rows


def signal_rows(by_acct: dict, label: str = "HL-cross") -> list[dict]:
    """`LiveState.by_account[name]` → 交易信号表（逐笔成交）。"""
    out = []
    for t in (by_acct or {}).get("trades") or []:
        direction = str(t.get("direction") or "").upper()
        offset = str(t.get("offset") or "").upper()
        off = "OPEN" if offset.startswith("OPEN") else (
            "CLOSE" if offset.startswith("CLOSE") else "")
        side = SIGNAL_LABEL.get((direction, off))
        if side is None:
            continue
        tid = str(t.get("trade_id") or "")
        oid = str(t.get("order_id") or "")
        out.append({
            "key": f"{oid}|{tid}",
            "symbol": full_symbol(t.get("symbol")),
            "time_ms": _ms(t.get("trade_date_time") or t.get("time")),
            "side": side,
            "volume": int(_f(t.get("volume"))),
            "price": round(_f(t.get("price")), 4),
            "strategy": str(label or ""),
        })
    out.sort(key=lambda r: int(r["time_ms"]))
    return out


def pnl_value(by_acct: dict) -> float:
    """当日盈亏 = 权益 − 上日权益（CTP 口径，含手续费与已平仓）。"""
    acc = (by_acct or {}).get("account") or {}
    return round(_f(acc.get("balance")) - _f(acc.get("pre_balance")), 2)


#: 允许推送的时段（本地时间，两端都含）。用户 2026-12-03：
#: 「只在晚上 21:00 到凌晨 2:30 之间，和白天 9:00 到 15:15 之间推送，其余时间
#:  不推送，否则可能账户登陆不上去」。
#:
#: 为什么这跟「登不上去」有关：推一次要读一次账户/持仓快照，而 SimNow 对同一
#: 投资者只让**先来的那条会话**查持仓与资金（2026-12-03 实测 091435）。半夜、
#: 早上那些非交易时段反复去动会话，是真会把登录挤掉的。
PUSH_WINDOWS = ((dtime(9, 0), dtime(15, 15)), (dtime(21, 0), dtime(2, 30)))


def in_push_window(ts=None) -> bool:
    """此刻在不在允许推送的时段里。

    第二段**跨零点**（21:00 → 次日 02:30），所以不能只写 `a <= t <= b`：
    那样 `21:00–02:30` 永远判假，夜盘一笔都推不出去。
    """
    t = (ts or datetime.now()).time()
    for a, b in PUSH_WINDOWS:
        if a <= b:
            if a <= t <= b:
                return True
        elif t >= a or t <= b:
            return True
    return False


def push_window_text() -> str:
    """时段的给人看的写法，界面和日志共用。"""
    return " / ".join(f"{a.strftime('%H:%M')}–{b.strftime('%H:%M')}"
                      for a, b in PUSH_WINDOWS)


def account_ready(by_acct: dict) -> tuple[bool, str]:
    """这一份账户明细能不能推 → `(行不行, 原因)`。

    用户 2026-12-03 要的**第二道保险**：登录不上就不推。判据不用「有没有会话」
    这种间接信号 —— 直接看这份快照里到底有没有一个能用的权益：

    - 空的那份 ⇒ 没登录 / 账户名不对；
    - `balance` 取不到或是 NaN ⇒ 登录了但首帧还没回来（天勤的 `Account.balance`
      第一帧就是 NaN，见 #251），这时候推上去的持仓和盈亏全是空的。

    宁可这一轮不推，也不能拿一份旧快照把表格刷成「看着正常其实早变了」。
    """
    if not by_acct:
        return False, "没有该账户的数据（未登录 / 账户名不对）"
    acc = by_acct.get("account") or {}
    try:
        v = float(acc.get("balance"))
    except (TypeError, ValueError):
        return False, "账户还没登录（拿不到权益）"
    if math.isnan(v):
        return False, "账户还没登录（权益还是空的，首帧没回来）"
    return True, ""


# --------------------------------------------------------------------- 推送

def _post(url: str, body: dict, timeout: float = 20.0,
          retries: int = 3) -> tuple[bool, dict]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    last = {}
    for i in range(max(1, retries)):
        req = urllib.request.Request(
            url, data=data, method="POST",
            headers={"Content-Type": "application/json; charset=utf-8"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                last = json.loads(resp.read().decode("utf-8") or "{}")
            if int(last.get("errcode") or 0) == 0:
                return True, last
        except Exception as exc:                      # noqa: BLE001
            last = {"errcode": -1, "errmsg": f"{type(exc).__name__}: {exc}"}
        time.sleep(min(2.0, 0.4 * (i + 1)))
    return False, last


def _rec_ids(resp: dict, n: int) -> list[str]:
    node = resp
    for key in ("add_records", "records", "data"):
        if isinstance(node, dict) and key in node:
            node = node[key]
    ids = []
    if isinstance(node, list):
        for item in node[:n]:
            if isinstance(item, dict):
                ids.append(str(item.get("record_id") or ""))
            else:
                ids.append(str(item))
    return ids


def _load_state() -> dict:
    try:
        with open(state_path(), encoding="utf-8") as fh:
            return json.load(fh) or {}
    except Exception:                                 # noqa: BLE001
        return {}


def _save_state(doc: dict) -> None:
    try:
        p = state_path()
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, p)
    except Exception as exc:                          # noqa: BLE001
        logger.warning("智能表格状态写不进去：%s", exc)


def _acct_state(st: dict, acct: str) -> dict:
    """取该账户的推送状态桶；旧版单账户格式自动迁到第一个用它的账户。

    2026-12-15 多账户后必须按账户分开记账：持仓的 `sym|方向` 键、成交的
    `order|trade` 去重键、盈亏的交易日 rid 都是按单账户设计的 —— 混在一份里，
    第二个账户推上去会把第一个账户的行当成"要更新"的旧行改掉/覆盖掉。
    """
    buckets = st.get("by_account")
    if not isinstance(buckets, dict):
        buckets = {}
        st["by_account"] = buckets
        legacy = {k: st.pop(k) for k in ("pos", "sig", "pnl") if k in st}
        if legacy:
            buckets[acct or ""] = {
                "pos": legacy.get("pos") if isinstance(legacy.get("pos"), dict) else {},
                "sig": legacy.get("sig") if isinstance(legacy.get("sig"), list) else [],
                "pnl": legacy.get("pnl") if isinstance(legacy.get("pnl"), dict) else {},
            }
    b = buckets.get(acct or "")
    if not isinstance(b, dict):
        b = {"pos": {}, "sig": [], "pnl": {}}
        buckets[acct or ""] = b
    if not isinstance(b.get("pos"), dict):
        b["pos"] = {}
    if not isinstance(b.get("sig"), list):
        b["sig"] = []
    if not isinstance(b.get("pnl"), dict):
        b["pnl"] = {}
    return b


def push(by_acct: dict, cfg: dict | None = None, dry: bool = False,
         zero_numbers: bool = False, account: str = "") -> dict:
    """把一份账户明细推到三张表。返回 `{"positions": n, "signal": n, "pnl": n}`。

    不抛异常（推送失败不该把界面打挂）：每个表的失败原因写进日志与返回值。
    `account` 是这份明细的账户名（多账户时状态按它分开存；不传就退回配置里
    旧字段 `account`，再不行用空名一个桶 —— 老调用方仍然兼容）。

    `zero_numbers=True` 把**数值**（持仓盈亏 / 当日盈亏）一律按 0 推。用户
    2026-12-03 的口径：「其余时间不推送……推送把本来数值用 0 替代」。自动那条
    在时段外直接不推（见 `in_push_window`）；手动点「立即推送」时人在跟前、
    明确要推，就推 0 出去 —— 表格上不会留下「几小时前的仓位和盈亏被当成现在」。
    信号表不动：那是逐笔成交，没有「时效数值」这回事。
    """
    cfg = cfg or load()
    acct_name = str(account or cfg.get("account") or "")
    st = _load_state()
    ast = _acct_state(st, acct_name)
    out = {"positions": 0, "signal": 0, "pnl": 0, "error": ""}
    if not by_acct:
        out["error"] = "没有该账户的数据（未登录 / 账户名不对）"
        logger.warning("智能表格：%s", out["error"])
        return out

    closed_vol = int(cfg.get("closed_volume") or 0)

    # ---- 持仓：镜像（新增 / 更新 / 平掉置 0） ----
    sect = cfg.get("positions") or {}
    if sect.get("url") and sect.get("fields"):
        f = sect["fields"]
        rows = position_rows(by_acct)
        if zero_numbers:
            rows = [{**r, "hold_pnl": 0, "day_pnl": 0} for r in rows]
        prev = ast["pos"]
        seen, adds, upd = set(), [], []
        for r in rows:
            seen.add(r["key"])
            vals = {f[k]: r[k] for k in ("symbol", "volume", "hold_pnl", "day_pnl")
                    if k in f}
            if "side" in f:
                vals[f["side"]] = _cell(r["side"])
            rid = str((prev.get(r["key"]) or {}).get("rid") or "")
            if rid:
                upd.append({"record_id": rid, "values": vals, "_key": r["key"]})
            else:
                adds.append({"values": vals, "_key": r["key"], "_row": r})
        for key, old in list(prev.items()):
            if key in seen or not old.get("rid"):
                continue
            vals = {f[k]: old.get(k, 0) for k in ("symbol", "hold_pnl")
                    if k in f}
            if "volume" in f:
                vals[f["volume"]] = closed_vol
            if "day_pnl" in f:
                vals[f["day_pnl"]] = 0
            if "side" in f:
                vals[f["side"]] = _cell(old.get("side") or "多")
            upd.append({"record_id": old["rid"], "values": vals, "_key": key})
        logger.info("智能表格：持仓 %d 条腿，新增 %d / 更新 %d",
                    len(rows), len(adds), len(upd))
        if dry:
            out["positions"] = len(adds) + len(upd)
        else:
            if adds:
                ok, resp = _post(sect["url"], {"add_records": [{"values": a["values"]}
                                                               for a in adds]},
                                 _f(cfg.get("timeout"), 20), int(cfg.get("retries") or 3))
                if ok:
                    for a, rid in zip(adds, _rec_ids(resp, len(adds))):
                        prev[a["_key"]] = {"rid": rid, **a["_row"]}
                else:
                    out["error"] = f"持仓新增失败：{resp.get('errmsg')}"
            if upd:
                ok, resp = _post(sect["url"], {"update_records": [
                    {"record_id": u["record_id"], "values": u["values"]} for u in upd]},
                    _f(cfg.get("timeout"), 20), int(cfg.get("retries") or 3))
                if not ok:
                    # 2022003 = record_id 失效（表被清过）：丢掉这些 id，下轮重 add
                    logger.warning("持仓更新失败（%s），下轮重建这些行", resp.get("errmsg"))
                    for u in upd:
                        prev.pop(u["_key"], None)
                else:
                    out["positions"] = len(adds) + len(upd)
            elif adds:
                out["positions"] = len(adds)

    # ---- 交易信号：只推新成交（跨所有日期桶去重） ----
    sect = cfg.get("signal") or {}
    if sect.get("url") and sect.get("fields"):
        f = sect["fields"]
        pushed = ast["sig"]
        try:
            seen_ids = set(pushed)
        except TypeError:
            seen_ids = set()
        rows = [r for r in signal_rows(by_acct, cfg.get("strategy_label"))
                if r["key"] not in seen_ids]
        if rows:
            payload = []
            for r in rows:
                vals = {}
                for k in ("symbol", "volume", "price", "strategy"):
                    if k in f:
                        vals[f[k]] = r[k]
                if "time" in f:
                    vals[f["time"]] = r["time_ms"]
                if "side" in f:
                    vals[f["side"]] = _cell(r["side"])
                payload.append({"values": vals})
            if dry:
                out["signal"] = len(payload)
            else:
                ok, resp = _post(sect["url"], {"add_records": payload},
                                 _f(cfg.get("timeout"), 20), int(cfg.get("retries") or 3))
                if ok:
                    out["signal"] = len(payload)
                    pushed.extend(r["key"] for r in rows)
                    del pushed[:-3000]
                else:
                    out["error"] = (out["error"] + "；" if out["error"] else "") + \
                        f"信号写入失败：{resp.get('errmsg')}"
        logger.info("智能表格：新成交 %d 笔", out["signal"])

    # ---- 盈亏汇总：按交易日 upsert ----
    sect = cfg.get("pnl") or {}
    if sect.get("url") and sect.get("fields"):
        f = sect["fields"]
        day = _trading_day()
        val = 0.0 if zero_numbers else pnl_value(by_acct)
        vals = {}
        if "date" in f:
            vals[f["date"]] = _ms(day)
        if "total" in f:
            vals[f["total"]] = val
        rows = ast["pnl"]
        rid = str(rows.get(day) or "")
        if dry:
            out["pnl"] = 1
        elif vals:
            if rid:
                ok, resp = _post(sect["url"],
                                 {"update_records": [{"record_id": rid, "values": vals}]},
                                 _f(cfg.get("timeout"), 20), int(cfg.get("retries") or 3))
                if not ok:
                    rows.pop(day, None)
                    rid = ""
            if not rid:
                ok, resp = _post(sect["url"], {"add_records": [{"values": vals}]},
                                 _f(cfg.get("timeout"), 20), int(cfg.get("retries") or 3))
                if ok:
                    ids = _rec_ids(resp, 1)
                    if ids and ids[0]:
                        rows[day] = ids[0]
            out["pnl"] = 1
            logger.info("智能表格：当日盈亏 %s = %+.2f 已写入", day, val)
            for k in sorted(rows)[:-30]:
                rows.pop(k, None)

    if not dry:
        st["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        _save_state(st)
    return out


def pick_account(state, account: str = "") -> tuple[str, dict]:
    """从一份 `LiveState` 里挑出要推的账户 → `(账户名, by_account 那一份)`。

    指定了 `account` 就只认这个名字（精确 → 包含匹配）；**找不到返回空**，
    不再退到「只有一户就用它」—— 多账户时勾了 A、实际只连着 B，退过去会把
    B 的持仓推到 A 的账上。只有不指定账户（旧「当前选中」）才允许单户兜底。
    """
    by = dict(getattr(state, "by_account", None) or {})
    name = str(account or "")
    if name:
        if name in by:
            return name, by[name]
        for k in by:                               # 名字带后缀之类，做一次包含匹配
            if name in k or k in name:
                return k, by[k]
        return "", {}
    if len(by) == 1:
        k = next(iter(by))
        return k, by[k]
    return "", {}


def summary_line(res: dict) -> str:
    """给界面状态行用的一句话。"""
    if res.get("error"):
        return f"推送有问题：{res['error']}"
    return (f"持仓 {res.get('positions', 0)} 行 · 信号 {res.get('signal', 0)} 笔 · "
            f"盈亏 {res.get('pnl', 0)} 行")
