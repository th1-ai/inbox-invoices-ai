#!/usr/bin/env python3
"""tools/review.py - work the review queue: list / show / approve / edit / reject / send.

    python3 tools/review.py list [--status needs_human] [--limit 50]
    python3 tools/review.py show <id>
    python3 tools/review.py approve <id> [--note "..."]
    python3 tools/review.py edit <id> --body-file forward.txt [--subject "..."] [--note "..."]
    python3 tools/review.py reject <id> --reason "not our supplier"
    python3 tools/review.py retry <id>          # re-queue a failed forward
    python3 tools/review.py send                # forward everything approved or edited
    python3 tools/review.py stale               # go-live step: clear the shadow-era queue

Only this tool writes `approved` / `edited` / `rejected`. Only `send` (and
`tools/run.py` in live mode) writes `sending` / `sent`. Nothing here bypasses
`mode: shadow`: an approval in shadow is recorded and nothing is forwarded.
Every decision also rewrites the handoff done file, so the router and the other
agents of the pack always see the latest state.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_TOOLS = Path(__file__).resolve().parent
for _p in (str(_TOOLS), str(_TOOLS.parent)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import pipeline  # noqa: E402
from core.config import ConfigError  # noqa: E402
from core.review import (WriteBlocked, approve, edit, list_queue, reject, retry,  # noqa: E402
                         show, stale_backlog)
from core.store import Store, StoreError  # noqa: E402
from inbox_config import load_checked_settings  # noqa: E402


def _label(item) -> str:
    draft = item.draft or {}
    sample = "[SAMPLE] " if item.is_sample else ""
    return f"{sample}{draft.get('subject') or (item.payload or {}).get('email', {}).get('subject', '')}"


def cmd_list(store, args) -> int:
    items = list_queue(store, status=args.status, kind="bill_forward", limit=args.limit)
    if not items:
        print("Nothing is waiting for you.")
        return 0
    print(f"{len(items)} item(s) waiting:\n")
    for item in items:
        print(f"  {item.id[:8]}  {item.review_status:<14} {_label(item)[:90]}")
    print("\nRun `python3 tools/review.py show <id>` for the full forward and the reasons.")
    return 0


def _resolve(store, ref: str):
    item = store.get_item(ref)
    if item is None:
        matches = [i for i in store.list_items(limit=1000) if i.id.startswith(ref)]
        item = matches[0] if len(matches) == 1 else None
    if item is None:
        raise StoreError(f"no item {ref} (or the id is not unique): run `make review`")
    return item


def cmd_show(store, args) -> int:
    item = _resolve(store, args.id)
    draft = item.draft or {}
    print(f"item {item.id}   status: {item.review_status}   intent: {item.intent or '-'}")
    if item.is_sample:
        print("[SAMPLE] this item comes from the shipped fixtures, not your mailbox")
    if draft.get("held_reasons"):
        print("HELD FOR A PERSON: " + "; ".join(draft["held_reasons"]))
    print(f"\nTo:      {draft.get('to', '-')}")
    if draft.get("cc"):
        print(f"Cc:      {', '.join(draft['cc'])}")
    print(f"Subject: {draft.get('subject', '-')}")
    print(f"Files:   {', '.join(draft.get('attachment_names') or []) or 'none'}\n")
    print(draft.get("body", "(no draft)"))
    print("--- history ---")
    for event in store.list_events(item.id):
        print(f"  {event['ts']}  {event['actor']:<6} {event['action']}")
    if args.json:
        print(json.dumps(item.as_dict(), indent=2, ensure_ascii=False, default=str))
    return 0


def _after(settings, store, item_id: str, bill_status: str | None = None):
    item = store.get_item(item_id)
    if item is not None:
        if bill_status:
            pipeline.set_bill_status(store, (item.draft or {}).get("bill_id"), bill_status)
        pipeline.refresh_done(settings, item)
    return item


def cmd_approve(settings, store, args) -> int:
    item = approve(store, _resolve(store, args.id).id, note=args.note or "")
    _after(settings, store, item.id)
    print(f"approved {item.id[:8]}. Run `python3 tools/review.py send` to forward it"
          + (" (blocked while mode is shadow: see docs/safety.md)." if settings.mode == "shadow" else "."))
    return 0


def cmd_edit(settings, store, args) -> int:
    item = _resolve(store, args.id)
    new_draft = dict(item.draft or {})
    new_draft["body"] = Path(args.body_file).read_text(encoding="utf-8")
    if args.subject:
        new_draft["subject"] = args.subject
    edit(store, item.id, new_draft, note=args.note or "")
    _after(settings, store, item.id)
    print(f"edited {item.id[:8]}: the recipient stays {new_draft.get('to')}. Run `send` to forward it.")
    return 0


def cmd_reject(settings, store, args) -> int:
    item = reject(store, _resolve(store, args.id).id, reason=args.reason or "")
    _after(settings, store, item.id, "skipped")
    print(f"rejected {item.id[:8]}")
    return 0


def cmd_retry(settings, store, args) -> int:
    item = retry(store, _resolve(store, args.id).id)
    _after(settings, store, item.id)
    print(f"queued {item.id[:8]} for another forward attempt")
    return 0


def cmd_send(settings, store, args) -> int:
    result = pipeline.send_approved(settings, store, limit=args.limit)
    if not any(result[k] for k in ("sent", "failed", "blocked")):
        print("Nothing approved or edited is waiting to forward.")
        return 0
    for line in result["messages"]:
        print(line)
    print(f"\n{result['sent']} forwarded, {result['blocked']} blocked, {result['failed']} failed.")
    return 1 if result["failed"] else 0


def cmd_stale(settings, store, args) -> int:
    moved = stale_backlog(store)
    for item_id in moved:
        _after(settings, store, item_id)
    print(f"marked {len(moved)} item(s) stale. Nothing from before go-live will be forwarded.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("list", help="what is waiting for a person")
    p.add_argument("--status", default=None)
    p.add_argument("--limit", type=int, default=50)
    p = sub.add_parser("show", help="the full forward, the reasons and the history")
    p.add_argument("id")
    p.add_argument("--json", action="store_true", help="also print the raw item")
    p = sub.add_parser("approve", help="approve the forward as drafted")
    p.add_argument("id")
    p.add_argument("--note", default="")
    p = sub.add_parser("edit", help="rewrite the forward, then queue it")
    p.add_argument("id")
    p.add_argument("--body-file", required=True)
    p.add_argument("--subject", default=None)
    p.add_argument("--note", default="")
    p = sub.add_parser("reject", help="discard the forward")
    p.add_argument("id")
    p.add_argument("--reason", "--note", dest="reason", default="")
    p = sub.add_parser("retry", help="re-queue a failed forward")
    p.add_argument("id")
    p = sub.add_parser("send", help="forward everything approved or edited")
    p.add_argument("--limit", type=int, default=20)
    sub.add_parser("stale", help="go-live step: mark everything still un-sent as stale")
    args = parser.parse_args(argv)

    try:
        settings = load_checked_settings()
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 1
    store = pipeline.open_store(settings)
    try:
        if args.command == "list":
            return cmd_list(store, args)
        if args.command == "show":
            return cmd_show(store, args)
        handler = {"approve": cmd_approve, "edit": cmd_edit, "reject": cmd_reject,
                   "retry": cmd_retry, "send": cmd_send, "stale": cmd_stale}[args.command]
        return handler(settings, store, args)
    except (StoreError, WriteBlocked, FileNotFoundError) as exc:
        print(f"cannot do that: {exc}", file=sys.stderr)
        return 1
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
