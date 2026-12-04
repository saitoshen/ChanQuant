# -*- coding: utf-8 -*-
"""截面里某条腿「换月待重刷」时，不许整篮停 —— 验证兜底帧能用。

用户 2026-12-04：截面策略里一个品种换月（截图：`全品种截面对冲4: CY: 库尾之后有
换月，复权因子待重刷 … 截面本轮不算（保持上一组权重）`），整条截面就不算了。

`_cross_frames()` 原来只要有一条腿 `frame_ok=False` 就 `return {}, 原因`。
现在改成：该腿退回「库尾为止的前复权历史」，其余腿照常 → 截面继续。

    python _tools/_check_cross_switch_fallback.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

BAD = []


def ok(cond, msg):
    if not cond:
        BAD.append(msg)
    print(("  OK   " if cond else "  FAIL ") + msg)


def main() -> int:
    from ttrade import strategy_runner as SR
    from ttrade import tqdata
    from ttrade.strategy_store import StrategyConfig

    d = tqdata.load_main("CY", "CZCE", "1d", adjust="qfq") if _has("CY") else None
    if d is None or len(d) < 200:
        d = tqdata.load_main("RB", "SHFE", "1d", adjust="qfq")
    cfg = StrategyConfig(sid="t", name="t", symbol="CY", exchange="CZCE",
                         period="1d_tq", family="cross")
    st = SR.SlotState(cfg=cfg)
    st.frame_ok = False
    st.frame_note = "库尾之后有换月，复权因子待重刷"

    class Fake:
        _qfq_base = {}
        _skey = staticmethod(SR.PortfolioRunner._skey)
        _cross_history_only = SR.PortfolioRunner._cross_history_only

        def _with_aux(self, s, df):
            return df

    f = Fake()
    f._qfq_base[f._skey(cfg)] = d
    got = f._cross_history_only(st)
    ok(got is not None and len(got) > 2,
       f"兜底帧非空（{0 if got is None else len(got)} 根）")
    if got is not None and len(got):
        ok(got.index[-1] <= d.index[-1],
           f"兜底帧不越过库尾（{got.index[-1]} ≤ {d.index[-1]}）")
        jump = float(got["close"].pct_change().abs().max())
        ok(jump < 0.5, f"兜底帧没有离谱跳空（单根最大 {jump*100:.1f}%）")

    # 库里根本没有这个品种 ⇒ 仍应返回 None（让上层整篮停，别拿空表硬算）
    f._qfq_base.clear()
    ok(f._cross_history_only(st) is None, "库里没有历史时返回 None（该停还是要停）")

    # 源码级：`_cross_frames` 里必须先试兜底，不能直接 return
    import inspect

    src = inspect.getsource(SR.PortfolioRunner._cross_frames)
    i_fb = src.find("_cross_history_only")
    i_ret = src.find('return {}, (f"{st.cfg.symbol}：')
    ok(i_fb > 0 and (i_ret < 0 or i_fb < i_ret),
       "`_cross_frames` 先试兜底再决定要不要放弃")

    print()
    if BAD:
        print(f"FAIL（{len(BAD)} 项）")
        for m in BAD:
            print("  -", m)
        return 1
    print("OK  换月那条腿用「库尾为止的历史」继续参与截面，其余腿照常")
    return 0


def _has(sym: str) -> bool:
    from ttrade import specs as SP

    return sym in {getattr(s, "symbol", "") for s in getattr(SP, "SPECS", {}).values()}


if __name__ == "__main__":
    raise SystemExit(main())
