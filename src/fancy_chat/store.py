"""Where threads are kept: the interface, and a store for one process that forgets on restart."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import NamedTuple, Protocol

from .contract import Event, State
from .errors import DuplicateRecordError, SeqConflictError
from .projection import apply_event, empty_state
from .wire import encode


class Page(NamedTuple):
    """What follows a cursor."""

    #: Set when the cursor is older than the events kept: the thread at the checkpoint.
    reset: State | None
    events: list[Event]


class OpenThread(NamedTuple):
    thread_id: str
    seq: int
    #: When its last event was appended.
    last_ms: int


class UndoAction(NamedTuple):
    action_id: str
    thread_id: str
    kind: str
    deadline_ms: int
    state: str


class Store(Protocol):
    """Each method is atomic, across every process that shares the store."""

    async def append(self, thread_id: str, events: Sequence[Event], *, after: int, now_ms: int) -> list[Event]:
        """Appends all the events or none, numbering them from `after + 1`.

        Raises `SeqConflictError` when the thread's last seq is not `after`. An `approval.requested`
        or `question.asked` claims its id for this thread, and raises `DuplicateRecordError` when any
        thread has it. `turn.started` lists the turn as open and `turn.settled` closes it.
        """
        ...

    async def read(self, thread_id: str, after: int, *, limit: int, max_bytes: int) -> Page:
        """At most `limit` events after the cursor, and at most `max_bytes` but always one."""
        ...

    async def prune(self, thread_id: str, keep: int) -> None:
        """Folds all but the last `keep` events into the thread's checkpoint."""
        ...

    async def locate(self, record_id: str) -> str | None:
        """The thread an approval or question belongs to."""
        ...

    async def open_threads(self, after: str, limit: int) -> list[OpenThread]:
        """Threads with an open turn whose id sorts after `after`, in order of id."""
        ...

    async def claim_run(self, thread_id: str, turn_id: str, seq: int) -> bool:
        """True once for each `seq` of an open turn, and never for one below a claimed one."""
        ...

    async def open_undo(self, action: UndoAction) -> None: ...

    async def undo_action(self, action_id: str) -> UndoAction | None: ...

    async def claim_undo(self, action_id: str, current: str, to: str) -> bool:
        """Moves the action from one state to another. True for exactly one caller."""
        ...

    async def expired_undos(self, now_ms: int, limit: int) -> list[UndoAction]:
        """Open actions whose deadline has passed, the oldest first."""
        ...

    async def close(self) -> None: ...


def record_id(event: Event) -> str | None:
    """The approval or question id an event claims."""
    if event["type"] == "approval.requested":
        return str(event["data"]["approval"]["approvalId"])
    if event["type"] == "question.asked":
        return str(event["data"]["question"]["questionId"])
    return None


def turn_id(event: Event) -> str:
    return str(event["data"].get("turnId"))


@dataclass
class _Thread:
    seq: int = 0
    last_ms: int = 0
    #: The state at `floor`, as JSON, once events were pruned.
    checkpoint: str = ""
    floor: int = 0
    events: list[str] = field(default_factory=list)
    #: Open turns, each with the seq of the last run claimed.
    turns: dict[str, int] = field(default_factory=dict)


class MemoryStore:
    """For development, tests, and an app that is one process and may forget."""

    def __init__(self) -> None:
        self._threads: dict[str, _Thread] = {}
        self._records: dict[str, str] = {}
        self._undos: dict[str, UndoAction] = {}

    async def append(self, thread_id: str, events: Sequence[Event], *, after: int, now_ms: int) -> list[Event]:
        thread = self._threads.get(thread_id) or _Thread()
        if thread.seq != after:
            raise SeqConflictError(thread_id)
        claims: dict[str, str] = {}
        for event in events:
            claim = record_id(event)
            if claim is not None:
                if claim in self._records or claim in claims:
                    raise DuplicateRecordError(claim)
                claims[claim] = thread_id
        stored = [{**event, "seq": after + index} for index, event in enumerate(events, 1)]
        thread.events += [encode(event) for event in stored]
        thread.seq, thread.last_ms = after + len(stored), now_ms
        self._threads[thread_id] = thread
        self._records.update(claims)
        for event in stored:
            if event["type"] == "turn.started":
                thread.turns.setdefault(turn_id(event), 0)
            elif event["type"] == "turn.settled":
                thread.turns.pop(turn_id(event), None)
        return stored

    async def read(self, thread_id: str, after: int, *, limit: int, max_bytes: int) -> Page:
        thread = self._threads.get(thread_id) or _Thread()
        reset = json.loads(thread.checkpoint) if after < thread.floor else None
        start = max(0, after - thread.floor)
        events: list[Event] = []
        for text in thread.events[start : start + limit]:
            max_bytes -= len(text.encode())
            if events and max_bytes < 0:
                break
            events.append(json.loads(text))
        return Page(reset, events)

    async def prune(self, thread_id: str, keep: int) -> None:
        thread = self._threads.get(thread_id)
        if thread is None or len(thread.events) <= keep:
            return
        cut = len(thread.events) - keep
        state = json.loads(thread.checkpoint) if thread.checkpoint else empty_state()
        for text in thread.events[:cut]:
            apply_event(state, json.loads(text))
        thread.checkpoint, thread.floor = encode(state), thread.floor + cut
        del thread.events[:cut]

    async def locate(self, record_id: str) -> str | None:
        return self._records.get(record_id)

    async def open_threads(self, after: str, limit: int) -> list[OpenThread]:
        ids = sorted(name for name, thread in self._threads.items() if thread.turns and name > after)
        return [OpenThread(name, self._threads[name].seq, self._threads[name].last_ms) for name in ids[:limit]]

    async def claim_run(self, thread_id: str, turn_id: str, seq: int) -> bool:
        turns = self._threads[thread_id].turns if thread_id in self._threads else {}
        if turns.get(turn_id, seq) >= seq:
            return False
        turns[turn_id] = seq
        return True

    async def open_undo(self, action: UndoAction) -> None:
        self._undos[action.action_id] = action

    async def undo_action(self, action_id: str) -> UndoAction | None:
        return self._undos.get(action_id)

    async def claim_undo(self, action_id: str, current: str, to: str) -> bool:
        action = self._undos.get(action_id)
        if action is None or action.state != current:
            return False
        self._undos[action_id] = action._replace(state=to)
        return True

    async def expired_undos(self, now_ms: int, limit: int) -> list[UndoAction]:
        due = [a for a in self._undos.values() if a.state == "open" and a.deadline_ms <= now_ms]
        return sorted(due, key=lambda action: action.deadline_ms)[:limit]

    async def close(self) -> None:
        return None
