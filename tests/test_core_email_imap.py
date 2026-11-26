"""Tests for the universal IMAP adapter — core.adapters.email_imap.

No network: ``imaplib.IMAP4_SSL`` is replaced by an in-memory fake mailbox.
Covers attachments, kept headers, and per-mailbox ``env_prefix`` credentials.
"""

from __future__ import annotations

import hashlib
from email.message import EmailMessage as Mime

import pytest

from core.adapters import email_imap
from core.adapters.base import (KEPT_HEADERS, AdapterConfig, AdapterNotConfigured,
                                Attachment, EmailMessage, safe_filename, save_attachments)
from core.adapters.email_imap import ImapEmail
from core.config import HotelConfig, Settings

PLAIN_VARS = ("EMAIL_ADDRESS", "EMAIL_PASSWORD", "IMAP_HOST", "IMAP_PORT", "SMTP_HOST",
              "SMTP_PORT", "EMAIL_FROM_NAME", "EMAIL_ATTACHMENT_MAX_BYTES")


class FakeImap:
    """Just enough of IMAP4_SSL: login, select, search UNSEEN, fetch RFC822."""

    mailboxes: dict[tuple[str, int], list[bytes]] = {}
    logins: list[tuple[str, int, str, str]] = []

    def __init__(self, host, port, ssl_context=None):
        self.host, self.port = host, port
        self.readonly = None

    def login(self, user, password):
        FakeImap.logins.append((self.host, self.port, user, password))
        return "OK", [b"logged in"]

    def select(self, folder, readonly=False):
        self.readonly = readonly
        msgs = FakeImap.mailboxes.get((self.host, self.port), [])
        return "OK", [str(len(msgs)).encode()]

    def search(self, charset, *criteria):
        msgs = FakeImap.mailboxes.get((self.host, self.port), [])
        return "OK", [b" ".join(str(i + 1).encode() for i in range(len(msgs)))]

    def fetch(self, uid, spec):
        assert self.readonly is True, "fetch must run on a read-only selected mailbox"
        raw = FakeImap.mailboxes[(self.host, self.port)][int(uid) - 1]
        return "OK", [(b"1 (RFC822)", raw), b")"]

    def logout(self):
        return "BYE", []


@pytest.fixture
def fake_imap(monkeypatch):
    FakeImap.mailboxes, FakeImap.logins = {}, []
    monkeypatch.setattr(email_imap.imaplib, "IMAP4_SSL", FakeImap)
    for var in PLAIN_VARS:
        monkeypatch.delenv(var, raising=False)
        monkeypatch.delenv("SALES_" + var, raising=False)
    return FakeImap


def _settings() -> Settings:
    return Settings(hotel=HotelConfig(name="Hotel Aurora"))


def _mail(subject="Rates for June", *, attachments=(), headers=None) -> bytes:
    msg = Mime()
    msg["From"] = "Dana Whitfield <dana@example.com>"
    msg["To"] = "reservations@example.com"
    msg["Subject"] = subject
    msg["Message-ID"] = "<a1b2@mail.example.com>"
    msg["Date"] = "Tue, 02 Jun 2026 08:11:40 +0000"
    for k, v in (headers or {}).items():
        msg[k] = v
    msg.set_content("Hello, do you have a room?")
    for name, ctype, data in attachments:
        maintype, subtype = ctype.split("/")
        msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=name)
    return msg.as_bytes()


def _plain_env(monkeypatch):
    monkeypatch.setenv("EMAIL_ADDRESS", "reservations@example.com")
    monkeypatch.setenv("EMAIL_PASSWORD", "app-pw")
    monkeypatch.setenv("IMAP_HOST", "imap.example.com")


