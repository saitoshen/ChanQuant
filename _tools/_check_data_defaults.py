# -*- coding: utf-8 -*-
"""数据管理页「打开时的默认选项」是否等于用户 2026-12-03 指定的那套。

用户拿截图指定了数据源卡上这一整块：天勤 / 只勾日线 / 近 1 周 / 真实合约 ✓ /
基本面 EDB ✗ / 期权 ✓。

两个容易写错的地方：

1. **天勤只服务国内期货**，而这一页默认市场是美股 ⇒ 「默认数据源」不能写死成
   天勤，必须跟着市场走（美股 → Tushare，期货 / A 股 → 天勤）。写死的话
   `_sync_controls` 会在建构造到一半时把它切回去，还会 `_log` 一句 —— 而那时
   日志控件还没建好，直接把启动打崩（实拍时就是这么炸的）。
2. **用户亲手选过就不再自动切**。拿 `currentIndexChanged` 当「选过」的判据是错的：
   程序自己 setCurrentIndex 也会发这个信号，一次 `_apply_market` 就锁死。

    python _tools/_check_data_defaults.py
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


def main() -> int:
    app = QApplication.instance() or QApplication([])
    from gui.data_page import SRC_TQ, SRC_TUSHARE, DataPage

    page = DataPage()
    page.setStyleSheet(os.environ.get("QSS", ""))

    # ---- 1. 那一整块的默认勾选 ----
    ok(page.chk_periods["1d"].isChecked(), "周期默认没勾日线")
    ok(not page.chk_periods["1h"].isChecked(), "1 小时默认被勾了（用户要的是只勾日线）")
    ok(not page.chk_periods["5m"].isChecked(), "5 分钟默认被勾了（用户要的是只勾日线）")
    ok(page.cb_tq_range.currentData() == 7,
       f"回溯默认是 {page.cb_tq_range.currentData()!r} 天（应为 7 = 近 1 周）")
    ok(page.chk_tq_contracts.isChecked(), "真实合约默认没勾")
    ok(not page.chk_tq_edb.isChecked(), "基本面 EDB 默认被勾了（用户要的是不勾）")
    ok(page.chk_tq_options.isChecked(), "期权默认没勾")

    # ---- 2. 默认数据源跟着市场走 ----
    page.set_market("cn", "国内期货", "")
    ok(page.cb_source.currentData() == SRC_TQ,
       f"切到国内期货后数据源是 {page.cb_source.currentData()!r}，应为天勤")
    ok(not page.chk_periods["1d"].isHidden(), "天勤那一路的周期勾没显示出来")

    page.set_market("us", "美股", "")
    ok(page.cb_source.currentData() == SRC_TUSHARE,
       f"切到美股后数据源是 {page.cb_source.currentData()!r}，应为 Tushare")

    page.set_market("cn_stock", "A 股", "")
    ok(page.cb_source.currentData() == SRC_TQ,
       "切到 A 股后数据源不是天勤")

    # ---- 3. 用户亲手选过之后不许再被抢方向盘 ----
    page.set_market("cn", "国内期货", "")
    page._on_src_picked()                       # 模拟用户在下拉里点了 Tushare
    i = page.cb_source.findData(SRC_TUSHARE)
    page.cb_source.setCurrentIndex(i)
    page.set_market("us", "美股", "")
    page.set_market("cn", "国内期货", "")
    ok(page.cb_source.currentData() == SRC_TUSHARE,
       "用户选过 Tushare 之后切市场又被自动改回天勤了")

    if BAD:
        print("FAIL")
        for m in BAD:
            print("  -", m)
        return 1
    print("OK  默认选项：天勤/日线/近1周/合约✓/EDB✗/期权✓；源跟市场走；选过不抢")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
