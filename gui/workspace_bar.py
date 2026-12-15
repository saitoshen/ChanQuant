"""组合工作区的工具条与分配预览框。

拆成单独一个模块，不是因为它大，是因为 `portfolio_page.py` 已经两千多行，
再往里塞两个对话框，改一次要在里面翻半天。这里只放**纯界面**：不读盘、不算
分配、不碰引擎 —— 那些都在 `ttrade/workspace_store.py` 和 `portfolio_plan.py`。

## 工具条长什么样

**两行**（2026-11-18 改：原来挤一行）：

```
 默认组合 │ 短线策略 │ [新建] [工作区管理 ▾]        27 条 · 本金合计 143.4 万
 总资金 [100.0 万]  分配方式 [资金等权 ▾]  校准 [按分配额 ▾]
 调整 [本金归位… ▾]  [量一下占用] [分配预览]
```

`工作区管理` 是 2026-12-14 用户要求的**下拉菜单**，原来平铺的
「改名 / 删除工作区 / 导入 / 导出」四个按钮全收进去，另外补上「打开 / 保存」：

```
 打开工作区…      ← 载入 .cqw 并切到包里那个工作区
 保存当前工作区…  ← 只存这一个（导出存全部）
 ─────────────
 导入工作区…      ← 合并进本地，仍停在当前分页
 导出全部工作区…
 ─────────────
 关闭工作区       ← 停这一页的运行，配置不动（2026-12-14 用户要求）
 ─────────────
 改名…
 删除工作区…
```

「关闭」和「删除」必须分开摆：关闭只停运行（撤在途单、保留理论仓与账本，
配置一个字不改），删除才是把这一页从文件里抹掉。两者都叫「关闭/删除工作区」，
不隔开的话点错的代价差一个数量级。

收进菜单不只是"少几个按钮"：这四个按钮原先占了第一行近 200px，页签一多
就冒滚动箭头（见下面「分两行」那段）。现在是**一个**按钮的宽度，页签多出
三倍空间。「打开 / 保存」是这次新加的 —— 以前只有「导入 / 导出全部」，
想单独备份一个工作区得先导出全部再手动删别的分页。

分两行不是审美问题：一行放这么多控件，总宽会超出卡片可用宽度，Qt 就把**每个
控件都按比例压窄** —— 实测页签从 237px 压到 123px（直接冒出左右滚动箭头，
第二个工作区看不见），「＋」从 42px 压到 30px（文字被内边距吃光，渲染成一个
**空框**）。分两行之后每行都有富余，页签和按钮都按自己的尺寸显示。

第一行是「哪个工作区」（分页 + 新建 + 工作区管理），第二行是「这个工作区的
钱怎么分」。两件事本来就不该混在一起看。

分页只是**视图**：切分页不改变任何正在跑的东西，运行按账户合并（见
`workspace_store` 的模块注释）。所以切页签之后不需要重启连接。
"""

from __future__ import annotations

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QAction, QColor, QPainter
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMenu,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTabBar,
    QVBoxLayout,
    QWidget,
)

from ttrade import portfolio_plan as PL

C_TEXT = "#1f2937"
C_MUTED = "#6b7280"
C_WARN = "#b45309"
C_BAD = "#dc2626"


