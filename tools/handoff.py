"""tools/handoff.py - the Inbox Engine handoff contract ``inbox-handoff/1``.

Same module name and same public functions in all 9 repos of the pack:

    dedup_key(msg, mailbox_address)            thread_key(message_id)
    resolve_intake(settings)                   write_heartbeat(code)
    claim_email(dedup_key, owner, handoff_id)  claim_next(code)
    finish(handoff, result)                    return_to_router(handoff, reason)
    register_thread(message_id, agent, item_id, quote_id)
    write_quote(quote)   read_quotes(status="open")   update_quote(quote_id, **fields)

The folder (default ``../inbox-handoff``) is plain files. Every write is atomic
(``tmp/`` then ``os.replace``). A claim is an ``os.rename`` and an email claim is
an ``O_EXCL`` create, so two processes can never own the same thing. Nothing here
writes anything on ``--dry-run``, and this agent never creates the shared folder:
the router does. This agent only ever writes under ``claimed/invoices/``,
``done/invoices/``, ``returned/``, ``claims/``, ``threads/``, ``quotes/``
and ``agents/invoices.heartbeat.json``.

Status machine (who writes what): ``queued`` (router) -> ``claimed`` (this agent
renames the file) -> ``done`` or ``returned`` (this agent). ``human`` is the router's.
"""

from __future__ import annotations

import hashlib
import json
import sys
import os
import shutil
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

_TOOLS = Path(__file__).resolve().parent
for _p in (str(_TOOLS), str(_TOOLS.parent)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from core.config import Settings, load_settings, repo_root
from core.log import get_logger

log = get_logger("handoff")

CONTRACT = "inbox-handoff/1"
AGENT_CODE = "invoices"
SLUG = "inbox-invoices-ai"
AGENT_VERSION = "0.1.0"


class HandoffError(RuntimeError):
    """A handoff problem a person can act on. The message is shown as is."""


# --------------------------------------------------------------------------
# the `result` object (spec 12.5). This block is byte-identical in all 9 repos.
# --------------------------------------------------------------------------
RESULT_KEYS = ("outcome", "by", "item_id", "review_status", "summary", "quote_id", "at")
OUTCOMES = ("drafted", "sent", "needs_human", "skipped", "failed")


def normalize_result(result: dict | None, by: str, at: str) -> dict:
    """Every key of spec 12.5 present; `item_id` is the core.store id as a string ("" = none).

    Unknown extra keys are kept. `at` is the time of this result.
    """
    out = {"outcome": "drafted", "by": by, "item_id": "", "review_status": "",
           "summary": "", "quote_id": "", **dict(result or {})}
    out["by"] = str(out.get("by") or by)
    out["item_id"] = "" if out.get("item_id") is None else str(out["item_id"])
    out["review_status"] = str(out.get("review_status") or "")
    out["summary"] = str(out.get("summary") or "")
    out["quote_id"] = str(out.get("quote_id") or "")
    out["at"] = at
    return out


def returned_result(reason: str, by: str, at: str) -> dict:
    """The `result` of a returned file: outcome `skipped`, the reason in `summary`."""
    return normalize_result({"outcome": "skipped", "review_status": "skipped",
                             "summary": reason[:300]}, by, at)


def forced_dir(settings: Any) -> str:
    """`INBOX_HANDOFF_DIR` from the environment wins over `handoff.dir`; ignored in `make demo`."""
    if getattr(settings, "demo", False):
        return ""
    return os.environ.get("INBOX_HANDOFF_DIR", "").strip()


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------
def _settings(settings: Settings | None) -> Settings:
    return settings if settings is not None else load_settings()


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(value: str) -> datetime | None:
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _cfg(settings: Settings, key: str, default: Any) -> Any:
    return settings.agent_get(f"handoff.{key}", default)


def configured_dir(settings: Settings | None = None) -> str:
    """The folder exactly as written in config (used in messages)."""
    return str(_cfg(_settings(settings), "dir", "../inbox-handoff"))


def handoff_dir(settings: Settings | None = None) -> Path:
    """The shared folder. A relative path resolves from the repo root."""
    raw = Path(forced_dir(_settings(settings)) or configured_dir(settings)).expanduser()
    return Path(os.path.normpath(raw if raw.is_absolute() else repo_root() / raw))


def _local_today(settings: Settings) -> str:
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo(settings.hotel.timezone)).strftime("%Y-%m-%d")
    except Exception:  # noqa: BLE001 - unknown zone name: fall back to UTC
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _atomic_write(root: Path, target: Path, obj: dict) -> None:
    """Write ``obj`` as JSON via ``root/tmp``, fsync, then ``os.replace``."""
    tmp_dir = root / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = tmp_dir / f"{target.name}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False, indent=2)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, target)


