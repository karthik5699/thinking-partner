"""Test 04: Black-76 finite-diff Greeks/IV, stub exclusion, no Golden Rule, vetoes, and 2x Watchdog."""
from __future__ import annotations

import copy, re
from datetime import date
from pathlib import Path
from thinking_partner import black76, config, engine
from thinking_partner.kotak_adapter import KotakAdapter

REPO = Path(__file__).resolve().parents[1]
FIXTURES = REPO / "tests" / "fixtures"


def _load_fixture_inputs(tmp_path: Path) -> tuple[dict, list[dict], list[dict], list[dict], list[dict], list[dict]]:
    cfg = config.load_config(REPO / "config" / "config.yaml")
    cfg["paths"]["locks_dir"] = str(tmp_path / "locks")
    adp = KotakAdapter(cfg, sample_dir=FIXTURES)
    sm = adp.fetch_scrip_master(date(2026, 4, 8))

    def _rows(slot: str, ts_iso: str) -> list[dict]:
        q, _ = adp.fetch_quotes(sm, slot_hint=slot)
        sp, vx, fn, fx = q["NIFTY_SPOT"]["ltp"], q["INDIA_VIX"]["ltp"], q["NIFTY_FUT_NEAR"]["ltp"], q["NIFTY_FUT_NEXT"]["ltp"]
        return [
            {"trade_date": "2026-04-08", "snapshot_ts_ist": ts_iso, "expiry_date": x["expiry_date"], "expiry_label": x["expiry_label"], "strike": x["strike"], "opt_type": x["opt_type"], "lot_size": x["lot_size"], "spot_price": sp, "fut_price": fn if x["expiry_label"] == "M1_MONTHLY" else fx, "india_vix": vx, "ltp": q[x["canonical_id"]]["ltp"], "bid": q[x["canonical_id"]]["bid"], "ask": q[x["canonical_id"]]["ask"], "oi_qty": q[x["canonical_id"]]["oi_qty"], "quote_status": q[x["canonical_id"]]["quote_status"]}
            for x in sm if x.get("instrument_type") == "OPTIDX"
        ]

    oc_open, oc_prev, oc_now = _rows("09:20", "2026-04-08T09:20:00+05:30"), _rows("10:15", "2026-04-08T10:15:15+05:30"), _rows("11:15", "2026-04-08T11:15:15+05:30")
    cands = adp.fetch_1h_candles(config.now_ist("2026-04-08T11:15:15+05:30"))
    return cfg, oc_now, oc_prev, oc_open, [c for c in cands if c["instrument_key"] == "NIFTY_SPOT"], [c for c in cands if c["instrument_key"] == "NIFTY_FUT_NEAR"]


def test_black76_finite_diff_greeks_and_iv_roundtrip() -> None:
    F, K, T, r, sig, dF, ds, dT = 24570.6, 23800.0, 20.18 / 365.0, 0.065, 0.171, 1e-2, 1e-4, 1e-5
    for opt in ("CE", "PE"):
        g = black76.b76_greeks(F, K, T, r, sig, opt)
        fd_d = (black76.b76_price(F + dF, K, T, r, sig, opt) - black76.b76_price(F - dF, K, T, r, sig, opt)) / (2 * dF)
        fd_g = (black76.b76_price(F + dF, K, T, r, sig, opt) - 2 * g["price"] + black76.b76_price(F - dF, K, T, r, sig, opt)) / (dF * dF)
        fd_v = (black76.b76_price(F, K, T, r, sig + ds, opt) - black76.b76_price(F, K, T, r, sig - ds, opt)) / (2 * ds) * 0.01
        fd_t = (black76.b76_price(F, K, T - dT, r, sig, opt) - black76.b76_price(F, K, T + dT, r, sig, opt)) / (2 * dT) / 365.0
        assert abs(g["delta"] - fd_d) < 1e-4 and abs(g["gamma"] - fd_g) < 1e-4 and abs(g["vega"] - fd_v) < 1e-4 and abs(g["theta"] - fd_t) < 1e-4
        assert abs((black76.solve_iv(g["price"], F, K, T, r, opt) or 0.0) - sig) < 1e-5
    assert black76.solve_iv(None, F, K, T, r, "PE") is None and black76.solve_iv(0.0, F, K, T, r, "PE") is None
    assert black76.solve_iv(1.0, F, 24000.0, T, r, "CE") is None


