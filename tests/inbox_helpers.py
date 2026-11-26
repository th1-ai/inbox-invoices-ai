"""Shared builders for the agent tests. Not a test module."""

from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(REPO_ROOT), str(REPO_ROOT / "tools")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import inbox_mail  # noqa: E402
import pipeline  # noqa: E402
from inbox_config import load_checked_settings  # noqa: E402

DAY = date(2026, 6, 3)


def imap_demo_settings(**overrides):
    """Demo settings (mock provider, shadow, mock adapters) forced to imap intake with no
    handoff folder, so a test never depends on a router."""
    settings = load_checked_settings(demo=True)
    settings.agent["intake"] = {**settings.agent.get("intake", {}), "mode": "imap"}
    settings.agent["handoff"] = {**settings.agent.get("handoff", {}), "dir": "no-handoff-folder"}
    for key, value in overrides.items():
        settings.agent[key] = value
    return settings


def live_settings(forward_bill: str = "draft", mode: str = "live"):
    """Live mode on mock adapters and the mock model (sends go to data/exports/sent_email.jsonl)."""
    settings = load_checked_settings(provider="mock", mode=mode)
    settings.agent["intake"] = {**settings.agent.get("intake", {}), "mode": "imap"}
    settings.agent["handoff"] = {**settings.agent.get("handoff", {}), "dir": "no-handoff-folder"}
    settings.agent.setdefault("autonomy", {})["forward_bill"] = forward_bill
    return settings


def fixture_inbound(settings, stem: str):
    for box, msg in inbox_mail.fetch_all(settings, limit=100):
        if msg.id == stem:
            return pipeline.from_message(settings, box, msg)
    raise KeyError(stem)


def run_fixture(settings, store, stem: str, *, provider: str = "mock", today=DAY):
    return pipeline.process(settings, store, fixture_inbound(settings, stem),
                            provider=provider, today=today)


def new_store(settings, tmp_path, name: str = "t.db"):
    return pipeline.open_store(settings, path=tmp_path / name)