# -- attachments -----------------------------------------------------------
def test_fetch_keeps_attachment_metadata_and_bytes(fake_imap, monkeypatch):
    _plain_env(monkeypatch)
    pdf = b"%PDF-1.4 fake invoice"
    fake_imap.mailboxes[("imap.example.com", 993)] = [
        _mail(attachments=[("brief.pdf", "application/pdf", pdf)])]
    [msg] = ImapEmail(_settings()).fetch_unread()
    assert msg.body_text == "Hello, do you have a room?"
    [att] = msg.attachments
    assert (att.filename, att.content_type, att.size_bytes) == ("brief.pdf", "application/pdf", len(pdf))
    assert att.sha256 == hashlib.sha256(pdf).hexdigest()
    assert att.data == pdf and att.too_large is False and att.path == ""


def test_attachment_over_cap_keeps_metadata_without_bytes(fake_imap, monkeypatch):
    _plain_env(monkeypatch)
    monkeypatch.setenv("EMAIL_ATTACHMENT_MAX_BYTES", "10")
    big = b"x" * 11
    fake_imap.mailboxes[("imap.example.com", 993)] = [
        _mail(attachments=[("big.xml", "application/xml", big)])]
    [att] = ImapEmail(_settings()).fetch_unread()[0].attachments
    assert att.too_large is True and att.data is None
    assert att.size_bytes == 11 and att.sha256 == hashlib.sha256(big).hexdigest()


def test_save_attachments_is_confined_and_skips_too_large(tmp_path):
    atts = [Attachment(filename="../../etc/passwd", data=b"a"),
            Attachment(filename="bill.pdf", data=b"b"),
            Attachment(filename="bill.pdf", data=b"c"),
            Attachment(filename="huge.pdf", data=None, too_large=True, size_bytes=99)]
    dest = tmp_path / "attachments" / "3f9a2c1b7d4e8a90"
    save_attachments(atts, dest, relative_to=tmp_path)
    assert [a.path for a in atts] == ["attachments/3f9a2c1b7d4e8a90/passwd",
                                     "attachments/3f9a2c1b7d4e8a90/bill.pdf",
                                     "attachments/3f9a2c1b7d4e8a90/bill-2.pdf", ""]
    assert sorted(p.name for p in dest.iterdir()) == ["bill-2.pdf", "bill.pdf", "passwd"]
    assert (dest / "bill-2.pdf").read_bytes() == b"c"
    assert atts[1].to_dict() == {"filename": "bill.pdf", "content_type": "application/octet-stream",
                                 "size_bytes": 0, "sha256": "",
                                 "path": "attachments/3f9a2c1b7d4e8a90/bill.pdf"}


def test_safe_filename():
    assert safe_filename("..\\..\\evil.exe") == "evil.exe"
    assert safe_filename(".bashrc") == "bashrc"
    assert safe_filename("") == "attachment"
    assert safe_filename("a b;rm -rf.pdf") == "a b_rm -rf.pdf"
    long = safe_filename("x" * 300 + ".pdf")
    assert len(long) <= 120 and long.endswith(".pdf")


# -- headers ---------------------------------------------------------------
def test_fetch_keeps_threading_and_auto_mail_headers(fake_imap, monkeypatch):
    _plain_env(monkeypatch)
    fake_imap.mailboxes[("imap.example.com", 993)] = [_mail(headers={
        "In-Reply-To": "<q1@hotel.example.com>",
        "References": "<q0@hotel.example.com> <q1@hotel.example.com>",
        "Auto-Submitted": "auto-replied", "List-Id": "<news.example.com>",
        "Precedence": "bulk"})]
    [msg] = ImapEmail(_settings()).fetch_unread()
    h = msg.extra["headers"]
    assert set(h) == set(KEPT_HEADERS)
    assert msg.in_reply_to == h["In-Reply-To"] == "<q1@hotel.example.com>"
    assert h["Message-ID"] == msg.message_id_header == "<a1b2@mail.example.com>"
    assert h["Auto-Submitted"] == "auto-replied" and h["Precedence"] == "bulk"
    assert h["List-Id"] == "<news.example.com>" and h["List-Unsubscribe"] == ""
    # existing fields unchanged
    assert msg.references == "<q0@hotel.example.com> <q1@hotel.example.com>"
    assert msg.thread_id == "<q0@hotel.example.com>"


