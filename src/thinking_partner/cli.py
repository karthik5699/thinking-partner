"""Pure-stdlib argparse CLI for Thinking Partner (Phase 1 core, strictly read-only)."""
from __future__ import annotations

import argparse, json, sys
from datetime import date, datetime
from pathlib import Path
from typing import Any

from thinking_partner import bhavcopy, config, db, engine, kotak_adapter
from thinking_partner.kotak_adapter import KotakAdapter, QuoteFetchError, RateLimitError, SessionRequiredError


def _session_path(cfg: dict[str, Any], sdir: Path | None) -> Path:
    if sdir and (sdir / "session.json").exists():
        return sdir / "session.json"
    return config.resolve_path(cfg, cfg["broker"]["session_file"])


def _collect_oc(adapter: KotakAdapter, sm: list[dict[str, Any]], ts: datetime, slot: str, session: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], list[str]]:
    quotes, warns = adapter.fetch_quotes(sm, slot_hint=slot, session=session)
    spot, vix = quotes.get("NIFTY_SPOT", {}).get("ltp"), quotes.get("INDIA_VIX", {}).get("ltp")
    fn, fx = quotes.get("NIFTY_FUT_NEAR", {}).get("ltp"), quotes.get("NIFTY_FUT_NEXT", {}).get("ltp")
    td, ts_iso = ts.date().isoformat(), ts.isoformat(timespec="seconds")
    rows = [{
        "trade_date": td, "snapshot_ts_ist": ts_iso, "expiry_date": x["expiry_date"], "expiry_label": x["expiry_label"],
        "strike": x["strike"], "opt_type": x["opt_type"], "lot_size": x["lot_size"],
        "spot_price": spot, "fut_price": fn if x["expiry_label"] == "M1_MONTHLY" else fx, "india_vix": vix,
        "ltp": q.get("ltp"), "bid": q.get("bid"), "ask": q.get("ask"), "volume": q.get("volume", 0),
        "oi_qty": q.get("oi_qty", 0), "oi_contracts": q.get("oi_contracts", 0), "quote_status": q.get("quote_status", "QUOTE_FAILED"),
    } for x in sm if x.get("instrument_type") == "OPTIDX" for q in (quotes.get(x["canonical_id"], {}),)]
    if rows:
        adapter.verify_oi_unit_mode([r["oi_qty"] for r in rows], rows[0]["lot_size"])
    return rows, quotes, warns


def _cmd_auth_login(args: argparse.Namespace, cfg: dict[str, Any], ts: datetime, sdir: Path | None, conn: Any) -> tuple[int, dict[str, Any]]:
    totp = args.totp if args.totp is not None else sys.stdin.readline().strip()
    if args.dry_run:
        if not totp.isdigit() or len(totp) != 6:
            return config.EXIT_SESSION_REQUIRED, config.make_envelope("auth-login", ts, True, "SESSION_REQUIRED", "PROMPT_USER_LOGIN", errors=["Invalid 6-digit TOTP format."])
        return config.EXIT_OK, config.make_envelope("auth-login", ts, True, "OK", "SILENT_EXIT", {"logged_in": False, "auth_mode": "totp_login_only"})
    spath = _session_path(cfg, sdir)
    kotak_adapter.totp_login_once(cfg, spath, totp, ts)
    return config.EXIT_OK, config.make_envelope("auth-login", ts, False, "OK", "SILENT_EXIT", {"logged_in": True, "session_date": ts.date().isoformat(), "verified": False, "auth_mode": "totp_login_only"})


