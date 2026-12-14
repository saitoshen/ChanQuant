"""CTP API 通道：标准 CTP 与融航，**两套可以同时在同一个进程里活着**。

## 为什么要有这个模块

融航资管中台提供了一套「CTP 兼容」的替换 dll（`thosttraderapi_se.dll`，
约 218 KB，配 `RohonBaseV64.dll` + VC2010 运行时）。把它塞进 openctp-ctp 的
`openctp_ctp.libs`，就能用现成的 CTP 接口连融航，不需要 `vnpy_rohon`。

这条路有两条**实测**出来的硬约束（2026-11-19，本机）：

1. **pyd 版本必须和 dll 的 API 版本对齐**。
   `openctp-ctp 6.7.11` 的 pyd 配融航 6.7.2 的 dll 会
   `DLL load failed — 找不到指定的程序`（ERROR_PROC_NOT_FOUND），
   因为 6.7.11 要的导出符号融航没有。所以融航这份固定用 **6.7.2.8**。

2. **融航 dll 只能连融航中台**。
   拿它去连 SimNow 的 `tcp://182.254.243.31:30001` 会直接
   `0xC0000005`（访问违例）崩掉，连一个回调都进不去。所以**绝不能
   全局替换 site-packages 里的 dll** —— 那会把普通 CTP 账户一连就带崩，
   整个界面连同所有在跑的策略一起死。

## 两套能不能同进程？（2026-11-23 改判：能）

原来这里写着「两套库不能同进程共存，同进程建两套 API 都 exit 139」，
并据此做了**进程级互斥**（一绑一个通道再要另一个就抛 `ChannelError`）。

2026-11-23 用 `_probe_dll.py` 分四阶段重测，结论反过来了：

| 阶段 | 内容 | 结果 |
|---|---|---|
| A | 只用标准那套建 trader+md、`Init`、线程跑、`Release` | 正常 |
| B | 只用融航那套，同上 | 正常 |
| C | 两套同时建 4 个 api 对象（`a is b` → False） | 正常 |
| D | 两套**同时 `Init`**，四条会话线程同跑 3 秒再全 `Release` | **无段错误** |

原因在目录里看得见：融航那份 dll 是**改过名的** ——
`openctp_ctp.libs/thosttraderapi_se-5906db0c....dll`（delvewheel 的哈希后缀，
它存在的唯一目的就是避免同名 dll 冲突），而且以独立顶层包名
`rohon_openctp_ctp` 加载，不和系统 `openctp_ctp` 抢模块名。
早先那次 exit 139 来自「把融航替换 dll **覆盖**进 site-packages」的装法，
那种装法确实只能二选一。

所以现在的契约是：**`load()` 每个通道各返回一套，互不影响、可同时持有**。
真正要小心的不是 dll，而是**别用模块级全局存这两套**（后绑的会把先绑的
覆盖掉，另一个客户端的请求结构体就用错了 dll）—— 见 `ctp_client` 里
`TraderClient._td` / `MdClient._md` 为什么是实例属性。

## 融航其实有行情

替换包里只给了 trader 的 dll，但**融航的行情前置就是标准 CTP md 服务**：
vendor 里那份 6.7.2 的 `thostmduserapi_se` 连 `124.160.66.120:41253`
能连上、能登录（交易日 20261119）、能订阅（2026-11-19 实测）。所以不用
向融航另要 md dll，也不需要天勤兜行情。

此前记的「标准 md 连融航行情口 `0xC0000005` 崩溃」是**探测脚本自己的错**：
`api.RegisterSpi(Spi(api))` 传的是临时对象，CPython 当场回收，CTP 侧拿到
悬空指针就崩。SPI 必须被变量持有 —— 正式代码里是 `MdClient._spi`。
"""

from __future__ import annotations

import importlib.util
import os
import sys
import threading

