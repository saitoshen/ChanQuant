# -*- coding: utf-8 -*-
"""校验 .github/workflows/build.yml 能不能被 YAML 解析（改完工作流必须过一遍）。

    python _tools/_check_workflow.py
"""
import io
import os
import sys

import yaml

root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
path = os.path.join(root, ".github", "workflows", "build.yml")
try:
    d = yaml.safe_load(io.open(path, encoding="utf-8"))
except yaml.YAMLError as exc:
    print("YAML 解析失败：")
    print(exc)
    raise SystemExit(1)

steps = d["jobs"]["build"]["steps"]
print(f"OK  步骤 {len(steps)} 个")
for s in steps:
    print("  -", s.get("name") or s.get("uses"))
