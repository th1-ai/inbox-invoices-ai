# Guardrails and safety

This agent reads your supplier mail and forwards bills to your accounts mailbox.
It never writes to a supplier or a guest. Everything below is built in, not
optional, and this page explains what it does and what is left for you to decide.

## Inbox Invoices AI: the rules of this agent

**It never** pays a bill, approves a bill, changes a bill or replies to a supplier.
Its only outbound action is one email to the accounts mailbox you set in
`invoices.accounts_mailbox`. The code refuses any other recipient. A cc may only be
the supplier's own `approver_email` from `knowledge/suppliers.csv`, and only when you
turn `invoices.cc_approver` on.

**It holds, and never forwards as routine:**

| Case | Why it is held |
|---|---|
| Bank details changed (words in the email, a different last 4 digits than `iban_last4`, a look-alike sender domain, a reply-to on another domain) | A fake bank-change email is the most common payment fraud hotels see. |
| An unknown supplier | The supplier is not in `knowledge/suppliers.csv`, so it cannot be coded. |
| A bill it cannot read (a scanned PDF, no number, no total) | There is no OCR. A person reads it. |
| The router or the gate asked for a person | `needs_person` always lands as `needs_human`. |

A held item still has a draft forward with a warning on top, so a person can check the
bill, then approve the forward. `autonomy.forward_bill: send` never applies to a held item.

**Bank numbers are masked everywhere.** IBANs and labelled account numbers become
`[IBAN REDACTED ****1234]` before the agent stores, logs, prompts or forwards them.
Only the last 4 characters are kept, to compare with `iban_last4`.

**The forward is a template.** The model reads free text (the gate and the extract
tasks). It writes nothing that reaches accounts. The forward body is
`knowledge/forward.md` filled with facts from the bill, plus the original email text.

**The one action that may be `send`.** After go-live you can set
`autonomy.forward_bill: send` in `config/agent.yaml`. That lets a routine forward go
to your own accounts mailbox without a click. Any other `autonomy:` key set to `send`
stops the agent at start with one readable line. The forward uses the guard action
`forward_bill`: `mode: shadow` and `--dry-run` still block it.

**The shared folder.** In the Inbox Engine pack the agent also writes small files in
the router's folder (a claim on one email, a done file, a heartbeat). These are internal
state, not sends, so they are written in shadow mode. They are never written on `--dry-run`.

## The two modes

| Mode | What happens |
|---|---|
| `shadow` (default) | The agent reads, thinks, drafts and queues. It **never** sends a message and **never** writes to your PMS. Approving, editing or rejecting a draft records your decision (and teaches the agent) but sends nothing. At go-live, `python3 tools/review.py stale` clears that shadow-era queue so nothing old goes out by surprise. |
| `live` | Items you approved are really sent. Everything else still waits. |

`mode` lives in `config/hotel.yaml`. It is a global kill switch: flipping it back
to `shadow` stops every outbound action immediately, mid-schedule, with no other
change. `config/agent.yaml` can be stricter than `hotel.yaml`, never looser.

Two more brakes:

- `make run ARGS="--dry-run"` computes everything and writes nothing, even in
  live mode. Use it when you change a prompt.
- `review.require_approval_for` in `config/hotel.yaml` lists the actions that
  need a human even in live mode. The defaults are `send_email`, `send_message`,
  `pms_write`, `payment`, `publish`. Shortening that list is how you hand the
  agent more rope, one action at a time.

Every outbound action in the codebase goes through one function,
`core/review.py:assert_write_allowed`. There is no second path. The forward uses the
action name `forward_bill`.

## The review queue

Nothing is forwarded to accounts without passing through the queue, until you choose
`autonomy.forward_bill: send` (see above).

```bash
make review                       # what is waiting
python3 tools/review.py show <id>  # the full draft and how it got there
python3 tools/review.py approve <id>
python3 tools/review.py edit <id> --body-file my-version.txt
python3 tools/review.py reject <id> --reason "not our supplier"
python3 tools/review.py send       # forward everything approved (blocked in shadow)
```

An item moves `new -> pending_review` (or `needs_human`) and then waits.
Only `tools/review.py` can write `approved`, `edited` or `rejected`; only
`tools/run.py` can write `sent`. A crash between "about to send" and "sent" is
picked up on the next pass and shown to you as failed rather than silently
retried.

**Your edits teach it.** When you rewrite a draft, the before and after are
stored. Over time that is what makes the drafts sound like your hotel instead of
like a machine.

