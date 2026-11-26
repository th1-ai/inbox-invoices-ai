# Workflow: route supplier bills to accounts

Objective: every supplier bill, credit note, statement and payment reminder that lands
in a scanned mailbox ends up in the accounts mailbox as a coded forward, or in front
of a person with a warning. This is the main loop (`schedule.main`, every 10 minutes).

## Run it

```bash
make run                       # one pass
make run ARGS="--dry-run"      # compute everything, write nothing
make run ARGS="--limit 5"
```

With `llm.provider: interactive` a run can stop with exit code 3 and a parked prompt in
`data/pending/`. Read the `.prompt.md`, write the answer as JSON to the matching
`.answer.json`, then run the same command again. The finished stages are kept, so
nothing is asked twice.

## What a pass does, in order

1. **Choose the intake.** `handoff` when the router's folder is alive, else `imap`. The
   pass logs which and why (`intake: handoff (router seen 3 min ago)`).
2. **Intake gate (imap only).** The shared prefilter drops auto mail, the hotel's own
   mail and newsletters. A known supplier sender, or a PDF/XML attachment with an
   invoice word, is accepted by rule. Anything else goes to the `gate` model task and
   must reach `intake.gate_confidence`. Rejected mail becomes a `skipped` item with the
   reason. Only then does the agent claim the email.
3. **Read.** Labelled lines in the body and in PDF text (`Invoice number:`, `Due date:`,
   `Total due:`), and UBL or CII e-invoice XML. The `extract` model task runs only when
   the invoice number or the total is still missing.
4. **Supplier.** Sender email, then domain, then tax id, then name, against
   `knowledge/suppliers.csv`.
5. **Fraud signals.** New bank-detail wording, a bank account whose last 4 differ from
   `iban_last4`, a look-alike sender domain, a reply-to on another domain.
6. **Duplicate.** The same file hash, or the same supplier and invoice number.
7. **PO check, urgency, forward.** PO flags go in the forward. A reminder, or a bill due
   within `invoices.urgent_within_days` days (or overdue), is `[URGENT]`.
8. **Queue.** The forward is a draft in the review queue. Held items are `needs_human`.

## What you check after a pass

```bash
make review
python3 tools/review.py show <id>
```

- Read each held item's reasons to the accounts person in plain words:
  "held because the sender's domain is not the supplier's own domain, and the bank
  account on the bill ends in 3459 while we have 5432 on file."
- A `skipped` item is not an error. The reason is on the item.
- A new supplier that keeps landing in "unknown supplier": add it to
  `knowledge/suppliers.csv`.

## Edge cases

- **Scanned PDF.** There is no OCR. It is held with "could not read the attachment".
  Ask the supplier for a text PDF or an e-invoice.
- **The same bill twice.** The second one is skipped: "duplicate of bill N".
- **A statement.** Forwarded with "statement: no new bill". It is not counted as a bill.
- **A bill in a currency other than the hotel's.** It keeps its own currency code.
- **Several mailboxes.** Each has its own `.env` variables. A mailbox with no password is
  skipped with a warning; the default mailbox must work.
- **The folder is missing in `handoff` mode.** The run stops with one line telling you to
  run the router setup or set `intake.mode: imap`.
