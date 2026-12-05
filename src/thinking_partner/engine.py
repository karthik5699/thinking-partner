"""Pure-stdlib on-the-fly indicators, 15+ DTE monthly 1H gatekeeper, and hourly Watchdog."""
from __future__ import annotations
import math, statistics
from datetime import date, datetime
from typing import Any
from thinking_partner.black76 import IST, b76_greeks, enrich_oc_chain, interp_iv_at_delta, solve_iv, valid_mark

def ema_series(vals: list[float], period: int) -> list[float]:
    if not vals or period <= 0: return []
    a = 2.0 / (period + 1.0)
    if len(vals) < period:
        out = [float(vals[0])]
        for v in vals[1:]: out.append(a * float(v) + (1.0 - a) * out[-1])
        return out
    out = [float(v) for v in vals[: period - 1]] + [sum(float(v) for v in vals[:period]) / period]
    for v in vals[period:]: out.append(a * float(v) + (1.0 - a) * out[-1])
    return out

def rsi_last(closes: list[float], period: int = 14) -> float | None:
    if len(closes) < period + 1: return None
    diffs = [float(closes[i]) - float(closes[i - 1]) for i in range(1, len(closes))]
    ag = sum(max(d, 0.0) for d in diffs[:period]) / period
    al = sum(max(-d, 0.0) for d in diffs[:period]) / period
    for d in diffs[period:]:
        ag, al = (ag * (period - 1) + max(d, 0.0)) / period, (al * (period - 1) + max(-d, 0.0)) / period
    return 100.0 if al <= 1e-12 else round(100.0 - 100.0 / (1.0 + ag / al), 2)

def atr_capped_last(bars: list[dict[str, Any]], period: int = 14, cap_mult: float = 2.0) -> float | None:
    clean = [b for b in bars if not b.get("is_stub") and all(b.get(k) is not None for k in ("high", "low", "close"))]
    if len(clean) < 2: return None
    med = max(statistics.median([float(b["high"]) - float(b["low"]) for b in clean][-20:]), 1.0)
    trs = [min(max(float(clean[i]["high"]) - float(clean[i]["low"]), abs(float(clean[i]["high"]) - float(clean[i - 1]["close"])), abs(float(clean[i]["low"]) - float(clean[i - 1]["close"]))), cap_mult * med) for i in range(1, len(clean))]
    if len(trs) < period: return round(statistics.mean(trs), 2)
    atr = sum(trs[:period]) / period
    for tr in trs[period:]: atr = (atr * (period - 1) + tr) / period
    return round(atr, 2)

def spot_equiv_vwap(fut_bars: list[dict[str, Any]], spot_bars: list[dict[str, Any]]) -> dict[str, float | None]:
    fb = [b for b in fut_bars if not b.get("is_stub") and all(b.get(k) is not None for k in ("high", "low", "close"))]
    sb = [b for b in spot_bars if not b.get("is_stub") and b.get("close") is not None]
    if not fb or not sb: return {"session_vwap": None, "weekly_vwap": None, "basis_pts": None}
    basis, td = float(fb[-1]["close"]) - float(sb[-1]["close"]), str(fb[-1]["trade_date"])
    yw = date.fromisoformat(td).isocalendar()[:2]
    def _vw(sub: list[dict[str, Any]]) -> float | None:
        if not sub: return None
        tv = sum(int(x.get("volume") or 0) for x in sub)
        tp = lambda x: (float(x["high"]) + float(x["low"]) + float(x["close"])) / 3.0
        return round((sum(tp(x) * int(x.get("volume") or 0) for x in sub) / tv if tv > 0 else statistics.mean(tp(x) for x in sub)) - basis, 2)
    return {"session_vwap": _vw([x for x in fb if str(x["trade_date"]) == td]), "weekly_vwap": _vw([x for x in fb if date.fromisoformat(str(x["trade_date"])).isocalendar()[:2] == yw]), "basis_pts": round(basis, 2)}

def compute_ivp(vix_hist: list[float], cur_vix: float) -> float:
    clean = [float(v) for v in vix_hist if v is not None and float(v) > 0.0]
    return 50.0 if not clean else round(100.0 * sum(1 for v in clean if v < cur_vix) / len(clean), 1)

def classify_vol_regime(vix: float, vix_chg_pct: float, cfg: dict[str, Any]) -> str:
    vr = cfg.get("strategy", {}).get("vol_regimes", {})
    if vix > float(vr.get("vix_elevated_upper", 26.0)) or vix_chg_pct >= float(vr.get("vix_intraday_spike_pct", 15.0)): return "VOL_SHOCK"
    if vix < float(vr.get("vix_floor", 10.5)): return "VOL_CRUSH_LOW"
    if vix < float(vr.get("vix_low_upper", 13.5)): return "LOW_VOL"
    return "GOLDILOCKS_SELL" if vix <= float(vr.get("vix_goldilocks_upper", 20.0)) else "ELEVATED_VOL"

