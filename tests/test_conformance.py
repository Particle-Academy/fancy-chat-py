"""The shared contract table: every case the PHP and Node packages run, run here.

The table and the machines file are pinned by hash, and the number of cases visited is
pinned too, so a table that shrank or a section that stopped being read is a failure and
not a smaller green run.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

import fancy_chat
from fancy_chat import (
    PartLimits,
    can_decide,
    can_submit_answer,
    check_plan_update,
    derive_agent_status,
    ingest_events,
    is_reserved_tool_name,
    match_typed_approval,
    new_seq_log,
    option_tone,
    parse_ms,
    part_to_text,
    pick_actionable,
    project_thread,
    sanitize_suggestions,
    transition_approval,
    transition_delivery,
    transition_turn,
    turns_to_cancel_for_branch,
    undo_window,
    validate_event,
    validate_part,
)

ROOT = Path(__file__).resolve().parent.parent
TABLE = ROOT / "conformance" / "chat-v1.json"
TABLE_SHA256 = "f33951066bc5cd2b86989349f08347967b81aaf55ad4ca1f72b1f520f3eccb6f"
MACHINES_SHA256 = "78959500f6db660cc3b13c808033468edd2dfa5d9d89e30e9d60f0696764c142"
DATA: dict[str, Any] = json.loads(TABLE.read_text(encoding="utf-8"))

COUNTS = {
    "envelope": 15,
    "turn": 19,
    "delivery": 18,
    "approval": 14,
    "optionTone": 6,
    "decide": 6,
    "reservedTools": 10,
    "question": 10,
    "actionable": 5,
    "parts": 25,
    "status": 15,
    "projection": 16,
    "typedApproval": 13,
    "undo": 5,
    "planStep": 13,
    "branchTurns": 2,
    "suggestions": 25,
    "suggestions.sanitize": 17,
    "sequence": 6,
}
TOTAL = 240
VISITED: Counter[str] = Counter()


def cases(section: str, key: str = "cases") -> list[Any]:
    out = []
    for index, case in enumerate(DATA[section][key]):
        name = case.get("name") or "-".join(str(case[k]) for k in ("from", "action", "kind") if k in case) or index
        out.append(pytest.param(case, id=str(name)))
    return out


def visit(section: str) -> None:
    VISITED[section] += 1


def same(got: object, expected: object) -> None:
    """Equal as JSON: `True` is not 1, and `{}` is not `[]`."""
    assert json.dumps(got, sort_keys=True) == json.dumps(expected, sort_keys=True)


def event(partial: dict[str, Any], defaults: dict[str, Any] | None = None) -> dict[str, Any]:
    return {**(DATA["projection"]["defaults"] if defaults is None else defaults), **partial}


@pytest.mark.skipif(os.environ.get("FANCY_CHAT_SABOTAGE") == "1", reason="the sweep mutates the machines file")
def test_the_vendored_files_are_the_shared_ones() -> None:
    def digest(path: Path) -> str:
        return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()

    assert digest(TABLE) == TABLE_SHA256
    assert digest(Path(fancy_chat.__file__).parent / "machines.json") == MACHINES_SHA256


@pytest.mark.parametrize("case", cases("envelope"))
def test_envelope(case: dict[str, Any]) -> None:
    visit("envelope")
    error = validate_event(case["event"])
    same({"ok": error is None, "error": error}, {"ok": case["ok"], "error": case["error"]})


@pytest.mark.parametrize("case", cases("turn"))
def test_turn(case: dict[str, Any]) -> None:
    visit("turn")
    move = transition_turn(case["from"], case["action"])
    got = {
        "ok": move is not None,
        "to": move.to if move else None,
        "outcome": move.outcome if move else None,
        "reason": move.reason if move else None,
    }
    same(got, {k: case[k] for k in got})


@pytest.mark.parametrize("case", cases("delivery"))
def test_delivery(case: dict[str, Any]) -> None:
    visit("delivery")
    to = transition_delivery(case["from"], case["action"])
    same({"ok": to is not None, "to": to}, {"ok": case["ok"], "to": case["to"]})


@pytest.mark.parametrize("case", cases("approval"))
def test_approval(case: dict[str, Any]) -> None:
    visit("approval")
    to = transition_approval(case["from"], case["action"])
    same({"ok": to is not None, "to": to}, {"ok": case["ok"], "to": case["to"]})


@pytest.mark.parametrize("case", cases("optionTone"))
def test_option_tone(case: dict[str, Any]) -> None:
    visit("optionTone")
    tone, decision = option_tone(case["kind"])
    same([tone, decision], [case["tone"], case["decision"]])


@pytest.mark.parametrize("case", cases("decide"))
def test_only_a_human_decides(case: dict[str, Any]) -> None:
    visit("decide")
    assert can_decide(case["actor"]) is case["allowed"]


@pytest.mark.parametrize("case", cases("reservedTools"))
def test_reserved_tools(case: dict[str, Any]) -> None:
    visit("reservedTools")
    assert is_reserved_tool_name(case["name"]) is case["reserved"]


@pytest.mark.parametrize("case", cases("question"))
def test_question(case: dict[str, Any]) -> None:
    visit("question")
    question = dict(DATA["question"]["question"])
    if case.get("allowNote") is not None:
        question["allowNote"] = case["allowNote"]
    error = can_submit_answer(question, case["draft"])
    same({"ok": error is None, "error": error}, {"ok": case["canSubmit"], "error": case["error"]})


@pytest.mark.parametrize("case", cases("actionable"))
def test_actionable(case: dict[str, Any]) -> None:
    visit("actionable")
    assert pick_actionable(case["items"], case.get("kinds")) == case["actionable"]


@pytest.mark.parametrize("case", cases("parts"))
def test_parts(case: dict[str, Any]) -> None:
    visit("parts")
    context = case["context"]
    names = {"maxPartBytes": "max_part_bytes", "maxDepth": "max_depth", "maxParts": "max_parts"}
    limits = PartLimits(**{names[k]: v for k, v in context.get("limits", {}).items()})
    error = validate_part(case["part"], context["origin"], limits)
    same({"ok": error is None, "error": error}, {"ok": case["ok"], "error": case["error"]})
    if case["ok"]:
        assert part_to_text(case["part"]) == case["text"]


@pytest.mark.parametrize("case", cases("status"))
def test_status(case: dict[str, Any]) -> None:
    visit("status")
    config = {**DATA["status"]["config"], **(case.get("config") or {})}
    same(derive_agent_status(case["snapshot"], config), case["expect"])


@pytest.mark.parametrize("case", cases("projection"))
def test_projection(case: dict[str, Any]) -> None:
    visit("projection")
    p = project_thread([event(e) for e in case["events"]])
    got = {
        "lastSeq": p.state["lastSeq"],
        "illegal": p.state["illegal"],
        "turns": p.state["turns"],
        "approvals": [{"approvalId": a["approvalId"], "state": a["state"]} for a in p.state["approvals"]],
        "questions": [{"questionId": q["questionId"], "state": q["state"]} for q in p.state["questions"]],
        "rows": p.rows,
    }
    if "branches" in case["expect"]:
        got["branches"] = p.state["branches"]
    same(got, case["expect"])


@pytest.mark.parametrize("case", cases("typedApproval"))
def test_typed_approval(case: dict[str, Any]) -> None:
    visit("typedApproval")
    section = DATA["typedApproval"]
    approval = dict(section["approval"])
    if case.get("approvalState"):
        approval["state"] = case["approvalState"]
    if case.get("options"):
        approval["options"] = case["options"]
    same(
        match_typed_approval(case["text"], approval, {**section["config"], **(case.get("config") or {})}),
        case["expect"],
    )


@pytest.mark.parametrize("case", cases("undo"))
def test_undo(case: dict[str, Any]) -> None:
    visit("undo")
    now = parse_ms(case["now"])
    assert now is not None
    remaining, can_revert = undo_window(case["entry"], now)
    same({"remainingMs": remaining, "canRevert": can_revert}, case["expect"])


@pytest.mark.parametrize("case", cases("planStep"))
def test_plan_step(case: dict[str, Any]) -> None:
    visit("planStep")
    error = check_plan_update(case["prev"], case["next"], DATA["planStep"]["approvals"])
    same({"ok": error is None, "error": error}, {"ok": case["ok"], "error": case["error"]})


@pytest.mark.parametrize("case", cases("branchTurns"))
def test_branch_turns(case: dict[str, Any]) -> None:
    visit("branchTurns")
    state = project_thread([event(e) for e in DATA["branchTurns"]["events"]]).state
    assert turns_to_cancel_for_branch(state, case["supersededId"]) == case["expect"]


@pytest.mark.parametrize("case", cases("suggestions"))
def test_suggestions(case: dict[str, Any]) -> None:
    visit("suggestions")
    state = project_thread([event(e) for e in [*DATA["suggestions"]["base"], *case["events"]]]).state
    same({"illegal": state["illegal"], "suggestions": state["suggestions"]}, case["expect"])


@pytest.mark.parametrize("case", cases("suggestions", "sanitize"))
def test_sanitize(case: dict[str, Any]) -> None:
    visit("suggestions.sanitize")
    limits = case.get("limits") or DATA["suggestions"]["limits"]
    got = sanitize_suggestions(
        case["input"],
        max_count=limits.get("maxCount", 3),
        max_chars=limits.get("maxChars", 80),
        refuse=case.get("refuse") or [],
    )
    same(got, case["expect"])


@pytest.mark.parametrize("case", cases("sequence"))
def test_sequence(case: dict[str, Any]) -> None:
    visit("sequence")
    log = new_seq_log(case.get("start") or 0)
    applied: list[int] = []
    missing: object = None
    for batch in case["batches"]:
        events = [event({"type": "usage", **({"seq": x} if isinstance(x, int) else x)}) for x in batch]
        result = ingest_events(log, events)
        log = result.log
        applied += [e["seq"] for e in result.applied]
        missing = {"after": result.missing[0], "before": result.missing[1]} if result.missing else None
    same({"lastSeq": log.last_seq, "applied": applied, "missing": missing}, case["expect"])


def test_the_table_has_every_case_it_had() -> None:
    held = {}
    for name, section in DATA.items():
        if isinstance(section, dict):
            assert "py" not in section["legs"], "the table now names a python leg: read its rules"
            held[name] = len(section["cases"])
            if "sanitize" in section:
                held[f"{name}.sanitize"] = len(section["sanitize"])
    assert held == COUNTS
    assert sum(COUNTS.values()) == TOTAL


def test_every_case_was_visited(request: pytest.FixtureRequest) -> None:
    """Last in the file. Runs only when the whole file ran, so `-k` still works."""
    here = [item for item in request.session.items if item.path == Path(__file__)]
    if len(here) < TOTAL:
        pytest.skip("part of the file was selected")
    assert dict(VISITED) == COUNTS
