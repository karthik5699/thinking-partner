"""6-table SQLite WAL storage layer (zero stored indicators, NULL-safe prices)."""
from __future__ import annotations
import json, sqlite3
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from thinking_partner.config import now_ist

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS nifty_oc_hourly (
    trade_date TEXT NOT NULL, snapshot_ts_ist TEXT NOT NULL, expiry_date TEXT NOT NULL,
    expiry_label TEXT NOT NULL CHECK (expiry_label IN ('M1_MONTHLY','M2_MONTHLY')),
    strike REAL NOT NULL CHECK (strike > 0), opt_type TEXT NOT NULL CHECK (opt_type IN ('CE','PE')),
    lot_size INTEGER NOT NULL CHECK (lot_size > 0),
    spot_price REAL CHECK (spot_price IS NULL OR spot_price > 0), fut_price REAL CHECK (fut_price IS NULL OR fut_price > 0),
    india_vix REAL CHECK (india_vix IS NULL OR india_vix > 0), ltp REAL CHECK (ltp IS NULL OR ltp > 0),
    bid REAL CHECK (bid IS NULL OR bid > 0), ask REAL CHECK (ask IS NULL OR ask > 0),
    volume INTEGER NOT NULL DEFAULT 0 CHECK (volume >= 0), oi_qty INTEGER NOT NULL DEFAULT 0 CHECK (oi_qty >= 0),
    oi_contracts INTEGER NOT NULL DEFAULT 0 CHECK (oi_contracts >= 0),
    quote_status TEXT NOT NULL DEFAULT 'OK' CHECK (quote_status IN ('OK','MISSING_PRICE','QUOTE_FAILED')),
    PRIMARY KEY (trade_date, snapshot_ts_ist, expiry_date, strike, opt_type)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS nifty_candles_1h (
    instrument_key TEXT NOT NULL CHECK (instrument_key IN ('NIFTY_SPOT','NIFTY_FUT_NEAR')),
    candle_open_ts_ist TEXT NOT NULL, candle_close_ts_ist TEXT NOT NULL, trade_date TEXT NOT NULL,
    duration_min INTEGER NOT NULL CHECK (duration_min IN (60,15)), is_stub INTEGER NOT NULL DEFAULT 0 CHECK (is_stub IN (0,1)),
    open REAL CHECK (open IS NULL OR open > 0), high REAL CHECK (high IS NULL OR high > 0),
    low REAL CHECK (low IS NULL OR low > 0), close REAL CHECK (close IS NULL OR close > 0),
    volume INTEGER NOT NULL DEFAULT 0 CHECK (volume >= 0), oi_qty INTEGER CHECK (oi_qty IS NULL OR oi_qty >= 0),
    source TEXT NOT NULL DEFAULT '1m_agg' CHECK (source IN ('1m_agg','broker_60m','snapshot_fallback')),
    quality TEXT NOT NULL DEFAULT 'OK' CHECK (quality IN ('OK','DEGRADED','MISSING_PRICE')),
    PRIMARY KEY (instrument_key, candle_open_ts_ist)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_candles_1h_date ON nifty_candles_1h (trade_date, instrument_key);
CREATE TABLE IF NOT EXISTS equity_eod (
    entity_id TEXT NOT NULL, trade_date TEXT NOT NULL, symbol TEXT NOT NULL, sector TEXT NOT NULL DEFAULT 'UNKNOWN',
    series TEXT NOT NULL DEFAULT 'EQ' CHECK (series IN ('EQ','BE','BZ','IDX')),
    open REAL CHECK (open IS NULL OR open > 0), high REAL CHECK (high IS NULL OR high > 0),
    low REAL CHECK (low IS NULL OR low > 0), close REAL CHECK (close IS NULL OR close > 0),
    prev_close REAL CHECK (prev_close IS NULL OR prev_close > 0),
    volume INTEGER NOT NULL DEFAULT 0 CHECK (volume >= 0), turnover_inr REAL NOT NULL DEFAULT 0.0 CHECK (turnover_inr >= 0),
    adj_factor REAL NOT NULL DEFAULT 1.0 CHECK (adj_factor > 0 AND adj_factor <= 10.0),
    data_quarantine INTEGER NOT NULL DEFAULT 0 CHECK (data_quarantine IN (0,1)),
    PRIMARY KEY (entity_id, trade_date)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_equity_eod_date ON equity_eod (trade_date);
CREATE TABLE IF NOT EXISTS signals_log (
    signal_id TEXT PRIMARY KEY, created_at_ist TEXT NOT NULL, trade_date TEXT NOT NULL,
    track TEXT NOT NULL CHECK (track IN ('TRACK_A_NIFTY_1H','WATCHDOG','SYSTEM')),
    candle_close_ts_ist TEXT, symbol TEXT NOT NULL DEFAULT 'NIFTY', setup_type TEXT NOT NULL DEFAULT 'NO_SETUP',
    direction TEXT CHECK (direction IS NULL OR direction IN ('BULLISH','BEARISH','NEUTRAL')),
    stage1_passed INTEGER NOT NULL DEFAULT 0 CHECK (stage1_passed IN (0,1)),
    stage1_verdict TEXT NOT NULL CHECK (stage1_verdict IN ('PASS_TO_LLM','WATCH_LOG_ONLY','SILENT_LOW_SCORE','SILENT_VETO','SILENT_PILLAR_FAIL')),
    confluence_score REAL NOT NULL DEFAULT 0.0, hard_gate_fails_json TEXT NOT NULL DEFAULT '[]',
    score_breakdown_json TEXT NOT NULL DEFAULT '{}', proposed_structure_json TEXT, idempotency_key TEXT UNIQUE,
    delivery_status TEXT NOT NULL DEFAULT 'NONE' CHECK (delivery_status IN ('NONE','RESERVED','SENT','FAILED')),
    delivery_updated_at_ist TEXT, playbook_version TEXT NOT NULL DEFAULT '1.0'
);
CREATE INDEX IF NOT EXISTS idx_signals_date_track ON signals_log (trade_date, track, stage1_passed);
CREATE TABLE IF NOT EXISTS positions (
    position_id TEXT PRIMARY KEY, signal_id TEXT REFERENCES signals_log(signal_id),
    track TEXT NOT NULL DEFAULT 'TRACK_A_NIFTY_SPREAD' CHECK (track IN ('TRACK_A_NIFTY_SPREAD','TRACK_B_N500_EQUITY')),
    status TEXT NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN','CLOSED','ROLLED')),
    opened_at_ist TEXT NOT NULL, closed_at_ist TEXT, symbol TEXT NOT NULL DEFAULT 'NIFTY', strategy_type TEXT NOT NULL,
    expiry_date TEXT, short_strike REAL CHECK (short_strike IS NULL OR short_strike > 0),
    long_strike REAL CHECK (long_strike IS NULL OR long_strike > 0), opt_type TEXT CHECK (opt_type IS NULL OR opt_type IN ('CE','PE')),
    lots INTEGER CHECK (lots IS NULL OR lots > 0), lot_size INTEGER CHECK (lot_size IS NULL OR lot_size > 0),
    entry_credit REAL CHECK (entry_credit IS NULL OR entry_credit > 0), entry_price REAL CHECK (entry_price IS NULL OR entry_price > 0),
    qty INTEGER CHECK (qty IS NULL OR qty > 0), stop_loss_price REAL CHECK (stop_loss_price IS NULL OR stop_loss_price > 0),
    max_payoff_loss_inr REAL NOT NULL CHECK (max_payoff_loss_inr > 0 AND max_payoff_loss_inr <= 16000.0),
    entry_spot REAL CHECK (entry_spot IS NULL OR entry_spot > 0), entry_key_level REAL CHECK (entry_key_level IS NULL OR entry_key_level > 0),
    initial_short_delta REAL, initial_wall_strike REAL CHECK (initial_wall_strike IS NULL OR initial_wall_strike > 0),
    initial_wall_oi_qty INTEGER CHECK (initial_wall_oi_qty IS NULL OR initial_wall_oi_qty >= 0),
    exit_val REAL CHECK (exit_val IS NULL OR exit_val >= 0), realized_pnl_inr REAL, exit_reason TEXT,
    watchdog_state TEXT NOT NULL DEFAULT 'GREEN' CHECK (watchdog_state IN ('GREEN','AMBER','ORANGE','RED','PROFIT_TARGET')),
    last_watchdog_ts_ist TEXT, thesis_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_positions_status ON positions (status, track);
CREATE TABLE IF NOT EXISTS journal_notes (
    note_id INTEGER PRIMARY KEY, created_at_ist TEXT NOT NULL, trade_date TEXT NOT NULL,
    regime_tag TEXT NOT NULL DEFAULT 'ANY', strategy_tag TEXT NOT NULL DEFAULT 'ANY',
    summary_text TEXT NOT NULL, evidence_ids_json TEXT NOT NULL DEFAULT '[]',
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0,1))
);
CREATE INDEX IF NOT EXISTS idx_journal_active ON journal_notes (is_active, note_id DESC);
"""

def _jdump(val: Any, default: str) -> str:
    return val if isinstance(val, str) else json.dumps(val, default=str) if val is not None else default

def connect(db_path: Path | str, readonly: bool = False) -> sqlite3.Connection:
    path = Path(db_path)
    if readonly:
        conn = sqlite3.connect(f"file:{path.resolve()}?mode=ro", uri=True, timeout=5.0)
        conn.execute("PRAGMA query_only=ON")
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path), timeout=5.0)
        conn.executescript("PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA auto_vacuum=INCREMENTAL;")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn

def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA_SQL); conn.commit()

def upsert_oc_rows(conn: sqlite3.Connection, rows: list[dict[str, Any]]) -> int:
    if not rows: return 0
    vals = [(r["trade_date"], r["snapshot_ts_ist"], r["expiry_date"], r["expiry_label"], float(r["strike"]), r["opt_type"], int(r["lot_size"]), r.get("spot_price"), r.get("fut_price"), r.get("india_vix"), r.get("ltp"), r.get("bid"), r.get("ask"), int(r.get("volume") or 0), int(r.get("oi_qty") or 0), int(r.get("oi_contracts") or 0), r.get("quote_status", "OK")) for r in rows]
    conn.executemany("INSERT OR REPLACE INTO nifty_oc_hourly VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", vals)
    conn.commit(); return len(vals)

def upsert_candles_1h(conn: sqlite3.Connection, rows: list[dict[str, Any]]) -> int:
    if not rows: return 0
    vals = [(r["instrument_key"], r["candle_open_ts_ist"], r["candle_close_ts_ist"], r.get("trade_date") or str(r["candle_open_ts_ist"])[:10], int(r.get("duration_min", 15 if r.get("is_stub") else 60)), int(bool(r.get("is_stub", 0))), r.get("open"), r.get("high"), r.get("low"), r.get("close"), int(r.get("volume") or 0), r.get("oi_qty"), r.get("source", "1m_agg"), r.get("quality", "OK")) for r in rows]
    conn.executemany("INSERT OR REPLACE INTO nifty_candles_1h VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", vals)
    conn.commit(); return len(vals)

def load_oc_rows(conn: sqlite3.Connection, trade_date: str, expiry_label: str | None = None, snapshot_ts_ist: str | None = None) -> list[dict[str, Any]]:
    clauses, params = ["trade_date = ?"], [trade_date]
    if expiry_label: clauses.append("expiry_label = ?"); params.append(expiry_label)
    if snapshot_ts_ist: clauses.append("snapshot_ts_ist = ?"); params.append(snapshot_ts_ist)
    return [dict(r) for r in conn.execute(f"SELECT * FROM nifty_oc_hourly WHERE {' AND '.join(clauses)} ORDER BY snapshot_ts_ist, expiry_date, strike, opt_type", params).fetchall()]

def load_oc_timestamps_today(conn: sqlite3.Connection, trade_date: str) -> list[str]:
    return [r[0] for r in conn.execute("SELECT DISTINCT snapshot_ts_ist FROM nifty_oc_hourly WHERE trade_date=? ORDER BY snapshot_ts_ist ASC", (trade_date,)).fetchall()]

def load_candles_1h(conn: sqlite3.Connection, instrument_key: str, exclude_stub: bool = True, limit: int = 120) -> list[dict[str, Any]]:
    stub = "AND is_stub = 0 " if exclude_stub else ""
    return [dict(r) for r in reversed(conn.execute(f"SELECT * FROM nifty_candles_1h WHERE instrument_key=? {stub}ORDER BY candle_open_ts_ist DESC LIMIT ?", (instrument_key, limit)).fetchall())]

def load_vix_history(conn: sqlite3.Connection, limit: int = 252) -> list[float]:
    return [float(r[0]) for r in reversed(conn.execute("SELECT close FROM equity_eod WHERE entity_id='INDEX:INDIAVIX' AND close IS NOT NULL ORDER BY trade_date DESC LIMIT ?", (limit,)).fetchall())]

def load_nifty_daily_closes(conn: sqlite3.Connection, limit: int = 252) -> list[float]:
    return [float(r[0]) for r in reversed(conn.execute("SELECT close FROM equity_eod WHERE entity_id='INDEX:NIFTY50' AND close IS NOT NULL ORDER BY trade_date DESC LIMIT ?", (limit,)).fetchall())]

def log_signal(conn: sqlite3.Connection, sig: dict[str, Any]) -> str:
    ts, sid, prop = sig.get("created_at_ist") or now_ist().isoformat(timespec="seconds"), sig["signal_id"], sig.get("proposed_structure_json", sig.get("candidate"))
    sql = """INSERT INTO signals_log VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
    ON CONFLICT(signal_id) DO UPDATE SET created_at_ist=excluded.created_at_ist, setup_type=excluded.setup_type,
        direction=excluded.direction, stage1_passed=excluded.stage1_passed, stage1_verdict=excluded.stage1_verdict,
        confluence_score=excluded.confluence_score, hard_gate_fails_json=excluded.hard_gate_fails_json,
        score_breakdown_json=excluded.score_breakdown_json, proposed_structure_json=excluded.proposed_structure_json,
        idempotency_key=COALESCE(signals_log.idempotency_key, excluded.idempotency_key),
        delivery_status=CASE WHEN signals_log.delivery_status IN ('RESERVED','SENT','FAILED') THEN signals_log.delivery_status ELSE excluded.delivery_status END,
        delivery_updated_at_ist=COALESCE(signals_log.delivery_updated_at_ist, excluded.delivery_updated_at_ist)"""
    conn.execute(sql, (sid, ts, sig.get("trade_date", ts[:10]), sig.get("track", "TRACK_A_NIFTY_1H"), sig.get("candle_close_ts_ist"), sig.get("symbol", "NIFTY"), sig.get("setup_type", "NO_SETUP"), sig.get("direction"), int(bool(sig.get("stage1_passed", 0))), sig["stage1_verdict"], float(sig.get("confluence_score", 0.0)), _jdump(sig.get("hard_gate_fails_json", sig.get("veto_codes", [])), "[]"), _jdump(sig.get("score_breakdown_json", sig.get("score_breakdown", {})), "{}"), _jdump(prop, "null") if prop is not None else None, sig.get("idempotency_key"), sig.get("delivery_status", "NONE"), sig.get("delivery_updated_at_ist"), sig.get("playbook_version", "1.0")))
    conn.commit(); return sid

def reserve_dispatch(conn: sqlite3.Connection, idempotency_key: str, signal_id: str | None = None) -> tuple[bool, str]:
    ts = now_ist().isoformat(timespec="seconds")
    row = conn.execute("SELECT delivery_status FROM signals_log WHERE idempotency_key=?", (idempotency_key,)).fetchone()
    if row:
        if row["delivery_status"] in ("SENT", "RESERVED"): return False, f"ALREADY_{row['delivery_status']}"
        conn.execute("UPDATE signals_log SET delivery_status='RESERVED', delivery_updated_at_ist=? WHERE idempotency_key=?", (ts, idempotency_key))
        conn.commit(); return True, "RESERVED_RETRY"
    if signal_id and conn.execute("SELECT 1 FROM signals_log WHERE signal_id=?", (signal_id,)).fetchone():
        conn.execute("UPDATE signals_log SET idempotency_key=?, delivery_status='RESERVED', delivery_updated_at_ist=? WHERE signal_id=?", (idempotency_key, ts, signal_id))
        conn.commit()
    else:
        log_signal(conn, {"signal_id": signal_id or f"DSP_{idempotency_key}", "created_at_ist": ts, "trade_date": ts[:10], "track": "SYSTEM", "setup_type": "DISPATCH", "stage1_verdict": "WATCH_LOG_ONLY", "idempotency_key": idempotency_key, "delivery_status": "RESERVED", "delivery_updated_at_ist": ts})
    return True, "RESERVED"

def mark_dispatched(conn: sqlite3.Connection, idempotency_key: str, status: str) -> bool:
    cur = conn.execute("UPDATE signals_log SET delivery_status=?, delivery_updated_at_ist=? WHERE idempotency_key=?", (status, now_ist().isoformat(timespec="seconds"), idempotency_key))
    conn.commit(); return cur.rowcount > 0

def get_open_positions(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute("SELECT * FROM positions WHERE status='OPEN' ORDER BY opened_at_ist ASC").fetchall()]

def open_position(conn: sqlite3.Connection, pos: dict[str, Any]) -> str:
    pid, max_loss = pos["position_id"], pos.get("max_payoff_loss_inr")
    if max_loss is None and pos.get("entry_credit") is not None and pos.get("short_strike") and pos.get("long_strike"):
        max_loss = (abs(float(pos["short_strike"]) - float(pos["long_strike"])) - float(pos["entry_credit"])) * int(pos["lot_size"]) * int(pos["lots"])
    elif max_loss is None and pos.get("entry_price") is not None and pos.get("stop_loss_price") is not None:
        max_loss = (float(pos["entry_price"]) - float(pos["stop_loss_price"])) * int(pos["qty"])
    conn.execute("INSERT INTO positions (position_id,signal_id,track,status,opened_at_ist,symbol,strategy_type,expiry_date,short_strike,long_strike,opt_type,lots,lot_size,entry_credit,entry_price,qty,stop_loss_price,max_payoff_loss_inr,entry_spot,entry_key_level,initial_short_delta,initial_wall_strike,initial_wall_oi_qty,watchdog_state,thesis_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (pid, pos.get("signal_id"), pos.get("track", "TRACK_A_NIFTY_SPREAD"), pos.get("status", "OPEN"), pos.get("opened_at_ist") or now_ist().isoformat(timespec="seconds"), pos.get("symbol", "NIFTY"), pos["strategy_type"], pos.get("expiry_date"), pos.get("short_strike"), pos.get("long_strike"), pos.get("opt_type"), pos.get("lots"), pos.get("lot_size"), pos.get("entry_credit"), pos.get("entry_price"), pos.get("qty"), pos.get("stop_loss_price"), max_loss, pos.get("entry_spot"), pos.get("entry_key_level"), pos.get("initial_short_delta"), pos.get("initial_wall_strike"), pos.get("initial_wall_oi_qty"), pos.get("watchdog_state", "GREEN"), _jdump(pos.get("thesis_json", pos.get("thesis", {})), "{}")))
    conn.commit(); return pid

def update_position_watchdog(conn: sqlite3.Connection, position_id: str, state: str, alert_ts: str | None = None) -> None:
    if alert_ts is not None: conn.execute("UPDATE positions SET watchdog_state=?, last_watchdog_ts_ist=? WHERE position_id=?", (state, alert_ts, position_id))
    else: conn.execute("UPDATE positions SET watchdog_state=? WHERE position_id=?", (state, position_id))
    conn.commit()

def close_position(conn: sqlite3.Connection, position_id: str, exit_val: float, closed_at_ist: str, reason: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM positions WHERE position_id=?", (position_id,)).fetchone()
    if not row: raise KeyError(f"Position not found: {position_id}")
    pos = dict(row)
    pnl = ((float(pos["entry_credit"]) - float(exit_val)) * int(pos["lot_size"]) * int(pos["lots"])) if pos["track"] == "TRACK_A_NIFTY_SPREAD" else ((float(exit_val) - float(pos["entry_price"])) * int(pos["qty"]))
    conn.execute("UPDATE positions SET status='CLOSED', closed_at_ist=?, exit_val=?, realized_pnl_inr=?, exit_reason=? WHERE position_id=?", (closed_at_ist, float(exit_val), round(pnl, 2), reason, position_id))
    conn.commit(); return dict(conn.execute("SELECT * FROM positions WHERE position_id=?", (position_id,)).fetchone())

def get_active_notes(conn: sqlite3.Connection, limit: int = 3) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute("SELECT * FROM journal_notes WHERE is_active=1 ORDER BY note_id DESC LIMIT ?", (limit,)).fetchall()]

def add_note(conn: sqlite3.Connection, summary_text: str, regime_tag: str = "ANY", strategy_tag: str = "ANY", evidence_ids: list[str] | None = None) -> int:
    ts = now_ist().isoformat(timespec="seconds")
    cur = conn.execute("INSERT INTO journal_notes (created_at_ist,trade_date,regime_tag,strategy_tag,summary_text,evidence_ids_json,is_active) VALUES (?,?,?,?,?,?,1)", (ts, ts[:10], regime_tag, strategy_tag, summary_text, _jdump(evidence_ids or [], "[]")))
    conn.commit(); return int(cur.lastrowid)

def prune_old_data(conn: sqlite3.Connection, as_of_date: date | str, keep_days: int = 365, max_notes: int = 40) -> dict[str, Any]:
    ref = date.fromisoformat(as_of_date) if isinstance(as_of_date, str) else as_of_date
    cutoff = (ref - timedelta(days=keep_days)).isoformat()
    counts: dict[str, Any] = {"cutoff_date": cutoff}
    for tbl in ("nifty_oc_hourly", "nifty_candles_1h", "equity_eod"):
        counts[tbl] = conn.execute(f"DELETE FROM {tbl} WHERE trade_date < ?", (cutoff,)).rowcount
    counts["signals_log"] = conn.execute("DELETE FROM signals_log WHERE trade_date < ? AND signal_id NOT IN (SELECT signal_id FROM positions WHERE signal_id IS NOT NULL)", (cutoff,)).rowcount
    counts["notes_deactivated"] = conn.execute("UPDATE journal_notes SET is_active=0 WHERE is_active=1 AND note_id NOT IN (SELECT note_id FROM journal_notes WHERE is_active=1 ORDER BY note_id DESC LIMIT ?)", (max_notes,)).rowcount
    conn.commit(); conn.executescript("PRAGMA incremental_vacuum; PRAGMA wal_checkpoint(TRUNCATE);")
    return counts