def test_email_message_defaults_are_backward_compatible():
    msg = EmailMessage(id="1", subject="x")
    assert msg.in_reply_to == "" and msg.attachments == [] and msg.extra == {}


# -- multiple mailboxes ----------------------------------------------------
def test_default_prefix_reads_plain_variables(fake_imap, monkeypatch):
    _plain_env(monkeypatch)
    box = ImapEmail(_settings())
    assert box.env_prefix == "" and box.address == "reservations@example.com"
    fake_imap.mailboxes[("imap.example.com", 993)] = [_mail()]
    box.fetch_unread()
    assert fake_imap.logins == [("imap.example.com", 993, "reservations@example.com", "app-pw")]
    assert "mailbox" not in box.fetch_unread()[0].extra


def test_env_prefix_uses_its_own_credentials(fake_imap, monkeypatch):
    _plain_env(monkeypatch)
    monkeypatch.setenv("SALES_EMAIL_ADDRESS", "sales@example.com")
    monkeypatch.setenv("SALES_EMAIL_PASSWORD", "sales-pw")
    monkeypatch.setenv("SALES_IMAP_HOST", "imap.sales.example.com")
    monkeypatch.setenv("SALES_IMAP_PORT", "1993")
    fake_imap.mailboxes[("imap.sales.example.com", 1993)] = [_mail("Group of 20")]
    box = ImapEmail.for_mailbox(_settings(), env_prefix="SALES_", name="sales")
    [msg] = box.fetch_unread()
    assert fake_imap.logins == [("imap.sales.example.com", 1993, "sales@example.com", "sales-pw")]
    assert msg.subject == "Group of 20"
    assert msg.extra["mailbox"] == {"name": "sales", "address": "sales@example.com"}


def test_env_prefix_from_config_and_no_fallback_to_plain(fake_imap, monkeypatch):
    _plain_env(monkeypatch)
    box = ImapEmail(_settings(), AdapterConfig(adapter="imap", options={"env_prefix": "SALES_"}))
    assert box.env_prefix == "SALES_" and box.address == "" and box.imap_host == ""
    with pytest.raises(AdapterNotConfigured, match="SALES_IMAP_HOST and SALES_EMAIL_ADDRESS"):
        box.fetch_unread()
    health = box.ping()
    assert health.ok is False and "SALES_EMAIL_PASSWORD" in health.detail


def test_for_mailbox_address_fallback(fake_imap, monkeypatch):
    monkeypatch.setenv("SALES_EMAIL_PASSWORD", "sales-pw")
    monkeypatch.setenv("SALES_IMAP_HOST", "imap.example.com")
    box = ImapEmail.for_mailbox(_settings(), env_prefix="SALES_", address="sales@example.com",
                                config=AdapterConfig("imap", {"mailbox": "reservations@example.com"}))
    assert box.address == "sales@example.com"
    no_addr = ImapEmail.for_mailbox(_settings(), env_prefix="SALES_",
                                    config=AdapterConfig("imap", {"mailbox": "reservations@example.com"}))
    assert no_addr.address == ""


def test_plain_error_messages_unchanged(fake_imap, monkeypatch):
    box = ImapEmail(_settings())
    with pytest.raises(AdapterNotConfigured) as exc:
        box.fetch_unread()
    assert str(exc.value) == "email_imap: set IMAP_HOST and EMAIL_ADDRESS in .env."
    monkeypatch.setenv("IMAP_HOST", "imap.example.com")
    monkeypatch.setenv("EMAIL_ADDRESS", "r@example.com")
    with pytest.raises(AdapterNotConfigured, match="^email_imap: EMAIL_PASSWORD is not set"):
        ImapEmail(_settings()).fetch_unread()