def _read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _field(msg: Any, name: str) -> str:
    value = msg.get(name, "") if isinstance(msg, dict) else getattr(msg, name, "")
    return str(value or "")


# --------------------------------------------------------------------------
# keys (computed the same way in all 9 repos)
# --------------------------------------------------------------------------
def dedup_key(msg: Any, mailbox_address: str) -> str:
    """First 16 hex chars of sha256(mailbox + newline + Message-ID without < >).

    With no Message-ID header: sha256 of from_email, subject, received_at and the
    first 500 characters of the body. ``msg`` is an ``EmailMessage`` or the
    ``email`` block of a handoff file.
    """
    mid = _field(msg, "message_id_header").replace("<", "").replace(">", "").strip().lower()
    if mid:
        basis = mailbox_address.strip().lower() + "\n" + mid
    else:
        from inbox_mail import iso_utc
        basis = (_field(msg, "from_email").lower() + "\n" + _field(msg, "subject") + "\n"
                 + iso_utc(_field(msg, "received_at")) + "\n" + _field(msg, "body_text")[:500])
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()[:16]


def thread_key(message_id: str) -> str:
    """First 16 hex chars of sha256(lower(message_id without < >))."""
    mid = (message_id or "").replace("<", "").replace(">", "").strip().lower()
    return hashlib.sha256(mid.encode("utf-8")).hexdigest()[:16]


def handoff_id_for(key: str, hop: int = 1) -> str:
    return f"ho_{key}_{hop}"


def make_quote_id(code: str, store: Any, *, day: str | None = None,
                  dry_run: bool = False) -> str:
    """``Q-<CODE>-<YYYYMMDD>-<NNNN>``. The counter never moves on a dry run."""
    stamp = (day or datetime.now(timezone.utc).strftime("%Y-%m-%d")).replace("-", "")
    return f"Q-{code.upper()}-{stamp}-{store.next_sequence('quote', dry_run=dry_run):04d}"


# --------------------------------------------------------------------------
# intake choice and heartbeat
# --------------------------------------------------------------------------
def _contract_ok(root: Path) -> bool:
    try:
        return (root / "CONTRACT").read_text(encoding="utf-8").strip() == CONTRACT
    except OSError:
        return False


def router_age_minutes(settings: Settings | None = None) -> float | None:
    """Minutes since the router last wrote its heartbeat, or None if never."""
    settings = _settings(settings)
    data = _read_json(handoff_dir(settings) / "router.heartbeat.json")
    at = _parse_iso(str((data or {}).get("at", "")))
    if at is None:
        return None
    return max(0.0, (datetime.now(timezone.utc) - at).total_seconds() / 60)


def intake_reason(settings: Settings | None = None) -> tuple[str, str]:
    """``(mode, reason)``: which intake this pass uses and why, for the log line."""
    settings = _settings(settings)
    mode = str(settings.agent_get("intake.mode", "auto"))
    if mode == "handoff":
        return "handoff", "intake.mode is handoff"
    if mode == "imap":
        return "imap", "intake.mode is imap"
    root = handoff_dir(settings)
    if not root.is_dir() or not _contract_ok(root):
        return "imap", f"no {CONTRACT} folder at {configured_dir(settings)}"
    age = router_age_minutes(settings)
    stale = float(_cfg(settings, "router_stale_minutes", 15))
    if age is None:
        return "imap", "router heartbeat not found"
    if age > stale:
        return "imap", f"router last seen {int(age)} min ago (limit {int(stale)})"
    return "handoff", f"router seen {int(age)} min ago"


