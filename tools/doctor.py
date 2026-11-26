#!/usr/bin/env python3
"""tools/doctor.py - is Inbox Invoices AI configured and reachable right now?

    make doctor
    python3 tools/doctor.py

Runs the generic core checks (python, deps, config, .env, hotel identity, mode, llm
provider, adapters, store, knowledge) plus the checks of this agent: the agent config
rules, every mailbox, the intake choice, the supplier list, the prompt files and the
PDF reader. Exits 0 when everything passed, 1 when a FAIL line needs fixing.
Never a traceback: a config error is shown as a FAIL row like any other.
"""

from __future__ import annotations

import sys
from pathlib import Path

_TOOLS = Path(__file__).resolve().parent
for _p in (str(_TOOLS), str(_TOOLS.parent)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import bill_engine as be  # noqa: E402
import handoff as ho  # noqa: E402
import inbox_mail  # noqa: E402
from core.config import ConfigError, Settings, repo_root  # noqa: E402
from core.doctor import FAIL, PASS, WARN, Check, print_table, run_checks  # noqa: E402
from inbox_config import load_checked_settings, validate  # noqa: E402


def check_agent_config(settings: Settings) -> Check:
    try:
        validate(settings)
    except ConfigError as exc:
        return Check("agent config", FAIL, str(exc), "Fix config/agent.yaml (compare with "
                     "config/agent.example.yaml).")
    mode = settings.agent_get("autonomy.forward_bill", "draft")
    return Check("agent config", PASS, f"accounts mailbox {settings.agent_get('invoices.accounts_mailbox')},"
                 f" forward_bill: {mode}")


def check_mailbox_rows(settings: Settings) -> list[Check]:
    out = []
    for name, ok, detail in inbox_mail.check_mailboxes(settings):
        out.append(Check(f"mailbox {name}", PASS if ok else FAIL, detail,
                         "" if ok else "Fill the variables for this mailbox in .env "
                                       "(docs/integrations.md#email), or use the mock adapter."))
    return out


def check_intake(settings: Settings) -> Check:
    mode, reason = ho.intake_reason(settings)
    root = ho.handoff_dir(settings)
    if settings.agent_get("intake.mode", "auto") == "handoff" and not root.is_dir():
        return Check("intake", FAIL, f"handoff folder {ho.configured_dir(settings)} not found",
                     "Run inbox-router-ai setup, or set intake.mode: imap in config/agent.yaml.")
    return Check("intake", PASS, f"{mode} ({reason})")


def check_suppliers(settings: Settings) -> Check:
    suppliers, path, is_example = be.load_suppliers(repo_root())
    if not suppliers:
        return Check("suppliers", FAIL, "no suppliers found in knowledge/suppliers.csv",
                     "Copy knowledge/suppliers.example.csv to knowledge/suppliers.csv and list "
                     "your suppliers.")
    if is_example:
        return Check("suppliers", WARN, f"{len(suppliers)} sample suppliers (the example file)",
                     "Copy knowledge/suppliers.example.csv to knowledge/suppliers.csv and put "
                     "your own suppliers in it.")
    return Check("suppliers", PASS, f"{len(suppliers)} suppliers in {path.name}")


def check_prompts(settings: Settings) -> Check:
    need = ("prompts/gate.md", "prompts/extract.md", "prompts/schemas/gate.json",
            "prompts/schemas/extract.json")
    missing = [p for p in need if not (repo_root() / p).is_file()]
    if missing:
        return Check("prompts", FAIL, f"missing {', '.join(missing)}",
                     "These ship with the repo. Restore them from git.")
    return Check("prompts", PASS, "gate.md + extract.md + schemas present")


def check_pdf_reader(settings: Settings) -> Check:
    if be.pypdf_available():
        return Check("pdf reader", PASS, "pypdf installed")
    return Check("pdf reader", WARN, "pypdf is not installed",
                 "Run `make setup`. Without it every PDF bill goes to a person.")


def check_po_file(settings: Settings) -> Check:
    if not settings.agent_get("invoices.po_check", True):
        return Check("po list", PASS, "po_check is off")
    path = repo_root() / str(settings.agent_get("invoices.po_file", "data/imports/pos.csv"))
    if path.is_file():
        return Check("po list", PASS, f"{len(be.parse_pos(path.read_text(encoding='utf-8-sig')))} POs in {path.name}")
    return Check("po list", WARN, f"{path.relative_to(repo_root())} not found",
                 "Export your open purchase orders to this CSV (po_ref, supplier, amount, "
                 "received), or set invoices.po_check: false.")


def main() -> int:
    try:
        settings = load_checked_settings()
    except ConfigError as exc:
        checks = run_checks(None) + [Check("config", FAIL, str(exc),
                                           "Fix config/hotel.yaml or config/agent.yaml.")]
        return print_table(checks, title="Inbox Invoices AI - doctor")
    checks = run_checks(settings, extra=[check_agent_config, check_intake, check_mailbox_rows,
                                         check_suppliers, check_prompts, check_pdf_reader,
                                         check_po_file])
    return print_table(checks, title="Inbox Invoices AI - doctor")


if __name__ == "__main__":
    raise SystemExit(main())
