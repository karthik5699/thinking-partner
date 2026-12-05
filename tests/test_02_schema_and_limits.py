"""Test 02: Exact 6-table SQLite WAL schema, NULL-vs-0 checks, <=16k cap, monthly-only, and prune."""
from __future__ import annotations

import sqlite3
from datetime import date
from pathlib import Path

import pytest

from thinking_partner import db

EXPECTED_TABLES = ["equity_eod", "journal_notes", "nifty_candles_1h", "nifty_oc_hourly", "positions", "signals_log"]
FORBIDDEN_IND = ("ema", "sma", "rsi", "atr", "vwap", "iv_", "delta", "gamma", "theta", "vega", "gex", "pcr", "max_pain", "score")


def _new_db(tmp_path: Path) -> tuple[Path, sqlite3.Connection]:
    p = tmp_path / "trading.db"
    conn = db.connect(p)
    db.init_db(conn)
    return p, conn


def test_exact_six_tables_zero_indicators_and_readonly_mode(tmp_path: Path) -> None:
    p, conn = _new_db(tmp_path)
    assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    db.add_note(conn, "Sample lesson")
    tables = sorted(r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall())
    assert tables == EXPECTED_TABLES
    assert "sqlite_sequence" not in tables
    assert conn.execute("SELECT name FROM sqlite_master WHERE sql LIKE '%VIRTUAL TABLE%'").fetchall() == []
    for tbl in ("nifty_oc_hourly", "nifty_candles_1h", "equity_eod"):
        cols = [r[1] for r in conn.execute(f"PRAGMA table_info({tbl})").fetchall()]
        assert not [c for c in cols if any(tok in c.lower() for tok in FORBIDDEN_IND)]
    conn.close()

    ro = db.connect(p, readonly=True)
    with pytest.raises(sqlite3.OperationalError):
        ro.execute("DELETE FROM journal_notes")
    ro.close()


def test_null_prices_allowed_zero_prices_and_weeklies_rejected(tmp_path: Path) -> None:
    _, conn = _new_db(tmp_path)
    assert db.upsert_oc_rows(conn, [
        {"trade_date": "2026-04-08", "snapshot_ts_ist": "2026-04-08T11:15:15+05:30", "expiry_date": "2026-04-28", "expiry_label": "M1_MONTHLY", "strike": 23800, "opt_type": "PE", "lot_size": 65, "spot_price": 24482.5, "fut_price": 24570.6, "india_vix": 14.8, "ltp": None, "bid": None, "ask": None, "quote_status": "MISSING_PRICE"},
        {"trade_date": "2026-04-08", "snapshot_ts_ist": "2026-04-08T11:15:15+05:30", "expiry_date": "2026-05-26", "expiry_label": "M2_MONTHLY", "strike": 23800, "opt_type": "PE", "lot_size": 65, "spot_price": None, "fut_price": None, "india_vix": None, "ltp": None, "bid": None, "ask": None, "quote_status": "QUOTE_FAILED"},
    ]) == 2
    assert db.upsert_candles_1h(conn, [{"instrument_key": "NIFTY_SPOT", "candle_open_ts_ist": "2026-04-08T10:15:00+05:30", "candle_close_ts_ist": "2026-04-08T11:15:00+05:30", "open": None, "high": None, "low": None, "close": None, "quality": "MISSING_PRICE"}]) == 1

    bad_oc = [
        {"ltp": 0.0}, {"bid": 0.0}, {"ask": 0.0}, {"spot_price": 0.0}, {"fut_price": 0.0}, {"india_vix": 0.0},
        {"expiry_label": "E1_WEEKLY"}, {"expiry_label": "E1_WEEKLY_AUX"},
    ]
    base = {"trade_date": "2026-04-08", "snapshot_ts_ist": "2026-04-08T11:15:15+05:30", "expiry_date": "2026-04-28", "expiry_label": "M1_MONTHLY", "strike": 23600, "opt_type": "PE", "lot_size": 65, "spot_price": 24482.5, "fut_price": 24570.6, "india_vix": 14.8, "ltp": 88.4, "bid": 87.4, "ask": 89.4}
    for patch in bad_oc:
        with pytest.raises(sqlite3.IntegrityError):
            db.upsert_oc_rows(conn, [{**base, **patch}])
    with pytest.raises(sqlite3.IntegrityError):
        db.upsert_candles_1h(conn, [{"instrument_key": "NIFTY_SPOT", "candle_open_ts_ist": "2026-04-08T11:15:00+05:30", "candle_close_ts_ist": "2026-04-08T12:15:00+05:30", "open": 24400.0, "high": 24500.0, "low": 24390.0, "close": 0.0}])
    conn.close()


