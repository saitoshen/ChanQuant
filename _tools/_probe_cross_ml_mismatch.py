# -*- coding: utf-8 -*-
"""验收：截面 ML 产物 keys 交集剔除不再造成「训练完立刻对不上」。"""
import json
import os
import sys

sys.path.insert(0, r"D:/ChanQuant-Dev")

from ttrade import cross_ml as XM
from ttrade import strategy_store as SS
from ttrade import cross as CX

PORT = r"C:/Users/Administrator/AppData/Local/ChanQuant/portfolio.json"
raw = json.load(open(PORT, encoding="utf-8"))
item = next(c for c in raw if c.get("name") == "油脂截面对冲")
cfg = SS.StrategyConfig.from_dict(item)
all_keys = list(cfg.factor_keys or [])
fcfg = CX._factor_cfg(cfg)
label = str(getattr(cfg, "label_mode", "volret") or "volret")
symbols = list(cfg.symbols or [])

p = XM.artifact_path(str(cfg.sid))
print("用户产物:", os.path.basename(p), "存在:", os.path.exists(p))
if os.path.exists(p):
    art = XM.CrossMlArtifact.load(p)
    print("  产物 keys:", art.keys, "requested_keys:",
          getattr(art, "requested_keys", None))

# 模拟 3.9.18 之前的旧格式产物：没有 requested_keys。不拿用户当前产物当
# 「旧产物」——用户一旦按提示重训过，那个断言就永远不成立（2026-11-25 实测）。
old_art = XM.CrossMlArtifact(
    sid="probe-old", name="probe-old", keys=all_keys[:-1],
    label_mode=label, symbols=symbols,
    cfg_digest=XM._digest(fcfg, all_keys[:-1], label, symbols))
why = old_art.mismatch_reason(fcfg, all_keys, label, symbols)
print("  老产物校验:", why)
assert "重新训练" in why, "老产物该明确提示重训，不能静默放行"

# 构造「修复后的新产物」：配置 6 因子、交集 5 列，requested_keys = 6 列
used = all_keys[:-1]                       # 模拟 roll_main_oi 被交集剔除
new_art = XM.CrossMlArtifact(
    sid="probe", name="probe", keys=used, requested_keys=all_keys,
    label_mode=label, symbols=symbols,
    cfg_digest=XM._digest(fcfg, all_keys, label, symbols))
print("\n新产物: requested", len(new_art.requested_keys),
      "实际", len(new_art.keys), "配置", len(all_keys))

ok = new_art.mismatch_reason(fcfg, all_keys, label, symbols)
print("  同配置:", "OK" if not ok else ok)
assert not ok, "新产物训练完不该被拒（交集剔除被误判为配置不符）"

# 配置改了因子 → 拒绝
changed = all_keys[:-1] + ["mom_5"]
why2 = new_art.mismatch_reason(fcfg, changed, label, symbols)
print("  改因子:", "拒绝 ✓" if why2 else "放行 ✗")
assert why2, "配置改了因子却放行，会拿错模型下单"

# 换 label → 拒绝
why3 = new_art.mismatch_reason(fcfg, all_keys, "rank", symbols)
print("  换 label:", "拒绝 ✓" if why3 else "放行 ✗")
assert why3, "label 改了却放行"

# 换品种池 → 拒绝
why4 = new_art.mismatch_reason(fcfg, all_keys, label, symbols[:-1])
print("  换品种:", "拒绝 ✓" if why4 else "放行 ✗")
assert why4, "品种池改了却放行"

print("\n✅ 截面 ML 产物校验通过：交集剔除不误拒，配置真变了仍拒绝")
