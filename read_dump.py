"""读 Windows 崩溃转储（WER LocalDumps 产出的 .dmp），定位崩在哪个 dll 的哪个偏移。

## 为什么有这个脚本

2026-12-07 策略研究页回测时崩了几次，Windows 事件日志只给到这个：

    错误模块名称: ucrtbase.dll
    异常代码: 0xc0000409   偏移: 0x7286e
    事件名称: BEX64

`0xc0000409` 是 `STATUS_STACK_BUFFER_OVERRUN`（硬件栈保护 / fail-fast），
**不走 SEH**，所以 `faulthandler` 抓不到，Python 的 `try/except` 也抓不到 ——
进程直接消失，`logs/heartbeat.log` 里只剩主线程停在 Qt 的 `exec()`。
不拿到原生调用栈就没法定案。

## 怎么用

1. 先确保转储是开着的（管理员 PowerShell，只需一次）：

       $p = "HKLM:\\SOFTWARE\\Microsoft\\Windows\\Windows Error Reporting\\LocalDumps\\pythonw.exe"
       New-Item -Path $p -Force | Out-Null
       Set-ItemProperty -Path $p -Name DumpFolder -Value "$env:LOCALAPPDATA\\ChanQuant\\logs\\dumps"
       Set-ItemProperty -Path $p -Name DumpType -Value 2      # 2=完整内存（要栈就得它）
       New-ItemProperty -Path $p -Name DumpCount -Value 5 -PropertyType DWord -Force | Out-Null
       Start-Service WerSvc        # 🔴 服务停着的话一个 dump 都不会写

2. 崩过一次之后：

       python read_dump.py                 # 自动挑 logs/dumps 里最新的
       python read_dump.py <某个.dmp>

## 注意

- **`DumpType=1`（mini）读不出调用栈**：WER 的 mini dump 不带线程上下文流，
  `threads_ex` 是空的，栈内容也不在 memory_segments 里。实测只有 `DumpType=2`
  才能回溯。代价是一次 1.5~2GB（界面进程的常驻内存那么大）。
- 🔴 2026-12-08 之前，这个脚本**每份完整 dump 都报「栈内存不在 dump 里」**：
  读栈那段写的是 `st.StartOfMemoryRange`（`st` 从未赋值）和
  `reader.get_memory(addr, size)`（那个方法不收参数，是取 segments 的 getter）。
  两个错误都被 `except Exception` 吞掉，于是「读不到」被当成「dump 是 mini 的」。
  现在按 `th.Stack` + `reader.read(vaddr, size)` 读，2GB 的 dump 能正常回溯。
- 崩溃线程靠 `ExceptionStream.ExceptionAddress` 认，不用猜。
"""

from __future__ import annotations

import os
import struct
import sys

#: `logs/dumps` 里挑文件用的后缀
SUFFIX = ".dmp"

#: `__fastfail` 的失败码（在 `ExceptionInformation[0]`）。`0xc0000409` 就是它。
FASTFAIL = {
    0: "LEGACY_GS_VIOLATION（栈 cookie 被写坏）",
    1: "VTGUARD_CHECK_FAILURE",
    2: "STACK_COOKIE_CHECK_FAILURE（栈溢出 / 缓冲区越界）",
    3: "CORRUPT_LIST_ENTRY（堆链表被破坏）",
    4: "INCORRECT_STACK（栈指针异常）",
    5: "INVALID_ARG（非法参数）",
    6: "GS_COOKIE_INIT（cookie 未初始化）",
    7: "FATAL_APP_EXIT（CRT 主动终止进程）",
    8: "RANGE_CHECK_FAILURE",
    9: "RF_CORRUPT_LIST_ENTRY",
    10: "RANGE_CHECK_FAILURE_SECOND",
}


def dump_dir() -> str:
    from ttrade.paths import log_dir
    return os.path.join(log_dir(), "dumps")


def latest_dump() -> str | None:
    d = dump_dir()
    if not os.path.isdir(d):
        return None
    got = [os.path.join(d, f) for f in os.listdir(d) if f.lower().endswith(SUFFIX)]
    return max(got, key=os.path.getmtime) if got else None


def _who(mods, v: int):
    """地址 → (模块短名, 偏移)。"""
    for b, e, n in mods:
        if b <= v < e:
            return n.split("\\")[-1], v - b
    return None, 0


