# Workflow: working the review queue

Objective: turn each queued forward into a decision: approve, edit, or reject. In
`mode: shadow`, approving records the decision only. Nothing is forwarded until you
switch to `mode: live` (`workflows/90-go-live.md`).

## Steps

1. **See what is waiting.**
   ```bash
   make review
   python3 tools/review.py list --status needs_human
   ```
   Each line shows the short id, the status and the forward's subject. `[URGENT]` is a
   due or overdue bill or a reminder. `[CHECK]` is a held item.

2. **Read one in full.**
   ```bash
   python3 tools/review.py show <id>
   ```
   It prints the recipient, the subject, the held reasons, the full forward and the
   history. Read the reasons to the hotel in plain words before approving.

3. **Decide.**
   ```bash
   python3 tools/review.py approve <id>
   python3 tools/review.py edit <id> --body-file forward.txt --subject "[Bill] ..."
   python3 tools/review.py reject <id> --reason "not our supplier"
   ```
   `edit` changes the subject and body only. The recipient always stays the accounts
   mailbox. For a held item, a person must check the bill (phone the supplier on a number
   already on file for a bank-detail change) before approving the forward.

4. **Forward what was approved.**
   ```bash
   python3 tools/review.py send
   ```
   Claims everything `approved` or `edited` and forwards it to the accounts mailbox. In
   `mode: shadow` it is blocked and the approval stays. In live mode `make run` also
   forwards approved items at the start of each pass.

5. **A failed forward.** `send` marks the item `failed` with the error. Fix the cause,
   then `python3 tools/review.py retry <id>`.

## Example of the flow in live mode

```text
$ python3 tools/review.py approve 764dee3c
approved 764dee3c. Run `python3 tools/review.py send` to forward it.
$ python3 tools/review.py send
forwarded 764dee3c... to accounts@example.com
1 forwarded, 0 blocked, 0 failed.
```

## Rules

- Only `tools/review.py` writes `approved`, `edited`, `rejected`.
- Only `send` (and `tools/run.py` in live mode) writes `sending`, `sent`.
- Every decision also rewrites the handoff done file, so the router and the other agents
  see the latest state.
- A rejected item is final. The agent will not retry it.
- The agent never replies to a supplier. If a bill needs an answer, a person writes it.
