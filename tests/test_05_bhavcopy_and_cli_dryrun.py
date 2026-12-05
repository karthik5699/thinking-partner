"""Test 05: 1-file Bhavcopy split idempotency/quarantine, offline CLI dry-run, holidays, and SENT lock."""
from __future__ import annotations

import io, json, shutil
from contextlib import redirect_stdout
from datetime import date
from pathlib import Path
import yaml
from thinking_partner import bhavcopy, cli, config, db

REPO = Path(__file__).resolve().parents[1]
FIXTURES = REPO / "tests" / "fixtures"


def _setup_env(tmp_path: Path) -> tuple[Path, Path, Path, dict]:
    fx = tmp_path / "fixtures"
    shutil.copytree(FIXTURES, fx)
    cfg = yaml.safe_load((REPO / "config" / "config.yaml").read_text(encoding="utf-8"))
    db_p = tmp_path / "sub" / "trading.db"
    cfg["paths"].update(db_path=str(db_p), locks_dir=str(tmp_path / "locks"), state_path=str(tmp_path / "state.json"), nifty500_list_path=str(REPO / "config" / "nifty500_list.csv"))
    cfg["broker"]["session_file"] = str(fx / "session.json")
    cfg_p = tmp_path / "config.yaml"
    cfg_p.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    return cfg_p, fx, db_p, config.load_config(cfg_p)


def _run(cfg_p: Path, fx: Path, argv: list[str], parse_json: bool = True) -> tuple[int, dict | str]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cli.main(["--config", str(cfg_p), "--sample-dir", str(fx)] + argv)
    return rc, (json.loads(buf.getvalue()) if parse_json else buf.getvalue())


def test_bhavcopy_split_idempotent_and_missing_day_quarantine(tmp_path: Path) -> None:
    _, fx, db_p, cfg = _setup_env(tmp_path)
    conn = db.connect(db_p); db.init_db(conn)
    r1 = bhavcopy.ingest_udiff_bhavcopy(conn, cfg, date(2026, 4, 7), sample_dir=fx)
    r2 = bhavcopy.ingest_udiff_bhavcopy(conn, cfg, date(2026, 4, 8), sample_dir=fx)
    r2_again = bhavcopy.ingest_udiff_bhavcopy(conn, cfg, date(2026, 4, 8), sample_dir=fx)
    assert r1["equities_parsed"] == 20 and r1["indices_parsed"] == 2 and r1["splits_detected"] == []
    assert any(s["symbol"] == "TRENT" and abs(s["step_factor"] - 0.2) < 1e-6 for s in r2["splits_detected"])
    assert r2_again["splits_detected"] == []
    assert abs(conn.execute("SELECT adj_factor FROM equity_eod WHERE symbol='TRENT' AND trade_date='2026-04-07'").fetchone()[0] - 0.20) < 1e-9

    conn.execute("DELETE FROM equity_eod WHERE trade_date IN ('2026-04-07','2026-04-08')")
    conn.execute("INSERT INTO equity_eod VALUES ('INE002A01018','2026-04-02','RELIANCE','Energy','EQ',1300,1320,1290,1300,1295,1000,1300000,1.0,0)")
    conn.commit()
    r_gap = bhavcopy.ingest_udiff_bhavcopy(conn, cfg, date(2026, 4, 8), sample_dir=fx)
    assert any(q["entity_id"] == "INE002A01018" for q in r_gap["quarantined"])
    assert conn.execute("SELECT data_quarantine FROM equity_eod WHERE entity_id='INE002A01018' AND trade_date='2026-04-08'").fetchone()[0] == 1
    conn.close()


