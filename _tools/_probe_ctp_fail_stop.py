# -*- coding: utf-8 -*-
"""「登录失败之后那次 stop()」到底崩在哪一步：`RegisterSpi(None)` 还是 `Release()`。

复现的是线上那条路（`ctp_live._start_locked`：

    trader.start() → 等 15 秒没登上 → trader.stop() → _release_api() → 💥

四种变体，**每次独立子进程**（崩了才分得清是谁的锅）：

    cur    原样：RegisterSpi(None) → Release()      ← 线上行为
    nosets 不摘 SPI，只 Release()
    norel  只摘 SPI，不 Release()（把 api 挂起来）
    none   两个都不做，直接遗弃

用法：
    python _tools/_probe_ctp_fail_stop.py            # 四种全跑
    python _tools/_probe_ctp_fail_stop.py cur        # 只跑一种（内部用）

判据：子进程退出码。0 = 活到最后；其它（常见 3221225477 = 0xC0000005）= 崩了。
"""
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

VARIANTS = ("cur", "nosets", "norel", "none")
ACCOUNT = os.environ.get("CQ_PROBE_ACCT", "Simnow091435")


def child(variant: str) -> int:
    """子进程：连一个（预期登不上的）账户，失败之后按变体收尾。"""
    import time

    from ttrade import ctp_client as CC
    from ttrade import hubreg, tqlive

    specs = {s.name: s for s in tqlive.load_accounts()}
    spec = specs.get(ACCOUNT)
    if spec is None:
        print(f"账户「{ACCOUNT}」不存在；可选：{sorted(specs)[:8]}")
        return 2
    backend = getattr(spec, "backend", "ctp")
    print(f"[{variant}] {spec.name} backend={backend} "
          f"td={getattr(spec, 'td_front', '')}")

    orig = CC._release_api

    def _patched(api):
        if api is None:
            return
        if variant != "nosets":
            try:
                api.RegisterSpi(None)
                print("  RegisterSpi(None) 返回")
            except Exception as exc:              # noqa: BLE001
                print(f"  RegisterSpi(None) 抛 {type(exc).__name__}: {exc}")
        if variant in ("norel", "none"):
            CC._RETIRED_API.append(api)
            print("  不 Release（把 api 挂起来）")
            return
        try:
            api.Release()
            print("  Release() 返回（没崩）")
        except Exception as exc:                  # noqa: BLE001
            print(f"  Release() 抛 {type(exc).__name__}: {exc}")

    CC._release_api = _patched
    try:
        from gui.live import make_hub

        hub = make_hub(backend, [spec])
        t0 = time.monotonic()
        try:
            hub.start()
            print(f"  竟然登上了（{time.monotonic() - t0:.1f}s）⇒ 这次不构成失败场景")
        except Exception as exc:                  # noqa: BLE001
            print(f"  登录失败（{time.monotonic() - t0:.1f}s）：{type(exc).__name__}: {exc}")
        try:
            if hubreg.release(hub):
                hub.close()
            print("  hub.close() 返回")
        except Exception as exc:                  # noqa: BLE001
            print(f"  hub.close() 抛 {type(exc).__name__}: {exc}")
        print("  ✅ 活到了最后")
    finally:
        CC._release_api = orig
    sys.stdout.flush()
    os._exit(0)                                   # 硬退出，别把 finalize 崩混进来


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] in VARIANTS:
        return child(sys.argv[1])

    print(f"账户 {ACCOUNT}｜变体 {VARIANTS}\n")
    rows = []
    for v in VARIANTS:
        try:
            p = subprocess.run([sys.executable, os.path.abspath(__file__), v],
                               capture_output=True, text=True, timeout=240,
                               cwd=ROOT, encoding="utf-8", errors="replace")
            rc, out = p.returncode, (p.stdout or "") + (p.stderr or "")
        except subprocess.TimeoutExpired:
            rc, out = "timeout", ""
        rows.append((v, rc))
        print(f"===== {v}: exit={rc} =====")
        for line in out.strip().splitlines()[-10:]:
            print("   " + line)
        print()
    print("汇总：")
    for v, rc in rows:
        print(f"  {v:8s} {'💥 崩了' if rc != 0 else '✅ 存活'}   (exit={rc})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