## What the agent will not do

- Send anything while `mode: shadow`.
- Send an item a human has not approved, when the action needs approval.
- Take a payment, issue a refund, or move money. Payment adapters are read-only
  by design.
- Reply to a supplier, ask a supplier a question or change a supplier record.
- Invent a fact that is not in `knowledge/` or in the data it was given. When it
  is not sure, it queues the item as `needs_human` instead of guessing.
- Argue. Complaints, refund requests, legal or medical topics, and anything that
  reads as distressed go straight to a person.

## Data handling

**What leaves your machine.** With `llm.provider: anthropic` or `claude-code`,
the prompt goes to Anthropic. That prompt contains the email text of a bill
(bank numbers masked) and the relevant property facts. With `llm.provider: mock` or `interactive`, nothing
leaves the machine at all.

**What is stored, and where.** Everything lives in `data/` inside this folder:
`agent.db` (SQLite), `logs/*.jsonl`, `exports/`. `data/` is gitignored. There is
no cloud service behind this repo and no telemetry.

**Card numbers are redacted on the way in.** Every inbound message passes through
`core/redact.py` before it is stored, logged or put into a prompt. A payment card
number is replaced with `[CARD REDACTED ****1234]`, and labelled CVC and expiry
values in the same message go with it. Detection requires a real card prefix and
a valid Luhn checksum, so booking references and door codes survive. IBANs are
masked the same way. Nothing you can do in config turns this off.

**Retention.** `privacy.retention_days` (default 365) is how long processed items
stay in the database. Deleting `data/agent.db` deletes everything the agent knows.

## GDPR, in practice

If you are in the EU or handle EU residents' data, the short version:

- **You are the controller.** This software runs on your machine, under your
  control, on your data. TH1 does not receive it.
- **Your model provider is a processor.** If you use the `anthropic` or
  `claude-code` provider, Anthropic processes the email text of your bills on your behalf. Check
  their data processing terms and record them in your processing register.
- **Purpose and minimization.** The agent sees the message and the property facts
  it needs. Do not put staff phone numbers, card data or bank numbers in
  `knowledge/`.
- **Right to erasure.** A person (a supplier contact, say) asking to be deleted means removing their rows
  from `data/agent.db`, `data/attachments/` and any exported CSVs. Ask your Claude session:
  *"Delete every item in data/agent.db whose payload mentions this email address,
  and tell me how many rows you removed."*
- **Retention.** Set `privacy.retention_days` to what your own policy says, not
  to the default.

This is a practical summary, not legal advice.

## Telling people they are dealing with AI

The EU AI Act (Article 50) requires that a person is told when they are
interacting with an AI system, unless it is obvious. Whether it applies to you
depends on where you and your guests are, but it is good practice everywhere and
guests react well to it.

This agent writes no guest or supplier message. Its forward goes to your own team.
`knowledge/signature.example.md` still adds one line to the forward so your accounts
team knows an AI prepared it:

> Forwarded by the bill desk assistant, an AI. A person checks every bill before it is paid.

Keep a sentence like that in `knowledge/signature.md`, with a way to reach a person.

## Subscription or API: an honest note

Two ways to pay for the reasoning:

**Your Claude Code subscription** (`llm.provider: claude-code` or `interactive`).
Flat monthly cost, no per-message billing. This is genuinely the cheapest way to
run a small hotel's agent.

The caveat, plainly: a personal Pro or Max subscription is intended for
interactive use, and Anthropic's usage policy and rate limits apply to automated
use of it. A handful of scheduled runs a day is a normal way to work. Pointing
a busy inbox at it around the clock is not, and you will hit rate limits at the
worst moment. Read the terms and decide for yourself.

**The Anthropic API** (`llm.provider: anthropic`). Pay per token, no ambiguity
about automated use, proper rate limits, and usage you can attribute. This is
the right answer for production volume. `make report` shows what you are
spending.

Start on the subscription while you are learning what the agent does. Move to the
API when it becomes part of how the hotel runs.

## If something goes wrong

1. `mode: shadow` in `config/hotel.yaml`, or `AGENT_MODE=shadow` in `.env`. Every
   outbound action stops on the next pass.
2. Remove the schedule (`crontab -e`, `launchctl unload`, or
   `systemctl disable --now <slug>.timer`).
3. `make doctor` to see what the agent thinks its state is.
4. `data/logs/*.jsonl` has every decision, with the run id, in order.
