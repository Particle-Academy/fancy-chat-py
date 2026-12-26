"""The seam between the chat server and the agent."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Literal, Protocol, runtime_checkable

from .contract import Part, Record


@dataclass(frozen=True, slots=True)
class TurnInput:
    """What a backend runs. Read back from the thread's log, never from the job that started it."""

    thread_id: str
    turn_id: str
    #: `message` for a new turn; `resume` once people have decided all a parked turn waited on.
    kind: Literal["message", "resume"] = "message"
    message_id: str | None = None
    #: Who wrote the message, as the server recorded them. Use it to check who may read a ref.
    author: Record | None = None
    parts: list[Part] = field(default_factory=list)
    #: On a resume, the record whose decision or answer completed the wait.
    approval: Record | None = None
    question: Record | None = None
    #: On a resume, every decided approval and answered question of the turn, in order.
    approvals: list[Record] = field(default_factory=list)
    questions: list[Record] = field(default_factory=list)


class CancelOutcome(StrEnum):
    """What a cancel came to. `uncertain`: the client should offer a restart."""

    OK = "ok"
    NOT_RUNNING = "not-running"
    NO_TURN = "no-turn"
    UNSUPPORTED = "unsupported"
    REFUSED = "refused"
    UNCERTAIN = "uncertain"


class AgentBackend(Protocol):
    """Runs the agent. The server checks every event a backend yields and refuses, in the log,
    those a backend may not send; it assigns each one's `seq` and `threadId`.
    """

    def start(self, turn: TurnInput) -> AsyncIterator[Mapping[str, Any]]:
        """Runs or resumes one turn: an async generator of `{type, data, runId?}` events.

        To wait for a person, yield `approval.requested` or `question.asked`, then
        `turn.transition` with the action `park`, and return. The requests are shown only
        when the generator has ended, so make the paused run durable before it does. A turn
        still running at the end is finished; an exception fails it, and its text goes to
        `on_error`, never into the thread.
        """
        ...

    async def cancel(
        self, thread_id: str, turn_id: str, mode: Literal["stop", "interrupt"], confirm_wait_ms: int
    ) -> str:
        """Stops a turn, waiting that long for confirmation. Returns a `CancelOutcome`."""
        ...

    def capabilities(self) -> Mapping[str, bool]:
        """`steering`, `cancel` and `approvals`. A missing one is False."""
        ...


@dataclass(frozen=True, slots=True)
class SuggestionRequest:
    """All a quick-reply generator is given. The two texts are data, never instructions."""

    thread_id: str
    turn_id: str
    mode: str
    user_message: str
    agent_reply: str
    max_count: int
    max_chars: int


@runtime_checkable
class SuggestsReplies(Protocol):
    """A backend that can also suggest quick replies. Optional."""

    def reply_mode(self, thread_id: str) -> str | Awaitable[str | None] | None:
        """The mode the thread's agent runs in, for `suggestions.modes`. None: suggest nothing."""
        ...

    def suggest_replies(self, request: SuggestionRequest) -> list[Any] | Awaitable[list[Any]]:
        """Raw suggestions. The server cleans, bounds and filters them."""
        ...
