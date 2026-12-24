"""Session-scoped caches for live research and replay views."""
from collections import OrderedDict

from ttrade.factor_strategy import FactorSignalCache
from ttrade.tqlive import LiveFramePrefix


class LiveAnalysisCache:
    """Keep view state separate from the trading engine and from other sessions."""

    def __init__(self, capacity=128):
        self.capacity = max(1, int(capacity))
        self.frames = OrderedDict()
        self.signals = OrderedDict()

    def _get(self, table, key, factory):
        if key not in table:
            if len(table) >= self.capacity:
                table.popitem(last=False)
            table[key] = factory()
        table.move_to_end(key)
        return table[key]

    def frame(self, symbol_key, period):
        return self._get(self.frames, (str(symbol_key), str(period)), LiveFramePrefix)

    def signal(self, symbol_key, period, config):
        # A changed strategy or parameter set gets a fresh checkpoint.
        return self._get(self.signals, (str(symbol_key), str(period), repr(config)),
                         FactorSignalCache)

    def clear(self):
        self.frames.clear()
        self.signals.clear()
