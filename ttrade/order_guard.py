"""下单闸门：指令校验 + 账户交易权限锁。

给《期货程序化交易系统功能测试指引》用：

- **3.3.3.1 交易指令检查**：合约代码错误、最小变动价位错误、超单笔最大
  委托数量 —— 出现就**给出提示并拒绝下单**。
- **3.5 接入安全性**：合约录入空值 / 换行回车空格 / 特殊字符要能拦截。
- **3.3.4.2 限制账号交易权限**：锁定的账户所有报单 / 撤单在本地就拒，
  报文根本不发到柜台。

🔴 口径（2026-12-15 中信反馈后收紧）：
- 合约最小变动价位：**程序内部校验并拒绝**。手动、策略自动、一键对齐所有
  报单路径都会在 `CtpHub.place()` / `TqHub.place()` 里先校验，价格不是 tick
  的整数倍就抛错、不向柜台发报文（不再「对齐后照发」）。
- 单笔最大委托量：全局一个数（默认 500 手）+ 按品种例外（`max_lot_by_symbol`）。

配置落盘 `<用户目录>/order_guard.json`，改完按 mtime 生效，不用重启。
"""

from __future__ import annotations

import json
import math
import os
import re
import threading

FILE = "order_guard.json"
LOCK_FILE = "account_lock.json"

DEFAULTS = {
    #: 全局单笔最大委托量（手）。0 = 不检查。
    "max_lot": 500,
    #: 按品种覆盖，键用品种字母（大写，如 IF / RB / MA），值是该品种的单笔上限
    "max_lot_by_symbol": {},
    #: 兼容旧配置文件的占位字段：最小变动价位已固定为**校验并拒绝**，
    #: 不再有「对齐后照发」的开关（旧文件里的 true 会被忽略）。
    "align_strategy_price": False,
}

#: 合约代码：1~2 位品种字母 + 3~4 位年月（郑商所 3 位，其余 4 位）。
#: 允许 `SHFE.rb2601` 这种带交易所前缀的写法 —— 先剥前缀再判。
_CONTRACT_RE = re.compile(r"^[A-Za-z]{1,2}\d{3,4}$")
#: 一个代码能长什么样。**只管格式，不管存不存在** —— 存不存在由合约表说话。
#: 🔴 别只认期货那一种：股票 6 位纯数字、期权带 `-`（IO2612-C-3900）或不带
#: （SR605C5800 / rb2601C3500），只按期货格式判会把股票单、期权单整条打死。
_OK_FORMS = (
    _CONTRACT_RE,                                   # 期货 rb2601 / MA605
    re.compile(r"^\d{6}$"),                         # A 股 600000
    re.compile(r"^[A-Za-z]{1,2}\d{3,4}-[CP]-?\d+$"),   # 期权 IO2612-C-3900
    re.compile(r"^[A-Za-z]{1,2}\d{3,4}[CP]\d+$"),   # 期权 SR605C5800 / rb2601C3500
)
_SPECIAL = set("!@#$%^&*()_+-=[]{}|;:,.?/~`\"'\\<>\t\r\n ")

_LOCK = threading.Lock()
_cache: tuple[float, dict] = (0.0, {})
_lock_cache: tuple[float, dict] = (0.0, {})


def path() -> str:
    from ttrade.paths import user_dir

    return os.path.join(user_dir(), FILE)


def lock_path() -> str:
    from ttrade.paths import user_dir

    return os.path.join(user_dir(), LOCK_FILE)


def _sanitize(d: dict) -> dict:
    out = dict(DEFAULTS)
    if not isinstance(d, dict):
        return out
    try:
        out["max_lot"] = max(0, min(100000, int(d.get("max_lot", DEFAULTS["max_lot"]))))
    except (TypeError, ValueError):
        pass
    out["align_strategy_price"] = bool(
        d.get("align_strategy_price", DEFAULTS["align_strategy_price"]))
    raw = d.get("max_lot_by_symbol")
    clean = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            sym = str(k or "").strip().upper()
            if not sym:
                continue
            try:
                n = int(v)
            except (TypeError, ValueError):
                continue
            if n > 0:
                clean[sym] = min(100000, n)
    out["max_lot_by_symbol"] = clean
    return out


def config() -> dict:
    global _cache
    p = path()
    try:
        mt = os.path.getmtime(p)
    except OSError:
        return dict(DEFAULTS)
    with _LOCK:
        if _cache[0] == mt and _cache[1]:
            return dict(_cache[1])
    try:
        with open(p, encoding="utf-8") as fh:
            raw = json.load(fh)
    except Exception:  # noqa: BLE001
        raw = {}
    data = _sanitize(raw)
    with _LOCK:
        _cache = (mt, data)
    return dict(data)


def save(values: dict) -> dict:
    data = _sanitize(values)
    p = path()
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, p)
        with _LOCK:
            _cache = (os.path.getmtime(p), data)
    except Exception:  # noqa: BLE001
        pass
    return data


# ---------------------------------------------------------------- 指令校验

def symbol_of(instrument: str) -> str:
    """`rb2601` / `SHFE.rb2601` → `RB`。认不出返回空串。"""
    s = str(instrument or "").strip()
    if "." in s:
        s = s.split(".")[-1]
    m = re.match(r"^([A-Za-z]+)", s)
    return m.group(1).upper() if m else ""


