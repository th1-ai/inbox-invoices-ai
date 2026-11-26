# How Inbox Invoices AI works

Inbox Invoices AI ("The Bill Router") reads supplier bills, credit notes,
statements and payment reminders that land in your mailboxes. It reads them,
checks them, codes them and forwards them to your accounts mailbox. It never
pays, approves or changes a bill, and it never writes to a supplier.

The design rule is the same in every agent of this family: rules, formulas and
thresholds decide. The model only reads free text (the gate and the extract
tasks). The forward email is a fixed template, not model prose.

## The loop

```mermaid
flowchart TD
    A[tools/run.py --once] --> B{intake mode}
    B -- handoff --> C[claim files in queue/invoices/]
    B -- imap --> D[fetch unread mail, read-only]
    D --> E[prefilter: auto mail, own mail, newsletter]
    E -- ignore --> X[item skipped]
    E --> F{supplier rule hits?}
    F -- no --> G[LLM gate: is it a bill?]
    G -- not mine --> X
    F -- yes --> H[claim the email]
    G -- mine --> H
    C --> I[read the bill]
    H --> I
    I --> J[body + PDF text + XML e-invoice, LLM extract for missing fields]
    J --> K{readable?}
    K -- no --> N[needs_human: could not read]
    K -- yes --> L[supplier lookup in knowledge/suppliers.csv]
    L -- unknown --> O[needs_human: unknown supplier]
    L --> P[fraud signals]
    P -- any --> Q[needs_human: possible payment fraud]
    P --> R[duplicate check]
    R -- duplicate --> S[item skipped: duplicate of bill N]
    R --> T[PO check flags, urgency]
    T --> U[forward draft to accounts, pending_review]
    U --> V[bills row + register]
    V --> W[handoff file finished]
```

## What runs when

| Workflow | Command | Cadence (from `schedule:`) | Provider |
|---|---|---|---|
| Route bills | `python3 tools/run.py --once` | every 10 minutes (`main`) | `llm.provider` (gate and extract only) |
| Review | `python3 tools/review.py list` | by hand | none |
| Send approved forwards | `python3 tools/review.py send` | by hand, or `autonomy.forward_bill: send` | none |
| Report | `python3 tools/report.py` | by hand | none |

## Two ways to get work (`intake.mode`)

- `imap`: the agent fetches its own mail from `mailboxes:` (read-only), runs
  the shared prefilter, then the supplier rule, then the LLM gate.
- `handoff`: the router (`inbox-router-ai`) wrote a file in
  `../inbox-handoff/queue/invoices/`. The agent claims it by renaming it.
- `auto` (default): `handoff` when the folder has `CONTRACT` reading
  `inbox-handoff/1` and a router heartbeat younger than
  `handoff.router_stale_minutes`; otherwise `imap`. The choice is logged on
  every pass.

Both paths build the same item for the same email: `source = "email"`,
`external_id = dedup_key`. The unique key in `core.store` makes a double feed
impossible. The contract is in `tools/handoff.py`.

## Modes

`mode: shadow` (default) blocks the forward. The draft is saved on the item and
printed by `make review`. Approve, edit and reject record the decision only.
`mode: live` sends approved forwards. After go-live `autonomy.forward_bill: send`
lets the routine forward go out without a click. Fraud, unknown supplier and
unreadable bills never go out on their own, whatever the setting.

## Idempotency

| Guard | What it stops |
|---|---|
| `(source, external_id)` unique on `items` | the same email twice, by any intake path |
| `store.already_processed()` | a re-run re-reading yesterday's mail |
| `claims/<dedup_key>.json` (`O_EXCL`) | two agents on one email |
| unique `(supplier, invoice_number)` on invoices and credit notes (duplicate rows are excluded from the index) | the same bill twice |
| unique `sha256` on `bill_files` | the same file twice under a new number |
| atomic claim before send (`store.claim_for_send`) | a double forward |
| `--dry-run` | writes nothing: no item, no handoff file, no claim, no heartbeat |

The one exception to "nothing written" on `--dry-run`: the `runs` table gains one
row flagged `dry_run`.

## Resumable stages

With the `interactive` provider a later model call can pend after an earlier one
resolved. Each stage result is cached on the item in keys that start with `_`
(`_gate_cache`, `_extract_cache`). A retry resumes at the stage that is missing.
The router claim is created only after the gate resolved, so a pending gate
leaves no claim behind.