def resolve_intake(settings: Settings | None = None) -> str:
    """``"handoff"`` or ``"imap"``. The choice is logged on every pass."""
    mode, reason = intake_reason(settings)
    log.info(f"intake: {mode} ({reason})")
    return mode


def write_heartbeat(code: str = AGENT_CODE, settings: Settings | None = None) -> Path | None:
    """Rewrite ``agents/<code>.heartbeat.json``. Skipped on --dry-run and when the
    shared folder does not exist (this agent never creates it)."""
    settings = _settings(settings)
    if settings.dry_run:
        return None
    root = handoff_dir(settings)
    if not root.is_dir():
        return None
    target = root / "agents" / f"{code}.heartbeat.json"
    _atomic_write(root, target, {"at": _now(), "slug": SLUG, "version": AGENT_VERSION,
                                 "mode": settings.mode})
    return target


# --------------------------------------------------------------------------
# claims on one email
# --------------------------------------------------------------------------
def claim_email(dedup_key: str, owner: str, handoff_id: str = "",
                settings: Settings | None = None) -> bool:
    """Create ``claims/<dedup_key>.json`` exclusively. True when the email is ours.

    True also when the claim already names ``owner`` (a retry of the same agent).
    False when another owner holds it: skip the email and log ``claimed by <owner>``.
    With no shared folder (a standalone repo) there is nothing to contend for: True.
    On --dry-run nothing is written.
    """
    settings = _settings(settings)
    root = handoff_dir(settings)
    if not root.is_dir():
        return True
    path = root / "claims" / f"{dedup_key}.json"
    if path.exists():
        return _claim_owner_is(path, owner)
    if settings.dry_run:
        return True
    path.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps({"dedup_key": dedup_key, "owner": owner, "handoff_id": handoff_id,
                       "at": _now()}).encode("utf-8")
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError:
        return _claim_owner_is(path, owner)
    try:
        os.write(fd, body)
    finally:
        os.close(fd)
    return True


def _claim_owner_is(path: Path, owner: str) -> bool:
    existing = (_read_json(path) or {}).get("owner", "")
    if existing == owner:
        return True
    log.info(f"claimed by {existing or 'someone else'}", claim=path.name)
    return False


# --------------------------------------------------------------------------
# the handoff file
# --------------------------------------------------------------------------
@dataclass
class Handoff:
    """One handoff file in memory plus where it lives on disk."""

    data: dict
    path: Path
    root: Path = field(default_factory=Path)

    @property
    def handoff_id(self) -> str:
        return str(self.data.get("handoff_id", ""))

    @property
    def dedup_key(self) -> str:
        return str(self.data.get("dedup_key", ""))

    @property
    def email(self) -> dict:
        return self.data.get("email") or {}

    @property
    def route(self) -> dict:
        return self.data.get("route") or {}

    @property
    def mailbox(self) -> dict:
        return self.data.get("mailbox") or {}


def _history(data: dict, status: str, note: str) -> None:
    data.setdefault("history", []).append(
        {"at": _now(), "by": SLUG, "status": status, "note": note})


def _require_folder(settings: Settings) -> Path:
    root = handoff_dir(settings)
    if not root.is_dir():
        raise HandoffError(f"handoff folder {configured_dir(settings)} not found: run "
                           "inbox-router-ai setup or set intake.mode: imap")
    if not _contract_ok(root):
        raise HandoffError(f"handoff folder {configured_dir(settings)} does not read "
                           f"{CONTRACT} in CONTRACT: this agent cannot use it")
    return root


