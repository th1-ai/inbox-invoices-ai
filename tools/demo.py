#!/usr/bin/env python3
"""tools/demo.py - the whole loop on the bundled fixtures, zero credentials.

    make demo
    python3 tools/demo.py

Forces `llm.provider=mock`, `mode=shadow` and mock adapters, whatever config/hotel.yaml
says, so it works on a fresh clone with a blank .env. It reads `fixtures/inbound/`
through the same code a real mailbox uses, in imap mode, on its own database
(data/demo/demo.db). It never touches the shared handoff folder, never calls send and
runs on a fixed date (2026-06-03) so the output is the same every time.

The last line is the one every check reads:

    DEMO OK — N items processed, N drafted, 0 sent (shadow)
"""

from __future__ import annotations

import sys
import textwrap
from datetime import date
from pathlib import Path

_TOOLS = Path(__file__).resolve().parent
for _p in (str(_TOOLS), str(_TOOLS.parent)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import inbox_mail  # noqa: E402
import pipeline  # noqa: E402
from core.config import ConfigError, repo_root, sub_data_dir  # noqa: E402
from core.log import summary_line  # noqa: E402
from inbox_config import load_checked_settings  # noqa: E402
from run import _count  # noqa: E402

DEMO_DAY = date(2026, 6, 3)


def main() -> int:
    try:
        settings = load_checked_settings(demo=True)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 1
    # hermetic: imap intake, and a handoff folder that cannot exist
    settings.agent["intake"] = {**(settings.agent.get("intake") or {}), "mode": "imap"}
    settings.agent["handoff"] = {**(settings.agent.get("handoff") or {}),
                                 "dir": "data/demo/no-handoff-folder"}

    demo_db = sub_data_dir("demo") / "demo.db"
    for suffix in ("", "-wal", "-shm"):
        Path(str(demo_db) + suffix).unlink(missing_ok=True)
    store = pipeline.open_store(settings, path=demo_db)

    pairs = inbox_mail.fetch_all(settings, limit=50)
    if not pairs:
        print("no fixtures found in fixtures/inbound/ - nothing to demo", file=sys.stderr)
        return 1
    suppliers = pipeline.be.load_suppliers(repo_root())[0]
    stats = {"processed": 0, "drafted": 0, "needs_human": 0, "sent": 0, "skipped": 0,
             "duplicates": 0, "urgent": 0}
    print(f"Inbox Invoices AI demo - {len(pairs)} sample email(s) from fixtures/inbound/ "
          f"(clock fixed at {DEMO_DAY})\n")
    first_ready = None
    for box, msg in pairs:
        inbound = pipeline.from_message(settings, box, msg)
        outcome = pipeline.process(settings, store, inbound, provider="mock", today=DEMO_DAY,
                                   suppliers=suppliers)
        _count(stats, outcome)
        item = outcome.item
        if first_ready is None and item.review_status == "pending_review":
            first_ready = item
        urgent = "  URGENT" if (item.draft or {}).get("urgent") else ""
        print(f"  {msg.id:<26} {item.review_status}{urgent}")
        for line in textwrap.wrap(outcome.summary, 96):
            print(f"      {line}")

    if first_ready is not None:
        draft = first_ready.draft or {}
        print("\nThe first forward, as it waits in the review queue (nothing was sent):\n")
        print(f"  To:      {draft.get('to')}")
        print(f"  Subject: {draft.get('subject')}")
        print(f"  Files:   {', '.join(draft.get('attachment_names') or []) or 'none'}\n")
        for line in str(draft.get("body", "")).splitlines()[:16]:
            print(f"  | {line}")
        print("  | ...")
    print(f"\n{stats['needs_human']} of {stats['processed']} need a person first "
          f"(fraud signals, unknown suppliers and unreadable bills always do).")
    print("Nothing was sent: mode is shadow, and the demo never calls send().")
    print("Next: `make review` to see the queue, or read workflows/10-route-bills.md.\n")
    print(f"DEMO OK — {summary_line(stats, settings.mode)}")
    store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
