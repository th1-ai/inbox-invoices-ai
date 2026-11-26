# Bill desk FAQ

Short answers the agent and your team can both rely on. Edit to match your own rules.

**What counts as urgent?**
A reminder for an unpaid bill, or a bill due within `invoices.urgent_within_days`
days (default 3), including bills already overdue.

**What happens to a supplier statement?**
It is forwarded with "statement: no new bill" and is never counted as a new bill.

**What happens to a credit note?**
It is forwarded like a bill, labelled as a credit note, and coded to the same
department as the supplier.

**What if a supplier is not in suppliers.csv?**
The email goes to a person with the reason "unknown supplier". Add the supplier to
`knowledge/suppliers.csv` and the next bill from them is routed as usual.

**What if the supplier says their bank details changed?**
The email is held for a person with a payment fraud warning. It is never forwarded
as routine. Bank numbers are masked everywhere the agent writes.

**Does the agent reply to suppliers?**
No. It never replies to a supplier, never pays and never approves.
