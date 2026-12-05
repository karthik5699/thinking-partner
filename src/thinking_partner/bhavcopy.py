"""One-file/day NSE UDiFF CM Bhavcopy EOD ingester with self-idempotent split guard."""

from __future__ import annotations

import csv
import io
import sqlite3
import urllib.request
import zipfile
from datetime import date
from pathlib import Path
from typing import Any

from thinking_partner.config import prev_trading_day, resolve_path

_HEADERS = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/126.0 Safari/537.36", "Referer": "https://www.nseindia.com/"}
_BHAV_URL = "https://nsearchives.nseindia.com/content/cm/BhavCopy_NSE_CM_0_0_0_{ymd}_F_0000.csv.zip"
_IDX_URL = "https://nsearchives.nseindia.com/content/indices/ind_close_all_{dmy}.csv"
_IDX_MAP = {"nifty 50": ("INDEX:NIFTY50", "NIFTY50"), "india vix": ("INDEX:INDIAVIX", "INDIAVIX")}


def _pos_price(val: Any) -> float | None:
    s = "" if val is None else str(val).strip()
    if s in ("", "-", "NA"):
        return None
    try:
        f = float(s)
    except ValueError:
        return None
    return f if f > 0.0 and f == f else None


def _load_nifty500_map(list_path: Path) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    with list_path.open("r", encoding="utf-8") as fh:
        for raw in csv.DictReader(fh):
            r = {k.strip().lower(): (v.strip() if v else "") for k, v in raw.items() if k}
            isin = r.get("isin") or r.get("isin code") or ""
            if isin:
                out[isin] = {"symbol": r.get("symbol", ""), "sector": r.get("sector") or r.get("industry") or "UNKNOWN", "series": r.get("series") or "EQ"}
    return out


def _fetch_bytes(url: str, timeout: float = 15.0) -> bytes:
    with urllib.request.urlopen(urllib.request.Request(url, headers=_HEADERS), timeout=timeout) as resp:
        return resp.read()


def _parse_index_csv(raw_text: str, td_str: str) -> list[dict[str, Any]]:
    rows = []
    for raw in csv.DictReader(io.StringIO(raw_text)):
        r = {k.strip().lower(): (v.strip() if v else "") for k, v in raw.items() if k}
        name = (r.get("index name") or r.get("index_name") or "").lower()
        if name not in _IDX_MAP:
            continue
        eid, sym = _IDX_MAP[name]
        cl = _pos_price(r.get("closing index value") or r.get("close"))
        rows.append({
            "entity_id": eid, "trade_date": td_str, "symbol": sym, "sector": "INDEX", "series": "IDX",
            "open": _pos_price(r.get("open index value") or r.get("open")) or cl,
            "high": _pos_price(r.get("high index value") or r.get("high")) or cl,
            "low": _pos_price(r.get("low index value") or r.get("low")) or cl,
            "close": cl, "prev_close": cl, "volume": 0, "turnover_inr": 0.0, "adj_factor": 1.0, "data_quarantine": 0,
        })
    return rows


def ingest_udiff_bhavcopy(
    conn: sqlite3.Connection, cfg: dict[str, Any], trade_date: date,
    sample_dir: Path | str | None = None, dry_run: bool = False,
) -> dict[str, Any]:
    td_str, ymd, dmy = trade_date.isoformat(), trade_date.strftime("%Y%m%d"), trade_date.strftime("%d%m%Y")
    n500 = _load_nifty500_map(resolve_path(cfg, cfg.get("paths", {}).get("nifty500_list_path", "config/nifty500_list.csv")))
    sdir = Path(sample_dir) if sample_dir else None
    zip_bytes = (sdir / f"BhavCopy_NSE_CM_0_0_0_{ymd}_F_0000.csv.zip").read_bytes() if sdir else _fetch_bytes(_BHAV_URL.format(ymd=ymd))
    expected_prev = prev_trading_day(trade_date, cfg).isoformat()
    warnings, splits, quarantined, rows = [], [], [], []
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        with zf.open(zf.namelist()[0]) as csv_fh:
            for raw in csv.DictReader(io.TextIOWrapper(csv_fh, encoding="utf-8")):
                r = {k.strip(): (v.strip() if v else "") for k, v in raw.items() if k}
                isin, series = r.get("ISIN", ""), r.get("SctySrs", "")
                if isin not in n500 or series not in ("EQ", "BE", "BZ"):
                    continue
                prev_c, quarantine = _pos_price(r.get("PrvsClsgPric")), 0
                prior = conn.execute("SELECT trade_date, close, adj_factor FROM equity_eod WHERE entity_id=? AND trade_date<? ORDER BY trade_date DESC LIMIT 1", (isin, td_str)).fetchone()
                if prior and prev_c is not None:
                    if prior["trade_date"] != expected_prev:
                        quarantine = 1
                        quarantined.append({"entity_id": isin, "symbol": r.get("TckrSymb", n500[isin]["symbol"]), "prior_date": prior["trade_date"], "expected_prev": expected_prev})
                    elif prior["close"] is not None:
                        eff_prev = float(prior["close"]) * float(prior["adj_factor"])
                        if abs(prev_c / eff_prev - 1.0) > 0.02:
                            step = prev_c / eff_prev
                            splits.append({"entity_id": isin, "symbol": r.get("TckrSymb", n500[isin]["symbol"]), "step_factor": round(step, 6)})
                            if not dry_run:
                                conn.execute("UPDATE equity_eod SET adj_factor = adj_factor * ? WHERE entity_id=? AND trade_date<?", (step, isin, td_str))
                rows.append({
                    "entity_id": isin, "trade_date": td_str, "symbol": r.get("TckrSymb") or n500[isin]["symbol"],
                    "sector": n500[isin]["sector"], "series": series, "open": _pos_price(r.get("OpnPric")),
                    "high": _pos_price(r.get("HghPric")), "low": _pos_price(r.get("LwPric")), "close": _pos_price(r.get("ClsPric")),
                    "prev_close": prev_c, "volume": int(float(r.get("TtlTradgVol") or 0)),
                    "turnover_inr": float(r.get("TtlTrfVal") or 0.0), "adj_factor": 1.0, "data_quarantine": quarantine,
                })
    idx_rows: list[dict[str, Any]] = []
    try:
        idx_path = sdir / f"ind_close_{ymd}.csv" if sdir else None
        idx_text = idx_path.read_text(encoding="utf-8") if (idx_path and idx_path.exists()) else ("" if sdir else _fetch_bytes(_IDX_URL.format(dmy=dmy)).decode("utf-8", errors="replace"))
        if idx_text:
            idx_rows = _parse_index_csv(idx_text, td_str)
    except Exception as exc:
        warnings.append(f"INDEX_CLOSE_FETCH_FAILED: {exc}")
    all_rows = rows + idx_rows
    if not dry_run and all_rows:
        conn.executemany(
            "INSERT OR REPLACE INTO equity_eod VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [(x["entity_id"], x["trade_date"], x["symbol"], x["sector"], x["series"], x["open"], x["high"], x["low"], x["close"], x["prev_close"], x["volume"], x["turnover_inr"], x["adj_factor"], x["data_quarantine"]) for x in all_rows],
        )
        conn.commit()
    return {"trade_date": td_str, "dry_run": dry_run, "equities_parsed": len(rows), "indices_parsed": len(idx_rows), "rows_written": 0 if dry_run else len(all_rows), "splits_detected": splits, "quarantined": quarantined, "warnings": warnings}
