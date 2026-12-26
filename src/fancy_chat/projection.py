"""Folds a thread's events into what the thread looks like now.

The state is plain JSON with the field names the PHP and Node packages use: it IS the
snapshot format, and what a `thread.reset` carries.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any, NamedTuple

from .contract import (
    Event,
    Record,
    State,
    can_decide,
    check_plan_update,
    is_settling_turn_action,
    transition_approval,
    transition_delivery,
    transition_turn,
)
from .suggestions import check_suggestion_items
from .wire import clone, is_int, is_number, is_timestamp

_NO_RUN = "_"
_LISTS = (
    "order",
    "messages",
    "turns",
    "thinking",
    "tools",
    "plans",
    "approvals",
    "questions",
    "undos",
    "branches",
)


def empty_state() -> State:
    return {"lastSeq": 0, "illegal": 0, **{name: [] for name in _LISTS}, "suggestions": None}


def find(records: list[Record], key: str, value: object) -> Record | None:
    """The record with this id. Ids are unique, and the wanted one is usually near the end."""
    if isinstance(value, str):
        for record in reversed(records):
            if record.get(key) == value:
                return record
    return None


def _known(records: list[Record], key: str, value: object) -> Record:
    """The record with this id. An event about one nobody has seen is illegal."""
    record = find(records, key, value)
    if record is None:
        raise KeyError(key)
    return record


def _text(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _by_actor(event: Event, claimed: Any) -> bool:
    """A decision counts only from a human, recorded as that same human's."""
    actor = event["actor"]
    return can_decide(actor) and claimed.get("kind") == actor["kind"] and claimed.get("id") == actor["id"]


def _reset(state: State, event: Event, data: Record) -> bool:
    snapshot = data["snapshot"]
    if not is_int(snapshot.get("illegal", 0)):
        return False
    for name in _LISTS:
        records = snapshot.get(name, [])
        if not isinstance(records, list) or not all(isinstance(record, dict) for record in records):
            return False
    state.update({**empty_state(), **clone(snapshot)})
    return True


def _message_created(state: State, event: Event, data: Record) -> bool:
    message = data["message"]
    if not isinstance(message.get("id"), str):
        return False
    if find(state["messages"], "id", message["id"]):
        return False
    supersedes = _text(message.get("supersedes"))
    author = message.get("author")
    entry = {
        "id": message["id"],
        "role": message["role"] if isinstance(message.get("role"), str) else "assistant",
        "author": clone(author if isinstance(author, dict) else event["actor"]),
        "turnId": data["turnId"] if isinstance(data.get("turnId"), str) else event.get("turnId"),
        "parts": clone(message["parts"]) if isinstance(message.get("parts"), list) else [],
        "open": [],
        "delivery": _text(message.get("delivery")),
        "supersedes": supersedes,
        "retracted": False,
        "superseded": False,
    }
    if supersedes:
        if target := find(state["messages"], "id", supersedes):
            target["superseded"] = True
        for index, row in enumerate(state["order"]):
            if row["kind"] == "message" and row["id"] == supersedes:
                rows = [after["id"] for after in state["order"][index + 1 :]]
                state["branches"].append({"supersededId": supersedes, "byId": message["id"], "rowIds": rows})
                break
    state["messages"].append(entry)
    state["order"].append({"kind": "message", "id": message["id"]})
    return True


def _message_updated(state: State, event: Event, data: Record) -> bool:
    message = _known(state["messages"], "id", data.get("messageId"))
    if not isinstance(data.get("parts"), list):
        return False
    parts = clone(data["parts"])
    held = [part["id"] for part in parts] if message["open"] else []
    message["open"] = [part_id for part_id in message["open"] if part_id in held]
    message["parts"] = parts
    return True


def _message_retracted(state: State, event: Event, data: Record) -> bool:
    _known(state["messages"], "id", data.get("messageId"))["retracted"] = True
    return True


def _delivery_changed(state: State, event: Event, data: Record) -> bool:
    message = _known(state["messages"], "id", data.get("messageId"))
    to = transition_delivery(message["delivery"], data.get("action"))
    if to is None:
        return False
    message["delivery"] = to
    return True


def _part_started(state: State, event: Event, data: Record) -> bool:
    message, part = _known(state["messages"], "id", data.get("messageId")), data["part"]
    if not isinstance(part.get("id"), str):
        return False
    if any(held["id"] == part["id"] for held in message["parts"]):
        return False
    message["parts"].append(clone(part))
    message["open"].append(part["id"])
    return True


