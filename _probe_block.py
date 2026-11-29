"""按名字从 ttrade/selftest.py 里抽一个 check 块单独跑（盘中不抢 DuckDB 写锁）。

用法：python _probe_block.py _acct_pump
"""
import ast
import sys
import traceback

NAME = sys.argv[1] if len(sys.argv) > 1 else "_acct_pump"
SRC = "ttrade/selftest.py"

text = open(SRC, encoding="utf-8").read()
tree = ast.parse(text)
fn = None
for node in ast.walk(tree):
    if isinstance(node, ast.FunctionDef) and node.name == NAME:
        fn = node
        break
if fn is None:
    sys.exit(f"没找到 {NAME}")

lines = text.splitlines()
body = "\n".join(lines[fn.lineno - 1:fn.end_lineno])
# 去掉 def 那一行的缩进，写成模块级函数
indent = len(lines[fn.lineno - 1]) - len(lines[fn.lineno - 1].lstrip())
body = "\n".join(ln[indent:] if ln.strip() else ln for ln in body.splitlines())

ns = {}
exec(compile(body, f"<{NAME}>", "exec"), ns)
try:
    print(ns[NAME]())
except Exception:
    traceback.print_exc()
    sys.exit(1)
