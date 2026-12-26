"""Guards the mutation sweep found nothing else would miss."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

from fancy_chat import Chat, ChatError, MemoryStore, is_suggestion_text, match_typed_approval, project_thread
from fancy_chat.chat import _suggestion_texts
from fancy_chat.parts import check_attachment
from fancy_chat.wire import deeper_than, parse_ms
from support import PARK, START, Script, World, approval, file, question, says, sync, until, wait_here


@sync
async def test_a_refused_event_is_named_only_when_its_type_is_one() -> None:
    script = ({"type": "<b>nonsense</b>", "data": {}}, {"type": 5}, "words", {"type": "undo.opened", "data": {}})
    async with World(backend=Script(*script)) as w:
        await w.say()
        named = [e["data"]["type"] for e in await w.log() if e["type"] == "x-fancy-chat.refused"]
        assert named == [None, None, None, "undo.opened"]


@sync
async def test_a_turn_is_told_and_cancelled_with_its_own_records_only() -> None:
    script = (approval(), approval("ap_2"), question(), question("q_2"), PARK)
    async with World(backend=Script(*script)) as w:
        await w.say()
        await w.decide()
        now = {"values": {"when": "now"}}
        assert (await w.http("POST", "/fancy-chat/questions/q_1/answer", now)).status == 200
        # Two of four are done; stopping withdraws the one approval still open.
        assert (await w.http("POST", "/fancy-chat/threads/t_1/cancel")).json == {"outcome": "ok"}
        assert [a["state"] for a in (await w.state())["approvals"]] == ["approved", "withdrawn"]
        assert (await w.state())["illegal"] == 0

        w.backend.events = (approval("ap_3"), question("q_3"), question("q_4"), PARK)
        await w.say()
        for name in ("q_3", "q_4"):
            assert (await w.http("POST", f"/fancy-chat/questions/{name}/answer", now)).status == 200
        await w.decide(approval_id="ap_3")
        told = w.backend.turns[-1]
        assert [a["approvalId"] for a in told.approvals] == ["ap_3"]
        assert [q["questionId"] for q in told.questions] == ["q_3", "q_4"]


@sync
async def test_an_open_approval_of_no_turn_is_left_alone() -> None:
    async with World(backend=Script(wait_here)) as w:
        await w.chat.append("t_1", approval("ap_other"))
        await w.say(settle=False)
        await until(lambda: w.backend.turns)
        await w.http("POST", "/fancy-chat/threads/t_1/cancel")
        assert (await w.state())["approvals"][0]["state"] == "pending"


@sync
async def test_an_event_nested_too_deep_is_never_stored() -> None:
    deep: Any = 1
    for _ in range(80):
        deep = [deep]
    async with World() as w:
        with pytest.raises(ChatError, match=r"event\.data"):
            await w.chat.append("t_1", {"type": "x-app.deep", "data": {"v": deep}})
        assert await w.log() == []


@sync
async def test_a_log_keeps_everything_or_a_little_more_than_asked() -> None:
    for keep, kept in ((0, 40), (10, 11)):
        async with World(config={"retention": {"events": keep}}) as w:
            pruned: list[int] = []
            prune = w.chat.store.prune

            async def counted(thread_id: str, count: int, prune: Any = prune, pruned: Any = pruned) -> None:
                pruned.append(count)
                await prune(thread_id, count)

            w.chat.store.prune = counted  # type: ignore[method-assign]
            for number in range(40):
                await w.chat.append("t_1", {"type": "usage", "data": {"n": number}})
                left = len(await w.log())
                assert left <= kept
            # Folding the log on every event would cost more each time.
            assert len(pruned) == (15 if keep else 0)


@sync
async def test_a_thread_id_must_be_text() -> None:
    async with World() as w:
        for wrong in (5, None, ["t_1"]):
            with pytest.raises(ChatError, match=r"thread\.id"):
                await w.chat.append(wrong, {"type": "usage", "data": {}})  # type: ignore[arg-type]


@sync
async def test_an_empty_label_is_none() -> None:
    async with World(actor=lambda request: {"kind": "human", "id": "u_1", "label": ""}) as w:
        await w.say()
        assert (await w.state())["messages"][0]["author"] == {"kind": "human", "id": "u_1"}


@sync
async def test_readers_do_not_lose_each_others_wake_up() -> None:
    config = {"poll": {"interval_ms": 4000, "max_wait_ms": 4000, "wait_ms": 4000}}
    async with World(config=config) as w:
        path = "/fancy-chat/threads/t_1/events/poll?after=0"
        waiting = asyncio.create_task(w.http("GET", path))
        assert (await w.http("GET", f"{path}&wait=30")).json["events"] == []
        started = time.monotonic()
        for number in range(3):
            await w.chat.append("t_1", {"type": "usage", "data": {"n": number}})
        assert (await waiting).json["events"] != []
        assert time.monotonic() - started < 2
        assert w.chat._watchers == {}


@sync
async def test_two_changes_before_a_reader_wakes() -> None:
    async with World() as w:
        reader: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        w.chat._watchers["t_1"] = {reader}
        for number in range(2):
            await w.chat.append("t_1", {"type": "usage", "data": {"n": number}})
        assert reader.done()


# ------------------------------------------------------------------- truncating

TRUNCATE = {"edit_resend": {"policy": "truncate"}}


@sync
async def test_editing_what_a_parked_turn_answered_starts_at_once() -> None:
    config = {**TRUNCATE, "limits": {"queue_length": 0}}
    async with World(config=config) as w:
        await w.say("zero")
        w.backend.outcome, w.backend.able["cancel"] = None, False
        w.backend.events = (approval(), PARK)
        first = (await w.say("one")).json["messageId"]
        w.backend.events = (says("ok", "a_9"),)
        assert (await w.say("two", supersedes=first)).json["delivery"] == "sent"
        state = await w.state()
        assert [turn["outcome"] for turn in state["turns"]] == ["completed", "cancelled", "completed"]
        assert w.backend.cancels == []
        assert "delivery.changed:queue" not in await w.types()


@sync
async def test_truncating_removes_only_what_followed_and_once() -> None:
    async with World(config=TRUNCATE) as w:
        await w.chat.append("t_1", approval("ap_before"))
        await w.say("one")
        w.backend.events = (says("two", "a_2"), says("gone", "a_3"))
        second = (await w.say("two")).json["messageId"]
        await w.chat.append("t_1", {"type": "message.retracted", "data": {"messageId": "a_3"}})
        w.backend.events = (says("three", "a_4"),)
        await w.say("three", supersedes=second)
        state = await w.state()
        kept = [m["parts"][0]["text"] for m in state["messages"] if not m["retracted"] and not m["superseded"]]
        assert kept == ["one", "Hello.", "three", "three"]
        assert state["approvals"][0]["state"] == "pending"
        retracted = [e["data"]["messageId"] for e in await w.log() if e["type"] == "message.retracted"]
        assert retracted == ["a_3", "a_2"]


@sync
async def test_the_edited_message_waits_for_the_running_turn_to_stop() -> None:
    async with World(backend=Script(wait_here), config=TRUNCATE) as w:
        first = (await w.say("one", settle=False)).json["messageId"]
        await until(lambda: w.backend.turns)
        w.backend.events = (says("ok"),)
        await w.say("two", settle=False, supersedes=first)
        await until(lambda: len(w.backend.turns) == 2)
        turns = [name for name in await w.types() if name.startswith("turn.")]
        assert turns[:5] == [
            "turn.started",
            "turn.transition:start",
            "turn.transition:cancel",
            "turn.settled:cancelled",
            "turn.started",
        ]


@sync
async def test_what_waits_goes_on_waiting_while_another_turn_runs() -> None:
    gate = asyncio.Event()

    async def hold(turn: Any) -> None:
        await gate.wait()

    async with World(backend=Script(hold)) as w:
        await w.say("one", settle=False)
        await until(lambda: w.backend.turns)
        await w.chat.append("t_1", {"type": "turn.started", "data": {"turnId": "u_host"}})
        assert (await w.say("two", settle=False)).json["delivery"] == "queued"
        gate.set()
        await w.chat.idle()
        assert len(w.backend.turns) == 1


@sync
async def test_a_message_the_host_replaced_while_it_waited_is_dropped() -> None:
    gate = asyncio.Event()

    async def hold(turn: Any) -> None:
        await gate.wait()

    async with World(backend=Script(hold)) as w:
        await w.say("one", settle=False)
        await until(lambda: w.backend.turns)
        queued = (await w.say("two", settle=False)).json["messageId"]
        better = {"id": "m_9", "role": "user", "parts": [], "delivery": "sent", "supersedes": queued}
        human = {"kind": "human", "id": "u_1"}
        await w.chat.append("t_1", {"type": "message.created", "actor": human, "data": {"message": better}})
        gate.set()
        await w.chat.idle()
        assert len(w.backend.turns) == 1


# --------------------------------------------------------- what the host asks itself

TYPED = {"typed_approval": {"enabled": True, "phrases": {"en": {"approve": ["ok"]}}}}


@sync
async def test_an_approval_of_no_turn_is_decided_by_press_or_by_word() -> None:
    async with World(config=TYPED) as w:
        await w.chat.append("t_1", approval())
        assert (await w.decide()).status == 200
        await w.chat.append("t_1", approval("ap_2"))
        assert (await w.say("ok")).json["delivery"] == "decided"
        assert w.backend.turns == []


@sync
async def test_nothing_is_decided_for_a_turn_that_is_over() -> None:
    async with World() as w:

        async def host_asks(turn: Any) -> None:
            await w.chat.append("t_1", approval())

        w.backend.events = (host_asks,)
        await w.say()
        assert (await w.decide()).error == (409, "approval.state")


@sync
async def test_a_file_alone_is_a_message_with_typed_approval_on() -> None:
    async with World(config=TYPED, attachment=lambda *_: True) as w:
        response = await w.http("POST", "/fancy-chat/threads/t_1/messages", {"parts": [file()]})
        assert (response.status, response.json["delivery"]) == (201, "sent")


@sync
async def test_a_question_of_no_turn_is_answered() -> None:
    async with World() as w:
        await w.chat.append("t_1", question())
        done = await w.http("POST", "/fancy-chat/questions/q_1/answer", {"values": {"when": "now"}})
        assert (done.status, done.json["question"]["state"]) == (200, "answered")


@sync
async def test_an_approval_of_no_turn_holds_none() -> None:
    async with World(backend=Script(approval(), PARK)) as w:
        await w.chat.append("t_1", approval("ap_other"))
        await w.say()
        await w.decide()
        assert [turn.kind for turn in w.backend.turns] == ["message", "resume"]


class Write:
    def preview(self, proposal: Any) -> Any:
        return []

    def apply(self, record: Any, decision: str, edited: Any) -> Any:
        return {"ok": True}


@sync
async def test_a_rejected_change_holds_nothing_up() -> None:
    script = Script(approval(stagedWrite="w"), approval("ap_2", stagedWrite="w"), PARK)
    async with World(backend=script, staged_writes={"w": Write()}) as w:
        await w.say()
        await w.decide("no")
        await w.decide("yes", "ap_2")
        assert [a["state"] for a in script.turns[1].approvals] == ["rejected", "applied"]


@sync
async def test_what_a_message_may_be_edited_and_retried_as() -> None:
    human = {"kind": "human", "id": "u_1"}
    async with World(config=TRUNCATE) as w:
        for message in ({"id": "m_a", "role": "assistant", "parts": []}, {"id": "m_b", "role": "user", "parts": []}):
            await w.chat.append("t_1", {"type": "message.created", "actor": human, "data": {"message": message}})
        assert (await w.say(supersedes="m_a")).error == (422, "message.supersedes")
        started = {"turnId": "u_1", "messageId": "m_b"}
        await w.chat.append("t_1", {"type": "turn.started", "data": started})
        await w.chat.append("t_1", {"type": "turn.settled", "data": {"turnId": "u_1", "action": "fail"}})
        assert (await w.http("POST", "/fancy-chat/threads/t_1/turns/u_1/retry")).error == (422, "turn.no-message")


@sync
async def test_truncating_leaves_what_was_decided() -> None:
    async with World(backend=Script(approval(), PARK), config=TRUNCATE) as w:
        first = (await w.say("one")).json["messageId"]
        await w.decide()
        w.backend.events = (says("ok"),)
        await w.say("two", supersedes=first)
        state = await w.state()
        assert (state["approvals"][0]["state"], state["illegal"]) == ("approved", 0)
        assert "approval.withdrawn" not in await w.types()


@sync
async def test_cancelling_a_parked_turn_needs_nothing_of_the_backend() -> None:
    async with World(backend=Script(approval(), PARK, cancel="refused")) as w:
        await w.say()
        # What the backend made of it is told, and changes nothing.
        assert (await w.http("POST", "/fancy-chat/threads/t_1/cancel")).json == {"outcome": "refused"}
        assert (await w.state())["turns"][0]["outcome"] == "cancelled"


@sync
async def test_a_backend_that_cannot_cancel_is_not_asked_to() -> None:
    script = Script(wait_here, cancel=None)
    async with World(backend=script, config=TRUNCATE) as w:
        first = (await w.say("one", settle=False)).json["messageId"]
        await until(lambda: script.turns)
        await w.say("two", settle=False, supersedes=first)
        assert (script.cancels, (await w.state())["turns"][0]["state"]) == ([], "cancelling")


# ------------------------------------------------------------------------- jobs


@sync
async def test_a_message_already_on_its_way_cannot_be_taken_back() -> None:
    gate, jobs = asyncio.Event(), []

    async def hold(turn: Any) -> None:
        await gate.wait()

    async with World(backend=Script(hold), dispatch=lambda job: jobs.append(job)) as w:
        await w.say("one")
        first = asyncio.create_task(w.chat.run_job(jobs[0]))
        await until(lambda: w.backend.turns)
        queued = (await w.say("two", settle=False)).json["messageId"]
        gate.set()
        await first
        assert len(jobs) == 2
        assert (await w.http("DELETE", f"/fancy-chat/threads/t_1/queue/{queued}")).error == (409, "delivery.illegal")


@sync
async def test_a_job_that_names_nothing_to_run_does_nothing() -> None:
    async with World(backend=Script(approval(), PARK)) as w:
        await w.say()
        turn = (await w.state())["turns"][0]["turnId"]
        before = await w.types()
        for job in (
            {"type": "turn", "turnId": "u_none"},
            {"type": "turn", "turnId": turn},
            {"type": "resume", "turnId": "u_none", "seq": 99},
            {"type": "resume", "turnId": turn, "seq": 99},
        ):
            await w.chat.run_job({"threadId": "t_1", **job})
        assert (len(w.backend.turns), await w.types(), w.errors) == (1, before, [])
        # The forged job took nobody's place.
        await w.decide()
        assert len(w.backend.turns) == 2


@sync
async def test_a_resume_is_told_only_what_was_answered() -> None:
    jobs: list[Any] = []
    async with World(backend=Script(approval(), PARK), dispatch=jobs.append) as w:
        await w.say()
        await w.chat.run_job(jobs[0])
        await w.decide()
        turn = jobs[1]["turnId"]
        await w.chat.append("t_1", {**question(), "turnId": turn})
        await w.chat.run_job(jobs[1])
        assert w.backend.turns[1].questions == []


@sync
async def test_a_turn_the_host_started_without_a_message_or_on_an_old_one() -> None:
    async with World() as w:
        message = (await w.say()).json["messageId"]
        for turn, data in (("u_1", {}), ("u_2", {"messageId": message})):
            await w.chat.append("t_1", {"type": "turn.started", "data": {"turnId": turn, **data}})
            await w.chat.run_job({"type": "turn", "threadId": "t_1", "turnId": turn})
        assert [t.message_id for t in w.backend.turns] == [message, None, message]
        assert (w.errors, (await w.types()).count("delivery.changed:deliver")) == ([], 1)


@sync
async def test_a_worker_without_an_agent_fails_the_turn() -> None:
    jobs: list[Any] = []
    store = MemoryStore()
    async with World(store, dispatch=jobs.append) as w:
        await w.say()
        await Chat(store=store).run_job(jobs[0])
        assert (await w.state())["turns"][0]["reason"] == "chat.backend"


@sync
async def test_nothing_starts_on_a_server_that_is_stopping() -> None:
    async with World() as w:
        w.chat._closing = True
        await w.say()
        assert (await w.state())["turns"][0]["reason"] == "server.stopped"
        assert w.backend.turns == []


@sync
async def test_a_run_that_is_over_is_forgotten() -> None:
    async with World() as w:
        await w.say()
        assert (w.chat._runs, w.chat._work, w.chat._modes) == ({}, set(), {})


# ------------------------------------------------------------------ what agents send


@pytest.mark.parametrize("closes", [True, False])
@sync
async def test_any_async_iterator_will_do_and_is_closed(closes: bool) -> None:
    calls: list[str] = []

    class Stream:
        def __aiter__(self) -> Stream:
            return self

        async def __anext__(self) -> Any:
            calls.append("next")
            return {"type": "turn.settled", "data": {"action": "finish"}}

    async def aclose() -> None:
        calls.append("close")

    def start(turn: Any) -> Stream:
        stream = Stream()
        if closes:
            stream.aclose = aclose  # type: ignore[attr-defined]
        return stream

    async with World() as w:
        w.backend.start = start
        await w.say()
        assert calls == ["next", "close"][: 1 + closes]
        assert ((await w.state())["turns"][0]["outcome"], w.errors) == ("completed", [])


@sync
async def test_a_turn_the_host_ended_stays_as_it_ended() -> None:
    for script in ((), (approval(), PARK)):
        async with World() as w:

            async def host_ends(turn: Any, w: World = w) -> None:
                event = {"type": "turn.settled", "data": {"turnId": turn.turn_id, "action": "refuse"}}
                await w.chat.append("t_1", event)

            w.backend.events = (*script[:-1], host_ends, *script[-1:])
            await w.say()
            state = await w.state()
            assert (state["turns"][0]["outcome"], state["approvals"], w.errors) == ("refused", [], [])


@pytest.mark.parametrize("answer", ["ok", "uncertain"])
@sync
async def test_a_turn_stopped_while_it_parks_shows_nothing(answer: str) -> None:
    async with World(backend=Script(approval(), PARK, cancel=answer)) as w:

        async def stop(*_: Any) -> None:
            await w.http("POST", "/fancy-chat/threads/t_1/cancel")

        w.chat._hooks["on_parking"] = stop
        await w.say()
        state = await w.state()
        assert (state["turns"][0]["outcome"], state["approvals"], w.errors) == ("cancelled", [], [])


@sync
async def test_a_turn_whose_requests_were_refused_still_waits_for_the_hosts() -> None:
    parked: list[Any] = []
    async with World(on_parking=lambda *args: parked.append(args)) as w:

        async def host_asks(turn: Any) -> None:
            await w.chat.append("t_1", approval("ap_host"))

        w.backend.events = (host_asks, approval(options=[]), PARK)
        await w.say()
        assert parked == []
        assert (await w.state())["turns"][0]["state"] == "awaiting-human"


SHOUT = {"type": "x-app.note", "data": {"text": "a long note", "output": ["kept"], "action": "park"}}


@pytest.mark.parametrize(
    ("event", "error"),
    [
        (SHOUT, None),
        ({**says("x"), "actor": "agent"}, "backend.actor"),
        ({**says("x"), "actor": {"kind": "agent", "id": 5}}, "backend.actor"),
        (says("x", author={"kind": "agent", "id": "helper"}), None),
        (says("x", author="helper"), "message.author"),
        ({"type": "part.delta", "data": {"messageId": "none", "partId": "p", "text": "x"}}, None),
        (
            {"type": "part.started", "data": {"messageId": "none", "part": says("x")["data"]["message"]["parts"][0]}},
            None,
        ),
        ({"type": "part.delta", "data": {"messageId": "a_1", "partId": "none", "text": "x"}}, None),
        ({"type": "part.delta", "data": {"messageId": "a_1", "partId": "p", "text": 5}}, None),
        (
            {
                "type": "part.delta",
                "data": {"messageId": "a_1", "part": {"id": "p", "kind": "approval", "approvalId": "x"}},
            },
            "part.hitl.origin",
        ),
        ({"type": "thinking.delta", "data": {}}, None),
        ({"type": "approval.requested", "data": {"approval": "yes"}}, "approval.record"),
    ],
)
@sync
async def test_what_an_agent_sends_is_taken_or_refused_and_the_turn_goes_on(event: Any, error: str | None) -> None:
    config = {"limits": {"streamed_chars": 10}}
    async with World(backend=Script(says("Hi", "a_1"), event, says("after", "a_2"), PARK), config=config) as w:
        await w.say()
        assert await w.refusals() == ([error] if error else [])
        assert w.errors == []
        assert (await w.state())["messages"][-1]["id"] == "a_2"
        if event is SHOUT:
            assert [e["data"] for e in await w.log() if e["type"] == "x-app.note"] == [SHOUT["data"]]


@pytest.mark.parametrize("run", [{}, {"runId": "r_1"}])
@sync
async def test_thoughts_and_plans_are_counted_by_run(run: Any) -> None:
    def plan(status: str) -> Any:
        step = {"id": "s", "title": "Send", "owner": "agent", "status": status, "approvalId": "ap_1"}
        return {"type": "plan.updated", **run, "data": {"steps": [step]}}

    thought = {"type": "thinking.delta", **run, "data": {"text": "123456"}}
    started = {"type": "thinking.started", **run}
    another = {**thought, "runId": "r_9"}
    script = Script(started, thought, {**started, "runId": "r_9"}, another, thought, plan("held"), plan("done"))
    async with World(backend=script, config={"limits": {"streamed_chars": 10}}) as w:
        await w.say()
        assert await w.refusals() == ["part.size", "plan.held"]


@sync
async def test_an_approval_keeps_the_run_it_names() -> None:
    async with World(backend=Script(approval(runId="r_7"), PARK)) as w:
        await w.say()
        assert (await w.state())["approvals"][0]["runId"] == "r_7"


# -------------------------------------------------------------------- two servers


@sync
async def test_a_server_that_fell_behind_what_is_kept_catches_up() -> None:
    store = MemoryStore()
    async with World(store) as one, World(store, config={"retention": {"events": 5}}) as two:
        await one.say()
        assert (await one.state())["messages"][0]["parts"][0]["text"] == "Hi"
        for number in range(20):
            await two.say(str(number))
        assert await one.state() == await two.state()
        assert (await one.say("last")).json["delivery"] == "sent"


# ------------------------------------------------------------------ quick replies


class Suggests(Script):
    asked = 0
    raw: Any = ("More",)

    def reply_mode(self, thread_id: str) -> str:
        return "chat"

    def suggest_replies(self, request: Any) -> Any:
        self.asked += 1
        self.seen = request
        return list(self.raw)


ON = {"suggestions": {"enabled": True, "modes": ["chat"]}}


@pytest.mark.parametrize(("backend", "config"), [(Script(says("Hi")), ON), (Suggests(says("Hi")), None)])
@sync
async def test_no_job_is_made_for_replies_nobody_gives(backend: Any, config: Any) -> None:
    jobs: list[Any] = []
    async with World(backend=backend, config=config, dispatch=jobs.append) as w:
        await w.say()
        await w.chat.run_job(jobs[0])
        turn = jobs[0]["turnId"]
        assert [job["type"] for job in jobs] == ["turn"]
        await w.chat.generate_suggestions("t_1", turn)
        assert ((await w.state())["suggestions"], w.errors) == (None, [])


@sync
async def test_replies_come_from_plain_text_and_only_when_they_are_worth_showing() -> None:
    code = {"id": "c", "kind": "code", "language": "py", "code": "x = 1", "text": "hidden"}
    empty = {"id": "e", "kind": "text", "format": "plain", "text": ""}
    words = [{"id": n, "kind": "text", "format": "plain", "text": n} for n in ("one", "two")]
    backend = Suggests(says("", parts=[words[0], code, empty, words[1]]))
    backend.raw = ["approve", " "]
    async with World(backend=backend, config=ON) as w:
        await w.say()
        assert (backend.asked, backend.seen.agent_reply) == (1, "one\n\ntwo")
        assert "suggestions.updated" not in await w.types()
        await w.chat.generate_suggestions("t_1", "u_none")
        assert (backend.asked, w.errors) == (1, [])


@sync
async def test_replies_made_too_late_are_not_stored() -> None:
    backend = Suggests(says("Hi"))
    async with World(backend=backend, config=ON) as w:

        async def slow(request: Any) -> Any:
            await w.chat.append("t_1", {"type": "turn.started", "data": {"turnId": "u_host"}})
            return ["More"]

        backend.suggest_replies = slow  # type: ignore[method-assign]
        await w.say()
        assert "suggestions.updated" not in await w.types()


# ------------------------------------------------------------------------- upkeep


class Mail:
    def commit(self, action_id: str, thread_id: str) -> None: ...

    def revert(self, action_id: str, thread_id: str) -> None: ...


@sync
async def test_an_action_of_a_kind_this_server_does_not_know_is_left_for_one_that_does() -> None:
    store = MemoryStore()
    async with World(store, undoables={"mail": Mail()}) as knows, World(store) as other:
        action = await knows.chat.open_undo("t_1", "mail", "Sent")
        path = f"/fancy-chat/undo/{action}/revert"
        assert (await other.http("POST", path)).error == (409, "undo.kind")
        other.time = knows.time = START + 60_000
        assert (await other.chat.commit_expired_undos(), other.errors) == (0, [])
        assert await knows.chat.commit_expired_undos() == 1


@sync
async def test_a_thread_that_moved_on_is_not_reaped() -> None:
    async with World(backend=Script(wait_here)) as w:
        await w.say(settle=False)
        await until(lambda: w.backend.turns)
        w.time += 600_000
        last = (await w.state())["lastSeq"]
        assert await w.chat._reap("t_1", last - 1, START) == 0
        assert await w.chat._reap("t_1", last, START) == 1


@sync
async def test_only_the_silent_turn_of_several_is_reaped() -> None:
    async with World() as w:
        await w.say()
        w.backend.events = (wait_here,)
        await w.say(settle=False)
        await until(lambda: len(w.backend.turns) == 2)
        w.time += 600_000
        assert await w.chat.reap() == 1
        assert ([t["outcome"] for t in (await w.state())["turns"]], w.errors) == (["completed", "failed"], [])


@sync
async def test_a_turn_parked_on_nothing_yet_or_still_waiting_is_left_alone() -> None:
    for script, decided in (((PARK,), False), ((approval(), approval("ap_2"), PARK), True)):
        async with World(backend=Script(*script)) as w:
            await w.say()
            if decided:
                await w.decide()
            w.time += 10**9
            assert await w.chat.reap() == 0


@sync
async def test_what_expired_is_closed_once_when_the_turn_is_silent_too() -> None:
    soon = "2025-11-15T09:46:41.000Z"
    cases = (
        ((approval(expiresAt=soon),), None, ["expired"], "approval.expired"),
        ((approval(expiresAt=soon), approval("ap_2")), None, ["expired", "withdrawn"], "approval.expired"),
        ((approval(expiresAt=soon), approval("ap_2")), "ap_1", ["approved", "withdrawn"], "stalled"),
    )
    for script, decided, states, reason in cases:
        async with World(backend=Script(*script, PARK), config={"reaper": {"include_parked": True}}) as w:
            await w.say()
            if decided:
                await w.decide(approval_id=decided)
            w.time += 600_000
            assert (await w.chat.reap(), w.errors) == (1, [])
            state = await w.state()
            assert [a["state"] for a in state["approvals"]] == states
            assert (state["turns"][0]["reason"], state["illegal"]) == (reason, 0)


@sync
async def test_what_expired_in_a_running_turn_is_closed_once_when_it_is_reaped() -> None:
    async with World(backend=Script(wait_here)) as w:
        await w.say(settle=False)
        await until(lambda: w.backend.turns)
        await w.chat.append("t_1", approval(expiresAt="2025-11-15T09:46:41.000Z"))
        await w.chat.append("t_1", approval("ap_2"))
        w.time += 600_000
        assert await w.chat.reap() == 1
        state = await w.state()
        assert [a["state"] for a in state["approvals"]] == ["expired", "withdrawn"]
        assert (state["turns"][0]["reason"], state["illegal"]) == ("stalled", 0)


def decided(approval_id: str = "ap_1") -> dict[str, Any]:
    """A decision by a process that died right after it."""
    human = {"kind": "human", "id": "u_1"}
    data = {"approvalId": approval_id, "decision": "approve", "decidedBy": human}
    return {"type": "approval.decided", "actor": human, "data": data}


@sync
async def test_a_turn_whose_resume_was_lost_is_reaped() -> None:
    async with World(backend=Script(approval(), PARK)) as w:
        await w.say()
        await w.chat.append("t_1", decided())
        w.time += 600_000
        assert await w.chat.reap() == 1


@sync
async def test_a_lost_change_of_no_turn_ends_none() -> None:
    async with World(backend=Script(approval(), PARK), staged_writes={"w": Write()}) as w:
        await w.chat.append("t_1", approval("ap_host", stagedWrite="w"))
        await w.say()
        await w.chat.append("t_1", decided("ap_host"))
        w.time += 600_000
        assert await w.chat.reap() == 0


@sync
async def test_what_was_withdrawn_is_not_told_as_decided() -> None:
    async with World(backend=Script(approval(), approval("ap_2"), PARK)) as w:
        await w.say()
        await w.chat.append("t_1", {"type": "approval.withdrawn", "data": {"approvalId": "ap_2"}})
        await w.decide()
        assert [a["approvalId"] for a in w.backend.turns[1].approvals] == ["ap_1"]


@sync
async def test_an_approval_left_open_by_a_turn_that_ended_cannot_be_decided() -> None:
    async with World(backend=Script(approval(), PARK)) as w:
        await w.say()
        # A log in which nothing withdrew it.
        w.chat._withdraw_settled = lambda thread_id, state, events: events  # type: ignore[method-assign]
        ended = {"turnId": (await w.state())["turns"][0]["turnId"], "action": "reap"}
        await w.chat.append("t_1", {"type": "turn.settled", "data": ended})
        assert (await w.state())["approvals"][0]["state"] == "pending"
        assert (await w.decide()).error == (409, "approval.state")


@sync
async def test_a_message_on_its_way_stays_when_another_is_sent() -> None:
    jobs: list[Any] = []
    async with World(dispatch=jobs.append) as w:
        for words in ("one", "two"):
            await w.say(words)
        await w.chat.run_job(jobs[0])
        await w.say("three")
        assert [m["delivery"] for m in (await w.state())["messages"] if m["role"] == "user"] == [
            "delivered",
            "queued",
            "queued",
        ]


# ---------------------------------------------------------------------- once more


@sync
async def test_a_backend_that_never_answers_a_cancel_is_given_up_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("fancy_chat.chat._CANCEL_GRACE", 0.01)

    async def cancel(*_: Any) -> str:
        await asyncio.Event().wait()
        return "ok"

    async with World(backend=Script(wait_here), config={"cancel": {"confirm_wait_ms": 10}}) as w:
        w.backend.cancel = cancel
        await w.say(settle=False)
        await until(lambda: w.backend.turns)
        assert (await w.http("POST", "/fancy-chat/threads/t_1/cancel")).json == {"outcome": "uncertain"}


def turn(turn_id: str = "u_2", outcome: str | None = "completed") -> dict[str, Any]:
    return {"turnId": turn_id, "outcome": outcome, "messageId": "m_2"}


def said(message_id: str, turn_id: str | None, kind: str, words: str, **over: Any) -> dict[str, Any]:
    author = {"kind": kind, "id": "x"}
    parts = [{"id": "p", "kind": "text", "text": words}]
    return {
        "id": message_id,
        "turnId": turn_id,
        "author": author,
        "parts": parts,
        "retracted": False,
        "superseded": False,
        **over,
    }


def test_replies_are_made_from_the_two_messages_of_the_newest_turn() -> None:
    old = [said("m_1", "u_1", "human", "old"), said("a_1", "u_1", "agent", "old answer")]
    asked, answered = said("m_2", "u_2", "human", "ask"), said("a_2", "u_2", "agent", "answer")

    def texts(messages: list[Any], turns: Any = None, wanted: str = "u_2") -> Any:
        state = {"turns": [turn("u_1"), turn()] if turns is None else turns, "messages": messages}
        return _suggestion_texts(state, wanted)

    good = ("ask", "answer")
    assert texts([*old, asked, answered]) == good
    assert texts([asked, answered, said("a_0", None, "agent", "a host's note")]) == good
    assert texts([asked, answered, said("m_9", "u_2", "human", "another person's")]) == good
    for gone in ("retracted", "superseded"):
        assert texts([asked, answered, said("a_3", "u_2", "agent", "taken back", **{gone: True})]) == good
    assert texts([said("m_2", "u_2", "agent", "not a person's"), answered]) is None
    assert texts([asked, said("a_2", "u_2", "agent", " ")]) is None
    assert texts([said("m_2", "u_2", "human", " "), answered]) is None
    assert texts([asked, answered], []) is None
    assert texts([asked, answered], [turn(), turn("u_3")]) is None
    assert texts([asked, answered], [turn(outcome="failed")]) is None
    assert texts([asked, answered], [turn(outcome=None)]) is None


@pytest.mark.parametrize(
    "field",
    [
        "words",
        {"type": "text", "required": False},
        {"id": 5, "type": "text", "required": False},
        {"id": "a", "type": "date", "required": False},
        {"id": "a", "type": "text", "required": "no"},
        {"id": "a", "type": "single", "required": False, "options": "now"},
        {"id": "a", "type": "single", "required": False, "options": None},
        {"id": "a", "type": "multi", "required": False, "options": ["now"]},
        {"id": "a", "type": "multi", "required": False, "options": [{"id": 5}]},
    ],
)
@sync
async def test_a_question_nobody_could_answer_is_refused(field: Any) -> None:
    async with World(backend=Script(question(fields=[field]), PARK)) as w:
        await w.say()
        assert (await w.refusals(), w.errors) == (["question.record"], [])
        assert (await w.state())["questions"] == []


@sync
async def test_a_server_that_stops_while_a_turn_is_starting_does_not_wait_for_it() -> None:
    w = World(backend=Script(wait_here))
    begin = w.chat._begin

    async def slowly(run: Any) -> Any:
        turn = await begin(run)
        await until(lambda: w.chat._closing)
        return turn

    w.chat._begin = slowly  # type: ignore[method-assign]
    await w.say(settle=False)
    async with asyncio.timeout(5):
        await w.chat.aclose()
    assert (w.backend.turns, (await w.state())["turns"][0]["reason"]) == ([], "server.stopped")


@sync
async def test_a_turn_stopped_before_its_agent_was_called_never_calls_it() -> None:
    async with World(backend=Script(says("x"), cancel="not-running")) as w:
        begin = w.chat._begin

        async def stopped(run: Any) -> Any:
            turn = await begin(run)
            assert (await w.http("POST", "/fancy-chat/threads/t_1/cancel")).json == {"outcome": "not-running"}
            return turn

        w.chat._begin = stopped  # type: ignore[method-assign]
        await w.say()
        assert (w.backend.turns, (await w.state())["turns"][0]["outcome"], w.errors) == ([], "cancelled", [])


def test_a_phrase_of_nothing_but_marks_decides_nothing() -> None:
    record = approval()["data"]["approval"] | {"state": "pending"}
    config = {"enabled": True, "locale": "en", "phrases": {"en": {"approve": [" . ", "ok  then"]}}}
    assert match_typed_approval("?!", record, config) is None
    assert match_typed_approval("something else", record, config) is None
    assert match_typed_approval("OK \t then!", record, config) == {"optionId": "yes", "decision": "approve"}
    assert match_typed_approval("ok then", {"id": "ap_1", "state": "pending"}, config) is None


@sync
async def test_editing_a_waiting_message_leaves_the_parked_turn_before_it() -> None:
    async with World(backend=Script(approval(), PARK), config=TRUNCATE) as w:
        await w.say("one")
        waiting = (await w.say("two")).json["messageId"]
        assert (await w.say("three", supersedes=waiting)).json["delivery"] == "queued"
        state = await w.state()
        assert (state["approvals"][0]["state"], state["turns"][0]["state"]) == ("pending", "awaiting-human")


def test_a_thread_can_be_projected_from_a_snapshot() -> None:
    actor = {"kind": "agent", "id": "a"}
    first = [{"seq": 1, "type": "turn.started", "actor": actor, "data": {"turnId": "u_1"}}]
    second = {"seq": 2, "type": "turn.transition", "actor": actor, "data": {"turnId": "u_1", "action": "start"}}
    half = project_thread(first).state
    assert project_thread([second], half).state == project_thread([*first, second]).state
    assert half["turns"][0]["state"] == "pending"
    # An order that names what the snapshot does not hold shows nothing for it.
    lost = {"snapshot": {"order": [{"kind": "message", "id": "m_1"}]}}
    assert project_thread([{"seq": 1, "type": "thread.reset", "actor": actor, "data": lost}]).rows == []


# ---------------------------------------------------------------- small promises


def test_a_padded_quick_reply_is_not_clean() -> None:
    assert is_suggestion_text("Yes please")
    assert not is_suggestion_text(" Yes")
    assert not is_suggestion_text("Yes ")


def test_only_lists_and_objects_count_as_depth() -> None:
    assert [deeper_than(value, 2) for value in ([1], [[1]], {"a": {"b": "c"}}, [[[]]])] == [False, False, False, True]


@pytest.mark.parametrize(
    ("text", "ms"),
    [
        ("1970-01-01T00:00:01Z", 1000),
        ("1970-01-01T00:00:01.5Z", 1500),
        ("1970-01-01T00:00:01.123987Z", 1123),
        ("1970-01-01T01:30:00+01:30", 0),
        ("1970-01-01T00:00:00-01:30", 5_400_000),
        ("1970-01-01T00:00:00+01:60", None),
        ("1970-02-30T00:00:00Z", None),
        ("yesterday", None),
    ],
)
def test_a_deadline_is_the_instant_it_names(text: str, ms: int | None) -> None:
    assert parse_ms(text) == ms


@sync
async def test_a_backend_can_do_only_what_it_says_true_to() -> None:
    script = Script()
    script.able = {"steering": "yes", "cancel": 1, "approvals": True}  # type: ignore[dict-item]
    async with World(backend=script) as w:
        assert w.chat.backend_capabilities() == {"steering": False, "cancel": False, "approvals": True}


@sync
async def test_typing_a_decision_needs_the_right_to_decide() -> None:
    config = {"typed_approval": {"enabled": True, "phrases": {"en": {"approve": ["ok"]}}}}
    async with World(
        backend=Script(approval(), PARK), config=config, access=lambda request, thread, ability: ability != "decide"
    ) as w:
        await w.say()
        assert (await w.say("ok")).error == (403, "chat.access")
        state = await w.state()
        assert (state["approvals"][0]["state"], len(state["messages"])) == ("pending", 1)


class Drawn(Write):
    def preview(self, proposal: Any) -> Any:
        return [{"id": "c", "kind": "chart", "echarts": {"series": []}}]


@sync
async def test_the_servers_own_preview_may_hold_what_an_agents_may_not() -> None:
    drawn = Drawn().preview(None)
    script = Script(approval(stagedWrite="w"), approval("ap_2", preview=drawn), PARK)
    async with World(backend=script, staged_writes={"w": Drawn()}) as w:
        await w.say()
        assert [(a["approvalId"], a["preview"]) for a in (await w.state())["approvals"]] == [("ap_1", drawn)]
        assert await w.refusals() == ["part.chart.raw"]


@sync
async def test_a_page_is_never_longer_than_its_limit_with_a_reset_on_it() -> None:
    async with World(config={"poll": {"limit": 3}}) as w:
        await w.say()
        await w.chat.store.prune("t_1", 5)
        page = (await w.http("GET", "/fancy-chat/threads/t_1/events/poll?after=0")).json["events"]
        assert [event["type"] == "thread.reset" for event in page] == [True, False, False]


@sync
async def test_a_failure_of_the_server_itself_is_not_explained() -> None:
    async with World() as w:

        async def broken(run: Any, turn: Any) -> None:
            raise RuntimeError("password in the message")

        w.chat._run_turn = broken  # type: ignore[method-assign]
        await w.say()
        assert "password" not in str(await w.log())
        assert (await w.state())["turns"][0]["reason"] == "chat.error"
        assert [str(error) for error in w.errors] == ["password in the message"]


class NeverSuggests(Suggests):
    async def suggest_replies(self, request: Any) -> Any:  # type: ignore[override]
        await asyncio.Event().wait()


@sync
async def test_quick_replies_that_never_come_are_given_up() -> None:
    config = {"suggestions": {"enabled": True, "modes": ["chat"], "timeout_ms": 1000}}
    async with World(backend=NeverSuggests(says("Hi")), config=config) as w:
        async with asyncio.timeout(5):
            await w.say()
        assert [type(error) for error in w.errors] == [TimeoutError]


@sync
async def test_the_end_of_the_server_ends_its_runs() -> None:
    async with World(backend=Script(wait_here)) as w:
        await w.say(settle=False)
        await until(lambda: w.backend.turns)
        steps = iter(["startup", "shutdown"])

        async def receive() -> Any:
            return {"type": f"lifespan.{next(steps)}"}

        async def send(message: Any) -> None:
            pass

        await w.app({"type": "lifespan"}, receive, send)
        assert (await w.state())["turns"][0]["reason"] == "server.stopped"


def test_a_file_of_exactly_the_size_allowed_is_allowed() -> None:
    rules: dict[str, Any] = {"max_bytes": 3, "types": None, "name_chars": 255}
    assert [check_attachment(file(size=size), **rules) for size in (3, 4)] == [None, "attachment.size"]
