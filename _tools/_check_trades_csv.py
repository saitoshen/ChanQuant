# -*- coding: utf-8 -*-
"""交易记录「导出 CSV」：导出的内容必须就是表格里看到的那一份。

用户 2026-12-04 要求：「在组合报告和策略的回测报告的交易记录页那边增加一个
把交易记录导出到 CSV 文件的功能」。

两件事必须钉住：

1. **数字写成真数字**。界面上金额是 `+1,234`（带千分位），原样写进 CSV 会被
   Excel 当文本，求和 / 排序全废 —— 这是「导出」最容易被做成废功能的地方。
2. **导的是当前那张表**。表格已经按「看哪一条腿」过滤并按开仓时间排过序，
   另起一条从 `self.trades` 重新筛的路，两边迟早漂（组合报告的腿是策略名、
   截面是品种名，判据本来就有两套）。

    python _tools/_check_trades_csv.py
"""
import csv
import os
import sys
import tempfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtWidgets import QApplication  # noqa: E402

BAD = []


def ok(cond, msg):
    if not cond:
        BAD.append(msg)


def main() -> int:
    app = QApplication.instance() or QApplication([])
    from PySide6.QtWidgets import QFileDialog, QMessageBox, QTableWidgetItem

    from gui import result_view as RV

    # ---------------------------------------------- 1. 单元格转换
    ok(RV._csv_cell("+1,234") == 1234, f"+1,234 没转成数字：{RV._csv_cell('+1,234')!r}")
    ok(RV._csv_cell("-3,210") == -3210, "负数千分位没转")
    ok(RV._csv_cell("1,234.5") == 1234.5, "小数千分位没转")
    ok(RV._csv_cell("—") == "", "空值 `—` 应写空串")
    ok(RV._csv_cell("买入开多") == "买入开多", "文本列被改了")
    ok(RV._csv_cell("") == "", "空串没保持")
    ok(RV._csv_cell("2026-10-22") == "2026-10-22", "日期列被当成数字")

    tmp = tempfile.mkdtemp(prefix="cq_csv_")
    target = os.path.join(tmp, "out.csv")

    # 别弹真对话框（自检会卡死）
    told = []
    QMessageBox.information = staticmethod(lambda *a, **k: told.append(a[2:]))
    QMessageBox.warning = staticmethod(lambda *a, **k: told.append(("WARN",) + a[2:]))
    QFileDialog.getSaveFileName = staticmethod(lambda *a, **k: (target, ""))

    # 按钮必须真的接上了槽（只加控件不接线 = 点了没反应）。类方法换成记录器，
    # 点一下看有没有进去 —— `receivers()` 只吃信号名字符串，拿 SignalInstance 会
    # TypeError，别的判据都绕。
    _probe = RV.ResultView("single")
    _probe_page = _probe._build_trades_page()      # 留住引用，否则 QWidget 被回收
    _hits = []
    _orig = RV.ResultView._export_trades_csv
    RV.ResultView._export_trades_csv = lambda self: _hits.append(True)
    try:
        _probe.btn_trades_csv.click()
    finally:
        RV.ResultView._export_trades_csv = _orig
    ok(_hits == [True], "导出按钮点了没反应（clicked 没接到槽上）")

    for kind in ("single", "portfolio"):
        view = RV.ResultView(kind)
        page = view._build_trades_page()
        ok(getattr(view, "btn_trades_csv", None) is not None,
           f"{kind}：交易记录页没有导出按钮")
        ok(view.btn_trades_csv.text() == "导出 CSV",
           f"{kind}：按钮文案是 {view.btn_trades_csv.text()!r}")

        tbl = view.tbl_trades
        cols = tbl.columnCount()
        tbl.setRowCount(2)
        vals = ["1", "rb2601", "买入开多", "2026-10-22", "3,150",
                "2026-11-05", "3,280", "5", "+3,200", "80", "+3,120", "42",
                "进场：突破 ｜ 出场：止损"]
        for r in range(2):
            for c in range(cols):
                tbl.setItem(r, c, QTableWidgetItem(vals[c] if c < len(vals) else ""))

        if os.path.isfile(target):
            os.remove(target)
        told.clear()
        view._export_trades_csv()
        ok(os.path.isfile(target), f"{kind}：没写出文件")
        if os.path.isfile(target):
            raw = open(target, "rb").read()
            ok(raw.startswith(b"\xef\xbb\xbf"),
               f"{kind}：没有 UTF-8 BOM，Excel 打开中文会乱码")
            with open(target, encoding="utf-8-sig", newline="") as fh:
                rows = list(csv.reader(fh))
            ok(len(rows) == 3, f"{kind}：行数 {len(rows)}（表头 + 2 笔）")
            ok(rows[0][0] == "#", f"{kind}：表头第一列是 {rows[0][0]!r}")
            ok("备注" in rows[0], f"{kind}：表头里没有「备注」列：{rows[0]}")
            data = rows[1]
            ok(data[4] == "3150", f"{kind}：开仓价写成 {data[4]!r}（千分位没去掉？）")
            ok(data[8] == "3200", f"{kind}：收益写成 {data[8]!r}")
            ok(data[1] == "rb2601" or kind == "single", f"{kind}：第二列被改了：{data[1]}")
        page.deleteLater()
        view.deleteLater()

    # ---------------------------------------------- 2. 空表不写文件
    view = RV.ResultView("single")
    _empty_page = view._build_trades_page()        # 同样要留住
    view.tbl_trades.setRowCount(0)
    if os.path.isfile(target):
        os.remove(target)
    told.clear()
    view._export_trades_csv()
    ok(not os.path.isfile(target), "空表也写了个文件出来")
    ok(bool(told), "空表时没给任何提示（用户会以为按钮坏了）")

    # ---------------------------------------------- 3. 默认文件名
    nm = view._trades_csv_default()
    ok(nm.endswith(".csv"), f"默认文件名不是 .csv：{nm}")
    ok("交易记录" in nm, f"默认文件名里没有「交易记录」：{nm}")

    if BAD:
        print("FAIL")
        for m in BAD:
            print("  -", m)
        raise SystemExit(1)
    print("OK  交易记录导出：单策略 / 组合都有按钮，数字去千分位，BOM，空表不写")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
