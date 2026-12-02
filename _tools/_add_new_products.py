"""把天勤新上市的品种补进库：SO（郑商所 葵花籽油）、LI（广期所 氢氧化锂）。

用法：python _tools/_add_new_products.py

绕开 `download_tq.pick_pairs()` 的本地品种池过滤（新品种还没进池、
成交额也还没起来），直接把 (品种, 交易所) 传给同一条下载管线。
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

PAIRS = [("SO", "CZCE"), ("LI", "GFEX")]


def main() -> int:
    sys.argv = ["download_tq.py", "--main", "1d,5m,1h", "--years", "2",
                "--switch", "--force-switch"]
    import download_tq as D
    D.pick_pairs = lambda symbols=None, all_=False: list(PAIRS)   # noqa: ARG005
    return D.main()


if __name__ == "__main__":
    raise SystemExit(main())
