# Thinking Partner (Phase 1 Core)

Lean, strictly **read-only advisory** NSE **NIFTY 50 15+ DTE monthly credit spread** & **daily NSE UDiFF Bhavcopy EOD** toolkit designed to run inside **Instinct** (or any Linux/macOS cron host).

## Core Invariants (Phase 1)

- **Strictly Read-Only — Zero Orders Ever**: No order placement, modification, or cancellation code exists anywhere in the package. Human decides and executes manually in Kotak Neo.
- **Monthly NIFTY Contracts Only (`M1_MONTHLY`, `M2_MONTHLY`)**: Entries strictly require `>= 15` calendar DTE (auto-rolling from `M1_MONTHLY` to `M2_MONTHLY` below 15 DTE). Weekly contracts are never collected or traded.
- **Hard Risk & Stop Rules**: Max payoff loss per trade `<= ₹16,000` (charges excluded, `VETO_MAX_RISK_EXCEEDED`); stop-loss buyback at **`2.0×` stored `positions.entry_credit`** (`RED` `EXIT_FULL_SPREAD`); profit target `55%` (`<= 0.45×`); mandatory gamma/time exit at `DTE_cal <= 7` (`ORANGE`) / `<= 5` (`RED`).
- **Exact 6-Table SQLite WAL Database (`data/trading.db`)**: `nifty_oc_hourly`, `nifty_candles_1h`, `equity_eod`, `signals_log`, `positions`, `journal_notes`. **Zero stored indicators** — Black-76 Greeks/IV/GEX, EMAs, ATR, RSI, Spot-equivalent Futures VWAP, VIX IVP, and breadth are computed on the fly in pure Python 3.11 stdlib. Rolling 365-day retention (`tp prune`).
- **Kotak API Pacing & Missing-Price Safety**: `>= 2.5 s` file-locked pacing between calls, immediate stop on HTTP `429` (`exit 25`), retry failed quote once after `30 s` then store `NULL` + flag (missing prices are **never** `0`).
- **One-Time Daily Login & Zero Weekend/Holiday Jobs**: Trading days (Mon–Fri excluding `config/config.yaml -> market.holidays_2026`) only. User-supplied 6-digit TOTP is used once in memory and never saved; passwords/PINs never appear in chat or code.
- **No WhatsApp Sending in CLI**: `tp` outputs structured JSON (default) or plain text (`--text`) with a top-level `next_action` field for Instinct to inspect and relay.

---

## Install (Python 3.11+)

```bash
cd /path/to/thinking-partner
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
# For live Kotak Neo transport (not needed for offline fixture tests):
pip install kotak-neo-python
```

Runtime dependency: `PyYAML>=6.0` (plus `kotak-neo-python` providing `neo_api_client` for live Kotak `quotes`, `historical_data`, `scrip_master`, and `totp_login`). Set `KOTAK_CONSUMER_KEY`, `KOTAK_MOBILE`, and `KOTAK_UCC` in your shell environment (never in code, config, or chat; no MPIN required). All quant math, Black-76, SQLite, and CLI run on Python 3.11 stdlib.

Verify offline against bundled sample fixtures (`2026-04-08`, zero network calls):

```bash
tp --sample-dir tests/fixtures --as-of 2026-04-08T09:01:00+05:30 auth-verify --attempt primary
tp --sample-dir tests/fixtures --as-of 2026-04-08T09:20:00+05:30 collect-oc --slot 09:20
tp --sample-dir tests/fixtures --as-of 2026-04-08T10:15:15+05:30 collect-oc --slot 10:15
tp --sample-dir tests/fixtures --as-of 2026-04-08T11:15:15+05:30 scan-1h --slot 11:15
tp --sample-dir tests/fixtures --as-of 2026-04-08T16:45:00+05:30 ingest-eod --date 2026-04-08
```

---

## One Command Per Job

Global flags (accepted before or after the subcommand): `--config <path>`, `--as-of <ISO-IST>`, `--dry-run`, `--text`, `--json`, `--sample-dir <dir>`.

| Job | Command | Purpose |
| :--- | :--- | :--- |
| **Daily TOTP Login (`07:25`)** | `tp auth-login --totp <6-digit>` | Runs one `totp_login` attempt via `neo_api_client` (no MPIN, no retries, TOTP never saved), writes `session.json` (`0600`). |
| **Live-Quote Verify (`09:01` / `09:05`)** | `tp auth-verify --attempt primary\|fallback` | Verifies today's Kotak session returns valid non-NULL live quotes before `09:15 IST` (`fallback` runs once at `09:05` if `09:01` fails). |
| **Pre-Market Brief (`08:45`)** | `tp premarket` | Checks session status, active `M1`/`M2` monthly expiries & DTE, VIX IVP, breadth regime, open `positions`, and up to 3 `journal_notes`. |
| **OC Baseline / Close (`09:20` / `15:30:15`)** | `tp collect-oc --slot 09:20` / `tp collect-oc --eod-close` | Stores raw monthly `M1_MONTHLY`/`M2_MONTHLY` quotes (`09:20` baseline; `--eod-close` also saves `15:15–15:30` stub bar). Silent on success. |
| **Hourly Scan + Watchdog (`10:15..15:15`)** | `tp scan-1h --slot HH:15` | Collects hourly OC + closed 1H bar, runs Stage-1 15+ DTE monthly confluence & hourly Watchdog on open `positions`, logs to `signals_log`. Silence-by-default. |
| **Daily EOD Bhavcopy (`16:45`)** | `tp ingest-eod [--date YYYY-MM-DD]` | Ingests 1 official NSE UDiFF CM Bhavcopy ZIP + NIFTY/VIX closes into `equity_eod` with consecutive-day split `adj_factor` guard. |
| **Manual Trade & Journal Log** | `tp log-trade open\|close\|note ...` | Records manual spread fills (`entry_credit`, `max_payoff_loss_inr <= 16000`), closes positions with realized PnL, or adds a compact `journal_notes` lesson. |
| **Two-Phase Delivery Commit** | `tp mark-dispatched --idempotency-key <k> --status SENT\|FAILED` | Marks a `RESERVED` signal in `signals_log` as `SENT` (permanent duplicate lock) or `FAILED` (allows 1 clean retry). |
| **Weekly Retention Prune (Fri `18:15`)** | `tp prune --keep-days 365 --only-last-trading-day-of-week` | Deletes rows older than 365 days, trims active `journal_notes` to `<= 40`, and runs `PRAGMA incremental_vacuum`. |

