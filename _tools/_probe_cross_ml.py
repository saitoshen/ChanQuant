"""验收截面 ML 实盘：离线训练产物 → 实盘只预测 → 权重对齐回测。

跑法：base 解释器。产物写到用户目录，跑完删掉，不留垃圾。
"""
import sys
import traceback

import numpy as np
import pandas as pd

sys.path.insert(0, r"D:/ChanQuant-Dev")

from ttrade import cross as CX
from ttrade import cross_live as XL
from ttrade import cross_ml as XML
from ttrade import replay
from ttrade import strategy_store as S

sid = "xprobe_cross_ml"
keys = [f"M{i}_SHFE" for i in range(6)]
idx = pd.date_range("2025-01-01", periods=460, freq="B")
rng = np.random.default_rng(31)
frames = {}
for j, key in enumerate(keys):
    px = 3000.0 * np.exp(np.cumsum(rng.normal(0.0002, 0.009, len(idx))))
    frames[key] = pd.DataFrame({
        "open": px * 0.999, "high": px * 1.006, "low": px * 0.994,
        "close": px, "volume": np.full(len(idx), 1000.0),
    }, index=idx)

cfg = S.StrategyConfig(
    sid=sid, name="截面ML验收", family="cross", period="1d",
    multi_symbols=list(keys), cross_mode="hedge", cross_rebalance=5,
    cross_rebalance_unit="bar", cross_top_pct=30, cross_bot_pct=30,
    cross_weight="equal", cross_weight_scope="pooled",
    factor_mode="ml", factor_keys=["mom_20", "mom_60", "ma_gap_20"],
    cross_label_mode="volret",
    factor_cfg=dict(model="linear", window=20, window_unit="bar", horizon=1,
                    train_window=180, step=40, min_train=120),
    principal=1_000_000, sizing="capital", capital_pct=30)

try:
    XML.remove_artifact(sid)
    why = XML.check_artifact(cfg)
    print("没产物时:", why[:60])
    assert why and "没有训练产物" in why
    try:
        XL.check_support(cfg)
        raise AssertionError("没产物却放行了")
    except XL.CrossRefused:
        pass

    art = XML.train_from_strategy(cfg, frames)
    print(f"产物: {art.n_folds} 折 / 特征 {art.keys} / 训练截止 {art.train_until}"
          f" / {art.train_seconds:.2f}s")
    assert art.n_folds >= 2
    why2 = XML.check_artifact(cfg)
    print("产物校验:", why2 or "OK")
    assert why2 == ""

    pred, why = XML.load_for_live(cfg)
    assert pred is not None, why
    XL.check_support(cfg)                    # 有产物后不再拒绝

    # 回测最后一根调仓日的权重 vs 实盘预测器在同一时点的权重
    bt = replay.make_bt(replay.market_of(cfg), replay.resolve_allow_short(cfg), cfg)
    out = CX.run(frames, replay.cross_config(cfg, bt, period="1d"), bt)
    assert out.ok, out.error
    step = out.step
    last = ((len(out.weights) - 1) // step) * step
    want = out.weights.iloc[last]
    bar = out.weights.index[last]
    print(f"回测 {len(out.weights)} 行 step={step}，最后调仓日 {bar}")
    cut = {k: v.loc[:bar] for k, v in frames.items()}
    try:
        _chk = pred.predict(cut)
        print("直接预测:", _chk.shape)
    except Exception:
        traceback.print_exc()
    x = XL.CrossLive(cfg, bt)
    x.ml = pred
    try:
        got, note = x.decide(cut)
    except Exception:
        traceback.print_exc()
        raise
    print("实盘:", note)
    assert got is not None, note
    d = float(np.abs(want.reindex(got.index).fillna(0).to_numpy()
                     - got.to_numpy()).max())
    print("maxΔ", d)
    assert d < 1e-9, f"截面 ML 回测 / 实盘权重不一致：{d}"

    score = pred.predict(cut)
    print("预测分数末行:", score.iloc[-1].round(3).to_dict())
    assert score.shape == (1, len(keys))
finally:
    XML.remove_artifact(sid)

print("✅ 截面 ML 产物 / 实盘只预测 / 权重对齐全部通过")
