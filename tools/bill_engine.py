"""tools/bill_engine.py - the deterministic rules of Inbox Invoices AI.

Pure functions over plain data. No database, no network, no model, no clock
(``today`` is always passed in). Every decision returns a reason a person can
check in one line. ``tools/pipeline.py`` wires these rules to the store, the
mailbox and the model.

Order of a bill (docs/how-it-works.md): prefilter -> supplier rule (gate) ->
read -> supplier -> fraud signals -> duplicate -> PO check -> urgency -> forward.
"""

from __future__ import annotations

import csv
import io
import re
import unicodedata
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

from core.redact import redact, redact_iban
from core.templates import render_string

DOC_TYPES = ("invoice", "credit_note", "statement", "reminder")
DOC_LABELS = {"invoice": "Invoice", "credit_note": "Credit note",
              "statement": "Statement of account", "reminder": "Payment reminder"}


# --------------------------------------------------------------------------
# text helpers
# --------------------------------------------------------------------------
def fold(text: str) -> str:
    """Lowercase, strip accents and punctuation: ``Harbor Linen Co.`` -> ``harbor linen``."""
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode()
    text = re.sub(r"[^a-z0-9 ]+", " ", text.lower())
    words = [w for w in text.split() if w not in _LEGAL_WORDS]
    return " ".join(words)


_LEGAL_WORDS = {"the", "inc", "llc", "ltd", "co", "company", "corp", "corporation", "gmbh",
                "sa", "sl", "srl", "bv", "ab", "plc", "and"}

_ACCOUNT_RE = re.compile(
    r"(?i)\b(account|acct|a/c)(\s*(?:no\.?|number|#))?(\s*[:\-]?\s*)(\d[\d \-]{5,24}\d)\b")
_MARKER_RE = re.compile(r"\[(?:IBAN|ACCOUNT) REDACTED \*{4}([A-Za-z0-9]{4})\]")


def mask_bank_numbers(text: str) -> str:
    """Mask IBANs (core.redact) and labelled account numbers. Keeps the last 4."""
    text = redact_iban(text or "") or ""

    def sub(m: "re.Match[str]") -> str:
        digits = re.sub(r"\D", "", m.group(4))
        return f"{m.group(1)}{m.group(2) or ''}{m.group(3)}[ACCOUNT REDACTED ****{digits[-4:]}]"

    return _ACCOUNT_RE.sub(sub, text)


def clean_text(text: str) -> str:
    """Cards and bank numbers masked. Everything the agent stores or logs goes through this."""
    return mask_bank_numbers(redact(text or "") or "")


def bank_last4s(text: str) -> list[str]:
    """The last 4 characters of every masked bank number in ``text``."""
    return _MARKER_RE.findall(text or "")


# --------------------------------------------------------------------------
# prefilter and the supplier rule (the router's step 5.4)
# --------------------------------------------------------------------------
_AUTO_SUBJECT = re.compile(
    r"^\s*(auto(matic)?[ -]?reply|out of office|undeliverable|delivery status notification|"
    r"mail delivery failed)", re.I)


def email_headers(email: dict) -> dict:
    """The kept headers of an email block: ``email.extra.headers`` (contract 12.8)."""
    return dict((email.get("extra") or {}).get("headers") or email.get("headers") or {})


def prefilter(email: dict, own_addresses: list[str], ota_domains: list[str] | None = None,
              known_thread: bool = False) -> tuple[bool, str]:
    """The shared mail prefilter (contract 12.8). ``(ignore, reason)``."""
    headers = {k.lower(): str(v or "") for k, v in email_headers(email).items()}
    from_email = str(email.get("from_email", "")).lower()
    domain = from_email.rsplit("@", 1)[-1]
    ota = {d.lower() for d in (ota_domains or [])}
    auto = headers.get("auto-submitted", "").strip().lower() not in ("", "no") \
        or bool(headers.get("x-autoreply")) or bool(headers.get("x-autorespond")) \
        or headers.get("precedence", "").strip().lower() in ("bulk", "junk", "list") \
        or bool(_AUTO_SUBJECT.search(str(email.get("subject", ""))))
    if auto and domain not in ota:
        return True, "auto mail (auto-reply, bounce or bulk header)"
    if from_email in {a.lower() for a in own_addresses}:
        return True, "our own mail (a copy from one of the hotel's mailboxes)"
    if headers.get("list-unsubscribe") and not known_thread:
        return True, "newsletter (List-Unsubscribe header)"
    return False, ""


