import time, sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from ttrade import contracts as C
from ttrade.auxbuild import _root
d = __import__("os").path.join(_root(None), "data_futures")
print("dir:", d, "csv:", len([f for f in os.listdir(d) if f.endswith('.csv')]))
t0 = time.perf_counter(); a = C.trading_days(d); t1 = time.perf_counter()
b = C.trading_days(d); t2 = time.perf_counter()
c = C.trading_days(d); t3 = time.perf_counter()
print(f"冷 {1000*(t1-t0):.0f}ms  热1 {1000*(t2-t1):.3f}ms  热2 {1000*(t3-t2):.3f}ms")
print("天数", len(a), "一致", a == b == c, "首末", a[0], a[-1])
st = C._days_stamp(d); print("stamp", st)