class _HintLabel(QLabel):
    """一行提示，放不下就用省略号截断，完整内容进 tooltip。

    这一行里它排在页签和按钮后面，窗口一窄就最先被压。直接用 `QLabel` 的话，
    `minimumSizeHint` 等于整段文字的宽度，压不下去 —— 结果是在右边缘**硬切**，
    半个字没了，也看不出后面还有内容（实测「校准会退回按分配额」被切成
    「…退回按分配额」的残句）。

    所以：最小宽度放开，`sizeHint` 也**只报最小宽**（不按全文算），宽度靠布局
    里那个 stretch=1 把剩余空间全给它，画的时候按实际宽度 `elidedText`。
    反过来「sizeHint 按全文宽」是错的 —— 那样长文案会把第一行想要的宽度顶到
    1000px 以上，Qt 就按比例压窄每个控件，页签立刻冒滚动箭头（实测 tab 从
    237px 压到 123px，第二个工作区被吃掉）。
    """

    def __init__(self, text: str = "", parent=None, color: str = C_MUTED) -> None:
        super().__init__("", parent)
        self._full = ""
        # 颜色自己存一份：paintEvent 是绕过 QLabel 的绘制自己画的，样式表里的
        # `color:` 根本不进 palette() —— 实测那样画出来是默认的 #2a2a2a，
        # 和旁边的正文一样黑，看不出这是「次要提示」
        self._color = QColor(color)
        self.setMinimumWidth(60)
        self.setText(text)

    def set_color(self, color: str) -> None:
        self._color = QColor(color)
        self.update()

    def setText(self, text: str) -> None:      # noqa: N802 - Qt 命名
        self._full = str(text or "")
        self.setToolTip(self._full)
        # 只重画，不动几何 —— 在 resizeEvent 里 setText 会把进程顶崩，见 paintEvent
        self.update()

    def text(self) -> str:
        return self._full

    def minimumSizeHint(self):                 # noqa: N802 - Qt 命名
        return QSize(60, super().minimumSizeHint().height())

    def sizeHint(self):                        # noqa: N802 - Qt 命名
        return self.minimumSizeHint()

    def paintEvent(self, ev) -> None:          # noqa: N802 - Qt 命名
        """按当前宽度截断后自己画。

        🔴 绝不能在 `resizeEvent` 里 `setText(截断后的文字)`：`setText` 会让
        QLabel 重算 `sizeHint` 并请求父布局重排，重排又触发 `resizeEvent` ——
        在主窗口里这一环没稳定下来，实测直接把进程顶成段错误（`--selftest`
        基线 exit 0，加了这一版 exit 139，栈落在 `gui/app.py` 的
        `_add_param_slider` 里，跟本文件毫无关系，就是被布局递归带崩的）。
        `paintEvent` 里截断只影响这一次绘制，不改任何几何，不进布局循环。
        """
        p = QPainter(self)
        p.setPen(self._color if self._color.isValid() else self.palette().color(self.foregroundRole()))
        fm = p.fontMetrics()
        shown = fm.elidedText(self._full, Qt.ElideRight, max(0, self.width())) if self._full else ""
        if shown:
            p.drawText(self.rect(), int(self.alignment()), shown)


