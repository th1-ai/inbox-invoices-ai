# fixtures/

Invented sample data for `make demo` and the tests. The hotel is "The Marlow House"
(120 rooms, USD). Every address is on `example.com`. Nothing here is real.

| Path | What it is |
|---|---|
| `inbound/*.eml` | 12 sample emails read by the `mock` mailbox: bills, a duplicate, a bank-change email, a reminder, an e-invoice, a statement, an unknown supplier, a scanned PDF, a guest enquiry, an auto-reply, a credit note. |
| `expected/gate/<id>.json` | What the model says for the `gate` task, for the emails the rules cannot decide. |
| `expected/extract/<id>.json` | What the model says for the `extract` task, for the emails the rules cannot read. |
| `hotel/reservations.json` | An empty list. This agent never reads the PMS; the file only lets the shared `mock` PMS pass `make doctor`. |
| `imports/pos.csv` | Sample purchase orders (the demo reads it instead of `data/imports/pos.csv`). |
| `handoff/` | A small copy of the router's shared folder (`inbox-handoff/1`) with 3 queued files, used by the handoff test. |

`<id>` is the local part of the email's `Message-ID` (`<04-overdue-reminder@mail.example.com>`
-> `04-overdue-reminder`). Add your own sample by dropping a `.eml` file in `inbound/` and,
if the model has to read it, a matching `expected/` file.
