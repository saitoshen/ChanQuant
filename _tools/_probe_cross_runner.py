"""验收截面实盘接线：槽位拆分 / 启停 / tick 把一篮子目标写进各腿。"""
import json
import sys

sys.path.insert(0, r"D:/ChanQuant-Dev")

from ttrade import cross_live as XL
from ttrade import replay
from ttrade import strategy_runner as SR
from ttrade import strategy_store as S
from ttrade import tqdata

PORT = r"C:/Users/Administrator/AppData/Local/ChanQuant/portfolio.json"


def main():
    raw = json.load(open(PORT, encoding="utf-8"))
    cfg = S.StrategyConfig.from_dict(next(
        c for c in raw if c.get("sid") == "e74547b02193"))   # 黑色截面对冲，8 腿
    r = SR.PortfolioRunner(spec=None)
    print("配置:", cfg.name, "| 品种", len(cfg.symbols), "| 周期", cfg.period)
    print("RT ok?", tqdata.is_multiday(cfg.period),
          tqdata.PERIODS.get(cfg.period, (cfg.period, 1))[0])

    r.add(cfg)
    print("拆腿:", len(r.slots()), "槽 / groups", len(r._groups.get(cfg.sid, [])),
          "/ cross engine", len(r._cross))
    assert len(r.slots()) == len(cfg.symbols)
    assert len(r._cross) == 1
    assert all(r._child_of.get(s) == cfg.sid for s in r._groups[cfg.sid])

    r.enable(cfg.sid, True)
    errs = {s.cfg.symbol: s.error for s in r.slots() if s.error}
    print("启动后错误:", errs if errs else "无")
    assert not errs, errs
    assert all(s.running for s in r.slots())
    print("本金:", {s.cfg.symbol: s.cfg.principal for s in r.slots()})

    # 用真历史帧冒充行情，验 tick 能把权重折成各腿目标。下单链路整段 stub 掉
    frames = {}
    mk = "cn"
    for s in r.slots():
        df = tqdata.load_main(s.cfg.symbol, s.cfg.exchange, cfg.period, adjust="qfq")
        df = replay.window(df, cfg.range_years)
        # 本地历史末根不一定正好落在调仓日；截到最近一个调仓行，
        # 才能验证「调仓日 → 真的写了目标」这条链路
        frames[s.cfg.key()] = df
    idx = XL.union_index(frames)
    # 2026-11-25：用**完整行情**，故意不让最后一根落在调仓日。用户报的正是
    # 「非调仓日理论仓全 0」——老口径把 L-1 卡在 %step 上，黑色/化工永不整除。
    # 修好后即使最后一根不是调仓行，引擎也该按「最近调仓行」出仓位。
    print("喂入帧行:", len(idx), "截止", idx[-1], "(不截到调仓日)")
    r.feed = object()                       # tick 只判非 None
    r._subscribe = lambda st: None

    def _fake_frames(x, sts):
        for s in sts:
            x.put(s.cfg.key(), 1, frames[s.cfg.key()])
        return frames, ""
    r._cross_frames = _fake_frames
    r._open_now = lambda c: True
    r._mark_price = lambda st, df: float(df["close"].iloc[-1])
    r._volume_multiple = lambda st: 10.0
    r._rebalance = lambda st: None
    r._chase = lambda st: None
    r._intrabar_tick = lambda st: None
    r._diagw = lambda tag, msg: print(f"  [{tag}] {msg}")
    r.on_log(print)
    _orig_refresh = r._refresh_signal

    def _dbg(st):
        try:
            _orig_refresh(st)
        except Exception:
            import traceback
            traceback.print_exc()
            raise
    r._refresh_signal = _dbg
    r.tick()
    print("tick 后错误:", {s.cfg.symbol: s.error for s in r.slots() if s.error})
    x = r._cross[cfg.sid]
    print("引擎状态: drop", x.drop, "at", x.at, "step", x.step,
          "n_calc", x.n_calc, "w", None if x.weights is None else float(x.weights.abs().sum()))
    tgt = {s.cfg.symbol: int(s.target) for s in r.slots()}
    print("tick 后目标:", tgt)
    print("非 0 腿:", sum(1 for v in tgt.values() if v),
          "| 多头", sum(v for v in tgt.values() if v > 0),
          "| 空头", sum(v for v in tgt.values() if v < 0))
    assert any(v for v in tgt.values()), "一篮子目标全是 0"
    theo = {s.cfg.symbol: (s.signal, s.lots, s.theo_px > 0) for s in r.slots()}
    print("理论列:", theo)
    assert all(t[2] for t in theo.values() if t[0]), "有仓的腿没写下理论建仓价"
    # 用户 2026-11-25：理论仓与「是不是调仓日」无关。完整行情末根不是调仓行，
    # 引擎也该按最近调仓行给出非空理论仓（老口径这里全 0）
    n_theo = sum(1 for s in r.slots() if r._theo_qty(s) != 0)
    print("理论仓非 0 的腿:", n_theo, "/", len(r.slots()))
    assert n_theo > 0, "非调仓日理论仓全 0 —— 用户报的问题又回来了"

    r.enable(cfg.sid, False)
    assert not any(s.running for s in r.slots())
    r.remove(cfg.sid)
    print("删除后:", len(r.slots()), "槽 /", len(r._cross), "台状态机")
    assert not r.slots() and not r._cross

    # 跑不了的口径必须在 enable() 就说清楚，不能等到下单才出事
    ml = S.StrategyConfig.from_dict(next(
        c for c in raw if c.get("sid") == "19c454365bc7"))   # 油脂截面对冲（ML）
    r2 = SR.PortfolioRunner(spec=None)
    r2.add(ml)
    r2.enable(ml.sid, True)
    msg = {s.cfg.symbol: s.error for s in r2.slots()}
    print("ML 策略拒绝原因:", list(msg.values())[0][:60])
    assert all("截面机器学习" in v for v in msg.values())
    assert not any(s.running for s in r2.slots())
    print("\n✅ 接线验收通过")


if __name__ == "__main__":
    main()
