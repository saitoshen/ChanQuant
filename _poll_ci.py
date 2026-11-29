import json, subprocess, time, urllib.request

tok = subprocess.run(["git", "credential", "fill"],
                     input="protocol=https\nhost=github.com\n\n",
                     capture_output=True, text=True).stdout
token = [l.split("=", 1)[1] for l in tok.splitlines() if l.startswith("password=")][0]
url = ("https://api.github.com/repos/saitoshen/ChanQuant/actions/runs"
       "?per_page=2")
for i in range(60):
    req = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json"})
    d = json.load(urllib.request.urlopen(req, timeout=30))
    runs = d.get("workflow_runs", [])
    r = runs[0]
    print(f"[{i}] {r['id']} {r['head_branch']} {r['status']} {r['conclusion']}",
          flush=True)
    if r["status"] == "completed":
        break
    time.sleep(30)
