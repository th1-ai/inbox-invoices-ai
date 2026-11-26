# Connecting your systems

Every connector in this repo is one of three things, and the table says which.
We will not tell you an integration exists when it does not.

| Badge | Means |
|---|---|
| **built** | Written against the real API and tested against it. |
| **universal** | Works with any system through a common protocol: IMAP/SMTP, CSV, a webhook. |
| **stub** | Interface only. Calling it raises a clear error with a recipe for adding it. |

Check what is actually working on your machine at any time:

```bash
make doctor
```

## Status

Inbox Invoices AI uses **email** (to read bills and forward them), **sheets** (a CSV
register) and two optional files. It never reads your PMS or your chat channels.

| System | Adapter | Status | Used for |
|---|---|---|---|
| Email | `imap` (IMAP + SMTP) | **universal** | reads your mailboxes read-only, forwards to accounts |
| Email | `mock` | universal | `make demo` and the tests: reads `fixtures/inbound/*.eml` |
| Email | `gmail` | built | one mailbox through the Gmail API (no multi-mailbox) |
| Sheets | `csv` | **universal** | the bills register, `data/exports/bills-register.csv` |
| Sheets | `google` | built | the same register in a shared spreadsheet |
| PO list | CSV file `data/imports/pos.csv` | universal | the optional purchase order check |
| Handoff folder | local filesystem, `tools/handoff.py` | built (this repo) | the router's shared folder (`inbox-handoff/1`) |
| Accounting | `get_stub("accounting")` | **stub** | future: post the bill to your ledger |
| PMS | none | not used | |
| Messaging | none | not used | |

IMAP and SMTP work with any mail provider. A PMS CSV is universal too, but this agent
does not need one. Everything else named here as a stub is an interface only: calling
it raises an error with a recipe (see "Implement your own" below).

Check what is working on your machine at any time:

```bash
make doctor
```

<a id="email"></a>

### Email - `systems.email.adapter`

Set `systems.email.adapter: imap` in `config/hotel.yaml` and list your mailboxes in
`config/agent.yaml`:

```yaml
mailboxes:
  - name: reservations
    address: reservations@example.com
    env_prefix: ""          # uses the plain EMAIL_* variables
  - name: info
    address: info@example.com
    env_prefix: "INFO_"     # uses INFO_EMAIL_PASSWORD, INFO_IMAP_HOST, ...
```

Each mailbox has its own variables in `.env` (an empty prefix reads the plain ones, a
prefixed mailbox never falls back to them):

```
EMAIL_ADDRESS=reservations@example.com
EMAIL_PASSWORD=            # an APP password, never your login password
IMAP_HOST=imap.example.com
SMTP_HOST=smtp.example.com
SMTP_PORT=587              # 587 STARTTLS, 465 implicit TLS

INFO_EMAIL_PASSWORD=
INFO_IMAP_HOST=imap.example.com
INFO_SMTP_HOST=smtp.example.com
```

Google, Microsoft and Fastmail all issue app-specific passwords. Two-factor stays on
and you can revoke the password without touching the account.

How the agent reads: every mailbox is selected **read-only**. The agent never marks
mail as read, never moves it and never deletes it. It keeps the headers
`Message-ID`, `In-Reply-To`, `References`, `Auto-Submitted`, `List-Unsubscribe`,
`Precedence` and `Reply-To`, and saves attachments (up to 15 MB each, never opened or
run) under `data/attachments/<key>/`.

How the agent sends: only the forward to `invoices.accounts_mailbox`, from the mailbox
the bill arrived on, after you approve it (or with `autonomy.forward_bill: send`).

**`gmail`.** Google Cloud Console: enable the Gmail API, create an OAuth client of type
**Desktop app**, download the JSON to `credentials.json`, then
`pip install google-api-python-client google-auth-oauthlib` and run `make doctor`. This
adapter reads one mailbox only. Use `imap` for several.

### PO list - `data/imports/pos.csv`

Optional. Export your open purchase orders with the columns
`po_ref, supplier, amount, received` (`received` is `yes` or `no`). A bill that quotes
a PO number is checked against it. Flags: PO missing, not received, a different
supplier, or an amount that is more than `invoices.po_tolerance_pct` percent **and**
more than `invoices.po_tolerance_amount` away. A flag goes into the forward. Nothing is
held for a flag alone. Switch the check off with `invoices.po_check: false`.

