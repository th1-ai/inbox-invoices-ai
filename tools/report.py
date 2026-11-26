#!/usr/bin/env python3
"""tools/report.py - what the agent did, and what it cost.

    make report
    python3 tools/report.py
    python3 tools/report.py --export

Counts bills by outcome, shows what was held for a person and why, how many
duplicates were caught, how long a bill waited between arriving in a mailbox and
being queued (or forwarded), and the model spend. Statements and reminders are not
counted as bills.

`--export` also writes the same row through `systems.sheets.adapter` (csv by default:
`data/exports/inbox_invoices_report.csv`). In `mode: shadow` that write is blocked like
every other write; the numbers on screen are still right.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

_TOOLS = Path(__file__).resolve().parent
for _p in (str(_TOOLS), str(_TOOLS.parent)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import pipeline  # noqa: E402
from core.adapters import get_sheets  # noqa: E402
from core.adapters.base import AdapterError  # noqa: E402
from core.config import ConfigError  # noqa: E402
from core.review import WriteBlocked  # noqa: E402
from core.store import Store, StoreError  # noqa: E402
from inbox_config import load_checked_settings  # noqa: E402


def _minutes(start: str, end: str) -> float | None:
    try:
        a = datetime.strptime(start, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        b = datetime.fromisoformat(end.replace("Z", "+00:00"))
        if b.tzinfo is None:
            b = b.replace(tzinfo=timezone.utc)
        delta = (b - a).total_seconds() / 60
        return delta if delta >= 0 else None
    except (TypeError, ValueError):
        return None


def gather(store: Store) -> dict:
    items = store.list_items(kind="bill_forward", limit=100000)
    bills = store.db.execute("SELECT * FROM bills").fetchall()
    real = [b for b in bills if b["doc_type"] in ("invoice", "credit_note")
            and b["status"] != "duplicate"]
    by_dept: dict[str, float] = {}
    for b in real:
        if b["status"] not in ("ready", "forwarded"):      # held bills are not counted in totals
            continue
        sign = -1.0 if b["doc_type"] == "credit_note" else 1.0   # a credit note reduces the total
        dept = b["department"] or "(not coded)"
        by_dept[dept] = round(by_dept.get(dept, 0.0) + sign * (b["total"] or 0.0), 2)
    edited_ids = {r["item_id"] for r in store.db.execute(
        "SELECT DISTINCT item_id FROM events WHERE action='status:edited'").fetchall() if r["item_id"]}
    waits, to_accounts = [], []
    for it in items:
        received = ((it.payload or {}).get("email") or {}).get("received_at", "")
        if it.is_sample:        # fixture dates are invented: never time them
            continue
        if it.review_status in ("pending_review", "needs_human") or it.sent_at:
            m = _minutes(received, it.created_at)
            if m is not None:
                waits.append(m)
        if it.sent_at:
            m = _minutes(received, it.sent_at)
            if m is not None:
                to_accounts.append(m)
    reasons: dict[str, int] = {}
    for it in items:
        if it.review_status == "needs_human":
            for r in (it.draft or {}).get("held_reasons", []):
                key = r.split(":")[0] if r.startswith("possible payment fraud") else r
                reasons[key] = reasons.get(key, 0) + 1
    cost = sum(float((json.loads(r["detail_json"] or "{}")).get("cost_usd") or 0.0)
               for r in store.db.execute("SELECT detail_json FROM events WHERE action='llm_call'"))
    counts = store.counts()
    reviewed = sum(counts.get(s, 0) for s in ("sent", "approved", "edited", "rejected"))
    return {
        "emails_seen": len(items), "bills": len(real),
        "statements": sum(1 for b in bills if b["doc_type"] == "statement"),
        "reminders": sum(1 for b in bills if b["doc_type"] == "reminder"),
        "forwarded": sum(1 for it in items if it.review_status in ("sent", "auto_sent")),
        "queued": counts.get("pending_review", 0), "held": counts.get("needs_human", 0),
        "duplicates": sum(1 for b in bills if b["status"] == "duplicate"),
        "urgent": sum(1 for b in real if b["urgent"]), "held_reasons": reasons,
        "by_department": by_dept,
        "edit_rate_pct": round(100 * len(edited_ids) / reviewed, 1) if reviewed else 0.0,
        "avg_minutes_to_queue": round(sum(waits) / len(waits), 1) if waits else None,
        "avg_minutes_to_accounts": round(sum(to_accounts) / len(to_accounts), 1) if to_accounts else None,
        "llm_cost_usd": round(cost, 4), "by_status": counts,
    }


def print_report(stats: dict, settings) -> None:
    cur = settings.hotel.currency
    print("Inbox Invoices AI - report\n")
    print(f"  Emails handled:             {stats['emails_seen']}")
    print(f"  Bills read (invoices, credit notes): {stats['bills']}")
    print(f"  Statements / reminders:     {stats['statements']} / {stats['reminders']} (not counted as bills)")
    print(f"  Forwarded to accounts:      {stats['forwarded']}")
    print(f"  Queued for review:          {stats['queued']}")
    print(f"  Held for a person:          {stats['held']}")
    for reason, n in sorted(stats["held_reasons"].items()):
        print(f"      {n} x {reason}")
    print(f"  Duplicates caught:          {stats['duplicates']}")
    print(f"  Marked urgent:              {stats['urgent']}")
    for dept, total in sorted(stats["by_department"].items()):
        print(f"      {dept}: {cur} {total:,.2f}")
    q, a = stats["avg_minutes_to_queue"], stats["avg_minutes_to_accounts"]
    print(f"  Mailbox to queue, average:  {q} min" if q is not None else
          "  Mailbox to queue, average:  nothing queued yet")
    print(f"  Mailbox to accounts, average: {a} min" if a is not None else
          "  Mailbox to accounts, average: nothing forwarded yet")
    print(f"  Edit rate:                  {stats['edit_rate_pct']}% of reviewed forwards were edited")
    print(f"  Model spend so far:         ${stats['llm_cost_usd']}")
    print("\n  By status: " + ", ".join(f"{k}={v}" for k, v in sorted(stats["by_status"].items())))
    print(f"\n  Mode: {settings.mode}. In shadow, nothing is forwarded: 'queued' is what would "
          f"have gone to accounts.")


def export_csv(settings, stats: dict) -> str:
    header = ["generated_at", "emails_seen", "bills", "forwarded", "queued", "held", "duplicates",
              "urgent", "edit_rate_pct", "avg_minutes_to_queue", "avg_minutes_to_accounts",
              "llm_cost_usd"]
    row = [datetime.now(timezone.utc).isoformat(timespec="seconds"), stats["emails_seen"],
           stats["bills"], stats["forwarded"], stats["queued"], stats["held"], stats["duplicates"],
           stats["urgent"], stats["edit_rate_pct"], stats["avg_minutes_to_queue"] or "",
           stats["avg_minutes_to_accounts"] or "", stats["llm_cost_usd"]]
    get_sheets(settings).append("inbox_invoices_report", [header, row])
    return "inbox_invoices_report"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--export", action="store_true",
                        help="also write the numbers via systems.sheets.adapter")
    args = parser.parse_args(argv)
    try:
        settings = load_checked_settings()
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 1
    store = pipeline.open_store(settings)
    try:
        stats = gather(store)
        print_report(stats, settings)
        if args.export:
            print(f"\nExported to: {export_csv(settings, stats)} ({settings.systems.sheets.adapter} adapter)")
        return 0
    except AdapterError as exc:
        print(f"integration error: {exc}", file=sys.stderr)
        print("Run `make doctor` to see what is missing and how to fix it.", file=sys.stderr)
        return 1
    except WriteBlocked as exc:
        print(f"blocked: {exc}", file=sys.stderr)
        print("--export writes via systems.sheets.adapter, which mode: shadow blocks like every "
              "other write. The numbers above are still accurate.", file=sys.stderr)
        return 1
    except StoreError as exc:
        print(f"cannot do that: {exc}", file=sys.stderr)
        return 1
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
