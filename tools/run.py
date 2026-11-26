#!/usr/bin/env python3
"""tools/run.py - route supplier bills to accounts.

    python3 tools/run.py --once
    python3 tools/run.py --watch
    python3 tools/run.py --once --dry-run
    python3 tools/run.py --once --limit 5
    python3 tools/run.py --once --provider mock

One pass: pick the intake (the router's handoff folder, or your own mailboxes over
IMAP), read each new email, check it, code it and queue the forward to your accounts
mailbox for review. In `mode: shadow` nothing is sent. In `mode: live` an approved
forward is sent on the next pass.

Exit codes: 0 ok, 3 waiting on an `interactive` answer (see the message), 1 an error.
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

_TOOLS = Path(__file__).resolve().parent
for _p in (str(_TOOLS), str(_TOOLS.parent)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import handoff as ho  # noqa: E402
import inbox_mail  # noqa: E402
import pipeline  # noqa: E402
from core.adapters.base import AdapterError  # noqa: E402
from core.config import ConfigError  # noqa: E402
from core.llm import LLMError, LLMPendingInteractive  # noqa: E402
from core.log import Run, get_logger, summary_line  # noqa: E402
from core.review import WriteBlocked  # noqa: E402
from core.store import StoreError  # noqa: E402
from inbox_config import load_checked_settings  # noqa: E402

log = get_logger("run")


def _count(stats: dict, outcome: "pipeline.Outcome") -> None:
    if not outcome.did_work:
        stats["skipped"] += 1
        return
    status = outcome.item.review_status
    if status == "skipped":
        stats["skipped"] += 1
        if outcome.summary.startswith("duplicate"):
            stats["duplicates"] += 1
        return
    stats["processed"] += 1
    stats["drafted"] += 1
    if status == "needs_human":
        stats["needs_human"] += 1
    if status == "auto_sent":
        stats["sent"] += 1
    if (outcome.item.draft or {}).get("urgent"):
        stats["urgent"] += 1


def _handoff_pass(settings, work, stats, *, limit, provider, today) -> None:
    suppliers = pipeline.be.load_suppliers(pipeline.repo_root())[0]
    for h in ho.claim_next(ho.AGENT_CODE, limit, settings):
        intent = str(h.route.get("intent", ""))
        if intent and intent not in pipeline.INVOICE_INTENTS:
            ho.return_to_router(h, f"intent {intent} is not a supplier bill", settings)
            stats["skipped"] += 1
            continue
        inbound = pipeline.from_handoff(settings, h)
        outcome = pipeline.process(settings, work, inbound, provider=provider, today=today,
                                   suppliers=suppliers)
        if not outcome.did_work:
            outcome.summary = outcome.summary or "already handled"
        _count(stats, outcome)
        ho.finish(h, pipeline.result_for(outcome.item, outcome.summary), settings=settings)
        log.info("handoff done", handoff_id=h.handoff_id, item_id=outcome.item.id,
                 status=outcome.item.review_status)


def _imap_pass(settings, work, stats, *, limit, provider, today) -> None:
    suppliers = pipeline.be.load_suppliers(pipeline.repo_root())[0]
    pairs = inbox_mail.fetch_all(settings, limit=limit)
    inbound_list = [pipeline.from_message(settings, box, msg) for box, msg in pairs]
    seen = work.already_processed("email", [i.dedup_key for i in inbound_list])
    for inbound in inbound_list:
        if inbound.dedup_key in seen:
            stats["skipped"] += 1
            continue
        _count(stats, pipeline.process(settings, work, inbound, provider=provider,
                                       today=today, suppliers=suppliers))


def one_pass(settings, store, *, limit: int, provider: str | None, today=None) -> tuple[int, dict]:
    stats = {"processed": 0, "drafted": 0, "needs_human": 0, "sent": 0, "skipped": 0,
             "duplicates": 0, "urgent": 0}
    work = store
    if settings.dry_run:  # a clone in memory: reads see real history, nothing is written back
        work = pipeline.open_store(settings, ":memory:")
        store.db.backup(work.db)
    with Run("route-bills", settings, store) as run:
        if settings.dry_run:
            run.stats["dry_run"] = True
        mode = ho.resolve_intake(settings)
        try:
            if settings.mode == "live" and not settings.dry_run:
                stats["sent"] += pipeline.send_approved(settings, work)["sent"]
            if mode == "handoff":
                _handoff_pass(settings, work, stats, limit=limit, provider=provider, today=today)
            else:
                _imap_pass(settings, work, stats, limit=limit, provider=provider, today=today)
        except LLMPendingInteractive as exc:
            run.stats.update(stats)
            print(str(exc))
            return 3, stats
        finally:
            run.stats.update(stats)
        reaped = work.reap_stuck_sending()
        if reaped:
            log.warn("reaped stuck sends", count=len(reaped))
        ho.write_heartbeat(ho.AGENT_CODE, settings)
        ho.prune(settings)
    if settings.dry_run:
        work.close()
    return 0, stats


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--once", action="store_true", help="run a single pass (default)")
    group.add_argument("--watch", action="store_true", help="keep running on the interval")
    parser.add_argument("--dry-run", action="store_true",
                        help="compute everything, write nothing, even in live mode")
    parser.add_argument("--limit", type=int, default=20, help="max emails per pass")
    parser.add_argument("--provider", default=None, help="override llm.provider for this run")
    parser.add_argument("--poll-seconds", type=int, default=None,
                        help="override the --watch interval (default: 600)")
    parser.add_argument("--job", default="main", help="the schedule: entry this run belongs to")
    args = parser.parse_args(argv)

    try:
        settings = load_checked_settings(provider=args.provider, dry_run=args.dry_run)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 1

    store = pipeline.open_store(settings)
    try:
        if args.watch:
            interval = args.poll_seconds or int(settings.agent_get("poll_seconds", 600))
            while True:
                code, stats = one_pass(settings, store, limit=args.limit, provider=args.provider)
                _print(stats, settings)
                if code != 0:
                    return code
                time.sleep(interval)
        code, stats = one_pass(settings, store, limit=args.limit, provider=args.provider)
        _print(stats, settings)
        return code
    except ho.HandoffError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except AdapterError as exc:
        print(f"integration error: {exc}", file=sys.stderr)
        print("Run `make doctor` to see what is missing and how to fix it.", file=sys.stderr)
        return 1
    except (LLMError, StoreError, WriteBlocked) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        store.close()


def _print(stats: dict, settings) -> None:
    print(summary_line(stats, settings.mode))
    print(f"  {stats['needs_human']} need a person, {stats['urgent']} urgent, "
          f"{stats['duplicates']} duplicate(s), {stats['skipped']} skipped"
          + ("  [dry run: nothing written]" if settings.dry_run else ""))


if __name__ == "__main__":
    raise SystemExit(main())