### Sheets - `systems.sheets.adapter`

`csv` writes `data/exports/bills-register.csv` (one line per forwarded bill, for your
accountant to import) and `data/exports/inbox_invoices_report.csv` (`make report ARGS="--export"`).
Both are writes, so `mode: shadow` blocks them. `google` needs a service account JSON:
enable the Sheets API, share your spreadsheet with the service account's address as an
Editor and set `systems.sheets.spreadsheet_id`.

### The handoff folder - `handoff.dir`

Part of the Inbox Engine pack. When `inbox-router-ai` runs next to this repo, it writes
one file per email for this agent in `../inbox-handoff/queue/invoices/`. The agent claims
a file by renaming it, reads the email and the saved attachments from the folder, and
writes the result back. It never opens a mailbox in that mode. See `tools/handoff.py` and
`docs/how-it-works.md`.

### Accounting - stub

`core/adapters/domain_stub.py` has an `AccountingStub`. Posting a bill to your ledger is
not built. If you want it, use the recipe below with your accounting system's name.

## Implement your own

<a id="implement-your-own"></a>

The interface is small on purpose, and your Claude Code session can do this with
you in an afternoon. Open `claude` in this folder and paste:

> Read `docs/integrations.md#implement-your-own` and `core/adapters/base.py`.
> I need a PMS adapter for **<your system>**. Its API docs are at **<url>** and
> I have credentials in `.env` as `<VAR names>`. Copy `core/adapters/pms_csv.py`
> as the shape, implement `ping`, `capabilities` and the read methods first,
> register it in `core/adapters/__init__.py`, and stop before the write methods
> so I can check the reads with `make doctor`.

### The five steps

**1. Copy the closest existing adapter.**
`core/adapters/pms_csv.py` for a PMS, `email_imap.py` for a mailbox,
`messaging_webhook.py` for a chat channel. They are short and heavily commented.

**2. Implement `ping()` and `capabilities()` first.**

```python
def ping(self) -> HealthCheck:
    """Never raises. Returns ok=False with a fix_hint a hotel can act on."""

def capabilities(self) -> set[str]:
    """The method names that actually do something on this adapter."""
```

`make doctor` reads both. Getting them right first means the rest of the work has
a feedback loop.

**3. Implement the reads.** Map the vendor's fields onto the dataclasses in
`core/adapters/base.py` (`Reservation`, `Guest`, `RoomType`, `RateRow`,
`EmailMessage`, `ChatMessage`). Put anything you do not map into `.extra` rather
than dropping it. Dates are ISO `YYYY-MM-DD`. Money is a float in the hotel's
currency.

**4. Implement the writes, each with the guard.**

```python
from core.adapters.base import guarded_write

@guarded_write("pms_write")
def add_note(self, reservation_id: str, text: str) -> dict:
    ...
```

The decorator is not optional. Without it your adapter can write while the agent
is in shadow mode, which defeats the entire safety model. The action name should
be one of the values in `review.require_approval_for`.

**5. Register it.** One line in `core/adapters/__init__.py`:

```python
REGISTRY["pms"]["yoursystem"] = "core.adapters.pms_yoursystem:YourSystemPMS"
```

Then set `systems.pms.adapter: yoursystem` in `config/hotel.yaml` and run
`make doctor`.

### Rules that matter

- **`ping()` never raises.** It returns `HealthCheck(ok=False, ...)` with a hint.
  A broken adapter must still produce a readable doctor table.
- **Every write is decorated.** No exceptions.
- **Rate limits belong in the adapter.** Use `core/adapters/_http.py:RateLimiter`.
  Retry 429 and 5xx with backoff; never retry a 4xx.
- **Never log a credential.** `core/log.py` masks anything whose key looks like a
  secret, but do not rely on it.
- **Redact on ingestion.** Any guest-written text goes through
  `core.redact.redact()` before it is stored or shown to a model.
- **Write a test.** Copy `tests/test_core_adapters_mock_csv.py`. It should run
  with no network: feed your parser a fixture, check the dataclass that comes out.

### `core/` is shared

`core/` is identical in all 28 agents in this family. If you change something in
`core/`, keep it generic - a hotel-specific tweak belongs in `tools/` or in your
own adapter file, not in the shared runtime.