def compute_breadth_regime(conn_or_rows: Any, cfg: dict[str, Any]) -> dict[str, Any]:
    if hasattr(conn_or_rows, "execute"):
        cur = conn_or_rows.execute("SELECT entity_id, trade_date, close, adj_factor, data_quarantine FROM equity_eod ORDER BY entity_id, trade_date")
        rows = [dict(r) if hasattr(r, "keys") else {"entity_id": r[0], "trade_date": r[1], "close": r[2], "adj_factor": r[3], "data_quarantine": r[4]} for r in cur.fetchall()]
    else:
        rows = list(conn_or_rows or [])
    by_id, nifty = {}, []
    for r in rows:
        if r.get("close") is None or float(r["close"]) <= 0.0 or int(r.get("data_quarantine") or 0): continue
        adj, eid = float(r["close"]) * float(r.get("adj_factor") or 1.0), str(r["entity_id"])
        (nifty if eid == "INDEX:NIFTY50" else by_id.setdefault(eid, [])).append(adj) if (eid == "INDEX:NIFTY50" or not eid.startswith("INDEX:")) else None
    elig = [s for s in by_id.values() if len(s) >= 200]
    if len(elig) < 10:
        return {"breadth_regime": "CONSTRUCTIVE", "b_score": 55.0, "pct_above_50dma": None, "pct_above_200dma": None, "is_divergent": False, "breadth_source": "INSUFFICIENT_HISTORY"}
    p50 = round(100.0 * sum(1 for s in elig if s[-1] > sum(s[-50:]) / 50.0) / len(elig), 1)
    p200 = round(100.0 * sum(1 for s in elig if s[-1] > sum(s[-200:]) / 200.0) / len(elig), 1)
    prev5 = [s for s in elig if len(s) >= 205]
    d5 = (p50 - 100.0 * sum(1 for s in prev5 if s[-6] > sum(s[-55:-5]) / 50.0) / len(prev5)) if prev5 else 0.0
    is_div = bool(len(nifty) >= 20 and nifty[-1] >= 0.985 * max(nifty[-20:]) and (p50 < 48.0 or d5 <= -7.0))
    reg = "RISK_OFF_BEAR" if (p50 < 35.0 and p200 < 45.0) else ("DIVERGENT_WARNING" if is_div else ("THRUST_BULL" if (p50 >= 62.0 and p200 >= 55.0) else "CONSTRUCTIVE"))
    return {"breadth_regime": reg, "b_score": round(0.60 * p50 + 0.40 * p200, 1), "pct_above_50dma": p50, "pct_above_200dma": p200, "is_divergent": is_div, "breadth_source": "EQUITY_EOD"}

def _build_3h_closes(spot_bars: list[dict[str, Any]], as_of_dt: datetime) -> list[float]:
    buckets: dict[tuple[str, str], list[float]] = {}
    for b in spot_bars:
        if b.get("is_stub") or b.get("close") is None: continue
        hm = str(b.get("candle_close_ts_ist", ""))[11:16]
        half = "AM" if hm in ("10:15", "11:15", "12:15") else ("PM" if hm in ("13:15", "14:15", "15:15") else "")
        if half: buckets.setdefault((str(b["trade_date"]), half), []).append(float(b["close"]))
    td0, hm0 = as_of_dt.astimezone(IST).date().isoformat(), as_of_dt.astimezone(IST).strftime("%H:%M")
    return [g[-1] for (td, h), g in sorted(buckets.items()) if not (td == td0 and ((h == "AM" and hm0 < "12:15") or (h == "PM" and hm0 < "15:15")))]

def _quadrant(cur: dict[str, Any], prev: dict[str, Any] | None, pch: dict[str, Any] | None, ch: dict[str, Any], s_chg: float, cfg: dict[str, Any]) -> tuple[str, float]:
    if not prev: return "Q0_NEUTRAL", 0.0
    lot, st = int(cur.get("lot_size") or 65), cfg.get("strategy", {})
    doi = int(cur.get("oi_qty") or 0) - int(prev.get("oi_qty") or 0)
    roi = doi / max(int(prev.get("oi_qty") or 0), 2500 * lot)
    mp, ml, opt = float(st.get("quadrant_oi_chg_1h_pct", 0.015)), int(st.get("quadrant_min_delta_lots", 500)), cur["opt_type"].upper()
    toward = (s_chg < 0.0) if opt == "PE" else (s_chg > 0.0)
    iv0, iv1 = cur.get("iv"), prev.get("iv")
    div = (iv0 - iv1) * 100.0 if (iv0 is not None and iv1 is not None) else 0.0
    sd_ref = interp_iv_at_delta((pch or {}).get("pe_delta_iv" if opt == "PE" else "ce_delta_iv", []), cur["delta"]) if cur.get("delta") is not None else iv1
    div_sd = (iv0 - sd_ref) * 100.0 if (iv0 is not None and sd_ref is not None) else div
    datm = (ch["atm_iv"] - pch["atm_iv"]) * 100.0 if (ch.get("atm_iv") and pch and pch.get("atm_iv")) else 0.0
    if roi >= mp and doi >= ml * lot:
        if div_sd <= 0.15 or div <= 0.15: return "Q1_WRITING", roi
        return ("Q2_LONG_BUILDUP" if (div > 0.35 and div_sd > 0.35 and (datm >= -0.10 or toward)) else "Q1_MIXED"), roi
    if roi <= -mp and doi <= -ml * lot:
        return ("Q3_SHORT_COVERING" if (div > 0.15 or toward) else "Q4_LONG_UNWINDING"), roi
    return "Q0_NEUTRAL", roi

