"""Test 03: Kotak SDK session/login, >=2.5s pacing, 429 stop, 30s retry, split scrip master, positional candles & 2027+ holidays."""
from __future__ import annotations

import io, json, stat
from contextlib import redirect_stdout
from datetime import date
from pathlib import Path
import pytest, yaml
from thinking_partner import cli, config, kotak_adapter
from thinking_partner.kotak_adapter import KotakAdapter, RateLimitError, SessionRequiredError

REPO = Path(__file__).resolve().parents[1]
FIXTURES = REPO / "tests" / "fixtures"
INST_OPT = [{"canonical_id": "NIFTY:2026-04-28:23800:PE", "broker_token": "50018", "segment": "nse_fo", "instrument_type": "OPTIDX", "lot_size": 65}]


def _tmp_cfg(tmp_path: Path, session_file: Path) -> tuple[dict, Path]:
    cfg = yaml.safe_load((REPO / "config" / "config.yaml").read_text(encoding="utf-8"))
    cfg["paths"].update(db_path=str(tmp_path / "trading.db"), locks_dir=str(tmp_path / "locks"), state_path=str(tmp_path / "state.json"), nifty500_list_path=str(REPO / "config" / "nifty500_list.csv"))
    cfg["broker"]["session_file"] = str(session_file)
    cfg_p = tmp_path / "config.yaml"
    cfg_p.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    return config.load_config(cfg_p), cfg_p


def test_session_required_and_one_shot_totp_login_without_mpin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sfile = tmp_path / "session.json"
    with pytest.raises(SessionRequiredError): kotak_adapter.load_session(sfile, "2026-04-08")
    sfile.write_text(json.dumps({"session_date": "2026-04-07", "verified": True}), encoding="utf-8")
    with pytest.raises(SessionRequiredError): kotak_adapter.load_session(sfile, "2026-04-08")
    cfg, cfg_p = _tmp_cfg(tmp_path, sfile)
    buf = io.StringIO()
    with redirect_stdout(buf): rc = cli.main(["--config", str(cfg_p), "--as-of", "2026-04-08T09:20:00+05:30", "collect-oc", "--slot", "09:20"])
    env = json.loads(buf.getvalue())
    assert rc == config.EXIT_SESSION_REQUIRED and env["status"] == "SESSION_REQUIRED" and env["next_action"] == "PROMPT_USER_LOGIN"

    for k, v in (("KOTAK_CONSUMER_KEY", "CK_TEST"), ("KOTAK_MOBILE", "+919999999999"), ("KOTAK_UCC", "UCC123")): monkeypatch.setenv(k, v)
    calls = []
    class FakeSDK:
        def totp_login(self, **kw): calls.append(kw); return {"status": "ok"}
        def totp_validate(self, **kw): raise AssertionError("MPIN/totp_validate must never be called")
    ts = config.now_ist("2026-04-08T07:25:00+05:30")
    res = kotak_adapter.totp_login_once(cfg, sfile, "123456", ts, sdk_client=FakeSDK())
    assert len(calls) == 1 and calls[0]["totp"] == "123456" and res["verified"] is False and stat.S_IMODE(sfile.stat().st_mode) == 0o600
    assert all(x not in sfile.read_text(encoding="utf-8") for x in ("123456", "CK_TEST", "9999999999", "UCC123"))

    fail_calls = []
    class FailSDK:
        def totp_login(self, **kw): fail_calls.append(kw); raise RuntimeError("bad totp")
    with pytest.raises(SessionRequiredError): kotak_adapter.totp_login_once(cfg, sfile, "654321", ts, sdk_client=FailSDK())
    assert len(fail_calls) == 1
    kotak_adapter.mark_session_verified(sfile, True, "2026-04-08T09:01:05+05:30")
    assert kotak_adapter.load_session(sfile, "2026-04-08", require_verified=True)["verified"] is True


def test_kotak_sdk_pacing_2_5s_and_http_429_immediate_stop(tmp_path: Path) -> None:
    cfg, _ = _tmp_cfg(tmp_path, FIXTURES / "session.json")
    clock, sleeps, call_ts = [100.0], [], []
    class PacedSDK:
        def quotes(self, **kw): call_ts.append(clock[0]); return [{"exchange_token": "50018", "ltp": 118.1, "bid": 117.5, "ask": 118.6, "open_int": 650000}]
    adp = KotakAdapter(cfg, sdk_client=PacedSDK(), sleep_fn=lambda s: (sleeps.append(round(s, 4)), clock.__setitem__(0, clock[0] + s)), monotonic_fn=lambda: clock[0])
    q1, _ = adp.fetch_quotes(INST_OPT); clock[0] += 0.5; adp.fetch_quotes(INST_OPT); adp.fetch_quotes(INST_OPT)
    assert q1[INST_OPT[0]["canonical_id"]]["oi_qty"] == 650000 and sleeps == [2.0, 2.5]
    assert call_ts[1] - call_ts[0] >= 2.5 and call_ts[2] - call_ts[1] >= 2.5

    calls_429, sleeps_429 = [], []
    class RLSDK:
        def quotes(self, **kw): calls_429.append(1); raise RuntimeError("429 Too Many Requests")
    with pytest.raises(RateLimitError): KotakAdapter(cfg, sdk_client=RLSDK(), sleep_fn=sleeps_429.append, monotonic_fn=lambda: 500.0).fetch_quotes(INST_OPT)
    assert len(calls_429) == 1 and 30.0 not in sleeps_429


