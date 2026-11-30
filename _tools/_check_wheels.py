# -*- coding: utf-8 -*-
"""查 requirements.txt 里每个钉住的版本，在 PyPI 上有没有 **cp314 / win_amd64** 轮子。

2026-11-30 用：Windows CI 的 `pip install -r requirements.txt` 直接非零退出，
而本机 numpy 2.5.4 是能下到 `cp314-cp314-win_amd64` 的。与其每轮烧 15 分钟等 CI，
不如先把「哪个包根本没有这个平台的轮子」筛出来 —— 缺轮子会退化成源码编译，
Windows 上没有编译器 ⇒ pip 报「No matching distribution」或编译失败。

    python _tools/_check_wheels.py            # 默认查 cp314 / win_amd64
    python _tools/_check_wheels.py macosx_11_0_arm64
"""
import io
import json
import os
import re
import sys
import urllib.request

root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
plat = sys.argv[1] if len(sys.argv) > 1 else "win_amd64"
PY_TAG = sys.argv[2] if len(sys.argv) > 2 else "cp314"

# 有些包在非 Windows 平台上**只有源码包**（或只发 cp314t 轮子），靠 runner 自带的
# clang/gcc + libxml2 头文件现编，CI 一直是成功的。只有在 Windows 上「缺轮子」
# 才是致命问题（runner 没编译器），所以这颗白名单**只对非 Windows 平台生效**。
SDIST_OK_NONWIN = {"lxml"}


def pins() -> list[tuple[str, str]]:
    out = []
    path = os.path.join(root, "requirements.txt")
    for line in io.open(path, encoding="utf-8"):
        line = line.split("#", 1)[0].strip()
        if not line or "==" not in line or line.startswith("-"):
            continue
        name, _, ver = line.partition("==")
        out.append((name.strip(), ver.strip()))
    return out


def files(name: str, ver: str) -> list[str]:
    url = f"https://pypi.org/pypi/{name}/{ver}/json"
    with urllib.request.urlopen(url, timeout=45) as r:
        data = json.loads(r.read().decode("utf-8"))
    return [f["filename"] for f in data["urls"]]


def usable(name: str, plat: str, py: str = PY_TAG) -> bool:
    """这个文件能不能直接装（不用编译）。

    接受四种：
      · `cp314-cp314-<plat>`            —— 正好是这个解释器
      · `cp3XX-abi3-<plat>`（XX ≤ 当前）—— abi3（稳定 ABI）向前兼容，duckdb 就是
        `cp312-abi3-win_amd64`，在 3.14 上照样能装；
      · `py3-none-any` / `py2.py3-none-any`
      · `py3-none-<plat>`               —— 纯 Python，但按平台发（lightgbm 是这样）
    🔴 只看「文件名里有没有 cp314」会把 abi3 和 none-plat 全判成缺轮子，
    上一版脚本就是这么误报 duckdb / lightgbm 的。
    """
    if not name.endswith(".whl"):
        return False
    parts = name[:-4].split("-")
    if len(parts) < 5:
        return False
    pytag, abitag, plattag = parts[-3], parts[-2], parts[-1]
    if plattag != "any" and plat not in plattag:
        return False
    if plattag == "any":
        return True
    tags = pytag.split(".")
    if "abi3" in abitag:
        for t in tags:
            if t.startswith("cp") and t[2:].isdigit() and int(t[2:]) <= 314:
                return True
        return False
    if PY_TAG in tags:
        return True
    # py3-none-win_amd64 这种
    return any(t.startswith("py3") or t.startswith("py2.py3") for t in tags)


bad = []
for name, ver in pins():
    ver = ver.split(";")[0].strip()          # 去掉环境标记
    try:
        names = files(name, ver)
    except Exception as exc:                       # noqa: BLE001
        print(f"?    {name}=={ver} 查不到：{type(exc).__name__}: {exc}")
        bad.append(name)
        continue
    ok = [n for n in names if usable(n, plat)]
    if not ok and "win" not in plat and name.lower() in SDIST_OK_NONWIN:
        print(f"OK  {name}=={ver}  非 Windows 平台照旧源码编译（runner 有编译器）")
        continue
    tag = "OK  " if ok else "缺轮"
    print(f"{tag} {name}=={ver}  " + (", ".join(ok[:2]) if ok else
                                      f"（共 {len(names)} 个文件，无 {PY_TAG}/{plat} 可用轮子）"))
    if not ok:
        bad.append(name)

print()
if bad and "win" not in plat:
    # 源码编译只在 Windows 上致命（runner 没有 MSVC）。macOS / Linux 的 runner
    # 都带编译器，历史上 lxml / tqsdk 这类就是在那边现编成功的，所以这里只提示。
    print("需要源码编译的：" + ", ".join(bad))
    print("（非 Windows 平台，runner 有编译器，不算失败）")
    sys.exit(0)
print("有问题的：" + (", ".join(bad) if bad else "无"))
sys.exit(1 if bad else 0)
