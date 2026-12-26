"""Good inputs, and every way of breaking one of them in one place.

`scripts/record_reference.py` puts them all to the PHP package. `tests/test_reference.py` puts
them to this one and compares.
"""

from __future__ import annotations

import copy
import itertools
from collections.abc import Iterator
from typing import Any

WRONG: list[Any] = [None, "", "x", 5, -1, 1.5, True, ["x"], {"a": 1}]
_GONE = object()


def paths(value: Any, at: tuple[Any, ...] = ()) -> Iterator[tuple[Any, ...]]:
    inside = value.items() if isinstance(value, dict) else enumerate(value) if isinstance(value, list) else ()
    for key, item in inside:
        yield (*at, key)
        yield from paths(item, (*at, key))


def changed(value: Any, path: tuple[Any, ...], to: Any) -> Any:
    out = copy.deepcopy(value)
    at = out
    for key in path[:-1]:
        at = at[key]
    if to is _GONE:
        del at[path[-1]]
    else:
        at[path[-1]] = copy.deepcopy(to)
    return out


def variants(value: Any) -> Iterator[Any]:
    """The value itself, then each part of it taken out or replaced with something wrong."""
    yield value
    for path in paths(value):
        for wrong in (_GONE, *WRONG):
            yield changed(value, path, wrong)


HUMAN = {"kind": "human", "id": "u_1"}
AGENT = {"kind": "agent", "id": "agent"}
AT = "2026-01-02T03:04:05.678Z"
TEXT = {"id": "p", "kind": "text", "format": "plain", "text": "Hi", "interim": True}

EVENT = {
    "v": 1,
    "seq": 1,
    "threadId": "t_1",
    "at": AT,
    "type": "usage",
    "actor": AGENT,
    "data": {},
    "runId": "r",
    "turnId": "u",
    "parentRunId": "r0",
    "rootRunId": "r0",
}

PARTS: list[dict[str, Any]] = [
    TEXT,
    {"id": "p", "kind": "code", "language": "py", "code": "x = 1", "filename": "a.py"},
    {
        "id": "p",
        "kind": "table",
        "columns": [{"key": "a", "label": "A", "type": "number"}, {"key": "b", "label": "B"}],
        "rows": [{"a": 1, "b": "two\tthree"}, {"a": None}],
        "caption": "Sums",
    },
    {"id": "p", "kind": "chart", "title": "T", "spec": {"type": "bar", "series": [{"name": "s", "data": [1, 2]}]}},
    {"id": "p", "kind": "chart", "title": "T", "echarts": {"series": ["x"]}},
    {"id": "p", "kind": "file", "name": "a.txt", "mimeType": "text/plain", "ref": "r_1", "size": 3},
    {"id": "p", "kind": "image", "ref": "r_1", "alt": "A cat", "width": 10, "height": 20.5},
    {"id": "p", "kind": "tool-call", "toolCallId": "tc", "name": "search", "args": {"q": "x"}},
    {"id": "p", "kind": "tool-result", "toolCallId": "tc", "outcome": "ok", "content": "found", "durationMs": 7},
    {
        "id": "p",
        "kind": "card",
        "cardType": "deal",
        "title": "Deal",
        "body": [TEXT],
        "fields": [{"label": "Sum", "value": "5"}],
        "actions": [
            {"id": "a", "label": "Open", "kind": "link", "href": "https://example.com"},
            {"id": "b", "label": "Yes", "kind": "post-back"},
        ],
    },
    {"id": "p", "kind": "question", "questionId": "q_1"},
    {"id": "p", "kind": "approval", "approvalId": "ap_1"},
    {"id": "p", "kind": "x-app.thing", "any": 1},
]

QUESTION = {
    "allowNote": True,
    "fields": [
        {"id": "when", "type": "single", "required": True, "options": [{"id": "now"}, {"id": "later"}]},
        {"id": "who", "type": "multi", "required": True, "options": [{"id": "ann"}, {"id": "bob"}]},
        {"id": "why", "type": "text", "required": True},
        {"id": "extra", "type": "text", "required": False},
        {"id": "none", "type": "single", "required": False},
    ],
}
DRAFT = {"values": {"when": "now", "who": ["ann"], "why": "x", "extra": "y", "none": None}, "notes": {"when": "soon"}}

STEPS = [
    {"id": "s1", "title": "Pay", "status": "held", "owner": "human", "approvalId": "ap_1"},
    {"id": "s2", "title": "Ask", "status": "held", "owner": "agent", "approvalId": "ap_2"},
    {"id": "s3", "title": "Look", "status": "running", "owner": "agent"},
]
STATES = ["pending", "approved", "edited", "applied", "rejected", "withdrawn", "expired", "apply-failed"]

