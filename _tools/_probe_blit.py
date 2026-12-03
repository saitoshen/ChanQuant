"""离线验证 K 线 blit 快路径（不依赖窗口 / 真实回测）。"""
import logging
import sys

sys.path.insert(0, r"D:/ChanQuant-Dev")
import numpy as np
import pandas as pd
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.collections import LineCollection, PolyCollection
from matplotlib.figure import Figure

from gui.result_view import ResultView

logging.basicConfig(level=logging.DEBUG, format="%(levelname)s %(name)s: %(message)s")


class CV:
    def __init__(self, c, fig):
        self._c, self.fig = c, fig

    def draw(self):
        self._c.draw()

    def copy_from_bbox(self, b):
        return self._c.copy_from_bbox(b)

    def restore_region(self, b):
        return self._c.restore_region(b)

    def blit(self, b):
        return self._c.blit(b)


class Fake:
    pass


def build(n=3):
    f = Fake()
    fig = Figure(figsize=(6, 3), dpi=100)
    cv = FigureCanvasAgg(fig)
    ax = fig.add_subplot(211)
    axv = fig.add_subplot(212, sharex=ax)
    x = np.arange(n)
    o = np.array([10.0, 11, 12])
    h = np.array([11.0, 12, 13])
    l = np.array([9.0, 10, 11])
    c = np.array([10.5, 11.5, 12.2])
    v = np.array([100.0, 200, 300])
    wick = LineCollection(np.stack([np.column_stack([x, l]), np.column_stack([x, h])], 1))
    ax.add_collection(wick)
    verts = np.stack([np.column_stack([x - .3, np.minimum(o, c)]),
                      np.column_stack([x - .3, np.maximum(o, c)]),
                      np.column_stack([x + .3, np.maximum(o, c)]),
                      np.column_stack([x + .3, np.minimum(o, c)])], 1)
    body = PolyCollection(verts)
    ax.add_collection(body)
    vverts = np.stack([np.column_stack([x - .3, np.zeros(n)]),
                       np.column_stack([x - .3, v]),
                       np.column_stack([x + .3, v]),
                       np.column_stack([x + .3, np.zeros(n)])], 1)
    vol = PolyCollection(vverts)
    axv.add_collection(vol)
    ax.set_xlim(-1, n)
    ax.set_ylim(8, 14)
    axv.set_ylim(0, 400)

    f.canvas_k = CV(cv, fig)
    f._k_axes = [ax, axv]
    f._k_wick, f._k_body, f._k_vol = wick, body, vol
    f._k_bars = pd.DataFrame({"open": o, "high": h, "low": l, "close": c, "volume": v})
    f._k_live = None
    f._k_bg = None
    ResultView._k_prepare_blit(f)
    return f


f = build()
assert f._k_bg is not None, "背景没存上"
assert f._k_live and f._k_live["n"] == 3

f._k_bars.loc[2, ["open", "high", "low", "close", "volume"]] = [12.0, 13.6, 11.0, 13.5, 500.0]
ok = ResultView._k_blit_last(f)
print("blit ok =", ok)
assert ok, "blit 路径没走通（会回落到整图重建，等于没优化）"
seg = f._k_wick.get_segments()[-1]
print("影线末段 =", seg.tolist())
assert abs(seg[1][1] - 13.6) < 1e-9
verts = f._k_body.get_paths()[-1].vertices
print("实体末根 =", verts.tolist())
assert abs(verts[2][1] - 13.5) < 1e-9
vv = f._k_vol.get_paths()[-1].vertices
print("量柱末根 =", vv.tolist())
assert vv[1][1] == 500.0

f._k_bars.loc[2, "high"] = 14.5
print("出界时 =", ResultView._k_blit_last(f))
assert ResultView._k_blit_last(f) is False
print("\n[ OK ] blit 快路径可用：顶点原地改、出界自动回落")
