"""What the server does, over its own routes, on both stores."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import pytest

from fancy_chat import ChatError
from support import PARK, START, Script, World, approval, new_store, question, says, sync, text, until, wait_here

Make = Callable[..., World]


@pytest.fixture(params=["memory", "sqlite"])
def world(request: pytest.FixtureRequest, tmp_path: Any) -> Make:
    return lambda *script, **options: World(
        new_store(request.param, tmp_path),
        options.pop("backend", None) or Script(*(script or (says("Hello."),))),
        **options,
    )


def turns(state: dict[str, Any]) -> list[tuple[str, Any, Any]]:
    return [(t["state"], t["outcome"], t["reason"]) for t in state["turns"]]


# ------------------------------------------------------------------- turns


@sync
async def test_a_message_starts_a_turn_and_is_answered(world: Make) -> None:
    async with world() as w:
        sent = await w.say("Hi")
        assert (sent.status, sent.json["delivery"], sent.json["seq"]) == (201, "sent", 1)
        assert await w.types() == [
            "message.created",
            "turn.started",
            "turn.transition:start",
            "delivery.changed:deliver",
            "message.created",
            "turn.settled:finish",
        ]
        state = await w.state()
        assert [(m["role"], m["author"]["kind"], m["delivery"]) for m in state["messages"]] == [
            ("user", "human", "delivered"),
            ("assistant", "agent", None),
        ]
        assert turns(state) == [("settled", "completed", None)]
        assert state["illegal"] == 0
        [turn] = w.backend.turns
        assert (turn.kind, turn.thread_id, turn.message_id) == ("message", "t_1", sent.json["messageId"])
        assert (turn.author, turn.parts) == ({"kind": "human", "id": "u_1"}, [text("Hi")])
        assert w.settled == [("t_1", turn.turn_id, "completed", None)]


@sync
async def test_the_log_is_numbered_without_gaps_and_stamped_by_the_server(world: Make) -> None:
    lie = {**says("x"), "seq": 99, "threadId": "t_other", "v": 7, "at": "1999-01-01T00:00:00Z", "runId": "r_1"}
    async with world(lie) as w:
        await w.say()
        log = await w.log()
        assert [e["seq"] for e in log] == list(range(1, len(log) + 1))
        assert {(e["v"], e["threadId"], e["at"]) for e in log} == {(1, "t_1", "2025-11-15T09:46:40.000Z")}
        assert log[4]["runId"] == "r_1"


@sync
async def test_a_message_sent_during_a_turn_waits_for_it(world: Make) -> None:
    async with world() as w:
        gate = asyncio.Event()
        w.backend.events = (lambda turn: _after(gate), says("one"))
        await w.say("first", settle=False)
        await until(lambda: w.backend.turns)
        second = await w.say("second", settle=False)
        assert second.json["delivery"] == "queued"
        w.backend.events = (says("two", "a_2"),)
        gate.set()
        await w.chat.idle()
        assert [t.parts[0]["text"] for t in w.backend.turns] == ["first", "second"]
        assert turns(await w.state()) == [("settled", "completed", None)] * 2


async def _after(gate: asyncio.Event) -> None:
    await gate.wait()


@sync
async def test_the_queue_has_a_length(world: Make) -> None:
    async with world(wait_here, config={"limits": {"queue_length": 2}}) as w:
        await w.say(settle=False)
        assert [(await w.say(str(n), settle=False)).status for n in range(3)] == [201, 201, 429]
        assert (await w.say("again", settle=False)).error == (429, "queue.full")


@sync
async def test_a_queued_message_can_be_taken_back_by_its_author(world: Make) -> None:
    async with world(wait_here) as w:
        first = (await w.say(settle=False)).json["messageId"]
        queued = (await w.say("two", settle=False)).json["messageId"]
        path = "/fancy-chat/threads/t_1/queue"
        assert (await w.http("DELETE", f"{path}/{queued}", user="u_2")).error == (403, "message.author")
        assert (await w.http("DELETE", f"{path}/m_none")).error == (404, "message.unknown")
        assert (await w.http("DELETE", f"{path}/{first}")).error == (409, "delivery.illegal")
        done = await w.http("DELETE", f"{path}/{queued}")
        assert (done.status, done.json["delivery"], done.json["messageId"]) == (200, "unsent", queued)
        assert (await w.http("DELETE", f"{path}/{queued}")).error == (409, "delivery.illegal")


@sync
async def test_a_failed_turn_is_retried_with_what_was_sent(world: Make) -> None:
    def broken(turn: Any) -> None:
        raise RuntimeError("the key sk-secret was refused")

    async with world(broken) as w:
        await w.say("Hi")
        [turn] = (await w.state())["turns"]
        assert (turn["outcome"], turn["reason"]) == ("failed", "backend.error")
        w.backend.events = (says("ok"),)
        path = f"/fancy-chat/threads/t_1/turns/{turn['turnId']}/retry"
        again = await w.http("POST", path)
        await w.chat.idle()
        assert (again.status, again.json["delivery"]) == (201, "sent")
        assert w.backend.turns[1].parts == [text("Hi")]
        done = (await w.state())["turns"][1]["turnId"]
        assert (await w.http("POST", f"/fancy-chat/threads/t_1/turns/{done}/retry")).error == (409, "turn.state")
        assert (await w.http("POST", "/fancy-chat/threads/t_1/turns/u_none/retry")).error == (404, "turn.unknown")


@sync
async def test_a_turn_no_message_started_cannot_be_retried(world: Make) -> None:
    async with world() as w:
        await w.chat.append("t_1", {"type": "turn.started", "data": {"turnId": "u_1"}})
        await w.chat.append("t_1", {"type": "turn.settled", "data": {"turnId": "u_1", "action": "fail"}})
        assert (await w.http("POST", "/fancy-chat/threads/t_1/turns/u_1/retry")).error == (422, "turn.no-message")


@sync
async def test_streamed_parts_grow_in_the_state(world: Make) -> None:
    script = (
        says("", parts=[]),
        {"type": "part.started", "data": {"messageId": "a_1", "part": text("Rea")}},
        {"type": "part.delta", "data": {"messageId": "a_1", "partId": "p", "text": "dy"}},
        {"type": "part.completed", "data": {"messageId": "a_1", "partId": "p"}},
    )
    async with world(*script) as w:
        await w.say()
        message = (await w.state())["messages"][1]
        assert (message["parts"], message["open"]) == ([text("Ready")], [])


@sync
async def test_a_turn_that_takes_too_long_is_failed(world: Make) -> None:
    async with world(wait_here, config={"turn": {"timeout_ms": 30}}) as w:
        await w.say()
        assert turns(await w.state()) == [("settled", "failed", "backend.timeout")]
        assert w.backend.closed == 1


# --------------------------------------------------------- approvals, questions


@sync
async def test_an_approval_parks_the_turn_and_a_yes_resumes_it(world: Make) -> None:
    async with world(approval(), PARK) as w:
        await w.say()
        assert (await w.types())[-2:] == ["approval.requested", "turn.transition:park"]
        decided = await w.decide("yes", note="ok")
        assert decided.status == 200
        record = decided.json["approval"]
        assert (record["state"], record["decision"], record["optionId"], record["note"]) == (
            "approved",
            "approve",
            "yes",
            "ok",
        )
        assert record["decidedBy"] == {"kind": "human", "id": "u_1"}
        resumed = w.backend.turns[1]
        assert (resumed.kind, resumed.approval, resumed.question) == ("resume", record, None)
        assert resumed.approvals == [record]
        assert turns(await w.state()) == [("settled", "completed", None)]


@sync
async def test_a_no_resumes_the_turn_as_rejected(world: Make) -> None:
    async with world(approval(), PARK) as w:
        await w.say()
        assert (await w.decide("no")).json["approval"]["state"] == "rejected"
        assert w.backend.turns[1].approvals[0]["decision"] == "reject"


@sync
async def test_a_turn_that_asked_twice_resumes_when_both_are_decided(world: Make) -> None:
    async with world(approval(), question(), PARK) as w:
        await w.say()
        await w.decide()
        assert len(w.backend.turns) == 1
        answer = {"values": {"when": "now"}, "notes": {"when": "please"}}
        done = await w.http("POST", "/fancy-chat/questions/q_1/answer", answer)
        await w.chat.idle()
        assert (done.status, done.json["question"]["state"], done.json["question"]["values"]) == (
            200,
            "answered",
            {"when": "now"},
        )
        resumed = w.backend.turns[1]
        assert [a["approvalId"] for a in resumed.approvals] == ["ap_1"]
        assert [q["questionId"] for q in resumed.questions] == ["q_1"]
        assert (resumed.approval, resumed.question["questionId"]) == (None, "q_1")
        assert len(w.backend.turns) == 2


@sync
async def test_an_answer_must_be_complete_and_offered(world: Make) -> None:
    async with world(question(), PARK) as w:
        await w.say()
        path = "/fancy-chat/questions/q_1/answer"
        assert (await w.http("POST", path, {"values": {}})).error == (422, "question.required")
        assert (await w.http("POST", path, {"values": {"when": "never"}})).error == (422, "question.option")
        assert (await w.http("POST", path, {"values": {"who": "x"}})).error == (422, "question.field")
        assert (await w.http("POST", path, {"values": {"when": 1}})).error == (422, "question.value")
        assert (await w.http("POST", "/fancy-chat/questions/q_none/answer")).error == (404, "question.unknown")
        assert (await w.http("POST", path, {"values": {"when": "now"}})).status == 200
        assert (await w.http("POST", path, {"values": {"when": "now"}})).error == (409, "question.state")


class Mailer:
    def __init__(self, result: Any = None) -> None:
        self.applied: list[tuple[Any, ...]] = []
        self.result = result if result is not None else {"ok": True}

    def preview(self, proposal: dict[str, Any]) -> list[dict[str, Any]]:
        return [text(f"To {proposal.get('to')}")]

    async def apply(self, approval: dict[str, Any], decision: str, edited: Any) -> Any:
        self.applied.append((approval["approvalId"], approval["state"], decision, edited))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


MAIL = approval(
    stagedWrite="mail",
    proposal={"to": "ann"},
    preview=[text("a lie")],
    options=[
        {"id": "yes", "kind": "allow-once", "label": "Yes"},
        {"id": "change", "kind": "edit", "label": "Edit"},
        {"id": "no", "kind": "reject-once", "label": "No"},
    ],
)


@sync
async def test_an_approved_change_is_made_once_and_the_agent_told(world: Make) -> None:
    mailer = Mailer()
    async with world(MAIL, PARK, staged_writes={"mail": mailer}) as w:
        await w.say()
        assert (await w.state())["approvals"][0]["preview"] == [text("To ann")]
        assert (await w.decide("change", edited={"to": "bob"})).json["approval"]["state"] == "applied"
        assert mailer.applied == [("ap_1", "edited", "edit", {"to": "bob"})]
        assert w.backend.turns[1].approval["state"] == "applied"
        assert (await w.types())[6:9] == ["approval.decided", "approval.applied", "turn.transition:resume"]


@sync
async def test_a_rejected_change_is_not_made(world: Make) -> None:
    mailer = Mailer()
    async with world(MAIL, PARK, staged_writes={"mail": mailer}) as w:
        await w.say()
        await w.decide("no")
        assert mailer.applied == []
        assert w.backend.turns[1].approval["state"] == "rejected"


@pytest.mark.parametrize(
    ("result", "error"),
    [
        ({"ok": False, "error": "mail.bounced"}, "mail.bounced"),
        ({"ok": 1}, "apply.failed"),
        (None, None),
        ("nonsense", "apply.failed"),
        (RuntimeError("password=hunter2"), "apply.exception"),
    ],
)
@sync
async def test_a_change_that_fails_says_so(world: Make, result: Any, error: str | None) -> None:
    async with world(MAIL, PARK, staged_writes={"mail": Mailer(result)}) as w:
        await w.say()
        record = (await w.decide()).json["approval"]
        assert (record["state"], record["error"]) == ("applied" if error is None else "apply-failed", error)
        assert w.backend.turns[1].approval["error"] == error


@sync
async def test_a_change_nobody_can_make_fails_at_once_and_the_agent_is_told(world: Make) -> None:
    async with world(MAIL, PARK) as w:
        await w.say()
        record = (await w.decide()).json["approval"]
        assert (record["state"], record["error"]) == ("apply-failed", "apply.unregistered")
        assert [turn.kind for turn in w.backend.turns] == ["message", "resume"]
        assert w.backend.turns[1].approvals[0]["state"] == "apply-failed"


@sync
async def test_a_turn_waits_for_a_change_still_being_made(world: Make) -> None:
    release = asyncio.Event()

    class Slow(Mailer):
        async def apply(self, approval: dict[str, Any], decision: str, edited: Any) -> Any:
            await release.wait()
            return {"ok": True}

    async with world(MAIL, approval("ap_2"), PARK, staged_writes={"mail": Slow()}) as w:
        await w.say()
        first = asyncio.create_task(w.http("POST", "/fancy-chat/approvals/ap_1/decision", {"optionId": "yes"}))
        await until(lambda: _state_of(w, "ap_1", "approved"))
        await w.http("POST", "/fancy-chat/approvals/ap_2/decision", {"optionId": "yes"})
        assert len(w.backend.turns) == 1
        release.set()
        await first
        await w.chat.idle()
        assert [a["state"] for a in w.backend.turns[1].approvals] == ["applied", "approved"]


async def _state_of(w: World, approval_id: str, state: str) -> bool:
    return any(a["approvalId"] == approval_id and a["state"] == state for a in (await w.state())["approvals"])


@sync
async def test_the_requests_are_shown_only_when_the_run_is_over(world: Make) -> None:
    seen: list[Any] = []
    async with world() as w:

        async def look(turn: Any) -> None:
            seen.append((await w.state())["approvals"])
            seen.append(w.backend.closed)

        w.chat._hooks["on_parking"] = lambda thread, turn, ids: seen.append((thread, ids, w.backend.closed))
        w.backend.events = (approval(), question(), PARK, look, says("too late", "late"))
        await w.say()
        assert seen == [[], 0, ("t_1", ["ap_1", "q_1"], 1)]
        assert await w.refusals() == ["turn.parked"]
        assert (await w.state())["turns"][0]["state"] == "awaiting-human"


@sync
async def test_a_run_that_does_not_park_never_shows_what_it_asked(world: Make) -> None:
    async with world(approval(), question()) as w:
        await w.say()
        state = await w.state()
        assert (state["approvals"], state["questions"]) == ([], [])
        assert await w.refusals() == ["approval.unparked", "question.unparked"]
        assert (await w.decide()).error == (404, "approval.unknown")


@sync
async def test_a_failing_parking_hook_fails_the_turn_and_shows_nothing(world: Make) -> None:
    def broken(*_: Any) -> None:
        raise RuntimeError("no disk")

    async with world(approval(), PARK, on_parking=broken) as w:
        await w.say()
        state = await w.state()
        assert (turns(state), state["approvals"]) == ([("settled", "failed", "backend.error")], [])


@sync
async def test_a_decision_made_while_the_run_goes_on_resumes_it_once_it_parks(world: Make) -> None:
    async with world() as w:

        async def host_asks(turn: Any) -> None:
            await w.chat.append("t_1", approval("ap_host"))
            assert (await w.http("POST", "/fancy-chat/approvals/ap_host/decision", {"optionId": "yes"})).status == 200

        w.backend.events = (host_asks, PARK)
        w.backend.resume = (PARK,)
        await w.say()
        assert [t.kind for t in w.backend.turns] == ["message", "resume"]
        assert w.backend.turns[1].approval["approvalId"] == "ap_host"
        # Parked again on nothing new: it waits, and is not resumed for the old decision.
        assert (await w.state())["turns"][0]["state"] == "awaiting-human"


# ------------------------------------------------------------------ cancelling


@sync
async def test_a_stop_and_an_interrupt(world: Make) -> None:
    for mode, outcome in (("stop", "cancelled"), ("interrupt", "interrupted")):
        async with World(backend=Script(wait_here)) as w:
            await w.say(settle=False)
            await until(lambda w=w: w.backend.turns)
            done = await w.http("POST", "/fancy-chat/threads/t_1/cancel", {"mode": mode})
            assert (done.status, done.json) == (200, {"outcome": "ok"})
            assert turns(await w.state()) == [("settled", outcome, None)]
            [(thread, _, asked, wait)] = w.backend.cancels
            assert (thread, asked, wait) == ("t_1", mode, 2000)


@sync
async def test_cancel_says_when_there_is_nothing_to_cancel(world: Make) -> None:
    async with world() as w:
        path = "/fancy-chat/threads/t_1/cancel"
        assert (await w.http("POST", path)).json == {"outcome": "no-turn"}
        await w.say()
        assert (await w.http("POST", path)).json == {"outcome": "not-running"}
        assert (await w.http("POST", path, {"mode": "explode"})).error == (422, "cancel.mode")


@sync
async def test_a_stop_counts_when_the_backend_cannot_cancel(world: Make) -> None:
    gate = asyncio.Event()
    async with world(backend=Script(lambda turn: _after(gate), says("late"), cancel=None)) as w:
        await w.say("one", settle=False)
        await until(lambda: w.backend.turns)
        assert (await w.http("POST", "/fancy-chat/threads/t_1/cancel")).json == {"outcome": "unsupported"}
        assert (await w.state())["turns"][0]["state"] == "cancelling"
        assert (await w.say("two", settle=False)).json["delivery"] == "queued"
        w.backend.events = ()
        gate.set()
        await w.chat.idle()
        state = await w.state()
        assert turns(state) == [("settled", "cancelled", None), ("settled", "completed", None)]
        assert [m["role"] for m in state["messages"]] == ["user", "user"]
        assert w.backend.cancels == []


@pytest.mark.parametrize("answer", ["uncertain", "not-running", "no-turn", "refused"])
@sync
async def test_only_a_confirmed_stop_ends_a_run_at_once(world: Make, answer: str) -> None:
    async with world(backend=Script(wait_here, cancel=answer)) as w:
        await w.say(settle=False)
        await until(lambda: w.backend.turns)
        for mode in ("interrupt", "stop"):
            asked = await w.http("POST", "/fancy-chat/threads/t_1/cancel", {"mode": mode})
            assert asked.json == {"outcome": answer}
            assert (await w.state())["turns"][0]["state"] == "cancelling"
        # How it was stopped first is how it ends.
        w.backend.outcome = "ok"
        await w.http("POST", "/fancy-chat/threads/t_1/cancel", {"mode": "stop"})
        assert turns(await w.state()) == [("settled", "interrupted", None)]
        assert (await w.types()).count("turn.transition:cancel") == 1


@sync
async def test_a_turn_stopped_before_its_job_ran_ends_and_never_runs(world: Make) -> None:
    jobs: list[Any] = []
    async with world(backend=Script(says("ok"), cancel="uncertain"), dispatch=jobs.append) as w:
        await w.say("one")
        await w.say("two")
        assert (await w.http("POST", "/fancy-chat/threads/t_1/cancel")).json == {"outcome": "uncertain"}
        for job in jobs:
            await w.chat.run_job(job)
        state = await w.state()
        assert turns(state) == [("settled", "cancelled", None), ("settled", "completed", None)]
        assert [turn.parts for turn in w.backend.turns] == [[text("two")]]


@sync
async def test_a_waiting_message_whose_turn_was_stopped_before_it_began_is_dropped(world: Make) -> None:
    jobs: list[Any] = []
    async with world(backend=Script(says("ok"), cancel="uncertain"), dispatch=jobs.append) as w:
        await w.say("one")
        await w.say("two")
        await w.chat.run_job(jobs[0])
        # "two" has its turn now, and the job for it has not run.
        assert (await w.state())["messages"][1]["delivery"] == "queued"
        await w.http("POST", "/fancy-chat/threads/t_1/cancel")
        assert (await w.state())["messages"][1]["delivery"] == "dropped"
        for job in jobs:
            await w.chat.run_job(job)
        assert [turn.parts for turn in w.backend.turns] == [[text("one")]]


@sync
async def test_a_resumed_turn_stopped_before_its_job_ran_ends_and_never_runs(world: Make) -> None:
    jobs: list[Any] = []
    async with world(backend=Script(approval(), PARK, cancel="uncertain"), dispatch=jobs.append) as w:
        await w.say()
        await w.chat.run_job(jobs[0])
        await w.decide()
        assert (await w.state())["turns"][0]["state"] == "running"
        await w.http("POST", "/fancy-chat/threads/t_1/cancel")
        assert turns(await w.state()) == [("settled", "cancelled", None)]
        await w.chat.run_job(jobs[1])
        assert len(w.backend.turns) == 1


@sync
async def test_a_resumed_turn_that_runs_is_not_ended_under_its_run(world: Make) -> None:
    async with world(backend=Script(approval(), PARK, resume=(wait_here,), cancel="uncertain")) as w:
        await w.say()
        await w.decide_now()
        await until(lambda: len(w.backend.turns) == 2)
        await w.http("POST", "/fancy-chat/threads/t_1/cancel")
        assert (await w.state())["turns"][0]["state"] == "cancelling"


@sync
async def test_cancelling_a_parked_turn_withdraws_what_it_asked(world: Make) -> None:
    async with world(approval(), PARK, backend=None) as w:
        w.backend.outcome = "not-running"
        await w.say()
        assert (await w.http("POST", "/fancy-chat/threads/t_1/cancel")).json == {"outcome": "not-running"}
        state = await w.state()
        assert (state["approvals"][0]["state"], turns(state)) == ("withdrawn", [("settled", "cancelled", None)])
        assert (await w.decide()).error == (409, "approval.state")


@pytest.mark.parametrize("answer", ["uncertain", "nonsense", RuntimeError("x")])
@sync
async def test_an_uncertain_stop_settles_when_the_run_ends(world: Make, answer: Any) -> None:
    async with world() as w:
        gate = asyncio.Event()

        async def cancel(*_: Any) -> str:
            if isinstance(answer, Exception):
                raise answer
            return str(answer)

        w.backend.cancel = cancel
        w.backend.events = (lambda turn: _after(gate), says("late", "late"))
        await w.say(settle=False)
        await until(lambda: w.backend.turns)
        done = await w.http("POST", "/fancy-chat/threads/t_1/cancel", {"mode": "interrupt"})
        assert done.json == {"outcome": "uncertain"}
        assert (await w.state())["turns"][0]["state"] == "cancelling"
        gate.set()
        await w.chat.idle()
        state = await w.state()
        assert turns(state) == [("settled", "interrupted", None)]
        assert [m["id"] for m in state["messages"]][1:] == []


@sync
async def test_what_waited_runs_after_a_stop(world: Make) -> None:
    async with world(wait_here) as w:
        await w.say("one", settle=False)
        await until(lambda: w.backend.turns)
        await w.say("two", settle=False)
        w.backend.events = (says("ok"),)
        await w.http("POST", "/fancy-chat/threads/t_1/cancel")
        await until(lambda: len(w.backend.turns) == 2)
        assert w.backend.turns[1].parts == [text("two")]


# ------------------------------------------------------------- edit and resend


@sync
async def test_an_edit_branches_and_keeps_the_old_answer(world: Make) -> None:
    async with world() as w:
        first = (await w.say("Hi")).json["messageId"]
        w.backend.events = (says("Hello again.", "a_2"),)
        second = await w.say("Hello", supersedes=first)
        assert second.status == 201
        state = await w.state()
        assert [m["superseded"] for m in state["messages"]] == [True, False, False, False]
        assert not any(m["retracted"] for m in state["messages"])
        assert state["branches"] == [{"supersededId": first, "byId": second.json["messageId"], "rowIds": ["a_1"]}]


@sync
async def test_only_your_own_message_can_be_edited(world: Make) -> None:
    async with world() as w:
        first = (await w.say("Hi")).json["messageId"]
        path, parts = "/fancy-chat/threads/t_1/messages", [text("x")]
        for target, user in ((first, "u_2"), ("a_1", "u_1"), ("m_none", "u_1"), (["x"], "u_1"), (False, "u_1")):
            refused = await w.http("POST", path, {"parts": parts, "supersedes": target}, user=user)
            assert refused.error == (422, "message.supersedes")


@sync
async def test_truncate_removes_what_followed_and_stops_it(world: Make) -> None:
    truncate = {"edit_resend": {"policy": "truncate"}}
    async with world(says("one"), approval(), PARK, config=truncate) as w:
        first = (await w.say("A")).json["messageId"]
        queued = (await w.say("B")).json["messageId"]
        w.backend.events = (says("ok", "a_2"),)
        again = await w.say("A2", supersedes=first)
        assert again.json["delivery"] == "sent"
        state = await w.state()
        assert [(m["id"], m["retracted"]) for m in state["messages"]][:3] == [
            (first, False),
            ("a_1", True),
            (queued, True),
        ]
        assert state["approvals"][0]["state"] == "withdrawn"
        assert turns(state) == [("settled", "cancelled", None), ("settled", "completed", None)]
        assert [t.parts[0]["text"] for t in w.backend.turns] == ["A", "A2"]
        assert state["illegal"] == 0


@sync
async def test_truncate_stops_a_running_turn_first(world: Make) -> None:
    async with world(wait_here, config={"edit_resend": {"policy": "truncate"}}) as w:
        first = (await w.say("A", settle=False)).json["messageId"]
        await until(lambda: w.backend.turns)
        w.backend.events = (says("ok"),)
        again = await w.say("A2", supersedes=first, settle=False)
        assert again.json["delivery"] == "sent"
        await until(lambda: len(w.backend.turns) == 2)
        await until(lambda: _completed(w))
        assert turns(await w.state())[0] == ("settled", "cancelled", None)


async def _completed(w: World) -> bool:
    return (await w.state())["turns"][-1]["outcome"] == "completed"


@pytest.mark.parametrize("policy", ["branch", "truncate"])
@sync
async def test_a_message_replaced_while_it_waited_never_reaches_the_agent(world: Make, policy: str) -> None:
    async with world(config={"edit_resend": {"policy": policy}}) as w:
        gate = asyncio.Event()
        w.backend.events = (lambda turn: _after(gate),)
        await w.say("A", settle=False)
        await until(lambda: w.backend.turns)
        wrong = (await w.say("B", settle=False)).json["messageId"]
        await w.say("C", settle=False, supersedes=wrong)
        gate.set()
        await w.chat.idle()
        assert [t.parts[0]["text"] for t in w.backend.turns] == ["A", "C"]
        state = await w.state()
        assert next(m for m in state["messages"] if m["id"] == wrong)["delivery"] == "dropped"
        assert turns(state) == [("settled", "completed", None)] * 2


@sync
async def test_a_message_retracted_while_it_waited_never_reaches_the_agent(world: Make) -> None:
    async with world() as w:
        gate = asyncio.Event()
        w.backend.events = (lambda turn: _after(gate),)
        await w.say("A", settle=False)
        await until(lambda: w.backend.turns)
        queued = (await w.say("B", settle=False)).json["messageId"]
        await w.chat.append("t_1", {"type": "message.retracted", "data": {"messageId": queued}})
        gate.set()
        await w.chat.idle()
        assert len(w.backend.turns) == 1


# --------------------------------------------------------------- typed approval

TYPED = {"typed_approval": {"enabled": True, "phrases": {"en": {"approve": ["approve"], "reject": ["reject"]}}}}


@sync
async def test_a_typed_phrase_is_the_decision_and_never_reaches_the_agent(world: Make) -> None:
    async with world(approval(), PARK, config=TYPED) as w:
        await w.say("go")
        typed = await w.say("Approve.")
        assert typed.status == 201
        assert (typed.json["delivery"], typed.json["typedDecision"]) == (
            "decided",
            {"approvalId": "ap_1", "optionId": "yes", "decision": "approve", "state": "approved"},
        )
        log = await w.log()
        assert log[typed.json["seq"] - 1]["data"]["message"]["id"] == typed.json["messageId"]
        assert [t.kind for t in w.backend.turns] == ["message", "resume"]
        state = await w.state()
        assert (state["messages"][1]["delivery"], state["illegal"]) == ("decided", 0)


@pytest.mark.parametrize(
    ("words", "config"),
    [("Approve it please", TYPED), ("approve", None)],
)
@sync
async def test_anything_else_is_a_message(world: Make, words: str, config: Any) -> None:
    async with world(approval(), PARK, config=config) as w:
        await w.say("go")
        assert (await w.say(words)).json["delivery"] == "queued"
        assert (await w.state())["approvals"][0]["state"] == "pending"


@sync
async def test_a_typed_phrase_with_two_parts_is_a_message(world: Make) -> None:
    async with world(approval(), PARK, config=TYPED) as w:
        await w.say("go")
        sent = await w.say(parts=[text("approve"), text("approve", "p2")])
        assert sent.json["delivery"] == "queued"


@sync
async def test_a_question_of_an_ended_turn_does_not_block_typing_and_takes_an_answer(world: Make) -> None:
    async with world(question(), PARK, config=TYPED) as w:
        await w.say("go")
        await w.http("POST", "/fancy-chat/threads/t_1/cancel")
        w.backend.events = (approval(), PARK)
        await w.say("again")
        assert (await w.say("approve")).json["delivery"] == "decided"
        # A late answer is kept, and nothing runs for it.
        late = {"values": {"when": "now"}}
        done = await w.http("POST", "/fancy-chat/questions/q_1/answer", late)
        assert (done.status, done.json["question"]["state"]) == (200, "answered")
        assert (await w.http("POST", "/fancy-chat/questions/q_1/answer", late)).error == (409, "question.state")
        await w.chat.idle()
        assert [turn.kind for turn in w.backend.turns] == ["message", "message", "resume"]


# ------------------------------------------------------------------------- undo


class Send:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.fail = False

    async def commit(self, action_id: str, thread_id: str) -> None:
        self._do("commit", thread_id)

    def revert(self, action_id: str, thread_id: str) -> None:
        self._do("revert", thread_id)

    def _do(self, what: str, thread_id: str) -> None:
        if self.fail:
            raise RuntimeError("smtp password")
        self.calls.append((what, thread_id))


@sync
async def test_an_action_is_taken_back_inside_its_window(world: Make) -> None:
    send = Send()
    async with world(undoables={"mail": send}) as w:
        action = await w.chat.open_undo("t_1", "mail", "Email sent")
        path = f"/fancy-chat/undo/{action}/revert"
        done = await w.http("POST", path)
        assert (done.status, done.json["undo"]["state"]) == (200, "reverted")
        assert done.json["undo"]["deadline"] == "2025-11-15T09:47:10.000Z"
        assert (await w.http("POST", path)).error == (409, "undo.state")
        w.time += 60000
        assert (await w.http("POST", path)).error == (409, "undo.state")
        assert await w.chat.commit_expired_undos() == 0
        assert send.calls == [("revert", "t_1")]


@sync
async def test_an_action_is_committed_once_when_its_window_closes(world: Make) -> None:
    send = Send()
    async with world(undoables={"mail": send}) as w:
        action = await w.chat.open_undo("t_1", "mail", "Email sent", 5000)
        w.time += 4999
        assert await w.chat.commit_expired_undos() == 0
        w.time += 1
        assert (await w.http("POST", f"/fancy-chat/undo/{action}/revert")).error == (409, "undo.expired")
        assert sum(await asyncio.gather(*(w.chat.commit_expired_undos() for _ in range(5)))) == 1
        assert send.calls == [("commit", "t_1")]
        assert (await w.state())["undos"][0]["state"] == "committed"


@sync
async def test_an_undo_that_fails_stays_open_and_says_little(world: Make) -> None:
    send = Send()
    async with world(undoables={"mail": send}) as w:
        action = await w.chat.open_undo("t_1", "mail", "Email sent")
        send.fail = True
        refused = await w.http("POST", f"/fancy-chat/undo/{action}/revert")
        assert refused.error == (500, "undo.revert")
        assert b"smtp" not in refused.body
        w.time += 30000
        assert await w.chat.commit_expired_undos() == 0
        send.fail = False
        assert await w.chat.commit_expired_undos() == 1


@sync
async def test_an_undo_window_is_bounded_and_its_kind_known(world: Make) -> None:
    async with world(undoables={"mail": Send()}) as w:
        await w.chat.open_undo("t_1", "mail", "x", 10**9)
        assert (await w.state())["undos"][0]["deadline"] == "2025-11-15T09:56:40.000Z"
        with pytest.raises(ChatError, match=r"undo\.kind"):
            await w.chat.open_undo("t_1", "other", "x")
        assert (await w.http("POST", "/fancy-chat/undo/ud_none/revert")).error == (404, "undo.unknown")


# ------------------------------------------------------------------ quick replies


class Suggests(Script):
    def __init__(self, raw: Any, *events: Any) -> None:
        super().__init__(*(events or (says("Hello."),)))
        self.raw = raw
        self.asked: list[Any] = []

    def reply_mode(self, thread_id: str) -> str | None:
        return "chat"

    async def suggest_replies(self, request: Any) -> Any:
        self.asked.append(request)
        if isinstance(self.raw, Exception):
            raise self.raw
        return await self.raw() if callable(self.raw) else self.raw


SUGGEST = {"suggestions": {"enabled": True, "modes": ["chat"], "max_input_chars": 4}}


@sync
async def test_quick_replies_are_cleaned_and_shown(world: Make) -> None:
    async with world(
        backend=Suggests(["Thanks\u202e!", "approve", "Yes, approve.", 5, "x" * 200, "More"]), config=SUGGEST
    ) as w:
        await w.say("Hello there")
        assert [i["text"] for i in (await w.state())["suggestions"]["items"]] == ["Thanks!", "More"]
        [asked] = w.backend.asked
        assert (asked.user_message, asked.agent_reply, asked.mode) == ("Hell", "Hell", "chat")


@pytest.mark.parametrize(
    "config",
    [
        None,
        {"suggestions": {"enabled": True, "modes": ["plan"]}},
        {"suggestions": {"enabled": False, "modes": ["chat"]}},
    ],
)
@sync
async def test_quick_replies_are_off_unless_asked_for_this_mode(world: Make, config: Any) -> None:
    async with world(backend=Suggests(["More"]), config=config) as w:
        await w.say()
        assert ((await w.state())["suggestions"], w.backend.asked) == (None, [])


@sync
async def test_quick_replies_that_fail_or_come_late_change_nothing(world: Make) -> None:
    async with world(backend=Suggests(RuntimeError("no model")), config=SUGGEST) as w:
        await w.say()
        assert (await w.state())["suggestions"] is None
        assert len(w.errors) == 1
        release = asyncio.Event()

        async def slow() -> list[str]:
            await release.wait()
            return ["More"]

        w.backend.raw = slow
        w.backend.events = (says("Again.", "a_2"),)
        await w.say("two", settle=False)
        await until(lambda: len(w.backend.asked) == 2)
        w.backend.events = (wait_here,)
        await w.say("three", settle=False)
        release.set()
        await until(lambda: w.chat._work and len(w.chat._work) == 1)
        assert (await w.state())["suggestions"] is None


# -------------------------------------------------------------------- upkeep


@sync
async def test_a_silent_turn_is_reaped_and_the_next_message_runs(world: Make) -> None:
    async with world(wait_here) as w:
        await w.say(settle=False)
        await until(lambda: w.backend.turns)
        await w.say("next", settle=False)
        w.time += 599_999
        assert await w.chat.reap() == 0
        w.time += 1
        w.backend.events = (says("ok"),)
        assert await w.chat.reap() == 1
        await w.chat.idle()
        assert turns(await w.state()) == [("settled", "failed", "stalled"), ("settled", "completed", None)]
        assert w.backend.closed == 2


@sync
async def test_a_parked_turn_waits_unless_told_otherwise(world: Make) -> None:
    async with world(approval(), PARK) as w:
        await w.say()
        w.time += 10**9
        assert await w.chat.reap() == 0
        w.chat.config["reaper"]["include_parked"] = True
        assert await w.chat.reap() == 1
        state = await w.state()
        assert (state["approvals"][0]["state"], turns(state)) == ("withdrawn", [("settled", "failed", "stalled")])


@sync
async def test_a_decided_turn_whose_resume_was_lost_is_reaped(world: Make) -> None:
    async with world(MAIL, PARK, staged_writes={"mail": Mailer()}) as w:
        await w.say()
        # Decided by a process that died before it made the change.
        decided = {"approvalId": "ap_1", "decision": "approve", "decidedBy": {"kind": "human", "id": "u_1"}}
        await w.chat.append(
            "t_1", {"type": "approval.decided", "actor": {"kind": "human", "id": "u_1"}, "data": decided}
        )
        assert await w.chat.reap() == 0
        w.time += 600_000
        assert await w.chat.reap() == 1


@sync
async def test_a_change_that_was_lost_is_not_waited_for_beside_an_open_approval(world: Make) -> None:
    async with world(MAIL, approval("ap_2"), PARK, staged_writes={"mail": Mailer()}) as w:
        await w.say()
        decided = {"approvalId": "ap_1", "decision": "approve", "decidedBy": {"kind": "human", "id": "u_1"}}
        await w.chat.append(
            "t_1", {"type": "approval.decided", "actor": {"kind": "human", "id": "u_1"}, "data": decided}
        )
        w.time += 600_000
        assert await w.chat.reap() == 1
        assert [a["state"] for a in (await w.state())["approvals"]] == ["approved", "withdrawn"]


@sync
async def test_a_message_the_host_queued_and_took_back_is_passed_over(world: Make) -> None:
    async with world() as w:
        human = {"kind": "human", "id": "u_1"}
        message = {"id": "m_old", "role": "user", "parts": [text("old")], "delivery": "queued"}
        await w.chat.append("t_1", {"type": "message.created", "actor": human, "data": {"message": message}})
        await w.chat.append("t_1", {"type": "message.retracted", "data": {"messageId": "m_old"}})
        assert (await w.say("new")).json["delivery"] == "sent"
        assert [turn.parts for turn in w.backend.turns] == [[text("new")]]


@sync
async def test_upkeep_runs_until_it_is_stopped(world: Make) -> None:
    send = Send()
    async with world(undoables={"mail": send}) as w:
        await w.chat.open_undo("t_1", "mail", "x", 1)
        w.time += 1
        task = asyncio.create_task(w.chat.maintain(5))
        await until(lambda: send.calls)
        task.cancel()
        await asyncio.wait([task])


@sync
async def test_a_stopping_server_fails_what_it_was_running(world: Make, tmp_path: Any) -> None:
    w = world(wait_here)
    closed: list[Any] = []

    async def close() -> None:
        closed.append(turns(await w.state()))

    async with w:
        await w.say(settle=False)
        await until(lambda: w.backend.turns)
        await w.say("queued", settle=False)
        real = w.chat.store.close

        async def both() -> None:
            await close()
            await real()

        w.chat.store.close = both  # type: ignore[method-assign]
    assert closed == [[("settled", "failed", "server.stopped")]]


@sync
async def test_what_was_queued_before_a_restart_goes_first(world: Make) -> None:
    async with world() as w:
        for name in ("m_1", "m_2"):
            message = {"id": name, "role": "user", "parts": [text(name)], "delivery": "queued"}
            await w.chat.append(
                "t_1",
                {"type": "message.created", "actor": {"kind": "human", "id": "u_1"}, "data": {"message": message}},
            )
        assert (await w.say("new")).json["delivery"] == "queued"
        assert [t.parts[0]["text"] for t in w.backend.turns] == ["m_1", "m_2", "new"]


# ------------------------------------------------------------ a queue of the host's


@sync
async def test_a_host_queue_gets_a_job_that_names_the_turn_and_runs_it_once(world: Make) -> None:
    jobs: list[Any] = []
    async with world(approval(), PARK, dispatch=jobs.append) as w:
        await w.say("hi")
        [job] = jobs
        assert set(job) == {"type", "threadId", "turnId", "seq"}
        await asyncio.gather(w.chat.run_job(job), w.chat.run_job(job))
        assert len(w.backend.turns) == 1
        await w.decide()
        assert (jobs[1]["type"], jobs[1]["recordId"]) == ("resume", "ap_1")
        await asyncio.gather(w.chat.run_job(jobs[1]), w.chat.run_job(jobs[1]))
        await w.chat.run_job(jobs[1])
        assert len(w.backend.turns) == 2
        assert turns(await w.state()) == [("settled", "completed", None)]


@sync
async def test_a_queue_that_is_down_fails_the_turn(world: Make) -> None:
    def down(job: Any) -> None:
        raise OSError("redis://user:pw@queue")

    async with world(dispatch=down) as w:
        assert (await w.say()).status == 201
        assert turns(await w.state()) == [("settled", "failed", "dispatch.error")]


@sync
async def test_stopping_a_worker_stops_its_run(world: Make) -> None:
    jobs: list[Any] = []
    async with world(wait_here, dispatch=jobs.append) as w:
        await w.say()
        worker = asyncio.create_task(w.chat.run_job(jobs[0]))
        await until(lambda: w.backend.turns)
        worker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await worker
        assert turns(await w.state()) == [("settled", "failed", "server.stopped")]


@sync
async def test_the_nudge_names_the_thread_and_its_seq_and_may_fail(world: Make) -> None:
    seen: list[Any] = []

    def nudge(thread_id: str, seq: int) -> None:
        seen.append((thread_id, seq))
        raise RuntimeError("socket down")

    async with world(nudge=nudge) as w:
        assert (await w.say()).status == 201
        assert seen[-1] == ("t_1", 6)


# -------------------------------------------------------------------- the reads


@sync
async def test_snapshot_now_and_then(world: Make) -> None:
    async with world() as w:
        await w.say()
        now = await w.http("GET", "/fancy-chat/threads/t_1/snapshot")
        assert (now.json["seq"], now.json["snapshot"]["lastSeq"]) == (6, 6)
        assert now.json["capabilities"] == {"steering": False, "cancel": True, "approvals": True}
        then = await w.http("GET", "/fancy-chat/threads/t_1/snapshot?at=2")
        assert (then.json["seq"], then.json["snapshot"]["turns"][0]["state"]) == (2, "pending")
        assert (await w.http("GET", "/fancy-chat/threads/t_1/snapshot?at=7")).error == (422, "snapshot.at")
        assert (await w.http("GET", "/fancy-chat/threads/t_1/snapshot?at=-1")).error == (410, "snapshot.gone")
        empty = await w.http("GET", "/fancy-chat/threads/t_new/snapshot")
        assert (empty.status, empty.json["seq"]) == (200, 0)


@sync
async def test_an_old_cursor_gets_a_reset_that_lands_on_the_same_state(world: Make) -> None:
    from fancy_chat import project_thread

    async with world(config={"retention": {"events": 10}}) as w:
        for n in range(6):
            w.backend.events = (says("x", f"a_{n}"),)
            await w.say(str(n))
        page = (await w.http("GET", "/fancy-chat/threads/t_1/events/poll?after=1&wait=0")).json
        assert page["events"][0]["type"] == "thread.reset"
        assert page["next"] == 36
        assert project_thread(page["events"]).state == await w.state()
        floor = page["events"][0]["seq"]
        assert floor > 20
        assert [e["seq"] for e in page["events"][1:]] == list(range(floor + 1, 37))
        assert (await w.http("GET", f"/fancy-chat/threads/t_1/snapshot?at={floor - 1}")).error == (410, "snapshot.gone")
        assert (await w.http("GET", f"/fancy-chat/threads/t_1/snapshot?at={floor}")).json["seq"] == floor
        kept = (await w.http("GET", f"/fancy-chat/threads/t_1/events/poll?after={floor}&wait=0")).json
        assert kept["events"][0]["seq"] == floor + 1


@sync
async def test_a_poll_waits_for_news_and_is_paged(world: Make) -> None:
    async with world(config={"poll": {"limit": 4, "interval_ms": 10_000}}) as w:
        path = "/fancy-chat/threads/t_1/events/poll"
        empty = await w.http("GET", f"{path}?after=3&wait=0")
        assert empty.json == {"events": [], "next": 3}
        waiting = asyncio.create_task(w.http("GET", f"{path}?after=0&wait=9000"))
        await asyncio.sleep(0.05)
        assert not waiting.done()
        await w.say()
        assert (await waiting).json["events"][0]["seq"] == 1
        page = (await w.http("GET", f"{path}?after=0&wait=0")).json
        assert (len(page["events"]), page["next"]) == (4, 4)
        assert (await w.http("GET", f"{path}?after=4&wait=0")).json["next"] == 6


def frames(body: bytes) -> list[str]:
    return body.decode().split("\n\n")[:-1]


@sync
async def test_the_stream_replays_then_follows_then_ends(world: Make) -> None:
    async with world(config={"sse": {"max_duration_ms": 400, "heartbeat_ms": 100}}) as w:
        await w.say()
        stream = asyncio.create_task(w.http("GET", "/fancy-chat/threads/t_1/events?after=2"))
        await asyncio.sleep(0.05)
        await w.chat.append("t_1", {"type": "usage"})
        response = await stream
        assert response.status == 200
        assert response.headers["content-type"] == "text/event-stream"
        assert response.headers["cache-control"] == "no-cache, no-transform"
        assert response.headers["x-accel-buffering"] == "no"
        got = frames(response.body)
        assert got[0] == "retry: 2000"
        assert [f.split("\n")[0] for f in got if f.startswith("id:")] == [f"id: {n}" for n in range(3, 8)]
        assert all(f.split("\n")[1].startswith("data: {") for f in got if f.startswith("id:"))
        assert got.count(": heartbeat") in (2, 3)


@sync
async def test_the_browsers_cursor_wins_over_the_address(world: Make) -> None:
    async with world(config={"sse": {"max_duration_ms": 10}}) as w:
        await w.say()
        path = "/fancy-chat/threads/t_1/events?after=1"
        resumed = await w.http("GET", path, headers={"last-event-id": "5"})
        assert [f.split("\n")[0] for f in frames(resumed.body)] == ["retry: 2000", "id: 6"]
        # What is not a cursor is the start, as in PHP.
        nonsense = await w.http("GET", path, headers={"last-event-id": "five"})
        assert len(frames(nonsense.body)) == 7


@sync
async def test_the_clock_is_real_when_none_is_given() -> None:
    from fancy_chat import Chat

    assert Chat().now() > START