#: 通道名 → 说明。界面和日志里用它讲话
CHANNELS = {
    "ctp": "标准 CTP（openctp-ctp，跟随系统装的版本）",
    "rohon": "融航资管中台（CTP 兼容 dll，固定 openctp-ctp 6.7.2.8）",
    "ctp651": "CTP 6.5.1（中信期货评测等 6.5.1 柜台，vendored 6.5.1.7）",
}

#: 通道 → (vendor 子目录名, 独立顶层包名)。
#:
#: 同一进程可以同时装多套：pyd 里导入的是**带内容哈希的 dll 名**（delvewheel
#: 打的补丁，如 `thosttraderapi_se-774ca2f3….dll`），不同版本 pyd 的哈希不同，
#: 所以 6.7.2.8 / 6.5.1.7 / 融航三套互不抢符号（2026-12-14 实测两套同进程）。
_VENDORED = {
    "rohon": ("rohon_ctp", "rohon_openctp_ctp"),
    "ctp651": ("ctp651", "ctp651_openctp_ctp"),
}

_LOCK = threading.Lock()
_BOUND = ""          # 最后**加载过**的通道（只用于显示；不再是互斥锁，见 `load()`）
_MODULES: dict[str, tuple] = {}


class ChannelError(RuntimeError):
    """通道不可用（没装 / dll 加载失败 / ABI 不匹配）。

    2026-11-23 起**不再**因为「已经加载了另一个通道」而抛 —— 两套可以同时活着。
    """


def vendor_dir(kind: str = "rohon") -> str:
    """vendored 运行时的目录（源码运行与 PyInstaller 打包两种情况）。

    `kind` 认 `_VENDORED` 的键；缺省给融航那份 —— 老调用点都是按它写的。
    """
    sub = _VENDORED.get(kind, _VENDORED["rohon"])[0]
    base = getattr(sys, "_MEIPASS", None)
    if base:
        packed = os.path.join(base, "vendor", sub)
        if os.path.isdir(packed):
            return packed
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(root, "vendor", sub)


def bound() -> str:
    """当前进程绑定的通道（空串 = 还没绑）。"""
    return _BOUND


def available(kind: str) -> tuple[bool, str]:
    """能不能用这个通道。返回 (可用, 不能用时的原因)。只看文件，不加载 dll。"""
    if kind == "ctp":
        try:
            import importlib.util as _u

            if _u.find_spec("openctp_ctp") is None:
                return False, "没装 openctp-ctp（pip install openctp-ctp）"
            return True, ""
        except Exception as exc:  # noqa: BLE001
            return False, f"{type(exc).__name__}: {exc}"
    if kind in _VENDORED:
        pkg = os.path.join(vendor_dir(kind), "openctp_ctp", "__init__.py")
        if not os.path.isfile(pkg):
            return False, f"没有 {kind} 的 CTP 运行时（缺 {pkg}）"
        libs = os.path.join(vendor_dir(kind), "openctp_ctp.libs")
        if not os.path.isdir(libs):
            return False, f"没有 {kind} 的 DLL 目录（缺 {libs}）"
        # 🔴 vendor 里装的是 Windows 的 .pyd + .dll（融航中台只给 Windows 客户端）。
        # `available()` 只数文件存不存在，而 macOS / Linux 上这些文件**一个不少**
        # ——所以上面两条检查照样通过，真正炸的地方在 `_load_vendored()`：
        # import 一个 PE 文件，报的是 `No module named 'openctp_ctp'` 这种
        # 完全看不出原因的话（2026-11-23 CI：macOS x64 的自检就是这么红的）。
        # 平台不对必须在这里就刹住，报人话。
        if not sys.platform.startswith("win"):
            return False, (
                f"{kind} 的 CTP 运行时是 Windows 版（.pyd），当前平台 "
                f"{sys.platform} 加载不了 —— 只有 Windows 发布包带这个通道")
        # ABI 必须对得上。vendor 里的 .pyd 是按某个 Python 大版本编的
        # （cp314 依赖 python314.dll），跨版本只会得到一句
        # `DLL load failed while importing _thosttraderapi`，看不出所以然
        cur = f"cp{sys.version_info.major}{sys.version_info.minor}"
        try:
            with open(os.path.join(vendor_dir(kind), "_abi.txt"), encoding="utf-8") as fh:
                want = fh.read().strip()
        except OSError:
            want = ""
        if want and want != cur:
            return False, (
                f"{kind} 运行时是按 {want} 编的，当前解释器是 {cur}，"
                f"直接加载会报 DLL load failed。\n"
                f"换一份 {cur} 的 openctp-ctp wheel 解到 "
                f"vendor/{_VENDORED[kind][0]}/，或者用 {want} 的解释器启动")
        return True, ""
    return False, f"未知通道 {kind!r}"


