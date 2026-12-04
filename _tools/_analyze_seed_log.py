# -*- coding: utf-8 -*-
"""从 live.log 里还原「每次重新加载时 SEED 播成了什么」，看它到底在哪一步变。

`[SEED]` 那行是 2026-12-02 为「理论恒 0」加的诊断，但只打了策略名、没打品种，
所以这里只能比较**同一批（同一次加载）里各品种的分布**：把每次加载的 target
列表排序后打印，相邻两次一比就能看出「换了几个品种」。
"""
import collections
import re
import sys

LOG = sys.argv[1] if len(sys.argv) > 1 else r"C:\Users\Administrator\AppData\Local\ChanQuant\logs\live.log"
TS = re.compile(r"(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)")
BODY = re.compile(
    r"target=(-?\d+) signal=(-?\d+) theo_lots=(\d+) theo_sig=(-?\d+) "
    r"lots=(\d+) frame_ok=(\w+)")

rows = []
for ln in open(LOG, encoding="utf-8", errors="replace"):
    if "[SEED]" not in ln:
        continue
    m1, m2 = TS.search(ln), BODY.search(ln)
    if not (m1 and m2):
        continue
    rows.append((m1.group(1),) + m2.groups())

print(f"SEED 行 {len(rows)}")
if not rows:
    raise SystemExit(0)

# 同一次加载 = 1 秒窗口内的整批
batches = []
cur, base = [], None
for r in rows:
    t = r[0]
    if base is None or t <= base:
        base = t
    cur.append(r)
    batches.append(r)
# 按秒分桶（同一秒 = 同一批）
by_ts = collections.OrderedDict()
for r in rows:
    by_ts.setdefault(r[0], []).append(r)

print(f"不同秒 {len(by_ts)}；按分钟汇总最后 12 组：")
by_min = collections.OrderedDict()
for t, items in by_ts.items():
    by_min.setdefault(t[:16], []).extend(items)
mins = list(by_min.items())[-12:]
prev = None
for mn, items in mins:
    tg = sorted(int(x[1]) for x in items)
    nz = sum(1 for v in tg if v != 0)
    line = f"{mn}  条数={len(items):3d}  非空={nz:3d}  target 分布={collections.Counter(tg).most_common(6)}"
    print(line)
    if prev is not None and len(prev) == len(tg):
        diff = sum(1 for a, b in zip(prev, tg) if a != b)
        print(f"          与上一组相比：{diff} 个品种的 target 变了")
    prev = tg

# frame_ok=False 的比例：降级帧那几轮根本不算信号，理论会停在旧值
bad = sum(1 for r in rows if r[6] != "True")
print(f"\nframe_ok=False 的 SEED 行：{bad}/{len(rows)}")
# 手数一致性：theo_lots 与 lots 不同的比例（前者是锁存、后者是当根现算）
mismatch = sum(1 for r in rows if abs(abs(int(r[1])) - int(r[3])) > 1e-9 and int(r[1]) != 0)
print(f"target 的绝对值 ≠ theo_lots 的行：{mismatch}（>0 说明有别的路径改了 target，"
      f"比如盘中触发 _ib_arm）")
