"""Universal mailbox adapter: IMAP to read, SMTP to send.

Works with any mail provider that speaks IMAP and SMTP, which is all of them.
No API keys, no OAuth app to register, no vendor lock-in. This is the adapter to
start with unless you specifically need Gmail labels.

``.env``::

    EMAIL_ADDRESS=reservations@example.com
    EMAIL_PASSWORD=                 # an APP password, never the account password
    IMAP_HOST=imap.example.com
    IMAP_PORT=993
    SMTP_HOST=smtp.example.com
    SMTP_PORT=587                   # 587 = STARTTLS, 465 = implicit TLS
    EMAIL_FROM_NAME=Hotel Aurora

**Use an app-specific password.** Google, Microsoft and Fastmail all issue them.
Two-factor stays on and the password can be revoked without touching the account.

**Threading is done properly.** A reply carries ``In-Reply-To`` and ``References``
built from the message it answers, so it lands inside the guest's existing thread
rather than starting a new one. Getting this wrong is the single most common way
an email agent looks broken to a guest.

Every message body is redacted on ingestion (:mod:`core.redact`) before it is
stored or shown to a model.

**Attachments** come back on ``EmailMessage.attachments`` as
:class:`core.adapters.base.Attachment` (filename, content type, size, sha256 and
the bytes in memory, up to ``attachment_max_bytes``, default 15 MB per file).
Nothing is written to disk until the caller runs
``core.adapters.base.save_attachments(msg.attachments, dest_dir)``. Nothing is
ever executed or unpacked.

**Headers** ``Message-ID``, ``In-Reply-To``, ``References``, ``Auto-Submitted``,
``List-Id``, ``List-Unsubscribe``, ``Precedence``, ``X-Autoreply`` and
``X-Autorespond`` are kept on ``msg.extra["headers"]``; ``msg.in_reply_to`` holds
the first.

**Several mailboxes.** Give each one an ``env_prefix`` and its own variables::

    SALES_EMAIL_ADDRESS=sales@example.com
    SALES_EMAIL_PASSWORD=...
    SALES_IMAP_HOST=imap.example.com   # ... SALES_SMTP_HOST, SALES_IMAP_PORT, etc.

    box = ImapEmail.for_mailbox(settings, env_prefix="SALES_", name="sales")

An empty prefix (the default) reads the plain variables above, unchanged. A
prefixed mailbox never falls back to the plain variables.
"""

from __future__ import annotations

import email
import imaplib
import smtplib
import ssl
from datetime import datetime, timezone
from email import policy
from email.message import EmailMessage as MimeMessage
from email.utils import formataddr, formatdate, getaddresses, make_msgid, parseaddr
from pathlib import Path
from typing import Any

from core.adapters.base import (ATTACHMENT_MAX_BYTES, KEPT_HEADERS, AdapterConfig,
                                AdapterNotConfigured, Attachment, Email, EmailMessage,
                                HealthCheck, guarded_write)
from core.redact import redact


def _md_to_html(text: str) -> str:
    """Minimal markdown-ish to HTML: paragraphs and line breaks only."""
    paragraphs = [p.strip() for p in (text or "").strip().split("\n\n") if p.strip()]
    return "\n".join("<p>" + p.replace("\n", "<br>\n") + "</p>" for p in paragraphs)


