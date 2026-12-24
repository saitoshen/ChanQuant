# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置（Windows / macOS 通用）。

用法（在项目根目录执行）：

    python build.py                       # 推荐，自动装依赖 + 生成图标 + 打包 + 打包成 zip
    pyinstaller packaging/ChanQuant.spec  # 直接调用，跳过前置步骤

为什么用「目录模式」（onedir）而不是单文件（onefile）：

1. 单文件模式每次启动都要把 ~250MB 内容解包到临时目录，冷启动要 5~10 秒；
   目录模式直接运行，1~2 秒进界面。
2. 32MB 的 CSV 数据每次都被重复解包，纯属浪费。
3. macOS 的 `.app` 本身就是目录结构，单文件没有意义。

产物：
    dist/ChanQuant/            Windows：双击 ChanQuant.exe
    dist/ChanQuant.app         macOS：拖进 /Applications
"""

import importlib.util
import os
import sys

from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs

# SPECPATH 是 PyInstaller 注入的、本 spec 文件所在目录
HERE = SPECPATH
ROOT = os.path.abspath(os.path.join(HERE, ".."))
PACK = HERE

APP_NAME = "ChanQuant"
BUNDLE_ID = "com.chanquant.app"
# 版本号必须和要打的 tag 对齐：v1.0.1 的包里这里还写着 1.0.0，
# 装完在「关于」里看到的版本是错的。发版前记得同步改这里。
VERSION = "4.1.12"

ICON = os.path.join(PACK, "icon.ico" if sys.platform == "win32" else "icon.icns")
if not os.path.exists(ICON):
    ICON = os.path.join(PACK, "icon.png")

# 行情数据随包分发，开箱即用（约 32MB：34 只美股 + 94 个期货品种）
# data_futures_aux 是从真实合约/期权聚合出的期限结构与波动率摘要（约 40MB），
# 展期因子和期权因子只依赖它；原始明细 data_contracts（130MB）与
# data_options_raw（1GB+）不打包 —— 它们能用 download_aux.py 重新生成。
DATAS = []
BINARIES = []
for sub in ("data", "data_futures", "data_futures_aux"):
    src = os.path.join(ROOT, sub)
    if os.path.isdir(src):
        DATAS.append((src, sub))

# 天勤轻量库（约 270MB）：主连 5m / 1h / 日线 + 真实合约日线 + 换月表。
# 完整库 11GB（多出 8.4GB 的真实合约分钟明细）不可能打进包，用户按需下载；
# 读取侧 `tqstore.db_path()` 优先完整库、没有再退到这个。
# 文件不存在就不加 —— 没跑过 make_lite_db.py 的本地构建照样能出包，只是没有分钟数据。
LITE_DB = os.path.join(ROOT, "data_tq", "tq_lite.duckdb")
if os.path.isfile(LITE_DB):
    DATAS.append((LITE_DB, "data_tq"))

# 宏观库（14MB / 23 个指标 / 7.8 万行，2003 起）：**这个入库了**（见 .gitignore
# 里的 `!data_tq/edb.duckdb`），所以 CI 上 checkout 下来就有，安装包也带得上。
# 不带它的后果很具体：宏观因子（美元指数 / 离岸人民币 / 美债实际利率 / PMI…）
# 在新装机器上全是 NaN，会被 `factor_matrix` 静默剔除 —— 参与打分的票数比
# 开发机少几票，信号就翻到另一边去（2026-11-17 两条 IM 策略就是这么来的）。
EDB_DB = os.path.join(ROOT, "data_tq", "edb.duckdb")
if os.path.isfile(EDB_DB):
    DATAS.append((EDB_DB, "data_tq"))

# xgboost 的原生库是 ctypes 在**运行时**按路径找的（xgboost/libpath.py 里
# 第一个候选就是 <包目录>/lib），PyInstaller 的静态分析看不到，也不会自动收集。
# 少了它打包后 `import xgboost` 直接抛 XGBoostLibraryNotFound，界面上模型下拉
# 会静默少一项 —— 自检里「机器学习模型依赖」那一项就是专门守这个的。
DATAS += collect_data_files("xgboost", includes=["lib/*", "VERSION"])

# 窗口图标。exe 自己的图标是 PyInstaller 从 icon.ico 嵌进去的，但**窗口**图标
# 要运行时用 QIcon 显式设置（见 gui/app.py 的 app_icon），所以 png 得进包 ——
# 少了它，打包版任务栏上是 PyInstaller 的默认图标，而源码运行反而是对的
ICON_PNG = os.path.join(PACK, "icon.png")
if os.path.isfile(ICON_PNG):
    DATAS.append((ICON_PNG, "packaging"))

# 技能包（`ttrade/skillpacks/<name>/SKILL.md`）。运行时是 `os.listdir` 扫出来的，
# PyInstaller 的静态分析看不到 —— 不显式打进去，打包版的技能列表就是空的，
# 而源码运行反而是对的。用户自己加的技能在用户目录，不在这里。
SKILLPACKS = os.path.join(ROOT, "ttrade", "skillpacks")
if os.path.isdir(SKILLPACKS):
    DATAS.append((SKILLPACKS, os.path.join("ttrade", "skillpacks")))

# EDB 指标清单。243 个数字 ID → 中文名 / 品种 / 分类的映射，运行时用
# `open()` 读，PyInstaller 扫不到。少了它基本面下载直接抛 FileNotFoundError，
# 而源码运行反而是好的 —— 和技能包是同一类坑。
EDB_JSON = os.path.join(ROOT, "ttrade", "edb_indicators.json")
if os.path.isfile(EDB_JSON):
    DATAS.append((EDB_JSON, "ttrade"))

# CTP 客户端是**可选**的：装了就把运行时一起打进去，没装就跳过 —— 不能因为
# 「这个平台没有这个包」让整个构建失败。运行时 `ttrade.ctp_client` 用 try/except
# 导入，缺了只影响 CTP 那一块，自检会照实报「未安装」。
#
# 2026-11-23 起 **macOS 也有 CTP 了**：pypi 上 6.7.0.9 那份发了 macosx 轮子
# （6.7.11.0 没有），CI 在 macOS 上钉的就是它。macOS 的轮子是 SWIG 结构，
# 和 Windows 的「单个 .pyd」不一样：
#
#     openctp_ctp/_thosttraderapi.so              ← 依赖写死
#     openctp_ctp/libthosttraderapi_se.dylib         @loader_path/libthosttraderapi_se.dylib
#     openctp_ctp/_thostmduserapi.so
#     openctp_ctp/libthostmduserapi_se.dylib
#
# 两者必须待在**同一个相对目录**里，所以 .so / .dylib 交给
# `collect_dynamic_libs`（它按包内相对路径落位）。要是图省事只丢进 `_internal/`
# 根目录，`@loader_path` 就指向错地方了，症状是启动时
# `Library not loaded: @loader_path/libthosttraderapi_se.dylib` —— 而 import
# 是被 try/except 包着的，界面上只会安静地显示「CTP 不可用」。
try:
    import openctp_ctp  # noqa: F401

    DATAS += collect_data_files("openctp_ctp")
    if sys.platform != "win32":
        # Windows 那边是一个 .pyd（分析器顺着 hiddenimports 就收了），
        # 不需要也不该走这条 —— 已经验证过的 Windows 打包流程别动。
        BINARIES += collect_dynamic_libs("openctp_ctp")
    HIDDEN_CTP = ["openctp_ctp", "openctp_ctp.thostmduserapi",
                  "openctp_ctp.thosttraderapi"]
    if sys.platform != "win32":
        # SWIG 的 wrapper 里是 `from . import _thosttraderapi`。只列 wrapper
        # 不够：扩展模块名带下划线前缀，静态分析有时认不出来，漏了就是
        # 「包里只有 .py、没有 .so」。Windows 的轮子不是这个结构，不列。
        HIDDEN_CTP += ["openctp_ctp._thostmduserapi",
                       "openctp_ctp._thosttraderapi"]
except Exception:  # noqa: BLE001 - 没装 / DLL 加载失败都走这里
    HIDDEN_CTP = []

# 两套 vendored CTP 运行时，规则一样：
#
# - `vendor/rohon_ctp/`：融航资管中台的替换 dll + openctp-ctp 6.7.2.8；
# - `vendor/ctp651/`：openctp-ctp **6.5.1.7** + **官方 6.5.1 dll**（评测包自带的
#   那份）。中信期货评测柜台是 6.5.1，用系统那份 6.7.2 连它认证请求不回包，
#   界面只会显示「登录超时（20 秒）」（2026-12-14 实测）。
#
# 两套都由 `ttrade/ctp_channel.py` 用 importlib 按独立顶层名加载，和系统那份
# openctp-ctp 互不覆盖；pyd 导入的是带内容哈希的 dll 名，所以可以同进程共存。
#
# **坑在 ABI**：.pyd 是按构建 Python 的大版本编的（cp314 依赖 python314.dll），
# 跨版本加载一律 `DLL load failed`。CI 与开发机现在都是 3.14，但带哪一份仍按
# 当前解释器判断 —— 各目录的 `_abi.txt` 记着它是给谁编的。
#
# 对不上就**不带**：宁可发布包里那个通道显示「不可用」，也不能塞一个注定加载
# 失败的 pyd —— 那种包的症状是「点连接直接闪退」，比少个功能糟得多。
BUILD_ABI = f"cp{sys.version_info.major}{sys.version_info.minor}"


def _add_vendor(sub: str, label: str) -> None:
    d = os.path.join(ROOT, "vendor", sub)
    if not os.path.isdir(d):
        print(f"[spec] 没有 vendor/{sub}，{label}通道不可用")
        return
    try:
        with open(os.path.join(d, "_abi.txt"), encoding="utf-8") as fh:
            abi = fh.read().strip()
    except OSError:
        abi = ""
    if abi == BUILD_ABI:
        DATAS.append((d, f"vendor/{sub}"))
        print(f"[spec] {label}运行时 {abi} 已打入")
    else:
        print(f"[spec] 跳过{label}运行时：vendor 是 {abi or '未知'}，"
              f"本次构建是 {BUILD_ABI}（发布包里{label}通道会显示不可用）")


_add_vendor("rohon_ctp", "融航")
_add_vendor("ctp651", "CTP 6.5.1")


HIDDEN_ROHON = []

# 动态导入的模块，静态分析扫不到，必须显式声明
HIDDEN = [
    "matplotlib.backends.backend_qtagg",
    "matplotlib.backends.backend_agg",
    "ttrade.paths",
    "ttrade.selftest",
    # 合规四件套（2026-12-14，《期货程序化交易系统功能测试指引》）：
    #   eventlog  四类事件日志    riskguard 阈值可配 + 滑动窗口预警
    #   order_guard 指令校验/账户锁 audit     穿透式登录留痕
    # 都是**函数内** import（CTP 回调那条路径上才加载），漏了打包版会静静地
    # 记不住日志、也拒绝不了错单 —— 自检扫不到这类静默缺失，所以显式列上。
    "ttrade.eventlog",
    "ttrade.riskguard",
    "ttrade.order_guard",
    "ttrade.audit",
    "ttrade.daylimit",
    "ttrade.orderbook",
    # 界面卡顿取证（2026-12-14，`CHANQUANT_LAGDBG=1` 才生效）。主窗口 `main()` 里
    # 是**函数内**的 `from ttrade import uitrace`：漏了的话，打包版开了开关也不写
    # 一行日志，看着像「开关没生效」，其实模块根本没进包。
    "ttrade.uitrace",
    # 崩溃取证：`launcher.run()` 里是**函数内**的 `from ttrade import crashlog`。
    # 静态分析其实扫得到（PyInstaller 读的是字节码，不分作用域），但这份名单
    # 的用途就是「别指望分析器猜」，缺了它的后果是打包版静静地没有取证。
    "ttrade.crashlog",
    # 因子策略的机器学习部分：模型按字符串动态 build()，PyInstaller 扫不到。
    # sklearn 的这几处是 GPR 的实际入口，缺了会在运行时报 ImportError。
    # 注意：别照抄网上抄来的 scipy.special._cdflib —— scipy 1.18 里已经没这个模块，
    # 写进 hiddenimports 只会得到一行 "Hidden import not found" 警告。
    # 真正的验收标准是打包后跑 --selftest，里面有一项专门 import 四个模型。
    "lightgbm",
    "xgboost",
    "sklearn.gaussian_process",
    "sklearn.gaussian_process.kernels",
    "sklearn.metrics.pairwise",
    "sklearn.utils._typedefs",
    "sklearn.utils._heap",
    "sklearn.utils._sorting",
    "sklearn.utils._vector_sentinel",
    # 天勤行情与交易。tqsdk 里有一堆按字符串动态 import 的模块（行情解压、
    # 账户类型、下单任务），静态扫描扫不全，所以把用到的子包整体带上。
    "tqsdk",
    "tqsdk.tools",
    "tqsdk.tools.downloader",
    "tqsdk.tradeable",
    "tqsdk.lib",
    "tqsdk.algorithm",
    "duckdb",
    # 天勤行情走 websocket，用 asyncio + aiohttp；缺了会在运行时才炸
    "aiohttp",
    "websockets",
    "ttrade.tqfetch",
    "ttrade.tqdata",
    "ttrade.tqstore",
    "ttrade.tqsdk_symbols",
    "ttrade.tqlive",
    "gui.live",
    "gui.trade_page",
    # Agent 的升级权限：`agent_fs` 只在函数里 import（默认权限下根本用不到），
    # 打包时要是漏了，用户勾上那个开关之后每一次文件动作都会 ImportError
    "ttrade.agent_fs",
    # 平台手册同理：只有 Agent 查手册时才 import，漏了就是「点了手册没反应」
    "ttrade.factor_manual",
    # 附件：也是点「附件」按钮时才 import，漏了就是「加图片没反应」
    "ttrade.attachments",
    "gui.data_page",
    # 结果视图与离线回放：组合页双击一条策略、Agent 发起 backtest 都走这两个。
    # 静态分析本来扫得到，但它们是最近才拆出来的模块，列在这里免得以后挪成
    # 函数内 import 时忘了补 —— 那时表现是「双击策略没反应」
    "gui.result_view",
    # 回测区间选择器：研究页和组合页共用，漏了就是**启动即崩**（顶层 import）
    "gui.range_picker",
    # 组合工作区：分页工具条 + 资金分配（成本 / 占用 / ERC 配权）。
    # 和上面同一条理由 —— 这几块是这次新拆的模块，显式列出来
    "gui.workspace_bar",
    "ttrade.workspace_store",
    "ttrade.portfolio_plan",
    # 策略验证页：在 `_build_ui` 里函数内 import（页面栈按顺序建，顶层 import 会
    # 变成环）。PyInstaller 的静态分析看不到函数内 import，漏了就是**启动即崩**
    # —— 建窗口时 ImportError，自检那一步会红，而且报错还看不出是打包的问题
    "gui.verify_page",
    "ttrade.verify",
    # Skills 管理窗口：点「Skills」按钮时才 import，漏了就是点了没反应
    "gui.skills_dialog",
    "ttrade.skillpacks",
    "ttrade.replay",
    # 截面实盘决策（父级一篮子算权重、腿槽位下单）。虽然是 strategy_runner
    # 顶层 import、静态分析收得到，这里仍然显式列一份：打包后自检会直接
    # `from ttrade import cross_live`，漏了就是一条没有明细的 ImportError
    "ttrade.cross_live",
    "ttrade.cross_ml",
    # 实盘数据就绪检查：日线 / 展期 / IV 的补数链路全是函数内 import
    # （没网 / 没 token 时也照样能启动），静态分析扫不到。漏了的表现是
    # 实盘发现数据旧了想补时抛 ImportError，策略静默用旧快照
    "ttrade.live_data",
    "ttrade.updater",
    "ttrade.tqcurve",
    "ttrade.optfetch",
    "ttrade.optstore",
    "ttrade.options",
    "ttrade.auxdata",
    # 能力包注册表：`ttrade.skills` 里的每个模块靠 `__init__` 显式 import 完成
    # 注册。PyInstaller 静态扫描看不到「import 了但没被引用」，漏一个包就是
    # 界面上那几个动作静默消失（模型给了动作块，平台回「没有这个动作」）
    "ttrade.skills",
    "ttrade.skills.base",
    "ttrade.skills.data",
    "ttrade.skills.manual",
    "ttrade.skills.doc",
    "ttrade.skills.factor",
    "ttrade.skills.strategy",
    "ttrade.skills.trade",
    "ttrade.skills.fs",
    # 附件资源化与导出
    "ttrade.session_files",
    "ttrade.docgen",
    "ttrade.render",
    # 文档解析/写入的引擎。openpyxl 被 pandas 按字符串动态 import，
    # pypdf 只在函数里 import，两个都扫不到
    "openpyxl",
    "openpyxl.cell._writer",
    "pypdf",
    # Tushare（期货 / 美股 / A 股日线）。只有 `ttrade/futures.py:get_pro()` 里
    # 一处**函数内** import —— 惰性建 pro 客户端，免得没配 token 也去连网。
    #
    # 实测结论（v2.6.19 的发布包解开 PYZ 查过）：**它其实在包里**，57 个子模块，
    # lxml / tqdm / simplejson / websocket / bs4 也都在。原因是 PyInstaller 6 的
    # AST 扫描会进函数体（`_Visitor.visit_FunctionDef` 设 `_in_def` 后照样
    # `generic_visit`），只是把边标成 `function=True`，**不是看不到**。
    # 所以网上「函数内 import 必须写 hiddenimports」的说法在 PyInstaller 6 上不成立。
    #
    # 那为什么还列在这里：**防回归**。哪天 get_pro() 改成
    # `importlib.import_module("tushare")`，或者包一层字符串映射，静态分析就真
    # 看不见了，而表现是「打包版一点更新日线就 ImportError、源码运行却正常」。
    # 真正的验收是打包后 `--selftest` 里那条「Tushare 客户端」。
    "tushare",
    "tushare.pro",
    "tushare.pro.client",
    "tushare.pro.data_pro",
    "tushare.util.formula",
    # six：**v2.6.19 就是栽在这个上**。tushare 自己声明的依赖里没有 six，但
    # `tushare/futures/intlfutures.py` 第 12 行是顶层 `import six`，而
    # `import tushare` 会连带加载它（`tushare/__init__.py` 里
    # `from tushare.futures import ...`）。CI 环境没装 six ⇒ 静态分析找不到 ⇒
    # 打包版一点「更新国内期货」就 ModuleNotFoundError；源码环境因为 six 常被
    # 别的包顺带装上，本地复现不出来。requirements.txt 里已经补了 six==1.17.0，
    # 这一行是第二道保险（自检里也会 import 它）。
    "six",
    # CTP 客户端。只在装了 openctp-ctp 的平台上有（Windows），没装就是空列表
    "ttrade.ctp_client",
    # 交易页选到 CTP 账户时才会 import（`gui.live._hub_of` 里函数内导入），
    # 静态分析看不到，漏了就是「一切到 CTP 账户就崩」
    "ttrade.ctp_live",
    # 融航账户同理：`ttrade.ctp_live.RohonHub` 的五个方法里才 import
    # `ttrade.rohon_client`（延迟导入，为了没装 vnpy_rohon 时也能正常启动），
    # 漏了这一项 ⇒ 打包版一勾融航账户就 ModuleNotFoundError
    "ttrade.rohon_client",
    # A 股选股 / 股票库下载：都是按钮回调里才 import 的
    "gui.stock_picker",
    "ttrade.stockpick",
    "ttrade.stockdl",
] + HIDDEN_CTP + HIDDEN_ROHON

# 用不到的重量级依赖，剔掉能省 100MB 以上
EXCLUDES = [
    # 其他 GUI 框架
    "tkinter", "_tkinter",
    "PyQt5", "PyQt6", "PySide2", "shiboken2",
    # 科学计算里本项目没用到的
    # 注意：scipy **不能**剔 —— sklearn（GPR）和 lightgbm/xgboost 都硬依赖它。
    # 早期版本这里写着 scipy，那时还没有因子功能，剔掉是省了 80MB；
    # 现在剔了会直接 ImportError，打包后自检会红。
    "sympy", "numba", "mplfinance",
    # 开发工具
    "IPython", "jupyter", "jupyter_core", "notebook", "nbconvert", "nbformat",
    "pytest", "sphinx", "docutils", "setuptools", "pip",
    # vnpy 框架本身：我们只借 vnpy_rohon.api 那一层驱动，从不 import vnpy。
    # 但它必须**显式排除**，因为 `vnpy_rohon/gateway/` 里有 `import vnpy`
    # （PyInstaller 静态扫到就会想收），而 vnpy 4.5 把 pyside6 钉在 6.8.2.1 ——
    # 真被收进包里，运行期就会加载到另一份 Qt，界面直接崩。构建机上一般
    # 也装不了 vnpy（我们要的就是这样），这行是给「万一有人装了」兜底。
    "vnpy",
    # PySide6 里没碰到的子模块（Qt 绑定层，剔掉不影响 Qt6 底层 DLL）
    "PySide6.QtWebEngineCore", "PySide6.QtWebEngineWidgets", "PySide6.QtWebEngineQuick",
    "PySide6.QtWebChannel", "PySide6.QtWebSockets", "PySide6.QtWebView",
    "PySide6.QtQuick", "PySide6.QtQuick3D", "PySide6.QtQuickWidgets", "PySide6.QtQml",
    "PySide6.Qt3DCore", "PySide6.Qt3DRender", "PySide6.Qt3DInput", "PySide6.Qt3DLogic",
    "PySide6.Qt3DAnimation", "PySide6.Qt3DExtras",
    "PySide6.QtMultimedia", "PySide6.QtMultimediaWidgets", "PySide6.QtSpatialAudio",
    "PySide6.QtCharts", "PySide6.QtDataVisualization", "PySide6.QtGraphs",
    "PySide6.QtPdf", "PySide6.QtPdfWidgets",
    "PySide6.QtDesigner", "PySide6.QtHelp", "PySide6.QtUiTools",
    "PySide6.QtSql", "PySide6.QtTest",
    "PySide6.QtBluetooth", "PySide6.QtNfc", "PySide6.QtPositioning", "PySide6.QtSensors",
    "PySide6.QtSerialPort", "PySide6.QtSerialBus", "PySide6.QtCanBus",
    "PySide6.QtNetworkAuth", "PySide6.QtRemoteObjects", "PySide6.QtScxml",
    "PySide6.QtStateMachine", "PySide6.QtTextToSpeech", "PySide6.QtHttpServer",
]

a = Analysis(
    [os.path.join(ROOT, "launcher.py")],
    pathex=[ROOT],
    binaries=BINARIES,
    datas=DATAS,
    hiddenimports=HIDDEN,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=EXCLUDES,
    noarchive=False,
    optimize=0,
    # 平台手册（`factor_manual` / `library_docs`）靠 `inspect.getsource()` 现取
    # 源码：改了实现手册自动跟着变，不用手抄。但 PYZ 里只有字节码，打包后
    # getsource 一律返回空串 —— 手册退化成一堆空代码块，界面上完全看不出来，
    # 模型照着学就是一片空白，Agent 写的因子还会调用根本没定义的原语。
    # 所以这两个包要**连源码一起**收进包。v1.5.0 的 CI 就是栽在这里：
    # 手册 33611 字符 → 17639，自检的「交易Agent 页」一项直接红。
    module_collection_mode={"ttrade": "pyz+py", "gui": "pyz+py"},
)

pyz = PYZ(a.pure)

exe_kwargs = dict(
    name=APP_NAME,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,              # 桌面程序，不要黑框
    disable_windowed_traceback=False,
    icon=ICON,
)
if sys.platform == "darwin":
    exe_kwargs.update(
        argv_emulation=False,
        target_arch=None,        # None = 跟随构建机架构；要 universal2 需两套 Python
        codesign_identity=None,  # None = ad-hoc 签名，本机可运行
        entitlements_file=None,
    )

exe = EXE(pyz, a.scripts, [], exclude_binaries=True, **exe_kwargs)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name=APP_NAME,
)

if sys.platform == "darwin":
    app = BUNDLE(
        coll,
        name=f"{APP_NAME}.app",
        icon=ICON,
        bundle_identifier=BUNDLE_ID,
        info_plist={
            "CFBundleDisplayName": "ChanQuant 禅量",
            "CFBundleName": APP_NAME,
            "CFBundleShortVersionString": VERSION,
            "CFBundleVersion": VERSION,
            "NSHighResolutionCapable": True,
            "NSRequiresAquaSystemAppearance": False,
            # PySide6 6.12 的 macOS 轮子是 macosx_14_0_universal2，
            # 写 11.0 会让系统误以为能在更老的机器上跑，实际会直接崩
            "LSMinimumSystemVersion": "14.0",
            "LSApplicationCategoryType": "public.app-category.finance",
            "LSBackgroundOnly": False,
        },
    )
