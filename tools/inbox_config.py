"""tools/inbox_config.py - load settings and refuse unsafe agent config.

core.config cannot know this agent's rules, so they are checked here, once, at the
start of every tool. The pack rule (contract 12.9): nothing reaches a guest, a
supplier or a provider without a person's OK. For this agent the only action that
may ever be ``send`` is the forward to the hotel's OWN accounts mailbox. Any other
key under ``autonomy:`` set to ``send`` stops the agent with one readable line.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

_TOOLS = Path(__file__).resolve().parent
for _p in (str(_TOOLS), str(_TOOLS.parent)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from core.config import ConfigError, Settings, load_settings  # noqa: E402

ALLOWED_SEND = {"forward_bill"}
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def validate(settings: Settings) -> None:
    """Raise :class:`ConfigError` (one line) when config/agent.yaml is unsafe or unusable."""
    autonomy = settings.agent_get("autonomy", {}) or {}
    if not isinstance(autonomy, dict):
        raise ConfigError("autonomy in config/agent.yaml must be a mapping such as "
                          "`forward_bill: draft`")
    for action, value in autonomy.items():
        value = str(value).lower()
        if value not in ("draft", "send"):
            raise ConfigError(f"autonomy.{action} must be draft or send (got '{value}')")
        if value == "send" and action not in ALLOWED_SEND:
            raise ConfigError(
                f"autonomy.{action} cannot be send: nothing reaches a supplier or a guest "
                f"without a person's OK. Set it to draft in config/agent.yaml.")
    mode = str(settings.agent_get("intake.mode", "auto"))
    if mode not in ("auto", "handoff", "imap"):
        raise ConfigError(f"intake.mode must be auto, handoff or imap (got '{mode}')")
    try:
        gate = float(settings.agent_get("intake.gate_confidence", 0.8))
    except (TypeError, ValueError):
        raise ConfigError("intake.gate_confidence must be a number between 0 and 1") from None
    if not 0.0 <= gate <= 1.0:
        raise ConfigError(f"intake.gate_confidence must be between 0 and 1 (got {gate})")
    accounts = str(settings.agent_get("invoices.accounts_mailbox", "") or "")
    if not _EMAIL.match(accounts):
        raise ConfigError("invoices.accounts_mailbox in config/agent.yaml must be your own "
                          "accounts email address, for example accounts@example.com")
    for key in ("urgent_within_days", "po_tolerance_pct", "po_tolerance_amount"):
        try:
            float(settings.agent_get(f"invoices.{key}", 0))
        except (TypeError, ValueError):
            raise ConfigError(f"invoices.{key} must be a number") from None


def load_checked_settings(**kwargs) -> Settings:
    """``core.config.load_settings`` plus :func:`validate`."""
    settings = load_settings(**kwargs)
    validate(settings)
    return settings
