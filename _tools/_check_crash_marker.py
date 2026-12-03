# -*- coding: utf-8 -*-
"""`logs/run.marker` 的归属判断：重复启动不许把在跑那个实例的 marker 弄丢。

2026-12-03 的现场（我自己踩的）：连点两次启动，第二个实例读到 marker 里有
`pid=`，却仍然当成「上一次异常退出」——把 marker 改名成 `.bak`、写了自己的、
退出时又删掉。结果那个**还在跑**的实例 marker 没了，它真崩了下次也检测不到，
而用户还看到一句假的「上一次是异常退出」。

三条路径必须分清：

1. marker 里的 pid **活着** ⇒ 重复启动：不改不删、不报异常退出；
2. marker 里的 pid **死了** ⇒ 真崩过：报出来，marker 换成自己的；
3. 没有 marker ⇒ 第一次跑 / 上次正常退出：安静。

    python _tools/_check_crash_marker.py
"""
import os
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ttrade import crashlog  # noqa: E402

BAD = []


def ok(cond, msg):
    if not cond:
        BAD.append(msg)


TMP = tempfile.mkdtemp(prefix="cq_marker_")
crashlog._log = lambda name: os.path.join(TMP, name)     # 别碰真实 logs 目录
MARKER = os.path.join(TMP, "run.marker")


def reset() -> None:
    """把模块状态复位，好让 `install()` 能再跑一次（它本身幂等）。"""
    crashlog._STOP.set()          # 上一轮的心跳线程到此为止
    crashlog._INSTALLED = False
    crashlog.LAST_EXIT = ""
    crashlog._OWNS_MARKER = True
    crashlog._FH = None


def write_marker(text: str) -> None:
    with open(MARKER, "w", encoding="utf-8") as fh:
        fh.write(text)


def read_marker() -> str:
    with open(MARKER, encoding="utf-8") as fh:
        return fh.read().strip()


# ---------------------------------------------------------------- 基本判据
ok(crashlog._pid_alive(os.getpid()), "自己的 pid 被判成死的")
ok(not crashlog._pid_alive(0), "pid=0 被判成活的")
ok(not crashlog._pid_alive(999999), "不存在的 pid 被判成活的")
ok(crashlog._marker_pid("2026-12-03 18:32:20 pid=27092 tag=gui py=3.14.6") == 27092,
   "从 marker 里取 pid 取错了")
ok(crashlog._marker_pid("") == 0, "空 marker 的 pid 不是 0")
ok(crashlog._marker_pid("随便一行没有 pid") == 0, "没有 pid 字段时应回 0")

# ------------------------------------------------- 1. pid 死了 = 真崩过
write_marker("2026-12-03 10:00:00 pid=999999 tag=gui py=3.11.0\n")
reset()
msg = crashlog.install("自检")
ok(bool(msg), "marker 里的 pid 已经死了，却没说「上次异常退出」")
ok("异常退出" in msg, f"提示文案不对：{msg!r}")
ok(f"pid={os.getpid()}" in read_marker(), "没把 marker 换成自己的 pid")
ok(crashlog._OWNS_MARKER, "自己写的 marker 却没认领")
ok(os.path.isfile(MARKER + ".bak"), "没留 .bak（旧的那个被直接丢了）")

# ------------------------------------- 2. pid 还活着 = 重复启动，什么都不动
proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
try:
    ok(crashlog._pid_alive(proc.pid), "子进程 pid 被判成死的（判据不可用）")
    before = f"2026-12-03 18:28:20 pid={proc.pid} tag=gui py=3.14.6\n"
    write_marker(before)
    reset()
    msg = crashlog.install("自检")
    ok(msg == "", f"重复启动时报了「{msg}」—— 会弹一句假的异常退出")
    ok(read_marker().strip() == before.strip(), "重复启动改写了别人（还在跑）的 marker")
    ok(not crashlog._OWNS_MARKER, "重复启动却认领了 marker")
    # 退出时不许删
    crashlog.mark_clean_exit("重复启动退出")
    ok(os.path.isfile(MARKER), "重复启动退出时把在跑那个实例的 marker 删了")
finally:
    proc.kill()
    proc.wait()

# ---------------------------------------------- 3. 没有 marker = 安静
os.path.isfile(MARKER) and os.remove(MARKER)
reset()
msg = crashlog.install("自检")
ok(msg == "", f"没有 marker 还报了「{msg}」")
ok(f"pid={os.getpid()}" in read_marker(), "没有 marker 时没写新的")

# --------------------------------- 4. 正常退出自己删（自己的就删）
crashlog.mark_clean_exit("正常退出")
ok(not os.path.isfile(MARKER), "自己的 marker 在正常退出时没删掉")

if BAD:
    print("FAIL")
    for m in BAD:
        print("  -", m)
    raise SystemExit(1)
print("OK  run.marker 归属：死 pid 报异常 / 活 pid 不动不删 / 没有就安静")
