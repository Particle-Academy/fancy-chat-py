"""The chat server: a log per thread, turns run by the host's agent, and people deciding.

Every change is one atomic append, decided on the thread as it then is: `_commit` reads the
log, asks for the events, and appends them only if nobody appended first, otherwise it asks
again. That is what makes a second approval, a second start or a second resume impossible,
in one process or in several that share a store.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
import secrets
import time
from collections import OrderedDict
from collections.abc import AsyncGenerator, Awaitable, Callable, Coroutine, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, TypeAlias, TypeVar

from .backend import AgentBackend, CancelOutcome, SuggestionRequest, SuggestsReplies, TurnInput
from .config import resolve_config
from .contract import (
    ENGLISH_TYPED_APPROVAL_PHRASES,
    Event,
    Origin,
    Part,
    Record,
    State,
    can_decide,
    can_submit_answer,
    check_plan_update,
    is_event_type,
    match_typed_approval,
    option_tone,
    pick_actionable,
    transition_delivery,
    validate_event,
)
from .errors import ChatError, DuplicateRecordError, SeqConflictError
from .parts import PartLimits, attachments_in, check_attachment, validate_part, validate_parts
from .projection import apply_event, empty_state, find, turn_move, turns_to_cancel_for_branch
from .store import MemoryStore, Store, UndoAction, record_id
from .suggestions import sanitize_suggestions
from .wire import clone, deeper_than, encode, iso, parse_ms

T = TypeVar("T")
Ability: TypeAlias = Literal["read", "write", "cancel", "decide"]
CancelMode: TypeAlias = Literal["stop", "interrupt"]
Hook: TypeAlias = Callable[..., Any]
Planner: TypeAlias = Callable[[State], Sequence[Record]]

_THREAD_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}")
_ACTOR_KINDS = ("agent", "human", "system")
_DECIDED = ("approved", "rejected", "edited", "applied", "apply-failed")
_RETRYABLE = ("failed", "interrupted", "cancelled")
#: Turn states in which no run of the backend can be going on.
_IDLE = ("pending", "awaiting-human")
#: What a requested approval may not already say about its own outcome.
_OUTCOME_FIELDS = ("decidedBy", "decision", "optionId", "note", "error")
#: Event types that are the server's or a person's, never a backend's.
_NOT_A_BACKENDS = (
    "thread.",
    "turn.started",
    "delivery.changed",
    "approval.decided",
    "approval.applied",
    "approval.withdrawn",
    "question.answered",
    "undo.",
    "suggestions.updated",
    "x-fancy-chat.",
)
_ATTEMPTS = 100
_REPLAY = 1000
#: Seconds a backend's `cancel` may take beyond the wait it was given.
_CANCEL_GRACE = 5.0

logger = logging.getLogger("fancy_chat")


class StagedWrite(Protocol):
    """A change an agent proposes and a person approves. Either method may be async."""

    def preview(self, proposal: Record) -> list[Part] | Awaitable[list[Part]]:
        """What the person sees before deciding, as message parts."""
        ...

    def apply(self, approval: Record, decision: str, edited: Any) -> Mapping[str, Any] | Awaitable[Mapping[str, Any]]:
        """Runs once, after a person approved or edited. Returns `{"ok": bool, "error"?: str}`.
        The error is shown to clients.
        """
        ...


class Undoable(Protocol):
    """An action a person can take back for a while. Exactly one of these runs, and once: a
    raise leaves the window open. Either may be async.
    """

    def commit(self, action_id: str, thread_id: str) -> Any: ...

    def revert(self, action_id: str, thread_id: str) -> Any: ...


@dataclass
class _Thread:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    state: State = field(default_factory=empty_state)
    #: The oldest seq still kept, as far as this process knows.
    floor: int = 0


@dataclass
class _Run:
    thread_id: str
    turn_id: str
    #: Approvals and questions raised in the run, published when it has parked.
    held: list[Record] = field(default_factory=list)
    #: The backend's own `park`, once it has yielded one.
    parked: Record | None = None


async def _settle(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


def _new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(8)}"


def _refused(turn_id: str, error: str, kind: object) -> Record:
    named = kind if is_event_type(kind) else None
    return {"type": "x-fancy-chat.refused", "turnId": turn_id, "data": {"type": named, "error": error}}


def _turn_event(turn_id: str, action: str, reason: str | None = None) -> Record:
    kind = "turn.transition" if action in ("start", "park", "resume", "cancel") else "turn.settled"
    data = {"turnId": turn_id, "action": action, **({"reason": reason} if reason else {})}
    return {"type": kind, "turnId": turn_id, "data": data}


def _started(message_id: str) -> Record:
    turn_id = _new_id("u")
    return {"type": "turn.started", "turnId": turn_id, "data": {"turnId": turn_id, "messageId": message_id}}


def _delivery(message_id: str, action: str, **extra: Any) -> Record:
    return {"type": "delivery.changed", "data": {"messageId": message_id, "action": action}, **extra}


def _withdrawn(approval: Record, *, expired: bool = False) -> Record:
    data = {"approvalId": approval["approvalId"], **({"expired": True} if expired else {})}
    return {"type": "approval.withdrawn", "turnId": approval.get("turnId"), "data": data}


def _active(state: State) -> Record | None:
    return next((turn for turn in reversed(state["turns"]) if turn["state"] != "settled"), None)


def _turn_state(state: State, turn_id: object) -> str | None:
    turn = find(state["turns"], "turnId", turn_id)
    return turn["state"] if turn else None


def _closed(state: State, turn_id: object) -> bool:
    """Whether a record's turn takes nothing more. A record that names no turn stays open."""
    return turn_id is not None and _turn_state(state, turn_id) in (None, "settled", "cancelling")


def _applying(approval: Record) -> bool:
    """Approved, and the change not yet made."""
    return approval["state"] in ("approved", "edited") and isinstance(approval.get("stagedWrite"), str)


def _unwanted(state: State, message: Record) -> bool:
    """A waiting message the agent must never see: taken back, or its turn ended before it began."""
    ended = any(turn["messageId"] == message["id"] and turn["state"] == "settled" for turn in state["turns"])
    return ended or bool(message["superseded"] or message["retracted"])


def _pending(state: State, turn_id: str) -> list[Record]:
    return [a for a in state["approvals"] if a.get("turnId") == turn_id and a["state"] == "pending"]


def _answered(state: State, turn_id: str) -> tuple[list[Record], list[Record]]:
    """The turn's decided approvals and answered questions, in the order they were raised."""
    approvals = [a for a in state["approvals"] if a.get("turnId") == turn_id and a["state"] in _DECIDED]
    questions = [q for q in state["questions"] if q.get("turnId") == turn_id and q["state"] == "answered"]
    return approvals, questions


def _answered_ids(state: State, turn_id: str) -> list[str]:
    approvals, questions = _answered(state, turn_id)
    return [a["approvalId"] for a in approvals] + [q["questionId"] for q in questions]


def _good_id(value: object) -> bool:
    """An id that can stand in a URL path."""
    return isinstance(value, str) and 0 < len(value) <= 128 and value.isprintable() and value not in (".", "..")


def _plain_text(parts: list[Part]) -> str:
    return "\n\n".join(part["text"] for part in parts if part.get("kind") == "text" and part.get("text"))