def _load_vendored(kind: str = "rohon"):
    """加载 vendored 的 openctp-ctp（顶层名与系统包不同，互不覆盖）。

    `rohon` = 6.7.2.8 + 融航替换 dll；`ctp651` = 6.5.1.7 + **官方 6.5.1 dll**
    （`openctp_ctp.libs` 里那份已换成评测包自带的，见该目录 `_bak_openctp/`）。
    """
    name = _VENDORED.get(kind, _VENDORED["rohon"])[1]
    d = os.path.join(vendor_dir(kind), "openctp_ctp")
    if name in sys.modules:
        m = sys.modules[name]
        return m.mdapi, m.tdapi
    spec = importlib.util.spec_from_file_location(
        name, os.path.join(d, "__init__.py"), submodule_search_locations=[d])
    if spec is None or spec.loader is None:
        raise ChannelError(f"加载不了融航运行时：{d}")
    m = importlib.util.module_from_spec(spec)
    # 必须先放进 sys.modules：包内是相对导入（`from . import thosttraderapi`），
    # 不放进去会在 exec 时报 "attempted relative import with no known parent"
    sys.modules[name] = m
    try:
        spec.loader.exec_module(m)
    except Exception:
        sys.modules.pop(name, None)
        raise
    return m.mdapi, m.tdapi


def load(kind: str = "ctp"):
    """返回这个通道的 `(mdapi, tdapi)`。**两个通道可以同时持有**。

    🔴 2026-11-23 起不再互斥（原来是「一绑一个，另一个直接抛」）。
    依据是 `_probe_dll.py` 的实测：标准 6.7.11 与融航 6.7.2.3 两套 dll
    可以同进程各自建 API、同时 `Init`、线程同跑，无段错误。
    机制上的原因：融航那份 dll 是改名后的（`thosttraderapi_se-5906db0c….dll`），
    且以独立顶层包名 `rohon_openctp_ctp` 加载，两套不共享任何模块/符号。

    ⚠️ 拿到之后**别塞进模块级全局**：两个客户端同时活着时，后绑的会把先绑的
    覆盖掉，另一个客户端的 `CThostFtdcXxxField()` 就会用错 dll 的结构体布局。
    正确用法见 `ctp_client.TraderClient._td` / `MdClient._md`（实例属性）。
    """
    global _BOUND
    kind = (kind or "ctp").strip().lower()
    with _LOCK:
        hit = _MODULES.get(kind)
        if hit is not None:
            _BOUND = kind
            return hit
        if kind == "ctp":
            from openctp_ctp import thostmduserapi as mdapi
            from openctp_ctp import thosttraderapi as tdapi
        elif kind in _VENDORED:
            mdapi, tdapi = _load_vendored(kind)
        else:
            raise ChannelError(
                f"未知通道 {kind!r}（只认 {' / '.join(CHANNELS)}）")
        _MODULES[kind] = (mdapi, tdapi)
        _BOUND = kind
        return mdapi, tdapi


def loaded_kinds() -> list[str]:
    """已经躺进这个进程的通道（诊断用）。"""
    with _LOCK:
        return list(_MODULES)


def reset_for_test() -> None:
    """把缓存清掉。**只给自测用** —— dll 已经进进程了，这个清不掉。"""
    global _BOUND
    with _LOCK:
        _BOUND = ""
        _MODULES.clear()
