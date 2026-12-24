"""低开销实盘耗时记录。磁盘写入由独立线程处理。"""

import json
import os
import queue
import threading
import time


def enabled():
    return os.environ.get("CHANQUANT_LIVE_PROFILE", "1").strip().lower() not in (
        "0", "false", "no", "off")


_queue = queue.Queue(maxsize=8192)
_lock = threading.Lock()
_thread = None
_dropped = 0
_error = ""


def _writer(path):
    global _error
    while True:
        item = _queue.get()
        batch = [item]
        while len(batch) < 128:
            try:
                batch.append(_queue.get_nowait())
            except queue.Empty:
                break
        try:
            if os.path.exists(path) and os.path.getsize(path) > 16 * 1024 * 1024:
                os.replace(path, path + ".1")
            with open(path, "a", encoding="utf-8") as fh:
                for event in batch:
                    fh.write(json.dumps(event, ensure_ascii=False, default=str) + "\n")
            _error = ""
        except Exception as exc:  # noqa: BLE001 - 诊断不能影响交易
            _error = f"{type(exc).__name__}: {exc}"
        finally:
            for _ in batch:
                _queue.task_done()


def emit(kind, **fields):
    global _thread, _dropped
    if not enabled():
        return
    try:
        if _thread is None or not _thread.is_alive():
            with _lock:
                if _thread is None or not _thread.is_alive():
                    from ttrade.paths import log_dir

                    path = os.path.join(log_dir(), "live_profile.jsonl")
                    _thread = threading.Thread(target=_writer, args=(path,),
                                               name="live-profile", daemon=True)
                    _thread.start()
        event = dict(time=time.time(), kind=kind, dropped=_dropped, **fields)
        if _error:
            event["writer_error"] = _error
        _queue.put_nowait(event)
    except Exception:  # noqa: BLE001 - 队列满时丢弃诊断
        _dropped += 1


def _percentile(values, fraction):
    if not values:
        return 0.0
    a = sorted(values)
    i = (len(a) - 1) * fraction
    lo = int(i)
    return a[lo] + (a[min(lo + 1, len(a) - 1)] - a[lo]) * (i - lo)


def report():
    import argparse
    from collections import defaultdict

    from ttrade.paths import log_dir

    parser = argparse.ArgumentParser(description="汇总实盘耗时")
    parser.add_argument("--file", default=os.path.join(log_dir(), "live_profile.jsonl"))
    parser.add_argument("--minutes", type=float, default=30)
    parser.add_argument("--top", type=int, default=20)
    parser.add_argument("--phase", choices=("all", "seed", "update"), default="all")
    args = parser.parse_args()
    groups = defaultdict(list)
    status = None
    cutoff = time.time() - args.minutes * 60
    with open(args.file, encoding="utf-8") as fh:
        for line in fh:
            try:
                row = json.loads(line)
                if row.get("time", 0) < cutoff:
                    continue
                if row.get("kind") == "status":
                    status = row
                if row.get("kind") != "run":
                    continue
                if args.phase != "all" and row.get("phase") != args.phase:
                    continue
                groups[(row.get("sid"), row.get("strategy"), row.get("phase"))].append(row)
            except (ValueError, TypeError):
                continue
    if status:
        print("最近状态", {k: status.get(k) for k in
                          ("running", "based", "waiting", "no_feed", "dropped")})
    ranked = sorted(groups.items(), key=lambda item: _percentile(
        [r["total_ms"] for r in item[1]], .95), reverse=True)
    print("策略 | 阶段 | 次数 | 总耗时 p50/p95 ms | 排队 p95 | 行情帧 p95 | 策略 p95")
    for (_sid, name, phase), rows in ranked[:max(0, args.top)]:
        def p(key, q=.95):
            return _percentile([r.get(key, 0) for r in rows], q)
        print(f"{name} | {phase} | {len(rows)} | {p('total_ms', .5):.1f}/{p('total_ms'):.1f}"
              f" | {p('queue_ms'):.1f} | {p('frame_ms'):.1f} | {p('strategy_ms'):.1f}")


if __name__ == "__main__":
    report()
