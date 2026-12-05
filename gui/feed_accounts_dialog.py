# -*- coding: utf-8 -*-
"""行情源账户配置：每个源（天勤 / CTP / 融航）各用哪个账户。

用户 2026-12-05：在行情源旁边加个配置按钮，弹框里给三个源各选一个账户。

## 为什么需要它

以前这个选择只存在 `feed.json` 的 `accounts` 里，界面上看不到也改不了 ——
天勤账户表里有两个 `kq` 账户时，自动规则永远挑**第一个**，想换只能手改 JSON。
（现场：行情一直连 `saitoshen`，其实要用 `18051802657`。）

## 语义

- 「自动挑」= 清掉指定，回到 `pick_account()` 的老规则（`kq` → `sim` → `account`）。
- 选具体账户 = 写 `feed.json` 的 `accounts[源]`，重启也保留。
- **保存不改当前源**：只换「这个源用哪个账户」，要不要连由行情源那个按钮决定。
  真要立刻生效，`MarketFeed.set_account()` 会重连**当前**这一个源（后台线程里做）。
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QComboBox, QDialog, QDialogButtonBox,
                               QFormLayout, QLabel, QVBoxLayout, QWidget)

C_TEXT = "#0f172a"
C_MUTED = "#64748b"


class FeedAccountsDialog(QDialog):
    """三个源各一个下拉。`values()` 返回 `{源 key: 账户名}`，空串=自动挑。"""

    def __init__(self, rows: list[dict], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("行情源账户")
        self.setMinimumWidth(420)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 12, 14, 12)
        lay.setSpacing(8)

        tip = QLabel(
            "每个行情源各用哪条账户连接。只影响行情，账户登录 / 持仓 / 下单"
            "不受影响。\n选「自动挑」就按老规则来（天勤优先模拟账户）。")
        tip.setWordWrap(True)
        tip.setStyleSheet(f"color: {C_MUTED}; font-size: 11px;")
        lay.addWidget(tip)

        form = QFormLayout()
        form.setHorizontalSpacing(10)
        form.setVerticalSpacing(8)
        form.setLabelAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self._boxes: dict[str, QComboBox] = {}
        for r in rows or []:
            key = str(r.get("key") or "")
            cb = QComboBox()
            cb.addItem("自动挑（按规则）", "")
            for name in r.get("accounts") or []:
                cb.addItem(name, name)
            cur = str(r.get("account") or "")
            idx = cb.findData(cur)
            cb.setCurrentIndex(idx if idx >= 0 else 0)
            if not (r.get("accounts") or []):
                cb.setEnabled(False)
                cb.addItem("（账户表里没有这类账户）", "")
                cb.setCurrentIndex(cb.count() - 1)
            self._boxes[key] = cb
            label = QLabel(str(r.get("label") or key))
            label.setStyleSheet(f"color: {C_TEXT};")
            form.addRow(label, cb)
        lay.addLayout(form)

        btns = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        btns.button(QDialogButtonBox.Ok).setText("保存")
        btns.button(QDialogButtonBox.Cancel).setText("取消")
        btns.accepted.connect(self.accept)
        btns.rejected.connect(self.reject)
        lay.addWidget(btns)

    def values(self) -> dict:
        return {k: str(cb.currentData() or "") for k, cb in self._boxes.items()}


def ask_feed_accounts(rows: list[dict], parent: QWidget | None = None) -> dict | None:
    """弹框并返回要保存的映射；用户取消返回 None。"""
    dlg = FeedAccountsDialog(rows, parent)
    if dlg.exec() != QDialog.Accepted:
        return None
    return dlg.values()
