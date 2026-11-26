"""tools/pipeline.py - one email in, one decision out.

Wires the rules in ``bill_engine`` to the store, the mailbox and the model:

    intake -> (imap only: prefilter, supplier rule, LLM gate, claim) -> read
           -> supplier -> fraud -> duplicate -> LLM extract (if needed)
           -> PO flags -> urgency -> forward draft -> bills row

The two model calls are ``gate`` and ``extract`` (prompts/). Everything else is a
rule. Each stage result is cached on the item under a key that starts with ``_``,
so a retry after an ``interactive`` pause resumes at the missing stage.
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

_TOOLS = Path(__file__).resolve().parent
for _p in (str(_TOOLS), str(_TOOLS.parent)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import bill_engine as be  # noqa: E402
import handoff as ho  # noqa: E402
import inbox_mail  # noqa: E402
from core.adapters import get_sheets  # noqa: E402
from core.adapters.base import Attachment, save_attachments  # noqa: E402
from core.config import Settings, repo_root  # noqa: E402
from core.i18n import detect_language  # noqa: E402
from core.llm import LLMSchemaError, complete  # noqa: E402
from core.log import get_logger  # noqa: E402
from core.review import WriteBlocked, assert_write_allowed, resolve_autonomy  # noqa: E402
from core.store import Item, Store  # noqa: E402
from core.templates import build_prompt  # noqa: E402

log = get_logger("pipeline")

AGENT_CODE = ho.AGENT_CODE
SLUG = ho.SLUG
INVOICE_INTENTS = ("supplier_invoice", "supplier_statement", "payment_reminder")
INTENT_FOR = {"invoice": "supplier_invoice", "credit_note": "supplier_invoice",
              "statement": "supplier_statement", "reminder": "payment_reminder"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS bills (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id TEXT, supplier TEXT, supplier_tax_id TEXT, invoice_number TEXT,
    doc_type TEXT, invoice_date TEXT, due_date TEXT, total REAL, currency TEXT,
    po_ref TEXT, department TEXT, gl_code TEXT, urgent INTEGER NOT NULL DEFAULT 0,
    flags_json TEXT, status TEXT NOT NULL DEFAULT 'new', duplicate_of INTEGER,
    created_at TEXT, updated_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_bills_supplier_number ON bills (supplier, invoice_number)
    WHERE invoice_number IS NOT NULL AND doc_type IN ('invoice', 'credit_note')
      AND status NOT IN ('duplicate', 'skipped');
CREATE INDEX IF NOT EXISTS ix_bills_item ON bills (item_id);
CREATE TABLE IF NOT EXISTS bill_files (
    bill_id INTEGER, filename TEXT, content_type TEXT, sha256 TEXT UNIQUE, path TEXT
);
"""


def schemas() -> dict[str, dict]:
    base = repo_root() / "prompts" / "schemas"
    return {name: json.loads((base / f"{name}.json").read_text(encoding="utf-8"))
            for name in ("gate", "extract")}


def open_store(settings: Settings, path: Path | str | None = None) -> Store:
    store = Store(settings, path=path)
    store.migrate(SCHEMA)
    return store


# --------------------------------------------------------------------------
# the inbound email, whichever way it arrived
# --------------------------------------------------------------------------
@dataclass
class Inbound:
    email: dict
    mailbox: dict
    dedup_key: str
    intake: str                                  # "imap" | "handoff"
    files: list[Attachment] = field(default_factory=list)
    path_base: Path = field(default_factory=Path)  # what attachment paths are relative to
    handoff: ho.Handoff | None = None
    route: dict = field(default_factory=dict)
    adapter_id: str = ""


def from_message(settings: Settings, mailbox: inbox_mail.Mailbox, msg: Any) -> Inbound:
    key = ho.dedup_key(msg, mailbox.address)
    language = detect_language(msg.body_text, settings=settings).lang
    return Inbound(email=inbox_mail.email_block(msg, language), mailbox=mailbox.as_dict(),
                   dedup_key=key, intake="imap", files=list(msg.attachments),
                   path_base=repo_root(), adapter_id=str(msg.id))