def _cmd_auth_verify(args: argparse.Namespace, cfg: dict[str, Any], ts: datetime, sdir: Path | None, conn: Any) -> tuple[int, dict[str, Any]]:
    spath = _session_path(cfg, sdir)
    session = kotak_adapter.load_session(spath, ts.date().isoformat(), require_verified=False)
    probe = [
        {"canonical_id": "NIFTY_SPOT", "broker_token": "Nifty 50", "segment": "nse_cm", "trading_symbol": "Nifty 50", "instrument_type": "INDEX", "lot_size": 1},
        {"canonical_id": "INDIA_VIX", "broker_token": "India VIX", "segment": "nse_cm", "trading_symbol": "India VIX", "instrument_type": "INDEX", "lot_size": 1},
    ]
    quotes, warns = KotakAdapter(cfg, sample_dir=sdir).fetch_quotes(probe, slot_hint="09:20", session=session)
    spot, vix = quotes.get("NIFTY_SPOT", {}).get("ltp"), quotes.get("INDIA_VIX", {}).get("ltp")
    if spot and spot > 0 and vix and vix > 0:
        if not args.dry_run:
            kotak_adapter.mark_session_verified(spath, True, ts.isoformat(timespec="seconds"))
        return config.EXIT_OK, config.make_envelope("auth-verify", ts, args.dry_run, "OK", "SILENT_EXIT", {"attempt": args.attempt, "verified": True, "spot": spot, "india_vix": vix}, warnings=warns)
    if args.attempt == "fallback":
        return config.EXIT_SESSION_REQUIRED, config.make_envelope("auth-verify", ts, args.dry_run, "SESSION_REQUIRED", "PROMPT_USER_LOGIN", {"attempt": args.attempt, "verified": False}, warnings=warns, errors=["Live quote verification failed on fallback."])
    return config.EXIT_DEGRADED, config.make_envelope("auth-verify", ts, args.dry_run, "DEGRADED", "SILENT_EXIT", {"attempt": args.attempt, "verified": False}, warnings=warns + ["Primary verify failed; awaiting fallback."])


def _cmd_premarket(args: argparse.Namespace, cfg: dict[str, Any], ts: datetime, sdir: Path | None, conn: Any) -> tuple[int, dict[str, Any]]:
    td = ts.date().isoformat()
    sess = kotak_adapter.load_session(_session_path(cfg, sdir), td, require_verified=False)
    adapter = KotakAdapter(cfg, sample_dir=sdir)
    exps = adapter.get_active_monthly_expiries(adapter.fetch_scrip_master(ts.date(), session=sess), ts)
    vix_hist, idem = db.load_vix_history(conn), f"premarket:{td}"
    cal_warn = config.holiday_calendar_warning(ts.date(), cfg)
    warns = [cal_warn] if cal_warn else []
    if not args.dry_run:
        ok, rstat = db.reserve_dispatch(conn, idem)
        if not ok:
            return config.EXIT_LOCKED, config.make_envelope("premarket", ts, args.dry_run, "SKIPPED", "SILENT_EXIT", {"reason": rstat}, idempotency_key=idem, warnings=warns)
    data = {"expiries": exps, "vix_latest": vix_hist[-1] if vix_hist else None, "breadth": engine.compute_breadth_regime(conn, cfg), "open_positions": db.get_open_positions(conn), "journal_notes": db.get_active_notes(conn, limit=int(cfg["storage"]["max_injected_notes"]))}
    return config.EXIT_OK, config.make_envelope("premarket", ts, args.dry_run, "OK", "RELAY_PREMARKET", data, idempotency_key=idem, warnings=warns)


def _cmd_collect_oc(args: argparse.Namespace, cfg: dict[str, Any], ts: datetime, sdir: Path | None, conn: Any) -> tuple[int, dict[str, Any]]:
    session = kotak_adapter.load_session(_session_path(cfg, sdir), ts.date().isoformat(), require_verified=True)
    adapter, slot = KotakAdapter(cfg, sample_dir=sdir), args.slot or ("15:30" if args.eod_close else ts.strftime("%H:%M"))
    sm = adapter.fetch_scrip_master(ts.date(), session=session)
    rows, _, warns = _collect_oc(adapter, sm, ts, slot, session)
    written = 0 if args.dry_run else db.upsert_oc_rows(conn, rows)
    fut_tok = next((x["broker_token"] for x in sm if x.get("canonical_id") == "NIFTY_FUT_NEAR"), None)
    spot_tok = next((x["broker_token"] for x in sm if x.get("canonical_id") == "NIFTY_SPOT"), "Nifty 50")
    stubs = 0 if (args.dry_run or not args.eod_close) else db.upsert_candles_1h(conn, [c for c in adapter.fetch_1h_candles(ts, session, fut_near_token=fut_tok, spot_token=spot_tok) if c.get("is_stub")])
    return config.EXIT_OK, config.make_envelope("collect-oc", ts, args.dry_run, "OK", "SILENT_EXIT", {"slot": slot, "rows_collected": len(rows), "rows_written": written, "stub_bars_written": stubs}, warnings=warns)


