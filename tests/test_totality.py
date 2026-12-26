"""Applying an event never raises: a malformed one is counted, and the cursor moves past it."""

from __future__ import annotations

from typing import Any

import pytest

from fancy_chat import CORE_EVENT_TYPES, apply_event, empty_state, rows_of

SHAPES: list[Any] = [
    None,
    {},
    "x",
    {"message": None},
    {"message": {"id": "m_1"}},
    {"message": {"id": "m_2", "parts": None}},
    {"message": {"id": "m_2", "parts": "x"}},
    {"message": {"id": "m_2", "parts": [None]}},
    {"message": {"id": "m_2", "parts": [{}], "author": "x", "role": 5, "delivery": ["x"], "supersedes": "m_1"}},
    {"messageId": "m_1", "partId": "p", "text": 5},
    {"messageId": "m_1", "part": None},
    {"messageId": "m_1", "part": {"id": "p"}},
    {"messageId": "m_1", "part": {"id": "q", "kind": "text", "text": None}},
    {"messageId": "m_1", "partId": ["x"], "text": "a"},
    {"messageId": "m_1", "parts": [None, {}, "x"]},
    {"messageId": "m_1", "action": ["x"]},
    {"approval": {"approvalId": "b", "options": None}},
    {"approval": {"approvalId": ["x"]}},
    {"question": {"questionId": "q", "fields": None}},
    {"question": {"questionId": "q", "fields": [None]}},
    {"toolCallId": "tc", "name": "x", "args": None},
    {"toolCallId": ["x"]},
    {"steps": None},
    {"steps": [None]},
    {"steps": ["x", 5]},
    {"steps": [{"id": ["x"], "status": ["held"], "owner": "agent"}]},
    {"turnId": "u", "action": None},
    {"turnId": ["x"], "action": "start"},
    {"snapshot": {"messages": None}},
    {"snapshot": {"order": "x"}},
    {"snapshot": {"messages": [None]}},
    {"snapshot": {"illegal": "x"}},
    {"actionId": "x", "window": None},
    {"approvalId": "a", "decidedBy": None, "decision": "approve"},
    {"approvalId": ["x"]},
    {"questionId": ["x"]},
    {"text": ["x"]},
    {"thinkingId": 5},
]
ACTORS: list[Any] = [{"kind": "agent", "id": "a"}, {"kind": "human", "id": "u"}, {}, None, "x"]


def seeded() -> dict[str, Any]:
    """A thread with a message, an open part, a turn, a held step and a pending approval."""
    state = empty_state()
    option = {"id": "o", "kind": "allow-once", "label": "x"}
    step = {"id": "s", "title": "Pay", "status": "held", "owner": "human", "approvalId": "a"}
    before = [
        {"type": "message.created", "data": {"message": {"id": "m_1", "role": "assistant", "parts": []}}},
        {"type": "part.started", "data": {"messageId": "m_1", "part": {"id": "p", "kind": "text", "text": ""}}},
        {"type": "turn.started", "data": {"turnId": "u"}},
        {"type": "plan.updated", "runId": "r", "data": {"steps": [step]}},
        {"type": "approval.requested", "data": {"approval": {"approvalId": "a", "title": "", "options": [option]}}},
    ]
    for seq, event in enumerate(before, 1):
        apply_event(state, {"seq": seq, "actor": {"kind": "system", "id": "s"}, **event})
    assert (state["lastSeq"], state["illegal"]) == (5, 0)
    return state


@pytest.mark.parametrize("kind", CORE_EVENT_TYPES)
def test_no_malformed_event_stops_a_thread(kind: str) -> None:
    for data in SHAPES:
        for actor in ACTORS:
            state = seeded()
            assert apply_event(
                state, {"seq": 6, "type": kind, "actor": actor, "data": data, "runId": "r", "turnId": "u"}
            )
            assert state["lastSeq"] == 6
            assert state["illegal"] in (0, 1)
            assert isinstance(rows_of(state), list)


def test_an_event_seen_before_changes_nothing() -> None:
    state = seeded()
    event = {"seq": 3, "type": "turn.started", "actor": {"kind": "system", "id": "s"}, "data": {"turnId": "u_2"}}
    assert not apply_event(state, event)
    assert (len(state["turns"]), state["lastSeq"]) == (1, 5)


def test_a_forged_decision_is_refused() -> None:
    """An agent's event that names a human, and a human's that names another."""
    for actor in ({"kind": "agent", "id": "u"}, {"kind": "human", "id": "other"}):
        state = seeded()
        data = {"approvalId": "a", "decision": "approve", "decidedBy": {"kind": "human", "id": "u"}}
        apply_event(state, {"seq": 6, "type": "approval.decided", "actor": actor, "data": data})
        assert (state["approvals"][0]["state"], state["illegal"]) == ("pending", 1)


def test_the_state_shares_nothing_with_the_event() -> None:
    state, parts = empty_state(), [{"id": "p", "kind": "text", "format": "plain", "text": "a"}]
    actor = {"kind": "agent", "id": "a"}
    apply_event(
        state, {"seq": 1, "type": "message.created", "actor": actor, "data": {"message": {"id": "m", "parts": parts}}}
    )
    parts[0]["text"] = actor["id"] = "changed"
    assert state["messages"][0]["parts"][0]["text"] == "a"
    assert state["messages"][0]["author"]["id"] == "a"