def has_invoice_attachment(email: dict) -> bool:
    for att in email.get("attachments") or []:
        name = str(att.get("filename", "")).lower()
        ctype = str(att.get("content_type", "")).lower()
        if name.endswith((".pdf", ".xml")) or "pdf" in ctype or "xml" in ctype:
            return True
    return False


def supplier_rule(email: dict, suppliers: list["Supplier"], words: list[str]) -> tuple[bool, str]:
    """True when the sender is a known supplier, or a PDF/XML arrives with an invoice word."""
    sender = str(email.get("from_email", "")).lower()
    if sender and match_supplier(suppliers, sender, "", "", "")[1] in ("email", "domain"):
        return True, "sender is a known supplier"
    text = f"{email.get('subject', '')}\n{email.get('body_text', '')}".lower()
    if has_invoice_attachment(email) and any(w.lower() in text for w in words):
        return True, "PDF or XML attachment with an invoice word"
    return False, ""


# --------------------------------------------------------------------------
# suppliers
# --------------------------------------------------------------------------
@dataclass
class Supplier:
    name: str
    email: str = ""
    domain: str = ""
    tax_id: str = ""
    department: str = ""
    gl_code: str = ""
    approver_email: str = ""
    iban_last4: str = ""


def load_suppliers(root: Path) -> tuple[list[Supplier], Path | None, bool]:
    """``knowledge/suppliers.csv``, else the example. ``(suppliers, path, is_example)``."""
    for name, example in (("suppliers.csv", False), ("suppliers.example.csv", True)):
        path = root / "knowledge" / name
        if path.is_file():
            return parse_suppliers(path.read_text(encoding="utf-8-sig")), path, example
    return [], None, False


def parse_suppliers(text: str) -> list[Supplier]:
    out = []
    for row in csv.DictReader(io.StringIO(text)):
        row = {str(k).strip().lower(): (v or "").strip() for k, v in row.items() if k}
        if not row.get("supplier"):
            continue
        out.append(Supplier(name=row["supplier"], email=row.get("email", "").lower(),
                            domain=row.get("email_domain", "").lower(),
                            tax_id=row.get("tax_id", ""), department=row.get("department", ""),
                            gl_code=row.get("gl_code", ""),
                            approver_email=row.get("approver_email", "").lower(),
                            iban_last4=row.get("iban_last4", "")))
    return out


def _domain_of(address: str) -> str:
    return address.lower().rsplit("@", 1)[-1] if "@" in address else ""


def _same_domain(domain: str, expected: str) -> bool:
    return bool(domain and expected) and (domain == expected or domain.endswith("." + expected))