def from_handoff(settings: Settings, handoff: ho.Handoff) -> Inbound:
    files = []
    for row in handoff.email.get("attachments") or []:
        data = None
        rel = str(row.get("path", ""))
        if rel and (handoff.root / rel).is_file():
            data = (handoff.root / rel).read_bytes()
        files.append(Attachment(filename=str(row.get("filename", "")),
                                content_type=str(row.get("content_type", "")),
                                size_bytes=int(row.get("size_bytes") or 0),
                                sha256=str(row.get("sha256", "")), data=data, path=rel,
                                too_large=bool(row.get("path") == "" and not data)))
    return Inbound(email=dict(handoff.email), mailbox=dict(handoff.mailbox),
                   dedup_key=handoff.dedup_key, intake="handoff", files=files,
                   path_base=handoff.root, handoff=handoff, route=dict(handoff.route),
                   adapter_id=handoff.handoff_id)


def persist_files(settings: Settings, inbound: Inbound) -> None:
    """Save attachment bytes (imap intake only; handoff files already live in the folder).
    Nothing is written on --dry-run. Files are written 0600 and never opened or run."""
    if settings.dry_run or inbound.intake != "imap":
        return
    dest = repo_root() / "data" / "attachments" / inbound.dedup_key
    if any(a.path for a in inbound.files):
        return
    save_attachments(inbound.files, dest, relative_to=repo_root())
    inbound.email["attachments"] = [a.to_dict() for a in inbound.files]


def fixture_id(settings: Settings, provider: str | None, inbound: Inbound) -> str:
    """Mock answers are keyed by the Message-ID local part (readable); everything else by dedup key."""
    name = provider or settings.llm.provider
    if name == "mock":
        local = str(inbound.email.get("message_id_header", "")).strip("<>").split("@")[0]
        cleaned = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in local)
        if cleaned:
            return cleaned
    return inbound.dedup_key


# --------------------------------------------------------------------------
# outcome
# --------------------------------------------------------------------------
@dataclass
class Outcome:
    item: Item
    did_work: bool = True
    summary: str = ""
    bill_id: int | None = None


def result_for(item: Item, summary: str = "") -> dict:
    """The handoff ``result`` object for an item's current state (contract 12.5)."""
    status = item.review_status
    outcome = {"pending_review": "drafted", "approved": "drafted", "edited": "drafted",
               "dispatched": "drafted", "sending": "drafted", "needs_human": "needs_human",
               "sent": "sent", "auto_sent": "sent", "failed": "failed",
               "skipped": "skipped", "rejected": "skipped", "stale": "skipped"}.get(status, "drafted")
    text = summary or (item.draft or {}).get("summary", "") or (item.payload or {}).get(
        "_summary", "") or f"item is {status}"
    return {"outcome": outcome, "item_id": item.id, "review_status": status,
            "summary": text[:300], "quote_id": ""}


def _own_addresses(settings: Settings) -> list[str]:
    boxes = [b.address for b in inbox_mail.mailboxes(settings)]
    accounts = str(settings.agent_get("invoices.accounts_mailbox", ""))
    return boxes + ([accounts] if accounts else [])


def _set_cache(store: Store, item: Item, key: str, value: Any) -> Item:
    payload = {**(item.payload or {}), key: value}
    return store.set_fields(item.id, payload=payload) or item


def _skip(store: Store, item: Item, reason: str, intent: str | None = None,
          confidence: float | None = None) -> Outcome:
    item = _set_cache(store, item, "_summary", reason)
    store.set_fields(item.id, intent=intent, confidence=confidence)
    item = store.transition(item.id, "skipped", actor="agent", detail={"reason": reason})
    return Outcome(item, True, reason)