ITEMS = [{"id": "s1", "text": "Yes please"}, {"id": "s2", "text": "No"}]


def thread() -> list[dict[str, Any]]:
    """A thread with one of everything in it."""

    def message(message_id: str, role: str, **over: Any) -> dict[str, Any]:
        return {"message": {"id": message_id, "role": role, "parts": [TEXT], "author": HUMAN, **over}}

    step = {"id": "s", "title": "Pay", "status": "held", "owner": "human", "approvalId": "a"}
    option = {"id": "o", "kind": "allow-once", "label": "Yes"}
    said = {"messageId": "m_2"}
    rows: list[tuple[str, dict[str, Any], dict[str, Any]]] = [
        ("message.created", HUMAN, {**message("m_1", "user", delivery="queued"), "turnId": None}),
        ("turn.started", AGENT, {"turnId": "u", "messageId": "m_1"}),
        ("delivery.changed", AGENT, {"messageId": "m_1", "action": "deliver"}),
        ("turn.transition", AGENT, {"turnId": "u", "action": "start"}),
        ("thinking.started", AGENT, {}),
        ("thinking.delta", AGENT, {"text": "Hm"}),
        ("thinking.completed", AGENT, {}),
        ("thinking.delta", AGENT, {"thinkingId": "th", "text": "Two"}),
        ("tool.called", AGENT, {"toolCallId": "tc", "name": "search", "args": {"q": 1}, "startedAt": AT}),
        ("tool.progress", AGENT, {"toolCallId": "tc", "fraction": 0.5, "text": "half"}),
        (
            "tool.result",
            AGENT,
            {
                "toolCallId": "tc",
                "outcome": "ok",
                "durationMs": 7,
                "durationExact": False,
                "outputRef": "o",
                "truncated": True,
                "output": "found",
                "outputLanguage": "txt",
            },
        ),
        ("message.created", AGENT, {**message("m_2", "assistant", parts=[]), "turnId": "u"}),
        ("part.started", AGENT, {**said, "part": {**TEXT, "id": "p1"}}),
        ("part.delta", AGENT, {**said, "partId": "p1", "text": "!"}),
        ("part.delta", AGENT, {**said, "partId": "p1", "part": {**TEXT, "text": "New"}}),
        ("part.started", AGENT, {**said, "part": {**TEXT, "id": "p2"}}),
        ("message.updated", AGENT, {**said, "parts": [{**TEXT, "id": "p2"}]}),
        ("part.completed", AGENT, {**said, "partId": "p2"}),
        ("plan.updated", AGENT, {"steps": [step]}),
        ("approval.requested", AGENT, {"approval": {"approvalId": "a", "title": "Pay?", "options": [option]}}),
        ("question.asked", AGENT, {"question": {"questionId": "q", "prompt": "?", "fields": []}}),
        ("approval.requested", AGENT, {"approval": {"approvalId": "b", "title": "?", "options": [option]}}),
        (
            "approval.decided",
            HUMAN,
            {"approvalId": "a", "decision": "approve", "decidedBy": HUMAN, "optionId": "o", "note": "ok"},
        ),
        ("approval.applied", AGENT, {"approvalId": "a", "ok": False, "error": "no"}),
        ("approval.withdrawn", AGENT, {"approvalId": "b", "expired": True}),
        ("question.answered", HUMAN, {"questionId": "q", "answeredBy": HUMAN, "values": {"v": 1}, "notes": {"n": 1}}),
        ("undo.opened", AGENT, {"actionId": "x", "label": "Sent", "deadline": AT}),
        ("undo.opened", AGENT, {"actionId": "y", "label": "Sent", "deadline": AT}),
        ("undo.committed", AGENT, {"actionId": "x"}),
        ("undo.reverted", HUMAN, {"actionId": "y", "revertedBy": HUMAN}),
        ("turn.settled", AGENT, {"turnId": "u", "action": "finish", "reason": "stop"}),
        ("suggestions.updated", AGENT, {"turnId": "u", "items": ITEMS}),
        ("message.created", HUMAN, message("m_3", "user", supersedes="m_1", delivery="sent")),
        ("message.retracted", AGENT, {"messageId": "m_2"}),
        ("thread.reset", AGENT, {"snapshot": {"lastSeq": 1, "illegal": 2, "messages": [], "turns": []}}),
    ]
    return [
        {"v": 1, "seq": seq, "threadId": "t", "at": AT, "type": kind, "actor": actor, "runId": "r", "data": data}
        for seq, (kind, actor, data) in enumerate(rows, 1)
    ]