def _cmd_scan_1h(args: argparse.Namespace, cfg: dict[str, Any], ts: datetime, sdir: Path | None, conn: Any) -> tuple[int, dict[str, Any]]:
    with config.file_lock(config.resolve_path(cfg, cfg["paths"]["locks_dir"]) / "scan_1h.lock", non_blocking=True) as locked:
        if not locked:
            return config.EXIT_LOCKED, config.make_envelope("scan-1h", ts, args.dry_run, "SKIPPED", "SILENT_EXIT", {"reason": "LOCK_CONTENTION"})
        td, ts_iso = ts.date().isoformat(), ts.isoformat(timespec="seconds")
        session = kotak_adapter.load_session(_session_path(cfg, sdir), td, require_verified=True)
        adapter = KotakAdapter(cfg, sample_dir=sdir)
        sm = adapter.fetch_scrip_master(ts.date(), session=session)
        oc_now, quotes, warns = _collect_oc(adapter, sm, ts, args.slot, session)
        fut_tok = next((x["broker_token"] for x in sm if x.get("canonical_id") == "NIFTY_FUT_NEAR"), None)
        spot_tok = next((x["broker_token"] for x in sm if x.get("canonical_id") == "NIFTY_SPOT"), "Nifty 50")
        cands = adapter.fetch_1h_candles(ts, session, fut_near_token=fut_tok, spot_token=spot_tok)
        if not args.dry_run:
            db.upsert_oc_rows(conn, oc_now); db.upsert_candles_1h(conn, cands)
        prior_ts = [t for t in db.load_oc_timestamps_today(conn, td) if t < ts_iso]
        oc_open = db.load_oc_rows(conn, td, snapshot_ts_ist=prior_ts[0]) if prior_ts else None
        oc_prev = db.load_oc_rows(conn, td, snapshot_ts_ist=prior_ts[-1]) if prior_ts else None
        spot_1h = db.load_candles_1h(conn, "NIFTY_SPOT", True) or [c for c in cands if c["instrument_key"] == "NIFTY_SPOT" and not c.get("is_stub")]
        fut_1h = db.load_candles_1h(conn, "NIFTY_FUT_NEAR", True) or [c for c in cands if c["instrument_key"] == "NIFTY_FUT_NEAR" and not c.get("is_stub")]
        open_pos = db.get_open_positions(conn)
        wd_list = engine.evaluate_watchdog(open_pos, oc_now, oc_prev, quotes.get("NIFTY_SPOT", {}).get("ltp"), cfg, ts)
        scan = engine.evaluate_1h_scan(cfg, oc_now, oc_prev, oc_open, spot_1h, fut_1h, db.load_vix_history(conn), engine.compute_breadth_regime(conn, cfg), open_pos, ts, args.slot)
        sig_id, cand, sc = f"SIG_{td.replace('-', '')}_{args.slot.replace(':', '')}", scan.get("candidate") or {}, scan.get("scorecard") or {}
        direction = "BULLISH" if cand.get("strategy_id") == "BULL_PUT_SPREAD" else ("BEARISH" if cand.get("strategy_id") == "BEAR_CALL_SPREAD" else None)
        if not args.dry_run:
            for w in wd_list:
                db.update_position_watchdog(conn, w["position_id"], w["new_state"], ts_iso if w.get("should_alert") else None)
            db.log_signal(conn, {
                "signal_id": sig_id, "created_at_ist": ts_iso, "trade_date": td, "track": "TRACK_A_NIFTY_1H",
                "candle_close_ts_ist": f"{td}T{args.slot}:00+05:30", "setup_type": cand.get("strategy_id", "NO_SETUP"),
                "direction": direction, "stage1_passed": int(scan.get("stage1_verdict") == "PASS_TO_LLM"),
                "stage1_verdict": scan["stage1_verdict"], "confluence_score": sc.get("total", 0.0),
                "hard_gate_fails_json": scan.get("veto_codes", []), "score_breakdown_json": sc,
                "proposed_structure_json": cand or None, "playbook_version": cfg.get("schema_version", "1.0"),
            })
        urgent = [w for w in wd_list if w.get("should_alert") or w.get("quote_missing")]
        next_act, idem = "SILENT_EXIT", None
        if urgent:
            next_act, idem = "RELAY_WATCHDOG_ALERT", f"watchdog:{td}:{args.slot}:{urgent[0]['position_id']}:{urgent[0]['new_state']}"
        elif scan.get("stage1_verdict") == "PASS_TO_LLM" and cand:
            next_act, idem = "RELAY_SETUP_CANDIDATE", f"scan-1h:{td}:{args.slot}:{cand['expiry_label']}:{int(cand['short_strike'])}:{int(cand['long_strike'])}"
        if idem and not args.dry_run:
            ok, rstat = db.reserve_dispatch(conn, idem, signal_id=sig_id if next_act == "RELAY_SETUP_CANDIDATE" else None)
            if not ok:
                return config.EXIT_LOCKED, config.make_envelope("scan-1h", ts, args.dry_run, "SKIPPED", "SILENT_EXIT", {"reason": rstat, "scan": scan, "watchdog": wd_list}, idempotency_key=idem, warnings=warns)
        return config.EXIT_OK, config.make_envelope("scan-1h", ts, args.dry_run, "OK", next_act, {"slot": args.slot, "scan": scan, "watchdog": wd_list}, idempotency_key=idem, warnings=warns)