class Chat:
    """One chat server. Bind what your app decides; anything left out refuses.

    `actor(request)` returns `{"kind", "id", "label"?}` or None, and `access(request, thread_id,
    ability)` must return exactly True. Any hook may be async. A plain one runs on the event
    loop, so make one that blocks async.
    """

    def __init__(
        self,
        *,
        actor: Hook | None = None,
        access: Hook | None = None,
        backend: AgentBackend | None = None,
        attachment: Hook | None = None,
        store: Store | None = None,
        config: Mapping[str, Any] | None = None,
        staged_writes: Mapping[str, StagedWrite] | None = None,
        undoables: Mapping[str, Undoable] | None = None,
        on_parking: Hook | None = None,
        on_settled: Hook | None = None,
        on_error: Callable[[BaseException], Any] | None = None,
        nudge: Hook | None = None,
        dispatch: Hook | None = None,
        clock: Callable[[], int] | None = None,
    ) -> None:
        hooks: dict[str, Hook | None] = {
            "actor": actor,
            "access": access,
            "attachment": attachment,
            "on_parking": on_parking,
            "on_settled": on_settled,
            "on_error": on_error,
            "nudge": nudge,
            "dispatch": dispatch,
            "clock": clock,
        }
        for name, hook in hooks.items():
            if hook is not None and not callable(hook):
                raise TypeError(f"chat: `{name}` must be a function.")
        self.config = resolve_config(config)
        self.store: Store = store if store is not None else MemoryStore()
        self._backend = backend
        self._hooks = hooks
        self._writes = dict(staged_writes or {})
        self._undoables = dict(undoables or {})
        self._threads: OrderedDict[str, _Thread] = OrderedDict()
        self._watchers: dict[str, set[asyncio.Future[None]]] = {}
        self._work: set[asyncio.Task[Any]] = set()
        self._runs: dict[str, asyncio.Task[Any]] = {}
        self._modes: dict[str, str] = {}
        self._closing = False
        limits = self.config["limits"]
        self._part_limits = PartLimits(limits["part_bytes"], limits["part_depth"], limits["parts_per_message"])

    def now(self) -> int:
        clock = self._hooks["clock"]
        return int(clock()) if clock else time.time_ns() // 1_000_000

    def report(self, error: BaseException) -> None:
        """Tells the host. What went wrong is never put in a thread or a response."""
        hook = self._hooks["on_error"]
        if hook is None:
            logger.error("chat: %s", type(error).__name__, exc_info=error)
            return
        try:
            hook(error)
        except Exception:
            logger.exception("chat: on_error raised")

    # ------------------------------------------------------------------ tasks

    def _spawn(self, work: Coroutine[Any, Any, T]) -> asyncio.Task[T]:
        task = asyncio.create_task(work)
        self._work.add(task)
        task.add_done_callback(self._work.discard)
        return task

    async def _whole(self, work: Coroutine[Any, Any, T]) -> T:
        """Runs to the end even when the client that asked goes away half way."""
        return await asyncio.shield(self._spawn(work))

    async def idle(self) -> None:
        """Waits until nothing this process started is still running."""
        while self._work:
            await asyncio.wait(set(self._work))

    async def aclose(self) -> None:
        """Stops the turns running here, as failed, waits for the rest, and closes the store."""
        self._closing = True
        for task in list(self._runs.values()):
            task.cancel()
        await self.idle()
        await self.store.close()

    # ---------------------------------------------------------------- the log

    def _thread(self, thread_id: str) -> _Thread:
        thread = self._threads.get(thread_id)
        if thread is None:
            thread = self._threads[thread_id] = _Thread()
            while len(self._threads) > self.config["limits"]["cached_threads"]:
                self._threads.popitem(last=False)
        self._threads.move_to_end(thread_id)
        return thread

    async def _catch_up(self, thread_id: str, thread: _Thread) -> State:
        while True:
            after = thread.state["lastSeq"]
            page = await self.store.read(thread_id, after, limit=_REPLAY, max_bytes=self.config["poll"]["page_bytes"])
            if page.reset is not None:
                thread.floor = page.reset["lastSeq"]
                if thread.floor > thread.state["lastSeq"]:
                    thread.state = page.reset
            for event in page.events:
                # Another reader may have applied some of these while this one waited.
                if event["seq"] == thread.state["lastSeq"] + 1:
                    apply_event(thread.state, event)
            if not page.events:
                return thread.state

    async def _state(self, thread_id: str) -> State:
        """The thread as it is now. Shared: read it, never change it or hand it out."""
        return await self._catch_up(thread_id, self._thread(thread_id))

    async def thread_state(self, thread_id: str, at: int | None = None) -> State:
        """The projected thread, now or as of a seq. For your own code: it asks nobody's leave."""
        self._check_thread_id(thread_id)
        state = await self._state(thread_id)
        if at is None:
            return clone(state)  # type: ignore[no-any-return]
        if at > state["lastSeq"]:
            raise ChatError("snapshot.at", 422)
        old = _Thread()
        page_bytes = self.config["poll"]["page_bytes"]
        page = await self.store.read(thread_id, 0, limit=_REPLAY, max_bytes=page_bytes)
        if page.reset is not None:
            old.state = page.reset
        if at < old.state["lastSeq"]:
            raise ChatError("snapshot.gone", 410)
        while old.state["lastSeq"] < at:
            for event in page.events:
                if event["seq"] <= at:
                    apply_event(old.state, event)
            page = await self.store.read(thread_id, page.events[-1]["seq"], limit=_REPLAY, max_bytes=page_bytes)
        return old.state

    def _stamp(self, thread_id: str, partial: Mapping[str, Any]) -> Event:
        """A whole event from the caller's part of one. Size, shape and depth are checked here,
        for every event there is.
        """
        event: Event = {
            "v": 1,
            "seq": 1,
            "threadId": thread_id,
            "at": iso(self.now()),
            "type": partial.get("type"),
            "actor": partial.get("actor") or {"kind": "system", "id": "fancy-chat"},
            "data": partial.get("data", {}),
        }
        for key in ("runId", "turnId", "parentRunId", "rootRunId"):
            if key in partial:
                event[key] = partial[key]
        if error := validate_event(event):
            raise ChatError(error, 422)
        if deeper_than(event, self.config["limits"]["json_depth"] + 8):
            raise ChatError("event.data", 422)
        try:
            text = encode(event)
        except ValueError:
            raise ChatError("event.data", 422) from None
        if len(text.encode()) > self.config["limits"]["event_bytes"]:
            raise ChatError("event.size", 413)
        return json.loads(text)  # type: ignore[no-any-return]

    async def _commit(
        self, thread_id: str, plan: Planner, *, drive: bool = True, resumed_by: str | None = None
    ) -> list[Event]:
        """Appends what `plan` makes of the thread as it is, all of it or none.

        `plan` may run more than once, so it only reads. `drive` starts the turns the events
        start or resume, and what follows a turn that settled.
        """
        thread = self._thread(thread_id)
        async with thread.lock:
            for _ in range(_ATTEMPTS):
                state = await self._catch_up(thread_id, thread)
                events = [self._stamp(thread_id, partial) for partial in plan(state)]
                if not events:
                    return []
                settled = _check_turns(state, events)
                events = self._withdraw_settled(thread_id, state, events)
                try:
                    stored = await self.store.append(thread_id, events, after=state["lastSeq"], now_ms=self.now())
                except SeqConflictError:
                    continue
                for event in stored:
                    apply_event(thread.state, event)
                break
            else:
                raise ChatError("chat.busy", 503)
        await self._committed(thread_id, thread, stored, settled, drive, resumed_by)
        return stored

    def _withdraw_settled(self, thread_id: str, state: State, events: list[Event]) -> list[Event]:
        """The events, each settled turn followed by the withdrawal of what it still waited for."""
        gone = [event["data"].get("approvalId") for event in events]
        whole = []
        for event in events:
            whole.append(event)
            if event["type"] == "turn.settled":
                left = [a for a in _pending(state, event["data"]["turnId"]) if a["approvalId"] not in gone]
                whole += [self._stamp(thread_id, _withdrawn(approval)) for approval in left]
        return whole

    async def _committed(
        self,
        thread_id: str,
        thread: _Thread,
        stored: list[Event],
        settled: list[str],
        drive: bool,
        resumed_by: str | None,
    ) -> None:
        for watcher in self._watchers.get(thread_id, ()):
            if not watcher.done():
                watcher.set_result(None)
        seq, keep = stored[-1]["seq"], self.config["retention"]["events"]
        await self._tell("nudge", thread_id, seq)
        if keep and seq - thread.floor > keep + max(1, keep // 10):
            await self.store.prune(thread_id, keep)
            thread.floor = seq - keep
        for turn_id in settled:
            self._modes.pop(turn_id, None)
            turn = find(thread.state["turns"], "turnId", turn_id)
            if turn is not None:
                await self._tell("on_settled", thread_id, turn_id, turn["outcome"], turn["reason"])
        if not drive:
            return
        for event in stored:
            data = event["data"]
            job = {"threadId": thread_id, "turnId": data.get("turnId"), "seq": event["seq"]}
            if event["type"] == "turn.started":
                await self._dispatch({"type": "turn", **job})
            elif event["type"] == "turn.transition" and data["action"] == "resume":
                await self._dispatch({"type": "resume", **job, "recordId": resumed_by})
        if settled:
            await self._dequeue(thread_id)
            await self._offer_suggestions(thread_id, settled[-1])

    async def _tell(self, hook: str, *args: Any) -> None:
        """Calls a hook whose failure changes nothing."""
        if self._hooks[hook] is None:
            return
        try:
            await _settle(self._hooks[hook](*args))  # type: ignore[misc]
        except Exception as error:
            self.report(error)

    async def append(self, thread_id: str, event: Mapping[str, Any]) -> Event:
        """Appends your own event: `{type, data, actor?, turnId?, runId?}`. For your own code.

        An approval or question gets the same checks as an agent's, and is open to a person at
        once. Ids are unique across all threads.
        """
        self._check_thread_id(thread_id)
        if str(event.get("type")).startswith("thread."):
            raise ChatError("event.type", 422)

        kind = str(event.get("type")).partition(".")[0]
        asks = event.get("type") in ("approval.requested", "question.asked")

        def check(state: State, turn_id: object) -> None:
            if asks and _closed(state, turn_id):
                raise ChatError(f"{kind}.state", 409)

        async def work() -> Event:
            # Before the preview, and again on the thread as it is when it goes in.
            check(await self._state(thread_id), event.get("turnId"))
            checked = await self._prepare(thread_id, event, "server")

            def plan(state: State) -> list[Record]:
                check(state, checked.get("turnId"))
                return [checked]

            try:
                return (await self._commit(thread_id, plan, drive=False))[0]
            except DuplicateRecordError:
                raise ChatError(f"{kind}.duplicate", 409) from None

        return await self._whole(work())

    # --------------------------------------------------------------- the host

    def _check_thread_id(self, thread_id: str) -> None:
        if not isinstance(thread_id, str) or not _THREAD_ID.fullmatch(thread_id):
            raise ChatError("thread.id", 422)

    async def resolve_actor(self, request: Any) -> Record:
        """Who the host says is asking. Nothing in a request's body is ever looked at for this."""
        actor, access = self._hooks["actor"], self._hooks["access"]
        if actor is None or access is None:
            raise ChatError("chat.unconfigured", 403)
        found = await _settle(actor(request))
        if (
            not isinstance(found, Mapping)
            or found.get("kind") not in _ACTOR_KINDS
            or not isinstance(found.get("id"), str)
            or found["id"] == ""
        ):
            raise ChatError("chat.actor", 401)
        label = found.get("label")
        named = {"label": label} if isinstance(label, str) and label != "" else {}
        return {"kind": found["kind"], "id": found["id"], **named}

    async def _authorize(self, request: Any, thread_id: str, ability: Ability) -> None:
        self._check_thread_id(thread_id)
        access = self._hooks["access"]
        if access is None or await _settle(access(request, thread_id, ability)) is not True:
            raise ChatError("chat.access", 403)

    async def _enter(self, request: Any, thread_id: str, ability: Ability) -> Record:
        actor = await self.resolve_actor(request)
        await self._authorize(request, thread_id, ability)
        if ability != "read":
            self._require_human(actor)
        return actor

    def _require_human(self, actor: Record) -> None:
        if not can_decide(actor):
            raise ChatError("chat.actor.human", 403)

    async def _admit(self, request: Any, thread_id: str, parts: list[Part], actor: Record) -> None:
        """Every file and image a person attaches, checked and then put to the host."""
        rules, hook = self.config["attachments"], self._hooks["attachment"]
        for part in attachments_in(parts):
            if error := check_attachment(part, **rules):
                raise ChatError(error, 413 if error == "attachment.size" else 422)
            if hook is None or await _settle(hook(request, thread_id, clone(part), dict(actor))) is not True:
                raise ChatError("chat.attachment", 403)

    # ---------------------------------------------------------------- reading

    def backend_capabilities(self) -> dict[str, bool]:
        given = self._backend.capabilities() if self._backend is not None else {}
        return {name: given.get(name) is True for name in ("steering", "cancel", "approvals")}

    async def capabilities(self, request: Any, thread_id: str) -> Record:
        await self._enter(request, thread_id, "read")
        return {"capabilities": self.backend_capabilities()}

    async def snapshot(self, request: Any, thread_id: str, at: int | None = None) -> Record:
        await self._enter(request, thread_id, "read")
        state = await self.thread_state(thread_id, at)
        return {"snapshot": state, "seq": state["lastSeq"], "capabilities": self.backend_capabilities()}

    async def _events_after(self, thread_id: str, after: int) -> list[Event]:
        """The next page for a cursor. One older than what is kept gets a `thread.reset` first."""
        poll = self.config["poll"]
        page = await self.store.read(thread_id, after, limit=poll["limit"], max_bytes=poll["page_bytes"])
        if page.reset is None:
            return page.events
        reset = self._reset_event(thread_id, page.reset)
        return [reset, *page.events[: poll["limit"] - 1]]

    def _reset_event(self, thread_id: str, state: State) -> Event:
        return {
            "v": 1,
            "seq": state["lastSeq"],
            "threadId": thread_id,
            "at": iso(self.now()),
            "type": "thread.reset",
            "actor": {"kind": "system", "id": "fancy-chat"},
            "data": {"snapshot": state},
        }

    async def _wait_after(self, thread_id: str, after: int, seconds: float, interval_ms: int) -> list[Event]:
        """The next page, waiting up to `seconds` for one. Events from this process wake it;
        those from another are seen within the interval.
        """
        deadline = time.monotonic() + seconds
        while True:
            watcher: asyncio.Future[None] = asyncio.get_running_loop().create_future()
            watchers = self._watchers.setdefault(thread_id, set())
            watchers.add(watcher)
            try:
                events = await self._events_after(thread_id, after)
                left = deadline - time.monotonic()
                if events or left <= 0:
                    return events
                await asyncio.wait([watcher], timeout=min(interval_ms / 1000, left))
            finally:
                watchers.discard(watcher)
                if not watchers:
                    del self._watchers[thread_id]

    async def poll(self, request: Any, thread_id: str, after: int = 0, wait_ms: int | None = None) -> Record:
        """Events after a cursor, waiting for some up to `poll.max_wait_ms`."""
        await self._enter(request, thread_id, "read")
        poll = self.config["poll"]
        wait = min(poll["wait_ms"] if wait_ms is None else max(0, wait_ms), poll["max_wait_ms"])
        events = await self._wait_after(thread_id, after, wait / 1000, poll["interval_ms"])
        return {"events": events, "next": events[-1]["seq"] if events else after}

    async def stream(self, request: Any, thread_id: str, after: int = 0) -> AsyncGenerator[str, None]:
        """Server-sent events from a cursor. It ends after `sse.max_duration_ms`; the browser
        comes back with its cursor, and access is asked again.
        """
        await self._enter(request, thread_id, "read")
        return self._frames(thread_id, after)

    async def _frames(self, thread_id: str, after: int) -> AsyncGenerator[str, None]:
        sse = self.config["sse"]
        end = time.monotonic() + sse["max_duration_ms"] / 1000
        yield f"retry: {sse['retry_ms']}\n\n"
        while (left := end - time.monotonic()) > 0:
            wait = min(left, sse["heartbeat_ms"] / 1000)
            events = await self._wait_after(thread_id, after, wait, sse["interval_ms"])
            # A page at a time, and none is read before the last one was taken.
            for event in events:
                yield f"id: {event['seq']}\ndata: {encode(event)}\n\n"
                after = event["seq"]
            if not events and wait < left:
                yield ": heartbeat\n\n"

    # ---------------------------------------------------------------- sending

    async def send(self, request: Any, thread_id: str, body: Mapping[str, Any]) -> Record:
        """A person's message: `{parts, supersedes?}`. Starts a turn, or queues behind one."""
        return await self._whole(self._send(request, thread_id, body))

    async def _send(self, request: Any, thread_id: str, body: Mapping[str, Any]) -> Record:
        actor = await self._enter(request, thread_id, "write")
        if self._backend is None:
            raise ChatError("chat.backend", 503)
        parts: Any = body.get("parts")
        if error := validate_parts(parts, "agent", self._part_limits):
            raise ChatError(error, 422)
        await self._admit(request, thread_id, parts, actor)
        supersedes = body.get("supersedes")
        if supersedes is None:
            typed = await self._typed_decision(request, thread_id, actor, parts)
            if typed is not None:
                return typed
        return await self._submit(thread_id, actor, parts, supersedes)

    async def retry(self, request: Any, thread_id: str, turn_id: str) -> Record:
        """Sends the message behind a failed, interrupted or cancelled turn again."""
        return await self._whole(self._retry(request, thread_id, turn_id))

    async def _retry(self, request: Any, thread_id: str, turn_id: str) -> Record:
        actor = await self._enter(request, thread_id, "write")
        if self._backend is None:
            raise ChatError("chat.backend", 503)
        state = await self._state(thread_id)
        turn = find(state["turns"], "turnId", turn_id)
        if turn is None:
            raise ChatError("turn.unknown", 404)
        if turn["outcome"] not in _RETRYABLE:
            raise ChatError("turn.state", 409)
        origin = find(state["messages"], "id", turn["messageId"])
        if origin is None or not origin["parts"]:
            raise ChatError("turn.no-message", 422)
        parts = clone(origin["parts"])
        # Whoever retries need not be who sent it, and access may have changed since.
        await self._admit(request, thread_id, parts, actor)
        return await self._submit(thread_id, actor, parts, None)

    async def _submit(self, thread_id: str, actor: Record, parts: list[Part], supersedes: object) -> Record:
        message_id = _new_id("m")
        message: Record = {"id": message_id, "role": "user", "parts": parts, "delivery": "sent"}
        if supersedes is not None:
            message["supersedes"] = supersedes
        running: list[str] = []
        # A turn left waiting on an approval that expired must not hold this message up.
        await self._commit(thread_id, self._expire)

        def plan(state: State) -> list[Record]:
            running.clear()
            events: list[Record] = [{"type": "message.created", "actor": actor, "data": {"message": message}}]
            active, dropped = _active(state), set[str]()
            if supersedes is not None:
                target = find(state["messages"], "id", supersedes)
                if (
                    target is None
                    or target["role"] != "user"
                    or (target["author"].get("kind"), target["author"].get("id")) != (actor["kind"], actor["id"])
                ):
                    raise ChatError("message.supersedes", 422)
                dropped.add(target["id"])
                if self.config["edit_resend"]["policy"] == "truncate":
                    removed, cancelled = self._truncate(state, target["id"])
                    dropped |= {row["data"]["messageId"] for row in removed if row["type"] == "message.retracted"}
                    events += removed
                    running.extend(cancelled)
                    if any(row["type"] == "turn.settled" for row in removed):
                        active = None
            queued = [m["id"] for m in state["messages"] if m["delivery"] == "queued"]
            dropped |= {m["id"] for m in state["messages"] if _unwanted(state, m)}
            events += [_delivery(queued_id, "drop") for queued_id in queued if queued_id in dropped]
            waiting = [queued_id for queued_id in queued if queued_id not in dropped]
            if active is not None or waiting:
                if len(waiting) >= self.config["limits"]["queue_length"]:
                    raise ChatError("queue.full", 429)
                events.append(_delivery(message_id, "queue"))
            if active is None:
                # A queue left by a server that stopped goes first.
                events.append(_started(waiting[0] if waiting else message_id))
            return events

        stored = await self._commit(thread_id, plan)
        for turn_id in running:
            await self._stop_run(thread_id, turn_id, "stop")
        turns = (await self._state(thread_id))["turns"]
        delivery = "sent" if any(turn["messageId"] == message_id for turn in turns) else "queued"
        return {"messageId": message_id, "seq": stored[0]["seq"], "delivery": delivery}

    def _truncate(self, state: State, target_id: str) -> tuple[list[Record], list[str]]:
        """What removing everything after a message takes, and the turns it stops."""
        at = next(i for i, row in enumerate(state["order"]) if row == {"kind": "message", "id": target_id})
        rows = [row["id"] for row in state["order"][at + 1 :]]
        branch = {**state, "branches": [{"supersededId": target_id, "rowIds": rows}]}
        events = [
            {"type": "message.retracted", "data": {"messageId": m["id"]}}
            for m in state["messages"]
            if m["id"] in rows and not m["retracted"]
        ]
        events += [_withdrawn(a) for a in state["approvals"] if a["approvalId"] in rows and a["state"] == "pending"]
        running = []
        for turn_id in turns_to_cancel_for_branch(branch, target_id):
            was = _turn_state(state, turn_id)
            if was != "cancelling":
                events.append(_turn_event(turn_id, "cancel"))
            if was in _IDLE:
                events.append(_turn_event(turn_id, "cancelled"))
            running.append(turn_id)
        return events, running

    async def _dequeue(self, thread_id: str) -> None:
        def plan(state: State) -> list[Record]:
            if _active(state) is not None or self._closing:
                return []
            events = []
            for message in state["messages"]:
                if message["delivery"] != "queued":
                    continue
                if _unwanted(state, message):
                    events.append(_delivery(message["id"], "drop"))
                    continue
                events.append(_started(message["id"]))
                break
            return events

        await self._commit(thread_id, plan)

    async def unsend(self, request: Any, thread_id: str, message_id: str) -> Record:
        """The author takes back a message that still waits its turn."""

        async def work() -> Record:
            actor = await self._enter(request, thread_id, "write")

            def plan(state: State) -> list[Record]:
                message = find(state["messages"], "id", message_id)
                if message is None:
                    raise ChatError("message.unknown", 404)
                author = message["author"]
                if (author.get("kind"), author.get("id")) != (actor["kind"], actor["id"]):
                    raise ChatError("message.author", 403)
                # One a turn was started for is on its way, whatever its delivery says.
                started = any(turn["messageId"] == message_id for turn in state["turns"])
                if message["delivery"] != "queued" or started:
                    raise ChatError("delivery.illegal", 409)
                return [_delivery(message_id, "unsend", actor=actor)]

            [event] = await self._commit(thread_id, plan)
            return {"messageId": message_id, "delivery": "unsent", "seq": event["seq"]}

        return await self._whole(work())

    # ------------------------------------------------------- people deciding

    def _waiting(self, state: State, turn_id: str, ignoring: Sequence[str] = ()) -> bool:
        """Whether the turn still waits: for a person, or for an approved change to be made."""
        for approval in state["approvals"]:
            if approval.get("turnId") != turn_id or approval["approvalId"] in ignoring:
                continue
            if approval["state"] == "pending" or _applying(approval):
                return True
        return any(
            question.get("turnId") == turn_id and question["state"] == "open" and question["questionId"] not in ignoring
            for question in state["questions"]
        )

    def _resume(self, state: State, turn_id: Any, ignoring: Sequence[str] = ()) -> list[Record]:
        """The resume of a parked turn that waits for nothing any more, or nothing."""
        if _turn_state(state, turn_id) != "awaiting-human" or self._waiting(state, turn_id, ignoring):
            return []
        return [_turn_event(turn_id, "resume")]

    def _expired(self, approval: Record) -> bool:
        deadline = approval.get("expiresAt")
        if deadline is None:
            return False
        # One that names no instant has passed.
        return self.now() >= (parse_ms(deadline) or 0)

    def _expire(self, state: State) -> list[Record]:
        """Closes the approvals that expired. A turn parked on one cannot go on, so it ends, and
        whatever else it asked is withdrawn.
        """
        late = [a for a in state["approvals"] if a["state"] == "pending" and self._expired(a)]
        events = [_withdrawn(approval, expired=True) for approval in late]
        expired = {a.get("turnId") for a in state["approvals"] if a in late or a["state"] == "expired"}
        for turn in state["turns"]:
            if turn["state"] == "awaiting-human" and turn["turnId"] in expired:
                events += [_withdrawn(a) for a in _pending(state, turn["turnId"]) if a not in late]
                events.append(_turn_event(turn["turnId"], "reap", "approval.expired"))
        return events

    async def decide(self, request: Any, approval_id: str, body: Mapping[str, Any]) -> Record:
        """A person's decision: `{optionId, note?, edited?}`. The first one stands."""

        async def work() -> Record:
            actor = await self.resolve_actor(request)
            self._require_human(actor)
            thread_id = await self._locate(approval_id, "approval")
            await self._authorize(request, thread_id, "decide")
            return (await self._take_decision(thread_id, approval_id, actor, body))[1]

        return await self._whole(work())

    async def _locate(self, wanted: str, kind: str) -> str:
        thread_id = await self.store.locate(wanted) if _good_id(wanted) else None
        if thread_id is None:
            raise ChatError(f"{kind}.unknown", 404)
        return thread_id

    async def _take_decision(
        self,
        thread_id: str,
        approval_id: str,
        actor: Record,
        body: Mapping[str, Any],
        before: Sequence[Record] = (),
        following: Sequence[Record] = (),
    ) -> tuple[int, Record]:
        """Records the decision, makes the approved change, and resumes the turn. `before` and
        `following` go into the log with the decision, or not at all. Returns the first seq.
        """
        expired = False

        def decision(state: State) -> list[Record]:
            nonlocal expired
            record = find(state["approvals"], "approvalId", approval_id)
            if record is None:
                raise ChatError("approval.unknown", 404)
            if record["state"] != "pending" or _closed(state, record.get("turnId")):
                raise ChatError("approval.state", 409)
            expired = self._expired(record)
            if expired:
                return self._expire(state)
            option = next((o for o in record["options"] if o["id"] == body.get("optionId")), None)
            if option is None:
                raise ChatError("approval.option", 422)
            note, choice = body.get("note"), option_tone(option["kind"])[1]
            data = {
                "approvalId": approval_id,
                "decision": choice,
                "decidedBy": actor,
                "optionId": option["id"],
                "note": note if isinstance(note, str) else None,
            }
            decided = {"type": "approval.decided", "actor": actor, "turnId": record.get("turnId"), "data": data}
            writes = choice != "reject" and isinstance(record.get("stagedWrite"), str)
            resumed = [] if writes else self._resume(state, record.get("turnId"), [approval_id])
            return [*before, decided, *following, *resumed]

        stored = await self._commit(thread_id, decision, resumed_by=approval_id)
        if expired:
            raise ChatError("approval.expired", 409)
        record = await self._record(thread_id, "approvals", "approvalId", approval_id)
        if _applying(record):
            applied = await self._apply(record, body.get("edited"))
            await self._commit(
                thread_id,
                lambda state: [applied, *self._resume(state, record.get("turnId"), [approval_id])],
                resumed_by=approval_id,
            )
            record = await self._record(thread_id, "approvals", "approvalId", approval_id)
        return stored[0]["seq"], {"approval": record, "seq": (await self._state(thread_id))["lastSeq"]}

    async def _record(self, thread_id: str, name: str, key: str, value: str) -> Record:
        return clone(find((await self._state(thread_id))[name], key, value))  # type: ignore[no-any-return]

    async def _apply(self, record: Record, edited: Any) -> Record:
        """Makes an approved change. Only the one caller whose decision was recorded gets here."""
        write = self._writes.get(record["stagedWrite"])
        result: Any = {"error": "apply.unregistered"}
        try:
            if write is not None:
                result = await _settle(write.apply(clone(record), record["decision"], edited))
            ok = isinstance(result, Mapping) and result.get("ok") is True
            error = result.get("error") if isinstance(result, Mapping) else None
        except Exception as raised:
            self.report(raised)
            ok, error = False, "apply.exception"
        data: Record = {"approvalId": record["approvalId"], "ok": ok}
        if not ok:
            data["error"] = error if isinstance(error, str) else "apply.failed"
        return {"type": "approval.applied", "turnId": record.get("turnId"), "data": data}

    async def _typed_decision(self, request: Any, thread_id: str, actor: Record, parts: list[Part]) -> Record | None:
        """Typed approval, for hosts that turn it on: a message that is exactly one of the host's
        phrases, while an approval is the one thing waiting, is the decision. It is never
        delivered to the agent.
        """
        typed = self.config["typed_approval"]
        if not typed["enabled"] or len(parts) != 1 or parts[0]["kind"] != "text":
            return None
        state = await self._state(thread_id)
        items = []
        for index, row in enumerate(state["order"]):
            if row["kind"] in ("approval", "question"):
                [record] = [each for each in state[f"{row['kind']}s"] if each[f"{row['kind']}Id"] == row["id"]]
                if not _closed(state, record.get("turnId")):
                    items.append({**row, "state": record["state"], "seq": index})
        approval = find(state["approvals"], "approvalId", pick_actionable(items))
        match = match_typed_approval(parts[0]["text"], approval, typed)
        if match is None:
            return None
        assert approval is not None
        approval_id = approval["approvalId"]
        await self._authorize(request, thread_id, "decide")
        message_id = _new_id("m")
        message = {"id": message_id, "role": "user", "parts": parts, "delivery": "sent"}
        note = {"messageId": message_id, "approvalId": approval_id, **match}
        seq, decided = await self._take_decision(
            thread_id,
            approval_id,
            actor,
            {"optionId": match["optionId"]},
            before=[{"type": "message.created", "actor": actor, "data": {"message": message}}],
            following=[
                _delivery(message_id, "decide"),
                {"type": "x-fancy-chat.typed-decision", "actor": actor, "data": note},
            ],
        )
        return {
            "messageId": message_id,
            "seq": seq,
            "delivery": "decided",
            "typedDecision": {"approvalId": approval_id, **match, "state": decided["approval"]["state"]},
        }

    async def answer(self, request: Any, question_id: str, body: Mapping[str, Any]) -> Record:
        """A person's answer: `{values, notes?}`. It must be complete, and the first one stands.
        One that comes after the turn ended is recorded, and resumes nothing.
        """

        async def work() -> Record:
            actor = await self.resolve_actor(request)
            self._require_human(actor)
            thread_id = await self._locate(question_id, "question")
            await self._authorize(request, thread_id, "decide")
            draft: Record = {key: body[key] if isinstance(body.get(key), dict) else {} for key in ("values", "notes")}

            def plan(state: State) -> list[Record]:
                record = find(state["questions"], "questionId", question_id)
                if record is None:
                    raise ChatError("question.unknown", 404)
                if record["state"] != "open":
                    raise ChatError("question.state", 409)
                if error := can_submit_answer(record, draft):
                    raise ChatError(error, 422)
                data = {"questionId": question_id, "answeredBy": actor, **draft}
                return [
                    {"type": "question.answered", "actor": actor, "turnId": record.get("turnId"), "data": data},
                    *self._resume(state, record.get("turnId"), [question_id]),
                ]

            await self._commit(thread_id, plan, resumed_by=question_id)
            record = await self._record(thread_id, "questions", "questionId", question_id)
            return {"question": record, "seq": (await self._state(thread_id))["lastSeq"]}

        return await self._whole(work())

    # -------------------------------------------------------------- cancelling

    async def cancel(self, request: Any, thread_id: str, body: Mapping[str, Any]) -> Record:
        """Stops the thread's turn: `{mode: "stop" | "interrupt"}`. Withdraws what it asked for.
        Whatever the backend makes of it, nothing the turn still says is shown.
        """

        async def work() -> Record:
            actor = await self._enter(request, thread_id, "cancel")
            asked = body.get("mode")
            if asked not in (None, "stop", "interrupt"):
                raise ChatError("cancel.mode", 422)
            mode: CancelMode = "interrupt" if asked == "interrupt" else "stop"
            turn_id, outcome = "", CancelOutcome.NO_TURN

            def plan(state: State) -> list[Record]:
                nonlocal turn_id, outcome
                turn = _active(state)
                if turn is None:
                    outcome = CancelOutcome.NOT_RUNNING if state["turns"] else CancelOutcome.NO_TURN
                    return []
                turn_id = turn["turnId"]
                if turn["state"] == "cancelling":
                    # Told to already, and how it was told first stands.
                    return []
                self._modes[turn_id] = mode
                events = [{**_turn_event(turn_id, "cancel"), "actor": actor}]
                events += [_withdrawn(approval) for approval in _pending(state, turn_id)]
                if turn["state"] in _IDLE:
                    # Nothing of it runs, so there is nothing to wait for.
                    events.append(_turn_event(turn_id, self._stopped(turn_id)))
                return events

            await self._commit(thread_id, plan)
            if turn_id:
                outcome = await self._stop_run(thread_id, turn_id, mode)
            return {"outcome": outcome.value}

        return await self._whole(work())

    def _stopped(self, turn_id: str) -> str:
        return "interrupted" if self._modes.get(turn_id) == "interrupt" else "cancelled"

    async def _stop_run(self, thread_id: str, turn_id: str, mode: CancelMode) -> CancelOutcome:
        """Asks the backend to stop a turn, and settles it when nothing of it can be running: the
        backend confirmed, or its run never began. Otherwise it settles when the run ends.
        """
        outcome = CancelOutcome.UNSUPPORTED
        wait = self.config["cancel"]["confirm_wait_ms"]
        if self.backend_capabilities()["cancel"]:
            assert self._backend is not None
            outcome = CancelOutcome.UNCERTAIN
            try:
                async with asyncio.timeout(wait / 1000 + _CANCEL_GRACE):
                    outcome = CancelOutcome(await self._backend.cancel(thread_id, turn_id, mode, wait))
            except Exception as error:
                self.report(error)
        if outcome is CancelOutcome.OK or await self._never_began(thread_id, turn_id):

            def plan(state: State) -> list[Record]:
                if _turn_state(state, turn_id) != "cancelling":
                    return []
                return [_turn_event(turn_id, self._stopped(turn_id))]

            await self._commit(thread_id, plan)
        return outcome

    async def _never_began(self, thread_id: str, turn_id: str) -> bool:
        """Whether a resumed turn still waited for its job. If so, that job never runs now: this
        takes the one claim there is on it.
        """
        resumed = after = 0
        page_bytes = self.config["poll"]["page_bytes"]
        while events := (await self.store.read(thread_id, after, limit=_REPLAY, max_bytes=page_bytes)).events:
            for event in events:
                after, data = event["seq"], event["data"]
                if (event["type"], data.get("action"), data.get("turnId")) == ("turn.transition", "resume", turn_id):
                    resumed = after
        return await self.store.claim_run(thread_id, turn_id, resumed)

    # ----------------------------------------------------------- running turns

    async def _dispatch(self, job: Record) -> None:
        dispatch = self._hooks["dispatch"]
        if dispatch is None:
            if not self._closing:
                self._spawn(self._do(job))
            elif job["type"] != "suggestions":
                await self._end_turn(_Run(job["threadId"], job["turnId"]), "fail", "server.stopped")
            return
        try:
            await _settle(dispatch(job))
        except Exception as error:
            self.report(error)
            if job["type"] != "suggestions":
                await self._end_turn(_Run(job["threadId"], job["turnId"]), "fail", "dispatch.error")

    async def run_job(self, job: Mapping[str, Any]) -> None:
        """Does a job that `dispatch` was given, in a worker that shares the store.

        A job only names a turn. What to run is read from the thread's log, and a job delivered
        twice runs once.
        """
        task = self._spawn(self._do(job))
        try:
            await asyncio.wait([task])
        except asyncio.CancelledError:
            task.cancel()
            await asyncio.wait([task])
            raise

    async def _do(self, job: Mapping[str, Any]) -> None:
        """One job, as its own task, so that ending the run never ends the worker."""
        if job["type"] == "suggestions":
            await self.generate_suggestions(job["threadId"], job["turnId"])
            return
        run = _Run(job["threadId"], job["turnId"])
        task = asyncio.current_task()
        assert task is not None
        try:
            turn = await (self._begin(run) if job["type"] == "turn" else self._continue(run, job))
            if turn is None:
                return
            self._runs[run.turn_id] = task
            if self._closing:
                # The server began to stop before this run could be found and stopped.
                await self._end_turn(run, "fail", "server.stopped")
                return
            await self._run_turn(run, turn)
        except asyncio.CancelledError:
            await self._end_turn(run, "fail", "server.stopped")
        except Exception as error:
            self.report(error)
            await self._end_turn(run, "fail", "chat.error")
        finally:
            if self._runs.get(run.turn_id) is task:
                del self._runs[run.turn_id]

    async def _begin(self, run: _Run) -> TurnInput | None:
        def plan(state: State) -> list[Record]:
            turn = find(state["turns"], "turnId", run.turn_id)
            if turn is None or turn["state"] != "pending":
                return []
            events = [_turn_event(run.turn_id, "start")]
            message = find(state["messages"], "id", turn["messageId"])
            if message and transition_delivery(message["delivery"], "deliver"):
                events.append(_delivery(message["id"], "deliver", turnId=run.turn_id))
            return events

        if not await self._commit(run.thread_id, plan):
            return None
        state = await self._state(run.thread_id)
        [turn] = [each for each in state["turns"] if each["turnId"] == run.turn_id]
        message = find(state["messages"], "id", turn["messageId"])
        if message is None:
            return TurnInput(run.thread_id, run.turn_id)
        author, parts = clone(message["author"]), clone(message["parts"])
        return TurnInput(run.thread_id, run.turn_id, "message", message["id"], author, parts)

    async def _continue(self, run: _Run, job: Mapping[str, Any]) -> TurnInput | None:
        state = await self._state(run.thread_id)
        if _turn_state(state, run.turn_id) != "running":
            return None
        if not await self.store.claim_run(run.thread_id, run.turn_id, job["seq"]):
            return None
        approvals, questions = clone(_answered(state, run.turn_id))
        by = job.get("recordId")
        return TurnInput(
            run.thread_id,
            run.turn_id,
            "resume",
            approval=find(approvals, "approvalId", by),
            question=find(questions, "questionId", by),
            approvals=approvals,
            questions=questions,
        )

    async def _run_turn(self, run: _Run, turn: TurnInput) -> None:
        if self._backend is None:
            await self._end_turn(run, "fail", "chat.backend")
            return
        state = await self._state(run.thread_id)
        if _turn_state(state, run.turn_id) != "running":
            # Stopped before it got here.
            await self._end_turn(run, "finish")
            return
        # Decided before this run started, so a run that parks again is not resumed by it.
        before = _answered_ids(state, run.turn_id)
        clock = asyncio.timeout(self.config["turn"]["timeout_ms"] / 1000)
        try:
            async with clock:
                stream = self._backend.start(turn)
                try:
                    async for raw in stream:
                        if not await self._take(run, raw):
                            break
                finally:
                    close = getattr(stream, "aclose", None)
                    if close is not None:
                        await close()
            if run.parked is not None:
                await self._park(run, run.parked, before)
                return
        except Exception as error:
            # What it says may hold anything a provider said, so only the host is told.
            self.report(error)
            await self._end_turn(run, "fail", "backend.timeout" if clock.expired() else "backend.error")
            return
        await self._end_turn(run, "finish")

    async def _end_turn(self, run: _Run, action: str, reason: str | None = None) -> None:
        def plan(state: State) -> list[Record]:
            was = _turn_state(state, run.turn_id)
            if was in (None, "settled", "awaiting-human"):
                return []
            # There is no run left to resume, so what it asked for is never shown.
            events = [_refused(run.turn_id, f"{e['type'].partition('.')[0]}.unparked", e["type"]) for e in run.held]
            if was == "cancelling":
                return [*events, _turn_event(run.turn_id, self._stopped(run.turn_id))]
            return [*events, _turn_event(run.turn_id, action, reason)]

        await self._commit(run.thread_id, plan)

    async def _take(self, run: _Run, raw: object) -> bool:
        """Checks and appends one event of a backend's. False once the turn is over or stopping."""
        more, hold = True, None
        kind = raw.get("type") if isinstance(raw, Mapping) else None

        def plan(state: State) -> list[Record]:
            nonlocal more, hold
            hold = None
            more = _turn_state(state, run.turn_id) == "running"
            if not more:
                return []
            event = self._from_backend(state, run, raw)
            if isinstance(event, str):
                return [_refused(run.turn_id, event, kind)]
            if event["type"] in ("approval.requested", "question.asked"):
                self._stamp(run.thread_id, event)
                hold = event
                return []
            if event["type"] == "turn.transition":
                # The only one a backend may send is `park`.
                run.parked = event
                return []
            more = event["type"] != "turn.settled"
            return [event]

        try:
            await self._commit(run.thread_id, plan)
        except ChatError as error:
            code = error.error
            await self._commit(run.thread_id, lambda state: [_refused(run.turn_id, code, kind)])
        if hold is not None:
            run.held.append(clone(hold))
        return more

    def _from_backend(self, state: State, run: _Run, raw: object) -> Record | str:
        """The event to append, or why a backend may not send it."""
        if not isinstance(raw, Mapping):
            return "backend.shape"
        kind = raw.get("type")
        if not is_event_type(kind) or str(kind).startswith(_NOT_A_BACKENDS):
            return "backend.type"
        actor = raw.get("actor", {"kind": "agent", "id": self.config["agent"]["id"]})
        if not isinstance(actor, Mapping) or actor.get("kind") != "agent" or not isinstance(actor.get("id"), str):
            return "backend.actor"
        data = raw.get("data", {})
        if not isinstance(data, Mapping):
            return "event.data"
        if run.parked is not None:
            return "turn.parked"
        data = dict(data)
        if error := self._check_backend_data(state, run, str(kind), data, raw):
            return error
        event_actor = {"kind": "agent", "id": actor["id"]}
        label = actor.get("label")
        if isinstance(label, str) and label != "":
            event_actor["label"] = label
        event = {"type": kind, "actor": event_actor, "turnId": run.turn_id, "data": data}
        return {**event, **{key: raw[key] for key in ("runId", "parentRunId", "rootRunId") if key in raw}}

    def _check_backend_data(
        self, state: State, run: _Run, kind: str, data: Record, raw: Mapping[str, Any]
    ) -> str | None:
        limits = self.config["limits"]
        if kind == "message.created":
            message = data.get("message")
            if not isinstance(message, dict):
                return "message.shape"
            author = message.get("author")
            if author is not None and (not isinstance(author, dict) or author.get("kind") != "agent"):
                return "message.author"
            # Only a person's message is a user's, waits in the queue, or replaces another.
            if message.get("role") == "user" or any(message.get(key) is not None for key in ("delivery", "supersedes")):
                return "message.author"
            return validate_parts(message.get("parts", []), "agent", self._part_limits)
        if kind.startswith(("message.", "part.")):
            message = find(state["messages"], "id", data.get("messageId"))
            if message is not None and message["author"].get("kind") != "agent":
                return "message.author"
            return self._check_part_event(message, kind, data)
        if kind == "thinking.delta" and isinstance(data.get("text"), str):
            run_id = raw.get("runId") or "_"
            thought = sum(len(block["text"]) for block in state["thinking"] if block["runId"] == run_id)
            return "part.size" if thought + len(data["text"]) > limits["streamed_chars"] else None
        if kind in ("turn.transition", "turn.settled"):
            allowed = ("park",) if kind == "turn.transition" else ("finish", "fail", "refuse")
            data["turnId"] = run.turn_id
            return None if data.get("action") in allowed else "turn.illegal"
        if kind in ("approval.requested", "question.asked"):
            return "turn.requests" if len(run.held) >= limits["requests_per_turn"] else None
        if kind == "plan.updated":
            if not isinstance(data.get("steps"), list):
                return "plan.steps"
            plan = find(state["plans"], "runId", raw.get("runId") or "_")
            return check_plan_update(plan["steps"] if plan else [], data["steps"], state["approvals"])
        if kind == "tool.result" and "output" in data:
            # A tool that returns megabytes must not flood every client.
            output, most = data["output"], limits["tool_output_chars"]
            if not isinstance(output, str):
                del data["output"]
            elif len(output) > most:
                data.update(output=output[:most], truncated=True)
        return None

    def _check_part_event(self, message: Record | None, kind: str, data: Record) -> str | None:
        limits = self.config["limits"]
        if kind == "message.updated":
            return validate_parts(data.get("parts"), "agent", self._part_limits)
        if kind == "part.started":
            if message is not None and len(message["parts"]) >= limits["parts_per_message"]:
                return "message.parts.count"
            return validate_part(data.get("part"), "agent", self._part_limits)
        if kind == "part.delta":
            if "part" in data:
                return validate_part(data["part"], "agent", self._part_limits)
            part = find(message["parts"], "id", data.get("partId")) if message else None
            if part is not None and isinstance(data.get("text"), str):
                grown = len(part.get("text") or "") + len(data["text"])
                return "part.size" if grown > limits["streamed_chars"] else None
        return None

    async def _park(self, run: _Run, park: Record, before: list[str]) -> None:
        """Parks the turn and shows what it waits for, in one append. The run is over by now, so
        whatever a person decides, there is a paused run to resume.
        """
        ready, refused = [], []
        for event in run.held:
            try:
                ready.append(await self._prepare(run.thread_id, event, "agent"))
            except ChatError as error:
                refused.append(_refused(run.turn_id, error.error, event["type"]))
        if ready and self._hooks["on_parking"] is not None:
            ids = [record_id(event) for event in ready]
            await _settle(self._hooks["on_parking"](run.thread_id, run.turn_id, ids))

        def plan(state: State) -> list[Record]:
            if _turn_state(state, run.turn_id) != "running":
                return []
            if refused and not ready and not self._waiting(state, run.turn_id):
                # Everything it asked was refused: nobody could ever answer it.
                return [*refused, _turn_event(run.turn_id, "fail", "hitl.refused")]
            return [*refused, *ready, park]

        while True:
            try:
                parked = await self._commit(run.thread_id, plan)
                break
            except DuplicateRecordError as duplicate:
                # The last one with that id: of two in this run, the first stands.
                event = next(event for event in reversed(ready) if record_id(event) == duplicate.record_id)
                ready.remove(event)
                refused.append(_refused(run.turn_id, f"{event['type'].partition('.')[0]}.duplicate", event["type"]))
        run.held.clear()
        if not parked:
            await self._end_turn(run, "finish")
            return
        # A decision made while it still ran, on an approval the host appended itself.
        decided = _answered_ids(await self._state(run.thread_id), run.turn_id)
        news = [decided_id for decided_id in decided if decided_id not in before]
        if news:
            await self._commit(run.thread_id, lambda state: self._resume(state, run.turn_id), resumed_by=news[-1])

    async def _prepare(self, thread_id: str, event: Mapping[str, Any], origin: Origin) -> Record:
        """Checks an approval or question, and completes it. Anything else is left as it is."""
        kind = event.get("type")
        if kind not in ("approval.requested", "question.asked"):
            return dict(event)
        name = str(kind).partition(".")[0]
        turn_id = event.get("turnId")
        if turn_id is None:
            turn_id = (_active(await self._state(thread_id)) or {}).get("turnId")
        data = event.get("data")
        record = data.get(name) if isinstance(data, Mapping) else None
        if not isinstance(record, Mapping) or not _good_id(record.get(f"{name}Id")):
            raise ChatError(f"{name}.record", 422)
        if name == "approval":
            checked = await self._approval(record, origin)
            checked["runId"] = event.get("runId") or record.get("runId")
        else:
            checked = _question(record)
        checked["turnId"] = turn_id
        return {**event, "turnId": turn_id, "data": {name: checked}}

    async def _approval(self, given: Mapping[str, Any], origin: Origin) -> Record:
        record = {key: value for key, value in given.items() if key not in _OUTCOME_FIELDS}
        options = record.get("options")
        if not isinstance(record.get("title"), str) or not isinstance(options, list) or not options:
            raise ChatError("approval.record", 422)
        seen: list[str] = []
        for option in options:
            if (
                not isinstance(option, dict)
                or not isinstance(option.get("id"), str)
                # Two options with one id: a press on "Reject" could be read as "Approve".
                or option["id"] in seen
                or not isinstance(option.get("label"), str)
                or option_tone(option.get("kind"))[1] is None
            ):
                raise ChatError("approval.record", 422)
            seen.append(option["id"])
        if record.get("expiresAt") is not None and parse_ms(record["expiresAt"]) is None:
            raise ChatError("approval.record", 422)
        write = self._writes.get(str(record.get("stagedWrite")))
        preview = record.get("preview", [])
        if write is not None:
            proposal = record.get("proposal")
            preview = await _settle(write.preview(clone(proposal) if isinstance(proposal, dict) else {}))
            origin = "server"
        if error := validate_parts(preview, origin, self._part_limits):
            raise ChatError(error, 422)
        summary = record.get("summary")
        return {
            **record,
            "summary": summary if isinstance(summary, str) else "",
            "preview": preview,
            "state": "pending",
        }

    # ------------------------------------------------------------ quick replies

    def _suggester(self) -> SuggestsReplies | None:
        backend = self._backend
        return backend if self.config["suggestions"]["enabled"] and isinstance(backend, SuggestsReplies) else None

    async def _offer_suggestions(self, thread_id: str, turn_id: str) -> None:
        if self._suggester() is None:
            return
        if _suggestion_texts(await self._state(thread_id), turn_id) is not None:
            await self._dispatch({"type": "suggestions", "threadId": thread_id, "turnId": turn_id})

    async def generate_suggestions(self, thread_id: str, turn_id: str) -> None:
        """Quick replies for a turn that finished, when the host turned them on for the agent's
        mode. The generator sees two texts and nothing else. It never raises, and never touches
        the turn.
        """
        rules, backend = self.config["suggestions"], self._suggester()
        if backend is None:
            return
        try:
            async with asyncio.timeout(rules["timeout_ms"] / 1000):
                mode = await _settle(backend.reply_mode(thread_id))
                texts = _suggestion_texts(await self._state(thread_id), turn_id)
                if mode not in rules["modes"] or texts is None:
                    return
                user, reply = (text[: rules["max_input_chars"]] for text in texts)
                ask = SuggestionRequest(thread_id, turn_id, mode, user, reply, rules["max_count"], rules["max_chars"])
                raw = await _settle(backend.suggest_replies(ask))
            # No quick reply may read as a decision, whether typed approval is on or not.
            lists = [ENGLISH_TYPED_APPROVAL_PHRASES, *self.config["typed_approval"]["phrases"].values()]
            refuse = [phrase for spoken in lists for phrases in spoken.values() for phrase in phrases]
            items = sanitize_suggestions(raw, max_count=rules["max_count"], max_chars=rules["max_chars"], refuse=refuse)
            data = {"turnId": turn_id, "items": items}
            event = {"type": "suggestions.updated", "turnId": turn_id, "data": data}
            # Making them took time: a turn that started meanwhile makes them stale.
            await self._commit(
                thread_id, lambda state: [event] if items and _suggestion_texts(state, turn_id) is not None else []
            )
        except Exception as error:
            self.report(error)

    # --------------------------------------------------------------------- undo

    async def open_undo(self, thread_id: str, kind: str, label: str, window_ms: int | None = None) -> str:
        """Opens the time a person has to take back something you just did. Returns the action's id."""
        self._check_thread_id(thread_id)
        if kind not in self._undoables:
            raise ChatError("undo.kind", 422)
        rules = self.config["undo"]
        window = max(1, min(rules["default_ms"] if window_ms is None else window_ms, rules["max_ms"]))
        action = UndoAction(_new_id("ud"), thread_id, kind, self.now() + window, "open")

        async def work() -> str:
            await self.store.open_undo(action)
            data = {"actionId": action.action_id, "label": label, "deadline": iso(action.deadline_ms)}
            try:
                await self._commit(thread_id, lambda state: [{"type": "undo.opened", "data": data}], drive=False)
            except BaseException:
                await self.store.claim_undo(action.action_id, "open", "failed")
                raise
            return action.action_id

        return await self._whole(work())

    async def revert_undo(self, request: Any, action_id: str) -> Record:
        """A person takes the action back, inside its window."""

        async def work() -> Record:
            actor = await self.resolve_actor(request)
            self._require_human(actor)
            action = await self.store.undo_action(action_id) if _good_id(action_id) else None
            if action is None:
                raise ChatError("undo.unknown", 404)
            await self._authorize(request, action.thread_id, "write")
            if action.state != "open":
                raise ChatError("undo.state", 409)
            if self.now() >= action.deadline_ms:
                raise ChatError("undo.expired", 409)
            undoable = self._undoables.get(action.kind)
            if undoable is None:
                raise ChatError("undo.kind", 409)
            if not await self.store.claim_undo(action_id, "open", "reverting"):
                raise ChatError("undo.state", 409)
            try:
                await _settle(undoable.revert(action_id, action.thread_id))
            except Exception as error:
                self.report(error)
                await self.store.claim_undo(action_id, "reverting", "open")
                raise ChatError("undo.revert", 500) from None
            data = {"actionId": action_id, "revertedBy": actor}
            [event] = await self._commit(
                action.thread_id, lambda state: [{"type": "undo.reverted", "actor": actor, "data": data}], drive=False
            )
            await self.store.claim_undo(action_id, "reverting", "reverted")
            record = await self._record(action.thread_id, "undos", "actionId", action_id)
            return {"undo": record, "seq": event["seq"]}

        return await self._whole(work())

    async def commit_expired_undos(self) -> int:
        """Commits every action whose window has closed, each exactly once. Returns how many."""
        count = 0
        for action in await self.store.expired_undos(self.now(), self.config["undo"]["batch"]):
            undoable = self._undoables.get(action.kind)
            if undoable is None or not await self.store.claim_undo(action.action_id, "open", "committing"):
                continue
            try:
                await _settle(undoable.commit(action.action_id, action.thread_id))
            except Exception as error:
                self.report(error)
                await self.store.claim_undo(action.action_id, "committing", "open")
                continue
            event = {"type": "undo.committed", "data": {"actionId": action.action_id}}
            await self._commit(action.thread_id, lambda state, event=event: [event], drive=False)  # type: ignore[misc]
            await self.store.claim_undo(action.action_id, "committing", "committed")
            count += 1
        return count

    # -------------------------------------------------------------- housekeeping

    async def reap(self) -> int:
        """Ends turns nobody will finish: silent for `reaper.timeout_ms`, or left waiting on
        approvals that expired. Returns how many. Parked turns still waiting for a person are
        left alone unless `reaper.include_parked`.
        """
        count, after = 0, ""
        while page := await self.store.open_threads(after, 100):
            after = page[-1].thread_id
            for thread_id, seq, last_ms in page:
                try:
                    count += await self._reap(thread_id, seq, last_ms)
                except Exception as error:
                    self.report(error)
        return count

    async def _reap(self, thread_id: str, seq: int, last_ms: int) -> int:
        rules = self.config["reaper"]
        reaped: list[str] = []

        def plan(state: State) -> list[Record]:
            reaped.clear()
            silent = state["lastSeq"] == seq and self.now() - last_ms >= rules["timeout_ms"]
            events = self._expire(state)
            ended = [event["turnId"] for event in events if event["type"] == "turn.settled"]
            gone = [event["data"].get("approvalId") for event in events]
            for turn in state["turns"]:
                turn_id = turn["turnId"]
                if turn["state"] == "settled" or turn_id in ended or not silent:
                    continue
                if turn["state"] == "awaiting-human" and not rules["include_parked"]:
                    # Decided, and then the change was never made or the turn never resumed: the
                    # process died in between.
                    unmade = any(_applying(a) for a in state["approvals"] if a.get("turnId") == turn_id)
                    if not unmade and (self._waiting(state, turn_id) or not _answered_ids(state, turn_id)):
                        continue
                events += [_withdrawn(a) for a in _pending(state, turn_id) if a["approvalId"] not in gone]
                events.append(_turn_event(turn_id, "reap"))
                ended.append(turn_id)
            reaped.extend(ended)
            return events

        await self._whole(self._commit(thread_id, plan))
        for turn_id in reaped:
            if task := self._runs.get(turn_id):
                task.cancel()
        return len(reaped)

    async def maintain(self, every_ms: int = 1000) -> None:
        """Commits closed undo windows and reaps, for ever. Run it as a task in one process or in
        all of them; the store lets each thing happen once.
        """
        while True:
            for chore in (self.commit_expired_undos, self.reap):
                try:
                    await chore()
                except Exception as error:
                    self.report(error)
            await asyncio.sleep(every_ms / 1000)


def _check_turns(state: State, events: list[Event]) -> list[str]:
    """Refuses events the turn machine does not allow, and returns the turns they settle."""
    states = {turn["turnId"]: turn["state"] for turn in state["turns"]}
    settled = []
    for event in events:
        if event["type"] not in ("turn.started", "turn.transition", "turn.settled"):
            continue
        turn_id = event["data"].get("turnId")
        if not isinstance(turn_id, str) or (turn_id in states) == (event["type"] == "turn.started"):
            raise ChatError("turn.illegal", 409)
        if event["type"] == "turn.started":
            states[turn_id] = "pending"
            continue
        move = turn_move(event, states[turn_id])
        if move is None:
            raise ChatError("turn.illegal", 409)
        states[turn_id] = move[0]
        if move[0] == "settled":
            settled.append(turn_id)
    return settled


def _question(given: Mapping[str, Any]) -> Record:
    fields = given.get("fields")
    good = isinstance(given.get("prompt"), str) and isinstance(fields, list)
    seen: list[str] = []
    for item in fields if isinstance(fields, list) else []:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("id"), str)
            or item["id"] in seen
            or item.get("type") not in ("single", "multi", "text")
            or not isinstance(item.get("required"), bool)
        ):
            good = False
            break
        seen.append(item["id"])
        options = item.get("options", []) if item["type"] != "text" else []
        if not isinstance(options, list) or not all(
            isinstance(option, dict) and isinstance(option.get("id"), str) for option in options
        ):
            good = False
    if not good:
        raise ChatError("question.record", 422)
    record = {key: value for key, value in given.items() if key not in ("answeredBy", "values", "notes")}
    return {**record, "allowNote": given.get("allowNote") is True, "state": "open"}


def _suggestion_texts(state: State, turn_id: str) -> tuple[str, str] | None:
    """The message that started the newest turn and the agent's last reply in it, once it has
    finished. None when the turn gets no quick replies.
    """
    last = state["turns"][-1] if state["turns"] else None
    if last is None or last["turnId"] != turn_id or last["outcome"] != "completed":
        return None
    user = reply = ""
    for message in state["messages"]:
        kind = message["author"].get("kind")
        if message["retracted"] or message["superseded"]:
            continue
        if message["id"] == last["messageId"] and kind == "human":
            user = _plain_text(message["parts"])
        elif message["turnId"] == turn_id and kind == "agent":
            reply = _plain_text(message["parts"])
    return (user, reply) if user.strip() and reply.strip() else None