def _part_delta(state: State, event: Event, data: Record) -> bool:
    message = _known(state["messages"], "id", data.get("messageId"))
    part = _known(message["parts"], "id", data.get("partId"))
    if part.get("kind") == "text" and isinstance(data.get("text"), str):
        part["text"] = (part.get("text") or "") + data["text"]
        return True
    if isinstance(data.get("part"), dict):
        message["parts"][message["parts"].index(part)] = {**clone(data["part"]), "id": part["id"]}
        return True
    return False


def _part_completed(state: State, event: Event, data: Record) -> bool:
    message = _known(state["messages"], "id", data.get("messageId"))
    _known(message["parts"], "id", data.get("partId"))
    message["open"] = [part_id for part_id in message["open"] if part_id != data["partId"]]
    return True


def _thinking(state: State, event: Event, data: Record) -> bool:
    """One run may think several times, between tool calls: each stretch is its own block."""
    run_id, opens = event.get("runId") or _NO_RUN, event["type"] != "thinking.completed"
    explicit = data.get("thinkingId")
    if "thinkingId" in data and not isinstance(explicit, str):
        return False
    of_run = [block for block in state["thinking"] if block["runId"] == run_id]
    if explicit is not None:
        entry = find(state["thinking"], "thinkingId", explicit)
    else:
        entry = of_run[-1] if of_run and (of_run[-1]["live"] or not opens) else None
    if entry is None:
        thinking_id = explicit if explicit is not None else f"{run_id}#{len(of_run) + 1}" if of_run else run_id
        if not opens or find(state["thinking"], "thinkingId", thinking_id):
            return False
        entry = {"thinkingId": thinking_id, "runId": run_id, "text": "", "live": True}
        state["thinking"].append(entry)
        state["order"].append({"kind": "thinking", "id": thinking_id})
    if event["type"] == "thinking.started":
        entry["live"] = True
    elif not opens:
        entry["live"] = False
    elif isinstance(data.get("text"), str):
        entry["text"] += data["text"]
    return True


def _tool_called(state: State, event: Event, data: Record) -> bool:
    if not isinstance(data.get("toolCallId"), str) or not isinstance(data.get("name"), str):
        return False
    if find(state["tools"], "toolCallId", data["toolCallId"]):
        return False
    state["tools"].append(
        {
            "toolCallId": data["toolCallId"],
            "runId": event.get("runId"),
            "name": data["name"],
            "args": clone(data["args"]) if isinstance(data.get("args"), dict) else {},
            "startedAt": _text(data.get("startedAt")),
            "progress": None,
            "outcome": None,
            "durationMs": None,
            "durationExact": True,
            "outputRef": None,
            "truncated": False,
            "output": None,
            "outputLanguage": None,
        }
    )
    state["order"].append({"kind": "tool", "id": data["toolCallId"]})
    return True


def _tool_progress(state: State, event: Event, data: Record) -> bool:
    tool = _known(state["tools"], "toolCallId", data.get("toolCallId"))
    fraction = data.get("fraction")
    tool["progress"] = {"fraction": fraction if is_number(fraction) else None, "text": _text(data.get("text"))}
    return True


def _tool_result(state: State, event: Event, data: Record) -> bool:
    tool = _known(state["tools"], "toolCallId", data.get("toolCallId"))
    if data.get("outcome") not in ("ok", "failure", "refusal"):
        return False
    tool.update(
        outcome=data["outcome"],
        durationMs=data["durationMs"] if is_number(data.get("durationMs")) else None,
        durationExact=data.get("durationExact") is not False,
        outputRef=_text(data.get("outputRef")),
        truncated=data.get("truncated") is True,
        output=_text(data.get("output")),
        outputLanguage=_text(data.get("outputLanguage")),
    )
    return True


def _plan_updated(state: State, event: Event, data: Record) -> bool:
    steps, run_id = data.get("steps"), event.get("runId") or _NO_RUN
    plan = find(state["plans"], "runId", run_id)
    if not isinstance(steps, list) or check_plan_update(plan["steps"] if plan else [], steps, state["approvals"]):
        return False
    if plan is None:
        plan = {"runId": run_id, "steps": []}
        state["plans"].append(plan)
        state["order"].append({"kind": "plan", "id": run_id})
    plan["steps"] = clone(steps)
    return True


