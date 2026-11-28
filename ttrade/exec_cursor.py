"""ExecCursor —— 纯内存发单幂等游标（P0 原型，未接入实盘下单链路）。

## 为什么需要它（2026-11-28 用户拍板的极简架构）

最终架构把真相源收敛成一句话：**状态 = f(数据)**。

- 回测 = 纯函数 `f(历史 bar + 实时 bar, 配置)`，不落盘任何状态；
- 唯一发单来源 = 实时 K 线信号（bar 开盘 / bar 内 tick / 换月）；
- 加载 / 刷新 = 纯展示，不推进状态、不发单；
- `positionbook` 台账全部删除。

但 `f` 只回答「**应该持什么仓**」，不回答「**这张单发过没有**」。这两个是正交
的维度：没有后者，实盘可能把 `f` 的同一次输出发出去两遍。本类只补这一块，
**不参与「该持什么仓」的决策，不是第二套状态机**。

## 三种必须去重的场景

1. 同一 bar 被刷新 / 重连重复处理（`last_bar` 能挡一部分）；
2. 同一 bar 内多个 tick 都满足触发（bar 没变，`last_bar` 挡不住，tick 是新事件）；
3. 发单后成交回报未回，`f` 重算 target 没变 —— 此时 `pending` 仍在，不能重发。

## 🔴 delta 的参考系

`delta = target − (pending + filled)`，参考系是「**已提交 / 已成交**」的仓，
不是「上一次 f 的 target」。否则发单失败或部分成交时会漏单。

## 为什么不需要持久化（用户明确拍板）

用户原话：「就算不一样也认了」—— 接受重启后 `f(数据)` 重算状态与实盘实际
仓位可能不一致，不再为此引入任何持久化状态层。本类因此**重启即弃**：进程一起
就从零开始，`pending / filled` 全为 0。跨进程的仓位归属问题留给 P1 之后再评估，
P0 阶段只验证「纯函数 + 内存去重」本身能闭环。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class ExecCursor:
    """发单幂等游标。所有仓位均为**带符号手数**（多头正、空头负）。

    字段刻意只有三个 —— 多一个字段就离「又造了一本台账」近一步：

    - ``last_event``：已处理的最后事件 ID。bar 触发用 bar_time；bar 内 tick
      用 ``bar_time + tick_seq``；换月用 ``roll:YYYYMMDD``。
    - ``pending``：已报但尚未成交（含部分成交剩余）的净手数。
    - ``filled``：已确认成交的净手数。
    """

    last_event: str = ""
    pending: int = 0
    filled: int = 0

    @property
    def committed(self) -> int:
        """已经提交到市场的净手数 = 未成交 + 已成交。

        这是 `delta` 的唯一参考系；`target` 变化了才发差量。
        """
        return int(self.pending) + int(self.filled)

    def decide(self, event_id: str, target: int) -> int:
        """返回该事件**应该新发**的手数；记账在内部完成。

        参数
        ----
        event_id
            事件唯一标识。空串表示调用方没有事件概念（不启用事件级去重）。
        target
            `f(数据)` 给出的目标净手数，带符号。

        返回
        ----
        int
            需要新发的差量；0 表示什么都不用做（同事件 / 已到位）。

        注意
        ----
        这里**只算数、不碰柜台**。真正的下单由调用方拿返回值去做；下单失败
        要由调用方显式调 :meth:`on_cancel` 归还 `pending`，否则游标会一直认为
        单还在场上、后续事件永远不发。
        """
        eid = str(event_id or "")
        if eid and eid == self.last_event:
            return 0

        tgt = int(target or 0)
        delta = tgt - self.committed
        if eid:
            self.last_event = eid
        if delta == 0:
            return 0

        self.pending += delta
        return delta

    def on_fill(self, lots: int) -> None:
        """成交回报：从未成交搬到已成交。``lots`` 与持仓同号（平仓传负向变动）。"""
        n = int(lots or 0)
        if not n:
            return
        self.pending -= n
        self.filled += n

    def on_cancel(self, lots: int) -> None:
        """撤单 / 拒单：把这部分从未成交里归还，不进已成交。"""
        n = int(lots or 0)
        if not n:
            return
        self.pending -= n

    def reset(self) -> None:
        """重启即弃 —— 进程重启时调一次；不提供任何从磁盘恢复的入口。"""
        self.last_event = ""
        self.pending = 0
        self.filled = 0
