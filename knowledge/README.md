# knowledge/

This folder holds what the agent knows about your accounts desk. The agent reads
these files before it codes or forwards a bill.

## What to put here

| File | What it holds |
|---|---|
| `suppliers.csv` | Your suppliers: email, domain, tax id, department, GL code, approver, last 4 digits of the bank account. **The agent checks every bill against this file.** |
| `property.md` | The facts the agent needs when it reads a bill from free text: departments, GL codes, rules of thumb. |
| `faq.md` | The answers your team gives about bills. |
| `forward.md` | The template of the forward email. Plain text with `{{placeholders}}`. |
| `signature.md` | The sign-off added to every forward. Plain text. |

Copy the `.example` files, rename them without `.example`, and fill them in:

```bash
cp knowledge/suppliers.example.csv knowledge/suppliers.csv
cp knowledge/property.example.md   knowledge/property.md
cp knowledge/faq.example.md        knowledge/faq.md
cp knowledge/forward.example.md    knowledge/forward.md
cp knowledge/signature.example.md  knowledge/signature.md
```

`knowledge/*.md` is gitignored (the `.example.md` files are not) because your notes
are yours. If `knowledge/suppliers.csv` is missing, the agent falls back to the
example file and `make doctor` warns you.

## suppliers.csv

One line per supplier. The columns are `supplier, email, email_domain, tax_id,
department, gl_code, approver_email, iban_last4`.

- The agent matches a bill to a supplier by sender email, then by domain, then by
  tax id, then by the supplier name.
- `iban_last4` is the last 4 characters of the supplier's bank account (IBAN or
  account number). The agent never stores the full number. A bill that shows a
  different last 4 is held as possible payment fraud.
- A sender whose domain differs from `email_domain` while the name matches is
  held as a look-alike.

## How to write it

**Use the supplier's own domain.** Not a gmail address, not an accountant's address.
**Keep one line per supplier.** Add a second line for a second billing address.
**Say what you do not do.** If a supplier never sends a purchase order, leave the
PO checks to the bills that carry one.