## Data model

- `items` (core): one row per email, `kind = bill_forward`. `draft_json` holds the forward.
- `bills`: one row per read bill (supplier, number, type, dates, total, department, GL code, flags, status).
- `bill_files`: one row per attachment (name, type, `sha256` unique, path).

## Design decisions (where the spec was silent or needed a choice)

1. **Fixed clock for the demo.** `tools/demo.py` runs with the date 2026-06-03 so
   the output is the same every time. Real runs use the hotel's local date.
2. **Labelled-line reading before the model.** A PDF or email with lines such as
   `Invoice number:`, `Due date:` and `Total due:` is read by rules. The model is
   called only when the invoice number or the total is still missing.
3. **Unique key.** Unique `(supplier, invoice_number)` applies to invoices and
   credit notes only. A reminder or a statement carries the number of an earlier
   bill and must not count as a duplicate of it. Reminders and statements are
   de-duplicated by file hash only.
4. **Forward subject.** `[Bill] <supplier> <number> <total> due <due_date>`.
   A statement reads `[Bill] <supplier> statement <number> (no new bill)` and a
   credit note `[Bill] <supplier> credit note <number> <total>`. An urgent bill
   gets `[URGENT] ` in front.
5. **Bank numbers.** `core.redact` masks IBANs on ingestion to
   `[IBAN REDACTED ****1234]`. The agent masks labelled account numbers the same
   way and compares only the last 4 digits with `iban_last4`.
6. **Forward guard.** The forward uses the guard action `forward_bill`, not
   `send_email`, because it is internal. Shadow and `--dry-run` still block it. The
   code refuses any recipient other than `invoices.accounts_mailbox` (and the
   supplier's own `approver_email` when `invoices.cc_approver` is on).
7. **Fixtures live in `fixtures/inbound/`** (the folder the core mock reads and
   the validator counts). `tools/inbox_mail.py` adds attachments and headers to
   the mock adapter.
8. **Handoff folder is never created by this agent.** The router creates it. The
   agent writes its heartbeat only when the folder exists, so a standalone repo
   writes nothing outside its own folder.
9. **Language.** The forward is internal and uses the hotel's first language. The
   original email text is quoted unchanged. Nothing is written to a supplier.
10. **No OCR.** A scanned PDF has no text layer. It goes to a person.
11. **A fraud signal skips the model.** When the rules already hold an email for a
    payment-fraud signal, the `extract` task is not called. The email goes to a person
    either way. A held item still gets a draft forward, with the warning on top.
12. **A duplicate by file hash is decided before the model is called**, but only when no
    fraud signal and no router or gate warning exists. A resend that carries a bank change
    is never hidden as a duplicate.
13. **A held bill takes part in the duplicate check.** A second email with the same
    supplier and number as a held bill reads "duplicate of bill N". The person who clears
    the held bill clears both.
14. **The sender look-alike signal also fires when the supplier matched by tax id**, not
    only by name. A supplier that writes from its accountant's domain is held once; add
    that address as a second row in `knowledge/suppliers.csv`.
15. **`Reply-To` header.** core keeps nine headers and `Reply-To` is not one of them. The
    fraud check needs it, so `tools/inbox_mail.py` adds it (see "Core requests" in the
    build report).
16. **Auto forward bypasses the adapter's own `send_email` guard on purpose.** The forward
    runs its own guard (`forward_bill`), checks the recipient, and is still blocked by
    shadow mode and `--dry-run`. This is what lets `autonomy.forward_bill: send` work
    without removing `send_email` from `review.require_approval_for`.
17. **Done files are rewritten, not appended.** A later approve, edit, reject or send
    rewrites the same done file and adds one history line.

## Files

| File | Job |
|---|---|
| `tools/bill_engine.py` | the rules: supplier match, fraud signals, PO flags, urgency, reading, the forward template |
| `tools/pipeline.py` | one email in, one decision out; the `bills` tables; the forward; the register |
| `tools/handoff.py` | the `inbox-handoff/1` contract |
| `tools/inbox_mail.py` | several mailboxes, the mock mailbox with attachments, the `Reply-To` header |
| `tools/inbox_config.py` | loads settings and refuses unsafe `autonomy:` keys |
| `tools/run.py`, `review.py`, `report.py`, `doctor.py`, `demo.py`, `schedule.py` | the commands |
