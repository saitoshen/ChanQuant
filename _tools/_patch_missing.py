"""重写 `_missing_today()`：按交易时段判，不再用「自然日时刻并集」当模板。

2026-12-09 用户两次指出：①这个判断只该在策略加载启动时做；②要么判据错、要么
没补到数据，两者都要修。`_tools/_probe_sn_1h.py` 已确认判据错：模板把「周五凌晨
有 00:00」套到周一头上，而周日晚不开夜盘、周一凌晨本来就没有。
"""
import sys

P = "ttrade/strategy_runner.py"
raw = open(P, "rb").read()
CRLF = b"\r\n" in raw
text = raw.decode("utf-8")
if CRLF:
    text = text.replace("\r\n", "\n")
lines = text.split("\n")

i0 = None
for k, ln in enumerate(lines):
    if ln.strip().startswith("def _missing_today("):
        i0 = k
        break
if i0 is None:
    sys.exit("没找到 def _missing_today(")
i1 = None
for k in range(i0 + 1, i0 + 120):
    if lines[k].strip() == "return out":
        i1 = k
        break
if i1 is None:
    sys.exit("没找到函数体的 return out")
if lines[i0].strip() != "def _missing_today(self, df: pd.DataFrame, exp) -> list:":
    sys.exit(f"签名不是预期的：{lines[i0]!r}")

new = '''    def _missing_today(self, st: SlotState, df: pd.DataFrame, exp) -> list:
        """最近几根里，**交易时段内**该有却没有的 bar 起点。

        🔴 这个判据 2026-12-09 被用户点了两次，两次都对：

        ① **不该每根 bar 都判**。补数一旦成功，那段数据就常驻在策略的内存帧里，
           之后不会自己变残。原来这里每根 bar 都跑，命中就丢 `last_bar` 重试，
           于是一个历史老洞能把一条策略**永久**钉在降级帧上（sn 1h 整天挂着
           「先补历史再算信号」，理论仓一次都不写）。现在只在**冷启动、还没播种**
           时判 —— 那才是「帧残了就会播错理论仓」的那一刻（SBBox 12-09 现场）。

        ② **判据本身错了**。原来是「拿最近 6 个自然日的时刻并集当模板」，而某个
           自然日有没有 `00:00` 取决于**前一晚开不开夜盘**：周四/周五凌晨有（前一晚
           有夜盘），周日和周一凌晨**没有**（周末晚上不开市）。模板里只要有
           `00:00`，周一就永远被判「缺 1 根」。
           锡的实测（`_tools/_probe_sn_1h.py`）：12-07 周一只有 09/10/11/13/14，
           而当时界面挂的正是「sn多因子策略 1h：最近一个交易日缺 1 根（12-07 00:00）」。

        现在按**交易时段**判：只看相邻两根之间空出来的那些「整周期时刻」，落在
        这个品种的交易时段内才算缺口。三条过滤把「本来就没有」挡在外面：
        - 周末自然日不算（交易所不开市）；
        - 凌晨那几根看前一晚（`barclock.night_dead`）；
        - 空档超过 48 个周期不判 —— 那是长假 / 停牌，不是补数漏了一段。
        """
        sec = barclock.rt_sec(st.cfg.period)
        if sec <= 0 or df is None or len(df) < 3:
            return []
        try:
            segs = symbols_info.session_ranges(st.cfg.symbol, st.cfg.exchange)
        except Exception:                    # noqa: BLE001
            return []
        if not segs:
            return []
        idx = df.index if exp is None else df.index[df.index <= exp]
        if len(idx) < 3:
            return []
        step = pd.Timedelta(seconds=sec)
        out: list = []
        for t1, t2 in zip(idx[-25:-1], idx[-24:]):
            gap = t2 - t1
            if gap <= step * 1.5 or gap > step * 48:
                continue
            t = t1 + step
            while t < t2:
                if (t.weekday() < 5
                        and barclock.has_session(t, st.cfg.symbol, st.cfg.exchange)
                        and not barclock.night_dead(t)):
                    out.append(t)
                t += step
        return out'''

lines[i0:i1 + 1] = new.split("\n")
out = "\n".join(lines)
if CRLF:
    out = out.replace("\n", "\r\n")
open(P, "wb").write(out.encode("utf-8"))
print(f"OK: 第 {i0 + 1}~{i1 + 1} 行（{i1 - i0 + 1} 行）重写完成")