def _turn_started(state: State, event: Event, data: Record) -> bool:
    if not isinstance(data.get("turnId"), str) or find(state["turns"], "turnId", data["turnId"]):
        return False
    origin = find(state["messages"], "id", data.get("messageId"))
    state["turns"].append(
        {
            "turnId": data["turnId"],
            "state": "pending",
            "outcome": None,
            "reason": None,
            "messageId": origin["id"] if origin else None,
        }
    )
    if origin and origin["turnId"] is None:
        origin["turnId"] = data["turnId"]
    # Quick replies belong to the turn they follow.
    state["suggestions"] = None
    return True


def turn_move(event: Event, current: str) -> tuple[str, str | None, str | None] | None:
    """Where a `turn.transition` or `turn.settled` takes a turn. Only `turn.settled` settles one."""
    action = event["data"].get("action")
    if is_settling_turn_action(action) != (event["type"] == "turn.settled"):
        return None
    return transition_turn(current, action)


def _turn_moved(state: State, event: Event, data: Record) -> bool:
    turn = _known(state["turns"], "turnId", data.get("turnId"))
    move = turn_move(event, turn["state"])
    if move is None:
        return False
    turn["state"], turn["outcome"], reason = move
    turn["reason"] = data["reason"] if isinstance(data.get("reason"), str) else reason
    return True


def _approval_requested(state: State, event: Event, data: Record) -> bool:
    approval = data["approval"]
    if not isinstance(approval.get("approvalId"), str):
        return False
    if find(state["approvals"], "approvalId", approval["approvalId"]):
        return False
    state["approvals"].append({**clone(approval), "state": "pending"})
    state["order"].append({"kind": "approval", "id": approval["approvalId"]})
    return True


def _approval_decided(state: State, event: Event, data: Record) -> bool:
    record = _known(state["approvals"], "approvalId", data.get("approvalId"))
    decision = data.get("decision")
    if not _by_actor(event, data.get("decidedBy")):
        return False
    begun = transition_approval("pending", "begin-decision") if record["state"] == "pending" else record["state"]
    to = transition_approval(begun, decision)
    if to is None:
        return False
    record.update(
        state=to,
        decision=decision,
        decidedBy=clone(data["decidedBy"]),
        optionId=_text(data.get("optionId")),
        note=_text(data.get("note")),
    )
    return True


def _approval_applied(state: State, event: Event, data: Record) -> bool:
    record = _known(state["approvals"], "approvalId", data.get("approvalId"))
    to = transition_approval(record["state"], "apply" if data.get("ok") is True else "apply-fail")
    if to is None:
        return False
    record.update(state=to, error=_text(data.get("error")))
    return True


def _approval_withdrawn(state: State, event: Event, data: Record) -> bool:
    record = _known(state["approvals"], "approvalId", data.get("approvalId"))
    to = transition_approval(record["state"], "expire" if data.get("expired") is True else "withdraw")
    if to is None:
        return False
    record["state"] = to
    return True


def _question_asked(state: State, event: Event, data: Record) -> bool:
    question = data["question"]
    if not isinstance(question.get("questionId"), str):
        return False
    if find(state["questions"], "questionId", question["questionId"]):
        return False
    state["questions"].append({**clone(question), "state": "open"})
    state["order"].append({"kind": "question", "id": question["questionId"]})
    return True


def _question_answered(state: State, event: Event, data: Record) -> bool:
    question = _known(state["questions"], "questionId", data.get("questionId"))
    if question["state"] != "open" or not _by_actor(event, data.get("answeredBy")):
        return False
    question.update(
        state="answered",
        answeredBy=clone(data["answeredBy"]),
        values=clone(data["values"]) if isinstance(data.get("values"), dict) else {},
        notes=clone(data["notes"]) if isinstance(data.get("notes"), dict) else {},
    )
    return True


def _undo_opened(state: State, event: Event, data: Record) -> bool:
    if (
        not isinstance(data.get("actionId"), str)
        or not isinstance(data.get("label"), str)
        or not is_timestamp(data.get("deadline"))
        or find(state["undos"], "actionId", data["actionId"])
    ):
        return False
    state["undos"].append({**{key: data[key] for key in ("actionId", "label", "deadline")}, "state": "open"})
    state["order"].append({"kind": "undo", "id": data["actionId"]})
    return True


