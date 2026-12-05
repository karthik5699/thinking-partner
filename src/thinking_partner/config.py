"""Single-config loader, IST clock/holiday gate, locks, and JSON/text formatting."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterator
from zoneinfo import ZoneInfo

import yaml

IST = ZoneInfo("Asia/Kolkata")
EXIT_OK = 0
EXIT_SKIPPED = 10
EXIT_LOCKED = 11
EXIT_SESSION_REQUIRED = 20
EXIT_RATE_LIMITED = 25
EXIT_DEGRADED = 30
EXIT_ERROR = 40
_SECRET_PAT = re.compile(r"(token|secret|mpin|password|sid|auth|totp|consumer_key|mobile_number|mobile|ucc)=([^\s,&'\"]+)", re.I)


def find_config_path(config_path: str | Path | None = None) -> Path:
    if config_path:
        return Path(config_path).expanduser().resolve()
    env_p = os.environ.get("TP_CONFIG")
    if env_p:
        return Path(env_p).expanduser().resolve()
    cwd_p = Path.cwd() / "config" / "config.yaml"
    if cwd_p.exists():
        return cwd_p.resolve()
    return (Path(__file__).resolve().parents[2] / "config" / "config.yaml").resolve()


def load_config(config_path: str | Path | None = None) -> dict[str, Any]:
    cfg_file = find_config_path(config_path)
    with cfg_file.open("r", encoding="utf-8") as fh:
        cfg: dict[str, Any] = yaml.safe_load(fh) or {}
    root_dir = cfg_file.parent.parent if cfg_file.parent.name == "config" else cfg_file.parent
    cfg["_root_dir"] = str(root_dir)
    cfg["_config_path"] = str(cfg_file)
    return cfg


def resolve_path(cfg: dict[str, Any], rel_or_abs: str | Path) -> Path:
    p = Path(rel_or_abs).expanduser()
    return p if p.is_absolute() else (Path(cfg["_root_dir"]) / p)


def now_ist(as_of: str | None = None) -> datetime:
    if not as_of:
        return datetime.now(IST)
    dt = datetime.fromisoformat(as_of)
    return dt.replace(tzinfo=IST) if dt.tzinfo is None else dt.astimezone(IST)


def _holiday_set(cfg: dict[str, Any]) -> tuple[set[str], set[int] | None]:
    mkt = cfg.get("market", {})
    raw = mkt.get("holidays", mkt.get("holidays_2026", []))
    if isinstance(raw, dict):
        years = {int(y) for y in raw}
        dates = {str(d) for vals in raw.values() for d in (vals or [])}
        return dates, years
    return {str(d) for d in (raw or [])}, None


def holiday_calendar_warning(day: date, cfg: dict[str, Any]) -> str | None:
    _, years = _holiday_set(cfg)
    if years is not None and day.year not in years:
        return f"HOLIDAY_CALENDAR_MISSING_YEAR:{day.year}"
    return None


def is_trading_day(day: date, cfg: dict[str, Any]) -> tuple[bool, str]:
    if day.weekday() >= 5:
        return False, "WEEKEND"
    holidays, _ = _holiday_set(cfg)
    if day.isoformat() in holidays:
        return False, "NSE_HOLIDAY"
    return True, "TRADING_DAY"


def prev_trading_day(day: date, cfg: dict[str, Any]) -> date:
    cur = day - timedelta(days=1)
    while not is_trading_day(cur, cfg)[0]:
        cur -= timedelta(days=1)
    return cur


def is_last_trading_day_of_week(day: date, cfg: dict[str, Any]) -> bool:
    if not is_trading_day(day, cfg)[0]:
        return False
    nxt = day + timedelta(days=1)
    while nxt.weekday() < 5:
        if is_trading_day(nxt, cfg)[0]:
            return False
        nxt += timedelta(days=1)
    return True


def redact_secrets(text: str) -> str:
    return _SECRET_PAT.sub(r"\1=[REDACTED]", str(text))


def make_envelope(
    command: str,
    ts_ist: datetime,
    dry_run: bool,
    status: str,
    next_action: str,
    data: dict[str, Any] | None = None,
    idempotency_key: str | None = None,
    warnings: list[str] | None = None,
    errors: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "command": command,
        "timestamp_ist": ts_ist.isoformat(timespec="seconds"),
        "dry_run": dry_run,
        "status": status,
        "next_action": next_action,
        "idempotency_key": idempotency_key,
        "data": data or {},
        "warnings": [redact_secrets(w) for w in (warnings or [])],
        "errors": [redact_secrets(e) for e in (errors or [])],
    }


def format_output(envelope: dict[str, Any], as_text: bool = False) -> str:
    if not as_text:
        return json.dumps(envelope, indent=2, default=str)
    lines = [
        f"[{envelope['status']}] tp {envelope['command']} @ {envelope['timestamp_ist']} (dry_run={envelope['dry_run']})",
        f"next_action: {envelope['next_action']}",
    ]
    if envelope.get("idempotency_key"):
        lines.append(f"idempotency_key: {envelope['idempotency_key']}")
    if envelope.get("data"):
        lines.append(f"data: {json.dumps(envelope['data'], default=str)}")
    for w in envelope.get("warnings", []):
        lines.append(f"WARN: {w}")
    for e in envelope.get("errors", []):
        lines.append(f"ERR: {e}")
    return "\n".join(lines)


@contextlib.contextmanager
def file_lock(lock_path: Path, non_blocking: bool = True) -> Iterator[bool]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    flags = fcntl.LOCK_EX | (fcntl.LOCK_NB if non_blocking else 0)
    acquired = False
    try:
        try:
            fcntl.flock(fd, flags)
            acquired = True
        except BlockingIOError:
            acquired = False
        yield acquired
    finally:
        if acquired:
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