def check_contract(text: str) -> str:
    """合约代码录入校验。返回错误话术；空串 = 通过。

    这里**不查合约存不存在**（那是行情/合约表的活），只管「录进来的字符
    能不能构成一个合约代码」。3.5 的三个测试点（空值 / 换行回车空格 /
    特殊字符）都在这一层拦掉，提示要说得具体，不能只说「格式错误」。

    期货 / A 股 / 期权三种写法都放行（见 `_OK_FORMS`）—— 这个闸门只拦
    「不可能是一个代码的东西」，不该顺手把某个品种类型挡在门外。
    """
    raw = "" if text is None else str(text)
    if not raw:
        return "合约不能为空"
    if "\n" in raw or "\r" in raw:
        return "合约代码不能包含换行或回车"
    if "\t" in raw:
        return "合约代码不能包含制表符"
    if raw != raw.strip():
        return "合约代码首尾不能有空格"
    if " " in raw:
        return "合约代码中间不能有空格（如 rb2601 而不是 rb 2601）"
    # 交易所前缀 `SHFE.rb2601`：先把自己带的那个点剥掉，剩下的部分才做
    # 特殊字符判定 —— 否则前缀的点号会被误判成非法字符。
    core = raw
    if "." in raw:
        prefix, _, rest = raw.rpartition(".")
        if not prefix:
            return f"「{raw}」缺少交易所前缀，应形如 SHFE.rb2601 或直接写 rb2601"
        if not prefix.isascii() or not prefix.isalpha():
            return f"「{raw}」的交易所前缀不合法（只能是英文字母，如 SHFE.rb2601）"
        if not rest:
            return f"「{raw}」缺少合约代码，应形如 SHFE.rb2601"
        core = rest
    bad = sorted({c for c in core if c in _SPECIAL and c != "-"})
    if bad:
        return f"合约代码不能包含特殊字符：{''.join(bad)}"
    if not core.isascii():
        return "合约代码只能是英文字母和数字"
    if not core.replace("-", "").isalnum():
        return "合约代码只能由字母、数字和「-」组成"
    if not any(r.match(core) for r in _OK_FORMS):
        return (f"「{raw}」不是合法合约代码：期货是「品种字母 + 3~4 位年月」"
                "（如 rb2601），A 股是 6 位数字（如 600000），"
                "期权是「品种+年月+C/P+行权价」（如 IO2612-C-3900 / SR605C5800）")
    return ""


def max_lot(instrument: str) -> int:
    """这个合约的单笔上限：品种例外优先，其次全局。0 = 不检查。"""
    cfg = config()
    sym = symbol_of(instrument)
    by = cfg.get("max_lot_by_symbol") or {}
    if sym and sym in by:
        return int(by[sym])
    return int(cfg.get("max_lot") or 0)


def check_lot(instrument: str, volume) -> str:
    """单笔委托量校验。返回错误话术；空串 = 通过。"""
    try:
        vol = int(volume)
    except (TypeError, ValueError):
        return f"委托手数必须是整数，收到 {volume!r}"
    if vol <= 0:
        return "委托手数必须大于 0"
    cap = max_lot(instrument)
    if cap and vol > cap:
        return f"单笔委托 {vol} 手超过上限 {cap} 手（{symbol_of(instrument) or '该品种'}）"
    return ""


def _round_ticks(x: float) -> float:
    """把「价格 / tick」取成整数个 tick。

    🔴 用 `floor(x+0.5)` 而不是 `round()`：后者是银行家舍入，`3500.5` 会变
    `3500`，正好落在半档上时手数/价格会少一跳（#389 唯一取整口径）。
    """
    return float(math.floor(x + 0.5))


def price_error(price, tick) -> str:
    """最小变动价位校验。返回错误话术；空串 = 通过（或没有 tick 数据）。"""
    try:
        p = float(price)
        t = float(tick or 0)
    except (TypeError, ValueError):
        return ""
    if not (t > 0) or not (p > 0):
        return ""
    n = _round_ticks(p / t)
    if abs(p - n * t) <= max(1e-9, abs(p) * 1e-12):
        return ""
    return f"价格 {p:g} 不是最小变动价位 {t:g} 的整数倍"


def align_price(price, tick) -> float:
    """按 tick 对齐（策略自动下单用，与原来的行为一致）。"""
    try:
        p = float(price)
        t = float(tick or 0)
    except (TypeError, ValueError):
        return float(price)
    if not (t > 0):
        return p
    return round(_round_ticks(p / t) * t, 8)


# ---------------------------------------------------------------- 账户交易锁

def _read_locks() -> dict:
    global _lock_cache
    p = lock_path()
    try:
        mt = os.path.getmtime(p)
    except OSError:
        return {}
    with _LOCK:
        if _lock_cache[0] == mt and _lock_cache[1]:
            return dict(_lock_cache[1])
    try:
        with open(p, encoding="utf-8") as fh:
            raw = json.load(fh)
    except Exception:  # noqa: BLE001
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    with _LOCK:
        _lock_cache = (mt, raw)
    return dict(raw)


def is_locked(account: str) -> bool:
    """这个账户是不是被锁了交易权限。"""
    key = str(account or "").strip()
    if not key:
        return False
    return bool((_read_locks().get(key) or {}).get("locked"))


def set_locked(account: str, locked: bool, by: str = "手动") -> None:
    """加锁 / 解锁，落盘（重启仍然生效）。"""
    key = str(account or "").strip()
    if not key:
        return
    data = _read_locks()
    if locked:
        from datetime import datetime

        data[key] = {"locked": True, "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                     "by": str(by or "手动")}
    else:
        data.pop(key, None)
    p = lock_path()
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, p)
        global _lock_cache
        with _LOCK:
            _lock_cache = (os.path.getmtime(p), data)
    except Exception:  # noqa: BLE001
        pass
    try:
        from ttrade import eventlog

        eventlog.emit(
            "system",
            f"账户交易权限{'已锁定' if locked else '已解锁'} · 账户={key} · 操作={by}")
    except Exception:  # noqa: BLE001
        pass
