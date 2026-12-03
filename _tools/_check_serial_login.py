# -*- coding: utf-8 -*-
"""多账户登录必须**串行**：先 CTP，再天勤，最后融航，一户一户连。

用户 2026-12-03 17:57：「账户定时的登陆账户，不要一下子同时登陆所有账户，串行
登陆账户，一个接一个，先登陆 CTP 的账户，再登陆天勤，再登陆融航账户。」

以前 `LiveController.start()` 是 for 循环里逐个 `_start_one()` —— 线程全起，
4 个账户几乎同一刻 Init 连前置（2026-11-27 就是这么挂的：「登录全部」并发建连
失败）。这里钉三件事：

1. 一批账户进来只**立刻起一户**，且是 CTP；
2. 这一户结束（就绪 / 失败 / 线程退出）才起下一户，顺序是 CTP → 天勤 → 融航；
3. 队列排空时发一次 `all_ready` —— 定时登录要等这一刻才启动策略（以前是
   「第一个连上就启」，对着还没连上的柜台下单）。

    python _tools/_check_serial_login.py
"""
import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtWidgets import QApplication  # noqa: E402

BAD = []


def ok(cond, msg):
    if not cond:
        BAD.append(msg)


class Spec:
    def __init__(self, name, backend):
        self.name = name
        self.backend = backend


def main() -> int:
    app = QApplication.instance() or QApplication([])
    from gui.live import LOGIN_ORDER, LiveController, _login_rank

    ok(LOGIN_ORDER == {"ctp": 0, "tq": 1, "rohon": 2},
       f"登录顺序被改了：{LOGIN_ORDER}")
    ok(_login_rank(Spec("x", "ctp")) < _login_rank(Spec("y", "tq"))
       < _login_rank(Spec("z", "rohon")), "排序权重不是 CTP < 天勤 < 融航")
    ok(_login_rank(Spec("w", "xxx")) == len(LOGIN_ORDER), "认不出的后端没排到最后")
    # 没有 `backend` 属性的（老 spec / 纯行情会话）默认当天勤 —— 别排到最后
    ok(_login_rank(object()) == LOGIN_ORDER["tq"], "缺 backend 的没按天勤处理")

    ctl = LiveController()
    started = []
    ctl._start_one = lambda spec, name, *a: started.append(name)
    ready = []
    ctl.all_ready.connect(lambda: ready.append(True))

    # 故意把勾选顺序打乱：融航、天勤、CTP
    specs = [Spec("融航A", "rohon"), Spec("天勤A", "tq"), Spec("CTPA", "ctp")]
    ctl.start(specs, "RB", "SHFE", "5m")
    ok(started == ["CTPA"], f"第一批起的是 {started}（应只起 CTP 那一个）")
    ok(not ready, "还没连完就发了 all_ready")

    # 逐个结束
    ctl._login_step_done("CTPA")
    ok(started == ["CTPA", "天勤A"], f"第二户起的是 {started}")
    # 同一户重复回调（失败之后线程还会再退一次）不许把队列吃掉两格
    ctl._login_step_done("CTPA")
    ok(started == ["CTPA", "天勤A"], f"重复回调把队列吃了：{started}")

    ctl._login_step_done("天勤A")
    ok(started == ["CTPA", "天勤A", "融航A"], f"第三户起的是 {started}")
    ok(not ready, "最后一户还没结束就发了 all_ready")

    ctl._login_step_done("融航A")
    ok(len(started) == 3, f"多起了账户：{started}")
    ok(ready == [True], f"队列排空后没发（或发了多次）all_ready：{ready}")

    # 单账户：立刻起，结束就 all_ready
    ctl2 = LiveController()
    one = []
    ctl2._start_one = lambda spec, name, *a: one.append(name)
    got = []
    ctl2.all_ready.connect(lambda: got.append(True))
    ctl2.start(Spec("单独", "tq"), "RB", "SHFE", "5m")
    ok(one == ["单独"], f"单账户没立刻起：{one}")
    ctl2._login_step_done("单独")
    ok(got == [True], f"单账户结束没发 all_ready：{got}")

    if BAD:
        print("FAIL")
        for m in BAD:
            print("  -", m)
        return 1
    print("OK  串行登录：一次一户、CTP→天勤→融航、重复回调不吃队列、排空发 all_ready")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