def _norm_tax(value: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", (value or "").upper())


def match_supplier(suppliers: list[Supplier], from_email: str, supplier_name: str,
                   tax_id: str, from_name: str) -> tuple[Supplier | None, str]:
    """Match order: sender email, then domain, then tax id, then folded name."""
    sender = (from_email or "").lower()
    for s in suppliers:
        if s.email and s.email == sender:
            return s, "email"
    domain = _domain_of(sender)
    for s in suppliers:
        if _same_domain(domain, s.domain):
            return s, "domain"
    wanted = _norm_tax(tax_id)
    if wanted:
        for s in suppliers:
            if _norm_tax(s.tax_id) == wanted:
                return s, "tax_id"
    names = {fold(n) for n in (supplier_name, from_name) if fold(n)}
    for s in suppliers:
        if fold(s.name) in names:
            return s, "name"
    return None, ""


# --------------------------------------------------------------------------
# fraud signals
# --------------------------------------------------------------------------
BANK_CHANGE_RE = re.compile(
    r"\b(new|updated|changed) (bank|account) (details|number)"
    r"|\bIBAN\b.{0,40}\b(change|new)"
    r"|\b(changed|changing|updated|updating|new) (our )?(bank|banking|account) "
    r"(details|number|information|account)"
    r"|\bour (bank|banking) (details|account|information)\b.{0,40}\b(changed|changing|updated|new)"
    r"|\b(change|changes) (of|to) (our )?(bank|banking|account)\b"
    r"|\bpay (all )?(future )?(invoices|bills|payments)?.{0,30}\b(to|into) the new\b",
    re.I | re.S)


def fraud_signals(email: dict, supplier: Supplier | None, matched_by: str,
                  texts: list[str], bank_change_language: bool = False) -> list[str]:
    """Every payment-fraud signal found. Bank numbers appear only as their last 4."""
    signals: list[str] = []
    blob = "\n".join([str(email.get("subject", "")), str(email.get("body_text", "")), *texts])
    if BANK_CHANGE_RE.search(blob) or bank_change_language:
        signals.append("the email talks about new or changed bank details")
    if supplier is not None and supplier.iban_last4:
        seen = [x for x in bank_last4s(blob)]
        wrong = sorted({x for x in seen if x.lower() != supplier.iban_last4.lower()})
        for last4 in wrong:
            signals.append(f"bank account ending {last4} differs from the one on file "
                           f"(ending {supplier.iban_last4})")
    sender_domain = _domain_of(str(email.get("from_email", "")))
    if supplier is not None and matched_by in ("name", "tax_id") and supplier.domain \
            and not _same_domain(sender_domain, supplier.domain):
        signals.append(f"sender domain {sender_domain} differs from the supplier's "
                       f"domain {supplier.domain} (look-alike)")
    reply_to = _domain_of(str(email_headers(email).get("Reply-To", "")
                              ).split("<")[-1].strip(" >"))
    if reply_to and sender_domain and not _same_domain(reply_to, sender_domain) \
            and not _same_domain(sender_domain, reply_to):
        signals.append(f"reply-to address is on a different domain ({reply_to})")
    return signals


# --------------------------------------------------------------------------
# reading: PDF, XML e-invoice, labelled lines
# --------------------------------------------------------------------------
def pypdf_available() -> bool:
    try:
        import pypdf  # noqa: F401
        return True
    except ImportError:
        return False


def pdf_text(data: bytes, max_pages: int = 30) -> str | None:
    """Text layer of a PDF, or None (no pypdf, encrypted, damaged, or no text).
    A scanned PDF has no text layer and returns None: there is no OCR."""
    if not pypdf_available() or not data:
        return None
    try:
        import pypdf
        reader = pypdf.PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            return None
        text = "\n".join((page.extract_text() or "") for page in reader.pages[:max_pages])
    except Exception:  # noqa: BLE001 - a damaged file is "unreadable", never a crash
        return None
    return text.strip() or None


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _walk(root: ET.Element, path: tuple[str, ...] = ()):
    here = path + (_local(root.tag),)
    yield here, (root.text or "").strip()
    for child in root:
        yield from _walk(child, here)


def _first(entries: list[tuple[tuple[str, ...], str]], *suffix: str) -> str:
    n = len(suffix)
    for path, text in entries:
        if text and path[-n:] == suffix:
            return text
    return ""


def _iso_or_none(value: str) -> str | None:
    value = (value or "").strip()
    if re.fullmatch(r"\d{8}", value):
        value = f"{value[:4]}-{value[4:6]}-{value[6:]}"
    try:
        return date.fromisoformat(value[:10]).isoformat()
    except ValueError:
        return None


def _to_float(value: str) -> float | None:
    try:
        return abs(round(float(value.replace(",", "")), 2))
    except (TypeError, ValueError):
        return None


def parse_einvoice(data: bytes) -> dict | None:
    """Fields from a UBL or CII e-invoice, or None when it is not one.

    A document with a DOCTYPE or ENTITY declaration is refused (entity expansion).
    """
    if not data or b"<!DOCTYPE" in data[:4096].upper() or b"<!ENTITY" in data.upper():
        return None
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        return None
    top = _local(root.tag)
    entries = list(_walk(root))
    if top in ("Invoice", "CreditNote"):
        out = {
            "kind": "ubl", "doc_type": "credit_note" if top == "CreditNote" else "invoice",
            "invoice_number": _first(entries, top, "ID") or None,
            "invoice_date": _iso_or_none(_first(entries, top, "IssueDate")),
            "due_date": _iso_or_none(_first(entries, top, "DueDate")
                                     or _first(entries, "PaymentMeans", "PaymentDueDate")),
            "total": _to_float(_first(entries, "LegalMonetaryTotal", "PayableAmount")),
            "currency": _first(entries, top, "DocumentCurrencyCode") or None,
            "supplier_name": (_first(entries, "AccountingSupplierParty", "Party", "PartyName", "Name")
                              or _first(entries, "AccountingSupplierParty", "Party",
                                        "PartyLegalEntity", "RegistrationName")) or None,
            "supplier_tax_id": _first(entries, "AccountingSupplierParty", "Party",
                                      "PartyTaxScheme", "CompanyID") or None,
            "po_ref": _first(entries, "OrderReference", "ID") or None,
            "bank": _first(entries, "PayeeFinancialAccount", "ID"),
        }
    elif top == "CrossIndustryInvoice":
        out = {
            "kind": "cii",
            "doc_type": "credit_note" if _first(entries, "ExchangedDocument", "TypeCode") == "381"
            else "invoice",
            "invoice_number": _first(entries, "ExchangedDocument", "ID") or None,
            "invoice_date": _iso_or_none(_first(entries, "ExchangedDocument", "IssueDateTime",
                                                "DateTimeString")),
            "due_date": _iso_or_none(_first(entries, "SpecifiedTradePaymentTerms",
                                            "DueDateDateTime", "DateTimeString")),
            "total": _to_float(_first(entries, "SpecifiedTradeSettlementHeaderMonetarySummation",
                                      "DuePayableAmount")
                               or _first(entries, "SpecifiedTradeSettlementHeaderMonetarySummation",
                                         "GrandTotalAmount")),
            "currency": _first(entries, "ApplicableHeaderTradeSettlement", "InvoiceCurrencyCode")
            or None,
            "supplier_name": _first(entries, "SellerTradeParty", "Name") or None,
            "supplier_tax_id": _first(entries, "SellerTradeParty", "SpecifiedTaxRegistration",
                                      "ID") or None,
            "po_ref": _first(entries, "BuyerOrderReferencedDocument", "IssuerAssignedID") or None,
            "bank": _first(entries, "PayeePartyCreditorFinancialAccount", "IBANID"),
        }
    else:
        return None
    bank_raw = out.pop("bank", "") or ""
    bank = re.sub(r"\s+", "", bank_raw)
    out["bank_last4"] = bank[-4:] if bank else ""
    out["bank_details_present"] = bool(bank)
    text = " ".join(f"{p[-1]}: {t}" for p, t in entries if t)
    if bank_raw:
        text = text.replace(bank_raw, f"[ACCOUNT REDACTED ****{bank[-4:]}]")
    out["text"] = clean_text(text)
    return out


# -- labelled lines -------------------------------------------------------
_MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july", "august",
     "september", "october", "november", "december"], 1)}
