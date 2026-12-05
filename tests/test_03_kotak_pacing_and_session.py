"""Test 03: Kotak session gates, >=2.5s pacing, HTTP 429 stop, 30s single retry, and scrip master."""
from __future__ import annotations

import io, json
from contextlib import redirect_stdout
from datetime import date
from pathlib import Path
import pytest, yaml
from thinking_partner import cli, config, kotak_adapter
from thinking_partner.kotak_adapter import KotakAdapter, RateLimitError, SessionRequiredError

REPO = Path(__file__).resolve().parents[1]
FIXTURES = REPO / "tests" / "fixtures"
INST_OPT = [{"canonical_id": "NIFTY:2026-04-28:23800:PE", "broker_token": "50018", "segment": "nse_fo", "instrument_type": "OPTIDX", "lot_size": 65}]
SESS = {"base_url": "https://dummy", "token": "T", "sid": "S"}


def _tmp_cfg(tmp_path: Path, session_file: Path) -> tuple[dict, Path]:
    cfg = yaml.safe_load((REPO / "config" / "config.yaml").read_text(encoding="utf-8"))
    cfg["paths"].update(db_path=str(tmp_path / "trading.db"), locks_dir=str(tmp_path / "locks"), state_path=str(tmp_path / "state.json"), nifty500_list_path=str(REPO / "config" / "nifty500_list.csv"))
    cfg["broker"]["session_file"] = str(session_file)
    cfg_p = tmp_path / "config.yaml"
    cfg_p.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    return config.load_config(cfg_p), cfg_p


def test_session_required_gates_and_cli_exit_20(tmp_path: Path) -> None:
    sfile = tmp_path / "session.json"
    with pytest.raises(SessionRequiredError):
        kotak_adapter.load_session(sfile, "2026-04-08")
    sfile.write_text(json.dumps({"session_date": "2026-04-07", "verified": True}), encoding="utf-8")
    with pytest.raises(SessionRequiredError):
        kotak_adapter.load_session(sfile, "2026-04-08")
    sfile.write_text(json.dumps({"session_date": "2026-04-08", "verified": False}), encoding="utf-8")
    assert kotak_adapter.load_session(sfile, "2026-04-08", require_verified=False)["session_date"] == "2026-04-08"
    with pytest.raises(SessionRequiredError):
        kotak_adapter.load_session(sfile, "2026-04-08", require_verified=True)

    _, cfg_p = _tmp_cfg(tmp_path, sfile)
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cli.main(["--config", str(cfg_p), "--as-of", "2026-04-08T09:20:00+05:30", "collect-oc", "--slot", "09:20"])
    env = json.loads(buf.getvalue())
    assert rc == config.EXIT_SESSION_REQUIRED and env["status"] == "SESSION_REQUIRED" and env["next_action"] == "PROMPT_USER_LOGIN"
    kotak_adapter.mark_session_verified(sfile, True, "2026-04-08T09:01:05+05:30")
    assert kotak_adapter.load_session(sfile, "2026-04-08", require_verified=True)["verified"] is True


def test_kotak_pacing_2_5s_and_http_429_immediate_stop(tmp_path: Path) -> None:
    cfg, cfg_p = _tmp_cfg(tmp_path, FIXTURES / "session.json")
    clock, sleeps, call_ts = [100.0], [], []
    sleep_fn = lambda sec: (sleeps.append(round(sec, 4)), clock.__setitem__(0, clock[0] + sec))
    ok_http = lambda u, h, t: (call_ts.append(clock[0]) or (200, b"[]"))

    adp = KotakAdapter(cfg, http_fn=ok_http, sleep_fn=sleep_fn, monotonic_fn=lambda: clock[0])
    adp._http_get("https://dummy/1")
    clock[0] += 0.5
    adp._http_get("https://dummy/2")
    adp._http_get("https://dummy/3")
    assert sleeps == [2.0, 2.5] and call_ts[1] - call_ts[0] >= 2.5 and call_ts[2] - call_ts[1] >= 2.5

    calls_429, sleeps_429 = [], []
    adp_429 = KotakAdapter(cfg, http_fn=lambda u, h, t: (calls_429.append(u) or (429, b"rate limit")), sleep_fn=sleeps_429.append, monotonic_fn=lambda: 500.0)
    with pytest.raises(RateLimitError):
        adp_429.fetch_quotes(INST_OPT, session=SESS)
    assert len(calls_429) == 1 and 30.0 not in sleeps_429

    orig = kotak_adapter.KotakAdapter.fetch_quotes
    kotak_adapter.KotakAdapter.fetch_quotes = lambda *a, **k: (_ for _ in ()).throw(RateLimitError("429"))
    try:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main(["--config", str(cfg_p), "--sample-dir", str(FIXTURES), "--as-of", "2026-04-08T09:20:00+05:30", "collect-oc", "--slot", "09:20"])
        env = json.loads(buf.getvalue())
        assert rc == config.EXIT_RATE_LIMITED and env["status"] == "RATE_LIMITED" and env["next_action"] == "RATE_LIMITED_ALERT"
    finally:
        kotak_adapter.KotakAdapter.fetch_quotes = orig