def _undo_closed(state: State, event: Event, data: Record) -> bool:
    entry = _known(state["undos"], "actionId", data.get("actionId"))
    committed = event["type"] == "undo.committed"
    if entry["state"] != "open" or not (committed or _by_actor(event, data.get("revertedBy"))):
        return False
    entry["state"] = "committed" if committed else "reverted"
    return True


def _suggestions_updated(state: State, event: Event, data: Record) -> bool:
    if not state["turns"]:
        return False
    last = state["turns"][-1]
    items = check_suggestion_items(data.get("items"))
    if (
        event["actor"]["kind"] == "human"
        or last["turnId"] != data.get("turnId")
        or last["outcome"] != "completed"
        or items is None
    ):
        return False
    state["suggestions"] = {"turnId": last["turnId"], "items": items} if items else None
    return True


_REDUCERS: dict[str, Callable[[State, Event, Record], bool]] = {
    "thread.snapshot": _reset,
    "thread.reset": _reset,
    "message.created": _message_created,
    "message.updated": _message_updated,
    "message.retracted": _message_retracted,
    "delivery.changed": _delivery_changed,
    "part.started": _part_started,
    "part.delta": _part_delta,
    "part.completed": _part_completed,
    "thinking.started": _thinking,
    "thinking.delta": _thinking,
    "thinking.completed": _thinking,
    "tool.called": _tool_called,
    "tool.progress": _tool_progress,
    "tool.result": _tool_result,
    "plan.updated": _plan_updated,
    "turn.started": _turn_started,
    "turn.transition": _turn_moved,
    "turn.settled": _turn_moved,
    "approval.requested": _approval_requested,
    "approval.decided": _approval_decided,
    "approval.applied": _approval_applied,
    "approval.withdrawn": _approval_withdrawn,
    "question.asked": _question_asked,
    "question.answered": _question_answered,
    "undo.opened": _undo_opened,
    "undo.committed": _undo_closed,
    "undo.reverted": _undo_closed,
    "suggestions.updated": _suggestions_updated,
}


def apply_event(state: State, event: Event) -> bool:
    """Applies one event in place; False when its seq was already applied.

    Never raises. An event the rules refuse, or that is malformed, adds one to `illegal`, and
    the cursor moves past it: one bad event must not stop a thread.
    """
    seq = event["seq"]
    if seq <= state["lastSeq"]:
        return False
    reducer = _REDUCERS.get(event["type"])
    if reducer is not None:
        data = event.get("data")
        try:
            legal = reducer(state, event, data if isinstance(data, dict) else {})
        except (AttributeError, KeyError, TypeError, ValueError):
            legal = False
        if not legal:
            state["illegal"] += 1
    state["lastSeq"] = seq
    return True


def turns_to_cancel_for_branch(state: State, superseded_id: str) -> list[str]:
    """The unsettled turns a superseded message's branch refers to, through a message in it (the
    superseded one included) or an approval in it.
    """
    branch = next((b for b in state["branches"] if b["supersededId"] == superseded_id), None)
    if branch is None:
        return []
    rows = {superseded_id, *branch["rowIds"]}
    referenced = {m["turnId"] for m in state["messages"] if m["id"] in rows}
    referenced |= {a.get("turnId") for a in state["approvals"] if a["approvalId"] in rows}
    return [t["turnId"] for t in state["turns"] if t["state"] != "settled" and t["turnId"] in referenced]


_ROWS = {
    "message": ("messages", "id"),
    "thinking": ("thinking", "thinkingId"),
    "tool": ("tools", "toolCallId"),
    "plan": ("plans", "runId"),
    "approval": ("approvals", "approvalId"),
    "question": ("questions", "questionId"),
    "undo": ("undos", "actionId"),
}


def rows_of(state: State) -> list[Record]:
    """What a thread shows, in the order things first appeared."""
    rows = []
    for ref in state["order"]:
        name, key = _ROWS[ref["kind"]]
        record = find(state[name], key, ref["id"])
        if record is None:
            continue
        if ref["kind"] in ("approval", "question"):
            record = {key: record[key], "state": record["state"]}
        rows.append({**ref, **record})
    return rows


class Projection(NamedTuple):
    state: State
    rows: list[Record]


def project_thread(events: Iterable[Event], initial: State | None = None) -> Projection:
    """Folds events, in the order given, into a new state."""
    state: Any = clone(initial) if initial is not None else empty_state()
    for event in events:
        apply_event(state, event)
    return Projection(state, rows_of(state))
