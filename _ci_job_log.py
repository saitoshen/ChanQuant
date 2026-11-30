"""取指定 job 的日志（只读）。用法： python _ci_job_log.py <job_id> [grep 关键字]"""
import json
import subprocess
import sys
import urllib.request


def token() -> str:
    out = subprocess.run(["git", "credential", "fill"],
                         input="protocol=https\nhost=github.com\n\n",
                         capture_output=True, text=True).stdout
    for line in out.splitlines():
        if line.startswith("password="):
            return line.split("=", 1)[1].strip()
    raise RuntimeError("git credential 里没有 github token")


def main() -> None:
    job = sys.argv[1]
    kw = sys.argv[2] if len(sys.argv) > 2 else ""
    url = f"https://api.github.com/repos/saitoshen/ChanQuant/actions/jobs/{job}/logs"
    req = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {token()}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "chanquant-ci-check",
    })
    with urllib.request.urlopen(req, timeout=60) as r:
        data = r.read().decode("utf-8", "replace")
    if kw:
        keep = [ln for ln in data.splitlines() if kw.lower() in ln.lower()]
        print(f"--- 命中 {len(keep)} 行 ---")
        for ln in keep:
            print(ln)
    else:
        print(data[-8000:])


main()
