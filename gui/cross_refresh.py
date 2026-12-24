"""Background refresh of a cross-sectional result using the shared market feed."""
import threading

from PySide6.QtCore import QObject, QTimer, Signal

from ttrade import cross, frame_build, replay
from ttrade.cross_incremental import CrossScoreCache
from ttrade.tqlive import LiveFramePrefix


class CrossRefresh(QObject):
    ready = Signal(object)
    failed = Signal(str)
    _completed = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.timer = QTimer(self)
        self.timer.setInterval(5000)
        self.timer.timeout.connect(self.poll)
        self._completed.connect(self._finish)
        self.generation = 0
        self.busy = False
        self.plan = None

    def stop(self):
        self.timer.stop()
        self.generation += 1
        self.plan = None
        self.busy = False

    def start(self, cfg, bt, frames, loader, market, aux_dir=None,
              step1=None, step2=None, factor_extra=None, timing_extra=None):
        self.stop()
        sources = {}
        def add(key, period, reference):
            if reference is None or reference.empty:
                raise ValueError(f"{key} {period} 缺少历史行情")
            token = (key, str(period))
            if token not in sources:
                base = loader(key, period)
                if base is None or base.empty:
                    raise ValueError(f"{key} {period} 缺少本地历史")
                # Keep the same warm-up start as the original calculation.
                base = base.loc[base.index >= reference.index[0]].copy()
                sources[token] = (base, LiveFramePrefix())
            return token
        main = {k: add(k, cfg.period, v) for k, v in frames.items()}
        def stage(data, period):
            return {k: add(k, period, v) for k, v in (data or {}).items()}
        first = stage(step1, cfg.step1_period or cfg.period)
        second = stage(step2, cfg.step2_period or cfg.period)
        def extras(data):
            return {k: {p: add(k, p, v) for p, v in periods.items()}
                    for k, periods in (data or {}).items()}
        self.plan = (cfg, bt, sources, main, first, second, extras(factor_extra),
                     extras(timing_extra), market, aux_dir, CrossScoreCache())
        self.last = None
        self.timer.start()
        self.poll()

    def poll(self):
        if self.busy or self.plan is None:
            return
        self.busy = True
        generation, plan, last = self.generation, self.plan, self.last
        def work():
            try:
                from ttrade.market_feed import MarketFeed
                from ttrade import barclock
                feed = MarketFeed.peek()
                if feed is None:
                    self._completed.emit((generation, None, None, None))
                    return
                cfg, bt, sources, main, first, second, fe, te, market, aux, cache = plan
                raw = {}
                missing = False
                for key, period in sources:
                    sym, ex = replay.split_key(key, market)
                    live = feed.bars(sym, ex, period)
                    if live is None or live.empty:
                        missing = True
                        continue
                    if len(live) > 1 and barclock.tail_is_live(live.index[-1], sym, ex, period):
                        live = live.iloc[:-1]
                    raw[(key, period)] = live.copy()
                if missing:
                    self._completed.emit((generation, None, None, None))
                    return
                if (last is not None and raw.keys() == last.keys()
                        and all(v.equals(last[k]) for k,v in raw.items())):
                    self._completed.emit((generation, None, None, None))
                    return
                built = {}
                for token, live in raw.items():
                    key, period = token
                    sym, ex = replay.split_key(key, market)
                    base, prefix = sources[token]
                    built[token] = frame_build.build_frame(
                        base, live, sym, ex, period, aux_dir=aux, prefix_cache=prefix)
                def materialize(mapping):
                    return {k: built[t] for k,t in mapping.items()}
                def materialize_extra(mapping):
                    return {k: materialize(v) for k,v in mapping.items()}
                frames = materialize(main)
                s1, s2 = materialize(first), materialize(second)
                out = cross.run(frames, cfg, bt, incremental=cache,
                                step1_frames=s1 or None, step2_frames=s2 or None,
                                factor_extra=materialize_extra(fe),
                                timing_extra=materialize_extra(te))
                self._completed.emit((generation, (out, frames, s1, s2), raw, None))
            except Exception as exc:
                try:
                    self._completed.emit((generation, None, None,
                                          f"{type(exc).__name__}: {exc}"))
                except RuntimeError:
                    pass
        threading.Thread(target=work, name="cross-view-refresh", daemon=True).start()

    def _finish(self, result):
        generation, value, raw, error = result
        if generation != self.generation:
            return
        self.busy = False
        if error:
            self.failed.emit(error)
        if value is not None:
            if value[0].ok:
                self.last = raw
                self.ready.emit(value)
            else:
                self.failed.emit(value[0].error or "截面计算失败")
