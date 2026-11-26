# Workflow: first-time setup

Objective: get Inbox Invoices AI from a fresh clone to a clean `make doctor`, with
the hotel's own suppliers, mailboxes and accounts address in place, in shadow mode.

Inputs you need from the hotel: the list of suppliers (name, billing email, tax id,
department, GL code), the accounts mailbox address, and for each mailbox to scan an
address and an app password. Ask for these. Do not guess a supplier or a GL code.

## Steps

1. **Install and look around.**
   ```bash
   make setup
   make demo
   ```
   `make demo` must print `DEMO OK`. It uses sample data only and sends nothing.

2. **Fill in the hotel.** Edit `config/hotel.yaml`: `hotel.name`, `timezone`,
   `currency`, `languages`, `contacts`. Leave `mode: shadow`. Leave
   `llm.provider: interactive` while learning (you answer the model's questions
   yourself, see `CLAUDE.md`).

3. **Set the agent.** Edit `config/agent.yaml`:
   - `invoices.accounts_mailbox`: the hotel's own accounts address. This is the only
     place a bill is ever forwarded.
   - `mailboxes:` one entry per mailbox to scan, with its `address` and `env_prefix`.
   - Leave `autonomy.forward_bill: draft`.

4. **Write the supplier list.**
   ```bash
   cp knowledge/suppliers.example.csv knowledge/suppliers.csv
   ```
   Replace the sample rows with the hotel's suppliers. Columns: `supplier, email,
   email_domain, tax_id, department, gl_code, approver_email, iban_last4`. `iban_last4`
   is the last 4 characters of the bank account the supplier is paid to. Leave it blank
   when unknown; the bank-account check is then skipped for that supplier.

5. **Copy the other knowledge files.**
   ```bash
   cp knowledge/property.example.md  knowledge/property.md
   cp knowledge/faq.example.md       knowledge/faq.md
   cp knowledge/forward.example.md   knowledge/forward.md
   cp knowledge/signature.example.md knowledge/signature.md
   ```
   Edit the departments table in `property.md` and the sign-off in `signature.md`.

6. **Connect the mailboxes.** Switch `systems.email.adapter` to `imap` in
   `config/hotel.yaml` and fill `.env` (see `docs/integrations.md#email`). Use an app
   password. Run `make doctor`: every mailbox must say `ok`.

7. **Optional: the PO list.** Export open POs to `data/imports/pos.csv`
   (`po_ref, supplier, amount, received`), or set `invoices.po_check: false`.

8. **Optional: the router.** If `inbox-router-ai` runs next to this repo, leave
   `intake.mode: auto`. The agent then uses the router's folder when the router is alive
   and its own mailboxes when it is not. Without the router, set `intake.mode: imap`.

9. **Check.**
   ```bash
   make doctor
   python3 tools/run.py --once --dry-run
   ```
   `--dry-run` reads the mailboxes and prints what it would do. It writes nothing.

## Done when

`make doctor` has no FAIL line, the dry run lists the hotel's real bills, and the
hotel has seen the output of `make demo`. Move on to `workflows/10-route-bills.md`.
