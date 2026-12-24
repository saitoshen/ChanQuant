import os
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pandas as pd
from PySide6.QtCore import QCoreApplication

from gui.cross_refresh import CrossRefresh


class CrossRefreshTests(unittest.TestCase):
    def test_refresh_retries_errors_and_observes_revisions(self):
        app = QCoreApplication.instance() or QCoreApplication([])
        index = pd.date_range("2024-01-01", periods=10)
        base = pd.DataFrame({"close": range(10)}, index=index)
        live = {"A": base.copy(), "B": base.copy()}
        feed = SimpleNamespace(bars=lambda sym, ex, period: live[sym].copy())
        refresh = CrossRefresh()
        results, errors = [], []
        refresh.ready.connect(results.append)
        refresh.failed.connect(errors.append)
        attempts = []

        def run(*args, **kwargs):
            attempts.append(1)
            return SimpleNamespace(ok=len(attempts) > 1, error="retry")

        def wait_idle():
            deadline = time.monotonic() + 5
            while refresh.busy and time.monotonic() < deadline:
                app.processEvents()
                time.sleep(.005)
            self.assertFalse(refresh.busy)

        with patch("ttrade.market_feed.MarketFeed.peek", return_value=feed), \
             patch("ttrade.barclock.tail_is_live", return_value=False), \
             patch("ttrade.frame_build.build_frame", side_effect=lambda b, l, *a, **k: l), \
             patch("ttrade.cross.run", side_effect=run):
            try:
                cfg = SimpleNamespace(period="1d_tq", step1_period="", step2_period="")
                refresh.start(cfg, None, live, lambda k, p: base, "")
                refresh.timer.stop()
                wait_idle()
                self.assertEqual(errors, ["retry"])
                refresh.poll()
                wait_idle()
                self.assertEqual(len(results), 1)
                refresh.poll()
                wait_idle()
                self.assertEqual(len(attempts), 2)
                live["A"].iloc[-1, 0] += 1
                refresh.poll()
                wait_idle()
                self.assertEqual(len(results), 2)
            finally:
                refresh.stop()


if __name__ == "__main__":
    unittest.main()