def _cmd_ingest_eod(args: argparse.Namespace, cfg: dict[str, Any], ts: datetime, sdir: Path | None, conn: Any) -> tuple[int, dict[str, Any]]:
    res = bhavcopy.ingest_udiff_bhavcopy(conn, cfg, date.fromisoformat(args.date) if args.date else ts.date(), sample_dir=sdir, dry_run=args.dry_run)
    return config.EXIT_OK, config.make_envelope("ingest-eod", ts, args.dry_run, "OK", "SILENT_EXIT", res, warnings=res.get("warnings"))


def _cmd_log_trade(args: argparse.Namespace, cfg: dict[str, Any], ts: datetime, sdir: Path | None, conn: Any) -> tuple[int, dict[str, Any]]:
    ts_iso = ts.isoformat(timespec="seconds")
    if args.action == "note":
        nid = 0 if args.dry_run else db.add_note(conn, args.summary, args.regime, args.strategy)
        return config.EXIT_OK, config.make_envelope("log-trade", ts, args.dry_run, "OK", "SILENT_EXIT", {"action": "note", "note_id": nid})
    if args.action == "close":
        res = {"position_id": args.position_id, "exit_val": args.exit_val, "reason": args.reason} if args.dry_run else db.close_position(conn, args.position_id, args.exit_val, ts_iso, args.reason)
        return config.EXIT_OK, config.make_envelope("log-trade", ts, args.dry_run, "OK", "SILENT_EXIT", {"action": "close", "position": res})
    cap, is_sp = float(cfg["risk"]["max_payoff_loss_inr"]), args.track == "TRACK_A_NIFTY_SPREAD"
    if (is_sp and None in (args.short_strike, args.long_strike, args.entry_credit)) or (not is_sp and None in (args.entry_price, args.stop_loss_price, args.qty)):
        return config.EXIT_ERROR, config.make_envelope("log-trade", ts, args.dry_run, "ERROR", "SYSTEM_ERROR", errors=["Missing required open-position fields."])
    max_loss = (abs(args.short_strike - args.long_strike) - args.entry_credit) * args.lot_size * args.lots if is_sp else (args.entry_price - args.stop_loss_price) * args.qty
    if max_loss <= 0 or max_loss > cap:
        return config.EXIT_ERROR, config.make_envelope("log-trade", ts, args.dry_run, "ERROR", "SYSTEM_ERROR", {"max_payoff_loss_inr": round(max_loss, 2), "cap_inr": cap}, errors=["VETO_MAX_RISK_EXCEEDED"])
    pid = args.position_id or f"POS_{ts.strftime('%Y%m%d_%H%M%S')}"
    pos = {
        "position_id": pid, "signal_id": args.signal_id, "track": args.track, "opened_at_ist": ts_iso, "symbol": args.symbol,
        "strategy_type": args.strategy, "expiry_date": args.expiry, "short_strike": args.short_strike, "long_strike": args.long_strike,
        "opt_type": args.opt_type, "lots": args.lots if is_sp else None, "lot_size": args.lot_size if is_sp else None,
        "entry_credit": args.entry_credit, "entry_price": args.entry_price, "qty": args.qty, "stop_loss_price": args.stop_loss_price,
        "max_payoff_loss_inr": round(max_loss, 2), "thesis_json": json.loads(args.thesis) if args.thesis.startswith("{") else {"note": args.thesis},
    }
    if not args.dry_run:
        db.open_position(conn, pos)
    return config.EXIT_OK, config.make_envelope("log-trade", ts, args.dry_run, "OK", "SILENT_EXIT", {"action": "open", "position_id": pid, "max_payoff_loss_inr": round(max_loss, 2)})