def claim_next(code: str = AGENT_CODE, limit: int | None = None,
               settings: Settings | None = None) -> list[Handoff]:
    """Claim the files in ``queue/<code>/``. Returns what this pass must process.

    Files this agent already claimed earlier and did not finish (a pending
    interactive answer, a crash) come first: ``claimed/<code>/`` is this agent's
    own folder. Each new file is claimed by ``os.rename``; a ``FileNotFoundError``
    means another process took it, and it is skipped silently. A file whose
    ``contract`` is not ``inbox-handoff/1`` is left untouched with one warning.
    On --dry-run the files are only read: no rename, no rewrite.
    """
    settings = _settings(settings)
    root = _require_folder(settings)
    out: list[Handoff] = []
    claimed_dir = root / "claimed" / code
    for path in sorted(claimed_dir.glob("*.json")) if claimed_dir.is_dir() else []:
        data = _read_json(path)
        if data and data.get("contract") == CONTRACT:
            out.append(Handoff(data, path, root))
    queue_dir = root / "queue" / code
    waiting = []
    for path in sorted(queue_dir.glob("*.json")) if queue_dir.is_dir() else []:
        data = _read_json(path)
        if data is None:
            continue
        if data.get("contract") != CONTRACT:
            log.warn(f"{path.name}: contract is {data.get('contract')!r}, not {CONTRACT}; "
                     "left untouched")
            continue
        waiting.append((str(data.get("created_at", "")), path, data))
    for _, path, data in sorted(waiting, key=lambda t: (t[0], t[1].name)):
        if limit is not None and len(out) >= limit:
            break
        if settings.dry_run:
            out.append(Handoff(data, path, root))
            continue
        target = claimed_dir / path.name
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.rename(path, target)
        except FileNotFoundError:
            continue
        data["status"] = "claimed"
        data["updated_at"] = _now()
        _history(data, "claimed", "claimed")
        _atomic_write(root, target, data)
        out.append(Handoff(data, target, root))
    return out


def find_done(handoff_id: str, code: str = AGENT_CODE,
              settings: Settings | None = None) -> Path | None:
    root = handoff_dir(_settings(settings))
    hits = sorted((root / "done" / code).glob(f"*/{handoff_id}.json"))
    return hits[-1] if hits else None


def load_handoff(handoff_id: str, code: str = AGENT_CODE,
                 settings: Settings | None = None) -> Handoff | None:
    """A handoff this agent owns, from ``claimed/`` or ``done/``. None if absent."""
    settings = _settings(settings)
    root = handoff_dir(settings)
    for path in (root / "claimed" / code / f"{handoff_id}.json",
                 find_done(handoff_id, code, settings)):
        if path is not None and path.is_file():
            data = _read_json(path)
            if data:
                return Handoff(data, path, root)
    return None


def finish(handoff: Handoff, result: dict, note: str = "",
           settings: Settings | None = None) -> Path | None:
    """Write the done file with ``result``. Calling it again rewrites the same file.

    The first call moves the file from ``claimed/`` to ``done/<code>/<date>/``. Later
    calls (the team approved, edited, rejected or sent) rewrite it in place and add a
    history line, so the done file is always the latest truth.
    """
    settings = _settings(settings)
    if settings.dry_run:
        return None
    root = handoff.root
    data = handoff.data
    result = normalize_result({**result, "by": SLUG}, SLUG, _now())
    data["status"] = "done"
    data["result"] = result
    data["updated_at"] = _now()
    _history(data, "done", note or str(result.get("summary", ""))[:200])
    existing = find_done(handoff.handoff_id, settings=settings)
    target = existing or (root / "done" / AGENT_CODE / _local_today(settings)
                          / f"{handoff.handoff_id}.json")
    _atomic_write(root, target, data)
    if handoff.path != target:
        try:
            handoff.path.unlink()
        except FileNotFoundError:
            pass
    handoff.path = target
    return target


def return_to_router(handoff: Handoff, reason: str,
                     settings: Settings | None = None) -> Path | None:
    """Hand the file back: not mine, or cannot do. ``returned/<id>.json``."""
    settings = _settings(settings)
    if settings.dry_run:
        return None
    root = handoff.root
    data = handoff.data
    data["status"] = "returned"
    data["updated_at"] = _now()
    data["result"] = returned_result(reason, SLUG, _now())
    _history(data, "returned", reason)
    target = root / "returned" / f"{handoff.handoff_id}.json"
    _atomic_write(root, target, data)
    if handoff.path != target:
        try:
            handoff.path.unlink()
        except FileNotFoundError:
            pass
    handoff.path = target
    return target


