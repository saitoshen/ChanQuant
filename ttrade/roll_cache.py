"""实盘共享换月表缓存。返回的表和因子映射只读使用。"""

import os
import threading
import time
from collections import OrderedDict

_lock = threading.Lock()
_tables = OrderedDict()
_factors = OrderedDict()
_loading = {}
_stamp = None
_stamp_at = 0.0


def _file_stamp():
    global _stamp, _stamp_at
    now = time.monotonic()
    with _lock:
        if now - _stamp_at < 2:
            return _stamp
        try:
            from ttrade import tqstore

            path = tqstore.db_path()
            parts = [path]
            for p in (path, path + ".wal"):
                try:
                    s = os.stat(p)
                    parts.append((s.st_mtime_ns, s.st_size))
                except OSError:
                    parts.append(None)
            _stamp = tuple(parts)
        except Exception:  # noqa: BLE001
            _stamp = None
        _stamp_at = now
        return _stamp


def version():
    return _file_stamp()


def table(key, loader):
    stamp = _file_stamp()
    while True:
        with _lock:
            now = time.monotonic()
            hit = _tables.get(key)
            if hit is not None:
                ts, version, rec = hit
                ttl = 5 if rec is None or rec.empty or stamp is None else 60
                if version == stamp and now - ts < ttl:
                    _tables.move_to_end(key)
                    return rec
            event = _loading.get(key)
            if event is None:
                event = _loading[key] = threading.Event()
                break
        event.wait()
        stamp = _file_stamp()
    try:
        rec = loader()
        with _lock:
            _tables[key] = (time.monotonic(), stamp, rec)
            _tables.move_to_end(key)
            while len(_tables) > 256:
                _tables.popitem(last=False)
        return rec
    finally:
        with _lock:
            _loading.pop(key).set()


def factors(rec, loader):
    if rec is None or rec.empty:
        return {}
    key = id(rec)
    with _lock:
        hit = _factors.get(key)
        if hit is not None and hit[0] is rec:
            _factors.move_to_end(key)
            return hit[1]
    result = loader(rec)
    with _lock:
        _factors[key] = (rec, result)
        _factors.move_to_end(key)
        while len(_factors) > 256:
            _factors.popitem(last=False)
    return result