# --------------------------------------------------------------------------
# stage 1: the gate (imap intake only)
# --------------------------------------------------------------------------
def _gate(settings: Settings, store: Store, item: Item, inbound: Inbound,
          suppliers: list[be.Supplier], provider: str | None) -> tuple[Item, dict]:
    """Prefilter, then the supplier rule, then the model. The answer is cached on the item."""
    cache = (item.payload or {}).get("_gate_cache")
    if cache:
        return item, cache
    email = inbound.email
    words = list(settings.agent_get("invoices.invoice_words", []) or ["invoice", "bill"])
    ota = list(settings.agent_get("ota.sender_domains", []) or [])
    ignore, why = be.prefilter(email, _own_addresses(settings), ota,
                               known_thread=ho.is_known_thread(email, settings))
    if ignore:
        cache = {"is_mine": False, "intent": "other", "confidence": 1.0, "needs_person": False,
                 "reasons": [why], "decided_by": "prefilter"}
    else:
        hit, rule = be.supplier_rule(email, suppliers, words)
        if hit:
            cache = {"is_mine": True, "intent": "supplier_invoice", "confidence": 1.0,
                     "needs_person": False, "reasons": [rule], "decided_by": "rule"}
        else:
            prompt = build_prompt(
                "gate", settings=settings, fixture_id=fixture_id(settings, provider, inbound),
                item={"from": email.get("from_email"), "from_name": email.get("from_name"),
                      "subject": email.get("subject"), "body": str(email.get("body_text", ""))[:3000],
                      "attachments": [a.filename for a in inbound.files]})
            result = complete("gate", prompt, schemas()["gate"], settings=settings,
                              provider=provider, store=store, item_id=item.id,
                              effort="low", fixture_id=prompt.fixture_id)
            cache = {**(result.data or {}), "decided_by": "llm"}
    return _set_cache(store, item, "_gate_cache", cache), cache


# --------------------------------------------------------------------------
# stage 2: read the bill
# --------------------------------------------------------------------------
def read_sources(inbound: Inbound, dayfirst: bool = False) -> dict:
    """Text and fields from the body, PDFs and e-invoices. No model call."""
    texts: list[tuple[str, str]] = []
    einv: dict | None = None
    unreadable: list[str] = []
    for att in inbound.files:
        name, ctype = att.filename, (att.content_type or "").lower()
        lower = name.lower()
        if att.data is None:
            unreadable.append(f"{name} (not saved: too large or missing)")
        elif lower.endswith(".xml") or "xml" in ctype:
            parsed = be.parse_einvoice(att.data)
            if parsed:
                einv = einv or parsed
                texts.append((name, parsed["text"]))
                if parsed.get("bank_last4"):
                    texts.append((name, f"[ACCOUNT REDACTED ****{parsed['bank_last4']}]"))
        elif lower.endswith(".pdf") or "pdf" in ctype:
            text = be.pdf_text(att.data)
            if text:
                texts.append((name, be.clean_text(text)))
            else:
                unreadable.append(name)
        elif lower.endswith((".txt", ".csv")):
            texts.append((name, be.clean_text(att.data.decode("utf-8", errors="replace"))))
        elif ctype.startswith("image/"):
            unreadable.append(name)
    body = be.clean_text(str(inbound.email.get("body_text", "")))
    subject = str(inbound.email.get("subject", ""))
    doc_type, explicit = be.detect_doc_type(subject, [t for _, t in texts] + [body])
    if einv and einv.get("doc_type"):
        doc_type, explicit = einv["doc_type"], True
    fields: dict[str, Any] = {}
    sources = ([{k: v for k, v in einv.items() if k not in ("text", "kind", "doc_type")}]
               if einv else [])
    sources += [be.labelled_fields(t, dayfirst) for _, t in texts] + [be.labelled_fields(body, dayfirst)]
    for source in sources:
        for key, value in source.items():
            if value not in (None, "") and fields.get(key) in (None, ""):
                fields[key] = value
    if fields.pop("_negative", False) and doc_type == "invoice" and not explicit:
        doc_type, explicit = "credit_note", True
    fields.pop("_negative", None)
    return {"texts": texts, "body": body, "fields": fields, "doc_type": doc_type,
            "explicit": explicit, "unreadable": unreadable, "einvoice": einv is not None}