def evaluate_1h_scan(
    cfg: dict[str, Any], oc_now: list[dict[str, Any]], oc_prev: list[dict[str, Any]] | None,
    oc_open: list[dict[str, Any]] | None, spot_1h: list[dict[str, Any]], fut_1h: list[dict[str, Any]],
    vix_hist: list[float], breadth: dict[str, Any], open_positions: list[dict[str, Any]],
    as_of_dt: datetime, slot: str,
) -> dict[str, Any]:
    mkt, risk, st = cfg.get("market", {}), cfg.get("risk", {}), cfg.get("strategy", {})
    r_rate, vetoes = float(mkt.get("risk_free_rate", 0.065)), []
    def _done(v: str, vl: list[str], sc=None, cand=None, reg=None, oce=None) -> dict[str, Any]:
        return {"stage1_verdict": v, "veto_codes": list(dict.fromkeys(vl)), "scorecard": sc or {"regime": 0, "ta_1h": 0, "oc_hourly": 0, "econ": 0, "total": 0, "min_hurdle": int(st.get("min_total_score", 72))}, "candidate": cand, "regime": reg or {}, "oc_evidence": oce or {}, "slot": slot}

    if slot == "15:15" and not mkt.get("allow_1515_new_entries", False): return _done("SILENT_VETO", ["VETO_LATE_SESSION_CUTOFF"])
    sb, fb = [b for b in spot_1h if not b.get("is_stub")], [b for b in fut_1h if not b.get("is_stub")]
    if not sb or any(sb[-1].get(k) is None for k in ("open", "high", "low", "close")) or not oc_now: return _done("SILENT_VETO", ["VETO_MISSING_QUOTE"])
    if sb[-1].get("quality") == "DEGRADED": return _done("SILENT_VETO", ["VETO_DATA_DEGRADED"])
    spot = next((float(r["spot_price"]) for r in oc_now if r.get("spot_price") is not None), None)
    vix = next((float(r["india_vix"]) for r in oc_now if r.get("india_vix") is not None), None)
    if spot is None or vix is None: return _done("SILENT_VETO", ["VETO_MISSING_QUOTE"])
    if int(st.get("min_snapshots_today", 2)) >= 2 and not (oc_prev or oc_open): return _done("SILENT_VETO", ["VETO_OC_HISTORY_INSUFFICIENT"])

    pvix = float(vix_hist[-1]) if vix_hist else vix
    vchg, ivp = ((vix - pvix) / pvix * 100.0 if pvix > 0 else 0.0), compute_ivp(vix_hist, vix)
    vreg = classify_vol_regime(vix, vchg, cfg)
    if vreg == "VOL_SHOCK": return _done("SILENT_VETO", ["VETO_VIX_SPIKE" if vchg >= float(st.get("vol_regimes", {}).get("vix_intraday_spike_pct", 15.0)) else "VETO_VIX_EXTREME"])
    if vreg == "VOL_CRUSH_LOW" and ivp < 30.0: return _done("SILENT_VETO", ["VETO_VIX_TOO_LOW"])

    by_lbl: dict[str, list[dict[str, Any]]] = {}
    for row in oc_now:
        lbl = str(row.get("expiry_label", ""))
        if lbl in ("M1_MONTHLY", "M2_MONTHLY"): by_lbl.setdefault(lbl, []).append(row)
    chains = {lbl: enrich_oc_chain(rows, spot, next((float(x["fut_price"]) for x in rows if x.get("fut_price") is not None), None), str(rows[0]["expiry_date"]), as_of_dt, r_rate) for lbl, rows in by_lbl.items()}
    min_dte = float(mkt.get("min_entry_dte_cal", 15.0))
    ts = (chains["M1_MONTHLY"]["atm_iv"] / chains["M2_MONTHLY"]["atm_iv"]) if ("M1_MONTHLY" in chains and "M2_MONTHLY" in chains and chains["M1_MONTHLY"]["atm_iv"] and chains["M2_MONTHLY"]["atm_iv"]) else 1.0
    if ts > 1.25: return _done("SILENT_VETO", ["VETO_TERM_BACKWARDATION"])
    tgt = "M1_MONTHLY" if ("M1_MONTHLY" in chains and chains["M1_MONTHLY"]["dte_cal_days"] >= min_dte and ts <= 1.15) else ("M2_MONTHLY" if ("M2_MONTHLY" in chains and chains["M2_MONTHLY"]["dte_cal_days"] >= min_dte) else None)
    if tgt is None: return _done("SILENT_VETO", ["VETO_SHORT_DTE"])
    ch = chains[tgt]

    # HTF bias: Daily/1H/3H EMAs + Weekly Spot-Equiv VWAP (NO swing-pivot rules)
    closes = [float(b["close"]) for b in sb]
    e20, e50 = ema_series(closes, 20), ema_series(closes, 50)
    atr1h = atr_capped_last(sb, 14) or max(float(sb[-1]["high"]) - float(sb[-1]["low"]), 25.0)
    rsi1h, vw = rsi_last(closes, 14) or 50.0, spot_equiv_vwap(fb, sb)
    cl, hl, ll, ol = closes[-1], float(sb[-1]["high"]), float(sb[-1]["low"]), float(sb[-1]["open"])
    c3h = _build_3h_closes(sb, as_of_dt)
    e3h = ema_series(c3h, min(20, max(len(c3h), 1)))
    by_day = {str(b["trade_date"]): float(b["close"]) for b in sb}
    dc = [by_day[d] for d in sorted(by_day)]
    de20, de50 = ema_series(dc, min(20, len(dc))), ema_series(dc, min(50, len(dc)))
    hp = (1 if cl > de20[-1] + 0.1 * atr1h else (-1 if cl < de20[-1] - 0.1 * atr1h else 0)) + (1 if de20[-1] > de50[-1] and e20[-1] >= e50[-1] else (-1 if de20[-1] < de50[-1] and e20[-1] <= e50[-1] else 0)) + (1 if (c3h and c3h[-1] > e3h[-1]) else (-1 if (c3h and c3h[-1] < e3h[-1]) else 0)) + (1 if (vw["weekly_vwap"] and cl > vw["weekly_vwap"] + 0.1 * atr1h) else (-1 if (vw["weekly_vwap"] and cl < vw["weekly_vwap"] - 0.1 * atr1h) else 0))
    htf = "STRONG_BULL" if hp >= 3 else ("BULL" if hp >= 1 else ("STRONG_BEAR" if hp <= -3 else ("BEAR" if hp <= -1 else "NEUTRAL")))
    breg = str(breadth.get("breadth_regime", "CONSTRUCTIVE"))
    reg_info = {"htf_bias": htf, "htf_points": hp, "vol_regime": vreg, "india_vix": vix, "ivp_1y": ivp, "breadth_regime": breg, "b_score": breadth.get("b_score"), "ts_ratio": round(ts, 3)}
    bull = htf in ("STRONG_BULL", "BULL") or (htf == "NEUTRAL" and cl >= e20[-1])
    strat_id, opt_type = ("BULL_PUT_SPREAD", "PE") if bull else ("BEAR_CALL_SPREAD", "CE")
    if (bull and breg == "RISK_OFF_BEAR") or (not bull and breg == "THRUST_BULL" and (breadth.get("pct_above_50dma") or 0) > 75.0): return _done("SILENT_VETO", ["VETO_BREADTH_RISK_OFF"], reg=reg_info)

    rng, body, clv, z20, svw = max(hl - ll, 0.05), abs(cl - ol), (cl - ll) / max(hl - ll, 0.05), (cl - e20[-1]) / atr1h, vw["session_vwap"] or e20[-1]
    if rng > 2.6 * atr1h: vetoes.append("VETO_CLIMAX_BAR")
    if (bull and (z20 > 2.40 or rsi1h > 76.0)) or (not bull and (z20 < -2.40 or rsi1h < 24.0)): vetoes.append("VETO_OVEREXTENDED")
    if len(sb) >= 4 and abs(e20[-1] - e50[-1]) < 0.25 * atr1h and statistics.mean([max(0.0, min(float(sb[i]["high"]), float(sb[i-1]["high"])) - max(float(sb[i]["low"]), float(sb[i-1]["low"]))) / max(max(float(sb[i]["high"]), float(sb[i-1]["high"])) - min(float(sb[i]["low"]), float(sb[i-1]["low"])), 0.05) for i in range(-3, 0)]) > 0.65:
        vetoes.append("VETO_CHOP_REGIME")
    trig = (((min(ol, cl) - ll) / rng >= 0.35 and clv >= 0.60 and cl >= e20[-1] - 0.15 * atr1h) or (cl > ol and body / rng >= 0.48 and clv >= 0.70 and cl > e20[-1] and cl >= svw) or (len(closes) >= 2 and closes[-1] > e20[-1] and closes[-2] > e20[-2] and cl >= svw and clv >= 0.55)) if bull else (((hl - max(ol, cl)) / rng >= 0.35 and clv <= 0.40 and cl <= e20[-1] + 0.15 * atr1h) or (cl < ol and body / rng >= 0.48 and clv <= 0.30 and cl < e20[-1] and cl <= svw) or (len(closes) >= 2 and closes[-1] < e20[-1] and closes[-2] < e20[-2] and cl <= svw and clv <= 0.45))
    if not trig: vetoes.append("VETO_NO_TA_TRIGGER")
    if vetoes: return _done("SILENT_VETO", vetoes, reg=reg_info)

    # Hourly Monthly OC Confluence
    p_rows = [r for r in (oc_prev or oc_open or []) if str(r.get("expiry_label", "")) == tgt]
    o_rows = [r for r in (oc_open or oc_prev or []) if str(r.get("expiry_label", "")) == tgt]
    pspot = next((float(r["spot_price"]) for r in p_rows if r.get("spot_price") is not None), spot)
    pch = enrich_oc_chain(p_rows, pspot, next((float(x["fut_price"]) for x in p_rows if x.get("fut_price") is not None), None), ch["expiry_date"], as_of_dt, r_rate) if p_rows else None
    och = enrich_oc_chain(o_rows, pspot, next((float(x["fut_price"]) for x in o_rows if x.get("fut_price") is not None), None), ch["expiry_date"], as_of_dt, r_rate) if o_rows else pch
    wall, owall = (ch["put_wall"], ch["call_wall"]) if bull else (ch["call_wall"], ch["put_wall"])
    if wall is None: return _done("SILENT_VETO", ["VETO_NO_VALID_SHORT_STRIKE"], reg=reg_info)
    wr = ch["by_strike"][wall["strike"]][opt_type]
    pwr = pch["by_strike"].get(wall["strike"], {}).get(opt_type) if pch else None
    owr = och["by_strike"].get(wall["strike"], {}).get(opt_type) if och else None
    quad, roi = _quadrant(wr, pwr, pch, ch, spot - pspot, cfg)
    oopt = "CE" if bull else "PE"
    oquad = _quadrant(ch["by_strike"][owall["strike"]][oopt], pch["by_strike"].get(owall["strike"], {}).get(oopt) if pch else None, pch, ch, spot - pspot, cfg)[0] if owall else "Q0_NEUTRAL"
    if quad == "Q2_LONG_BUILDUP": vetoes.append("VETO_LONG_DEMAND_FLOW")
    if quad == "Q3_SHORT_COVERING" or roi <= float(st.get("wall_unwind_veto_1h_pct", -0.05)): vetoes.append("VETO_WALL_UNWINDING")
    dpe = dce = ape = ace = 0
    for r_ in ch["rows"]:
        if abs(float(r_["strike"]) - ch["atm_strike"]) > 600.0: continue
        pr = pch["by_strike"].get(float(r_["strike"]), {}).get(r_["opt_type"]) if pch else None
        d = int(r_["oi_qty"] or 0) - (int(pr["oi_qty"] or 0) if pr else int(r_["oi_qty"] or 0))
        if r_["opt_type"] == "PE": dpe, ape = dpe + d, ape + abs(d)
        else: dce, ace = dce + d, ace + abs(d)
    nfi = (dpe - dce) / (ape + ace + 1.0)
    dpcr = (ch["pcr_core"] - pch["pcr_core"]) if (ch["pcr_core"] and pch and pch["pcr_core"]) else 0.0
    if (bull and nfi < -0.20 and dpcr < -0.03) or (not bull and nfi > 0.20 and dpcr > 0.03): vetoes.append("VETO_FLOW_DIVERGENCE")
    sdec = (100.0 * (och["atm_straddle"] - ch["atm_straddle"]) / och["atm_straddle"]) if (och and och["atm_straddle"] and ch["atm_straddle"]) else 0.0
    if sdec <= -5.0: vetoes.append("VETO_STRADDLE_EXPANSION")
    if vetoes: return _done("SILENT_VETO", vetoes, reg=reg_info)

    # Portfolio cap & Spread Structuring (HARD <= 16,000 max payoff loss cap)
    osp = [p for p in open_positions if p.get("status", "OPEN") == "OPEN" and p.get("track", "TRACK_A_NIFTY_SPREAD") == "TRACK_A_NIFTY_SPREAD"]
    if len(osp) >= int(risk.get("max_concurrent_spreads", 2)) or sum(1 for p in osp if p.get("strategy_type") == strat_id) >= int(risk.get("max_same_direction", 1)):
        return _done("SILENT_VETO", ["VETO_MAX_OPEN_RISK"], reg=reg_info)
    db = st.get("delta_bands", {}).get(vreg, st.get("delta_bands", {}).get("GOLDILOCKS_SELL", {}))
    dmin, did, dmax = float(db.get("min", 0.15)), float(db.get("ideal", 0.20)), float(db.get("max", 0.25))
    cgex = sum(x["net_gex_cr"] for x in chains.values())
    tight = (breg == "DIVERGENT_WARNING") or bool(ch["zero_gamma_level"] and spot < ch["zero_gamma_level"])
    if tight: dmax = min(dmax, 0.17 if breg == "DIVERGENT_WARNING" else 0.18)
    kem, em, rcap = float(st.get("em_cushion_mult_elevated", 0.85) if vreg == "ELEVATED_VOL" else st.get("em_cushion_mult", 0.70)), ch["em_use"] or 500.0, float(risk.get("max_payoff_loss_inr", 16000.0))
    cwr_min, mcred = float(db.get("cwr_min", 0.12)) - (0.025 if tight else 0.0), (18.0 if tight else float(db.get("min_credit_pts", 22.0)))
    mromc, mroma = (0.030, 0.30) if tight else (float(st.get("min_rom_cycle", 0.035)), float(st.get("min_rom_ann", 0.38)))
    best, miss, rhit, thin = None, False, False, False
    for rs in ch["rows"]:
        ks = float(rs["strike"])
        if rs["opt_type"] != opt_type or ks % 100.0 != 0.0 or rs["delta"] is None or not (dmin <= abs(rs["delta"]) <= dmax): continue
        if (bull and ks > wall["strike"]) or (not bull and ks < wall["strike"]) or (((spot - ks) if bull else (ks - spot)) < kem * em): continue
        if rs.get("quote_status", "OK") != "OK" or rs.get("bid") is None or rs.get("ask") is None: miss = True; continue
        lot = int(rs.get("lot_size") or 65)
        for w in db.get("widths", [200, 300, 100]):
            kl = ks - float(w) if bull else ks + float(w)
            rl = ch["by_strike"].get(kl, {}).get(opt_type)
            if not rl or rl.get("quote_status", "OK") != "OK" or rl.get("ask") is None or rl.get("bid") is None: miss = True; continue
            ce, cm = float(rs["bid"]) - float(rl["ask"]), float(rs["mark_price"]) - float(rl["mark_price"])
            rmax, mloss = float(w) - ce, (float(w) - ce) * lot
            if mloss > rcap: rhit = True; continue
            cwr = ce / float(w)
            fees = max(1.50, 0.0025 * (float(rs["bid"]) + float(rl["ask"])) + float(risk.get("brokerage_roundtrip_inr", 80.0)) / lot)
            mgn = max(2.2 * mloss, 0.022 * spot * lot)
            rc, ra = ((ce - fees) * lot) / mgn, (((ce - fees) * lot) / mgn) * (365.0 / max(ch["dte_cal_days"] - 7.0, 7.0))
            if ce < mcred or not (cwr_min <= cwr <= 0.38) or rc < mromc or ra < mroma: thin = True; continue
            key = (-abs(abs(rs["delta"]) - did), rc)
            if best is None or key > best[0]:
                best = (key, {"strategy_id": strat_id, "expiry_date": ch["expiry_date"], "expiry_label": tgt, "dte_cal_days": ch["dte_cal_days"], "short_strike": ks, "long_strike": kl, "width_pts": float(w), "opt_type": opt_type, "short_delta": round(rs["delta"], 3), "long_delta": round(rl["delta"] or 0.0, 3), "credit_exec_pts": round(ce, 2), "credit_mid_pts": round(cm, 2), "est_fees_pts": round(fees, 2), "max_loss_pts": round(rmax, 2), "max_payoff_loss_inr": round(mloss, 2), "est_margin_per_lot_inr": round(mgn, 0), "cwr": round(cwr, 4), "rom_cycle": round(rc, 4), "rom_ann": round(ra, 3), "lots": 1, "lot_size": lot, "key_support_or_resistance": round(min(e20[-1], svw) if bull else max(e20[-1], svw), 1), "defending_oi_wall": wall["strike"], "tp55_buyback_pts": round(0.45 * ce, 2), "stop_loss_2x_buyback_pts": round(2.0 * ce, 2)})
    if best is None:
        return _done("SILENT_VETO", ["VETO_MAX_RISK_EXCEEDED" if rhit and not thin else ("VETO_MISSING_QUOTE" if miss and not thin else ("VETO_CREDIT_TOO_THIN" if thin else "VETO_NO_VALID_SHORT_STRIKE"))], reg=reg_info)
    cand = best[1]

    # 4-Pillar Scorecard (0-100)
    p1 = (12 if abs(hp) >= 3 else (8 if abs(hp) >= 1 else 3)) + (7 if (bull and breg == "THRUST_BULL") or (not bull and breg == "RISK_OFF_BEAR") else (5 if breg == "CONSTRUCTIVE" else 1)) + (6 if vreg == "GOLDILOCKS_SELL" and ivp >= 35.0 else (4 if vreg == "GOLDILOCKS_SELL" else 3))
    p2 = (9 if ((bull and cl > e20[-1] > e50[-1] and cl >= svw) or (not bull and cl < e20[-1] < e50[-1] and cl <= svw)) else 6) + (8 if abs(z20) <= 1.8 else 5) + (8 if (clv >= 0.65 if bull else clv <= 0.35) else 5)
    pers = (1 if roi > 0 else 0) + (1 if (owr and int(wr["oi_qty"] or 0) > int(owr["oi_qty"] or 0)) else 0)
    wis = 25.0 * min(max((wall["concentration_ratio"] - 1.2) / 1.3, 0.0), 1.0) + 0.35 * (50.0 * min(max((roi + 0.01) / 0.07, 0.0), 1.0) + 25.0 * pers) + 0.25 * {"Q1_WRITING": 100, "Q1_MIXED": 60, "Q0_NEUTRAL": 60, "Q4_LONG_UNWINDING": 40}.get(quad, 0) + 10.5
    p3 = min(35, round(0.12 * wis) + max(0, min(10, (10 if (nfi >= 0.20 if bull else nfi <= -0.20) else (6 if (nfi >= 0.0 if bull else nfi <= 0.0) else 3)) - (3 if (bull and (ch["pcr_core"] or 1.0) > 1.75) or (not bull and (ch["pcr_core"] or 1.0) < 0.55) else 0))) + (8 if (quad == "Q1_WRITING" and oquad == "Q3_SHORT_COVERING") else (5 if quad == "Q1_WRITING" else 3)) + min(5, max(0, (2 if sdec >= 0.0 else 0) + 2 + (1 if cgex > 0 else 0))))
    p4 = min(15, round((6 if abs(spot - cand["short_strike"]) >= 0.90 * em else 4) + (3 if 0.12 <= cand["cwr"] <= 0.26 else 1.5) + (2 if cand["rom_cycle"] >= 0.045 else 1.5) + (4 if (cand["credit_mid_pts"] - cand["credit_exec_pts"]) / max(cand["credit_mid_pts"], 0.1) <= 0.07 else 2.5)))
    tot, hurdle = int(p1 + p2 + p3 + p4), (80 if htf == "NEUTRAL" else (76 if vreg == "LOW_VOL" else (74 if vreg == "ELEVATED_VOL" else int(st.get("min_total_score", 72)))))
    fl = st.get("pillar_floors", {"regime": 12, "ta_1h": 14, "oc_hourly": 20, "econ": 8})
    sc = {"regime": p1, "ta_1h": p2, "oc_hourly": p3, "econ": p4, "total": tot, "min_hurdle": hurdle}
    oce = {"primary_chain": tgt, "wis": round(wis, 1), "wall_quadrant_1h": quad, "opp_quadrant_1h": oquad, "roi_1h": round(roi, 4), "nfi_1h": round(nfi, 3), "pcr_core": ch["pcr_core"], "straddle_decay_pct": round(sdec, 2), "skew_25d": ch["skew_25d"], "combined_net_gex_cr": round(cgex, 2)}
    if p1 < fl.get("regime", 12) or p2 < fl.get("ta_1h", 14) or p3 < fl.get("oc_hourly", 20) or p4 < fl.get("econ", 8):
        return _done("SILENT_PILLAR_FAIL", ["VETO_PILLAR_FLOOR"], sc, cand, reg_info, oce)
    return _done("PASS_TO_LLM" if tot >= hurdle else ("WATCH_LOG_ONLY" if tot >= 65 else "SILENT_LOW_SCORE"), [], sc, cand, reg_info, oce)

