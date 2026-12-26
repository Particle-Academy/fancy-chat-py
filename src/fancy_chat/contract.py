"""The rules of the chat-v1 contract that need no server: envelopes, machines, human decisions,
plan steps, undo windows and typed approval.

Checks return None when the value is good and the error code when it is not. Codes and the
order of the checks are the PHP and Node packages'.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from importlib.resources import files
from typing import Any, Literal, NamedTuple, TypeAlias

from .wire import SPACE, is_int, is_timestamp, parse_ms

Event: TypeAlias = dict[str, Any]
Record: TypeAlias = dict[str, Any]
State: TypeAlias = dict[str, Any]
Part: TypeAlias = dict[str, Any]
Origin: TypeAlias = Literal["agent", "server"]

CORE_EVENT_TYPES = (
    "thread.snapshot",
    "thread.reset",
    "run.started",
    "run.finished",
    "run.failed",
    "run.cancelled",
    "turn.started",
    "turn.transition",
    "turn.settled",
    "message.created",
    "message.updated",
    "message.retracted",
    "delivery.changed",
    "part.started",
    "part.delta",
    "part.completed",
    "thinking.started",
    "thinking.delta",
    "thinking.completed",
    "tool.called",
    "tool.progress",
    "tool.result",
    "plan.updated",
    "approval.requested",
    "approval.decided",
    "approval.applied",
    "approval.withdrawn",
    "question.asked",
    "question.answered",
    "undo.opened",
    "undo.committed",
    "undo.reverted",
    "agent.status",
    "usage",
    "provider.fallback",
    "control.handoff",
    "suggestions.updated",
)

EXTENSION = re.compile(r"x-[a-z0-9][a-z0-9-]*\.[a-z0-9][a-z0-9._-]*")
_CORE = frozenset(CORE_EVENT_TYPES)
_ACTOR_KINDS = ("agent", "human", "system")


def is_event_type(value: object) -> bool:
    return isinstance(value, str) and (value in _CORE or EXTENSION.fullmatch(value) is not None)


def validate_event(event: object) -> str | None:
    """Checks an envelope. Unknown fields are ignored; an unknown major is refused."""
    if not isinstance(event, dict):
        return "event.shape"
    if not is_int(event.get("v")) or event["v"] != 1:
        return "contract.version"
    if not is_int(event.get("seq")) or event["seq"] < 1:
        return "event.seq"
    if not isinstance(event.get("threadId"), str) or event["threadId"] == "":
        return "event.threadId"
    if not is_event_type(event.get("type")):
        return "event.type"
    if not is_timestamp(event.get("at")):
        return "event.at"
    actor = event.get("actor")
    if not isinstance(actor, dict) or actor.get("kind") not in _ACTOR_KINDS or not isinstance(actor.get("id"), str):
        return "event.actor"
    if not isinstance(event.get("data"), dict):
        return "event.data"
    for key in ("runId", "turnId", "parentRunId", "rootRunId"):
        if event.get(key) is not None and not isinstance(event[key], str):
            return f"event.{key}"
    return None


# ---------------------------------------------------------------- the machines

#: The transition tables, the same file the PHP and Node packages carry.
MACHINES: dict[str, Any] = json.loads(files(__package__).joinpath("machines.json").read_text(encoding="utf-8"))


class TurnMove(NamedTuple):
    to: str
    outcome: str | None
    reason: str | None


def _row(machine: str, state: object, action: object) -> dict[str, str] | None:
    for row in MACHINES[machine]["transitions"]:
        if row["from"] == state and row["action"] == action:
            return row  # type: ignore[no-any-return]
    return None


def transition_turn(state: object, action: object) -> TurnMove | None:
    """Where the action takes the turn, or None when the machine does not allow it."""
    row = _row("turn", state, action)
    return TurnMove(row["to"], row.get("outcome"), row.get("reason")) if row else None


def is_settling_turn_action(action: object) -> bool:
    """Whether the action moves a turn to `settled`. Only `turn.settled` may carry one."""
    return any(row["action"] == action and row["to"] == "settled" for row in MACHINES["turn"]["transitions"])


def transition_delivery(state: object, action: object) -> str | None:
    row = _row("delivery", state, action)
    return row["to"] if row else None


def transition_approval(state: object, action: object) -> str | None:
    row = _row("approval", state, action)
    return row["to"] if row else None


def option_tone(kind: object) -> tuple[str | None, str | None]:
    """A button's (tone, decision), from the option's KIND and never its label."""
    hit = MACHINES["optionKinds"].get(kind) if isinstance(kind, str) else None
    return (hit["tone"], hit["decision"]) if hit else (None, None)


# ------------------------------------------------------------ human decisions


def can_decide(actor: object) -> bool:
    """Only a human with an id may decide an approval or answer a question."""
    return (
        isinstance(actor, dict)
        and actor.get("kind") == "human"
        and isinstance(actor.get("id"), str)
        and actor["id"] != ""
    )


def is_reserved_tool_name(name: str) -> bool:
    """A tool name in the human's confirmation channel. Never offer one to an agent."""
    lower = name.lower()
    reserved = MACHINES["reservedTools"]
    return lower in reserved["exact"] or any(needle in lower for needle in reserved["contains"])


