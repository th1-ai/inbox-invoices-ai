# The business case

## The problem

Supplier bills arrive in the reservations or info inbox and wait there until
someone notices. Late bills cost fees and goodwill. A fake bank-change email is the
most common payment fraud hotels see, and it looks like any other email from a
supplier.

## What the agent changes

Every supplier bill reaches your accounts mailbox the same day, coded and checked for
duplicates, with risky ones held back for a person. Overdue reminders are marked
urgent so they are read first.

| Before | After |
|---|---|
| A bill sits in a shared inbox until someone sees it | The bill is in the accounts mailbox within one pass (10 minutes by default) |
| Accounts codes each bill by hand | The department, GL code and approver come from `knowledge/suppliers.csv` |
| The same bill arrives twice and is paid twice | A second copy is skipped: "duplicate of bill 214" |
| A bank-change email looks like routine mail | It is held for a person with each reason written out |
| A reminder looks like any other email | A reminder is marked `[URGENT]` |

## What to measure

The roster names one metric: **time from bill received to bill in accounts**
(a labor metric). The roster figure for it is illustrative. Measure your own
baseline first, then let the agent run in shadow for two weeks and compare.

`make report` prints, from your own data:

- bills read, forwarded, queued and held, and why each held bill was held
- duplicates caught and bills marked urgent
- the total by department
- the average minutes from the email arriving to the forward being queued, and to it
  reaching accounts (once you are live)
- how often a person edited the forward before it went
- the model spend

To get a baseline, pick 20 bills from last month and write down when each arrived
in a mailbox and when accounts first saw it. That gap is the number to beat.

## Honest caveats

- **Shadow does not forward.** In shadow mode the time to accounts is "queued", not
  "forwarded". The real saving starts at go-live.
- **A bill is only as good as `knowledge/suppliers.csv`.** A supplier that is not on the
  list goes to a person. Keep the list current. This is the single biggest lever.
- **No OCR.** A scanned PDF has no text layer, so it goes to a person. Ask suppliers
  for text PDFs or e-invoices (UBL or CII XML), which the agent reads exactly.
- **Duplicates are caught by supplier and number, and by file hash.** A supplier who
  re-issues a bill under a new number and a new file looks like a new bill.
- **The PO check is a flag, not a gate.** It tells accounts the bill is off its PO. It
  does not hold the bill.
- **Fraud checks are signals, not a guarantee.** They catch the common patterns. A
  person who phones the supplier on a number you already hold is still the real control.
