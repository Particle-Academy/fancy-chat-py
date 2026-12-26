"""The agent's status, derived one way for every surface, and the client side of replay."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, NamedTuple

from .contract import Event

#: Every status, with the recovery actions offered when the host names none.
DEFAULT_RECOVERY: dict[str, list[str]] = {
    "not-started": [],
    "starting": ["stop"],
    "working": ["stop"],
    "cooling": [],
    "idle": [],
    "sleeping": [],
    "parked": ["open-hitl"],
    "paused-limit": ["wait"],
    "signed-out": ["sign-in"],
    "broken": ["restart"],
}


def derive_agent_status(snapshot: Mapping[str, Any], config: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """The status at `snapshot["now"]` (milliseconds). Pure: it never reads a clock.

    `config` takes `coolingMs` (15000), `sleepAfterMs` (600000) and `recovery`, a map of status
    to action ids that replaces the default for each status it names.
    """
    config = config or {}
    recovery = config.get("recovery") or {}

    def out(
        status: str, detail: object = None, since: object = None, fallback: list[str] | None = None
    ) -> dict[str, Any]:
        actions = recovery.get(status)
        if actions is None:
            actions = DEFAULT_RECOVERY[status] if fallback is None else fallback
        return {"status": status, "detail": detail, "since": since, "recovery": list(actions)}

    now = snapshot["now"]
    turn = snapshot.get("turn")
    state, since = (turn["state"], turn["since"]) if turn else (None, None)
    background, pending = snapshot.get("background") or 0, snapshot.get("pendingHitl") or 0
    plan, limit = snapshot.get("plan"), snapshot.get("limit")

    if isinstance(snapshot.get("broken"), str) and snapshot["broken"] != "":
        return out("broken", {"reason": snapshot["broken"]})
    if snapshot.get("signedIn") is False:
        return out("signed-out")
    if limit and limit["until"] > now:
        return out("paused-limit", {"until": limit["until"]})
    if state == "awaiting-human" or pending > 0:
        return out("parked", {"pending": pending}, since if state == "awaiting-human" else None)
    if state == "pending":
        return out("starting", None, since)
    if state in ("running", "cancelling"):
        detail = {"background": background, "plan": plan, "cancelling": state == "cancelling"}
        return out("working", detail, since, [] if state == "cancelling" else None)
    if background > 0:
        return out("working", {"background": background, "plan": plan, "cancelling": False}, None, [])
    settled = snapshot.get("lastSettledAt")
    if settled is None:
        return out("idle" if snapshot.get("everStarted") else "not-started")
    cooling, sleep_after = config.get("coolingMs", 15000), config.get("sleepAfterMs", 600000)
    if now - settled < cooling:
        return out("cooling", None, settled)
    if now - settled >= sleep_after:
        return out("sleeping", None, settled + sleep_after)
    return out("idle", None, settled + cooling)


@dataclass(frozen=True)
class SeqLog:
    """A reader's place in a thread: the last seq applied, and events held past a gap."""

    last_seq: int
    held: Mapping[int, Event] = field(default_factory=dict)


class Ingested(NamedTuple):
    log: SeqLog
    applied: list[Event]
    #: (last applied, first held) when there is a gap: ask again after the first.
    missing: tuple[int, int] | None


def new_seq_log(after: int = 0) -> SeqLog:
    return SeqLog(after)


def ingest_events(log: SeqLog, events: Iterable[Event]) -> Ingested:
    """Puts events in seq order for a reader: duplicates dropped, those past a gap held until it
    fills. A `thread.reset` moves the cursor to its own seq.
    """
    last, held, applied = log.last_seq, dict(log.held), []
    for event in events:
        if event["seq"] <= last:
            continue
        if event["type"] in ("thread.reset", "thread.snapshot"):
            applied.append(event)
            last = event["seq"]
            held = {seq: kept for seq, kept in held.items() if seq > last}
        else:
            held.setdefault(event["seq"], event)
        while last + 1 in held:
            last += 1
            applied.append(held.pop(last))
    return Ingested(SeqLog(last, held), applied, (last, min(held)) if held else None)