def _cmd_mark_dispatched(args: argparse.Namespace, cfg: dict[str, Any], ts: datetime, sdir: Path | None, conn: Any) -> tuple[int, dict[str, Any]]:
    ok = True if args.dry_run else db.mark_dispatched(conn, args.idempotency_key, args.status)
    return (config.EXIT_OK if ok else config.EXIT_ERROR), config.make_envelope("mark-dispatched", ts, args.dry_run, "OK" if ok else "ERROR", "SILENT_EXIT" if ok else "SYSTEM_ERROR", {"updated": ok, "status": args.status}, idempotency_key=args.idempotency_key)


def _cmd_prune(args: argparse.Namespace, cfg: dict[str, Any], ts: datetime, sdir: Path | None, conn: Any) -> tuple[int, dict[str, Any]]:
    if args.only_last_trading_day_of_week and not config.is_last_trading_day_of_week(ts.date(), cfg):
        return config.EXIT_SKIPPED, config.make_envelope("prune", ts, args.dry_run, "SKIPPED", "SILENT_EXIT", {"reason": "NOT_LAST_TRADING_DAY_OF_WEEK"})
    days = args.keep_days or int(cfg["storage"]["retention_days"])
    res = {"dry_run": True, "keep_days": days} if args.dry_run else db.prune_old_data(conn, ts.date(), keep_days=days, max_notes=int(cfg["storage"]["max_active_notes"]))
    return config.EXIT_OK, config.make_envelope("prune", ts, args.dry_run, "OK", "SILENT_EXIT", res)


def _add_globals(p: argparse.ArgumentParser, sup: bool = False) -> None:
    d, f, t = (argparse.SUPPRESS, argparse.SUPPRESS, argparse.SUPPRESS) if sup else (None, False, True)
    for name in ("--config", "--as-of", "--sample-dir"): p.add_argument(name, default=d)
    p.add_argument("--dry-run", action="store_true", default=f); p.add_argument("--text", action="store_true", default=f); p.add_argument("--json", dest="as_json", action="store_true", default=t)