def test_failed_quote_retries_once_after_30s_and_never_zero(tmp_path: Path) -> None:
    cfg, _ = _tmp_cfg(tmp_path, FIXTURES / "session.json")
    clock, sleeps, calls = [1000.0], [], []
    sleep_fn = lambda s: (sleeps.append(s), clock.__setitem__(0, clock[0] + s))
    class ErrSDK:
        def quotes(self, **kw): calls.append(1); raise RuntimeError("503 timeout")
    adp = KotakAdapter(cfg, sdk_client=ErrSDK(), sleep_fn=sleep_fn, monotonic_fn=lambda: clock[0])
    quotes, warns = adp.fetch_quotes(INST_OPT)
    q = quotes[INST_OPT[0]["canonical_id"]]
    assert len(calls) == 2 and sleeps == [30.0] and q["quote_status"] == "QUOTE_FAILED" and q["ltp"] is None and q["bid"] is None and q["ask"] is None
    assert any("QUOTE_FAILED" in w for w in warns)

    calls2, sleeps2 = [], []
    class ZeroSDK:
        def quotes(self, **kw): calls2.append(1); return [{"exchange_token": "50018", "ltp": 0, "bid": 0, "ask": "", "open_int": 6500}]
    adp2 = KotakAdapter(cfg, sdk_client=ZeroSDK(), sleep_fn=lambda s: (sleeps2.append(s), clock.__setitem__(0, clock[0] + s)), monotonic_fn=lambda: clock[0])
    q2, w2 = adp2.fetch_quotes(INST_OPT)
    assert len(calls2) == 2 and 30.0 in sleeps2 and q2[INST_OPT[0]["canonical_id"]]["quote_status"] == "MISSING_PRICE" and q2[INST_OPT[0]["canonical_id"]]["ltp"] is None
    assert any("MISSING_PRICE" in w for w in w2)


def test_sdk_split_scrip_master_positional_candles_and_2027_holidays(tmp_path: Path) -> None:
    cfg, _ = _tmp_cfg(tmp_path, FIXTURES / "session.json")
    cm_csv = (FIXTURES / "scrip_master_nse_cm.csv").read_bytes()
    fo_csv = (FIXTURES / "scrip_master_nse_fo.csv").read_bytes()
    hist_calls = []
    class LiveSDK:
        def scrip_master(self, exchange_segment): return f"https://lapi.kotak.test/{exchange_segment}.csv"
        def historical_data(self, neosymbol, interval, from_date, to_date):
            hist_calls.append((neosymbol, interval))
            rows = [["2026-04-08T09:15:00+0530", 24400.0, 24480.0, 24390.0, 24460.0, 1200, 50000]]
            if neosymbol.startswith("nse_cm|"):
                rows.append(["2026-04-07T15:15:00+0530", 24350.0, 24370.0, 24340.0, 24365.0, 0, None])
            return {"status": "success", "data": {"candles": rows}}
    http_fn = lambda u, h, t: (200, cm_csv if "nse_cm" in u else fo_csv)
    adp = KotakAdapter(cfg, sdk_client=LiveSDK(), http_fn=http_fn, sleep_fn=lambda s: None, monotonic_fn=lambda: 100.0)
    sm = adp.fetch_scrip_master(date(2026, 4, 8))
    assert {r["canonical_id"] for r in sm if r["instrument_type"] == "INDEX"} == {"NIFTY_SPOT", "INDIA_VIX"}
    opts = [r for r in sm if r["instrument_type"] == "OPTIDX"]
    assert {r["expiry_label"] for r in opts} == {"M1_MONTHLY", "M2_MONTHLY"} and all("26414" not in r["trading_symbol"] for r in opts)
    fut_tok = next(r["broker_token"] for r in sm if r["canonical_id"] == "NIFTY_FUT_NEAR")
    candles = adp.fetch_1h_candles(config.now_ist("2026-04-08T11:15:00+05:30"), fut_near_token=fut_tok)
    assert ("nse_cm|Nifty 50", "60min") in hist_calls and (f"nse_fo|{fut_tok}", "60min") in hist_calls
    assert any(c["is_stub"] == 1 and c["duration_min"] == 15 for c in candles)
    assert config.is_trading_day(date(2027, 1, 26), cfg) == (False, "NSE_HOLIDAY")
    assert config.is_trading_day(date(2027, 10, 29), cfg) == (False, "NSE_HOLIDAY")
    assert config.holiday_calendar_warning(date(2028, 1, 26), cfg) == "HOLIDAY_CALENDAR_MISSING_YEAR:2028"