_DATE_PAT = (r"(\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{2,4}|[A-Za-z]{3,9}\.? \d{1,2},? \d{4}"
             r"|\d{1,2} [A-Za-z]{3,9}\.? \d{4})")
_NUM_PAT = r"(\(?-?\s*[$€£]?\s*\d[\d.,]*\)?)"


def parse_date(text: str, dayfirst: bool = False) -> str | None:
    """ISO, ``June 3, 2026``, ``3 June 2026`` or ``06/03/2026`` (month first unless dayfirst)."""
    text = (text or "").strip().rstrip(".")
    iso = re.fullmatch(r"\d{4}-\d{2}-\d{2}", text)
    if iso:
        return _iso_or_none(text)
    m = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{2,4})", text)
    if m:
        a, b, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        y += 2000 if y < 100 else 0
        day, month = (a, b) if dayfirst else (b, a)
        if month > 12 and day <= 12:
            day, month = month, day
        try:
            return date(y, month, day).isoformat()
        except ValueError:
            return None
    m = re.fullmatch(r"([A-Za-z]{3,9})\.? (\d{1,2}),? (\d{4})", text) or \
        re.fullmatch(r"(\d{1,2}) ([A-Za-z]{3,9})\.? (\d{4})", text)
    if m:
        parts = m.groups()
        month_name, day, year = (parts[0], parts[1], parts[2]) if parts[0].isalpha() \
            else (parts[1], parts[0], parts[2])
        month = next((n for k, n in _MONTHS.items() if k.startswith(month_name.lower()[:3])
                      and k.startswith(month_name.lower()[:3])), None)
        try:
            return date(int(year), month, int(day)).isoformat() if month else None
        except ValueError:
            return None
    return None