# --------------------------------------------------------------------------
# threads and quotes
# --------------------------------------------------------------------------
def register_thread(message_id: str, agent: str, item_id: Any, quote_id: str = "",
                    settings: Settings | None = None) -> Path | None:
    """Record a Message-ID this agent just SENT, so the router can send replies back."""
    settings = _settings(settings)
    root = handoff_dir(settings)
    if settings.dry_run or not root.is_dir() or not message_id:
        return None
    target = root / "threads" / f"{thread_key(message_id)}.json"
    _atomic_write(root, target, {"message_id": message_id, "agent": agent,
                                 "item_id": item_id, "quote_id": quote_id, "at": _now()})
    return target


def is_known_thread(email_block: dict, settings: Settings | None = None) -> bool:
    """True when In-Reply-To or References names a Message-ID we sent (12.7)."""
    root = handoff_dir(_settings(settings))
    ids = [str(email_block.get("in_reply_to", ""))] + str(
        email_block.get("references", "")).split()
    return any(i.strip() and (root / "threads" / f"{thread_key(i)}.json").is_file()
               for i in ids)


def write_quote(quote: dict, settings: Settings | None = None) -> Path | None:
    """Write ``quotes/<quote_id>.json`` (an approved quote the follow-up agent reads)."""
    settings = _settings(settings)
    root = handoff_dir(settings)
    if settings.dry_run:
        return None
    if not root.is_dir():
        raise HandoffError(f"handoff folder {configured_dir(settings)} not found")
    quote_id = str(quote.get("quote_id", ""))
    if not quote_id:
        raise HandoffError("a quote needs a quote_id")
    data = {"contract": CONTRACT, "status": "open", "updated_at": _now(), **quote}
    target = root / "quotes" / f"{quote_id}.json"
    _atomic_write(root, target, data)
    return target


def read_quotes(status: str | None = "open",
                settings: Settings | None = None) -> list[dict]:
    """Quotes in the shared folder, oldest first. ``status=None`` returns all."""
    root = handoff_dir(_settings(settings))
    out = []
    for path in sorted((root / "quotes").glob("*.json")) if (root / "quotes").is_dir() else []:
        data = _read_json(path)
        if data and data.get("contract") == CONTRACT and (
                status is None or data.get("status") == status):
            out.append(data)
    return out


def update_quote(quote_id: str, settings: Settings | None = None, **fields: Any) -> dict:
    """Merge ``fields`` into one quote file and rewrite it atomically."""
    settings = _settings(settings)
    root = handoff_dir(settings)
    path = root / "quotes" / f"{quote_id}.json"
    data = _read_json(path)
    if data is None:
        raise HandoffError(f"quote {quote_id} not found in {configured_dir(settings)}/quotes")
    if settings.dry_run:
        return {**data, **fields}
    data.update(fields)
    data["updated_at"] = _now()
    _atomic_write(root, path, data)
    return data


# --------------------------------------------------------------------------
# housekeeping
# --------------------------------------------------------------------------
def prune(settings: Settings | None = None) -> int:
    """Delete this agent's own done folders and claims older than ``retention_days``."""
    settings = _settings(settings)
    root = handoff_dir(settings)
    if settings.dry_run or not root.is_dir():
        return 0
    cutoff = datetime.now(timezone.utc) - timedelta(days=int(_cfg(settings, "retention_days", 30)))
    removed = 0
    done_root = root / "done" / AGENT_CODE
    for day_dir in sorted(done_root.glob("*")) if done_root.is_dir() else []:
        try:
            day = datetime.strptime(day_dir.name, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if day < cutoff:
            shutil.rmtree(day_dir, ignore_errors=True)
            removed += 1
    for claim in sorted((root / "claims").glob("*.json")) if (root / "claims").is_dir() else []:
        data = _read_json(claim) or {}
        at = _parse_iso(str(data.get("at", "")))
        if data.get("owner") == SLUG and at and at < cutoff:
            claim.unlink(missing_ok=True)
            removed += 1
    return removed