class ImapEmail(Email):
    """IMAP read + SMTP send. Works with any provider."""

    status, name = "universal", "email_imap"

    def __init__(self, settings: Any, config: Any = None,
                 env_prefix: str | None = None) -> None:
        super().__init__(settings, config)
        # env_prefix: keyword wins, then systems.email.env_prefix, else "" (plain vars).
        prefix = env_prefix if env_prefix is not None else self.opt("env_prefix", "")
        self.env_prefix = str(prefix or "")
        self.address = str(self.opt("mailbox", "", env=self._var("EMAIL_ADDRESS")))
        self.imap_host = str(self.opt("imap_host", "", env=self._var("IMAP_HOST")))
        self.imap_port = int(self.opt("imap_port", 993, env=self._var("IMAP_PORT")) or 993)
        self.smtp_host = str(self.opt("smtp_host", "", env=self._var("SMTP_HOST")))
        self.smtp_port = int(self.opt("smtp_port", 587, env=self._var("SMTP_PORT")) or 587)
        self.from_name = str(self.opt("from_name", settings.hotel.name,
                                      env=self._var("EMAIL_FROM_NAME")))
        self.signature_file = self.opt("signature_file", "")
        self.attachment_max_bytes = int(
            self.opt("attachment_max_bytes", ATTACHMENT_MAX_BYTES,
                     env=self._var("EMAIL_ATTACHMENT_MAX_BYTES")) or ATTACHMENT_MAX_BYTES)
        self.mailbox_name = str(self.opt("mailbox_name", ""))

    @classmethod
    def for_mailbox(cls, settings: Any, env_prefix: str = "", name: str = "",
                    address: str = "", config: Any = None) -> "ImapEmail":
        """One adapter per mailbox. ``address`` (from ``mailboxes:`` in agent.yaml)
        is used only when ``<prefix>EMAIL_ADDRESS`` is not set."""
        base = config if config is not None else getattr(
            getattr(settings, "systems", None), "email", None)
        opts = dict(getattr(base, "options", None) or {})
        if env_prefix:
            opts.pop("mailbox", None)      # never borrow the default mailbox's address
        if address:
            opts["mailbox"] = address
        if name:
            opts["mailbox_name"] = name
        return cls(settings, AdapterConfig(adapter="imap", options=opts),
                   env_prefix=env_prefix)

    def _var(self, name: str) -> str:
        """The environment variable name for this mailbox (``<env_prefix><name>``)."""
        return f"{self.env_prefix}{name}"

    # -- connections ------------------------------------------------------
    def _password(self) -> str:
        import os
        var = self._var("EMAIL_PASSWORD")
        password = os.environ.get(var, "")
        if not password:
            raise AdapterNotConfigured(
                f"email_imap: {var} is not set. Create an app-specific password "
                "with your mail provider and put it in .env (never your login password).")
        return password

    def _imap(self) -> imaplib.IMAP4_SSL:
        if not (self.imap_host and self.address):
            raise AdapterNotConfigured(
                f"email_imap: set {self._var('IMAP_HOST')} and "
                f"{self._var('EMAIL_ADDRESS')} in .env.")
        conn = imaplib.IMAP4_SSL(self.imap_host, self.imap_port,
                                 ssl_context=ssl.create_default_context())
        conn.login(self.address, self._password())
        return conn

    def _smtp(self) -> smtplib.SMTP:
        if not self.smtp_host:
            raise AdapterNotConfigured(f"email_imap: set {self._var('SMTP_HOST')} in .env.")
        context = ssl.create_default_context()
        if self.smtp_port == 465:
            server: smtplib.SMTP = smtplib.SMTP_SSL(self.smtp_host, self.smtp_port,
                                                    context=context, timeout=30)
        else:
            server = smtplib.SMTP(self.smtp_host, self.smtp_port, timeout=30)
            server.starttls(context=context)
        server.login(self.address, self._password())
        return server

    # -- introspection ----------------------------------------------------
    def ping(self) -> HealthCheck:
        import os
        missing = [self._var(v) for v in ("EMAIL_ADDRESS", "EMAIL_PASSWORD", "IMAP_HOST")
                   if not os.environ.get(self._var(v)) and not self.opt(v.lower())]
        if missing:
            return HealthCheck(False, self.name, f"missing {', '.join(missing)}",
                               "Fill them in .env (docs/integrations.md#email), or set "
                               "systems.email.adapter: mock while you set it up.")
        try:
            conn = self._imap()
            status, data = conn.select("INBOX", readonly=True)
            conn.logout()
        except (imaplib.IMAP4.error, OSError, AdapterNotConfigured) as exc:
            return HealthCheck(False, self.name, f"IMAP login failed: {exc}"[:200],
                               "Check the host, the address and that you used an "
                               "app-specific password.")
        count = int(data[0]) if status == "OK" and data and data[0] else 0
        return HealthCheck(True, self.name, f"INBOX reachable, {count} messages")

    def capabilities(self) -> set[str]:
        return {"fetch_unread", "fetch_thread", "send", "mark_read"}

    # -- reads ------------------------------------------------------------
    def _attachments(self, parsed: Any) -> list[Attachment]:
        """Every non-container part with a filename or ``attachment`` disposition.

        Bytes are decoded in memory only; parts over the cap keep metadata with
        ``data = None``. Body text/HTML parts without a filename are not included.
        """
        import hashlib
        out: list[Attachment] = []
        for part in parsed.walk():
            if part.is_multipart():
                continue
            filename = part.get_filename()
            if not filename and part.get_content_disposition() != "attachment":
                continue
            try:
                payload = part.get_payload(decode=True)
            except Exception:  # malformed transfer encoding: keep it listed
                payload = None
            payload = payload if isinstance(payload, (bytes, bytearray)) else b""
            payload = bytes(payload)
            size = len(payload)
            too_large = size > self.attachment_max_bytes
            out.append(Attachment(
                filename=str(filename or ""), content_type=part.get_content_type(),
                size_bytes=size, sha256=hashlib.sha256(payload).hexdigest(),
                data=None if too_large else payload, too_large=too_large))
        return out

    @staticmethod
    def _headers(parsed: Any) -> dict[str, str]:
        return {h: str(parsed.get(h, "") or "") for h in KEPT_HEADERS}

    def _parse(self, uid: str, raw: bytes, folder: str) -> EmailMessage:
        parsed = email.message_from_bytes(raw, policy=policy.default)
        text, html = "", ""
        if parsed.is_multipart():
            for part in parsed.walk():
                ctype = part.get_content_type()
                if ctype == "text/plain" and not text:
                    text = part.get_content()
                elif ctype == "text/html" and not html:
                    html = part.get_content()
        else:
            body = parsed.get_content()
            if parsed.get_content_type() == "text/html":
                html = body
            else:
                text = body
        name, addr = parseaddr(str(parsed.get("From", "")))
        headers = self._headers(parsed)
        extra: dict[str, Any] = {"headers": headers}
        if self.mailbox_name or self.env_prefix:
            extra["mailbox"] = {"name": self.mailbox_name, "address": self.address}
        return EmailMessage(
            id=uid, thread_id=str(parsed.get("References", "") or
                                  parsed.get("Message-ID", uid)).split()[0],
            message_id_header=str(parsed.get("Message-ID", "")),
            references=str(parsed.get("References", "")),
            from_email=addr, from_name=name,
            to=[a for _, a in getaddresses([str(parsed.get("To", ""))]) if a],
            cc=[a for _, a in getaddresses([str(parsed.get("Cc", ""))]) if a],
            subject=str(parsed.get("Subject", "")),
            body_text=redact(text.strip()) or "", body_html=redact(html.strip()) or "",
            received_at=str(parsed.get("Date", "")), folder=folder, extra=extra,
            in_reply_to=headers["In-Reply-To"], attachments=self._attachments(parsed))

    def fetch_unread(self, since: str | None = None, folder: str = "INBOX",
                     limit: int = 50) -> list[EmailMessage]:
        """Unseen messages, optionally only those after ``since`` (``YYYY-MM-DD``).

        IMAP ``SINCE`` is day-granular, so always pair this with
        ``store.already_processed()`` to skip what you handled yesterday.
        """
        conn = self._imap()
        try:
            conn.select(folder, readonly=True)
            criteria = ["UNSEEN"]
            if since:
                try:
                    day = datetime.fromisoformat(since[:19].replace("Z", ""))
                    criteria += ["SINCE", day.strftime("%d-%b-%Y")]
                except ValueError:
                    pass
            status, data = conn.search(None, *criteria)
            if status != "OK" or not data or not data[0]:
                return []
            uids = data[0].split()[-limit:]
            out = []
            for uid in uids:
                status, payload = conn.fetch(uid, "(RFC822)")
                if status != "OK" or not payload or not isinstance(payload[0], tuple):
                    continue
                out.append(self._parse(uid.decode(), payload[0][1], folder))
            return out
        finally:
            try:
                conn.logout()
            except OSError:
                pass

    def fetch_thread(self, thread_id: str) -> list[EmailMessage]:
        """Everything whose References or Message-ID mentions ``thread_id``."""
        conn = self._imap()
        try:
            conn.select("INBOX", readonly=True)
            status, data = conn.search(None, "HEADER", "References", thread_id)
            uids = data[0].split() if status == "OK" and data and data[0] else []
            out = []
            for uid in uids[-50:]:
                status, payload = conn.fetch(uid, "(RFC822)")
                if status == "OK" and payload and isinstance(payload[0], tuple):
                    out.append(self._parse(uid.decode(), payload[0][1], "INBOX"))
            return out
        finally:
            try:
                conn.logout()
            except OSError:
                pass

    # -- writes -----------------------------------------------------------
    @guarded_write("send_email")
    def send(self, to: str | list[str], subject: str, body_md: str,
             reply_to_message_id: str | None = None, cc: list[str] | None = None,
             attachments: list[str] | None = None) -> dict:
        """Send a multipart text+HTML message, threaded when replying.

        ``reply_to_message_id`` is the ``Message-ID`` header of the message being
        answered (not the IMAP uid). Pass it and the reply threads correctly.
        """
        recipients = [to] if isinstance(to, str) else list(to)
        text_body = self.with_signature(body_md)

        msg = MimeMessage()
        msg["From"] = formataddr((self.from_name, self.address))
        msg["To"] = ", ".join(recipients)
        if cc:
            msg["Cc"] = ", ".join(cc)
        msg["Subject"] = subject
        msg["Date"] = formatdate(localtime=True)
        msg["Message-ID"] = make_msgid(domain=self.address.split("@")[-1] or "example.com")
        if reply_to_message_id:
            msg["In-Reply-To"] = reply_to_message_id
            msg["References"] = reply_to_message_id
        msg.set_content(text_body)
        msg.add_alternative(_md_to_html(text_body), subtype="html")

        for path_str in attachments or []:
            path = Path(path_str)
            if not path.exists():
                continue
            msg.add_attachment(path.read_bytes(), maintype="application",
                               subtype="octet-stream", filename=path.name)

        server = self._smtp()
        try:
            server.send_message(msg, to_addrs=recipients + list(cc or []))
        finally:
            server.quit()
        return {"ok": True, "message_id": msg["Message-ID"],
                "sent_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}

    @guarded_write("email_write")
    def mark_read(self, message_id: str) -> dict:
        conn = self._imap()
        try:
            conn.select("INBOX")
            conn.store(message_id.encode(), "+FLAGS", "\\Seen")
        finally:
            try:
                conn.logout()
            except OSError:
                pass
        return {"ok": True, "message_id": message_id}
