# Workflow: when something breaks

Read the whole message first. Every tool prints one line with the cause and a fix. Fix the
cause, run again, and add what you learned to this file.

| Symptom | Likely cause | What to do |
|---|---|---|
| `config error: autonomy.<x> cannot be send` | an action other than `forward_bill` is set to `send` | set it back to `draft` in `config/agent.yaml` |
| `config error: ... accounts_mailbox` | the accounts address is missing or not an email | set `invoices.accounts_mailbox` |
| `handoff folder ../inbox-handoff not found` | `intake.mode: handoff` with no router folder | run `inbox-router-ai` setup, or set `intake.mode: imap` |
| `integration error: email_imap: set IMAP_HOST and EMAIL_ADDRESS` | `.env` is empty for the default mailbox | fill `.env` (`docs/integrations.md#email`) |
| a mailbox is skipped with a warning | its `<prefix>EMAIL_PASSWORD` is not set | fill the prefixed variables for that mailbox |
| every PDF bill is "could not read the attachment" | `pypdf` is not installed, or the PDFs are scans | `make setup`; ask suppliers for text PDFs |
| a real supplier is "unknown supplier" | not in `knowledge/suppliers.csv`, or a different sender address | add a row (one per billing address) |
| a real bill is held as fraud | the supplier's bank account changed, or `iban_last4` is wrong | phone the supplier on a known number; fix `iban_last4` |
| exit code 3 | the `interactive` provider is waiting for you | answer the parked prompt in `data/pending/`, run again |
| `blocked: forward_bill - mode is shadow` | shadow is on | expected until go-live (`workflows/90-go-live.md`) |
| the same bill was forwarded twice | the supplier re-issued it under a new number and file | reject the second one; the agent cannot know |
| nothing happens in `handoff` mode | the queue is empty, or the router heartbeat is stale | `ls ../inbox-handoff/queue/invoices`; check the router runs |
| `claimed by another agent` | another agent of the pack took the email first | nothing: it is theirs |

## Useful commands

```bash
make doctor
python3 tools/run.py --once --dry-run
python3 tools/review.py show <id> --json
tail -n 50 data/logs/$(date +%F).jsonl
```

## Starting clean

`make clean` deletes `data/` runtime state (database, logs, exports, parked prompts).
Config, `.env` and `data/imports/` stay. It does not touch the shared handoff folder.
