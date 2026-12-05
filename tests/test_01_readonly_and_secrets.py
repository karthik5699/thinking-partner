"""Test 01: Read-only safety lock, secret hygiene, stdlib-only check, and README audit."""
from __future__ import annotations

import ast
import json
import re
from pathlib import Path

import yaml

from thinking_partner import config

REPO = Path(__file__).resolve().parents[1]
SRC_DIR = REPO / "src" / "thinking_partner"
FORBIDDEN_ORDER_RE = re.compile(
    r"(place|modify|cancel|submit|execute|create|delete).*order|order_(place|book|modify|cancel)|/orders?\b",
    re.I,
)
FORBIDDEN_SEND_RE = re.compile(r"whatsapp|twilio|send_whatsapp|send_message", re.I)
FORBIDDEN_IMPORTS = {"numpy", "scipy", "pandas", "requests", "httpx", "typer", "click", "pyotp"}


def test_zero_order_or_whatsapp_code_and_pure_stdlib() -> None:
    py_files = sorted(SRC_DIR.glob("*.py"))
    assert len(py_files) >= 7
    for path in py_files:
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text, filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                assert not FORBIDDEN_ORDER_RE.search(node.name), f"Order symbol {node.name} in {path.name}"
                assert not FORBIDDEN_SEND_RE.search(node.name), f"WhatsApp symbol {node.name} in {path.name}"
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".")[0]
                    assert root not in FORBIDDEN_IMPORTS, f"Disallowed import {root} in {path.name}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                root = node.module.split(".")[0]
                assert root not in FORBIDDEN_IMPORTS, f"Disallowed import {root} in {path.name}"
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                if node.value.startswith(("http://", "https://", "/")):
                    assert not FORBIDDEN_ORDER_RE.search(node.value), f"Order URL {node.value} in {path.name}"
                    assert not FORBIDDEN_SEND_RE.search(node.value), f"WhatsApp URL {node.value} in {path.name}"


def test_secret_redaction_and_zero_secrets_in_config_or_fixtures() -> None:
    raw = "err token=ABC123 secret=S99 mpin=4321 password=pw1 sid=SID7 auth=BEAR9 totp=654321"
    red = config.redact_secrets(raw)
    for leaked in ("ABC123", "S99", "4321", "pw1", "SID7", "BEAR9", "654321"):
        assert leaked not in red
    env = config.make_envelope("scan-1h", config.now_ist("2026-04-08T11:15:15+05:30"), True, "ERROR", "SYSTEM_ERROR", warnings=[raw], errors=[raw])
    assert "ABC123" not in json.dumps(env) and "654321" not in json.dumps(env)

    cfg_text = (REPO / "config" / "config.yaml").read_text(encoding="utf-8")
    cfg = yaml.safe_load(cfg_text)
    assert cfg["broker"]["min_call_interval_sec"] == 2.5 and "scrip_master_urls" not in cfg["broker"]
    assert cfg["risk"]["max_payoff_loss_inr"] == 16000.0
    assert {2026, 2027} <= set(cfg["market"]["holidays"].keys())
    assert not re.search(r"(mpin|password|totp_secret|api_secret|access_token)\s*:", cfg_text, re.I)

    kotak_src = (SRC_DIR / "kotak_adapter.py").read_text(encoding="utf-8")
    assert "totp_validate" not in kotak_src and "mpin" not in kotak_src.lower()
    assert "/script-details/1.0/" not in kotak_src and "/charts/v1/" not in kotak_src

    sess = json.loads((REPO / "tests" / "fixtures" / "session.json").read_text(encoding="utf-8"))
    assert sess["session_date"] == "2026-04-08" and sess["verified"] is True
    assert not any(k in sess for k in ("token", "sid", "totp", "mpin", "password", "secret", "mobile", "ucc"))


def test_readme_covers_install_commands_and_weekday_only_cron() -> None:
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    assert "pip install -e ." in readme and "TZ=Asia/Kolkata" in readme and "next_action" in readme
    for cmd in ("auth-login", "auth-verify", "premarket", "collect-oc", "scan-1h", "ingest-eod", "log-trade", "mark-dispatched", "prune"):
        assert f"tp {cmd}" in readme or f"$TP {cmd}" in readme, f"Missing {cmd} in README"
    cron_block = re.search(r"```cron\n(.*?)\n```", readme, re.S)
    assert cron_block is not None
    cron_lines = [l.strip() for l in cron_block.group(1).splitlines() if l.strip() and not l.strip().startswith("#") and "=" not in l.split()[0]]
    assert len(cron_lines) >= 8
    for line in cron_lines:
        dow = line.split()[4]
        assert dow in ("1-5", "5"), f"Non-weekday cron line in README: {line}"