def parse_amount(text: str) -> tuple[float | None, bool]:
    """``(amount, negative)`` from ``$1,204.50``, ``1.204,50`` or ``(142.00)``."""
    raw = (text or "").strip()
    negative = raw.startswith("(") or "-" in raw
    digits = re.sub(r"[^\d.,]", "", raw)
    if not re.search(r"\d", digits):
        return None, False
    if "," in digits and "." in digits:
        if digits.rfind(",") > digits.rfind("."):
            digits = digits.replace(".", "").replace(",", ".")
        else:
            digits = digits.replace(",", "")
    elif "," in digits:
        tail = digits.rsplit(",", 1)[1]
        digits = digits.replace(",", ".") if len(tail) in (1, 2) and digits.count(",") == 1 \
            else digits.replace(",", "")
    try:
        return round(float(digits), 2), negative
    except ValueError:
        return None, False


def _currency_in(text: str) -> str | None:
    m = re.search(r"\b(USD|EUR|GBP|NOK|SEK|DKK|CHF|CAD|AUD|MXN)\b", text)
    if m:
        return m.group(1)
    for symbol, code in (("$", "USD"), ("€", "EUR"), ("£", "GBP")):
        if symbol in text:
            return code
    return None


_TOTAL_LABELS = ("total due", "amount due", "amount payable", "balance due", "grand total",
                 "total amount", "total credit", "credit amount", "closing balance", "total")


def labelled_fields(text: str, dayfirst: bool = False) -> dict:
    """Fields from lines such as ``Invoice number: INV-2041`` and ``Total due: $1,204.50``.

    Only labelled values are taken. Anything not labelled stays missing for the model.
    """
    out: dict[str, Any] = {}
    m = re.search(r"(?im)^\W*(?:invoice|inv\.?|credit note|credit memo|statement)\s*"
                  r"(?:no\.?|number|#|n[°o])\s*[:#]?\s*([A-Z0-9][A-Z0-9\-/_.]{2,30})", text)
    if m:
        out["invoice_number"] = m.group(1).strip(".")
    m = re.search(r"(?im)^\W*(?:invoice|issue|statement|credit note)?\s*date\s*[:\-]\s*"
                  + _DATE_PAT, text)
    if m:
        out["invoice_date"] = parse_date(m.group(1), dayfirst)
    m = re.search(r"(?im)^\W*(?:payment\s+)?(?:due\s*date|date\s*due|due\s*on|payment\s*due)"
                  r"\s*[:\-]\s*" + _DATE_PAT, text)
    if m:
        out["due_date"] = parse_date(m.group(1), dayfirst)
    for label in _TOTAL_LABELS:
        m = re.search(r"(?im)^\W*" + re.escape(label) + r"\s*(?:\(.{1,20}\))?\s*[:\-]?\s*"
                      r"(?:[A-Z]{3}\s*)?" + _NUM_PAT, text)
        if m:
            amount, negative = parse_amount(m.group(1))
            if amount is not None:
                out["total"] = amount
                out["_negative"] = negative
                out["currency"] = _currency_in(m.group(0))
                break
    m = re.search(r"(?i)\b(?:po|purchase order)\s*(?:no\.?|number|#|ref(?:erence)?)?\s*[:#]?\s*"
                  r"([A-Z]{1,4}-?\d{3,12})", text)
    if m:
        out["po_ref"] = m.group(1)
    m = re.search(r"(?i)\b(?:tax id|ein|vat(?: number| no\.?)?|tin)\s*[:#]?\s*"
                  r"([A-Z0-9][A-Z0-9\-]{5,18})", text)
    if m:
        out["supplier_tax_id"] = m.group(1)
    return out


