# -*- coding: utf-8 -*-
"""把自检里某个 `def _xxx():` 单独抽出来跑一次。

自检整体要建 QApplication + 连柜台，界面开着的时候不能跑；但新增的**纯逻辑**
项（不碰 Qt、不碰行情）完全可以单独验一遍，省得「写完就提交、明天才发现红」。
用法：python _tools/_run_one_check.py _cross_cfg_passthrough
"""
import io, os, re, sys, textwrap
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

name = sys.argv[1]
path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                    "ttrade", "selftest.py")
src = io.open(path, encoding="utf-8").read()
m = re.search(r"^    def %s\(\)(?: -> [^:\n]+)?:\n(.*?)(?=^    (?:def |check\(|# ----))" % re.escape(name),
              src, re.S | re.M)
if not m:
    raise SystemExit(f"自检里找不到 {name}")
body = "def %s():\n%s" % (name, m.group(1))
# 自检模块的顶层 import 不在抽取范围内，但用例里常直接用 `os` / `sys` / `time`
# （`selftest.py` 自己是顶层 import 的）—— 漏了就是 `NameError: name 'os' is not
# defined`，看着像用例坏了，其实是抽取器没带上命名空间。常用的几个也一并塞进去。
import json, time, traceback
from ttrade.strategy_runner import PortfolioRunner, SlotState
from ttrade import strategy_store as SStore
ns = {"os": os, "sys": sys, "json": json, "time": time,
      "traceback": traceback, "PortfolioRunner": PortfolioRunner,
      "SlotState": SlotState, "SStore": SStore}
exec(compile(textwrap.dedent(body), "<extract>", "exec"), ns)
out = ns[name]()
print("[PASS]", out)