def test_stub_exclusion_no_golden_rule_and_hard_vetoes(tmp_path: Path) -> None:
    eng_src = (REPO / "src" / "thinking_partner" / "engine.py").read_text(encoding="utf-8")
    assert not re.search(r"Golden Rule|HH\+HL|HH/HL|LH/LL|VETO_SWING", eng_src, re.I)

    cfg, oc_now, oc_prev, oc_open, spot_1h, fut_1h = _load_fixture_inputs(tmp_path)
    as_of, breadth = config.now_ist("2026-04-08T11:15:15+05:30"), {"breadth_regime": "CONSTRUCTIVE", "b_score": 58.0}
    res = engine.evaluate_1h_scan(cfg, oc_now, oc_prev, oc_open, spot_1h, fut_1h, [14.0, 14.5], breadth, [], as_of, "11:15")
    assert res["stage1_verdict"] == "PASS_TO_LLM" and res["candidate"]["short_strike"] == 23800.0 and res["candidate"]["long_strike"] == 23600.0 and res["candidate"]["max_payoff_loss_inr"] <= 16000.0

    stub_bar = {**spot_1h[-1], "candle_open_ts_ist": "2026-04-08T15:15:00+05:30", "is_stub": 1, "high": 99999.0, "low": 100.0, "close": 50000.0}
    assert engine.atr_capped_last(spot_1h) == engine.atr_capped_last(spot_1h + [stub_bar])
    assert engine.spot_equiv_vwap(fut_1h, spot_1h) == engine.spot_equiv_vwap(fut_1h, spot_1h + [stub_bar])

    assert "VETO_LATE_SESSION_CUTOFF" in engine.evaluate_1h_scan(cfg, oc_now, oc_prev, oc_open, spot_1h, fut_1h, [14.5], breadth, [], as_of, "15:15")["veto_codes"]
    cfg_cap = copy.deepcopy(cfg); cfg_cap["risk"]["max_payoff_loss_inr"] = 4000.0
    assert "VETO_MAX_RISK_EXCEEDED" in engine.evaluate_1h_scan(cfg_cap, oc_now, oc_prev, oc_open, spot_1h, fut_1h, [14.5], breadth, [], as_of, "11:15")["veto_codes"]
    assert "VETO_SHORT_DTE" in engine.evaluate_1h_scan(cfg, oc_now, oc_prev, oc_open, spot_1h, fut_1h, [14.5], breadth, [], config.now_ist("2026-05-15T11:15:15+05:30"), "11:15")["veto_codes"]
    assert "VETO_MISSING_QUOTE" in engine.evaluate_1h_scan(cfg, [{**r, "spot_price": None} for r in oc_now], oc_prev, oc_open, spot_1h, fut_1h, [14.5], breadth, [], as_of, "11:15")["veto_codes"]


def test_watchdog_2x_stop_55pct_tp_dte_exits_and_missing_quote() -> None:
    cfg = config.load_config(REPO / "config" / "config.yaml")
    pos = {"position_id": "P1", "status": "OPEN", "track": "TRACK_A_NIFTY_SPREAD", "expiry_date": "2026-04-28", "short_strike": 23800.0, "long_strike": 23600.0, "opt_type": "PE", "lots": 1, "lot_size": 65, "entry_credit": 27.70, "opened_at_ist": "2026-04-01T11:15:00+05:30", "watchdog_state": "GREEN"}
    as_of = config.now_ist("2026-04-10T11:15:00+05:30")

    def _oc(s_ask: float | None, l_bid: float | None) -> list[dict]:
        return [
            {"expiry_date": "2026-04-28", "strike": 23800.0, "opt_type": "PE", "lot_size": 65, "fut_price": 24400.0, "ltp": s_ask, "bid": (s_ask - 1.0 if s_ask else None), "ask": s_ask, "oi_qty": 4000000, "quote_status": "OK" if s_ask else "MISSING_PRICE"},
            {"expiry_date": "2026-04-28", "strike": 23600.0, "opt_type": "PE", "lot_size": 65, "fut_price": 24400.0, "ltp": l_bid, "bid": l_bid, "ask": (l_bid + 1.0 if l_bid else None), "oi_qty": 2000000, "quote_status": "OK" if l_bid else "MISSING_PRICE"},
        ]

    w_red = engine.evaluate_watchdog([pos], _oc(146.0, 90.0), None, 24100.0, cfg, as_of)[0]
    assert w_red["new_state"] == "RED" and w_red["recommendation"] == "EXIT_FULL_SPREAD" and "BUYBACK_2X_STOP" in w_red["trigger_reasons"]
    w_tp = engine.evaluate_watchdog([pos], _oc(32.0, 20.0), None, 24600.0, cfg, as_of)[0]
    assert w_tp["new_state"] == "PROFIT_TARGET" and w_tp["recommendation"] == "TAKE_PROFIT"
    w_d7 = engine.evaluate_watchdog([pos], _oc(45.0, 20.0), None, 24500.0, cfg, config.now_ist("2026-04-22T11:15:00+05:30"))[0]
    assert w_d7["new_state"] == "ORANGE" and w_d7["recommendation"] == "TIME_EXIT_ROLL"
    w_d5 = engine.evaluate_watchdog([pos], _oc(45.0, 20.0), None, 24500.0, cfg, config.now_ist("2026-04-24T11:15:00+05:30"))[0]
    assert w_d5["new_state"] == "RED" and "TIME_EXIT_RED_DTE5" in w_d5["trigger_reasons"]
    w_miss = engine.evaluate_watchdog([pos], _oc(None, 20.0), None, 24500.0, cfg, as_of)[0]
    assert w_miss["quote_missing"] is True and "WATCHDOG_QUOTE_MISSING" in w_miss["trigger_reasons"]
