"""验证：天勤补单根日线（本地库没覆盖到昨天时走这条路）。带超时兜底。"""
import os
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

RESULT = {}


def _job():
    try:
        from ttrade import closeeq

        RESULT["conv"] = (closeeq._tq_contract("SHFE.ag2702", "2026-12-09"),
                          closeeq._tq_api_symbol("AG2702.SHF"))
        for con in ("AG2702.SHF", "RB2612.SHF"):
            RESULT[con] = closeeq._tq_fetch_close(con, "2026-12-09")
    except Exception as exc:      # noqa: BLE001
        RESULT["err"] = f"{type(exc).__name__}: {exc}"


t = threading.Thread(target=_job, daemon=True)
t.start()
t.join(60)
if t.is_alive():
    print("TIMEOUT: 60 秒没回来（天勤在等行情）")
for k, v in RESULT.items():
    print(k, "=", v)
sys.stdout.flush()
os._exit(0)