def evaluate_watchdog(
    open_positions: list[dict[str, Any]], oc_now: list[dict[str, Any]], oc_prev: list[dict[str, Any]] | None,
    spot_now: float | None, cfg: dict[str, Any], as_of_dt: datetime,
) -> list[dict[str, Any]]:
    wd, r_rate = cfg.get("watchdog", {}), float(cfg.get("market", {}).get("risk_free_rate", 0.065))
    n_idx = {(str(r["expiry_date"]), float(r["strike"]), str(r["opt_type"]).upper()): r for r in oc_now}
    p_idx = {(str(r["expiry_date"]), float(r["strike"]), str(r["opt_type"]).upper()): r for r in (oc_prev or [])}
    out: list[dict[str, Any]] = []
    for pos in open_positions:
        if pos.get("status", "OPEN") != "OPEN" or pos.get("track", "TRACK_A_NIFTY_SPREAD") != "TRACK_A_NIFTY_SPREAD": continue
        pid, pst, exp, opt = str(pos["position_id"]), str(pos.get("watchdog_state", "GREEN")), str(pos["expiry_date"]), str(pos["opt_type"]).upper()
        ks, kl, ec = float(pos["short_strike"]), float(pos["long_strike"]), pos.get("entry_credit")
        rs, rl = n_idx.get((exp, ks, opt)), n_idx.get((exp, kl, opt))
        if spot_now is None or ec is None or float(ec) <= 0.0 or not rs or not rl or rs.get("quote_status", "OK") != "OK" or rl.get("quote_status", "OK") != "OK" or rs.get("ask") is None or rl.get("bid") is None:
            out.append({"position_id": pid, "prev_state": pst, "new_state": pst, "should_alert": True, "quote_missing": True, "recommendation": "MANUAL_CHECK_MISSING_QUOTE", "trigger_reasons": ["WATCHDOG_QUOTE_MISSING"], "metrics": {}})
            continue
        ec_f, lot, lots = float(ec), int(pos.get("lot_size") or rs.get("lot_size") or 65), int(pos.get("lots") or 1)
        cexit = float(rs["ask"]) - float(rl["bid"])
        bb = cexit / ec_f
        dte = max((datetime.fromisoformat(f"{exp}T15:30:00+05:30").astimezone(IST) - as_of_dt.astimezone(IST)).total_seconds() / 86400.0, 1.0 / 1440.0)
        fwd = float(rs["fut_price"]) if rs.get("fut_price") is not None else spot_now * math.exp(r_rate * dte / 365.0)
        ms = valid_mark(rs)
        ivs = solve_iv(ms, fwd, ks, dte / 365.0, r_rate, opt) if ms is not None else None
        sd = abs(b76_greeks(fwd, ks, dte / 365.0, r_rate, ivs, opt)["delta"]) if ivs is not None else 0.0
        prs = p_idx.get((exp, ks, opt))
        wchg = ((int(rs.get("oi_qty") or 0) - int(prs.get("oi_qty") or 0)) / max(int(prs.get("oi_qty") or 0), 2500 * lot)) if prs else 0.0
        age_d = (as_of_dt.astimezone(IST) - datetime.fromisoformat(str(pos["opened_at_ist"])).astimezone(IST)).total_seconds() / 86400.0 if pos.get("opened_at_ist") else 99.0
        reasons, st_new, rec = [], "GREEN", "HOLD_MONITOR_CLOSE"
        if cexit <= (1.0 - float(wd.get("profit_target_capture_pct", 0.55))) * ec_f or cexit <= 10.0 or (age_d <= float(wd.get("fast_profit_window_days", 5)) and cexit <= (1.0 - float(wd.get("fast_profit_capture_pct", 0.40))) * ec_f) or (sd <= 0.07 and cexit <= 14.0):
            st_new, rec, reasons = "PROFIT_TARGET", "TAKE_PROFIT", ["PROFIT_TARGET_HIT"]
        else:
            if bb >= float(wd.get("stop_buyback_multiple", 2.0)): reasons.append("BUYBACK_2X_STOP")
            if sd >= float(wd.get("short_delta_red", 0.50)): reasons.append("SHORT_DELTA_RED")
            if (spot_now <= ks) if opt == "PE" else (spot_now >= ks): reasons.append("SHORT_STRIKE_BREACHED")
            if wchg <= float(wd.get("wall_unwind_red_1h_pct", -0.14)): reasons.append("WALL_UNWIND_RED")
            if dte <= float(wd.get("time_exit_red_dte_cal", 5.0)): reasons.append("TIME_EXIT_RED_DTE5")
            if reasons: st_new, rec = "RED", "EXIT_FULL_SPREAD"
            else:
                if bb >= float(wd.get("orange_buyback_multiple", 1.65)): reasons.append("BUYBACK_ORANGE")
                if sd >= float(wd.get("short_delta_orange", 0.40)): reasons.append("SHORT_DELTA_ORANGE")
                if wchg <= float(wd.get("wall_unwind_orange_1h_pct", -0.08)): reasons.append("WALL_UNWIND_ORANGE")
                if dte <= float(wd.get("time_exit_orange_dte_cal", 7.0)): reasons.append("TIME_EXIT_ROLL_DTE7")
                if reasons: st_new, rec = "ORANGE", ("TIME_EXIT_ROLL" if "TIME_EXIT_ROLL_DTE7" in reasons else "HOLD_OR_ADJUST")
                elif bb >= float(wd.get("amber_buyback_multiple", 1.35)) or sd >= float(wd.get("short_delta_amber", 0.32)): st_new, reasons = "AMBER", ["WATCH_THRESHOLD"]
        out.append({"position_id": pid, "prev_state": pst, "new_state": st_new, "should_alert": st_new in ("ORANGE", "RED", "PROFIT_TARGET"), "quote_missing": False, "recommendation": rec, "trigger_reasons": reasons, "metrics": {"entry_credit": ec_f, "c_exit": round(cexit, 2), "buyback_mult": round(bb, 3), "short_delta": round(sd, 3), "dte_cal_days": round(dte, 2), "wall_1h_chg": round(wchg, 4), "unrealized_pnl_inr": round((ec_f - cexit) * lot * lots, 2)}})
    return out