def moments() -> Iterator[dict[str, Any]]:
    """What an agent can be doing, in every combination, at the time 1,000,000."""
    now = 1_000_000
    turns = [
        None,
        *({"state": s, "since": 5} for s in ("pending", "running", "awaiting-human", "cancelling", "settled")),
    ]
    choices: dict[str, list[Any]] = {
        "signedIn": [_GONE, False],
        "broken": [_GONE, "", "disk"],
        "limit": [_GONE, {"until": now}, {"until": now + 1}],
        "turn": turns,
        "pendingHitl": [_GONE, 2],
        "background": [_GONE, 1],
        "everStarted": [_GONE, True],
        "lastSettledAt": [_GONE, now - 14_999, now - 15_000, now - 600_000],
    }
    for values in itertools.product(*choices.values()):
        yield {"now": now, **{k: v for k, v in zip(choices, values, strict=True) if v is not _GONE}}


MACHINES = {
    "turn": (
        ("pending", "running", "awaiting-human", "cancelling", "settled"),
        ("start", "park", "resume", "cancel", "cancelled", "interrupted", "finish", "fail", "refuse", "reap"),
    ),
    "delivery": (
        ("sending", "sent", "queued", "steered", "delivered", "dropped", "unsent", "decided", "failed"),
        ("ack", "fail", "queue", "steer", "deliver", "drop", "unsend", "decide"),
    ),
    "approval": (
        ("pending", "approved", "rejected", "applied", "failed", "withdrawn", "expired"),
        ("approve", "reject", "apply", "fail", "withdraw", "expire", "applied"),
    ),
}


def moves() -> Iterator[list[str]]:
    """Every action on every state of each machine."""
    for machine, (states, actions) in MACHINES.items():
        yield from ([machine, state, action] for state in states for action in (*actions, "nothing"))


def questions() -> dict[str, list[Any]]:
    """By the name of what is asked, the arguments of each time it is asked."""
    events = thread()
    return {
        "event": [[event] for event in variants(EVENT)] + [[wrong] for wrong in WRONG],
        "part": [[part, origin] for good in PARTS for part in variants(good) for origin in ("agent", "server")],
        "decide": [[actor] for actor in variants(HUMAN)] + [[wrong] for wrong in WRONG],
        "answer": [
            [{**QUESTION, "allowNote": note}, draft] for note in (True, False, None) for draft in variants(DRAFT)
        ],
        "plan": [
            [STEPS, steps, [{"approvalId": "ap_1", "state": state}, {"approvalId": "ap_2", "state": state}]]
            for state in STATES
            for status in ("held", "running", "skipped", "failed")
            for steps in (
                [{**step, "status": status} for step in STEPS],
                [{**step, "status": status} for step in reversed(STEPS)],
                [{**STEPS[0], "status": status, "approvalId": "ap_9"}, *STEPS[1:]],
                STEPS[1:],
            )
        ]
        + [[STEPS, steps, []] for steps in variants(STEPS)],
        "items": [[items] for items in variants(ITEMS)] + [[wrong] for wrong in WRONG],
        # The thread with one event broken, and everything after it.
        "project": [
            [[*events[:index], broken, *events[index + 1 : -1]]]
            for index, event in enumerate(events[:-1])
            for broken in (
                *({**event, "data": data} for data in variants(event["data"])),
                *({**event, "actor": actor} for actor in variants(event["actor"])),
                *({key: value for key, value in event.items() if key != name} for name in ("runId",)),
            )
        ]
        + [[[*events[:3], {**events[-1], "seq": 4, "data": data}]] for data in variants(events[-1]["data"])]
        # The thread with one event sent twice, or left out.
        + [
            [[{**event, "seq": seq} for seq, event in enumerate(sent, 1)]]
            for index in range(len(events) - 1)
            for sent in ([*events[: index + 1], *events[index:-1]], [*events[:index], *events[index + 1 : -1]])
        ]
        # Thoughts with ids of their own: one another run's would collide with, and one begun again.
        + [
            [
                [
                    {"seq": seq, "at": AT, "type": f"thinking.{kind}", "actor": AGENT, "runId": run, "data": data}
                    for seq, (kind, run, data) in enumerate(
                        [
                            ("started", "r", {"thinkingId": "r2"}),
                            ("started", "r2", {}),
                            ("completed", "r", {"thinkingId": "r2"}),
                            ("started", "r", {"thinkingId": "r2"}),
                            ("delta", "r", {"thinkingId": "r2", "text": "x"}),
                        ][:length],
                        1,
                    )
                ]
            ]
            for length in range(1, 6)
        ],
        "move": list(moves()),
        "status": [[moment, {}] for moment in moments()]
        + [[{"now": 9, "turn": {"state": "running", "since": 5}}, {"recovery": {"working": ["wait"]}}]],
        "text": [[{"id": "p", "kind": good["kind"]}] for good in PARTS],
    }
