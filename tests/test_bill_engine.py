"""The deterministic rules in tools/bill_engine.py: no database, no model."""

from __future__ import annotations

from datetime import date

import pytest

from inbox_helpers import REPO_ROOT  # noqa: F401  (puts tools/ on the path)
import bill_engine as be

SUPPLIERS = be.parse_suppliers(
    (REPO_ROOT / "knowledge" / "suppliers.example.csv").read_text(encoding="utf-8"))
HARBOR = SUPPLIERS[0]


def test_supplier_match_order_email_then_domain_then_tax_id_then_name():
    s, how = be.match_supplier(SUPPLIERS, "billing@harborlinen.example.com", "", "", "")
    assert (s.name, how) == ("Harbor Linen Co", "email")
    s, how = be.match_supplier(SUPPLIERS, "ar@harborlinen.example.com", "", "", "")
    assert (s.name, how) == ("Harbor Linen Co", "domain")
    s, how = be.match_supplier(SUPPLIERS, "ar@mail.harborlinen.example.com", "", "", "")
    assert how == "domain"                      # a sub-domain of the supplier's domain
    s, how = be.match_supplier(SUPPLIERS, "x@elsewhere.example.com", "", "34-5678901", "")
    assert (s.name, how) == ("BlueGrid Energy", "tax_id")
    s, how = be.match_supplier(SUPPLIERS, "x@elsewhere.example.com", "", "", "Harbor Linen, Co.")
    assert (s.name, how) == ("Harbor Linen Co", "name")
    assert be.match_supplier(SUPPLIERS, "x@nowhere.example.com", "Unknown Ltd", "", "") == (None, "")


def test_email_beats_a_conflicting_tax_id():
    s, how = be.match_supplier(SUPPLIERS, "billing@summitproduce.example.com", "", "12-3456789", "")
    assert s.name == "Summit Produce Wholesale" and how == "email"


@pytest.mark.parametrize("text", [
    "We have changed our bank details.",
    "Please note our new bank account number.",
    "Our banking information has been updated, pay to the new account.",
    "The IBAN below is new: please use it from today.",
    "Change of our bank account effective immediately.",
])
def test_bank_change_language_is_a_fraud_signal(text):
    signals = be.fraud_signals({"body_text": text, "subject": "Invoice"}, HARBOR, "email", [])
    assert any("bank details" in s for s in signals), text


def test_every_other_fraud_signal():
    email = {"subject": "Invoice", "body_text": "Please pay [IBAN REDACTED ****3459].",
             "from_email": "accounts@harborlinen-billing.example.com",
             "extra": {"headers": {"Reply-To": "Pay <pay@other-domain.example.com>"}}}
    signals = be.fraud_signals(email, HARBOR, "name", [])
    joined = " | ".join(signals)
    assert "ending 3459 differs" in joined and "(ending 5432)" in joined
    assert "look-alike" in joined
    assert "reply-to address is on a different domain (other-domain.example.com)" in joined


def test_a_clean_bill_has_no_fraud_signal():
    email = {"subject": "Invoice INV-1", "body_text": "Pay [IBAN REDACTED ****5432].",
             "from_email": "billing@harborlinen.example.com", "extra": {"headers": {}}}
    assert be.fraud_signals(email, HARBOR, "email", []) == []


def test_bank_numbers_are_masked_to_the_last_four():
    text = "IBAN GB82 WEST 1234 5698 7654 32 and Account number: 000123456789 ok"
    masked = be.clean_text(text)
    assert "GB82" not in masked and "000123456789" not in masked
    assert be.bank_last4s(masked) == ["5432", "6789"]


def test_prefilter_rules():
    own = ["reservations@example.com", "accounts@example.com"]
    auto = {"from_email": "a@example.com", "subject": "x",
            "extra": {"headers": {"Auto-Submitted": "auto-replied"}}}
    assert be.prefilter(auto, own)[0] is True
    assert be.prefilter({"from_email": "a@example.com", "subject": "Out of office: hi"}, own)[0]
    assert be.prefilter({"from_email": "reservations@example.com", "subject": "x"}, own)[0]
    news = {"from_email": "n@example.com", "subject": "x",
            "extra": {"headers": {"List-Unsubscribe": "<mailto:u@example.com>"}}}
    assert be.prefilter(news, own)[0] is True
    assert be.prefilter(news, own, known_thread=True)[0] is False
    ota = {"from_email": "noreply@booking.example.com", "subject": "x",
           "extra": {"headers": {"Auto-Submitted": "auto-generated"}}}
    assert be.prefilter(ota, own, ["booking.example.com"])[0] is False
    assert be.prefilter({"from_email": "billing@harborlinen.example.com", "subject": "Invoice"}, own)[0] is False


def test_supplier_rule_known_sender_or_attachment_plus_invoice_word():
    words = ["invoice", "statement"]
    known = {"from_email": "billing@harborlinen.example.com", "subject": "hello", "body_text": ""}
    assert be.supplier_rule(known, SUPPLIERS, words)[0] is True
    pdf = {"from_email": "x@new.example.com", "subject": "Invoice 7", "body_text": "",
           "attachments": [{"filename": "a.pdf", "content_type": "application/pdf"}]}
    assert be.supplier_rule(pdf, SUPPLIERS, words)[0] is True
    no_word = {**pdf, "subject": "hello"}
    assert be.supplier_rule(no_word, SUPPLIERS, words)[0] is False
    no_file = {"from_email": "x@new.example.com", "subject": "Invoice 7", "body_text": ""}
    assert be.supplier_rule(no_file, SUPPLIERS, words)[0] is False


POS = be.parse_pos("po_ref,supplier,amount,received\n"
                   "P1,Harbor Linen Co,1000.00,yes\nP2,Harbor Linen Co,1000.00,no\n"
                   "P3,Summit Produce Wholesale,1000.00,yes\nP4,Harbor Linen Co,10000.00,yes\n")


