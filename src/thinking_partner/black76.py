"""Pure-stdlib Black-76 pricing, Greeks, IV solver, and on-the-fly OC enrichment."""
from __future__ import annotations
import math, statistics
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
_SQRT2, _INV_SQRT2PI = math.sqrt(2.0), 1.0 / math.sqrt(2.0 * math.pi)

def norm_cdf(x: float) -> float: return 0.5 * (1.0 + math.erf(x / _SQRT2))
def norm_pdf(x: float) -> float: return _INV_SQRT2PI * math.exp(-0.5 * x * x)

def b76_price(F: float, K: float, T: float, r: float, sigma: float, opt_type: str) -> float:
    is_call, df = opt_type.upper().startswith("C"), math.exp(-r * max(T, 0.0))
    if F <= 0.0 or K <= 0.0 or T <= 0.0 or sigma <= 0.0:
        return df * max(0.0, (F - K) if is_call else (K - F))
    rt = math.sqrt(T)
    d1 = (math.log(F / K) + 0.5 * sigma * sigma * T) / (sigma * rt)
    d2 = d1 - sigma * rt
    return df * (F * norm_cdf(d1) - K * norm_cdf(d2)) if is_call else df * (K * norm_cdf(-d2) - F * norm_cdf(-d1))

def b76_greeks(F: float, K: float, T: float, r: float, sigma: float, opt_type: str) -> dict[str, float]:
    is_call, price = opt_type.upper().startswith("C"), b76_price(F, K, T, r, sigma, opt_type)
    if F <= 0.0 or K <= 0.0 or T <= 0.0 or sigma <= 0.0:
        return {"price": price, "delta": 0.0, "gamma": 0.0, "vega": 0.0, "theta": 0.0}
    df, rt = math.exp(-r * T), math.sqrt(T)
    d1 = (math.log(F / K) + 0.5 * sigma * sigma * T) / (sigma * rt)
    pdf = norm_pdf(d1)
    delta = df * norm_cdf(d1) if is_call else -df * norm_cdf(-d1)
    gamma = df * pdf / (F * sigma * rt)
    vega = df * F * pdf * rt * 0.01  # INR/unit per +1% IV
    theta = (-df * F * pdf * sigma / (2.0 * rt) + r * price) / 365.0  # per cal day incl. +rV
    return {"price": price, "delta": delta, "gamma": gamma, "vega": vega, "theta": theta}

def solve_iv(price: float | None, F: float, K: float, T: float, r: float, opt_type: str) -> float | None:
    if price is None or price <= 0.0 or F <= 0.0 or K <= 0.0 or T <= 0.0:
        return None
    is_call, df = opt_type.upper().startswith("C"), math.exp(-r * T)
    if price <= df * max(0.0, (F - K) if is_call else (K - F)) + 1e-8:
        return None
    lo, hi = 0.01, 5.00
    if price < b76_price(F, K, T, r, lo, opt_type) or price > b76_price(F, K, T, r, hi, opt_type):
        return None
    lm, rt = abs(math.log(F / K)), math.sqrt(T)
    sigma = max(0.05, min(2.0, math.sqrt(2.0 * lm / T) if lm > 1e-6 else 0.20))
    for _ in range(50):
        val = b76_price(F, K, T, r, sigma, opt_type) - price
        if abs(val) < 1e-6: return sigma
        lo, hi = (sigma, hi) if val < 0.0 else (lo, sigma)
        d1 = (math.log(F / K) + 0.5 * sigma * sigma * T) / (sigma * rt)
        vr = df * F * norm_pdf(d1) * rt
        nxt = sigma - val / vr if vr > 1e-9 else 0.5 * (lo + hi)
        sigma = nxt if (lo < nxt < hi) else 0.5 * (lo + hi)
        if hi - lo < 1e-6: return sigma
    return sigma

def valid_mark(row: dict[str, Any]) -> float | None:
    if row.get("quote_status", "OK") != "OK": return None
    bid, ask, ltp = row.get("bid"), row.get("ask"), row.get("ltp")
    if bid is not None and ask is not None and bid > 0.0 and ask > 0.0:
        return 0.5 * (float(bid) + float(ask))
    return float(ltp) if (ltp is not None and ltp > 0.0) else None

def synthetic_forward(rows: list[dict[str, Any]], fut_price: float | None, T_cal: float, r: float) -> tuple[float | None, str]:
    if fut_price is not None and fut_price > 0.0:
        return float(fut_price), "futures_exact"
    by_k: dict[float, dict[str, float]] = {}
    for row in rows:
        m = valid_mark(row)
        if m is not None: by_k.setdefault(float(row["strike"]), {})[row["opt_type"].upper()] = m
    pairs = sorted((abs(v["CE"] - v["PE"]), k, v["CE"], v["PE"]) for k, v in by_k.items() if "CE" in v and "PE" in v)
    if not pairs: return None, "missing"
    g = math.exp(r * max(T_cal, 0.0))
    return statistics.median([k + g * (c - p) for _, k, c, p in pairs[:3]]), "synthetic_pcp"

def interp_iv_at_delta(pts: list[tuple[float, float]], target: float) -> float | None:
    if not pts: return None
    pts = sorted(pts)
    for (d0, iv0), (d1, iv1) in zip(pts, pts[1:]):
        if d0 <= target <= d1 and d1 > d0: return iv0 + (iv1 - iv0) * (target - d0) / (d1 - d0)
    near_d, near_iv = min(pts, key=lambda x: abs(x[0] - target))
    return near_iv if abs(near_d - target) <= 0.08 else None