class WorkspaceBar(QWidget):
    """工作区分页 + 资金分配方式的那一条。

    只发信号，不做判断：连「有没有成员」「总资金够不够」都由页面那边看，
    因为它手里才有策略池。这里一旦开始自己算，就会和页面算出两个口径。
    """

    switched = Signal(int)          # 切到第几个工作区
    create = Signal()
    rename = Signal()
    remove = Signal()
    open_workspace = Signal()         # 打开 .cqw（载入 + 切过去）
    save_workspace = Signal()         # 只保存当前工作区
    export_workspace = Signal()       # 导出全部工作区（.cqw）
    import_workspace = Signal()       # 从 .cqw 导入（合并，不换页签）
    close_workspace = Signal()        # 收进「已关闭」列表（配置保留）
    reopen_workspace = Signal(str)    # 把已关闭的重新打开（参数是工作区 id）
    measure = Signal()              # 「量一下占用」
    preview = Signal()              # 「分配预览」
    total_changed = Signal(float)
    mode_changed = Signal(str)
    basis_changed = Signal(str)
    knob_changed = Signal(str)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        # 两行：第一行「哪个工作区」，第二行「这个工作区的钱怎么分」。
        # 挤一行的话总宽会超，Qt 会把每个控件按比例压窄 —— 页签冒滚动箭头、
        # 「＋」被内边距吃成空框（见模块注释）。
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(6)
        lay = QHBoxLayout()
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(4)
        root.addLayout(lay)

        self.tabs = QTabBar()
        self.tabs.setExpanding(False)
        self.tabs.setDrawBase(False)
        self.tabs.setToolTip(
            "每个工作区是一套独立的资金分配方案。同一条策略可以同时出现在\n"
            "两个工作区里，各拿不同的钱。运行的时候按账户合并，不会为了\n"
            "两个工作区去开两条连接抢同一个账户。")
        self.tabs.currentChanged.connect(self.switched.emit)
        lay.addWidget(self.tabs)

        # 文字写全而不是一个「＋」：圆角小方格里只放一个全角加号，被全局
        # 按钮内边距一压就看不见了（实测渲染成一个空框）
        btn_add = QPushButton("新建")
        btn_add.setObjectName("Ghost")
        btn_add.setToolTip("新建一个工作区（空的分页，从「从策略库添加」加成员）")
        btn_add.clicked.connect(self.create.emit)
        lay.addWidget(btn_add)

        # ---- 工作区管理：一个下拉菜单装六个动作 ----
        # 2026-12-14 用户要求：原来平铺的「改名 / 删除工作区 / 导入 / 导出」
        # 收进菜单，另补「打开 / 保存」。
        #
        # 用 QPushButton + `setMenu` 而不是 QToolButton(InstantPopup)：这一排
        # 别的按钮都是 `objectName="Ghost"`，QToolButton 吃不到那份样式，
        # 摆在一起会明显不一样（边框、hover 都不同）。QPushButton 挂了菜单
        # 会自己在右侧画一个小箭头，点击即弹出，正好是「工作区管理 ▾」。
        self.btn_manage = QPushButton("工作区管理")
        self.btn_manage.setObjectName("Ghost")
        self.btn_manage.setMinimumWidth(52)
        self.btn_manage.setToolTip(
            "打开 / 保存 / 导入 / 导出 / 改名 / 删除 —— 工作区的整套文件操作都在这里。\n\n"
            "「打开」= 载入 .cqw 并切到包里的那个工作区；\n"
            "「保存」= 只存当前这一个；「导出」= 把全部分页存成一份。")
        self.menu_manage = QMenu(self.btn_manage)
        self._build_manage_menu(self.menu_manage)
        self.btn_manage.setMenu(self.menu_manage)
        lay.addWidget(self.btn_manage)

        # 第一行剩下的空间全给提示标签（stretch=1），不再额外 addStretch：
        # 提示**不主张**自己的宽度（sizeHint 只有最小宽），否则长文案会把
        # 第一行「想要的宽度」顶到 1000px 以上，Qt 又按比例压窄每个控件 ——
        # 页签冒出滚动箭头、第二个工作区看不见，跟拆行之前一模一样。
        # 提示（「27 条 · 本金合计 143.4 万 · = 总资金的 1.04 倍」）放第一行右端：
        # 它是**这个工作区**的摘要，不是某个资金控件的说明；放第二行末尾的话，
        # 那一行本来就满，最长的一段会被右边缘裁掉（实测末尾的「按分配额」被切）
        self.lbl_hint = _HintLabel("")
        # 只留字号：颜色由 _HintLabel 自己画（样式表的 color 进不了 palette）
        self.lbl_hint.setStyleSheet("font-size: 11px;")
        self.lbl_hint.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        lay.addWidget(self.lbl_hint, 1)

        # ---- 第二行：资金分配 ----
        lay2 = QHBoxLayout()
        lay2.setContentsMargins(0, 0, 0, 0)
        # 4 而不是 6：第二行有 10 个控件，6px 间距在 1280 窗口下正好差 6px 撞边，
        # 「分配预览」会被右边缘切掉一条
        lay2.setSpacing(4)
        root.addLayout(lay2)

        lay2.addWidget(QLabel("总资金"))
        self.sp_total = QDoubleSpinBox()
        self.sp_total.setDecimals(1)
        self.sp_total.setRange(0.0, 1e7)          # 单位：万
        self.sp_total.setSingleStep(10.0)
        self.sp_total.setSuffix(" 万")
        # 100 而不是 110：这一行 10 个控件，1280 窗口下正好差几像素撞边，
        # 收窄总资金那个框是最不疼的一处（「137.4 万」在 100px 里放得下）
        self.sp_total.setMinimumWidth(100)
        self.sp_total.setToolTip(
            "这个工作区的总资金。0 = 用成员本金之和（老组合迁移过来就是这个状态）。\n"
            "分配方式按它把钱包分下去。")
        self.sp_total.valueChanged.connect(
            lambda v: self.total_changed.emit(float(v) * 10000.0))
        lay2.addWidget(self.sp_total)

        lay2.addWidget(QLabel("分配方式"))
        self.cb_mode = QComboBox()
        for k, v in PL.MODES.items():
            self.cb_mode.addItem(v, k)
        self.cb_mode.setToolTip(
            "资金等权：每条策略分到总资金的 1/N。\n"
            "风险平价：按**标准化风险**倒数配权，标准差越大分得越少。\n"
            "　　　　　标准化风险 = 净值年化波动 ÷ 资金利用率 × 回测时长系数\n"
            "　　　　　· 除以利用率：同样 20% 波动，用满 90% 本金的比只用 20% 的\n"
            "　　　　　　更「便宜」（每块钱承担的风险低），所以利用率高的反而拿更多\n"
            f"　　　　　· 盈利因子 < {PL.PF_FLOOR:g} ⇒ 落到最低档（不清零，只拿最小那份）\n"
            "　　　　　· 回测 ≥3 年 ×1.00、2~3 年 ×1.12、1~2 年 ×1.25、半年~1 年 ×1.40；\n"
            "　　　　　　不足半年直接最低档\n"
            "　　　　　· 净值亏穿的按「组合典型风险」配，不再额外降档\n"
            "　　　　　　（亏穿多半是杠杆打太高，不是策略本身风险大）\n"
            "　　　　　有净值序列时还会按相关性做等风险贡献（ERC），口径与上面一致。\n"
            "手动设置：按你填的金额比例分。")
        self.cb_mode.currentIndexChanged.connect(
            lambda _i: self.mode_changed.emit(str(self.cb_mode.currentData() or "equal")))
        lay2.addWidget(self.cb_mode)

        lay2.addWidget(QLabel("校准"))
        self.cb_basis = QComboBox()
        for k, v in PL.BASES.items():
            self.cb_basis.addItem(v, k)
        self.cb_basis.setToolTip(
            "决定「分到多少钱」怎么换算成策略的本金。\n"
            "按分配额：分到 20 万就设成本金 20 万。可预期，本金合计恰好等于总资金。\n"
            "按平均占用：让它的**平均开仓占用**等于分到的那份。\n"
            "按峰值占用：让它的**峰值占用**等于分到的那份（更保守）。\n\n"
            "⚠ 后两种会把本金放大 2~5 倍（满仓策略也可能不放大）——\n"
            "「仓位 30%」意味着一次出手只压 30% 的钱，平均下来大约 20~40%。\n"
            "先「量一下占用」再点，预览里会写出倍数。")
        self.cb_basis.currentIndexChanged.connect(
            lambda _i: self.basis_changed.emit(str(self.cb_basis.currentData() or "principal")))
        lay2.addWidget(self.cb_basis)

        # 校准倍数记在哪个参数上。和「校准」一格一体两面：
        #   「校准」决定**调到多少**，「调整方式」决定**记在哪个旋钮上**。
        lay2.addWidget(QLabel("调整"))
        self.cb_knob = QComboBox()
        for k, v in PL.KNOBS.items():
            self.cb_knob.addItem(v, k)
        self.cb_knob.setToolTip(
            "「校准」算出要放大几倍之后，这个倍数记在哪个参数上。\n\n"
            "占用 ≈ 本金 × 占用百分比 × 保证金率，两个旋钮相乘 —— 同样的占用\n"
            "有无数种拆法，区别只在本金会不会膨胀：\n\n"
            "本金归位＋占用百分比补（推荐）：先把本金设成「分到的那份」，\n"
            "　使本金合计 = 总资金，剩下的差异交给占用百分比。\n"
            "只调本金：百分比不动，本金放大 2~8 倍。本金合计会远超总资金。\n"
            "只调占用百分比：本金不动，百分比放大（上限 500%），顶住之后余下转本金。\n\n"
            "只有「按资金分配」的策略，占用百分比才有意义。按止损金额（用 risk_pct）、\n"
            "固定手数（用 volume）、按本金全额 这几种会自动退回「只调本金」。")
        self.cb_knob.currentIndexChanged.connect(
            lambda _i: self.knob_changed.emit(str(self.cb_knob.currentData() or "split")))
        lay2.addWidget(self.cb_knob)

        self.btn_measure = QPushButton("量一下占用")
        self.btn_measure.setObjectName("Ghost")
        self.btn_measure.setToolTip(
            "把本工作区每条策略跑一遍历史回测，量出它**开仓时**实际压了多少钱\n"
            "（|手数| × 开仓价 × 乘数 × 保证金率，逐笔取均值）。\n\n"
            "不是逐根 bar 的均值：那个会把空仓时间算进分母，日内策略摊出来只有\n"
            "本金的 1~2%，量的是「摊到每根 bar 用多少」而不是「出手一次用多少」。")
        self.btn_measure.clicked.connect(self.measure.emit)
        lay2.addWidget(self.btn_measure)

        self.btn_preview = QPushButton("分配预览")
        self.btn_preview.setToolTip("按当前分配方式算出每条策略该拿多少钱，看一眼再决定要不要应用")
        self.btn_preview.clicked.connect(self.preview.emit)
        lay2.addWidget(self.btn_preview)

        # 导入 / 导出 / 打开 / 保存现在都在第一行那个「工作区管理」菜单里
        # （2026-12-14 收进去的，原来是四个平铺按钮）。第二行只留资金分配。
        lay2.addStretch(1)

    # ---- 读写 ----
    def _build_manage_menu(self, menu: QMenu) -> None:
        """「工作区管理」里的六项。

        顺序按**使用频率 + 危险程度**排：常点的打开/保存在上，改结构（改名、
        删除）压在最下面，中间用分隔线切开 —— 菜单里点错「删除」比点错
        「打开」贵得多，不隔开迟早出事。

        `QAction` 的浅色文字由全局 QSS 管，这里只管动作名和说明
        （`setToolTipsVisible` 打开之后，悬停能看到每个动作「和旁边那个
        有什么不一样」，这正是当初四个按钮平铺时最大的困惑）。
        """
        menu.setToolTipsVisible(True)

        def _add(text: str, tip: str, sig) -> None:
            act = QAction(text, menu)
            act.setToolTip(tip)
            act.triggered.connect(sig.emit)
            menu.addAction(act)

        # 「打开工作区」是**子菜单**：上面列已关闭的那些（点一个就回到页签里），
        # 下面一条「从文件打开…」（原来的 .cqw 导入并切过去）。
        # 为什么不做成两个平级菜单项：「打开工作区」这个词本身就同时指这两件事，
        # 拆成「打开已关闭的」和「打开文件」反而没人知道该点哪个。
        self.menu_open = menu.addMenu("打开工作区")
        self.menu_open.setToolTipsVisible(True)
        self.menu_open.setToolTip(
            "重新打开已关闭的工作区（配置在本地，成员与本金都在），\n"
            "或者从 .cqw 文件打开一个工作区。")
        self.menu_open.aboutToShow.connect(self._fill_open_menu)
        self._fill_open_menu()          # 先填一次，自检/截图时不用等 aboutToShow

        _add("保存当前工作区…",
             "只把**当前分页**存成 .cqw（连同它引用的策略与自定义因子）。\n"
             "用来单独备份一套配资方案；要整机迁移请用「导出全部工作区」。",
             self.save_workspace)
        menu.addSeparator()
        _add("导入工作区…",
             "把 .cqw 里的工作区**合并**进本地，页签停在原处不动。\n"
             "同 id 的会被包里的版本覆盖。",
             self.import_workspace)
        _add("导出全部工作区…",
             "把所有分页（含已关闭的）存成一份 .cqw。换机器 / 重装系统前用这个 ——\n"
             "只导当前分页的话，另一台机器上就不是原来那个组合了\n"
             "（运行是跨工作区按账户合并的）。",
             self.export_workspace)
        menu.addSeparator()
        _add("关闭工作区",
             "把这个分页从**页签列表**里收起来：页签消失、策略顺带停掉，\n"
             "但配置留在本地 —— 「打开工作区」里还能把它放回来。\n"
             "要连配置一起删，用下面的「删除工作区」。",
             self.close_workspace)
        menu.addSeparator()
        _add("改名…", "只改这个分页的名字，成员和资金分配都不动。", self.rename)
        _add("删除工作区…",
             "删掉当前分页。策略本身还在策略池里，别的分页不受影响；\n"
             "被别的分页也不再引用的策略会退回策略库。", self.remove)

    def _fill_open_menu(self) -> None:
        """「打开工作区」子菜单的内容：已关闭的分页 + 从文件打开。"""
        m = getattr(self, "menu_open", None)
        if m is None:
            return
        m.clear()
        closed = list(getattr(self, "_closed", []))
        if closed:
            for wid, name in closed:
                act = QAction(str(name or "未命名"), m)
                act.setToolTip("重新打开这个工作区（成员、本金、分配方式都在）")
                # 默认参数把 wid 绑死在这一次循环上：直接闭包的话，
                # 所有菜单项都会指向最后一个 id（Qt 里这个坑很经典）
                act.triggered.connect(
                    lambda _checked=False, w=str(wid): self.reopen_workspace.emit(w))
                m.addAction(act)
        else:
            act = QAction("（没有已关闭的工作区）", m)
            act.setEnabled(False)
            m.addAction(act)
        m.addSeparator()
        f = QAction("从文件打开…", m)
        f.setToolTip("选一个 .cqw：载入并把页签切到包里那个工作区")
        f.triggered.connect(self.open_workspace.emit)
        m.addAction(f)

    def set_closed(self, items: list) -> None:
        """`[(工作区 id, 名字)]`：已关闭的那些，供「打开工作区」子菜单列出来。"""
        self._closed = [(str(a), str(b)) for a, b in (items or [])]
        self._fill_open_menu()

    def set_workspaces(self, names: list[str], index: int) -> None:
        """重建页签。**用 blockSignals 挡住 currentChanged**，否则重建一次
        就会把「当前工作区」改掉，用户切页回来发现停在别处。"""
        self.tabs.blockSignals(True)
        try:
            while self.tabs.count():
                self.tabs.removeTab(0)
            for n in names:
                self.tabs.addTab(n)
            if names:
                self.tabs.setCurrentIndex(max(0, min(int(index), len(names) - 1)))
        finally:
            self.tabs.blockSignals(False)

    def set_state(self, total: float, mode: str, basis: str,
                  knob: str = "split") -> None:
        for w, v in ((self.sp_total, float(total or 0) / 10000.0),):
            w.blockSignals(True)
            w.setValue(v)
            w.blockSignals(False)
        for cb, val in ((self.cb_mode, mode), (self.cb_basis, basis),
                        (self.cb_knob, knob)):
            cb.blockSignals(True)
            i = cb.findData(val)
            cb.setCurrentIndex(i if i >= 0 else 0)
            cb.blockSignals(False)

    def hint(self, text: str, bad: bool = False) -> None:
        self.lbl_hint.setText(text)
        self.lbl_hint.set_color(C_BAD if bad else C_MUTED)