---

## Exact Mon–Fri IST Crontab (`TZ=Asia/Kolkata`)

Zero jobs run on weekends or NSE holidays (`config/config.yaml -> market.holidays`, covering 2026 and tentative 2027 — confirm 2027 against the official NSE circular when published and append `2028:`+ as needed; every command also enforces `is_trading_day` internally and exits `10` on holidays).

```cron
TZ=Asia/Kolkata
TP=/path/to/thinking-partner/.venv/bin/tp

# 07:25 IST — Agent prompts user on WhatsApp for one-time 6-digit TOTP, then runs:
#   $TP auth-login --totp <6-digit>   (1 attempt only; no MPIN; TOTP never saved)
# 08:45 IST — Pre-market desk brief
45 8 * * 1-5 $TP premarket

# 09:01 IST (+ 09:05 single fallback) — Pre-open live-quote verification
1 9 * * 1-5 $TP auth-verify --attempt primary
5 9 * * 1-5 $TP auth-verify --attempt fallback

# 09:20 IST — Silent session baseline monthly OC snapshot
20 9 * * 1-5 $TP collect-oc --slot 09:20

# 10:15..15:15 IST (+15s candle settle buffer -> HH:15:15) — Unified hourly OC + 1H gatekeeper + hourly Watchdog
15 10,11,12,13,14,15 * * 1-5 sleep 15 && $TP scan-1h --slot $(date +\%H):15

# 15:30:15 IST — Silent closing OC + 15:15-15:30 stub bar
30 15 * * 1-5 sleep 15 && $TP collect-oc --eod-close

# 16:45 IST (+ 17:15, 18:00 idempotent retries) — 1 official NSE UDiFF CM Bhavcopy ZIP
45 16 * * 1-5 $TP ingest-eod
15 17 * * 1-5 $TP ingest-eod
0 18 * * 1-5 $TP ingest-eod

# Friday 18:15 IST (last trading day of week only; skips holidays) — Rolling 365-day SQLite cleanup
15 18 * * 1-5 $TP prune --keep-days 365 --only-last-trading-day-of-week
```

---

## JSON Envelope, Exit Codes & `next_action` Contract

Every command writes a single JSON envelope to `stdout` (or human-readable lines with `--text`):

```json
{
  "schema_version": "1.0",
  "command": "scan-1h",
  "timestamp_ist": "2026-04-08T11:15:15+05:30",
  "dry_run": false,
  "status": "OK",
  "next_action": "RELAY_SETUP_CANDIDATE",
  "idempotency_key": "scan-1h:2026-04-08:11:15:M1_MONTHLY:23800:23600",
  "data": {},
  "warnings": [],
  "errors": []
}
```

| `next_action` | Typical Exit Code | Instinct Action |
| :--- | :---: | :--- |
| `SILENT_EXIT` | `0`, `10`, `11` | Do nothing — zero WhatsApp messages, zero LLM tokens. |
| `RELAY_PREMARKET` | `0` | Format and relay the pre-market brief to WhatsApp, then call `tp mark-dispatched`. |
| `RELAY_SETUP_CANDIDATE` | `0` | Inspect Stage-1 candidate (Phase 2 adds multimodal charts + Stage-2 veto), relay if approved, then call `tp mark-dispatched`. |
| `RELAY_WATCHDOG_ALERT` | `0` | Relay urgent `ORANGE` / `RED` / `PROFIT_TARGET` / `DTE <= 7` alert to WhatsApp, then call `tp mark-dispatched`. |
| `PROMPT_USER_LOGIN` | `20` | Today's verified Kotak session is missing/expired — ask user for fresh login (1 attempt only). |
| `RATE_LIMITED_ALERT` | `25` | HTTP `429` hit — halted immediately with zero retries; notify user once. |
| `SYSTEM_ERROR` | `30`, `40` | Degraded or hard runtime failure — inspect `warnings` / `errors`. |

---

## Phase 2 Hold Note

Phase 1 intentionally delivers the **lean, verified deterministic core** only (6-table SQLite WAL, read-only Kotak adapter with 2.5 s pacing, 1-file UDiFF Bhavcopy ingest, pure-stdlib Black-76 & 15+ DTE monthly Stage-1 engine + hourly Watchdog, and `tp` CLI). **Held for Phase 2** (not included in Phase 1):
- Nifty 500 EOD momentum screener & ranking rubric (`tp eod-momentum`)
- Matplotlib/mplfinance mobile PNG chart rendering (Image 1A / 1B / Watchdog / Momentum cards)
- Stage-2 multimodal LLM veto runner & sandboxed `tp query` debate helper