def enrich_oc_chain(
    raw_rows: list[dict[str, Any]], spot: float, fut_price: float | None,
    expiry_date: str, as_of_dt: datetime, r: float = 0.065,
) -> dict[str, Any]:
    exp_dt = datetime.fromisoformat(f"{expiry_date}T15:30:00+05:30").astimezone(IST)
    dte_cal = max((exp_dt - as_of_dt.astimezone(IST)).total_seconds() / 86400.0, 1.0 / 1440.0)
    T = dte_cal / 365.0
    fwd, fwd_src = synthetic_forward(raw_rows, fut_price, T, r)
    if fwd is None: fwd, fwd_src = spot * math.exp(r * T), "spot_carry"
    enriched, by_k, pe_di, ce_di = [], {}, [], []
    for raw in raw_rows:
        row, k, opt, oi = dict(raw), float(raw["strike"]), raw["opt_type"].upper(), int(raw.get("oi_qty") or 0)
        mark = valid_mark(row)
        iv = solve_iv(mark, fwd, k, T, r, opt) if mark is not None else None
        g = b76_greeks(fwd, k, T, r, iv, opt) if iv is not None else {"delta": None, "gamma": None, "vega": None, "theta": None}
        gex = ((1.0 if opt == "CE" else -1.0) * oi * g["gamma"] * spot * spot * 1e-9) if g["gamma"] is not None else None
        row.update(mark_price=mark, iv=iv, delta=g["delta"], gamma=g["gamma"], vega=g["vega"], theta=g["theta"], gex_cr=gex)
        enriched.append(row); by_k.setdefault(k, {})[opt] = row
        if iv is not None and g["delta"] is not None: (ce_di if opt == "CE" else pe_di).append((g["delta"], iv))
    atm_k = min(by_k, key=lambda k: (0 if len(by_k[k]) == 2 else 1, abs(k - fwd))) if by_k else round(fwd / 100.0) * 100.0
    ca, pa = by_k.get(atm_k, {}).get("CE"), by_k.get(atm_k, {}).get("PE")
    strad = (ca["mark_price"] + pa["mark_price"]) if (ca and pa and ca["mark_price"] and pa["mark_price"]) else None
    atm_ivs = [x["iv"] for x in (ca, pa) if x and x.get("iv") is not None]
    atm_iv = statistics.mean(atm_ivs) if atm_ivs else None
    em = 0.85 * strad if strad is not None else (0.85 * math.sqrt(2.0 / math.pi) * fwd * atm_iv * math.sqrt(T) if atm_iv else None)
    iv25p, iv25c = interp_iv_at_delta(pe_di, -0.25), interp_iv_at_delta(ce_di, 0.25)
    pe_c = sum(int(x["oi_qty"] or 0) for x in enriched if x["opt_type"] == "PE" and abs(float(x["strike"]) - atm_k) <= 600.0)
    ce_c = sum(int(x["oi_qty"] or 0) for x in enriched if x["opt_type"] == "CE" and abs(float(x["strike"]) - atm_k) <= 600.0)
    gex_at = lambda s_: sum(((1.0 if x["opt_type"] == "CE" else -1.0) * int(x["oi_qty"] or 0) * b76_greeks(s_ * fwd / spot if spot > 0 else s_, float(x["strike"]), T, r, x["iv"], x["opt_type"])["gamma"] * s_ * s_ * 1e-9) for x in enriched if x["iv"] is not None)
    zg, lo_s, hi_s = None, max(100.0, spot - 1200.0), spot + 1200.0
    glo, ghi = gex_at(lo_s), gex_at(hi_s)
    if glo * ghi < 0.0:
        for _ in range(25):
            ms = 0.5 * (lo_s + hi_s)
            lo_s, hi_s, glo = (lo_s, ms, glo) if glo * gex_at(ms) <= 0.0 else (ms, hi_s, gex_at(ms))
        zg = round(0.5 * (lo_s + hi_s), 1)
    def _wall(opt: str) -> dict[str, Any] | None:
        z = [x for x in enriched if x["opt_type"] == opt and float(x["strike"]) % 100.0 == 0.0 and x["delta"] is not None and 0.10 <= abs(x["delta"]) <= 0.45 and ((float(x["strike"]) <= atm_k) if opt == "PE" else (float(x["strike"]) >= atm_k))]
        if not z: return None
        top = max(z, key=lambda x: int(x["oi_qty"] or 0))
        return {"strike": float(top["strike"]), "oi_qty": int(top["oi_qty"] or 0), "delta": top["delta"], "iv": top["iv"], "concentration_ratio": round(int(top["oi_qty"] or 0) / max(statistics.median([int(x["oi_qty"] or 0) for x in z]), 1.0), 2)}
    return {
        "expiry_date": expiry_date, "dte_cal_days": round(dte_cal, 2), "forward_price": round(fwd, 2), "forward_source": fwd_src,
        "atm_strike": atm_k, "atm_iv": atm_iv, "atm_straddle": strad, "em_use": round(em, 1) if em is not None else None,
        "skew_25d": (iv25p - iv25c) if (iv25p is not None and iv25c is not None) else None, "pcr_core": round(pe_c / ce_c, 3) if ce_c > 0 else None,
        "net_gex_cr": round(sum(x["gex_cr"] for x in enriched if x["gex_cr"] is not None), 2), "zero_gamma_level": zg,
        "put_wall": _wall("PE"), "call_wall": _wall("CE"), "rows": enriched, "by_strike": by_k, "pe_delta_iv": pe_di, "ce_delta_iv": ce_di,
    }