def detect_doc_type(subject: str, texts: list[str]) -> tuple[str, bool]:
    """``(doc_type, explicit)``. Looks at the subject and the head of each text only,
    so boilerplate such as "past due accounts pay interest" at the foot of an invoice
    never turns a bill into a reminder."""
    head = (subject + "\n" + "\n".join(t[:500] for t in texts)).lower()
    if re.search(r"statement of account|account statement|monthly statement|statement (no|number)", head) \
            or re.match(r"\s*(re:|fwd?:)?\s*statement\b", subject.lower()):
        return "statement", True
    if re.search(r"credit note|credit memo", head):
        return "credit_note", True
    if re.search(r"payment reminder|friendly reminder|reminder:|reminder -|final notice|"
                 r"second notice|past due notice|overdue (invoice|bill|notice)|"
                 r"is overdue|still unpaid|remains unpaid|is now overdue", head):
        return "reminder", True
    return "invoice", False


def needs_extract(doc_type: str, fields: dict) -> bool:
    """The model is called only when the number or the total is still missing."""
    if doc_type == "statement":
        return False
    return not fields.get("invoice_number") or fields.get("total") is None


def merge_extract(fields: dict, llm: dict, explicit_type: bool) -> dict:
    """Fill missing fields from the model's answer. Rules and XML always win."""
    out = dict(fields)
    for key in ("supplier_name", "supplier_tax_id", "invoice_number", "invoice_date",
                "due_date", "total", "currency", "po_ref"):
        value = llm.get(key)
        if out.get(key) in (None, "") and value not in (None, ""):
            out[key] = _iso_or_none(value) if key in ("invoice_date", "due_date") else value
    if llm.get("doc_type") in DOC_TYPES and not explicit_type:
        out["doc_type"] = llm["doc_type"]
    out["bank_change_language"] = bool(llm.get("bank_change_language")) \
        or bool(out.get("bank_change_language"))
    out["bank_details_present"] = bool(llm.get("bank_details_present")) \
        or bool(out.get("bank_details_present"))
    return out


# --------------------------------------------------------------------------
# purchase orders
# --------------------------------------------------------------------------
def parse_pos(text: str) -> dict[str, dict]:
    """``pos.csv``: po_ref, supplier, amount, received -> ``{po_ref: row}``."""
    out = {}
    for row in csv.DictReader(io.StringIO(text)):
        row = {str(k).strip().lower(): (v or "").strip() for k, v in row.items() if k}
        ref = row.get("po_ref", "").upper()
        if not ref:
            continue
        amount, _ = parse_amount(row.get("amount", ""))
        out[ref] = {"po_ref": ref, "supplier": row.get("supplier", ""), "amount": amount,
                    "received": row.get("received", "").lower() in ("yes", "y", "true", "1")}
    return out


def money(amount: float | None, currency: str) -> str:
    return f"{currency} {amount:,.2f}" if amount is not None else "not stated"