def analyze(path: str) -> int:
    from minidump.minidumpfile import MinidumpFile

    f = MinidumpFile.parse(path)
    print(f"文件   : {path}（{os.path.getsize(path) / 1048576:.1f} MB）")
    print(f"架构   : {f.sysinfo.ProcessorArchitecture}")
    print(f"线程   : {len(f.threads.threads)}   模块: {len(f.modules.modules or [])}")

    mods = sorted((m.baseaddress,
                   m.baseaddress + (getattr(m, "size", 0) or 0),
                   m.name)
                  for m in (f.modules.modules or [])
                  if getattr(m, "size", 0))
    # Python 侧模块单独列一份：崩在 python3xx.dll 里往往能对上解释器内部函数
    for b, e, n in mods:
        if "python3" in os.path.basename(n).lower():
            print(f"解释器 : {n}  基址 0x{b:x}")

    exc = f.exception
    tid, addr = None, 0
    if exc is not None and exc.exception_records:
        rec = exc.exception_records[0]
        # 异常细节在 `rec.ExceptionRecord`（`MINIDUMP_EXCEPTION`）里，
        # 不在 `rec` 上 —— 直接读 `rec.ExceptionCode` 只会得到 None
        er = rec.ExceptionRecord
        tid = int(getattr(rec, "ThreadId", 0) or 0)
        addr = int(getattr(er, "ExceptionAddress", 0) or 0)
        info = list(getattr(er, "ExceptionInformation", None) or [])
        print(f"\n崩溃线程 tid={tid}")
        print(f"异常地址 : 0x{addr:x}")
        n, d = _who(mods, addr)
        if n:
            print(f"落在     : {n}+0x{d:x}   ← 这就是事件日志里那一行")
        if info:
            # `0xc0000409` 是 __fastfail：`ExceptionInformation[0]` 才是失败码。
            # 2 = 栈 cookie 被写坏；7 = CRT 主动 abort（FATAL_APP_EXIT）
            c0 = int(info[0])
            print(f"fastfail : {c0} = {FASTFAIL.get(c0, '未知')}")
            if len(info) > 1:
                print(f"其他参数 : {info[1:]}")
    else:
        print("\n没有 ExceptionStream（DumpType=1 的 mini dump 常常没有）")

    if exc is None or not tid:
        print("\n⚠ 拿不到崩溃线程。改成 DumpType=2 再复现一次。")
        return 2

    # 栈回溯：从线程栈起始地址往下扫，凡是落在某个模块区间里的 8 字节就当返回地址
    th = next((t for t in f.threads.threads if t.ThreadId == tid), None)
    if th is None:
        print("找不到崩溃线程的栈记录")
        return 3
    rd = f.get_reader()
    raw = b""
    # 🔴 两个坑（2026-12-08 才修好，之前每份完整 dump 都被误判成 DumpType=1）：
    #   1. 栈区间在 `th.Stack` 上（MINIDUMP_MEMORY_DESCRIPTOR），线程记录本身没有；
    #   2. 读内存的接口是 `reader.read(vaddr, size)`，`get_memory()` 只是
    #      「把 memory_segments 列表吐出来」的 getter，带参数调会 TypeError，
    #      而 TypeError 正好被 `except Exception` 吃掉 ⇒ 永远读到空字节。
    st = getattr(th, "Stack", None)
    if st is not None:
        try:
            raw = rd.read(st.StartOfMemoryRange, st.DataSize) or b""
        except Exception as exc:                 # noqa: BLE001
            print(f"  （读栈失败：{type(exc).__name__}: {exc}）")
            raw = b""
    if not raw:
        print("\n⚠ 栈内存不在 dump 里（又是 DumpType=1）。没有调用栈可回溯。")
        return 4
    print(f"\n栈 {len(raw)} 字节，识别出的返回地址：")
    shown = 0
    for off in range(0, len(raw) - 8, 8):
        v = struct.unpack_from("<Q", raw, off)[0]
        n, d = _who(mods, v)
        if n:
            print(f"  sp+0x{off:04x}  {n}+0x{d:x}")
            shown += 1
            if shown >= 40:
                break
    if not shown:
        print("  （一个都没认出来 —— 这份 dump 多半是 mini 的）")
    return 0


def main(argv: list[str]) -> int:
    path = argv[1] if len(argv) > 1 else latest_dump()
    if not path:
        print(f"{dump_dir()} 里没有 .dmp。先让程序崩一次（见本文件顶部的说明）。")
        return 1
    if not os.path.isfile(path):
        print(f"文件不存在：{path}")
        return 1
    try:
        return analyze(path)
    except ImportError:
        print("缺 minidump 库：pip install minidump")
        return 5


if __name__ == "__main__":
    sys.exit(main(sys.argv))