def build_parser() -> argparse.ArgumentParser:
    root, shared = argparse.ArgumentParser(prog="tp"), argparse.ArgumentParser(add_help=False)
    _add_globals(root, False); _add_globals(shared, True)
    sub = root.add_subparsers(dest="command", required=True)
    sub.add_parser("auth-login", parents=[shared]).add_argument("--totp", default=None)
    sub.add_parser("auth-verify", parents=[shared]).add_argument("--attempt", choices=("primary", "fallback"), default="primary")
    sub.add_parser("premarket", parents=[shared])
    p_oc = sub.add_parser("collect-oc", parents=[shared]); p_oc.add_argument("--slot", default=None); p_oc.add_argument("--eod-close", action="store_true")
    sub.add_parser("scan-1h", parents=[shared]).add_argument("--slot", required=True, choices=("10:15", "11:15", "12:15", "13:15", "14:15", "15:15"))
    sub.add_parser("ingest-eod", parents=[shared]).add_argument("--date", default=None)
    lt_sub = sub.add_parser("log-trade", parents=[shared]).add_subparsers(dest="action", required=True)
    p_open = lt_sub.add_parser("open", parents=[shared])
    for flag, kw in [("--position-id", {}), ("--signal-id", {}), ("--track", {"choices": ("TRACK_A_NIFTY_SPREAD", "TRACK_B_N500_EQUITY"), "default": "TRACK_A_NIFTY_SPREAD"}), ("--symbol", {"default": "NIFTY"}), ("--strategy", {"default": "BULL_PUT_SPREAD"}), ("--expiry", {}), ("--short-strike", {"type": float}), ("--long-strike", {"type": float}), ("--opt-type", {"choices": ("CE", "PE"), "default": "PE"}), ("--lots", {"type": int, "default": 1}), ("--lot-size", {"type": int, "default": 65}), ("--entry-credit", {"type": float}), ("--entry-price", {"type": float}), ("--qty", {"type": int}), ("--stop-loss-price", {"type": float}), ("--thesis", {"default": "{}"})]:
        p_open.add_argument(flag, **kw)
    p_cl = lt_sub.add_parser("close", parents=[shared]); p_cl.add_argument("--position-id", required=True); p_cl.add_argument("--exit-val", type=float, required=True); p_cl.add_argument("--reason", default="MANUAL_CLOSE")
    p_nt = lt_sub.add_parser("note", parents=[shared]); p_nt.add_argument("--summary", required=True); p_nt.add_argument("--regime", default="ANY"); p_nt.add_argument("--strategy", default="ANY")
    p_md = sub.add_parser("mark-dispatched", parents=[shared]); p_md.add_argument("--idempotency-key", required=True); p_md.add_argument("--status", required=True, choices=("SENT", "FAILED"))
    p_pr = sub.add_parser("prune", parents=[shared]); p_pr.add_argument("--keep-days", type=int, default=365); p_pr.add_argument("--only-last-trading-day-of-week", action="store_true")
    return root


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    cfg, ts = config.load_config(args.config), config.now_ist(args.as_of)
    sdir = Path(args.sample_dir).expanduser().resolve() if args.sample_dir else None
    handlers = {"auth-login": _cmd_auth_login, "auth-verify": _cmd_auth_verify, "premarket": _cmd_premarket, "collect-oc": _cmd_collect_oc, "scan-1h": _cmd_scan_1h, "ingest-eod": _cmd_ingest_eod, "log-trade": _cmd_log_trade, "mark-dispatched": _cmd_mark_dispatched, "prune": _cmd_prune}
    if args.command in ("auth-login", "auth-verify", "premarket", "collect-oc", "scan-1h", "ingest-eod"):
        ok_day, reason = config.is_trading_day(ts.date(), cfg)
        if not ok_day:
            print(config.format_output(config.make_envelope(args.command, ts, args.dry_run, "SKIPPED", "SILENT_EXIT", {"reason": reason}), as_text=args.text))
            return config.EXIT_SKIPPED
    db_path = config.resolve_path(cfg, cfg["paths"]["db_path"])
    readonly_dry = bool(args.dry_run and db_path.exists())
    conn = db.connect(db_path, readonly=True) if readonly_dry else db.connect(":memory:" if args.dry_run else db_path)
    try:
        if not readonly_dry:
            db.init_db(conn)
        code, env = handlers[args.command](args, cfg, ts, sdir, conn)
    except SessionRequiredError as exc:
        code, env = config.EXIT_SESSION_REQUIRED, config.make_envelope(args.command, ts, args.dry_run, "SESSION_REQUIRED", "PROMPT_USER_LOGIN", errors=[str(exc)])
    except RateLimitError as exc:
        code, env = config.EXIT_RATE_LIMITED, config.make_envelope(args.command, ts, args.dry_run, "RATE_LIMITED", "RATE_LIMITED_ALERT", errors=[str(exc)])
    except QuoteFetchError as exc:
        code, env = config.EXIT_DEGRADED, config.make_envelope(args.command, ts, args.dry_run, "DEGRADED", "SYSTEM_ERROR", errors=[str(exc)])
    except Exception as exc:
        code, env = config.EXIT_ERROR, config.make_envelope(args.command, ts, args.dry_run, "ERROR", "SYSTEM_ERROR", errors=[str(exc)])
    finally:
        conn.close()
    print(config.format_output(env, as_text=args.text))
    return code


if __name__ == "__main__":
    sys.exit(main())
