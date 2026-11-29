# -*- coding: utf-8 -*-
"""「启动全部」崩溃复现：**两条通道同时在场**时的失败收尾。

上一版探针（单账户、单通道）四种收尾都活着 ⇒ 触发条件不是「一次登不上」，
而是「标准 CTP 和融航两套 dll 在同一个进程里，同时走失败收尾」。

这正是「启动全部」的形态：`ctl.start(spec, ...)` 对每个账户各起一条线程。

    cur    原样：RegisterSpi(None) → Release()
    nosets 不摘 SPI，只 Release()
    norel  两个都不做，把 api 挂起来

用法：python _tools/_probe_ctp_fail_stop_dual.py [cur|nosets|norel]
"""
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

VARIANTS = ("live", "cur", "nosets", "norel")
DEFAULT = ["Simnow091435", "融航zxqhmn01"]


def child(variant: str) -> int:
    import threading
    import time

    from ttrade import ctp_client as CC
    from ttrade import hubreg, tqlive

    want = [s.strip() for s in
            os.environ.get("CQ_PROBE_ACCTS", "").split(",") if s.strip()] or DEFAULT
    by_name = {s.name: s for s in tqlive.load_accounts()}
    specs = [by_name[n] for n in want if n in by_name]
    if not specs:
        print(f"账户都找不到：{want}；可选 {sorted(by_name)[:8]}")
        return 2

    orig = CC._release_api

    def _patched(api):
        if api is None:
            return
        if variant != "nosets":
            try:
                api.RegisterSpi(None)
            except Exception:                     # noqa: BLE001
                pass
        if variant == "norel":
            CC._RETIRED_API.append(api)
            return
        try:
            api.Release()
        except Exception:                         # noqa: BLE001
            pass

    # `live` = 一个字节都不改，跑 `ctp_client._release_api` 的**真实实现**。
    # 🔴 其它三个变体整段替换了它，所以它们测的是「假想的收尾」，不能用回来
    # 验证源码改动 —— 这一条才是验收项。
    if variant != "live":
        CC._release_api = _patched

    hubs, errs = {}, {}

    def run(spec):
        backend = getattr(spec, "backend", "ctp")
        t0 = time.monotonic()
        try:
            from gui.live import make_hub

            hub = make_hub(backend, [spec])
            hubs[spec.name] = hub
            try:
                hub.start()
                print(f"  [{spec.name}] 登上了（{time.monotonic() - t0:.1f}s）")
            except Exception as exc:              # noqa: BLE001
                errs[spec.name] = str(exc)[:80]
                print(f"  [{spec.name}] 失败（{time.monotonic() - t0:.1f}s）："
                      f"{type(exc).__name__}: {str(exc)[:90]}")
        except Exception as exc:                  # noqa: BLE001
            errs[spec.name] = f"{type(exc).__name__}: {exc}"
            print(f"  [{spec.name}] 建 hub 就炸了：{exc}")

    print(f"[{variant}] 并行启动 {[s.name for s in specs]}")
    print(f"         {[(s.name, getattr(s, 'backend', '')) for s in specs]}")
    ths = [threading.Thread(target=run, args=(s,), daemon=True) for s in specs]
    for t in ths:
        t.start()
    for t in ths:
        t.join(40)
    print("  全部线程已返回，开始收尾")
    for name, hub in list(hubs.items()):
        try:
            if hubreg.release(hub):
                hub.close()
            print(f"  [{name}] 已关闭")
        except Exception as exc:                  # noqa: BLE001
            print(f"  [{name}] close 抛 {type(exc).__name__}: {exc}")
    CC._release_api = orig
    print("  ✅ 活到了最后")
    sys.stdout.flush()
    os._exit(0)


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] in VARIANTS:
        return child(sys.argv[1])
    rows = []
    for v in VARIANTS:
        print(f"\n################ {v} ################")
        try:
            p = subprocess.run([sys.executable, os.path.abspath(__file__), v],
                               capture_output=True, text=True, timeout=300,
                               cwd=ROOT, encoding="utf-8", errors="replace")
            rc, out = p.returncode, (p.stdout or "") + (p.stderr or "")
        except subprocess.TimeoutExpired:
            rc, out = "timeout", ""
        rows.append((v, rc))
        for line in out.strip().splitlines():
            print("  " + line)
        print(f"  ---- exit={rc} ----")
    print("\n汇总：")
    for v, rc in rows:
        print(f"  {v:8s} {'💥 崩了' if rc != 0 else '✅ 存活'}   (exit={rc})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
