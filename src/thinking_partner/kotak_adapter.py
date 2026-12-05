"""Strictly read-only Kotak Neo adapter via neo_api_client SDK (2.5s pacing, 429 stop, 30s single retry)."""
from __future__ import annotations
import csv, io, json, os, re, time, urllib.error, urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Sequence
from thinking_partner.config import IST, file_lock, resolve_path

_EPOCH_1980 = 315532800
_MONTHS = {"JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6, "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12}
_MONTHLY_SYM = re.compile(r"^NIFTY(\d{2})([A-Z]{3})(\d+)(CE|PE)$")
_MONTHLY_FUT = re.compile(r"^NIFTY(\d{2})([A-Z]{3})FUT$")


class SessionRequiredError(RuntimeError): pass
class RateLimitError(RuntimeError): pass
class QuoteFetchError(RuntimeError): pass


def _pos_price(val: Any) -> float | None:
    if val is None or val == "": return None
    try: f = float(val)
    except (TypeError, ValueError): return None
    return f if f > 0.0 and f == f else None


def _norm_ts(raw: Any) -> str:
    s = str(raw).strip()
    if len(s) >= 5 and s[-5] in ("+", "-") and s[-4:].isdigit():
        s = f"{s[:-2]}:{s[-2:]}"
    dt = datetime.fromisoformat(s)
    return (dt.replace(tzinfo=IST) if dt.tzinfo is None else dt.astimezone(IST)).isoformat(timespec="seconds")


def load_session(session_file: Path | str, today_str: str, require_verified: bool = False) -> dict[str, Any]:
    path = Path(session_file)
    if not path.exists(): raise SessionRequiredError("Daily broker session missing.")
    try: data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc: raise SessionRequiredError("Daily broker session unreadable.") from exc
    if not isinstance(data, dict) or data.get("session_date") != today_str:
        raise SessionRequiredError("Daily broker session stale or missing for today.")
    if require_verified and not data.get("verified", False):
        raise SessionRequiredError("Daily broker session not verified with live quotes.")
    return data


