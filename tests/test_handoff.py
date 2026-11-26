"""The inbox-handoff/1 contract (tools/handoff.py) and both ways of getting work."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from inbox_helpers import DAY, REPO_ROOT, fixture_inbound, imap_demo_settings, new_store
import bill_engine as be
import handoff as ho
import inbox_mail
import pipeline
import review as review_tool
import run as run_tool
from core.config import repo_root

needs_pdf = pytest.mark.skipif(not be.pypdf_available(), reason="pypdf is not installed")
KEY_01 = "b536e7a8404f2d73"      # 01-laundry-invoice on reservations@example.com
KEY_03 = "3f013b9d5e228e10"
KEY_05 = "03854c11a00b4dba"


def now_z(minutes_ago: float = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture()
def shared(tmp_path):
    """A copy of fixtures/handoff next to the sandboxed repo, with a fresh router heartbeat."""
    dest = repo_root().parent / "inbox-handoff"
    shutil.copytree(REPO_ROOT / "fixtures" / "handoff", dest)
    (dest / "router.heartbeat.json").write_text(json.dumps(
        {"at": now_z(1), "pass_id": "p1", "mailboxes": ["reservations", "info"]}))
    return dest


def handoff_settings(**kw):
    settings = imap_demo_settings()
    settings.agent["intake"] = {**settings.agent["intake"], "mode": "handoff"}
    settings.agent["handoff"] = {**settings.agent["handoff"], "dir": "../inbox-handoff"}
    for k, v in kw.items():
        setattr(settings, k, v)
    return settings


# ---- keys ------------------------------------------------------------------------------
def test_dedup_key_matches_the_contract_and_the_fixture_files():
    msg = [m for _, m in inbox_mail.fetch_all(imap_demo_settings(), limit=100)
           if m.id == "01-laundry-invoice"][0]
    want = hashlib.sha256(b"reservations@example.com\n01-laundry-invoice@mail.example.com").hexdigest()[:16]
    assert ho.dedup_key(msg, "reservations@example.com") == want == KEY_01
    assert ho.dedup_key(msg, "  Reservations@Example.com ") == want              # case and spaces
    email = inbox_mail.email_block(msg)
    assert ho.dedup_key(email, "reservations@example.com") == want             # a handoff email block
    assert ho.dedup_key(msg, "info@example.com") != want                       # per mailbox
    assert ho.handoff_id_for(want, 2) == f"ho_{want}_2"


def test_dedup_key_without_a_message_id_uses_sender_subject_date_and_body():
    email = {"message_id_header": "", "from_email": "A@Example.com", "subject": "S",
             "received_at": "Wed, 03 Jun 2026 08:12:00 +0000", "body_text": "x" * 900}
    want = hashlib.sha256(("a@example.com\nS\n2026-06-03T08:12:00Z\n" + "x" * 500).encode()).hexdigest()[:16]
    assert ho.dedup_key(email, "reservations@example.com") == want
    assert ho.thread_key("<A1B2@mail.example.com>") == hashlib.sha256(
        b"a1b2@mail.example.com").hexdigest()[:16]


# ---- claims and the handoff files ------------------------------------------------------
def test_claim_email_is_exclusive_and_idempotent_for_the_same_owner(shared):
    settings = handoff_settings()
    assert ho.claim_email("ab" * 8, "inbox-invoices-ai", "", settings) is True
    assert ho.claim_email("ab" * 8, "inbox-invoices-ai", "", settings) is True     # a retry
    assert ho.claim_email("ab" * 8, "inbox-enquiry-ai", "", settings) is False     # someone else
    data = json.loads((shared / "claims" / f"{'ab' * 8}.json").read_text())
    assert data["owner"] == "inbox-invoices-ai" and set(data) == {"dedup_key", "owner", "handoff_id", "at"}
    settings.dry_run = True
    assert ho.claim_email("cd" * 8, "inbox-invoices-ai", "", settings) is True
    assert not (shared / "claims" / f"{'cd' * 8}.json").exists()                   # dry run: no claim


def test_standalone_repo_has_no_folder_and_nothing_is_written_outside_it(tmp_path):
    settings = imap_demo_settings()
    assert ho.claim_email("ab" * 8, "inbox-invoices-ai", "", settings) is True
    assert ho.write_heartbeat("invoices", settings) is None
    assert not (repo_root().parent / "no-handoff-folder").exists()


def test_claim_next_renames_into_claimed_and_leaves_foreign_contracts_alone(shared):
    settings = handoff_settings()
    bad = shared / "queue" / "invoices" / "ho_bad_1.json"
    bad.write_text(json.dumps({"contract": "inbox-handoff/2", "handoff_id": "ho_bad_1"}))
    got = ho.claim_next("invoices", settings=settings)
    assert sorted(h.dedup_key for h in got) == sorted([KEY_01, KEY_03, KEY_05])
    assert all(h.path.parent == shared / "claimed" / "invoices" for h in got)
    assert all(h.data["status"] == "claimed" and h.data["history"][-1]["status"] == "claimed" for h in got)
    assert bad.exists()                                                              # untouched
    assert not list((shared / "queue" / "invoices").glob("ho_b536*"))
    assert not list((shared / "tmp").glob("*"))                                     # atomic: no leftovers
    again = ho.claim_next("invoices", settings=settings)                            # resumes its own
    assert sorted(h.dedup_key for h in again) == sorted([KEY_01, KEY_03, KEY_05])


def test_claim_next_skips_a_file_another_process_took(shared, monkeypatch):
    real = os.rename
    calls = []

    def racy(src, dst):
        calls.append(src)
        if len(calls) == 1:
            raise FileNotFoundError(src)
        return real(src, dst)
    monkeypatch.setattr(os, "rename", racy)
    got = ho.claim_next("invoices", settings=handoff_settings())
    assert len(got) == 2                                                             # one lost the race


def test_claim_next_dry_run_reads_but_moves_nothing(shared):
    settings = handoff_settings()
    settings.dry_run = True
    assert len(ho.claim_next("invoices", settings=settings)) == 3
    assert len(list((shared / "queue" / "invoices").glob("*.json"))) == 3
    assert not (shared / "claimed").exists()


def test_missing_folder_is_one_readable_line():
    with pytest.raises(ho.HandoffError) as exc:
        ho.claim_next("invoices", settings=handoff_settings())
    assert str(exc.value) == ("handoff folder ../inbox-handoff not found: run inbox-router-ai "
                              "setup or set intake.mode: imap")


def test_finish_moves_to_done_and_rewrites_in_place(shared):
    settings = handoff_settings()
    h = ho.claim_next("invoices", settings=settings)[0]
    done = ho.finish(h, {"outcome": "drafted", "item_id": "i1", "review_status": "pending_review",
                         "summary": "Queued the forward"}, settings=settings)
    assert done.parent.parent == shared / "done" / "invoices" and done.exists()
    assert not (shared / "claimed" / "invoices" / done.name).exists()
    data = json.loads(done.read_text())
    assert data["status"] == "done" and data["result"]["outcome"] == "drafted"
    assert data["result"]["by"] == "inbox-invoices-ai" and data["result"]["quote_id"] == ""
    loaded = ho.load_handoff(h.handoff_id, settings=settings)
    again = ho.finish(loaded, {"outcome": "sent", "item_id": "i1", "review_status": "sent",
                               "summary": "Forwarded"}, settings=settings)
    assert again == done
    data = json.loads(done.read_text())
    assert data["result"]["outcome"] == "sent" and len(data["history"]) == 4
    assert len(list((shared / "done" / "invoices").rglob("*.json"))) == 1


def test_return_to_router_writes_returned_with_a_skipped_result(shared):
    settings = handoff_settings()
    h = ho.claim_next("invoices", settings=settings)[0]
    path = ho.return_to_router(h, "not a supplier bill", settings)
    data = json.loads(path.read_text())
    assert path == shared / "returned" / f"{h.handoff_id}.json"
    assert data["status"] == "returned" and data["result"]["outcome"] == "skipped"
    assert data["result"]["summary"] == "not a supplier bill"
    assert not (shared / "claimed" / "invoices" / path.name).exists()


def test_resolve_intake_auto_follows_the_router_heartbeat(shared):
    settings = handoff_settings()
    settings.agent["intake"]["mode"] = "auto"
    assert ho.resolve_intake(settings) == "handoff"
    (shared / "router.heartbeat.json").write_text(json.dumps({"at": now_z(40)}))
    mode, why = ho.intake_reason(settings)
    assert mode == "imap" and "last seen 40 min ago" in why
    (shared / "router.heartbeat.json").unlink()
    assert ho.resolve_intake(settings) == "imap"
    (shared / "CONTRACT").write_text("inbox-handoff/9\n")
    assert ho.intake_reason(settings)[0] == "imap"
    settings.agent["intake"]["mode"] = "imap"
    assert ho.resolve_intake(settings) == "imap"


def test_heartbeat_is_written_each_pass_but_not_on_a_dry_run(shared):
    settings = handoff_settings()
    settings.dry_run = True
    assert ho.write_heartbeat("invoices", settings) is None
    settings.dry_run = False
    path = ho.write_heartbeat("invoices", settings)
    data = json.loads(path.read_text())
    assert path == shared / "agents" / "invoices.heartbeat.json"
    assert data["slug"] == "inbox-invoices-ai" and data["mode"] == "shadow" and data["at"].endswith("Z")


def test_threads_and_quotes_round_trip(shared):
    settings = handoff_settings()
    path = ho.register_thread("<Sent1@mail.example.com>", "invoices", "item-1", "", settings)
    assert path.name == ho.thread_key("<sent1@mail.example.com>") + ".json"
    assert ho.is_known_thread({"in_reply_to": "<sent1@mail.example.com>"}, settings)
    assert not ho.is_known_thread({"in_reply_to": "<other@mail.example.com>"}, settings)
    q = {"quote_id": "Q-ENQ-20260602-0007", "agent": "enquiry", "guest_email": "dana@example.com"}
    ho.write_quote(q, settings)
    assert [x["quote_id"] for x in ho.read_quotes("open", settings)] == ["Q-ENQ-20260602-0007"]
    ho.update_quote("Q-ENQ-20260602-0007", settings, status="replied")
    assert ho.read_quotes("open", settings) == []
    assert ho.read_quotes("replied", settings)[0]["contract"] == "inbox-handoff/1"
    assert len(ho.read_quotes(None, settings)) == 1
    with pytest.raises(ho.HandoffError):
        ho.update_quote("Q-NOPE", settings, status="x")


def test_quote_ids_never_count_on_a_dry_run(tmp_path):
    store = new_store(imap_demo_settings(), tmp_path)
    assert ho.make_quote_id("enq", store, day="2026-06-02", dry_run=True) == "Q-ENQ-20260602-0001"
    assert ho.make_quote_id("enq", store, day="2026-06-02", dry_run=True) == "Q-ENQ-20260602-0001"
    assert ho.make_quote_id("enq", store, day="2026-06-02") == "Q-ENQ-20260602-0001"
    assert ho.make_quote_id("enq", store, day="2026-06-02") == "Q-ENQ-20260602-0002"


# ---- the two intakes -------------------------------------------------------------------
@needs_pdf
def test_handoff_pass_processes_the_queue_and_writes_done_files(shared, tmp_path):
    settings = handoff_settings()
    store = new_store(settings, tmp_path)
    code, stats = run_tool.one_pass(settings, store, limit=20, provider="mock", today=DAY)
    assert code == 0 and stats["processed"] == 3 and stats["needs_human"] == 1
    assert not list((shared / "queue" / "invoices").glob("*.json"))
    assert not list((shared / "claimed" / "invoices").glob("*.json"))
    done = {json.loads(p.read_text())["dedup_key"]: json.loads(p.read_text())
            for p in (shared / "done" / "invoices").rglob("*.json")}
    assert done[KEY_01]["result"]["outcome"] == "drafted"
    assert done[KEY_05]["result"]["review_status"] == "pending_review"
    assert done[KEY_03]["result"]["outcome"] == "needs_human"
    assert done[KEY_01]["result"]["item_id"] == store.get_by_external("email", KEY_01).id
    assert (shared / "agents" / "invoices.heartbeat.json").exists()
    # the router's claim stays; this agent made none of its own in handoff mode
    assert json.loads((shared / "claims" / f"{KEY_01}.json").read_text())["owner"] == "inbox-router-ai"


@needs_pdf
def test_same_email_gives_the_same_item_by_handoff_and_by_imap(shared, tmp_path):
    h_settings = handoff_settings()
    h_store = new_store(h_settings, tmp_path, "handoff.db")
    run_tool.one_pass(h_settings, h_store, limit=20, provider="mock", today=DAY)
    i_settings = imap_demo_settings()
    i_store = new_store(i_settings, tmp_path, "imap.db")
    for stem, key in (("01-laundry-invoice", KEY_01), ("05-elevator-einvoice", KEY_05),
                      ("03-bank-change", KEY_03)):
        by_imap = pipeline.process(i_settings, i_store, fixture_inbound(i_settings, stem),
                                   provider="mock", today=DAY).item
        by_handoff = h_store.get_by_external("email", key)
        assert by_imap.external_id == by_handoff.external_id == key and by_imap.source == "email"
        assert by_imap.review_status == by_handoff.review_status
        assert by_imap.intent == by_handoff.intent
        assert by_imap.draft["subject"] == by_handoff.draft["subject"]
        assert by_imap.draft["held_reasons"][:1] == by_handoff.draft["held_reasons"][:1]
        if stem != "03-bank-change":   # the held email carries the router's or the gate's own words
            assert by_imap.draft["body"] == by_handoff.draft["body"]
    rows = lambda s: sorted(tuple(map(str, r)) for r in s.db.execute(     # noqa: E731
        "SELECT supplier, invoice_number, doc_type, total, due_date, status FROM bills"))
    assert rows(i_store) == rows(h_store)


def test_an_email_already_handled_by_imap_is_finished_not_redone(shared, tmp_path):
    settings = handoff_settings()
    store = new_store(settings, tmp_path)
    item = pipeline.process(imap_demo_settings(), store,
                            fixture_inbound(imap_demo_settings(), "05-elevator-einvoice"),
                            provider="mock", today=DAY).item
    code, stats = run_tool.one_pass(settings, store, limit=20, provider="mock", today=DAY)
    assert code == 0
    done = [json.loads(p.read_text()) for p in (shared / "done" / "invoices").rglob("*.json")]
    mine = next(d for d in done if d["dedup_key"] == KEY_05)
    assert mine["result"]["item_id"] == item.id
    assert store.db.execute("SELECT COUNT(*) AS n FROM items WHERE external_id=?", (KEY_05,)).fetchone()["n"] == 1


def test_a_file_for_another_intent_goes_back_to_the_router(shared, tmp_path):
    path = shared / "queue" / "invoices" / f"ho_{KEY_01}_1.json"
    data = json.loads(path.read_text())
    data["route"]["intent"] = "rate_availability"
    path.write_text(json.dumps(data))
    settings = handoff_settings()
    store = new_store(settings, tmp_path)
    run_tool.one_pass(settings, store, limit=20, provider="mock", today=DAY)
    returned = json.loads((shared / "returned" / f"ho_{KEY_01}_1.json").read_text())
    assert returned["status"] == "returned" and "rate_availability" in returned["result"]["summary"]
    assert store.get_by_external("email", KEY_01) is None


@needs_pdf
def test_needs_person_from_the_router_lands_as_needs_human(shared, tmp_path):
    path = shared / "queue" / "invoices" / f"ho_{KEY_01}_1.json"
    data = json.loads(path.read_text())
    data["route"].update(needs_person=True, reasons=["the router saw an unusual attachment"])
    path.write_text(json.dumps(data))
    settings = handoff_settings()
    store = new_store(settings, tmp_path)
    run_tool.one_pass(settings, store, limit=20, provider="mock", today=DAY)
    item = store.get_by_external("email", KEY_01)
    assert item.review_status == "needs_human"
    assert "the router saw an unusual attachment" in item.draft["held_reasons"]


@needs_pdf
def test_review_decisions_rewrite_the_done_file(shared, tmp_path):
    settings = handoff_settings()
    store = new_store(settings, tmp_path)
    run_tool.one_pass(settings, store, limit=20, provider="mock", today=DAY)
    item = store.get_by_external("email", KEY_01)
    review_tool.approve(store, item.id)
    pipeline.refresh_done(settings, store.get_item(item.id))
    done = next(p for p in (shared / "done" / "invoices").rglob(f"ho_{KEY_01}_1.json"))
    data = json.loads(done.read_text())
    assert data["result"]["review_status"] == "approved" and data["history"][-1]["status"] == "done"
    assert len(list((shared / "done" / "invoices").rglob("*.json"))) == 3         # rewritten, not added


def test_imap_mode_skips_an_email_another_agent_already_claimed(shared, tmp_path):
    settings = imap_demo_settings()
    settings.agent["handoff"]["dir"] = "../inbox-handoff"
    key = ho.dedup_key([m for _, m in inbox_mail.fetch_all(settings, limit=100)
                        if m.id == "04-overdue-reminder"][0], "info@example.com")
    (shared / "claims" / f"{key}.json").write_text(json.dumps(
        {"dedup_key": key, "owner": "inbox-enquiry-ai", "handoff_id": "", "at": now_z()}))
    store = new_store(settings, tmp_path)
    out = pipeline.process(settings, store, fixture_inbound(settings, "04-overdue-reminder"),
                           provider="mock", today=DAY)
    assert out.item.review_status == "skipped" and out.summary == "claimed by another agent"
    assert out.item.draft is None


def test_main_prints_one_line_when_the_handoff_folder_is_missing(capsys, monkeypatch):
    monkeypatch.setenv("AGENT_MODE", "shadow")
    settings_dir = os.environ["AGENT_CONFIG_DIR"]
    cfg = Path(settings_dir) / "agent.yaml"
    cfg.write_text(cfg.read_text().replace("mode: auto", "mode: handoff", 1))
    assert run_tool.main(["--once", "--provider", "mock"]) == 1
    err = capsys.readouterr().err.strip().splitlines()[-1]
    assert err == ("handoff folder ../inbox-handoff not found: run inbox-router-ai setup "
                   "or set intake.mode: imap")