class AllocDialog(QDialog):
    """分配预览：权重 / 目标 / 实测占用 / 缩放 / 本金前后。

    只负责「让人看清楚再点头」。`shares` 是外面算好的 `PL.Share` 列表，
    这里一个数都不改 —— 改数的地方只有一个（`apply_shares`），
    两处都能改的话，看到的和应用的就未必是同一份。
    """

    def __init__(self, shares: list, total: float, basis: str = "principal",
                 measured: bool = False, parent=None, knob: str = "split") -> None:
        super().__init__(parent)
        self.setWindowTitle("资金分配预览")
        self.resize(1420, 560)
        self.shares = list(shares)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 12, 14, 12)
        lay.setSpacing(8)

        after = sum(float(s.new_principal or 0) for s in self.shares)
        head_txt = (
            f"总资金 {total / 10000:,.1f} 万　·　{PL.BASES.get(basis, basis)}"
            f"　·　{PL.KNOBS.get(knob, knob)}　·　{len(self.shares)} 条策略")
        if after > total * 1.02:
            head_txt += f"　·　本金合计 {after / 10000:,.1f} 万"
        head = QLabel(head_txt)
        head.setStyleSheet("font-size: 13px; font-weight: 600; color: #0f172a;")
        lay.addWidget(head)

        # 「占用%(前/后)」两列不能省：`knob` 调到 pct / split 时，本金可能
        # 一动没动，全部变化都在百分比上 —— 只列本金会让人以为「没生效」
        #
        # 「标准化风险 / 盈利因子 / 回测年数 / 档位」四列是风险平价的账本：
        # 权重 ∝ 1/标准化风险，而标准化风险 = 波动 ÷ 利用率 × 时长系数。
        # 不列出来的话，用户看到「这条波动只有 3% 却只分到 1.2%」根本无从追问。
        cols = ["策略", "权重", "标准化风险", "盈利因子", "回测年数", "档位",
                "目标占用", "实测平均", "实测峰值", "缩放",
                "本金(前)", "本金(后)", "占用%(前)", "占用%(后)",
                "预计占用", "本金保底", "说明"]
        t = QTableWidget(len(self.shares), len(cols))
        t.setHorizontalHeaderLabels(cols)
        t.verticalHeader().setVisible(False)
        t.setEditTriggers(QAbstractItemView.NoEditTriggers)
        t.setShowGrid(False)
        h = t.horizontalHeader()
        for i in range(len(cols)):
            h.setSectionResizeMode(
                i, QHeaderView.Stretch if i in (0, 5, 16)
                else QHeaderView.ResizeToContents)
        for i, s in enumerate(self.shares):
            # 「本金保底」列只写**加了多少钱**，长解释留在说明列 —— 这一列要能
            # 一眼扫出「哪几条被抬了、抬了多少」。括号里是门槛种类：`capital`/
            # `unit` 是攒够一手，`budget`/`risk` 是够冻住峰值占用，两者不能混
            if getattr(s, "lifted", False):
                kind = "峰值占用" if getattr(s, "lift_kind", "") == "peak" else "一手"
                lift_txt = f"↑ {s.lift_extra:,.0f}（{kind}）"
            elif getattr(s, "lot_need", 0) > 0:
                lift_txt = "缺（未抬）"
            else:
                lift_txt = "—"
            vals = [
                s.name, f"{s.weight * 100:.1f}%",
                f"{s.risk_score:.2f}" if s.risk_score > 0 else "—",
                f"{s.pf:.2f}" if s.pf > 0 else "—",
                f"{s.span:.1f}" if s.span > 0 else "—",
                s.tier or "—",
                f"{s.target:,.0f}", f"{s.avg_margin:,.0f}",
                f"{s.peak_margin:,.0f}", f"{s.scale:.2f}x", f"{s.old_principal:,.0f}",
                f"{s.new_principal:,.0f}",
                f"{s.old_pct:.0f}%" if s.old_pct else "—",
                f"{s.new_pct:.0f}%" if s.new_pct else "—",
                f"{s.est_avg:,.0f}", lift_txt, s.note,
            ]
            for j, v in enumerate(vals):
                it = QTableWidgetItem(v)
                if j in (1, 2, 3, 4, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15):
                    it.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                if j == 16 and s.note:
                    it.setForeground(Qt.GlobalColor.darkYellow)
                if j == 5 and "最低档" in (s.tier or ""):
                    it.setForeground(Qt.GlobalColor.darkYellow)
                if j == 15 and getattr(s, "lifted", False):
                    it.setForeground(Qt.GlobalColor.darkGreen)
                t.setItem(i, j, it)
        lay.addWidget(t, 1)

        # ---- 告警 ----
        # 这几条都是「不报错但会出事」：本金合计远超总资金是最容易踩的，
        # 用户看到 3000 万本金会以为程序算错了，其实是「按占用」口径的正常结果
        for note, bad in self._warns(total, basis, measured):
            lb = QLabel(note)
            lb.setWordWrap(True)
            lb.setStyleSheet(
                f"color: {C_BAD if bad else C_WARN}; font-size: 11px;")
            lay.addWidget(lb)

        box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        box.button(QDialogButtonBox.Ok).setText("应用分配")
        box.button(QDialogButtonBox.Cancel).setText("取消")
        box.accepted.connect(self.accept)
        box.rejected.connect(self.reject)
        lay.addWidget(box)

    def _warns(self, total: float, basis: str, measured: bool):
        out = []
        if not self.shares:
            return [("这个工作区还没有成员，先在策略列表「从策略库添加」", True)]
        after = sum(s.new_principal for s in self.shares)
        extra = sum(float(getattr(s, "lift_extra", 0) or 0) for s in self.shares)
        # 一手保底抬出来的钱要**先扣掉**再判「本金放大几倍」—— 那是两回事：
        # 一个是「按占用校准」的正常放大，一个是「补到够一手」的额外本金。
        # 混在一起说，用户会以为按占用校准也把钱包吹了
        base_after = after - extra
        if total > 0 and base_after > total * 1.02:
            out.append((
                f"按占用校准后的本金合计 {base_after / 10000:,.0f} 万"
                f"（不含一手保底）= 总资金的 {base_after / total:.2f} 倍。"
                "这是「按平均占用 / 按峰值占用」校准的正常结果，不是算错 —— "
                "「仓位 30%」意味着一次出手只压 30% 的钱，要让平均开仓占用对齐，"
                "本金就得放大 2~5 倍（对齐峰值时更高）。确认要这么配再点应用。",
                False))
        # ---- 本金保底 ----
        # 两种门槛分开说：`capital`/`unit` 是「攒够一手」，`budget`/`risk` 是
        # 「够冻住峰值占用」（那两个口径手数被 max(1,…) 兜住，本金小了占用
        # 不跟着小 —— 实测 lc-sbbox 分到 1.19 万却要冻 3.89 万）
        lifted = [s for s in self.shares if getattr(s, "lifted", False)]
        lot_side = [s for s in lifted if getattr(s, "lift_kind", "") != "peak"]
        peak_side = [s for s in lifted if getattr(s, "lift_kind", "") == "peak"]
        if lot_side:
            names = "、".join(s.name for s in lot_side[:3]) + (
                "…" if len(lot_side) > 3 else "")
            add = sum(float(s.lift_extra or 0) for s in lot_side)
            out.append((
                f"有 {len(lot_side)} 条分到的钱历史上开不出 1 手（{names}），每手大约要 "
                f"{(sum(float(s.lot_need) for s in lot_side) / max(len(lot_side), 1)) / 10000:,.1f} 万。"
                f"已按「一手保底」上调 +{add / 10000:,.1f} 万：这部分**不从其他条目扣**。"
                "上调额取「历史平均一手」到「历史最贵一手」之间一半的位置。",
                False))
        if peak_side:
            names = "、".join(s.name for s in peak_side[:3]) + (
                "…" if len(peak_side) > 3 else "")
            add = sum(float(s.lift_extra or 0) for s in peak_side)
            out.append((
                f"有 {len(peak_side)} 条是「按止损金额 / 分配资金定手」，不足一手时"
                f"自动按 1 手（{names}）：**手数不随本金缩**，本金小于它要冻的保证金"
                f"就等于隐性超杠杆，实盘还可能因保证金不足被拒单。已把本金上调到"
                f"它的峰值占用，+{add / 10000:,.1f} 万，同样不从其他条目扣。",
                False))
        if lifted:
            # 🔴 必须写 `total + extra`，不能写 Σ新本金：按占用/按峰值校准本来就会
            # 让「本金合计」大于总资金，而「应用」那一步只把总资金加上保底额
            # （见 `portfolio_page._apply_alloc`）—— 写 Σ本金会报出一个应用后
            # 对不上的数，用户下次打开就会发现「说的和实际不一样」
            out.append((
                f"本金保底共上调 +{extra / 10000:,.1f} 万：这部分是**额外本金**，"
                f"应用后总资金会从 {total / 10000:,.1f} 万上调到 "
                f"{(total + extra) / 10000:,.1f} 万。", False))
        # 抬到上限还够不着：必须点名。否则这条会以「已保底」的样子继续空跑 /
        # 继续超杠杆，而它的净值、占用、波动率、盈利因子全是 0 —— 配权还会再罚它一次
        short = [s for s in self.shares
                 if "仍不足" in (getattr(s, "floor_note", "") or "")
                 or "没有可上调的空间" in (getattr(s, "floor_note", "") or "")]
        if short:
            names = "、".join(s.name for s in short[:3]) + ("…" if len(short) > 3 else "")
            out.append((
                f"有 {len(short)} 条即使上调到上限也够不着门槛（{names}）："
                "它们要么历史上大部分时间空仓（净值 / 波动率 / 盈利因子都不可信），"
                "要么峰值占用远超组合总资金的一半。要么给这几条单独开户、加大总资金，"
                "要么把它们从组合里去掉 —— 留在组合里配权只会让它们的权重看起来"
                "「有数」其实是零信息。", True))
        fx = [s.name for s in self.shares if "固定手数" in (s.note or "")]
        if fx:
            out.append((f"有 {len(fx)} 条是固定手数（{'、'.join(fx[:3])}"
                        + ("…" if len(fx) > 3 else "")
                        + "）：改本金不会改变手数，这几条没法按组合调仓。", False))
        # 波动率无效 = 风险平价的权重不是由它自己的风险算出来的。不点名的话，
        # 用户只会看到「权重怎么和别的一样 / 为什么这条这么低」，无处可查
        bad = [s.name for s in self.shares if getattr(s, "vol_bad", False)]
        if bad:
            out.append((
                f"有 {len(bad)} 条没量到波动率（{'、'.join(bad[:3])}"
                + ("…" if len(bad) > 3 else "")
                + "）：按「组合典型风险」配权，这几条的权重不是它自己的风险算出来的。"
                "想让它们参与排序，先点「量一下占用」跑一遍回测。",
                False))
        # 亏穿：**不是**「算不出波动率」。波动率照整条曲线（含翻负段）给了真值，
        # 所以权重小是名副其实的 —— 只是要让人知道根因在杠杆
        blew = [s.name for s in self.shares if getattr(s, "blown", False)]
        if blew:
            out.append((
                f"有 {len(blew)} 条净值曾亏穿（{'、'.join(blew[:3])}"
                + ("…" if len(blew) > 3 else "")
                + "）：波动率按整条资金曲线算（含翻负那段），所以这几条分数偏高、"
                "权重偏小是真实的。亏穿的根因是杠杆压太满 —— 杠杆已经通过"
                "「资金利用率」进了分数，这里不再额外降档。想提高权重就降本金或"
                "降占用百分比，让 util 下来。",
                False))
        # 风险平价的账本：权重不是只由波动率定的，不给一句话说明的话，
        # 用户看到「波动 3% 的只分到 1.2%」完全无从追问
        tiers = [s for s in self.shares if (s.tier or "").strip()]
        if tiers:
            low = [s.name for s in tiers if "最低档" in (s.tier or "")]
            msg = ("风险平价按「标准化风险」倒数分配：年化波动 ÷ 资金利用率 × 回测"
                   f"时长系数。利用率高、回测长、盈利因子 ≥{PL.PF_FLOOR:g} 的多拿。"
                   "「标准化风险」列可以直接横向比，越大分得越少。")
            if low:
                msg += (f"　本次落到最低档 {len(low)} 条：{'、'.join(low[:3])}"
                        + ("…" if len(low) > 3 else "")
                        + f"（盈利因子 <{PL.PF_FLOOR:g} 或回测不足半年；"
                          "指到组合里风险最高那一档，不清零）")
            out.append((msg, False))
        if str(basis) != "principal" and not measured:
            out.append(("还没量过占用，校准口径退回了「按分配额」。"
                        "先点「量一下占用」，再来看这一页。", True))
        return out
