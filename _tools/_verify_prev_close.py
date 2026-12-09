"""核对「昨收」三级取数：本地具体合约 → 天勤补 → 品指数兜底。"""
import os
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

RESULT = {}


def _job():
    from ttrade import closeeq

    cases = ["SHFE.ag2702", "SHFE.rb2601", "DCE.i2705", "CZCE.SA701"]
    for c in cases:
        con = closeeq._tq_contract(c, "2026-12-09")
        local, lday = closeeq._contract_close_before(con, "2026-12-09") if con else (0, "")
        px = closeeq.prev_close_px(c, "", "2026-12-09")
        RESULT[c] = (con, local, lday, round(px, 2))
    # 品指数兜底（合约代码认不出来时）
    RESULT["兜底 KQ.m@SHFE.rb"] = closeeq.prev_close_px("KQ.m@SHFE.rb", "RB", "2026-12-09")


t = threading.Thread(target=_job, daemon=True)
t.start()
t.join(90)
if t.is_alive():
    print("TIMEOUT")
for k, v in RESULT.items():
    print(f"{k:22s} {v}")
sys.stdout.flush()
os._exit(0)
