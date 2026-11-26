"""The whole decision for one email, on the fixtures, with provider=mock."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from inbox_helpers import (DAY, fixture_inbound, imap_demo_settings, live_settings, new_store,
                           run_fixture)
import bill_engine as be
import inbox_config
import inbox_mail
import pipeline
import review as review_tool
from core.config import ConfigError, repo_root
from core.llm import LLMPendingInteractive
from core.review import WriteBlocked

needs_pdf = pytest.mark.skipif(not be.pypdf_available(), reason="pypdf is not installed")


@pytest.fixture()
def env(tmp_path):
    settings = imap_demo_settings()
    return settings, new_store(settings, tmp_path)


def _out(stem, env, **kw):
    settings, store = env
    return run_fixture(settings, store, stem, **kw)


@needs_pdf
def test_known_supplier_pdf_is_coded_and_queued_for_accounts(env):
    out = _out("01-laundry-invoice", env)
    item = out.item
    assert item.review_status == "pending_review" and item.intent == "supplier_invoice"
    draft = item.draft
    assert draft["to"] == "accounts@example.com"
    assert draft["subject"] == "[Bill] Harbor Linen Co INV-2041 USD 1,204.50 due 2026-06-30"
    assert "Housekeeping" in draft["body"] and "GL code:         6210" in draft["body"]
    assert draft["body"].splitlines()[0].startswith("Harbor Linen Co: invoice INV-2041")
    assert draft["attachment_names"] == ["INV-2041.pdf"]


@needs_pdf
def test_same_invoice_twice_is_a_duplicate_by_hash_then_by_number(env):
    settings, store = env
    first = run_fixture(settings, store, "01-laundry-invoice")
    again = run_fixture(settings, store, "02-laundry-invoice-resent")
    assert again.item.review_status == "skipped"
    assert again.summary == f"duplicate of bill {first.bill_id}"
    # same number, different file: still a duplicate (by number)
    inbound = fixture_inbound(settings, "01-laundry-invoice")
    inbound.dedup_key = "f" * 16
    inbound.files[0].sha256 = "0" * 64
    other = pipeline.process(settings, store, inbound, provider="mock", today=DAY)
    assert other.item.review_status == "skipped" and "duplicate of bill" in other.summary
    rows = store.db.execute("SELECT status FROM bills ORDER BY id").fetchall()
    assert [r["status"] for r in rows] == ["ready", "duplicate", "duplicate"]


def test_bank_change_email_is_held_with_every_signal_and_never_routine(env):
    out = _out("03-bank-change", env)
    item = out.item
    assert item.review_status == "needs_human"
    reasons = item.draft["held_reasons"]
    assert reasons[0] == "possible payment fraud: bank details differ"
    body = item.draft["body"]
    assert body.startswith("HELD FOR A PERSON")
    for fragment in ("changed bank details", "ending 3459 differs", "look-alike", "reply-to"):
        assert fragment in body
    assert item.draft["subject"].startswith("[CHECK] [Bill] Harbor Linen Co")


def test_unknown_supplier_and_scanned_pdf_go_to_a_person(env):
    unknown = _out("07-unknown-supplier", env).item
    assert unknown.review_status == "needs_human"
    assert unknown.draft["held_reasons"] == ["unknown supplier"]
    scanned = _out("08-scanned-invoice", env).item
    assert scanned.review_status == "needs_human"
    assert scanned.draft["held_reasons"] == ["could not read the attachment"]


def test_pdf_without_the_pdf_library_goes_to_a_person(env, monkeypatch):
    monkeypatch.setattr(be, "pypdf_available", lambda: False)
    item = _out("01-laundry-invoice", env).item
    assert item.review_status == "needs_human"
    assert item.draft["held_reasons"] == ["could not read the attachment"]


def test_iban_is_masked_in_drafts_payloads_events_and_logs(env):
    settings, store = env
    for stem in ("01-laundry-invoice", "03-bank-change", "05-elevator-einvoice"):
        item = _out(stem, env).item
        blob = json.dumps([item.draft, item.payload])
        assert "GB94" not in blob and "0934 59" not in blob and "GB82" not in blob
    events = json.dumps([e for e in store.db.execute("SELECT detail_json FROM events").fetchall()
                         for e in [e["detail_json"]]])
    assert "GB94" not in events and "GB15" not in events
    logs = "".join(p.read_text() for p in (repo_root() / "data" / "logs").glob("*.jsonl"))
    assert "GB94" not in logs and "GB82" not in logs and "0934 59" not in logs


def test_overdue_reminder_is_urgent_and_the_model_fills_the_gaps(env, monkeypatch):
    calls = []
    real = pipeline.complete
    monkeypatch.setattr(pipeline, "complete", lambda task, *a, **k: (calls.append(task) or real(task, *a, **k)))
    item = _out("04-overdue-reminder", env).item
    assert calls == ["extract"]                       # the rules could not read it; the model did
    assert item.review_status == "pending_review" and item.draft["urgent"] is True
    assert item.draft["subject"] == "[URGENT] [Bill] Summit Produce Wholesale SP-77310 USD 2,318.40 due 2026-06-02"
    assert "URGENT: payment reminder from the supplier" in item.draft["body"]


@needs_pdf
def test_labelled_bill_makes_no_model_call_and_body_has_no_model_text(env, monkeypatch):
    monkeypatch.setattr(pipeline, "complete", lambda *a, **k: pytest.fail("the model was called"))
    item = _out("01-laundry-invoice", env).item
    assert item.review_status == "pending_review"
    # every line of the forward is the fixed template or a fact from the bill or the email
    head = item.draft["body"].split("--- Original email ---")[0]
    assert "Duplicate check: passed (not seen before)" in head


def test_xml_einvoice_over_its_po_is_forwarded_with_the_flag(env):
    item = _out("05-elevator-einvoice", env).item
    assert item.review_status == "pending_review"
    assert "PO NE-3321: bill is 5.0% (USD 240.00) above the PO amount of USD 4,800.00" in item.draft["body"]
    assert item.draft["subject"] == "[Bill] Northside Elevator Service INV-2026-0412 USD 5,040.00 due 2026-06-20"


@needs_pdf
def test_statement_is_forwarded_but_is_not_a_bill_and_credit_note_is_labelled(env):
    settings, store = env
    stmt = _out("06-energy-statement", env).item
    assert stmt.review_status == "pending_review" and "no new bill" in stmt.draft["subject"]
    credit = _out("11-produce-credit-note", env).item
    assert credit.draft["subject"] == "[Bill] Summit Produce Wholesale credit note CN-5520 USD 142.00"
    from report import gather
    stats = gather(store)
    assert stats["statements"] == 1 and stats["bills"] == 1      # the credit note; not the statement


def test_not_a_bill_is_skipped_by_the_gate_and_auto_mail_by_the_prefilter(env):
    guest = _out("09-guest-enquiry", env).item
    assert guest.review_status == "skipped" and guest.payload["_gate_cache"]["decided_by"] == "llm"
    auto = _out("10-out-of-office", env).item
    assert auto.review_status == "skipped" and auto.payload["_gate_cache"]["decided_by"] == "prefilter"
    assert guest.draft is None and auto.draft is None


def test_money_uses_the_hotel_currency(env):
    settings, store = env
    settings.hotel.currency = "NOK"
    inbound = fixture_inbound(settings, "04-overdue-reminder")
    inbound.email["body_text"] = ("Invoice number: SP-1\nDue date: 2026-07-01\n"
                                  "Total due: 1.204,50\n")
    inbound.email["subject"] = "Invoice SP-1"
    item = pipeline.process(settings, store, inbound, provider="mock", today=DAY).item
    assert item.draft["subject"] == "[Bill] Summit Produce Wholesale SP-1 NOK 1,204.50 due 2026-07-01"


def test_rerun_never_double_processes(env):
    settings, store = env
    first = run_fixture(settings, store, "04-overdue-reminder")
    again = run_fixture(settings, store, "04-overdue-reminder")
    assert again.did_work is False and again.item.id == first.item.id
    assert store.db.execute("SELECT COUNT(*) AS n FROM bills").fetchone()["n"] == 1


def test_interactive_pause_resumes_at_the_missing_stage_and_leaves_no_claim(tmp_path):
    settings = imap_demo_settings()
    shared = tmp_path / "shared"
    for sub in ("claims", "agents"):
        (shared / sub).mkdir(parents=True)
    settings.agent["handoff"] = {**settings.agent["handoff"], "dir": str(shared)}
    store = new_store(settings, tmp_path)
    with pytest.raises(LLMPendingInteractive):                    # the gate pends on a guest email
        run_fixture(settings, store, "09-guest-enquiry", provider="interactive")
    assert list((shared / "claims").iterdir()) == []              # no claim before the gate resolves
    pending = sorted((repo_root() / "data" / "pending").glob("gate-*.prompt.md"))
    assert pending
    answer = pending[0].with_name(pending[0].name.replace(".prompt.md", ".answer.json"))
    answer.write_text(json.dumps({"is_mine": True, "intent": "supplier_invoice", "confidence": 0.95,
                                  "needs_person": False, "reasons": ["looks like a bill"]}))
    with pytest.raises(LLMPendingInteractive):                    # now the extract stage pends
        run_fixture(settings, store, "09-guest-enquiry", provider="interactive")
    item = store.list_items(kind="bill_forward")[0]
    assert item.review_status == "new" and item.payload["_gate_cache"]["is_mine"] is True
    assert len(list((shared / "claims").iterdir())) == 1          # claimed once the gate resolved


# ---- the one outbound action ----------------------------------------------------------
@needs_pdf
def test_fraud_unknown_supplier_and_unreadable_never_auto_forward_even_on_send(tmp_path):
    settings = live_settings(forward_bill="send")
    store = new_store(settings, tmp_path)
    for stem in ("03-bank-change", "07-unknown-supplier", "08-scanned-invoice"):
        item = run_fixture(settings, store, stem).item
        assert item.review_status == "needs_human", stem
    outbox = repo_root() / "data" / "exports" / "sent_email.jsonl"
    assert not outbox.exists()
    ok = run_fixture(settings, store, "01-laundry-invoice").item        # the routine one goes
    assert ok.review_status == "auto_sent"
    sent = [json.loads(line) for line in outbox.read_text().splitlines()]
    assert len(sent) == 1 and sent[0]["to"] == ["accounts@example.com"]
    assert sent[0]["subject"].startswith("[Bill] Harbor Linen Co INV-2041")
    assert sent[0]["body"].rstrip().endswith("A person checks every bill before it is paid.")


@needs_pdf
def test_shadow_blocks_the_forward_even_after_approval(tmp_path):
    settings = imap_demo_settings()
    store = new_store(settings, tmp_path)
    item = run_fixture(settings, store, "01-laundry-invoice").item
    review_tool.approve(store, item.id)
    result = pipeline.send_approved(settings, store)
    assert result["blocked"] == 1 and result["sent"] == 0
    assert store.get_item(item.id).review_status == "approved"          # the approval stands
    assert not (repo_root() / "data" / "exports" / "sent_email.jsonl").exists()


@needs_pdf
def test_live_approve_send_marks_bill_forwarded_and_writes_the_register(tmp_path):
    settings = live_settings()
    store = new_store(settings, tmp_path)
    item = run_fixture(settings, store, "01-laundry-invoice").item
    assert item.review_status == "pending_review"                        # draft by default
    review_tool.approve(store, item.id)
    result = pipeline.send_approved(settings, store)
    assert result["sent"] == 1
    assert store.get_item(item.id).review_status == "sent"
    assert store.db.execute("SELECT status FROM bills").fetchone()["status"] == "forwarded"
    register = (repo_root() / "data" / "exports" / "bills-register.csv").read_text()
    assert "INV-2041" in register and register.startswith("forwarded_at,bill_id")


def test_the_forward_can_only_go_to_the_accounts_mailbox(tmp_path):
    settings = live_settings()
    store = new_store(settings, tmp_path)
    item = run_fixture(settings, store, "04-overdue-reminder").item
    store.set_fields(item.id, draft={**item.draft, "to": "billing@summitproduce.example.com"})
    with pytest.raises(pipeline.ForwardRefused):
        pipeline.forward_item(settings, store, store.get_item(item.id))
    store.set_fields(item.id, draft={**item.draft, "cc": ["stranger@example.com"]})
    with pytest.raises(pipeline.ForwardRefused):
        pipeline.forward_item(settings, store, store.get_item(item.id))


def test_unsafe_autonomy_config_is_refused_with_one_line():
    settings = imap_demo_settings()
    settings.agent["autonomy"] = {"forward_bill": "send", "reply_supplier": "send"}
    with pytest.raises(ConfigError, match="autonomy.reply_supplier cannot be send"):
        inbox_config.validate(settings)
    settings.agent["autonomy"] = {"forward_bill": "send"}
    inbox_config.validate(settings)                                       # the one allowed send
    settings.agent["invoices"] = {**settings.agent["invoices"], "accounts_mailbox": "nope"}
    with pytest.raises(ConfigError, match="accounts_mailbox"):
        inbox_config.validate(settings)


def test_dry_run_writes_nothing_but_a_runs_row(tmp_path):
    import run as run_tool
    settings = imap_demo_settings()
    settings.dry_run = True
    store = new_store(settings, tmp_path)
    code, stats = run_tool.one_pass(settings, store, limit=50, provider="mock", today=DAY)
    assert code == 0 and stats["processed"] > 0
    assert store.db.execute("SELECT COUNT(*) AS n FROM items").fetchone()["n"] == 0
    assert store.db.execute("SELECT COUNT(*) AS n FROM bills").fetchone()["n"] == 0
    runs = store.db.execute("SELECT stats_json FROM runs").fetchall()
    assert len(runs) == 1 and '"dry_run": true' in runs[0]["stats_json"]
    assert not (repo_root() / "data" / "attachments").exists()


def test_every_mailbox_message_is_assigned_by_recipient_with_attachments_and_headers():
    settings = imap_demo_settings()
    pairs = inbox_mail.fetch_all(settings, limit=100)
    boxes = {msg.id: box.name for box, msg in pairs}
    assert boxes["01-laundry-invoice"] == "reservations" and boxes["04-overdue-reminder"] == "info"
    msg = next(m for _, m in pairs if m.id == "01-laundry-invoice")
    assert msg.attachments[0].filename == "INV-2041.pdf" and msg.attachments[0].data
    assert msg.extra["headers"]["Message-ID"] == "<01-laundry-invoice@mail.example.com>"


def test_cc_approver_is_added_only_to_clean_bills(tmp_path):
    settings = imap_demo_settings()
    settings.agent["invoices"] = {**settings.agent["invoices"], "cc_approver": True}
    store = new_store(settings, tmp_path)
    assert run_fixture(settings, store, "05-elevator-einvoice").item.draft["cc"] == ["engineering@example.com"]
    assert run_fixture(settings, store, "03-bank-change").item.draft["cc"] == []
    assert run_fixture(settings, store, "07-unknown-supplier").item.draft["cc"] == []


def test_a_person_can_approve_a_held_item_after_checking_it(tmp_path):
    settings = live_settings(forward_bill="send")
    store = new_store(settings, tmp_path)
    held = run_fixture(settings, store, "07-unknown-supplier").item
    assert held.review_status == "needs_human"
    review_tool.approve(store, held.id)                                   # a person's OK
    assert pipeline.send_approved(settings, store)["sent"] == 1
    sent = [json.loads(x) for x in (repo_root() / "data" / "exports" / "sent_email.jsonl").read_text().splitlines()]
    assert sent[0]["to"] == ["accounts@example.com"] and sent[0]["subject"].startswith("[CHECK]")


def test_report_totals_net_credit_notes_and_skip_held_bills(env):
    settings, store = env
    for stem in ("04-overdue-reminder", "11-produce-credit-note", "07-unknown-supplier",
                 "05-elevator-einvoice"):
        run_fixture(settings, store, stem)
    from report import gather
    stats = gather(store)
    assert stats["by_department"] == {"Maintenance": 5040.0, "Food and Beverage": -142.0}
    assert stats["held"] == 1 and stats["reminders"] == 1
