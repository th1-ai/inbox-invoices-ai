# Inbox Invoices AI - "The Bill Router"

Finds the supplier bills, credit notes and statements that land in any of your mailboxes, reads the supplier, number, date, due date and amount, checks it is not a duplicate, codes it to the right department, and forwards it to your accounts mailbox with a one-line summary on top.

An open-source template for hotels. Clone it, open Claude Code in the folder, and your own Claude sets the agent up and runs it. It starts in **shadow mode**: it reads, checks and drafts, and sends nothing until you say so.

Part of the Inbox Engine pack: 1 router and 8 agents that share one handoff folder. It also works alone, on its own mailboxes. See [About](#16-about).

---

## 2. What it does, what it won't do, why it matters, what to expect

### What it does

Finds the supplier bills, credit notes and statements that land in any of your mailboxes, reads the supplier, number, date, due date and amount, checks it is not a duplicate, codes it to the right department, and forwards it to your accounts mailbox with a one-line summary on top. Overdue reminders are marked urgent.

### What it won't do

Never pays, approves or changes a bill, and never replies to a supplier. A change of bank details, an unknown supplier or a bill it cannot read goes to a person with a warning, not to accounts as routine.

### Why it matters

Supplier bills arrive in the reservations or info inbox and wait there until someone notices. Late bills cost fees and goodwill, and a fake bank-change email is the most common payment fraud hotels see.

### What to expect

Every supplier bill in your accounts mailbox the same day, coded and checked for duplicates, with risky ones held back for a person.

The roster measures this as "Time from bill received to bill in accounts" (a labor metric). That figure is illustrative. [Measuring the benefit](#15-measuring-the-benefit) shows how to measure your own.

---

## 3. Who it's for

- Hotels of any size where supplier bills arrive in shared mailboxes such as reservations, info or the front desk, and then wait for someone to notice them.
- Accounts teams (in house or outsourced) who want every bill in one mailbox, already coded, with duplicates and suspicious emails filtered out.
- Owners who worry about payment fraud: the "we changed our bank" email.

It replaces the daily job of looking through shared inboxes for bills, forwarding them, and working out the department. It assists, and does not replace, the person who approves and pays.

It is not for hotels that already receive every bill through a supplier portal or an e-invoicing network and never by email.

---

## 4. How it works

```mermaid
flowchart TD
    A[make run, every 10 minutes] --> B{intake mode}
    B -- handoff --> C[claim files the router queued]
    B -- imap --> D[read mailboxes, read-only]
    D --> E[prefilter: auto mail, own mail, newsletters]
    E --> F{known supplier, or PDF/XML plus an invoice word?}
    F -- no --> G[model gate: is it a bill?]
    F -- yes --> H[claim the email]
    G -- yes --> H
    G -- no --> X[skipped, with the reason]
    C --> I[read the bill]
    H --> I
    I --> J[supplier, then fraud signals, then duplicate check]
    J --> K{held?}
    K -- fraud, unknown supplier, unreadable --> L[needs_human, with a warning]
    K -- no --> M[PO flags, urgency]
    M --> N[forward draft to accounts: pending_review]
    L --> O[review queue]
    N --> O
    O --> P[a person approves]
    P --> Q[forward to the accounts mailbox]
```

### Rules decide, the model only reads

The decisions are plain rules: supplier match order, fraud signals, duplicate keys, the PO tolerance, the urgent window. The model is used in two places only: the `gate` (is this email a bill?) and the `extract` (read the fields the rules could not). The forward email is a fixed template filled with facts from the bill. No model text reaches your accounts mailbox.

### The modes

| Mode | What happens |
|---|---|
| `shadow` (default) | The agent reads, checks and queues a draft forward. It sends nothing. Approving a draft records the decision only. |
| `live` | A forward you approved is sent to your accounts mailbox. After go-live you can let routine forwards go without a click (`autonomy.forward_bill: send`). Held items never do. |

### The review loop

Each email becomes one item. A routine bill waits as `pending_review`. A held bill waits as `needs_human` with its reasons written out. You work the queue with `make review` and `python3 tools/review.py`. Every decision is stored. Details are in `workflows/80-review.md`.

### What runs when

| Workflow | Command | Cadence | Uses the model |
|---|---|---|---|
| Route bills (`workflows/10-route-bills.md`) | `python3 tools/run.py --once` | every 10 minutes (`schedule.main`) | gate and extract only |
| Review | `python3 tools/review.py list` | by hand | no |
| Forward approved items | `python3 tools/review.py send` | by hand, and at the start of each live pass | no |
| Report | `python3 tools/report.py` | by hand | no |

### Two ways to get work

- **Standalone (`intake.mode: imap`).** The agent reads your own mailboxes, read-only. It never marks mail as read, moves it or deletes it.
- **Fed by the router (`intake.mode: handoff`).** `inbox-router-ai` sorts every email and writes a file for this agent in a shared folder. The agent claims the file, reads the email and its attachments from the folder, and writes the result back. It never opens a mailbox in this mode.
- **`auto` (default).** Handoff while the router's heartbeat is fresh, IMAP otherwise. Every pass logs which one it chose and why.

Both ways give the same item for the same email, because both key it on the same `dedup_key`. The contract is in `tools/handoff.py` and `docs/how-it-works.md`.

### What the agent checks, in order

1. **Prefilter.** Auto-replies, bounces, bulk mail, the hotel's own mail and newsletters are ignored.
2. **Is it a bill?** A known supplier sender, or a PDF or XML attachment plus an invoice word, is accepted by rule. Anything else goes to the model gate, which must be at least `intake.gate_confidence` sure.
3. **Read it.** Labelled lines in the email and in PDF text, and UBL or CII e-invoice XML. The model fills in only what is still missing.
4. **Supplier.** Sender email, then domain, then tax id, then name, against `knowledge/suppliers.csv`.
5. **Fraud signals.** New bank-detail wording, a bank account whose last 4 digits differ from the one on file, a look-alike sender domain, a reply-to on another domain.
6. **Duplicate.** The same file, or the same supplier and invoice number.
7. **PO check.** Optional. A flag when the bill is more than 2% **and** more than 100 away from its purchase order.
8. **Urgency.** A reminder, or a bill due within 3 days or already overdue, gets `[URGENT]`.
9. **Forward.** A draft to your accounts mailbox. Statements say "statement: no new bill".

---

## 5. What you need

| You need | Why | Time |
|---|---|---|
| A computer with Python 3.11 or newer (a Mac, a Linux box or a small server) | runs the agent | 5 minutes |
| [Claude Code](https://claude.com/claude-code) logged in, or an Anthropic API key | reads free text (gate and extract) | 5 minutes |
| The address of your accounts mailbox | the only place a bill is forwarded | 1 minute |
| Your supplier list: name, billing email, tax id, department, GL code | `knowledge/suppliers.csv` | 30 to 60 minutes |
| An app password for each mailbox to scan | read-only IMAP | 10 minutes each |
| Optional: your open purchase orders as a CSV | the PO check | 10 minutes |
| Optional: the router repo next to this one | one sorter for 9 agents | see its README |

Plan for about 2 hours to get from a fresh clone to a clean `make doctor`, most of it the supplier list. The demo needs none of this.

---

## 6. Quick start (5 minutes, no credentials)

```bash
git clone <your copy of this repo> inbox-invoices-ai
cd inbox-invoices-ai
make setup
make demo
```

`make setup` creates a virtual environment, installs the requirements (including `pypdf`, which reads PDF bills) and copies the example config. `make demo` runs the whole loop on 12 sample emails from the invented hotel "The Marlow House", with the mock model and mock mailboxes. It needs no account and sends nothing. The clock is fixed at 2026-06-03 so the output is the same every time.

You should see this:

```text
Inbox Invoices AI demo - 12 sample email(s) from fixtures/inbound/ (clock fixed at 2026-06-03)

  01-laundry-invoice         pending_review
      Harbor Linen Co: invoice INV-2041 for USD 1,204.50, due 2026-06-30. Coded to Housekeeping (GL
      6210). Not a duplicate. No flags.
  02-laundry-invoice-resent  skipped
      duplicate of bill 1
  03-bank-change             needs_human
      HELD FOR A PERSON (possible payment fraud: bank details differ; the email asks us to pay a
      supplier's bills into new bank details). Harbor Linen Co: no bill details read. Coded to
      Housekeeping (GL 6210).
  04-overdue-reminder        pending_review  URGENT
      Summit Produce Wholesale: payment reminder for SP-77310, USD 2,318.40. Marked urgent. Coded to
      Food and Beverage (GL 5110).
  05-elevator-einvoice       pending_review
      Northside Elevator Service: invoice INV-2026-0412 for USD 5,040.00, due 2026-06-20. Coded to
      Maintenance (GL 6310). Not a duplicate. 1 flag below.
  06-energy-statement        pending_review
      BlueGrid Energy: statement ST-2026-05. Statement: no new bill.
  07-unknown-supplier        needs_human
      HELD FOR A PERSON (unknown supplier). Apex Pool Services: invoice AP-1002 for USD 860.00, due
      2026-06-25. Not coded: supplier not on file.
  08-scanned-invoice         needs_human
      HELD FOR A PERSON (could not read the attachment). Coastline Waste and Recycling: no bill
      details read. Coded to Facilities (GL 6420).
  09-guest-enquiry           skipped
      not a bill (llm): a guest asks for a room rate
  10-out-of-office           skipped
      not a bill (prefilter): auto mail (auto-reply, bounce or bulk header)
  11-produce-credit-note     pending_review
      Summit Produce Wholesale: credit note CN-5520 for USD 142.00. Coded to Food and Beverage (GL
      5110). Not a duplicate. No flags.
  12-electricity-due-soon    pending_review  URGENT
      BlueGrid Energy: invoice BG-20260514 for USD 9,418.72, due 2026-06-05. Coded to Utilities (GL
      6410). Not a duplicate. No flags.

The first forward, as it waits in the review queue (nothing was sent):

  To:      accounts@example.com
  Subject: [Bill] Harbor Linen Co INV-2041 USD 1,204.50 due 2026-06-30
  Files:   INV-2041.pdf

  | Harbor Linen Co: invoice INV-2041 for USD 1,204.50, due 2026-06-30. Coded to Housekeeping (GL 6210). Not a duplicate. No flags.
  | 
  | Supplier:        Harbor Linen Co
  | Type:            Invoice
  | Number:          INV-2041
  | Invoice date:    2026-06-01
  | Due date:        2026-06-30
  | Total:           USD 1,204.50
  | Department:      Housekeeping
  | GL code:         6210
  | Approver:        housekeeping@example.com
  | Purchase order:  none quoted
  | Duplicate check: passed (not seen before)
  | 
  | Arrived on:      reservations (2026-06-03T08:12:00Z)
  | Attachments:     INV-2041.pdf
  | ...

3 of 9 need a person first (fraud signals, unknown suppliers and unreadable bills always do).
Nothing was sent: mode is shadow, and the demo never calls send().
Next: `make review` to see the queue, or read workflows/10-route-bills.md.

DEMO OK — 9 items processed, 9 drafted, 0 sent (shadow)
```

What to look at:

- **01 and 02.** The same invoice arrived twice. The second is skipped: "duplicate of bill 1".
- **03.** An email that says the supplier changed bank details. It is held with every reason: the wording, a different bank account ending, a look-alike sender domain and a reply-to on another domain.
- **04.** A payment reminder. The rules cannot read it, so the model fills in the fields. It is marked `[URGENT]`.
- **05.** A UBL e-invoice, read exactly from XML. It is 5% and 240 over its purchase order, so the forward carries a flag.
- **06 and 11.** A statement ("no new bill") and a credit note.
- **07 and 08.** An unknown supplier and a scanned PDF with no text. Both go to a person.
- **09 and 10.** A guest enquiry and an out-of-office reply are not bills and are skipped.

Then:

```bash
make review                       # the queue
python3 tools/review.py show <id> # one forward in full
make report                       # what happened
make test                         # the test suite
```

`make doctor` exits non-zero on a fresh clone. That is expected: it tells you what is still sample data (your hotel's name, the mailboxes, the supplier list).

---

## 7. Set up with Claude Code

Open `claude` in this folder. Claude reads `CLAUDE.md` first, then follows the workflow named in each prompt. Paste one prompt per phase.

**Phase 1: look around and run the demo.** Workflow: `workflows/00-setup.md`

> Read README.md and CLAUDE.md. Run `make setup` and `make demo`. Explain in plain words what each of the 12 sample emails ended up as and why. Do not change any files yet.

**Phase 2: configure the hotel and the agent.** Workflow: `workflows/00-setup.md`

> Follow workflows/00-setup.md steps 2 and 3. My hotel is <name>, currency <code>, timezone <zone>, languages <list>. My accounts mailbox is <address>. These mailboxes hold supplier bills: <list>. Keep mode: shadow and autonomy.forward_bill: draft.

**Phase 3: the supplier list.** Workflow: `workflows/00-setup.md` (step 4)

> Help me build knowledge/suppliers.csv. I will paste or attach my supplier list. Use the columns in knowledge/README.md. Ask me for any department or GL code you cannot tell. Leave iban_last4 empty unless I give it to you. Never invent a tax id.

**Phase 4: connect the mailboxes.** Workflow: `workflows/00-setup.md` (step 6) and `docs/integrations.md`

> Switch systems.email.adapter to imap and walk me through .env for each mailbox in config/agent.yaml. I will paste each app password into .env myself. Then run make doctor and read me every line that is not ok.

**Phase 5: the first real run, on your own mail.** Workflow: `workflows/10-route-bills.md`

> Run `python3 tools/run.py --once --dry-run` and tell me which emails it would treat as bills and which it would skip. Then run `make run`. If it stops with exit code 3, answer the parked prompts in data/pending/ following CLAUDE.md, then run it again.

**Phase 6: work the queue for a week.** Workflow: `workflows/80-review.md`

> Show me what is waiting in the review queue. For each held item read me the reasons in plain words and tell me what I should check before approving. Never approve anything yourself.

**Phase 7: go live.** Workflow: `workflows/90-go-live.md`

> Check the go-live checklist against make report and tell me which items are not met yet. Do not change mode. I will decide.

**Phase 8: schedule it.** Workflow: `workflows/10-route-bills.md`

> Run `make schedule ARGS="--all"`, explain the output for this machine, and help me install it. Do not install anything before I say yes.

A note on `llm.provider: interactive` (the default in the example config): the agent does not call a model. It parks each question in `data/pending/` and exits with code 3. Your Claude Code session answers it, and you see how the agent thinks at no extra cost. It is slower than the API, which is fine while you learn.

---

## 8. Connect your systems

This agent needs email, a place to write a register, and two optional files. It does not read your PMS or your chat channels. The full guide, with every variable, is `docs/integrations.md`. Check what works on your machine with `make doctor`.

| System | Adapter | Status | What it is for |
|---|---|---|---|
| Email | `imap` (IMAP + SMTP) | **universal**: works with any mail provider | reads each mailbox read-only, forwards to accounts |
| Email | `mock` | universal | the demo and the tests |
| Email | `gmail` | built | one mailbox through the Gmail API |
| Sheets | `csv` | **universal** | the bills register in `data/exports/bills-register.csv` |
| Sheets | `google` | built | the same register in a shared spreadsheet |
| PO list | CSV file `data/imports/pos.csv` | universal | the optional purchase order check |
| PMS | CSV export | universal, but not used by this agent | nothing |
| Accounting | `get_stub("accounting")` | **stub** | future: post the bill to your ledger |
| Handoff folder | local filesystem | built in this repo | the router's shared folder |

IMAP plus SMTP is universal: it works with every provider that speaks those two protocols, which is all of them. A PMS CSV export is universal too. Everything else named above as a stub is an interface only. It raises a clear error and a recipe for adding it. We do not claim an integration that is not there.

### Email: IMAP and SMTP

In `config/hotel.yaml` set `systems.email.adapter: imap`. In `config/agent.yaml` list every mailbox to scan:

```yaml
mailboxes:
  - name: reservations
    address: reservations@example.com
    env_prefix: ""          # reads EMAIL_ADDRESS, EMAIL_PASSWORD, IMAP_HOST ...
  - name: info
    address: info@example.com
    env_prefix: "INFO_"     # reads INFO_EMAIL_PASSWORD, INFO_IMAP_HOST ...
```

In `.env`:

```text
EMAIL_ADDRESS=reservations@example.com
EMAIL_PASSWORD=            # an APP password, never your login password
IMAP_HOST=imap.example.com
SMTP_HOST=smtp.example.com
SMTP_PORT=587

INFO_EMAIL_PASSWORD=
INFO_IMAP_HOST=imap.example.com
INFO_SMTP_HOST=smtp.example.com
```

Test with `make doctor`: each mailbox has its own line. A prefixed mailbox never falls back to the plain variables. Google, Microsoft and Fastmail all issue app passwords. Two-factor stays on, and you can revoke the password without touching the account.

The agent reads with `BODY.PEEK` on a read-only mailbox, so your team's unread marks stay as they are. Attachments (up to 15 MB each) are saved under `data/attachments/` and never opened or run.

### The accounts mailbox and the forward

`invoices.accounts_mailbox` in `config/agent.yaml` is your own address. It is the only recipient the agent will ever use. The forward leaves from the mailbox the bill arrived on, carries the original attachments and ends with `knowledge/signature.md`.

### The purchase order list (optional)

Export your open purchase orders to `data/imports/pos.csv`:

```text
po_ref,supplier,amount,received
NE-3321,Northside Elevator Service,4800.00,yes
```

A bill that quotes a PO is flagged when the PO is unknown, not yet received, for another supplier, or when the amounts differ by more than `invoices.po_tolerance_pct` percent **and** more than `invoices.po_tolerance_amount`. A flag is a note in the forward. Nothing is held for a flag alone. Turn the check off with `invoices.po_check: false`.

### The register (optional)

When a forward is really sent, one line is added to `data/exports/bills-register.csv` for your accountant to import. Switch `systems.sheets.adapter` to `google` for a shared spreadsheet. Writes are blocked in shadow mode like every other write.

### The router's folder (optional)

If `inbox-router-ai` runs next to this repo, `handoff.dir` points at its shared folder (the example config says ../inbox-handoff). The router creates it. This agent never does, and writes nothing outside its own folder when the router is absent.

---

## 9. Run it

```bash
make run                          # one pass
make run ARGS="--dry-run"         # compute everything, write nothing
make run ARGS="--limit 5"         # only the first 5 emails
make run ARGS="--provider mock"   # use the mock model for this run
make watch                        # keep running on an interval (600 seconds)
make review                       # what is waiting for a person
make report                       # what happened and what it cost
```

Every pass ends with a summary line:

```text
9 items processed, 9 drafted, 0 sent (shadow)
  3 need a person, 5 urgent, 1 duplicate(s), 3 skipped
```

`--dry-run` reads the mail, thinks and prints. It writes no item, no bill, no attachment, no claim and no heartbeat file, and no forward. The one thing it records is a single row in the `runs` table, flagged `dry_run`.

### Working the queue

```bash
make review
python3 tools/review.py show <id>
python3 tools/review.py approve <id>
python3 tools/review.py edit <id> --body-file forward.txt
python3 tools/review.py reject <id> --reason "not our supplier"
python3 tools/review.py send
```

`send` forwards everything you approved. In shadow mode it is blocked and your approval stays on record. See `workflows/80-review.md`.

### Scheduling

`config/agent.yaml` has a `schedule:` block with one job: `main`, every 10 minutes. Print the snippet for this machine:

```bash
make schedule ARGS="--all"                       # cron
make schedule ARGS="--all --target launchd"      # a Mac that sleeps and wakes
make schedule ARGS="--all --target systemd"      # a Linux server
```

The cron output looks like this (your paths will differ). Nothing is installed for you:

```text
# job: main  cadence: every-10-min  (from config/agent.yaml schedule.main)
# inbox-invoices-ai-main: tools/run.py --once (every-10-min)
# Install with:  crontab -e     Check with:  crontab -l
# cron runs with a bare environment, so the paths below are absolute.
*/10 * * * * cd /home/hotel/inbox-invoices-ai && /home/hotel/inbox-invoices-ai/.venv/bin/python tools/run.py --once >> /home/hotel/inbox-invoices-ai/data/logs/cron.log 2>&1

```

Examples for each scheduler are in `scheduler/`.

### Subscription or API: an honest note

- **Your Claude Code subscription** (`llm.provider: claude-code` or `interactive`). A flat monthly cost. A personal Pro or Max subscription is intended for interactive use, and Anthropic's usage policy and rate limits apply to automated use. A few scheduled passes a day is normal. A busy inbox every 10 minutes around the clock is not, and you will meet rate limits.
- **The Anthropic API** (`llm.provider: anthropic`). You pay per token, with clear rules for automated use. This agent calls the model only for the gate and for emails the rules cannot read, so volume is low. For production use, this is the right choice. `make report` shows the spend.

Start on the subscription while you learn. Move to the API when the agent is part of how the hotel runs.

---

## 10. Go live

Going live is your decision, never the agent's. The full checklist is `workflows/90-go-live.md`.

1. At least 30 reviewed items over at least a week, with an edit rate under 10%.
2. No real bill held only because a supplier was missing from `knowledge/suppliers.csv`.
3. `make doctor` has no FAIL line.
4. `invoices.accounts_mailbox` confirmed, `knowledge/signature.md` written.
5. Clear the shadow-era queue so nothing old goes out by surprise: `python3 tools/review.py stale`.
6. Set `mode: live` in `config/hotel.yaml`. Approved forwards are now sent.
7. After a few days, if you agree, set `autonomy.forward_bill: send`. Routine forwards then go to your own accounts mailbox without a click.

What stays the same in live mode: the agent never pays, approves or changes a bill and never replies to a supplier. A bank-detail change, an unknown supplier, an unreadable bill and anything the router flagged wait for a person, whatever `autonomy.forward_bill` says.

The kill switch is `mode: shadow` (or `AGENT_MODE=shadow` in `.env`). Every forward stops on the next pass.

---

## 11. Guardrails and safety

The full text is `docs/safety.md`. In short:

### The agent never

- pays, approves or changes a bill
- replies to a supplier, or writes to any supplier or guest
- forwards anywhere except `invoices.accounts_mailbox` (and a supplier's own `approver_email` as a cc, only if you turn that on)
- marks mail as read, moves it or deletes it
- writes to your PMS or your accounting system
- forwards anything while `mode: shadow` is on

### What goes to a person, with a warning

| Case | What the agent sees |
|---|---|
| Changed bank details | wording such as "we have changed our bank details"; a bank account whose last 4 digits differ from `iban_last4`; a sender domain that is not the supplier's own although the name matches; a reply-to on another domain |
| Unknown supplier | not in `knowledge/suppliers.csv` |
| A bill it cannot read | a scanned PDF (no text layer, no OCR), or no invoice number, or no total |
| The router or the gate asked | `needs_person` is always `needs_human` |

These are never forwarded as routine and never auto-sent, even with `autonomy.forward_bill: send`. A held item still has a draft forward with the warning on top, so a person can check the bill and then approve it.

### Bank numbers and cards

IBANs and labelled account numbers are masked to `[IBAN REDACTED ****1234]` before the agent stores, logs, prompts or forwards them. Only the last 4 characters are kept, to compare with `iban_last4`. Payment card numbers are masked on the way in by `core/redact.py` (a real card prefix and a valid checksum). Nothing in config turns this off.

### One outbound action

The only action that may ever be `send` is the forward to your own accounts mailbox. Any other key under `autonomy:` set to `send` stops the agent at start with one readable line. `mode: shadow` and `--dry-run` block the forward.

### Data handling

Everything lives in `data/` in this folder (database, logs, saved attachments, exports) and `data/` is gitignored. There is no cloud service behind this repo and no telemetry. With `llm.provider: anthropic` or `claude-code` the email text of a bill (bank numbers masked) goes to Anthropic. With `mock` or `interactive` nothing leaves your machine. `privacy.retention_days` sets how long processed items stay in the database.

### GDPR in practice

You are the controller. Your model provider is a processor: record their terms in your register. Supplier emails hold names and business contact details. To erase a person, delete their rows from `data/agent.db`, the files in `data/attachments/` and the exports. This is a practical summary, not legal advice.

### Telling people an AI is involved

This agent writes no message to a guest or a supplier, so the EU AI Act Article 50 disclosure for guest-facing text does not arise here. The forward goes to your own team. Keep one line in `knowledge/signature.md` so they know an AI prepared it, for example:

> Forwarded by the bill desk assistant, an AI. A person checks every bill before it is paid.

---

## 12. Sub-agents in this repo

None, and no coach layer. Inbox Invoices AI is one agent with one job. Its neighbours in the Inbox Engine pack are separate repos (see [About](#16-about)). The router decides which agent gets an email. This agent can also run without the router.

---

## 13. Customizing

| What | Where |
|---|---|
| Your suppliers, departments, GL codes and approvers | `knowledge/suppliers.csv` (one row per billing address) |
| The wording of the forward | `knowledge/forward.md` (plain text with `{{placeholders}}`, see the example file) |
| The sign-off and the AI line | `knowledge/signature.md` |
| Departments and rules of thumb for the model | `knowledge/property.md`, `knowledge/faq.md` |
| How the model is asked | `prompts/gate.md` and `prompts/extract.md` (plain markdown) |
| The words that mark a PDF as a bill | `invoices.invoice_words` in `config/agent.yaml` (add your language) |
| How soon a due date is urgent | `invoices.urgent_within_days` |
| PO tolerance | `invoices.po_tolerance_pct` and `invoices.po_tolerance_amount` |
| Which mailboxes are read | `mailboxes:` in `config/agent.yaml` |
| How sure the gate must be | `intake.gate_confidence` |
| When it runs | `schedule:` in `config/agent.yaml` |

Bills in other languages: add the local words for invoice, bill, statement and credit note to `invoices.invoice_words`. The labelled-line reader understands English labels. Anything it cannot read goes to the model, which reads any language. The forward is written in your template's language. The original email text is quoted unchanged.

Dates written like 06/03/2026 are read month first when your first hotel language is English, and day first otherwise.

Adding a supplier is one line in `knowledge/suppliers.csv`. Ask your Claude: "Add this supplier to knowledge/suppliers.csv from this bill."

---

## 14. Troubleshooting and FAQ

The table is in `workflows/99-troubleshooting.md`. The common ones:

**`make doctor` fails on a fresh clone.** Expected. Your hotel name, mailboxes and supplier list are still sample data. Work through `workflows/00-setup.md`.

**Every PDF is "could not read the attachment".** Either `pypdf` is not installed (run `make setup`) or the PDFs are scans. There is no OCR. Ask suppliers for text PDFs or e-invoices.

**A real supplier is held as "unknown supplier".** It is not in `knowledge/suppliers.csv`, or it writes from a second address. Add a row for that address.

**A real bill is held as possible fraud.** Read the reasons on the item. If the supplier did change banks, phone them on a number you already hold, then fix `iban_last4`.

**The run stops with exit code 3.** The `interactive` provider is waiting for your Claude session. Answer the parked prompt in `data/pending/` and run again.

**`handoff folder ../inbox-handoff not found`.** `intake.mode` is `handoff` but there is no router folder. Run the router setup or set `intake.mode: imap`.

**Will it read my team's unread mail as "read"?** No. Mailboxes are read-only and nothing is marked, moved or deleted.

**Can it pay a bill?** No. There is no payment code in this repo.

**Can two copies run at once?** Run one instance per mailbox set. The claim files stop two agents taking the same email, but two copies of this agent on the same database are not supported.

---

## 15. Measuring the benefit

The roster names one metric: **time from bill received to bill in accounts** (a labor metric). The roster figure is illustrative. Your own numbers are the ones that count.

1. **Baseline first.** Take 20 bills from last month. For each, write down when it arrived in a mailbox and when accounts first saw it.
2. **Run in shadow for two weeks.** `make report` prints the average minutes from arrival to a queued forward.
3. **Go live, then compare.** After go-live the report also prints the average minutes to accounts.

`make report` shows, from your own data: bills read, forwarded, queued and held (with the reasons), duplicates caught, urgent bills, the total by department, the edit rate, and the model spend. `make report ARGS="--export"` also writes the numbers to `data/exports/inbox_invoices_report.csv` (live mode only, because it is a write).

Honest caveats are in `docs/benefits.md`. The biggest one: results depend on the quality of `knowledge/suppliers.csv`.

---

## 16. About

Built by [TH1](https://th1.ai), who build and run AI agents for hotels. License: MIT (see `LICENSE`). Version 0.1.0.

Want this run for you, with your PMS and mailboxes connected and the queue watched? Talk to TH1 at [th1.ai](https://th1.ai).

### Other agents in the pack

This repo is part of the Inbox Engine pack: 1 router and 8 agents that share one handoff folder
(contract inbox-handoff/1, implemented in `tools/handoff.py`). Each repo also works on its own.

| Repo | Job |
|---|---|
| [inbox-router-ai](https://github.com/th1-ai/inbox-router-ai) | reads every mailbox and hands each email to the right agent |
| [inbox-enquiry-ai](https://github.com/th1-ai/inbox-enquiry-ai) | answers rate and availability emails with a priced quote draft |
| [inbox-groups-ai](https://github.com/th1-ai/inbox-groups-ai) | turns group and corporate requests into priced group quotes |
| [inbox-events-ai](https://github.com/th1-ai/inbox-events-ai) | drafts wedding and meeting proposals |
| [inbox-changes-ai](https://github.com/th1-ai/inbox-changes-ai) | date changes, cancellations and small booking edits, policy checked first |
| [inbox-ota-ai](https://github.com/th1-ai/inbox-ota-ai) | matches Booking.com and Expedia notification emails to the PMS |
| [inbox-concierge-ai](https://github.com/th1-ai/inbox-concierge-ai) | pre-arrival requests: transfers, tables, special occasions |
| [inbox-follow-up-ai](https://github.com/th1-ai/inbox-follow-up-ai) | follows up quotes nobody answered, on day 2 and day 5 |

**How they connect.** Clone the repos side by side in one parent folder, so that
inbox-router-ai, inbox-enquiry-ai and the others sit next to each other. They all default to the
same shared folder, inbox-handoff next to them (`handoff.dir` in `config/agent.yaml`), which the
router creates with its own handoff-init step. The router writes work there and each agent takes its
own share. When the router is not running, an agent falls back to its own intake (`intake.mode: auto`).

### Changelog

- **0.1.0**: first release. Gate and extract tasks, supplier matching, fraud signals, duplicate and PO checks, urgent marking, the review queue, the inbox-handoff/1 contract, shadow by default.