def _extract(settings: Settings, store: Store, item: Item, inbound: Inbound, read: dict,
             provider: str | None) -> tuple[Item, dict]:
    cached = (item.payload or {}).get("_extract_cache")
    if cached:
        return item, cached
    text = "\n\n".join([read["body"], *[f"[{n}]\n{t}" for n, t in read["texts"]]])[:6000]
    prompt = build_prompt("extract", settings=settings,
                          fixture_id=fixture_id(settings, provider, inbound),
                          item={"from": inbound.email.get("from_email"),
                                "subject": inbound.email.get("subject"), "text": text})
    result = complete("extract", prompt, schemas()["extract"], settings=settings,
                      provider=provider, store=store, item_id=item.id, effort="low",
                      fixture_id=prompt.fixture_id)
    data = result.data or {}
    return _set_cache(store, item, "_extract_cache", data), data


# --------------------------------------------------------------------------
# lookups against the store
# --------------------------------------------------------------------------
def _bill_by_hash(store: Store, hashes: list[str]) -> int | None:
    for h in [x for x in hashes if x]:
        row = store.db.execute(
            "SELECT b.id FROM bill_files f JOIN bills b ON b.id = f.bill_id "
            "WHERE f.sha256=? AND b.status NOT IN ('duplicate','skipped') LIMIT 1", (h,)).fetchone()
        if row:
            return int(row["id"])
    return None


def _bill_by_number(store: Store, supplier: str, number: str | None, doc_type: str) -> int | None:
    if not number or doc_type not in ("invoice", "credit_note"):
        return None
    row = store.db.execute(
        "SELECT id FROM bills WHERE supplier=? AND invoice_number=? "
        "AND doc_type IN ('invoice','credit_note') AND status NOT IN ('duplicate','skipped') "
        "LIMIT 1", (supplier, number)).fetchone()
    return int(row["id"]) if row else None


def load_pos(settings: Settings) -> dict[str, dict] | None:
    """The PO list, or None when the file is missing. In the demo: the shipped sample."""
    rel = str(settings.agent_get("invoices.po_file", "data/imports/pos.csv"))
    path = repo_root() / rel
    if settings.demo:
        path = repo_root() / "fixtures" / "imports" / "pos.csv"
    if not path.is_file():
        return None
    return be.parse_pos(path.read_text(encoding="utf-8-sig"))


# --------------------------------------------------------------------------
# the bills table
# --------------------------------------------------------------------------
def _now_iso() -> str:
    from core.store import utcnow
    return utcnow()


