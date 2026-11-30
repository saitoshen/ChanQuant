# -*- coding: utf-8 -*-
"""按「模块级只有 selftest.py 顶层 import 的那些名字」来跑一条自检用例。

`_tools/_run_one_check.py` 为了方便会往命名空间里塞 `os` / `SR` / `SStore`，
于是**用例里少写 import 也照样过** —— 2026-11-30 就这么漏了一次：本地单跑全绿，
CI 上 `NameError: name 'PortfolioRunner' is not defined`。

这里只塞 `selftest.py` 顶层真正 import 的那几个（`os/sys/json/time/traceback`），
其余一律不给：用例要 `SR` 就得自己 `from ttrade import strategy_runner as SR`。

    python _tools/_check_one_strict.py _day_limit_per_exchange
"""
import io
import os
import re
import sys
import textwrap

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

name = sys.argv[1]
root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
src = io.open(os.path.join(root, "ttrade", "selftest.py"), encoding="utf-8").read()
m = re.search(r"^    def %s\(\)(?: -> [^:\n]+)?:\n(.*?)(?=^    (?:def |check\(|# ----))"
              % re.escape(name), src, re.S | re.M)
if not m:
    raise SystemExit(f"自检里找不到 {name}")
body = "def %s():\n%s" % (name, m.group(1))
import json  # noqa: E402
import time  # noqa: E402
import traceback  # noqa: E402

# 只给 selftest.py 顶层的 import，多一个都不给
ns = {"os": os, "sys": sys, "json": json, "time": time, "traceback": traceback}
exec(compile(textwrap.dedent(body), "<strict>", "exec"), ns)
print("[PASS-strict]", ns[name]())