def po_flags(po_ref: str | None, supplier: str, total: float | None, pos: dict[str, dict] | None,
             currency: str, tol_pct: float = 2.0, tol_amount: float = 100.0) -> list[str]:
    """PO flags. The amount flag needs BOTH the percent and the amount to be breached
    (the ladder of procure-to-pay-ai). Flags are information: nothing is held for one."""
    if not po_ref:
        return []
    if pos is None:
        return [f"PO {po_ref}: no PO list loaded, so the bill was not checked"]
    row = pos.get(po_ref.upper())
    if row is None:
        return [f"PO {po_ref} is not in the PO list"]
    flags = []
    if row["supplier"] and fold(row["supplier"]) != fold(supplier):
        flags.append(f"PO {po_ref} belongs to a different supplier ({row['supplier']})")
    if not row["received"]:
        flags.append(f"PO {po_ref}: goods or services not marked as received")
    if total is not None and row["amount"]:
        variance = round(total - row["amount"], 2)
        pct = abs(variance) / row["amount"] * 100
        if pct > tol_pct and abs(variance) > tol_amount:
            side = "above" if variance > 0 else "below"
            flags.append(f"PO {po_ref}: bill is {pct:.1f}% ({money(abs(variance), currency)}) "
                         f"{side} the PO amount of {money(row['amount'], currency)}")
    return flags


# --------------------------------------------------------------------------
# urgency
# --------------------------------------------------------------------------
def urgency(doc_type: str, due_date: str | None, today: date,
            within_days: int = 3) -> tuple[bool, str]:
    """``(urgent, reason)``. A reminder is urgent; so is a bill due within N days or overdue."""
    if doc_type == "reminder":
        return True, "payment reminder from the supplier"
    if doc_type in ("credit_note", "statement") or not due_date:
        return False, ""
    try:
        due = date.fromisoformat(due_date)
    except ValueError:
        return False, ""
    days = (due - today).days
    if days < 0:
        return True, f"overdue by {-days} day{'s' if days != -1 else ''} (due {due_date})"
    if days <= within_days:
        return True, f"due in {days} day{'s' if days != 1 else ''} ({due_date})"
    return False, ""


# --------------------------------------------------------------------------
# the forward email (a fixed template, never model prose)
# --------------------------------------------------------------------------
DEFAULT_TEMPLATE = """{{summary_line}}
{{urgent_line}}

Supplier:        {{supplier}}
Type:            {{doc_type_label}}
Number:          {{invoice_number}}
Invoice date:    {{invoice_date}}
Due date:        {{due_date}}
Total:           {{total}}
Department:      {{department}}
GL code:         {{gl_code}}
Approver:        {{approver}}
Purchase order:  {{po_line}}
Duplicate check: {{duplicate_line}}

{{flags_block}}

Arrived on:      {{mailbox}} ({{received_at}})
Attachments:     {{attachments_line}}

--- Original email ---
From:    {{original_from}}
Subject: {{original_subject}}

{{original_text}}
"""


def load_template(root: Path) -> str:
    for name in ("forward.md", "forward.example.md"):
        path = root / "knowledge" / name
        if path.is_file():
            return path.read_text(encoding="utf-8")
    return DEFAULT_TEMPLATE


@dataclass
class Bill:
    """Everything the forward email shows about one bill."""

    supplier: str = ""
    doc_type: str = "invoice"
    invoice_number: str = ""
    invoice_date: str = ""
    due_date: str = ""
    total: float | None = None
    currency: str = "USD"
    department: str = ""
    gl_code: str = ""
    approver: str = ""
    po_ref: str = ""
    flags: list[str] = field(default_factory=list)
    urgent: bool = False
    urgent_reason: str = ""
    duplicate_of: str = ""
    held: bool = False
    held_reasons: list[str] = field(default_factory=list)