def save_bill(store: Store, item: Item, bill: be.Bill, supplier_tax_id: str, status: str,
              files: list[Attachment], duplicate_of: int | None = None) -> int:
    """Insert (or update, on a retry) the ``bills`` row and its ``bill_files`` rows."""
    import sqlite3
    now = _now_iso()
    number = bill.invoice_number or None
    values = (bill.supplier, supplier_tax_id or None, number, bill.doc_type,
              bill.invoice_date or None, bill.due_date or None, bill.total, bill.currency,
              bill.po_ref or None, bill.department or None, bill.gl_code or None,
              1 if bill.urgent else 0, json.dumps(bill.flags), status, duplicate_of, now)
    row = store.db.execute("SELECT id FROM bills WHERE item_id=?", (item.id,)).fetchone()
    try:
        if row:
            bill_id = int(row["id"])
            store.db.execute(
                "UPDATE bills SET supplier=?, supplier_tax_id=?, invoice_number=?, doc_type=?, "
                "invoice_date=?, due_date=?, total=?, currency=?, po_ref=?, department=?, "
                "gl_code=?, urgent=?, flags_json=?, status=?, duplicate_of=?, updated_at=? "
                "WHERE id=?", (*values, bill_id))
        else:
            cur = store.db.execute(
                "INSERT INTO bills (supplier, supplier_tax_id, invoice_number, doc_type, "
                "invoice_date, due_date, total, currency, po_ref, department, gl_code, urgent, "
                "flags_json, status, duplicate_of, updated_at, item_id, created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (*values, item.id, now))
            bill_id = int(cur.lastrowid)
    except sqlite3.IntegrityError:
        # a racing pass inserted the same (supplier, number) first: this one is the duplicate
        first = _bill_by_number(store, bill.supplier, number, bill.doc_type)
        return save_bill(store, item, bill, supplier_tax_id, "duplicate", files, first)
    if status != "duplicate":
        for att in files:
            if att.sha256:
                store.db.execute(
                    "INSERT OR IGNORE INTO bill_files (bill_id, filename, content_type, sha256, "
                    "path) VALUES (?,?,?,?,?)",
                    (bill_id, att.filename, att.content_type, att.sha256, att.path))
    return bill_id


def set_bill_status(store: Store, bill_id: int | None, status: str) -> None:
    if bill_id:
        store.db.execute("UPDATE bills SET status=?, updated_at=? WHERE id=?",
                         (status, _now_iso(), bill_id))


# --------------------------------------------------------------------------
# the main entry: one email
# --------------------------------------------------------------------------
_UNSET: Any = object()


def process(settings: Settings, store: Store, inbound: Inbound, *, provider: str | None = None,
            today: date | None = None, suppliers: list[be.Supplier] | None = None,
            pos: Any = _UNSET) -> Outcome:
    """Read one email and queue a decision. Idempotent: an item that is already past
    ``new`` is returned untouched. A model call that has to wait (``interactive``)
    raises ``LLMPendingInteractive`` out of here; the item stays ``new`` with its
    finished stages cached, and the next pass resumes at the missing stage."""
    existing = store.get_by_external("email", inbound.dedup_key)
    if existing is not None and existing.review_status != "new":
        return Outcome(existing, False, (existing.payload or {}).get("_summary", ""))
    if suppliers is None:
        suppliers = be.load_suppliers(repo_root())[0]
    email = inbound.email
    payload = {"email": email, "mailbox": inbound.mailbox, "dedup_key": inbound.dedup_key,
               "intake": inbound.intake, "route": inbound.route,
               "handoff_id": inbound.handoff.handoff_id if inbound.handoff else ""}
    item = store.upsert_item("email", inbound.dedup_key, kind="bill_forward", payload=payload)
    person: list[str] = []

    # -- stage 1: intake decision --------------------------------------------------------
    gate_conf: float | None = None
    if inbound.intake == "imap":
        item, gate = _gate(settings, store, item, inbound, suppliers, provider)
        gate_conf = float(gate.get("confidence", 0.0))
        threshold = float(settings.agent_get("intake.gate_confidence", 0.8))
        if not gate.get("is_mine") or gate.get("intent") == "other" or gate_conf < threshold:
            why = "; ".join(gate.get("reasons") or []) or "not a supplier bill"
            return _skip(store, item, f"not a bill ({gate.get('decided_by')}): {why}",
                         gate.get("intent"), gate_conf)
        if not ho.claim_email(inbound.dedup_key, SLUG, "", settings):
            return _skip(store, item, "claimed by another agent")
        if gate.get("needs_person"):
            person += list(gate.get("reasons") or ["the gate asked for a person to look"])
    else:
        gate_conf = float(inbound.route.get("confidence", 1.0) or 1.0)
        if inbound.route.get("needs_person"):
            person += list(inbound.route.get("reasons") or ["the router asked for a person"])
    persist_files(settings, inbound)
    payload["email"] = inbound.email
    item = store.upsert_item("email", inbound.dedup_key, kind="bill_forward", payload=payload)

    # -- stage 2: read, supplier, fraud, early duplicate ----------------------------------
    dayfirst = settings.hotel.default_language != "en"
    read = read_sources(inbound, dayfirst)
    fields, doc_type = dict(read["fields"]), read["doc_type"]
    texts = [t for _, t in read["texts"]]
    supplier, how = be.match_supplier(suppliers, str(email.get("from_email", "")),
                                      fields.get("supplier_name") or "",
                                      fields.get("supplier_tax_id") or "",
                                      str(email.get("from_name", "")))
    signals = be.fraud_signals(email, supplier, how, texts)
    hashes = [a.sha256 for a in inbound.files]
    if not signals and not person:
        first = _bill_by_hash(store, hashes)
        if first:
            return _record_duplicate(store, item, inbound, fields, doc_type, supplier, first)

    # -- stage 3: the model fills what the rules could not read -----------------------------
    unreadable = bool(read["unreadable"])
    cannot_read = ""
    if not signals and be.needs_extract(doc_type, fields):
        if unreadable and not read["texts"] and not fields.get("invoice_number") \
                and fields.get("total") is None:
            cannot_read = "could not read the attachment"
        else:
            try:
                item, data = _extract(settings, store, item, inbound, read, provider)
                fields = be.merge_extract(fields, data, read["explicit"])
                doc_type = fields.get("doc_type") or doc_type
                supplier, how = be.match_supplier(suppliers, str(email.get("from_email", "")),
                                                  fields.get("supplier_name") or "",
                                                  fields.get("supplier_tax_id") or "",
                                                  str(email.get("from_name", "")))
                signals = be.fraud_signals(email, supplier, how, texts,
                                           bool(fields.get("bank_change_language")))
            except LLMSchemaError as exc:
                store.set_fields(item.id, error=str(exc)[:300])
                cannot_read = "could not read the bill (the model answer did not fit the schema)"
        if not cannot_read and doc_type in ("invoice", "credit_note") and (
                not fields.get("invoice_number") or fields.get("total") is None):
            missing = "invoice number" if not fields.get("invoice_number") else "total"
            cannot_read = f"could not read the bill: {missing} not found"

    # -- stage 4: decide ------------------------------------------------------------------
    reasons: list[str] = []
    if signals:
        reasons.append("possible payment fraud: bank details differ")
    if supplier is None:
        reasons.append("unknown supplier")
    if cannot_read:
        reasons.append(cannot_read)
    reasons += person
    currency = str(fields.get("currency") or settings.hotel.currency)
    name = supplier.name if supplier else (fields.get("supplier_name")
                                           or email.get("from_name") or email.get("from_email") or "")
    bill = be.Bill(
        supplier=str(name), doc_type=doc_type, invoice_number=str(fields.get("invoice_number") or ""),
        invoice_date=str(fields.get("invoice_date") or ""), due_date=str(fields.get("due_date") or ""),
        total=fields.get("total"), currency=currency,
        department=supplier.department if supplier else "", gl_code=supplier.gl_code if supplier else "",
        approver=supplier.approver_email if supplier else "", po_ref=str(fields.get("po_ref") or ""),
        held=bool(reasons), held_reasons=list(reasons))
    today_d = be.today_for(settings, today)
    bill.urgent, bill.urgent_reason = be.urgency(
        doc_type, bill.due_date, today_d, int(settings.agent_get("invoices.urgent_within_days", 3)))
    flags = [f"HELD FOR A PERSON: {r}" for r in reasons] + [f"WARNING: {s}" for s in signals]
    if settings.agent_get("invoices.po_check", True) and bill.po_ref and doc_type == "invoice":
        pos_list = load_pos(settings) if pos is _UNSET else pos
        flags += be.po_flags(bill.po_ref, bill.supplier, bill.total, pos_list, currency,
                             float(settings.agent_get("invoices.po_tolerance_pct", 2)),
                             float(settings.agent_get("invoices.po_tolerance_amount", 100)))
    bill.flags = flags
    duplicate_of = None if reasons else _bill_by_number(store, bill.supplier, bill.invoice_number,
                                                       doc_type)
    if duplicate_of:
        return _record_duplicate(store, item, inbound, fields, doc_type, supplier, duplicate_of, bill)

    # -- stage 5: the forward draft, the bills row, the queue -----------------------------
    mailbox_name = str(inbound.mailbox.get("name") or inbound.mailbox.get("address", ""))
    rendered = be.render_forward(
        be.load_template(repo_root()), bill, mailbox=mailbox_name,
        received_at=str(email.get("received_at", "")),
        original_from=f"{email.get('from_name', '')} <{email.get('from_email', '')}>".strip(),
        original_subject=str(email.get("subject", "")), original_text=read["body"],
        attachment_names=[a.filename for a in inbound.files])
    accounts = str(settings.agent_get("invoices.accounts_mailbox", ""))
    cc = [supplier.approver_email] if (supplier and supplier.approver_email and not reasons
                                       and settings.agent_get("invoices.cc_approver", False)) else []
    attachments = [os.path.relpath(inbound.path_base / a.path, repo_root())
                   for a in inbound.files if a.path]
    status = "needs_human" if reasons else "pending_review"
    bill_id = save_bill(store, item, bill, str(fields.get("supplier_tax_id") or ""),
                        "needs_human" if reasons else "ready", inbound.files)
    draft = {"to": accounts, "cc": cc, "subject": rendered["subject"], "body": rendered["body"],
             "attachments": attachments, "attachment_names": [a.filename for a in inbound.files],
             "summary": rendered["summary"], "urgent": bill.urgent, "bill_id": bill_id,
             "mailbox": inbound.mailbox.get("name", ""), "held_reasons": reasons,
             "doc_type": doc_type}
    intent = INTENT_FOR.get(doc_type, "supplier_invoice")
    item = _set_cache(store, item, "_summary", rendered["summary"])
    store.set_fields(item.id, draft=draft, intent=intent, confidence=gate_conf)
    detail = {"reasons": reasons, "bill_id": bill_id, "urgent": bill.urgent}
    if status == "pending_review" and resolve_autonomy(
            settings, str(settings.agent_get("autonomy.forward_bill", "draft")), gates=[]) == "send":
        item = store.transition(item.id, "dispatched", actor="agent", detail=detail)
        try:
            result = forward_item(settings, store, item)
        except (WriteBlocked, ForwardRefused) as exc:
            log.warn("auto forward blocked, queued for review", item_id=item.id, reason=str(exc)[:160])
            item = store.transition(item.id, "pending_review", actor="agent",
                                    detail={**detail, "blocked": str(exc)[:200]})
            return Outcome(item, True, rendered["summary"], bill_id)
        item = store.transition(item.id, "auto_sent", actor="agent", detail=detail)
        store.set_fields(item.id, sent_message_id=result.get("message_id"))
        store.db.execute("UPDATE items SET sent_at=? WHERE id=?", (_now_iso(), item.id))
        item = finalize_forward(settings, store, store.get_item(item.id), result)
        return Outcome(item, True, rendered["summary"], bill_id)
    item = store.transition(item.id, status, actor="agent", detail=detail)
    return Outcome(item, True, rendered["summary"], bill_id)


def _record_duplicate(store: Store, item: Item, inbound: Inbound, fields: dict, doc_type: str,
                      supplier: be.Supplier | None, first: int,
                      bill: be.Bill | None = None) -> Outcome:
    if bill is None:
        bill = be.Bill(supplier=supplier.name if supplier else str(
            fields.get("supplier_name") or inbound.email.get("from_email", "")),
            doc_type=doc_type, invoice_number=str(fields.get("invoice_number") or ""),
            total=fields.get("total"), currency=str(fields.get("currency") or ""))
    bill_id = save_bill(store, item, bill, str(fields.get("supplier_tax_id") or ""),
                        "duplicate", inbound.files, first)
    reason = f"duplicate of bill {first}"
    item = _set_cache(store, item, "_summary", reason)
    store.set_fields(item.id, intent=INTENT_FOR.get(doc_type, "supplier_invoice"))
    item = store.transition(item.id, "skipped", actor="agent",
                            detail={"reason": reason, "bill_id": bill_id})
    return Outcome(item, True, reason, bill_id)


# --------------------------------------------------------------------------
# the forward (the only outbound action)
# --------------------------------------------------------------------------
class ForwardRefused(RuntimeError):
    """The forward would go somewhere it must never go. Never retried."""


def forward_item(settings: Settings, store: Store, item: Item) -> dict:
    """Send the drafted forward to the hotel's OWN accounts mailbox. Nothing else.

    Guarded by the action ``forward_bill``: ``mode: shadow`` and ``--dry-run`` block
    it, and so does listing ``forward_bill`` in ``review.require_approval_for``
    without approving the item. The recipient must equal ``invoices.accounts_mailbox``;
    a cc may only be a supplier's ``approver_email`` from knowledge/suppliers.csv.
    """
    draft = item.draft or {}
    accounts = str(settings.agent_get("invoices.accounts_mailbox", "")).lower()
    if str(draft.get("to", "")).lower() != accounts or not accounts:
        raise ForwardRefused("the forward must go to invoices.accounts_mailbox and nowhere else")
    approvers = {s.approver_email for s in be.load_suppliers(repo_root())[0] if s.approver_email}
    stray = [c for c in draft.get("cc", []) if c.lower() not in approvers]
    if stray:
        raise ForwardRefused(f"cc {stray[0]} is not a supplier approver in knowledge/suppliers.csv")
    assert_write_allowed(settings, "forward_bill", item)
    adapter = inbox_mail.sender_for(settings, str(draft.get("mailbox", "")))
    paths = [str((repo_root() / p).resolve()) for p in draft.get("attachments", [])]
    raw = getattr(adapter.send, "__wrapped__", None)   # our own guard (above) already ran
    if raw is not None:
        return raw(adapter, draft["to"], draft["subject"], draft["body"],
                   cc=list(draft.get("cc", [])), attachments=paths)
    return adapter.send(draft["to"], draft["subject"], draft["body"],
                        cc=list(draft.get("cc", [])), attachments=paths, item=item)


REGISTER_HEADER = ["forwarded_at", "bill_id", "supplier", "type", "number", "invoice_date",
                   "due_date", "total", "currency", "department", "gl_code", "urgent", "po_ref",
                   "flags"]


def finalize_forward(settings: Settings, store: Store, item: Item, result: dict) -> Item:
    """After a real forward: bill status, register line, thread record, handoff file."""
    draft = item.draft or {}
    bill_id = draft.get("bill_id")
    set_bill_status(store, bill_id, "forwarded")
    row = store.db.execute("SELECT * FROM bills WHERE id=?", (bill_id,)).fetchone() if bill_id else None
    if row and settings.agent_get("invoices.register", True) and row["doc_type"] != "statement":
        try:
            sheets = get_sheets(settings)
            lines = [] if sheets.read("bills-register") else [REGISTER_HEADER]
            lines.append([_now_iso(), row["id"], row["supplier"], row["doc_type"],
                          row["invoice_number"] or "", row["invoice_date"] or "",
                          row["due_date"] or "", row["total"] if row["total"] is not None else "",
                          row["currency"], row["department"] or "", row["gl_code"] or "",
                          "yes" if row["urgent"] else "", row["po_ref"] or "",
                          "; ".join(json.loads(row["flags_json"] or "[]"))])
            sheets.append("bills-register", lines)
        except WriteBlocked as exc:
            log.warn("register line not written", reason=str(exc)[:160])
    ho.register_thread(str(result.get("message_id", "")), "invoices", item.id, "", settings)
    refreshed = store.get_item(item.id) or item
    refresh_done(settings, refreshed)
    return refreshed


def refresh_done(settings: Settings, item: Item) -> None:
    """Rewrite the handoff done file so it always shows the latest state (contract 12.5)."""
    hid = (item.payload or {}).get("handoff_id")
    if not hid or settings.dry_run:
        return
    handoff = ho.load_handoff(hid, settings=settings)
    if handoff is not None:
        ho.finish(handoff, result_for(item), note=f"item is now {item.review_status}",
                  settings=settings)


def send_approved(settings: Settings, store: Store, limit: int = 20) -> dict:
    """Forward every approved or edited item. The only writer of ``sending`` and ``sent``.

    In ``mode: shadow`` the guard blocks the forward: the item goes back to ``approved``
    (the approval stands) and is counted as ``blocked``, never as a failure.
    """
    stats = {"sent": 0, "failed": 0, "blocked": 0, "messages": []}
    for item in store.claim_for_send(limit=limit):
        try:
            result = forward_item(settings, store, item)
        except WriteBlocked as exc:
            store.transition(item.id, "approved", "agent", {"blocked": str(exc)[:200]})
            stats["blocked"] += 1
            stats["messages"].append(f"blocked {item.id} (approval kept): {exc}")
            continue
        except Exception as exc:  # noqa: BLE001 - record it, never crash the batch
            store.mark_send_failed(item.id, str(exc))
            refresh_done(settings, store.get_item(item.id) or item)
            stats["failed"] += 1
            stats["messages"].append(f"failed {item.id}: {exc}")
            continue
        store.mark_sent(item.id, result.get("message_id"))
        finalize_forward(settings, store, store.get_item(item.id) or item, result)
        stats["sent"] += 1
        stats["messages"].append(f"forwarded {item.id} to {(item.draft or {}).get('to')}")
    return stats