def test_failed_quote_retries_once_after_30s_and_never_zero(tmp_path: Path) -> None:
    cfg, _ = _tmp_cfg(tmp_path, FIXTURES / "session.json")
    clock, sleeps, calls = [1000.0], [], []
    sleep_fn = lambda s: (sleeps.append(s), clock.__setitem__(0, clock[0] + s))
    adp = KotakAdapter(cfg, http_fn=lambda u, h, t: (calls.append(u) or (500, b"err")), sleep_fn=sleep_fn, monotonic_fn=lambda: clock[0])
    quotes, warns = adp.fetch_quotes(INST_OPT, session=SESS)
    q = quotes[INST_OPT[0]["canonical_id"]]
    assert len(calls) == 2 and sleeps == [30.0] and q["quote_status"] == "QUOTE_FAILED" and q["ltp"] is None and q["bid"] is None and q["ask"] is None
    assert any("QUOTE_FAILED" in w for w in warns)

    calls2, sleeps2 = [], []
    zero_payload = json.dumps([{"exchange_token": "50018", "ltp": 0, "bid": 0, "ask": ""}]).encode()
    adp2 = KotakAdapter(cfg, http_fn=lambda u, h, t: (calls2.append(u) or (200, zero_payload)), sleep_fn=lambda s: (sleeps2.append(s), clock.__setitem__(0, clock[0] + s)), monotonic_fn=lambda: clock[0])
    q2, w2 = adp2.fetch_quotes(INST_OPT, session=SESS)
    assert len(calls2) == 2 and 30.0 in sleeps2 and q2[INST_OPT[0]["canonical_id"]]["quote_status"] == "MISSING_PRICE" and q2[INST_OPT[0]["canonical_id"]]["ltp"] is None
    assert any("MISSING_PRICE" in w for w in w2)


def test_scrip_master_monthly_only_strike_scaling_and_oi_mode(tmp_path: Path) -> None:
    cfg, _ = _tmp_cfg(tmp_path, FIXTURES / "session.json")
    adp = KotakAdapter(cfg, sample_dir=FIXTURES)
    sm = adp.fetch_scrip_master(date(2026, 4, 8))
    opts = [r for r in sm if r.get("instrument_type") == "OPTIDX"]
    assert opts and {r["expiry_label"] for r in opts} == {"M1_MONTHLY", "M2_MONTHLY"}
    assert all(r["expiry_date"] in ("2026-04-28", "2026-05-26") and "26414" not in r["trading_symbol"] for r in opts)
    assert min(r["strike"] for r in opts) == 23000.0 and max(r["strike"] for r in opts) == 25600.0
    exps = adp.get_active_monthly_expiries(sm, date(2026, 4, 8))
    assert [(e["expiry_label"], e["expiry_date"], e["lot_size"]) for e in exps] == [("M1_MONTHLY", "2026-04-28", 65), ("M2_MONTHLY", "2026-05-26", 65)]
    assert adp.verify_oi_unit_mode([6500, 13000, 65000, 19500, 32500], 65) == "units"
    assert adp.verify_oi_unit_mode([101, 203, 305, 407, 509], 65) == "contracts"