def subject_for(bill: Bill) -> str:
    total = money(bill.total, bill.currency)
    readable = bool(bill.invoice_number) and bill.total is not None
    if bill.doc_type == "statement":
        core = f"[Bill] {bill.supplier} statement {bill.invoice_number or ''} (no new bill)"
    elif bill.doc_type == "credit_note":
        core = f"[Bill] {bill.supplier} credit note {bill.invoice_number} {total}"
    elif bill.held and not readable:
        core = f"[Bill] {bill.supplier}: {bill.held_reasons[0] if bill.held_reasons else 'held'}"
    else:
        core = f"[Bill] {bill.supplier} {bill.invoice_number} {total} due {bill.due_date or 'not stated'}"
    core = re.sub(r"\s+", " ", core).strip()
    if bill.held:
        core = "[CHECK] " + core
        if readable and bill.held_reasons:
            core += f" ({bill.held_reasons[0]})"
    return ("[URGENT] " + core) if bill.urgent else core


def summary_for(bill: Bill) -> str:
    """The one line on top of the forward. Facts only, no model text."""
    total = money(bill.total, bill.currency) if bill.total is not None else "amount not read"
    number = bill.invoice_number or "(number not read)"
    coded = (f"Coded to {bill.department} (GL {bill.gl_code})." if bill.department
             else "Not coded: supplier not on file.")
    if bill.doc_type == "statement":
        line = f"{bill.supplier}: statement {bill.invoice_number}".strip() + ". Statement: no new bill."
    elif bill.doc_type == "reminder":
        line = (f"{bill.supplier}: payment reminder for {bill.invoice_number or 'a bill'}, "
                f"{total}. Marked urgent. {coded}")
    elif not bill.invoice_number and bill.total is None:
        line = f"{bill.supplier}: no bill details read. {coded}"
    else:
        kind = "credit note" if bill.doc_type == "credit_note" else "invoice"
        due = f", due {bill.due_date}" if bill.due_date and bill.doc_type == "invoice" else ""
        flags = [f for f in bill.flags if not f.startswith(("HELD", "WARNING"))]
        checks = "" if bill.held else ("Not a duplicate." + (
            f" {len(flags)} flag{'s' if len(flags) != 1 else ''} below." if flags else " No flags."))
        line = f"{bill.supplier}: {kind} {number} for {total}{due}. {coded} {checks}".strip()
    if bill.held:
        return f"HELD FOR A PERSON ({'; '.join(bill.held_reasons)}). {line}"
    return line


def render_forward(template: str, bill: Bill, *, mailbox: str, received_at: str,
                   original_from: str, original_subject: str, original_text: str,
                   attachment_names: list[str]) -> dict:
    """The forward subject and body. No model text: only template and extracted facts."""
    flags = "Flags:\n" + "\n".join(f"- {f}" for f in bill.flags) if bill.flags else ""
    body = render_string(template, {
        "summary_line": summary_for(bill),
        "urgent_line": f"URGENT: {bill.urgent_reason}" if bill.urgent else "",
        "supplier": bill.supplier, "doc_type_label": DOC_LABELS.get(bill.doc_type, bill.doc_type),
        "invoice_number": bill.invoice_number or "not stated",
        "invoice_date": bill.invoice_date or "not stated", "due_date": bill.due_date or "not stated",
        "total": money(bill.total, bill.currency), "department": bill.department or "-",
        "gl_code": bill.gl_code or "-", "approver": bill.approver or "-",
        "po_line": bill.po_ref or "none quoted",
        "duplicate_line": ("not run: held for a person" if bill.held else
                           "passed (not seen before)" if not bill.duplicate_of
                           else f"duplicate of {bill.duplicate_of}"),
        "flags_block": flags, "mailbox": mailbox, "received_at": received_at or "unknown",
        "attachments_line": ", ".join(attachment_names) or "none",
        "original_from": original_from, "original_subject": original_subject,
        "original_text": (original_text or "")[:4000].strip(),
    })
    body = re.sub(r"\n{3,}", "\n\n", body).strip() + "\n"
    return {"subject": subject_for(bill), "body": body, "summary": summary_for(bill)}


def today_for(settings: Any, override: date | None = None) -> date:
    """The hotel's local date. ``override`` is for the demo and the tests."""
    if override is not None:
        return override
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo(settings.hotel.timezone)).date()
    except Exception:  # noqa: BLE001
        return datetime.utcnow().date()
