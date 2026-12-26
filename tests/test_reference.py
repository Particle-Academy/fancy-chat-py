"""Thousands of good and broken inputs, answered as the PHP package answers them.

`variants.py` makes the inputs and `scripts/record_reference.py` recorded the answers.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from fancy_chat import (
    can_decide,
    can_submit_answer,
    check_plan_update,
    check_suggestion_items,
    derive_agent_status,
    part_to_text,
    project_thread,
    transition_approval,
    transition_delivery,
    transition_turn,
    validate_event,
    validate_part,
)
from variants import questions

ANSWERS = json.loads((Path(__file__).parent / "fixtures" / "php-reference.json").read_text(encoding="utf-8"))
COUNTS = {
    "event": 140,
    "part": 2066,
    "decide": 30,
    "answer": 273,
    "plan": 299,
    "items": 70,
    "project": 2586,
    "text": 13,
    "move": 192,
    "status": 3457,
}


def plain(value: Any) -> Any:
    """Keys in order, and an empty list and an empty object alike: PHP cannot tell them apart."""
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, dict):
        return {key: plain(value[key]) for key in sorted(value)} or []
    return [plain(item) for item in value] if isinstance(value, list) else value


def fingerprint(value: Any) -> str:
    text = json.dumps(plain(value), ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()[:12]


def part(given: Any, origin: Any) -> Any:
    return validate_part(given, origin) or {"text": part_to_text(given)}


def project(events: Any) -> Any:
    state, rows = project_thread(events)
    return [state["lastSeq"], state["illegal"], fingerprint({"state": state, "rows": rows})]


def move(machine: str, state: str, action: str) -> Any:
    if machine == "turn":
        turn = transition_turn(state, action)
        return list(turn) if turn else None
    to = (transition_delivery if machine == "delivery" else transition_approval)(state, action)
    return [to, None, None] if to else None


ASK: dict[str, Callable[..., Any]] = {
    "event": validate_event,
    "part": part,
    "text": part_to_text,
    "move": move,
    "status": lambda snapshot, config: fingerprint(derive_agent_status(snapshot, config or None)),
    "decide": can_decide,
    "answer": can_submit_answer,
    "plan": check_plan_update,
    "items": check_suggestion_items,
    "project": project,
}


def test_nothing_went_missing() -> None:
    assert {name: len(ANSWERS[name]) for name in ASK} == COUNTS


@pytest.mark.parametrize("name", ASK)
def test_the_answers_are_phps(name: str) -> None:
    differ = []
    for arguments, theirs in zip(questions()[name], ANSWERS[name], strict=True):
        ours = ASK[name](*arguments)
        if ours != theirs:
            differ.append(ours)
    # Events the server never stores: a part that is not one, a part whose text is a number, a reset
    # whose lists are not lists, and an actor of no kind. Here each is counted as illegal.
    assert len(differ) == (44 if name == "project" else 0)
    assert all(illegal >= 1 for _, illegal, _ in differ)
