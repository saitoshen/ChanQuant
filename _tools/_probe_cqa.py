# -*- coding: utf-8 -*-
"""针对性验证 .cqa 导入导出（不跑全量自检，不碰真实 accounts.json）。"""
import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ttrade import portable as P
from ttrade import tqlive as TQ


def main() -> int:
    td = tempfile.mkdtemp(prefix="probe_cqa_")
    old = TQ.accounts_path
    try:
        TQ.accounts_path = lambda: os.path.join(td, "accounts.json")
        mine = TQ.AccountSpec(name="本机原有", kind="kq", user="u0")
        other = TQ.AccountSpec(
            name="导入CTP", kind="ctp", user="u", password="pw",
            broker_id="9999", account_id="123", account_password="pw2",
            md_front="tcp://md", td_front="tcp://td", app_id="app", auth_code="auth")
        TQ.save_accounts([mine, other])
        p = os.path.join(td, "x.cqa")
        print("导出条数:", P.export_accounts([other], p))
        with open(p, encoding="utf-8") as fh:
            raw = json.load(fh)
        print("format:", raw["format"], "字段数:", len(raw["accounts"][0]))
        TQ.save_accounts([mine])
        rep = P.import_accounts(p)
        got = TQ.load_accounts()
        print("导入:", rep.summary().replace("\n", " | "))
        print("账户顺序:", [s.name for s in got])
        print("CTP 字段:", got[1].td_front, got[1].app_id, got[1].account_password)
        raw["accounts"][0]["password"] = "newpw"
        with open(p, "w", encoding="utf-8") as fh:
            json.dump(raw, fh)
        rep = P.import_accounts(p, overwrite=False)
        print("不覆盖:", rep.summary().replace("\n", " | "),
              "密码=", TQ.load_accounts()[1].password)
        rep = P.import_accounts(p)
        print("覆盖:", rep.ok, "密码=", TQ.load_accounts()[1].password)
        assert got[1].td_front == "tcp://td"
        assert TQ.load_accounts()[1].password == "newpw"
    finally:
        TQ.accounts_path = old
        shutil.rmtree(td, ignore_errors=True)
    print("PROBE_OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