def test_positions_max_risk_cap_and_prune_365_days(tmp_path: Path) -> None:
    _, conn = _new_db(tmp_path)
    db.log_signal(conn, {"signal_id": "SIG_OLD_LINKED", "created_at_ist": "2024-01-10T11:15:00+05:30", "trade_date": "2024-01-10", "stage1_verdict": "PASS_TO_LLM"})
    db.log_signal(conn, {"signal_id": "SIG_OLD_ORPHAN", "created_at_ist": "2024-01-10T12:15:00+05:30", "trade_date": "2024-01-10", "stage1_verdict": "SILENT_LOW_SCORE"})
    db.open_position(conn, {"position_id": "P_OK", "signal_id": "SIG_OLD_LINKED", "strategy_type": "BULL_PUT_SPREAD", "expiry_date": "2026-04-28", "short_strike": 23800, "long_strike": 23600, "opt_type": "PE", "lots": 1, "lot_size": 65, "entry_credit": 27.70})
    for bad_loss in (16000.01, 20000.0, 0.0, -5.0):
        with pytest.raises(sqlite3.IntegrityError):
            db.open_position(conn, {"position_id": f"P_BAD_{bad_loss}", "strategy_type": "BULL_PUT_SPREAD", "entry_credit": 27.70, "max_payoff_loss_inr": bad_loss})
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO positions (position_id,opened_at_ist,strategy_type,max_payoff_loss_inr) VALUES ('P_NULL','2026-04-08T11:15:00+05:30','BULL_PUT_SPREAD',NULL)")
    with pytest.raises(sqlite3.IntegrityError):
        db.open_position(conn, {"position_id": "P_ZERO_EC", "strategy_type": "BULL_PUT_SPREAD", "entry_credit": 0.0, "max_payoff_loss_inr": 10000.0})

    db.upsert_oc_rows(conn, [
        {"trade_date": "2024-01-10", "snapshot_ts_ist": "2024-01-10T11:15:00+05:30", "expiry_date": "2024-01-25", "expiry_label": "M1_MONTHLY", "strike": 22000, "opt_type": "PE", "lot_size": 65, "ltp": 50.0, "bid": 49.0, "ask": 51.0},
        {"trade_date": "2026-04-08", "snapshot_ts_ist": "2026-04-08T11:15:00+05:30", "expiry_date": "2026-04-28", "expiry_label": "M1_MONTHLY", "strike": 23800, "opt_type": "PE", "lot_size": 65, "ltp": 118.0, "bid": 117.0, "ask": 119.0},
    ])
    for i in range(45):
        db.add_note(conn, f"Note {i}")
    res = db.prune_old_data(conn, date(2026, 4, 10), keep_days=365, max_notes=40)
    assert res["nifty_oc_hourly"] == 1 and res["signals_log"] == 1 and res["notes_deactivated"] == 5
    assert len(db.load_oc_rows(conn, "2026-04-08")) == 1
    assert conn.execute("SELECT COUNT(*) FROM signals_log WHERE signal_id='SIG_OLD_LINKED'").fetchone()[0] == 1
    assert len(db.get_active_notes(conn, limit=100)) == 40
    conn.close()


def test_signal_log_preserves_sent_dispatch_and_fk(tmp_path: Path) -> None:
    _, conn = _new_db(tmp_path)
    sig = {"signal_id": "SIG_20260408_1115", "trade_date": "2026-04-08", "stage1_passed": 1, "stage1_verdict": "PASS_TO_LLM", "confluence_score": 84.0}
    db.log_signal(conn, sig)
    assert db.reserve_dispatch(conn, "scan-1h:2026-04-08:11:15:M1_MONTHLY:23800:23600", signal_id=sig["signal_id"]) == (True, "RESERVED")
    assert db.mark_dispatched(conn, "scan-1h:2026-04-08:11:15:M1_MONTHLY:23800:23600", "SENT") is True
    db.open_position(conn, {"position_id": "P_FK", "signal_id": sig["signal_id"], "strategy_type": "BULL_PUT_SPREAD", "short_strike": 23800, "long_strike": 23600, "lots": 1, "lot_size": 65, "entry_credit": 27.70})
    db.log_signal(conn, sig)  # re-run must not wipe SENT or violate FK
    assert db.reserve_dispatch(conn, "scan-1h:2026-04-08:11:15:M1_MONTHLY:23800:23600", signal_id=sig["signal_id"]) == (False, "ALREADY_SENT")
    conn.close()
