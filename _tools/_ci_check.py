"""临时工具：查询 ChanQuant GitHub Actions 与 release 状态（只读）。"""
from __future__ import annotations

import json
import subprocess
import urllib.request


def token() -> str:
    out = subprocess.run(
        ["git", "credential", "fill"],
        input="protocol=https\nhost=github.com\n\n",
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    for line in out.splitlines():
        if line.startswith("password="):
            return line.split("=", 1)[1].strip()
    raise RuntimeError("git credential 里没有 github token")


def get(url: str):
    req = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {token()}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "chanquant-ci-check",
    })
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


def main() -> None:
    repo = "saitoshen/ChanQuant"
    runs = get(f"https://api.github.com/repos/{repo}/actions/runs?per_page=8")["workflow_runs"]
    print("=== WORKFLOW RUNS ===")
    for run in runs:
        print(
            run["id"], run["name"], "event=" + run["event"],
            "status=" + run["status"], "conclusion=" + str(run["conclusion"]),
            "ref=" + run["head_branch"], run["head_sha"][:8],
        )
    target = next(
        (r for r in runs if r["head_sha"].startswith("38df69a")), None
    )
    if target:
        jobs = get(f"https://api.github.com/repos/{repo}/actions/runs/{target['id']}/jobs")["jobs"]
        print("=== JOBS for 38df69a ===")
        for job in jobs:
            print(job["id"], job["name"], "status=" + job["status"],
                  "conclusion=" + str(job["conclusion"]))
    try:
        rel = get(f"https://api.github.com/repos/{repo}/releases/tags/v3.9.23")
        print("=== RELEASE v3.9.23 ===")
        print(rel["html_url"], "draft=" + str(rel["draft"]))
        for a in rel["assets"]:
            print("  ASSET", a["name"], a["state"], a["size"])
    except Exception as exc:
        print("RELEASE v3.9.23:", exc)


if __name__ == "__main__":
    main()
