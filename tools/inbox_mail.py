"""tools/inbox_mail.py - mailbox plumbing shared by the Inbox Engine pack.

core already reads attachments and headers over IMAP (core/adapters/email_imap.py)
and supports one set of credentials per mailbox through ``env_prefix``. Two things
are still missing for the pack, and they live here:

1. The ``mock`` mailbox (what ``make demo`` and the tests use) ignores attachments
   and headers. ``MockInboxEmail`` reads ``fixtures/inbound/*.eml`` with the same
   parser as the IMAP adapter, so a fixture and a real message look identical.
2. A pass over several mailboxes. ``fetch_all`` returns ``(Mailbox, message)`` pairs
   and ``sender_for`` returns the adapter that sends from one mailbox.

Reading is always read-only: IMAP is selected read-only and no message is marked
read, moved or deleted. The mailbox stays the team's.
"""

from __future__ import annotations

import json
import sys
import os
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

_TOOLS = Path(__file__).resolve().parent
for _p in (str(_TOOLS), str(_TOOLS.parent)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from core.adapters import get_email
from core.adapters.base import (Attachment, AdapterError, AdapterNotConfigured,
                                EmailMessage, KEPT_HEADERS)
from core.adapters.email_imap import ImapEmail
from core.adapters.email_mock import MockEmail
from core.config import AdapterConfig, Settings, repo_root
from core.log import get_logger

log = get_logger("inbox_mail")


@dataclass
class Mailbox:
    """One mailbox the agent reads. ``env_prefix`` picks its credentials in .env."""

    name: str
    address: str
    env_prefix: str = ""

    def as_dict(self) -> dict:
        return {"name": self.name, "address": self.address}


def mailboxes(settings: Settings) -> list[Mailbox]:
    """The ``mailboxes:`` list of config/agent.yaml, or the one default mailbox."""
    raw = settings.agent_get("mailboxes", None) or []
    out = []
    for entry in raw:
        if not isinstance(entry, dict) or not entry.get("address"):
            continue
        out.append(Mailbox(name=str(entry.get("name") or entry["address"].split("@")[0]),
                           address=str(entry["address"]).strip(),
                           env_prefix=str(entry.get("env_prefix") or "")))
    if not out:
        address = str(settings.systems.email.get("mailbox", "") or settings.hotel.email)
        out.append(Mailbox(name=address.split("@")[0] or "inbox", address=address))
    return out


class InboxImapEmail(ImapEmail):
    """core's IMAP adapter plus the ``Reply-To`` header.

    core keeps nine headers (``KEPT_HEADERS``) and ``Reply-To`` is not one of them.
    Payment-fraud checks need it, so this subclass adds it to ``extra["headers"]``.
    (Core request: add ``Reply-To`` to ``KEPT_HEADERS`` and delete this subclass.)
    """

    def _parse(self, uid: str, raw: bytes, folder: str) -> EmailMessage:
        msg = super()._parse(uid, raw, folder)
        import email as _email
        from email import policy
        parsed = _email.message_from_bytes(raw, policy=policy.default)
        msg.extra.setdefault("headers", {})["Reply-To"] = str(parsed.get("Reply-To", "") or "")
        return msg


# --------------------------------------------------------------------------
# the mock mailbox with attachments and headers
# --------------------------------------------------------------------------
class MockInboxEmail(MockEmail):
    """``fixtures/inbound`` as a mailbox, with attachments, headers and threading."""

    name = "email_mock"

    def _load(self, path: Path) -> EmailMessage | None:
        if path.suffix.lower() == ".eml":
            parser = InboxImapEmail(self.settings, AdapterConfig(adapter="imap", options={}))
            return parser._parse(path.stem, path.read_bytes(), "INBOX")
        msg = super()._load(path)
        if msg is None:
            return None
        raw = msg.extra or {}
        headers = {h: "" for h in KEPT_HEADERS}
        headers.update({str(k): str(v) for k, v in (raw.get("headers") or {}).items()})
        headers["Message-ID"] = headers["Message-ID"] or msg.message_id_header
        msg.extra = {**raw, "headers": headers}
        msg.in_reply_to = headers.get("In-Reply-To", "")
        for entry in raw.get("attachments") or []:
            file_path = self.dir / str(entry.get("path", ""))
            if file_path.is_file():
                data = file_path.read_bytes()
                import hashlib
                msg.attachments.append(Attachment(
                    filename=str(entry.get("filename") or file_path.name),
                    content_type=str(entry.get("content_type") or "application/octet-stream"),
                    size_bytes=len(data), sha256=hashlib.sha256(data).hexdigest(), data=data))
        return msg


# --------------------------------------------------------------------------
# reading and sending
# --------------------------------------------------------------------------
def _assign_mock_mailbox(msg: EmailMessage, boxes: list[Mailbox]) -> Mailbox:
    wanted = {a.lower() for a in [*msg.to, *msg.cc]}
    for box in boxes:
        if box.address.lower() in wanted:
            return box
    return boxes[0]


def _credentials_present(box: Mailbox) -> bool:
    if not box.env_prefix:
        return True
    return bool(os.environ.get(f"{box.env_prefix}EMAIL_PASSWORD")
                or os.environ.get(f"{box.env_prefix}IMAP_HOST"))


def fetch_all(settings: Settings, *, limit: int = 20,
              since: str | None = None) -> list[tuple[Mailbox, EmailMessage]]:
    """Unread mail from every configured mailbox, read-only, oldest mailbox first."""
    boxes = mailboxes(settings)
    adapter = settings.systems.email.adapter
    out: list[tuple[Mailbox, EmailMessage]] = []
    if adapter == "mock":
        mock = MockInboxEmail(settings, settings.systems.email)
        for msg in mock.fetch_unread(since=since, limit=limit):
            out.append((_assign_mock_mailbox(msg, boxes), msg))
        return out
    if adapter == "imap":
        for box in boxes:
            if not _credentials_present(box):
                log.warn("mailbox skipped: its credentials are not set in .env",
                         mailbox=box.name, prefix=box.env_prefix)
                continue
            reader = InboxImapEmail.for_mailbox(settings, env_prefix=box.env_prefix,
                                                name=box.name, address=box.address)
            for msg in reader.fetch_unread(since=since, limit=limit):
                out.append((box, msg))
        return out
    reader = get_email(settings)
    for msg in reader.fetch_unread(since=since, limit=limit):
        out.append((boxes[0], msg))
    return out


def sender_for(settings: Settings, mailbox_name: str = "") -> Any:
    """The adapter that sends from one mailbox (the one the bill arrived on)."""
    adapter = settings.systems.email.adapter
    if adapter == "mock":
        return MockInboxEmail(settings, settings.systems.email)
    if adapter == "imap":
        for box in mailboxes(settings):
            if box.name == mailbox_name and _credentials_present(box):
                return InboxImapEmail.for_mailbox(settings, env_prefix=box.env_prefix,
                                                  name=box.name, address=box.address)
    return get_email(settings)


# --------------------------------------------------------------------------
# the handoff "email" block
# --------------------------------------------------------------------------
def iso_utc(value: str) -> str:
    """An RFC 2822 date (or anything parseable) as ``YYYY-MM-DDTHH:MM:SSZ``."""
    if not value:
        return ""
    try:
        from datetime import timezone
        parsed = parsedate_to_datetime(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError):
        return value


def email_block(msg: EmailMessage, language: str = "") -> dict:
    """The ``email`` object of a handoff file, built from one fetched message.

    ``body_text`` is already redacted by the adapter. Attachment rows carry no
    bytes; ``path`` is filled when the files are saved.
    """
    headers = dict((msg.extra or {}).get("headers") or {})
    auto = str(headers.get("Auto-Submitted", "") or "").strip().lower()
    return {
        "message_id_header": msg.message_id_header,
        "thread_id": msg.thread_id,
        "in_reply_to": msg.in_reply_to or headers.get("In-Reply-To", ""),
        "references": msg.references,
        "from_email": msg.from_email.lower(),
        "from_name": msg.from_name,
        "to": list(msg.to), "cc": list(msg.cc),
        "subject": msg.subject,
        "received_at": iso_utc(msg.received_at),
        "language": language,
        "body_text": msg.body_text,
        "auto_submitted": auto not in ("", "no"),
        "attachments": [a.to_dict() for a in msg.attachments],
        "extra": {"headers": headers},
    }


def check_mailboxes(settings: Settings) -> list[tuple[str, bool, str]]:
    """``(mailbox name, ok, detail)`` for doctor. Never raises."""
    rows = []
    for box in mailboxes(settings):
        if settings.systems.email.adapter == "mock":
            rows.append((box.name, True, f"{box.address} (mock: fixtures/inbound)"))
            continue
        if not _credentials_present(box):
            rows.append((box.name, False, f"{box.env_prefix}EMAIL_PASSWORD is not set in .env"))
            continue
        try:
            check = InboxImapEmail.for_mailbox(settings, env_prefix=box.env_prefix,
                                               name=box.name, address=box.address).ping()
            rows.append((box.name, check.ok, f"{box.address}: {check.detail}"))
        except (AdapterError, AdapterNotConfigured, OSError) as exc:
            rows.append((box.name, False, str(exc)[:160]))
    return rows