def _write_session(session_file: Path, payload: dict[str, Any]) -> None:
    session_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = session_file.with_suffix(".tmp")
    fd = os.open(str(tmp), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    try: os.write(fd, json.dumps(payload, indent=2).encode("utf-8"))
    finally: os.close(fd)
    os.chmod(tmp, 0o600)
    os.replace(tmp, session_file)


def mark_session_verified(session_file: Path | str, verified: bool, ts_ist: str) -> dict[str, Any]:
    path = Path(session_file)
    if not path.exists(): raise SessionRequiredError("Cannot verify missing session file.")
    data = json.loads(path.read_text(encoding="utf-8"))
    data["verified"], data["verified_at_ist"] = bool(verified), ts_ist
    _write_session(path, data)
    return data


def _make_sdk_client(cfg: dict[str, Any], session: dict[str, Any] | None = None, require_consumer_key: bool = True) -> Any:
    ckey = os.environ.get("KOTAK_CONSUMER_KEY") or (session or {}).get("consumer_key")
    if require_consumer_key and not ckey:
        raise SessionRequiredError("KOTAK_CONSUMER_KEY not set in environment.")
    try: from neo_api_client import NeoAPI
    except ImportError as exc: raise QuoteFetchError("neo_api_client SDK not installed.") from exc
    return NeoAPI(environment=cfg.get("broker", {}).get("environment", "prod"), consumer_key=ckey)


def totp_login_once(cfg: dict[str, Any], session_file: Path | str, totp: str, ts_ist: datetime, sdk_client: Any = None) -> dict[str, Any]:
    code = (totp or "").strip()
    if not re.fullmatch(r"\d{6}", code):
        raise SessionRequiredError("Invalid 6-digit TOTP format.")
    mobile, ucc = os.environ.get("KOTAK_MOBILE", "").strip(), os.environ.get("KOTAK_UCC", "").strip()
    if not mobile or not ucc:
        raise SessionRequiredError("KOTAK_MOBILE and KOTAK_UCC must be set in environment.")
    client = sdk_client or _make_sdk_client(cfg, require_consumer_key=True)
    try:
        resp = client.totp_login(mobile_number=mobile, ucc=ucc, totp=code)
    except Exception as exc:
        raise SessionRequiredError("Kotak totp_login failed (single attempt; no retries).") from exc
    if isinstance(resp, dict) and (str(resp.get("status", "")).lower() == "error" or resp.get("error") or resp.get("errMsg")):
        raise SessionRequiredError("Kotak totp_login rejected (single attempt; no retries).")
    payload = {"session_date": ts_ist.date().isoformat(), "logged_in_at_ist": ts_ist.isoformat(timespec="seconds"), "verified": False, "auth_mode": "totp_login_only"}
    _write_session(Path(session_file), payload)
    return payload


def _decode_expiry(raw_val: Any, trd_sym: str) -> date | None:
    s = "" if raw_val is None else str(raw_val).strip()
    if s in ("", "-1", "0"): return None
    if re.match(r"^\d{4}-\d{2}-\d{2}$", s): return date.fromisoformat(s)
    epoch = int(float(s))
    dt = datetime.fromtimestamp(epoch + _EPOCH_1980 if epoch < 1_500_000_000 else epoch, IST).date()
    m = _MONTHLY_SYM.match(trd_sym) or _MONTHLY_FUT.match(trd_sym)
    if m and (dt.year % 100 != int(m.group(1)) or dt.month != _MONTHS[m.group(2)]):
        alt = datetime.fromtimestamp(epoch, IST).date()
        if alt.year % 100 == int(m.group(1)) and alt.month == _MONTHS[m.group(2)]: return alt
    return dt


def _default_http_get(url: str, headers: dict[str, str], timeout: float) -> tuple[int, bytes]:
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=timeout) as resp:
            return int(resp.status), resp.read()
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read() if exc.fp else b""