@pytest.mark.parametrize("po,total,expect", [
    ("P1", 1000.0, 0),            # on the PO
    ("P1", 1030.0, 0),            # 3% but only 30: both must bite
    ("P1", 1200.0, 1),            # 20% and 200
    ("P4", 10150.0, 0),           # 150 over but only 1.5%: both must bite
    ("P4", 10500.0, 1),           # 5% and 500
    ("P1", 800.0, 1),             # below the PO counts too
])
def test_po_tolerance_needs_both_percent_and_amount(po, total, expect):
    flags = be.po_flags(po, "Harbor Linen Co", total, POS, "USD")
    assert len(flags) == expect, flags


def test_po_missing_not_received_and_wrong_supplier_are_flags():
    assert "not in the PO list" in be.po_flags("ZZ", "Harbor Linen Co", 10, POS, "USD")[0]
    assert "not marked as received" in be.po_flags("P2", "Harbor Linen Co", 1000, POS, "USD")[0]
    assert "different supplier" in be.po_flags("P3", "Harbor Linen Co", 1000, POS, "USD")[0]
    assert be.po_flags(None, "Harbor Linen Co", 1000, POS, "USD") == []
    assert "no PO list loaded" in be.po_flags("P1", "Harbor Linen Co", 1000, None, "USD")[0]


TODAY = date(2026, 6, 3)


@pytest.mark.parametrize("doc,due,urgent", [
    ("invoice", "2026-06-06", True),     # exactly 3 days
    ("invoice", "2026-06-07", False),    # 4 days
    ("invoice", "2026-06-03", True),     # today
    ("invoice", "2026-05-30", True),     # overdue
    ("invoice", None, False),
    ("reminder", "2026-09-01", True),    # a reminder is always urgent
    ("credit_note", "2026-06-04", False),
    ("statement", "2026-06-04", False),
])
def test_urgency_window(doc, due, urgent):
    assert be.urgency(doc, due, TODAY, 3)[0] is urgent


def test_statement_reads_as_a_statement_and_is_not_a_bill():
    doc, explicit = be.detect_doc_type("Statement of account, May", ["Statement number: ST-1"])
    assert (doc, explicit) == ("statement", True)
    bill = be.Bill(supplier="BlueGrid Energy", doc_type="statement", invoice_number="ST-1")
    assert "Statement: no new bill" in be.summary_for(bill)
    assert "(no new bill)" in be.subject_for(bill)
    assert be.needs_extract("statement", {}) is False


def test_boilerplate_at_the_foot_of_an_invoice_does_not_make_it_a_reminder():
    text = "INVOICE\nInvoice number: A1\nTotal due: $5.00\n" + ("x" * 700) + "\npast due accounts is overdue"
    assert be.detect_doc_type("Invoice A1", [text])[0] == "invoice"


def test_labelled_fields_and_amounts():
    out = be.labelled_fields("Invoice number: INV-9\nInvoice date: June 1, 2026\n"
                             "Due date: 06/30/2026\nTotal due: $1,204.50\nPO: NE-3321\n")
    assert out["invoice_number"] == "INV-9" and out["invoice_date"] == "2026-06-01"
    assert out["due_date"] == "2026-06-30" and out["total"] == 1204.5 and out["po_ref"] == "NE-3321"
    assert be.parse_amount("1.204,50") == (1204.5, False)
    assert be.parse_amount("($142.00)") == (142.0, True)
    assert be.parse_date("06/03/2026", dayfirst=True) == "2026-03-06"


def test_einvoice_ubl_and_a_doctype_is_refused():
    ubl = (b'<Invoice xmlns:cbc="x"><cbc:ID>A-1</cbc:ID><cbc:IssueDate>2026-06-01</cbc:IssueDate>'
           b'<cbc:DueDate>2026-06-20</cbc:DueDate><cbc:DocumentCurrencyCode>NOK</cbc:DocumentCurrencyCode>'
           b'<LegalMonetaryTotal><cbc:PayableAmount>10.5</cbc:PayableAmount></LegalMonetaryTotal></Invoice>')
    got = be.parse_einvoice(ubl)
    assert got["invoice_number"] == "A-1" and got["total"] == 10.5 and got["currency"] == "NOK"
    assert be.parse_einvoice(b'<!DOCTYPE x [<!ENTITY a "b">]><Invoice/>') is None
    assert be.parse_einvoice(b"not xml") is None
    cii = (b"<CrossIndustryInvoice><ExchangedDocument><ID>C-1</ID><TypeCode>381</TypeCode>"
           b"</ExchangedDocument></CrossIndustryInvoice>")
    assert be.parse_einvoice(cii)["doc_type"] == "credit_note"


def test_forward_template_is_fixed_text_with_the_facts_only():
    bill = be.Bill(supplier="Harbor Linen Co", invoice_number="INV-1", total=1204.5,
                   currency="NOK", due_date="2026-06-30", department="Housekeeping",
                   gl_code="6210", approver="hk@example.com")
    out = be.render_forward(be.DEFAULT_TEMPLATE, bill, mailbox="reservations",
                            received_at="2026-06-03T08:00:00Z", original_from="a <a@example.com>",
                            original_subject="Invoice", original_text="Hello {{not_a_var}}",
                            attachment_names=["a.pdf"])
    assert out["subject"] == "[Bill] Harbor Linen Co INV-1 NOK 1,204.50 due 2026-06-30"
    assert "Total:           NOK 1,204.50" in out["body"]
    assert "Hello {{not_a_var}}" in out["body"]          # original text is never re-rendered
    assert "{{" not in out["body"].split("--- Original email ---")[0]
