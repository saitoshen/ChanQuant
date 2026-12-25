"""Bounded, process-wide workers. Only the runner thread owns live slots and APIs."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import os
import threading
import time

from ttrade import factor_strategy as fstrat


class Pool:
    """No backlog inside the executor. Leave capacity for live bars during startup."""

    def __init__(self, size, name, seed_limit=None):
        self.size = size
        self._executor = ThreadPoolExecutor(max_workers=size, thread_name_prefix=name)
        self._capacity = threading.BoundedSemaphore(size)
        self._cold = threading.BoundedSemaphore(seed_limit or size)

    def submit(self, fn, *args, seed=False):
        if seed and not self._cold.acquire(False):
            return None
        if not self._capacity.acquire(False):
            if seed:
                self._cold.release()
            return None

        def release(_):
            self._capacity.release()
            if seed:
                self._cold.release()
        try:
            future = self._executor.submit(fn, *args)
        except BaseException:
            release(None)
            raise
        future.add_done_callback(release)
        return future


def _workers():
    try:
        return max(0, min(4, int(os.getenv("CHANQUANT_SIGNAL_WORKERS", "4"))))
    except ValueError:
        return 4


WORKERS = _workers()
SIGNALS = Pool(WORKERS, "live-signal", max(1, WORKERS // 2)) if WORKERS else None
HISTORY = Pool(2, "live-history")


@dataclass
class Inputs:
    frame: object
    cfg: object
    factor_cfg: object
    extra: dict
    cache: object

    def run_timed(self):
        result = self.compute()
        return result, time.monotonic()

    def compute(self):
        """Only private frame/config and exclusively transferred incremental state."""
        started = time.monotonic()
        cfg, df, cache = self.cfg, self.frame, self.cache
        mode = cfg.factor_mode or ""
        rule = out = None
        rule_ms = None
        if cfg.family == "factor":
            out = fstrat.run_factor_strategy(
                df, mode or "single", list(cfg.factor_keys or []), self.factor_cfg,
                extra=self.extra, base_period=cfg.period, signal_cache=cache)
        else:
            from ttrade.rule_incremental import RuleCache, terminal_holding
            if cache.rule_cache is None:
                cache.rule_cache = RuleCache()
            rule = cache.rule_cache.compute(
                df, cfg.rule_key, cfg.rule_params, bool(getattr(cfg, "rule_reverse", False)))
            cache.held_bars = terminal_holding(rule["signal"])
            cache.reused = cache.rule_cache.reused
            rule_ms = round((time.monotonic() - started) * 1000, 1)
            if mode and not getattr(cfg, "strategy_filter_sid", ""):
                out = fstrat.run_rule_with_filter(
                    df, rule["signal"].to_numpy(int), mode, list(cfg.factor_keys or []),
                    self.factor_cfg, extra=self.extra, base_period=cfg.period,
                    signal_cache=cache)
        return rule, out, rule_ms, (time.monotonic() - started) * 1000


@dataclass
class Pending:
    inputs: object
    future: object
    version: tuple
    started: float
    queue_ms: float
    frame_ms: float
    prepare_ms: float
    seed: bool

    wake: object = None

    def submit(self):
        if self.future is None:
            self.future = SIGNALS.submit(self.inputs.run_timed, seed=self.seed)
            if self.future is not None and self.wake is not None:
                self.future.add_done_callback(lambda _, event=self.wake: event.set())
        return self.future is not None and self.future.done()


def read_history(symbol, exchange, period):
    from ttrade import tqdata
    return tqdata.load_main(symbol, exchange, period, adjust="qfq")
