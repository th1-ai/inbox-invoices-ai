# Workflow: shadow to live

Objective: let approved forwards really reach the accounts mailbox, once the drafts
have proved right. Going live is the hotel's decision. Never switch it yourself.

## Checklist (all must be true)

1. At least **30 reviewed items** (approved, edited or rejected) over at least a week.
   `make report` shows the counts.
2. The edit rate is under **10%**: fewer than 1 in 10 forwards needed a change.
3. Every held item so far was held for a good reason, and no real bill was held only
   because a supplier was missing from `knowledge/suppliers.csv`. Add the missing ones.
4. `make doctor` has no FAIL line and every mailbox is `ok`.
5. `invoices.accounts_mailbox` is the hotel's own address, confirmed by the hotel.
6. `knowledge/signature.md` exists and says an AI prepared the forward. `knowledge/forward.md`
   is the wording accounts wants.
7. The hotel knows what a held item means and who handles it.

## Go live

1. Clear the shadow-era queue so nothing old goes out by surprise:
   ```bash
   python3 tools/review.py stale
   ```
2. In `config/hotel.yaml` set `mode: live`.
3. Run one pass and read what it did:
   ```bash
   make run
   make review
   ```
4. Approve and forward by hand for a few days: `python3 tools/review.py send`.
5. Only then, and only if the hotel agrees, set `autonomy.forward_bill: send` in
   `config/agent.yaml`. A routine forward then goes to the accounts mailbox without a click.
   Fraud signals, unknown suppliers, unreadable bills and anything the router or the gate
   flagged still wait for a person, whatever this setting says.

## Kill switch

Set `mode: shadow` (or `AGENT_MODE=shadow` in `.env`). Every forward stops on the next
pass. Also set `autonomy.forward_bill: draft` if you had changed it.

## What does not change in live mode

The agent still never pays, approves or changes a bill, and never replies to a supplier.