class KotakAdapter:
    """Strictly read-only SDK market-data adapter with 2.5s pacing and 429 hard stop."""

    def __init__(self, cfg: dict[str, Any], sample_dir: Path | str | None = None, sdk_client: Any = None, http_fn: Callable[[str, dict[str, str], float], tuple[int, bytes]] | None = None, sleep_fn: Callable[[float], None] = time.sleep, monotonic_fn: Callable[[], float] = time.monotonic) -> None:
        b = cfg.get("broker", {})
        self.cfg, self.sample_dir, self._sdk_client = cfg, Path(sample_dir) if sample_dir else None, sdk_client
        self._http_fn, self._sleep, self._monotonic = http_fn or _default_http_get, sleep_fn, monotonic_fn
        self.min_interval = float(b.get("min_call_interval_sec", 2.5))
        self.batch_size = int(b.get("max_quotes_per_batch", 50))
        self.retry_delay = float(b.get("quote_retry_delay_sec", 30.0))
        self.max_retries = int(b.get("quote_max_retries", 1))
        self.timeout = float(b.get("http_timeout_sec", 10.0))
        self.locks_dir = resolve_path(cfg, cfg.get("paths", {}).get("locks_dir", "data/locks"))
        self.session_file = resolve_path(cfg, b.get("session_file", "data/session.json"))
        self.oi_unit_mode = "units"

    def _pace(self) -> None:
        self.locks_dir.mkdir(parents=True, exist_ok=True)
        ts_file = self.locks_dir / "kotak_last_call.ts"
        with file_lock(self.locks_dir / "kotak_pacing.lock", non_blocking=False):
            now = self._monotonic()
            if ts_file.exists():
                try:
                    last = float(ts_file.read_text(encoding="utf-8").strip())
                    if last <= now and (wait := self.min_interval - (now - last)) > 0:
                        self._sleep(wait); now = self._monotonic()
                except ValueError: pass
            ts_file.write_text(f"{now:.6f}", encoding="utf-8")

    def _http_get(self, url: str) -> bytes:
        self._pace()
        try: code, body = self._http_fn(url, {"User-Agent": "thinking-partner/0.1"}, self.timeout)
        except Exception as exc: raise QuoteFetchError(f"HTTP error: {exc}") from exc
        if code == 429: raise RateLimitError("HTTP 429 rate limit received; stopping immediately.")
        if code in (401, 403): raise SessionRequiredError(f"Broker session unauthorized (HTTP {code}).")
        if code >= 400: raise QuoteFetchError(f"HTTP {code} from broker CSV URL.")
        return body

    def _call_sdk(self, method_name: str, session: dict[str, Any] | None = None, **kwargs: Any) -> Any:
        client = self._sdk_client or _make_sdk_client(self.cfg, session=session, require_consumer_key=True)
        self._sdk_client = client
        self._pace()
        try:
            res = getattr(client, method_name)(**kwargs)
        except Exception as exc:
            msg = str(exc).lower()
            if "429" in msg or "rate limit" in msg or "too many" in msg:
                raise RateLimitError("HTTP 429 rate limit from Kotak SDK; stopping immediately.") from exc
            if "401" in msg or "403" in msg or "unauthor" in msg:
                raise SessionRequiredError("Kotak SDK unauthorized.") from exc
            raise QuoteFetchError(f"Kotak SDK {method_name} error: {exc}") from exc
        if isinstance(res, dict):
            code, err = int(res.get("code") or res.get("status_code") or 0), str(res.get("error") or res.get("errMsg") or res.get("message") or "").lower()
            if code == 429 or "429" in err or "rate limit" in err or "too many" in err:
                raise RateLimitError("HTTP 429 rate limit from Kotak SDK; stopping immediately.")
            if code in (401, 403) or "unauthor" in err:
                raise SessionRequiredError(f"Kotak SDK unauthorized (code={code}).")
        return res

    def verify_oi_unit_mode(self, raw_ois: Sequence[int], lot_size: int) -> str:
        nz = [int(x) for x in raw_ois if x and int(x) > 0]
        if len(nz) >= 5 and lot_size > 1:
            self.oi_unit_mode = "units" if sum(x % lot_size == 0 for x in nz) / len(nz) >= 0.90 else "contracts"
        return self.oi_unit_mode

    @staticmethod
    def _extract_csv_url(res: Any, segment: str) -> str:
        if isinstance(res, str) and res.startswith("http"): return res
        if isinstance(res, dict):
            for k in ("url", "file_path", "filePath", "data"):
                if isinstance(res.get(k), str) and res[k].startswith("http"): return res[k]
            for p in res.get("filesPaths") or []:
                if isinstance(p, str) and segment in p: return p
        raise QuoteFetchError(f"Unexpected scrip_master response for {segment}.")

    def _read_segment_csv(self, segment: str, session: dict[str, Any] | None) -> str:
        if self.sample_dir:
            split_p = self.sample_dir / f"scrip_master_{segment}.csv"
            if split_p.exists(): return split_p.read_text(encoding="utf-8")
            legacy = self.sample_dir / "scrip_master.csv"
            if legacy.exists(): return legacy.read_text(encoding="utf-8")
            raise QuoteFetchError(f"Missing fixture {split_p.name}")
        url = self._extract_csv_url(self._call_sdk("scrip_master", session=session, exchange_segment=segment), segment)
        return self._http_get(url).decode("utf-8", errors="replace")

    def fetch_scrip_master(self, trade_date: date, session: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        cm_text, fo_text = self._read_segment_csv("nse_cm", session), self._read_segment_csv("nse_fo", session)
        idxs, futs, opts = [], [], []
        for raw in csv.DictReader(io.StringIO(cm_text)):
            r = {k.strip().rstrip(";"): (v.strip() if v else "") for k, v in raw.items() if k}
            sym, trd = r.get("pSymbolName") or r.get("symbol") or "", r.get("pTrdSymbol") or r.get("trading_symbol") or ""
            tok = r.get("pSymbol") or r.get("instrument_token") or trd
            if sym.lower() == "nifty 50" or trd in ("Nifty 50", "NIFTY_SPOT"):
                idxs.append({"canonical_id": "NIFTY_SPOT", "broker_token": tok or "Nifty 50", "segment": "nse_cm", "trading_symbol": trd or "Nifty 50", "instrument_type": "INDEX", "lot_size": 1})
            elif sym.lower() == "india vix" or trd in ("India VIX", "INDIA_VIX"):
                idxs.append({"canonical_id": "INDIA_VIX", "broker_token": tok or "India VIX", "segment": "nse_cm", "trading_symbol": trd or "India VIX", "instrument_type": "INDEX", "lot_size": 1})
        for raw in csv.DictReader(io.StringIO(fo_text)):
            r = {k.strip().rstrip(";"): (v.strip() if v else "") for k, v in raw.items() if k}
            sym, trd = r.get("pSymbolName") or r.get("symbol") or "", r.get("pTrdSymbol") or r.get("trading_symbol") or ""
            inst, tok = r.get("pInstType") or r.get("instrument_type") or "", r.get("pSymbol") or r.get("instrument_token") or trd
            seg, lot = r.get("pExchSeg") or r.get("exchange_segment") or "nse_fo", int(float(r.get("lLotSize") or r.get("lot_size") or 65))
            if sym == "NIFTY" and inst in ("FUTIDX", "OPTIDX"):
                exp = _decode_expiry(r.get("lExpiryDate") or r.get("expiry_date"), trd)
                if not exp or exp < trade_date: continue
                if inst == "FUTIDX":
                    futs.append({"broker_token": tok, "segment": seg, "trading_symbol": trd, "instrument_type": "FUTIDX", "expiry_date": exp.isoformat(), "lot_size": lot})
                else:
                    raw_k = float(r.get("dStrikePrice") or r.get("strike") or 0)
                    strike, ot = (raw_k / 100.0 if raw_k > 100_000 else raw_k), (r.get("pOptionType") or r.get("opt_type") or trd[-2:])
                    if strike > 0 and ot in ("CE", "PE"):
                        opts.append({"broker_token": tok, "segment": seg, "trading_symbol": trd, "instrument_type": "OPTIDX", "expiry_date": exp.isoformat(), "strike": strike, "opt_type": ot, "lot_size": lot})
        futs.sort(key=lambda x: x["expiry_date"])
        out, fut_exps = list(idxs), []
        for idx_i, f in enumerate(futs[:2]):
            f["canonical_id"] = "NIFTY_FUT_NEAR" if idx_i == 0 else "NIFTY_FUT_NEXT"
            fut_exps.append(f["expiry_date"]); out.append(f)
        monthly = fut_exps if len(fut_exps) >= 2 else sorted({o["expiry_date"] for o in opts if _MONTHLY_SYM.match(o["trading_symbol"])})[:2]
        exp_map = {e: ("M1_MONTHLY" if i == 0 else "M2_MONTHLY") for i, e in enumerate(monthly[:2])}
        for o in opts:
            if o["expiry_date"] in exp_map:
                o["expiry_label"], o["canonical_id"] = exp_map[o["expiry_date"]], f"NIFTY:{o['expiry_date']}:{int(o['strike'])}:{o['opt_type']}"
                out.append(o)
        return out

    def get_active_monthly_expiries(self, scrip_rows: list[dict[str, Any]], as_of_date: date | datetime) -> list[dict[str, Any]]:
        as_dt = as_of_date if isinstance(as_of_date, datetime) else datetime(as_of_date.year, as_of_date.month, as_of_date.day, 9, 15, tzinfo=IST)
        seen: dict[str, dict[str, Any]] = {}
        for r in scrip_rows:
            lbl = r.get("expiry_label")
            if lbl in ("M1_MONTHLY", "M2_MONTHLY") and lbl not in seen:
                ed = date.fromisoformat(r["expiry_date"])
                dte = max((datetime(ed.year, ed.month, ed.day, 15, 30, tzinfo=IST) - as_dt).total_seconds(), 60.0) / 86400.0
                seen[lbl] = {"expiry_label": lbl, "expiry_date": r["expiry_date"], "lot_size": int(r["lot_size"]), "dte_cal": round(dte, 4)}
        return sorted(seen.values(), key=lambda x: x["expiry_date"])

    def _norm_quote(self, inst: dict[str, Any], raw: dict[str, Any] | None) -> tuple[dict[str, Any], str | None]:
        cid, lot = inst["canonical_id"], int(inst.get("lot_size") or 1)
        if not raw: return {"canonical_id": cid, "ltp": None, "bid": None, "ask": None, "volume": 0, "oi_qty": 0, "oi_contracts": 0, "lot_size": lot, "quote_status": "QUOTE_FAILED"}, f"QUOTE_FAILED:{cid}"
        depth = raw.get("depth") if isinstance(raw.get("depth"), dict) else {}
        bid_r = raw.get("bid", depth.get("buy", [{}])[0].get("price") if depth.get("buy") else None)
        ask_r = raw.get("ask", depth.get("sell", [{}])[0].get("price") if depth.get("sell") else None)
        ltp, bid, ask = _pos_price(raw.get("ltp")), _pos_price(bid_r), _pos_price(ask_r)
        missing = ltp is None or (inst.get("instrument_type") == "OPTIDX" and (bid is None or ask is None))
        raw_oi = int(float(raw.get("open_int", raw.get("oi_qty", raw.get("open_interest", raw.get("oi", 0)))) or 0))
        oi_qty = raw_oi * lot if self.oi_unit_mode == "contracts" and lot > 1 and "oi_qty" not in raw else raw_oi
        oi_c = int(raw["oi_contracts"]) if "oi_contracts" in raw else (oi_qty // lot if lot > 1 else oi_qty)
        qstatus = "MISSING_PRICE" if missing and raw.get("quote_status", "OK") == "OK" else raw.get("quote_status", "OK")
        return {"canonical_id": cid, "ltp": ltp, "bid": bid, "ask": ask, "volume": int(float(raw.get("volume", raw.get("last_volume", 0)) or 0)), "oi_qty": oi_qty, "oi_contracts": oi_c, "lot_size": lot, "quote_status": qstatus}, (f"{qstatus}:{cid}" if qstatus != "OK" else None)

    def fetch_quotes(self, instruments: Sequence[dict[str, Any]], slot_hint: str | None = None, session: dict[str, Any] | None = None) -> tuple[dict[str, dict[str, Any]], list[str]]:
        quotes, warnings = {}, []
        if self.sample_dir:
            slug = (slot_hint or "").replace(":", "")
            cand = ([self.sample_dir / f"quotes_{slug}.json"] if slug else []) + [self.sample_dir / "quotes.json"]
            fpath = next((p for p in cand if p.exists()), None) or (sorted(self.sample_dir.glob("quotes_*.json"))[-1:] or [None])[0]
            raw_obj = json.loads(fpath.read_text(encoding="utf-8")) if fpath else {}
            by_key = raw_obj if isinstance(raw_obj, dict) else {r.get("canonical_id") or r.get("trading_symbol"): r for r in raw_obj}
            for inst in instruments:
                q, w = self._norm_quote(inst, by_key.get(inst["canonical_id"]) or by_key.get(inst.get("trading_symbol")) or by_key.get(inst.get("broker_token")))
                quotes[inst["canonical_id"]] = q
                if w: warnings.append(w)
            return quotes, warnings
        for i in range(0, len(instruments), self.batch_size):
            pending = list(instruments[i : i + self.batch_size])
            for attempt in range(self.max_retries + 1):
                tokens = [{"instrument_token": str(x["broker_token"]), "exchange_segment": x.get("segment", "nse_fo")} for x in pending]
                try: payload = self._call_sdk("quotes", session=session, instrument_tokens=tokens, quote_type="all")
                except (RateLimitError, SessionRequiredError): raise
                except QuoteFetchError: payload = None
                rows = payload.get("message", payload.get("data", [])) if isinstance(payload, dict) else (payload or [])
                by_tok = {str(it.get("exchange_token") or it.get("display_symbol") or it.get("instrument_token") or ""): it for it in rows if isinstance(it, dict)}
                retry_list = []
                for inst in pending:
                    q, _ = self._norm_quote(inst, by_tok.get(str(inst["broker_token"])) or by_tok.get(str(inst.get("trading_symbol", ""))))
                    quotes[inst["canonical_id"]] = q
                    if q["quote_status"] != "OK": retry_list.append(inst)
                if not retry_list or attempt >= self.max_retries:
                    warnings.extend(f"{quotes[x['canonical_id']]['quote_status']}:{x['canonical_id']}" for x in retry_list); break
                self._sleep(self.retry_delay); pending = retry_list
        return quotes, warnings

    def fetch_1h_candles(self, as_of_dt: datetime, session: dict[str, Any] | None = None, fut_near_token: str | None = None, spot_token: str = "Nifty 50") -> list[dict[str, Any]]:
        if self.sample_dir:
            raw = json.loads((self.sample_dir / "candles_1h.json").read_text(encoding="utf-8"))
            rows = raw if isinstance(raw, list) else raw.get("candles", [c for v in raw.values() if isinstance(v, list) for c in v])
            cutoff = as_of_dt.isoformat(timespec="seconds")
            return [{**c, "open": (o := _pos_price(c.get("open"))), "high": (h := _pos_price(c.get("high"))), "low": (l := _pos_price(c.get("low"))), "close": (cl := _pos_price(c.get("close"))), "quality": "MISSING_PRICE" if None in (o, h, l, cl) else c.get("quality", "OK")} for c in rows if str(c.get("candle_close_ts_ist", "")) <= cutoff]
        from_d, to_d, out = (as_of_dt.date() - timedelta(days=10)).isoformat(), as_of_dt.date().isoformat(), []
        targets = [("NIFTY_SPOT", f"nse_cm|{spot_token}")] + ([("NIFTY_FUT_NEAR", f"nse_fo|{fut_near_token}")] if fut_near_token else [])
        for ikey, neosym in targets:
            resp = self._call_sdk("historical_data", session=session, neosymbol=neosym, interval="60min", from_date=from_d, to_date=to_d)
            candles = resp.get("data", {}).get("candles", resp.get("candles", [])) if isinstance(resp, dict) else (resp or [])
            for row in candles:
                if isinstance(row, (list, tuple)) and len(row) >= 6:
                    open_ts = _norm_ts(row[0])
                    dt_open = datetime.fromisoformat(open_ts)
                    stub = int(dt_open.hour == 15 and dt_open.minute == 15)
                    dur = 15 if stub else 60
                    close_ts = (dt_open + timedelta(minutes=dur)).isoformat(timespec="seconds")
                    o, h, l, cl = _pos_price(row[1]), _pos_price(row[2]), _pos_price(row[3]), _pos_price(row[4])
                    out.append({"instrument_key": ikey, "candle_open_ts_ist": open_ts, "candle_close_ts_ist": close_ts, "trade_date": open_ts[:10], "duration_min": dur, "is_stub": stub, "open": o, "high": h, "low": l, "close": cl, "volume": int(float(row[5] or 0)), "oi_qty": int(float(row[6])) if len(row) > 6 and row[6] is not None else None, "source": "broker_60m", "quality": "MISSING_PRICE" if None in (o, h, l, cl) else "OK"})
        return out