def test_cli_dry_run_all_subcommands_text_mode_and_holiday_gates(tmp_path: Path) -> None:
    cfg_p, fx, db_p, _ = _setup_env(tmp_path)
    dry_cmds = [
        ["--dry-run", "--as-of", "2026-04-08T07:25:00+05:30", "auth-login", "--totp", "123456"],
        ["--dry-run", "--as-of", "2026-04-08T09:01:00+05:30", "auth-verify", "--attempt", "primary"],
        ["--dry-run", "--as-of", "2026-04-08T08:45:00+05:30", "premarket"],
        ["--dry-run", "--as-of", "2026-04-08T09:20:00+05:30", "collect-oc", "--slot", "09:20"],
        ["--dry-run", "--as-of", "2026-04-08T11:15:15+05:30", "scan-1h", "--slot", "11:15"],
        ["--dry-run", "--as-of", "2026-04-08T16:45:00+05:30", "ingest-eod", "--date", "2026-04-08"],
        ["--dry-run", "--as-of", "2026-04-08T11:20:00+05:30", "log-trade", "open", "--expiry", "2026-04-28", "--short-strike", "23800", "--long-strike", "23600", "--opt-type", "PE", "--entry-credit", "27.7"],
        ["--dry-run", "--as-of", "2026-04-08T11:20:00+05:30", "log-trade", "close", "--position-id", "P1", "--exit-val", "12.0"],
        ["--dry-run", "--as-of", "2026-04-08T11:20:00+05:30", "log-trade", "note", "--summary", "dry note"],
        ["--dry-run", "--as-of", "2026-04-08T11:20:00+05:30", "mark-dispatched", "--idempotency-key", "k1", "--status", "SENT"],
        ["--dry-run", "--as-of", "2026-04-10T18:15:00+05:30", "prune", "--keep-days", "365", "--only-last-trading-day-of-week"],
    ]
    for cmd in dry_cmds:
        rc, env = _run(cfg_p, fx, cmd)
        assert rc == config.EXIT_OK and env["dry_run"] is True and "next_action" in env
    assert not db_p.exists()

    rc_txt, txt = _run(cfg_p, fx, ["--dry-run", "--text", "--as-of", "2026-04-08T08:45:00+05:30", "premarket"], parse_json=False)
    assert rc_txt == 0 and "next_action: RELAY_PREMARKET" in txt
    for dt_str in ("2026-04-11T11:15:15+05:30", "2026-04-14T11:15:15+05:30"):
        rc_s, env_s = _run(cfg_p, fx, ["--dry-run", "--as-of", dt_str, "scan-1h", "--slot", "11:15"])
        assert rc_s == config.EXIT_SKIPPED and env_s["next_action"] == "SILENT_EXIT"
    assert _run(cfg_p, fx, ["--dry-run", "--as-of", "2026-04-08T18:15:00+05:30", "prune", "--only-last-trading-day-of-week"])[0] == config.EXIT_SKIPPED
    assert _run(cfg_p, fx, ["--dry-run", "--as-of", "2026-04-02T18:15:00+05:30", "prune", "--only-last-trading-day-of-week"])[0] == config.EXIT_OK


def test_cli_end_to_end_sent_duplicate_lock_and_log_trade_cap(tmp_path: Path) -> None:
    cfg_p, fx, _, _ = _setup_env(tmp_path)
    assert _run(cfg_p, fx, ["--as-of", "2026-04-08T09:20:00+05:30", "collect-oc", "--slot", "09:20"])[0] == 0
    assert _run(cfg_p, fx, ["--as-of", "2026-04-08T10:15:15+05:30", "collect-oc", "--slot", "10:15"])[0] == 0
    rc1, e1 = _run(cfg_p, fx, ["--as-of", "2026-04-08T11:15:15+05:30", "scan-1h", "--slot", "11:15"])
    assert rc1 == 0 and e1["next_action"] == "RELAY_SETUP_CANDIDATE" and e1["data"]["scan"]["candidate"]["max_payoff_loss_inr"] <= 16000.0
    idem = e1["idempotency_key"]

    rc_md, emd = _run(cfg_p, fx, ["--as-of", "2026-04-08T11:15:20+05:30", "mark-dispatched", "--idempotency-key", idem, "--status", "SENT"])
    assert rc_md == 0 and emd["data"]["updated"] is True
    rc2, e2 = _run(cfg_p, fx, ["--as-of", "2026-04-08T11:15:25+05:30", "scan-1h", "--slot", "11:15"])
    assert rc2 == config.EXIT_LOCKED and e2["next_action"] == "SILENT_EXIT" and e2["data"]["reason"] == "ALREADY_SENT"

    rc_bad, ebad = _run(cfg_p, fx, ["--as-of", "2026-04-08T11:20:00+05:30", "log-trade", "open", "--expiry", "2026-04-28", "--short-strike", "23800", "--long-strike", "23500", "--opt-type", "PE", "--entry-credit", "20.0"])
    assert rc_bad == config.EXIT_ERROR and "VETO_MAX_RISK_EXCEEDED" in ebad["errors"]
    rc_op, eop = _run(cfg_p, fx, ["--as-of", "2026-04-08T11:20:00+05:30", "log-trade", "open", "--position-id", "P1", "--expiry", "2026-04-28", "--short-strike", "23800", "--long-strike", "23600", "--opt-type", "PE", "--entry-credit", "27.70"])
    assert rc_op == 0 and eop["data"]["max_payoff_loss_inr"] <= 16000.0
    rc_cl, ecl = _run(cfg_p, fx, ["--as-of", "2026-04-12T11:20:00+05:30", "log-trade", "close", "--position-id", "P1", "--exit-val", "12.46"])
    assert rc_cl == 0 and ecl["data"]["position"]["realized_pnl_inr"] == round((27.70 - 12.46) * 65, 2)
