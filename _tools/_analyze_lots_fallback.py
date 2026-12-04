# -*- coding: utf-8 -*-
"""SEED 行里「theory 手数」到底来自锁存值还是当根现算。

判据：`target` 的绝对值应当等于 `theo_lots`（锁存）。若出现 `theo_lots=0` 而
`target != 0`，说明 `_theo_lots_qty()` 走了 fallback —— 那个值就是**当根现算**的，
每次加载 / 每根 bar 都会轻微变。
"""
import collections
import re
import sys

LOG = sys.argv[1] if len(sys.argv) > 1 else r"C:\Users\Administrator\AppData\Local\ChanQuant\logs\live.log"
BODY = re.compile(r"\[(?P<sym>[A-Z]+_[A-Z]+)\]：target=(?P<t>-?\d+) signal=(?P<s>-?\d+) "
                  r"theo_lots=(?P<tl>\d+) theo_sig=(?P<ts>-?\d+) lots=(?P<l>-?\d+)")

rows = []
for ln in open(LOG, encoding="utf-8", errors="replace"):
    if "[SEED]" not in ln:
        continue
    m = BODY.search(ln)
    if m:
        rows.append(m.groupdict())

print(f"带品种键的 SEED 行：{len(rows)}（旧格式没品种键的不计）")
if not rows:
    raise SystemExit(0)

fb = [r for r in rows if int(r["tl"]) == 0 and int(r["t"]) != 0]
print(f"走了 fallback（theo_lots=0 但 target≠0）：{len(fb)}")
for r in fb[:5]:
    print("   ", r)

diff = [r for r in rows if int(r["t"]) != 0 and abs(int(r["t"])) != int(r["tl"])]
print(f"|target| ≠ theo_lots 的行：{len(diff)}（这些数不是锁存值）")

by_sym = collections.defaultdict(set)
for r in rows:
    by_sym[r["sym"]].add((int(r["t"]), int(r["tl"])))
print("\n每个品种出现过的 (target, theo_lots) 组合（>1 说明两次加载结论不同）：")
for sym, combos in sorted(by_sym.items()):
    if len(combos) > 1:
        print(f"  {sym}: {sorted(combos)}")