def _filled(kind: str, value: object) -> bool:
    if kind == "multi":
        return isinstance(value, list) and len(value) > 0
    return isinstance(value, str) and value.strip(SPACE) != ""


def can_submit_answer(question: Mapping[str, Any], draft: Mapping[str, Any]) -> str | None:
    """Whether an answer is complete: offered options only, and every required field has a
    value or, where the question allows notes, a note.
    """
    fields = {field["id"]: field for field in question["fields"]}
    values = draft.get("values")
    values = values if isinstance(values, dict) else {}
    notes = draft.get("notes")
    notes = notes if isinstance(notes, dict) else {}
    for key, value in values.items():
        field = fields.get(key)
        if field is None:
            return "question.field"
        if value is None:
            continue
        chosen = value if field["type"] == "multi" else [value]
        if not isinstance(chosen, list) or not all(isinstance(item, str) for item in chosen):
            return "question.value"
        if field["type"] != "text":
            offered = [option["id"] for option in field.get("options") or []]
            if any(item not in offered for item in chosen):
                return "question.option"
    for field in question["fields"]:
        if not field["required"] or _filled(field["type"], values.get(field["id"])):
            continue
        if question.get("allowNote") is True and _filled("text", notes.get(field["id"])):
            continue
        return "question.required"
    return None


_ACTIONABLE = {"approval": "pending", "question": "open"}
_IN_FLIGHT = {"approval": "deciding", "question": "answering"}


def pick_actionable(items: Iterable[Mapping[str, Any]], kinds: Sequence[str] | None = None) -> str | None:
    """The one approval or question a person may act on: the oldest, and none while a decision
    is in flight. Each item is `{id, kind, state, seq}`.
    """
    scoped = [item for item in items if kinds is None or item["kind"] in kinds]
    if any(_IN_FLIGHT.get(item["kind"]) == item["state"] for item in scoped):
        return None
    ready = [item for item in scoped if _ACTIONABLE.get(item["kind"]) == item["state"]]
    return min(ready, key=lambda item: item["seq"])["id"] if ready else None


# ----------------------------------------------------------------- plan steps

PLAN_STEP_STATUSES = ("pending", "running", "held", "done", "failed", "skipped")
_RELEASED_BY = ("approved", "edited", "applied")
_REFUSED_BY = ("rejected", "withdrawn", "expired", "apply-failed")


def check_plan_update(prev: Sequence[Any], steps: Sequence[Any], approvals: Iterable[Mapping[str, Any]]) -> str | None:
    """A held step leaves `held` only through the approval it was held on: released once that is
    approved, and only skipped or failed once it was refused. Dropping the step, or swapping its
    approval, releases nothing.
    """
    for step in steps:
        if (
            not isinstance(step, dict)
            or step.get("status") not in PLAN_STEP_STATUSES
            or step.get("owner") not in ("agent", "human")
        ):
            return "plan.step"
    states = {approval["approvalId"]: approval["state"] for approval in approvals}
    for before in prev:
        if before["status"] != "held":
            continue
        after = next((step for step in steps if step.get("id") == before.get("id")), None)
        if after is None:
            return "plan.held"
        if after["status"] == "held":
            continue
        state = states.get(before.get("approvalId"))
        if state in _RELEASED_BY or (state in _REFUSED_BY and after["status"] in ("skipped", "failed")):
            continue
        return "plan.held"
    return None


# --------------------------------------------------------------- undo windows


def undo_window(entry: Mapping[str, Any], now_ms: int) -> tuple[int, bool]:
    """(milliseconds left, may still revert). Shut at the deadline, and shut when the deadline
    cannot be read.
    """
    deadline = parse_ms(entry.get("deadline")) if entry.get("state") == "open" else None
    remaining = max(0, deadline - now_ms) if deadline is not None else 0
    return remaining, remaining > 0


# ------------------------------------------------------------- typed approval

#: Phrases a host may opt into. Never applied unless the host's config carries them.
ENGLISH_TYPED_APPROVAL_PHRASES = {"approve": ["approve", "yes, approve"], "reject": ["reject", "no, reject"]}


def normalize_phrase(text: str) -> str:
    """NFKC, lower case, trimmed, trailing `.`, `!` and `?` dropped, inner white space collapsed."""
    folded = unicodedata.normalize("NFKC", text).lower().strip(SPACE)
    folded = folded.rstrip(".!?\u3002\uff01\uff1f").strip(SPACE)
    return re.sub(r"[ \t\n\r\f\v]+", " ", folded)


def match_typed_approval(
    text: str, approval: Mapping[str, Any] | None, config: Mapping[str, Any]
) -> dict[str, str] | None:
    """The decision an exact phrase makes on a pending approval, or None. It only ever picks a
    one-time option: typing "approve" never grants "always".
    """
    if config.get("enabled") is not True or approval is None or approval.get("state") != "pending":
        return None
    lists = (config.get("phrases") or {}).get(config.get("locale")) or {}
    typed = normalize_phrase(text)
    if typed == "":
        return None
    for decision, kind in (("approve", "allow-once"), ("reject", "reject-once")):
        if any(normalize_phrase(phrase) == typed for phrase in lists.get(decision) or []):
            for option in approval.get("options") or []:
                if option["kind"] == kind:
                    return {"optionId": option["id"], "decision": decision}
            return None
    return None
