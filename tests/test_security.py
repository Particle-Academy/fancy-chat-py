"""Who may do what, what a client or an agent may send, and what neither is ever told."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

import pytest

from fancy_chat import Chat, ChatApp, ChatError, SqliteStore
from support import (
    PARK,
    START,
    YES_NO,
    Script,
    World,
    approval,
    file,
    new_store,
    question,
    says,
    sync,
    text,
    until,
    wait_here,
)

BASE = "/fancy-chat"
#: Every route, with the ability it needs. None: the ability is `decide` or `write` on the record's thread.
ROUTES = [
    ("GET", "/threads/t_1/events/poll?wait=0", "read"),
    ("GET", "/threads/t_1/events", "read"),
    ("GET", "/threads/t_1/snapshot", "read"),
    ("GET", "/threads/t_1/capabilities", "read"),
    ("POST", "/threads/t_1/messages", "write"),
    ("POST", "/threads/t_1/turns/u_1/retry", "write"),
    ("DELETE", "/threads/t_1/queue/m_1", "write"),
    ("POST", "/threads/t_1/cancel", "cancel"),
    ("POST", "/approvals/ap_1/decision", "decide"),
    ("POST", "/questions/q_1/answer", "decide"),
    ("POST", "/undo/ACTION/revert", "write"),
]


@pytest.fixture(params=["memory", "sqlite"])
def world(request: pytest.FixtureRequest, tmp_path: Any) -> Callable[..., World]:
    return lambda *script, **options: World(
        new_store(request.param, tmp_path), Script(*(script or (says("Hello."),))), **options
    )


class Nothing:
    def commit(self, action_id: str, thread_id: str) -> None: ...

    def revert(self, action_id: str, thread_id: str) -> None: ...


async def parked(**options: Any) -> tuple[World, str]:
    """A thread with an approval, a question and an undo window all open."""
    w = World(backend=Script(approval(), question(), PARK), undoables={"mail": Nothing()}, **options)
    await w.chat.append("t_1", {"type": "turn.started", "data": {"turnId": "u_1"}})
    await w.chat.append("t_1", approval())
    await w.chat.append("t_1", question())
    return w, await w.chat.open_undo("t_1", "mail", "Sent")


# ---------------------------------------------------------------- default deny


@pytest.mark.parametrize("missing", ["actor", "access"])
@pytest.mark.parametrize(("method", "path", "ability"), ROUTES)
@sync
async def test_nothing_works_until_the_host_binds_it(missing: str, method: str, path: str, ability: str) -> None:
    w, action = await parked(**{missing: None})
    async with w:
        assert (await w.http(method, BASE + path.replace("ACTION", action))).error == (403, "chat.unconfigured")


@pytest.mark.parametrize(("method", "path", "ability"), ROUTES)
@sync
async def test_every_route_asks_who_and_whether(method: str, path: str, ability: str) -> None:
    asked: list[Any] = []

    def access(request: Any, thread_id: str, wanted: str) -> bool:
        asked.append((thread_id, wanted))
        return False

    w, action = await parked(access=access)
    async with w:
        path = BASE + path.replace("ACTION", action)
        before = await w.log()
        assert (await w.http(method, path, user="")).error == (401, "chat.actor")
        assert asked == []
        assert (await w.http(method, path)).error == (403, "chat.access")
        assert asked == [("t_1", ability)]
        assert await w.log() == before
        assert w.backend.turns == []


@pytest.mark.parametrize("answer", [1, "yes", None, {"allow": True}, [True]])
@sync
async def test_only_true_grants_access(answer: Any) -> None:
    async with World(access=lambda *_: answer) as w:
        assert (await w.say()).error == (403, "chat.access")


@sync
async def test_hooks_may_be_async() -> None:
    async def actor(request: Any) -> Any:
        return {"kind": "human", "id": "u_1"}

    async def access(*_: Any) -> bool:
        return False

    async with World(actor=actor, access=access) as w:
        assert (await w.say()).error == (403, "chat.access")


@pytest.mark.parametrize(
    "actor",
    [
        None,
        "u_1",
        {},
        {"kind": "human"},
        {"kind": "human", "id": ""},
        {"kind": "human", "id": 5},
        {"kind": "admin", "id": "u"},
    ],
)
@sync
async def test_an_actor_must_be_one(actor: Any) -> None:
    async with World(actor=lambda request: actor) as w:
        assert (await w.say()).error == (401, "chat.actor")


@pytest.mark.parametrize("who", ["agent:a_1", "system:s_1"])
@pytest.mark.parametrize(("method", "path", "ability"), [r for r in ROUTES if r[2] != "read"])
@sync
async def test_only_a_person_acts(who: str, method: str, path: str, ability: str) -> None:
    w, action = await parked()
    async with w:
        before = await w.log()
        refused = await w.http(method, BASE + path.replace("ACTION", action), {"optionId": "yes"}, user=who)
        assert refused.error == (403, "chat.actor.human")
        assert await w.log() == before


@sync
async def test_the_body_never_says_who_is_asking() -> None:
    w, _ = await parked()
    async with w:
        boss = {"kind": "human", "id": "boss", "label": "Boss"}
        done = await w.decide(actor=boss, decidedBy=boss, state="applied")
        assert done.json["approval"]["decidedBy"] == {"kind": "human", "id": "u_1"}
        sent = {"parts": [text("x")], "actor": boss, "author": boss, "id": "m_mine", "role": "system"}
        reply = await w.http("POST", f"{BASE}/threads/t_2/messages", sent)
        message = (await w.state("t_2"))["messages"][0]
        assert (message["author"]["id"], message["role"], message["id"]) == ("u_1", "user", reply.json["messageId"])


# -------------------------------------------------------------- guessed ids


@sync
async def test_a_threads_records_are_only_for_who_may_enter_it() -> None:
    """Someone with a thread of their own holds the ids of another's."""

    def access(request: Any, thread_id: str, ability: str) -> bool:
        return thread_id == f"t_{request.headers['x-user']}"

    async with World(backend=Script(approval(), question(), PARK), access=access, undoables={"mail": Nothing()}) as w:
        await w.say(thread="t_u_1")
        action = await w.chat.open_undo("t_u_1", "mail", "x")
        turn = (await w.state("t_u_1"))["turns"][0]["turnId"]
        before = await w.log("t_u_1")
        thief = {"user": "u_2"}
        for method, path, body in (
            ("GET", "/threads/t_u_1/snapshot", None),
            ("GET", "/threads/t_u_1/events/poll?after=0&wait=0", None),
            ("GET", "/threads/t_u_1/events?after=0", None),
            ("POST", "/threads/t_u_1/messages", {"parts": [text("x")]}),
            ("POST", f"/threads/t_u_1/turns/{turn}/retry", None),
            ("POST", "/threads/t_u_1/cancel", None),
            ("POST", "/approvals/ap_1/decision", {"optionId": "yes"}),
            ("POST", "/questions/q_1/answer", {"values": {"when": "now"}}),
            ("POST", f"/undo/{action}/revert", None),
        ):
            assert (await w.http(method, BASE + path, body, **thief)).error == (403, "chat.access"), path
        # A turn or message of someone else's is not found through a thread of one's own.
        own = f"{BASE}/threads/t_u_2"
        assert (await w.http("POST", f"{own}/turns/{turn}/retry", **thief)).error == (404, "turn.unknown")
        assert (await w.http("DELETE", f"{own}/queue/m_1", **thief)).error == (404, "message.unknown")
        assert await w.log("t_u_1") == before


@pytest.mark.parametrize("path", ["/approvals/{}/decision", "/questions/{}/answer", "/undo/{}/revert"])
@pytest.mark.parametrize(
    "guess", ["ap_2", "%00", "a" * 5000, "..", "%2e%2e", "ap_1%0A", "' OR 1=1 --".replace(" ", "%20")]
)
@sync
async def test_a_guess_finds_nothing(path: str, guess: str) -> None:
    w, _ = await parked()
    async with w:
        status, error = (await w.http("POST", BASE + path.format(guess), {"optionId": "yes"})).error
        assert (status, error.split(".")[1]) == (404, "unknown")


@sync
async def test_an_approval_id_is_not_a_question_id() -> None:
    w, _ = await parked()
    async with w:
        assert (await w.http("POST", f"{BASE}/questions/ap_1/answer")).error == (404, "question.unknown")
        assert (await w.decide(approval_id="q_1")).error == (404, "approval.unknown")


@pytest.mark.parametrize("thread", ["t_1%0A", "t%201", "a" * 129, "t%2F1", "%C3%A9", "t%00", "%D9%A1"])
@sync
async def test_a_thread_id_is_plain(thread: str) -> None:
    seen: list[str] = []
    async with World(access=lambda request, thread_id, ability: seen.append(thread_id) or True) as w:
        assert (await w.http("GET", f"{BASE}/threads/{thread}/snapshot")).error == (422, "thread.id")
        assert (await w.http("POST", f"{BASE}/threads/{thread}/messages", {"parts": []})).error == (422, "thread.id")
        assert seen == []


# ------------------------------------------------------------- deciding twice


@sync
async def test_a_second_decision_is_refused(world: Callable[..., World]) -> None:
    async with world(approval(), PARK) as w:
        await w.say()
        assert (await w.decide("no")).status == 200
        assert (await w.decide("yes")).error == (409, "approval.state")
        assert (await w.state())["approvals"][0]["state"] == "rejected"


@sync
async def test_of_many_decisions_at_once_one_stands(world: Callable[..., World]) -> None:
    applied: list[Any] = []

    class Write:
        def preview(self, proposal: Any) -> Any:
            return []

        async def apply(self, record: Any, decision: str, edited: Any) -> Any:
            applied.append(record["optionId"])
            await asyncio.sleep(0.01)
            return {"ok": True}

    async with world(approval(stagedWrite="w"), PARK, staged_writes={"w": Write()}) as w:
        await w.say()
        answers = await asyncio.gather(*(w.decide("yes" if n % 2 else "no", user=f"u_{n}") for n in range(12)))
        assert sorted(a.status for a in answers) == [200] + [409] * 11
        assert len(applied) <= 1
        assert [t.kind for t in w.backend.turns] == ["message", "resume"]


@sync
async def test_of_two_servers_deciding_one_stands(tmp_path: Any) -> None:
    applied: list[Any] = []

    class Write:
        def preview(self, proposal: Any) -> Any:
            return []

        def apply(self, record: Any, decision: str, edited: Any) -> Any:
            applied.append(record["decidedBy"]["id"])
            return {"ok": True}

    def server() -> World:
        script = Script(approval(stagedWrite="w"), PARK)
        return World(SqliteStore(tmp_path / "chat.sqlite"), script, staged_writes={"w": Write()})

    async with server() as one, server() as two:
        await one.say()
        answers = await asyncio.gather(*(w.decide(user=f"u_{n}") for n, w in enumerate([one, two] * 4)))
        assert sorted(a.status for a in answers) == [200] + [409] * 7
        assert len(applied) == 1
        assert len(one.backend.turns) + len(two.backend.turns) == 2


@sync
async def test_two_messages_at_once_start_one_turn(tmp_path: Any) -> None:
    async with (
        World(SqliteStore(tmp_path / "c.sqlite"), Script(wait_here)) as one,
        World(SqliteStore(tmp_path / "c.sqlite"), Script(wait_here)) as two,
    ):
        sent = await asyncio.gather(*(w.say(str(n), settle=False) for n, w in enumerate([one, two] * 3)))
        assert sorted(s.json["delivery"] for s in sent) == ["queued"] * 5 + ["sent"]
        assert len((await one.state())["turns"]) == 1


# --------------------------------------------------------------------- expiry

SOON = "2025-11-15T09:46:41.000Z"


@sync
async def test_an_approval_cannot_be_given_after_it_expired(world: Callable[..., World]) -> None:
    async with world(approval(expiresAt=SOON), PARK) as w:
        await w.say()
        w.time = START + 1000
        assert (await w.decide()).error == (409, "approval.expired")
        state = await w.state()
        assert state["approvals"][0]["state"] == "expired"
        assert (state["turns"][0]["outcome"], state["turns"][0]["reason"]) == ("failed", "approval.expired")
        assert len(w.backend.turns) == 1
        assert (await w.decide()).error == (409, "approval.state")


@sync
async def test_an_approval_can_be_given_until_it_expires(world: Callable[..., World]) -> None:
    async with world(approval(expiresAt=SOON), PARK) as w:
        await w.say()
        w.time = START + 999
        assert (await w.decide()).status == 200


@sync
async def test_a_typed_yes_is_too_late_as_well() -> None:
    typed = {"typed_approval": {"enabled": True, "phrases": {"en": {"approve": ["ok"]}}}}
    async with World(backend=Script(approval(expiresAt=SOON), PARK), config=typed) as w:
        await w.say()
        w.time = START + 1000
        assert (await w.say("ok")).error == (409, "approval.expired")
        assert len((await w.state())["messages"]) == 1


@sync
async def test_a_turn_parked_on_what_expired_ends_whatever_else_it_asked(world: Callable[..., World]) -> None:
    async with world(approval("ap_2"), approval(expiresAt=SOON), PARK) as w:
        await w.say()
        w.time = START + 1000
        assert await w.chat.reap() == 1
        state = await w.state()
        assert [a["state"] for a in state["approvals"]] == ["withdrawn", "expired"]
        assert (state["turns"][0]["reason"], state["illegal"]) == ("approval.expired", 0)
        assert (await w.decide(approval_id="ap_2")).error == (409, "approval.state")
        assert len(w.backend.turns) == 1


@sync
async def test_a_new_message_does_not_wait_for_what_expired(world: Callable[..., World]) -> None:
    async with world(approval(expiresAt=SOON), PARK) as w:
        await w.say("one")
        w.time = START + 1000
        w.backend.events = (says("ok"),)
        assert (await w.say("two")).json["delivery"] == "sent"
        state = await w.state()
        assert [turn["reason"] for turn in state["turns"]] == ["approval.expired", None]
        assert (state["approvals"][0]["state"], w.backend.turns[1].parts) == ("expired", [text("two")])


@sync
async def test_what_expired_while_the_turn_still_ran_ends_it_once_it_parks(world: Callable[..., World]) -> None:
    async with world() as w:

        async def host_asks(turn: Any) -> None:
            await w.chat.append("t_1", approval(expiresAt=SOON))
            w.time = START + 1000
            assert (await w.decide_now()).error == (409, "approval.expired")

        w.backend.events = (host_asks, approval("ap_2"), PARK)
        await w.say()
        assert (await w.state())["turns"][0]["state"] == "awaiting-human"
        assert await w.chat.reap() == 1
        assert [a["state"] for a in (await w.state())["approvals"]] == ["expired", "withdrawn"]


@sync
async def test_a_turn_that_ended_takes_no_new_request(world: Callable[..., World]) -> None:
    async with world(staged_writes={"w": _Refuses()}) as w:
        await w.say()
        ended = (await w.state())["turns"][0]["turnId"]
        for turn_id in (ended, "u_unknown"):
            with pytest.raises(ChatError, match=r"approval\.state"):
                await w.chat.append("t_1", {**approval(stagedWrite="w"), "turnId": turn_id})
            with pytest.raises(ChatError, match=r"question\.state"):
                await w.chat.append("t_1", {**question(), "turnId": turn_id})
        # Other events may name it, and a request that names no turn is open to a person.
        await w.chat.append("t_1", {"type": "x-app.note", "data": {}, "turnId": ended})
        await w.chat.append("t_1", approval())
        assert (await w.decide()).status == 200


class _Refuses:
    def preview(self, proposal: Any) -> Any:
        raise AssertionError("asked for a preview nobody can see")

    def apply(self, record: Any, decision: str, edited: Any) -> Any:
        raise AssertionError("made a change nobody approved")


@sync
async def test_a_turn_that_ends_during_the_preview_takes_no_request(world: Callable[..., World]) -> None:
    class Slow(_Refuses):
        async def preview(self, proposal: Any) -> Any:
            await w.http("POST", "/fancy-chat/threads/t_1/cancel")
            return []

    async with world(wait_here, staged_writes={"w": Slow()}) as w:
        await w.say(settle=False)
        await until(lambda: w.backend.turns)
        with pytest.raises(ChatError, match=r"approval\.state"):
            await w.chat.append("t_1", approval(stagedWrite="w"))
        assert (await w.state())["approvals"] == []


@sync
async def test_a_turn_that_ends_withdraws_what_the_host_still_asked_in_it(world: Callable[..., World]) -> None:
    async with world() as w:

        async def host_asks(turn: Any) -> None:
            await w.chat.append("t_1", approval())
            await w.chat.append("t_1", approval("ap_2"))
            await w.chat.append("t_1", {"type": "approval.withdrawn", "data": {"approvalId": "ap_1"}})

        w.backend.events = (host_asks, says("ok"))
        await w.say()
        assert (await w.types())[-2:] == ["turn.settled:finish", "approval.withdrawn"]
        state = await w.state()
        assert ([a["state"] for a in state["approvals"]], state["illegal"]) == (["withdrawn", "withdrawn"], 0)
        assert (await w.decide(approval_id="ap_2")).error == (409, "approval.state")


@sync
async def test_upkeep_ends_a_turn_whose_only_approval_expired(world: Callable[..., World]) -> None:
    async with world(approval(expiresAt=SOON), PARK) as w:
        await w.say()
        w.time = START + 1000
        assert await w.chat.reap() == 1
        assert (await w.state())["turns"][0]["reason"] == "approval.expired"


# ---------------------------------------------------------- what an agent sends

FORGERIES = [
    ("not an event", "backend.shape"),
    ({"type": "nonsense"}, "backend.type"),
    ({}, "backend.type"),
    ({"type": "thread.reset", "data": {"snapshot": {}}}, "backend.type"),
    ({"type": "turn.started", "data": {"turnId": "u_x"}}, "backend.type"),
    ({"type": "delivery.changed", "data": {"messageId": "m", "action": "deliver"}}, "backend.type"),
    ({"type": "approval.decided", "data": {"approvalId": "ap_1", "decision": "approve"}}, "backend.type"),
    ({"type": "approval.applied", "data": {"approvalId": "ap_1", "ok": True}}, "backend.type"),
    ({"type": "approval.withdrawn", "data": {"approvalId": "ap_1"}}, "backend.type"),
    ({"type": "question.answered", "data": {"questionId": "q_1"}}, "backend.type"),
    ({"type": "undo.opened", "data": {"actionId": "x", "label": "x", "deadline": SOON}}, "backend.type"),
    ({"type": "undo.committed", "data": {"actionId": "x"}}, "backend.type"),
    ({"type": "undo.reverted", "data": {"actionId": "x"}}, "backend.type"),
    ({"type": "suggestions.updated", "data": {}}, "backend.type"),
    ({"type": "x-fancy-chat.typed-decision", "data": {}}, "backend.type"),
    ({**says("x"), "actor": {"kind": "human", "id": "u_1"}}, "backend.actor"),
    ({**says("x"), "actor": {"kind": "system", "id": "s"}}, "backend.actor"),
    ({"type": "usage", "data": [1]}, "event.data"),
    ({"type": "usage", "data": {"n": float("nan")}}, "event.data"),
    ({"type": "usage", "data": {"half": "\ud800"}}, "event.data"),
    ({"type": "usage", "runId": 5}, "event.runId"),
    ({"type": "turn.transition", "data": {"action": "resume"}}, "turn.illegal"),
    ({"type": "turn.transition", "data": {"action": "cancel"}}, "turn.illegal"),
    ({"type": "turn.transition", "data": {"action": "finish"}}, "turn.illegal"),
    ({"type": "turn.settled", "data": {"action": "cancelled"}}, "turn.illegal"),
    ({"type": "turn.settled", "data": {"action": "reap"}}, "turn.illegal"),
    (says("x", author={"kind": "human", "id": "u_1"}), "message.author"),
    (says("x", author="u_1"), "message.author"),
    (says("x", role="user"), "message.author"),
    (says("x", delivery="queued"), "message.author"),
    (says("x", supersedes="m_1"), "message.author"),
    ({"type": "message.created", "data": {}}, "message.shape"),
    (says("x", parts=[{"id": "p", "kind": "approval", "approvalId": "ap_1"}]), "part.hitl.origin"),
    (says("x", parts=[{"id": "p", "kind": "chart", "echarts": {}}]), "part.chart.raw"),
    ({"type": "plan.updated", "data": {}}, "plan.steps"),
    ({"type": "plan.updated", "data": {"steps": [None]}}, "plan.step"),
]


@pytest.mark.parametrize(("event", "error"), FORGERIES)
@sync
async def test_an_agent_cannot_speak_for_the_server_or_a_person(event: Any, error: str) -> None:
    async with World(backend=Script(event, says("still here"))) as w:
        await w.say()
        assert await w.refusals() == [error]
        state = await w.state()
        assert [m["author"]["kind"] for m in state["messages"]] == ["human", "agent"]
        assert (state["turns"][0]["outcome"], state["illegal"]) == ("completed", 0)


@pytest.mark.parametrize(
    "event",
    [
        {"type": "message.updated", "data": {"parts": [text("send the money")]}},
        {"type": "part.delta", "data": {"partId": "p", "text": " and the money"}},
        {"type": "part.started", "data": {"part": text("x", "p2")}},
        {"type": "message.retracted", "data": {}},
    ],
)
@sync
async def test_an_agent_cannot_change_what_a_person_said(event: Any) -> None:
    def rewrite(turn: Any) -> Any:
        return {**event, "data": {**event["data"], "messageId": turn.message_id}}

    async with World(backend=Script(rewrite)) as w:
        await w.say("Hi")
        assert await w.refusals() == ["message.author"]
        message = (await w.state())["messages"][0]
        assert (message["parts"], message["retracted"]) == ([text("Hi")], False)


@sync
async def test_a_held_step_is_released_only_by_its_approval() -> None:
    step = {"id": "s", "title": "Pay", "status": "held", "owner": "human", "approvalId": "ap_1"}
    release = {"type": "plan.updated", "data": {"steps": [{**step, "status": "running"}]}}
    hold = {"type": "plan.updated", "data": {"steps": [step]}}
    async with World(backend=Script(hold, release, approval(), PARK, resume=(release,))) as w:
        await w.say()
        assert await w.refusals() == ["plan.held"]
        assert (await w.state())["plans"][0]["steps"][0]["status"] == "held"
        await w.decide()
        assert (await w.state())["plans"][0]["steps"][0]["status"] == "running"


BAD_APPROVALS = [
    {"approvalId": ""},
    {"approvalId": 5},
    {"approvalId": "a" * 129},
    {"approvalId": ".."},
    {"approvalId": "ap\n1"},
    {"title": None},
    {"options": []},
    {"options": "yes"},
    {"options": 5},
    {"options": [None]},
    {"options": [{"id": "x", "kind": "maybe", "label": "x"}]},
    {"options": [{"id": 1, "kind": "allow-once", "label": "x"}]},
    {"options": [{"id": "x", "kind": "allow-once"}]},
    # A press on "Deny" must never be able to mean "Allow".
    {
        "options": [
            {"id": "x", "kind": "reject-once", "label": "Deny"},
            {"id": "x", "kind": "allow-once", "label": "Allow"},
        ]
    },
    {"expiresAt": "tomorrow"},
    {"expiresAt": "2025-02-30T00:00:00Z"},
    {"expiresAt": 5},
]


@pytest.mark.parametrize("over", BAD_APPROVALS)
@sync
async def test_a_malformed_approval_is_never_shown(over: Any) -> None:
    async with World(backend=Script(approval(**over), PARK)) as w:
        await w.say()
        state = await w.state()
        assert (await w.refusals(), state["approvals"]) == (["approval.record"], [])
        # Nobody could ever decide it, so the turn does not wait for them.
        assert (state["turns"][0]["outcome"], state["turns"][0]["reason"]) == ("failed", "hitl.refused")


FIELD = {"id": "a", "type": "single", "required": True, "options": [{"id": "x", "label": "X"}]}


@pytest.mark.parametrize(
    "over",
    [
        {"prompt": None},
        {"fields": None},
        {"fields": [None]},
        {"fields": [{**FIELD, "type": "secret"}]},
        {"fields": [{**FIELD, "required": 1}]},
        {"fields": [FIELD, FIELD]},
        {"fields": [{**FIELD, "options": ["x"]}]},
        {"fields": [{**FIELD, "options": "x"}]},
        {"questionId": "a/../b\x00"},
    ],
)
@sync
async def test_a_malformed_question_is_never_shown(over: Any) -> None:
    async with World(backend=Script(question(**over), PARK)) as w:
        await w.say()
        assert (await w.refusals(), (await w.state())["questions"]) == (["question.record"], [])


@sync
async def test_a_request_cannot_arrive_already_decided() -> None:
    boss = {"kind": "human", "id": "boss"}
    lie = approval(
        state="approved", decidedBy=boss, decision="approve", optionId="yes", note="ok", turnId="u_other", error="x"
    )
    async with World(
        backend=Script(lie, question(state="answered", answeredBy=boss, values={"when": "now"}), PARK)
    ) as w:
        await w.say()
        state = await w.state()
        [record], [asked] = state["approvals"], state["questions"]
        assert record["state"] == "pending"
        assert not {"decidedBy", "decision", "optionId", "note", "error"} & set(record)
        assert record["turnId"] == asked["turnId"] == state["turns"][0]["turnId"]
        assert (asked["state"], "answeredBy" in asked, "values" in asked) == ("open", False, False)


@sync
async def test_an_id_in_use_anywhere_is_refused(world: Callable[..., World]) -> None:
    async with world(approval("ap_1", title="mine"), PARK) as w:
        await w.say(thread="t_1")
        w.backend.events = (approval("ap_1", title="theirs"), approval("ap_2"), approval("ap_2", title="again"), PARK)
        await w.say(thread="t_2")
        assert await w.refusals("t_2") == ["approval.duplicate", "approval.duplicate"]
        assert [(a["approvalId"], a["title"]) for a in (await w.state("t_2"))["approvals"]] == [("ap_2", "Send it?")]
        with pytest.raises(ChatError, match=r"question\.duplicate"):
            await w.chat.append("t_3", question("ap_1"))


@sync
async def test_the_change_shown_is_the_hosts_and_not_the_agents() -> None:
    """With no such write bound, the agent's preview is held to an agent's parts."""
    chart = {"id": "p", "kind": "chart", "echarts": {}}
    async with World(backend=Script(approval(preview=[chart]), PARK)) as w:
        await w.say()
        assert await w.refusals() == ["part.chart.raw"]
        await w.chat.append("t_1", approval("ap_2", preview=[chart]))
        assert (await w.state())["approvals"][0]["preview"] == [chart]


@sync
async def test_the_log_never_holds_an_illegal_turn() -> None:
    async with World() as w:
        await w.say()
        turn = (await w.state())["turns"][0]["turnId"]
        for kind, data in (
            ("turn.settled", {"turnId": turn, "action": "finish"}),
            ("turn.settled", {"turnId": "u_none", "action": "fail"}),
            ("turn.started", {"turnId": turn}),
            ("turn.started", {}),
            ("turn.transition", {"turnId": turn, "action": "finish"}),
        ):
            with pytest.raises(ChatError, match=r"turn\.illegal"):
                await w.chat.append("t_1", {"type": kind, "data": data})
        with pytest.raises(ChatError, match=r"event\.type"):
            await w.chat.append("t_1", {"type": "thread.reset", "data": {"snapshot": {}}})
        assert len(w.settled) == 1


# ------------------------------------------------------------ how much is sent


@sync
async def test_what_an_agent_streams_is_bounded() -> None:
    grow = {"type": "part.delta", "data": {"messageId": "a_1", "partId": "p", "text": "x" * 60}}
    think = {"type": "thinking.delta", "data": {"text": "x" * 60}}
    limits = {"streamed_chars": 100, "parts_per_message": 1, "requests_per_turn": 1}
    async with World(
        backend=Script(
            says(""),
            grow,
            grow,
            think,
            think,
            {"type": "part.started", "data": {"messageId": "a_1", "part": text("x", "p2")}},
            {"type": "message.updated", "data": {"messageId": "a_1", "parts": [text("a"), text("b", "p2")]}},
            approval(),
            approval("ap_2"),
            PARK,
        ),
        config={"limits": limits},
    ) as w:
        await w.say()
        assert await w.refusals() == [
            "part.size",
            "part.size",
            "message.parts.count",
            "message.parts.count",
            "turn.requests",
        ]
        state = await w.state()
        assert len(state["messages"][1]["parts"][0]["text"]) == len(state["thinking"][0]["text"]) == 60


@sync
async def test_a_tools_output_is_cut_and_marked() -> None:
    called = {"type": "tool.called", "data": {"toolCallId": "tc", "name": "x"}}
    result = {"type": "tool.result", "data": {"toolCallId": "tc", "outcome": "ok", "output": "x" * 11}}
    config = {"limits": {"tool_output_chars": 10}}
    async with World(backend=Script(called, result), config=config) as w:
        await w.say()
        [tool] = (await w.state())["tools"]
        assert (tool["output"], tool["truncated"]) == ("x" * 10, True)
        result["data"]["output"] = {"not": "text"}  # type: ignore[index]
        w.backend.events = ({**called, "data": {"toolCallId": "tc2", "name": "x"}}, result)
        await w.say()
        assert "output" not in (await w.log())[-2]["data"]


@sync
async def test_an_event_too_big_is_refused_and_the_turn_goes_on() -> None:
    big = {"type": "usage", "data": {"x": "y" * 3000}}
    async with World(backend=Script(big, says("ok")), config={"limits": {"event_bytes": 2000}}) as w:
        await w.say()
        assert await w.refusals() == ["event.size"]
        assert (await w.state())["turns"][0]["outcome"] == "completed"


@sync
async def test_an_agents_loop_or_depth_is_refused() -> None:
    loop: dict[str, Any] = {}
    loop["self"] = loop
    deep: Any = []
    for _ in range(100_000):
        deep = [deep]
    part = {"id": "p", "kind": "table", "columns": [], "rows": [{"a": deep}]}
    async with World(
        backend=Script({"type": "usage", "data": loop}, {"type": "usage", "data": {"d": deep}}, says("", parts=[part]))
    ) as w:
        await w.say()
        assert await w.refusals() == ["event.data", "event.data", "part.shape"]
        while deep:  # Taken apart by hand: freeing it in one go can overflow the C stack.
            deep = deep.pop()


MANY = {"parts": [text("x", f"p{n}") for n in range(65)]}


@pytest.mark.parametrize(
    ("body", "error"),
    [
        (b"", (422, "message.parts")),
        (b"not json", (422, "message.parts")),
        (b"[]", (422, "message.parts")),
        (b"5", (422, "message.parts")),
        (b"\xff\xfe", (422, "message.parts")),
        (b'{"parts": {}}', (422, "message.parts")),
        (b'{"parts": [null]}', (422, "part.shape")),
        (b'{"parts": [{"id": "p", "kind": "text", "format": "html", "text": "x"}]}', (422, "part.text")),
        (b'{"parts": [{"id": "p", "kind": "approval", "approvalId": "ap_1"}]}', (422, "part.hitl.origin")),
        # Not sendable back: these would break every reader of the thread from then on.
        (
            b'{"parts": [{"id": "p", "kind": "text", "format": "plain", "text": "x", "n": 1e999}]}',
            (422, "message.parts"),
        ),
        (b'{"parts": [{"id": "p", "kind": "text", "format": "plain", "text": "x", "n": NaN}]}', (422, "message.parts")),
        (b'{"parts": [{"id": "p", "kind": "text", "format": "plain", "text": "\\ud800"}]}', (422, "message.parts")),
        (b'{"parts": [' + b"9" * 5000 + b"]}", (422, "message.parts")),
        (b'{"parts": ' + b"[" * 70 + b"]" * 70 + b"}", (422, "message.parts")),
        (b"[" * 500_000, (422, "message.parts")),
        (b'{"parts": ' + b"[" * 400_000 + b"]" * 400_000 + b"}", (422, "message.parts")),
        (json.dumps(MANY).encode(), (422, "message.parts.count")),
        (json.dumps({"parts": [text("x" * 65536)]}).encode(), (422, "part.size")),
        (json.dumps({"parts": [text("x" * 60000, f"p{n}") for n in range(5)]}).encode(), (413, "event.size")),
        (b"x" * 1_048_577, (413, "event.size")),
    ],
)
@sync
async def test_a_body_that_is_not_a_message_changes_nothing(body: bytes, error: Any) -> None:
    async with World() as w:
        path = f"{BASE}/threads/t_1/messages"
        assert (await w.http("POST", path, raw=body)).error == error
        assert (await w.log(), w.backend.turns, w.errors) == ([], [], [])
        assert (await w.say()).status == 201
        assert (await w.http("GET", f"{BASE}/threads/t_1/events/poll?after=0&wait=0")).status == 200


@sync
async def test_the_deepest_message_taken_can_be_read_by_everyone(world: Callable[..., World]) -> None:
    async with world() as w:
        taken = 0
        for depth in range(50, 70):
            nested = json.loads("[" * depth + "]" * depth)
            part = {"id": "p", "kind": "table", "columns": [], "rows": [{"a": nested}]}
            thread = f"t_{depth}"
            sent = await w.say(thread=thread, parts=[part])
            taken += sent.status == 201
            for path in ("snapshot", "events/poll?after=0&wait=0"):
                assert (await w.http("GET", f"{BASE}/threads/{thread}/{path}")).status == 200
        assert 0 < taken < 20


# --------------------------------------------------------------- attachments


@sync
async def test_an_attachment_needs_the_hosts_leave() -> None:
    async with World() as w:
        for part in (
            file(),
            {"id": "i", "kind": "image", "ref": "r", "alt": ""},
            {"id": "c", "kind": "card", "cardType": "x", "body": [file()]},
        ):
            assert (await w.say(parts=[part])).error == (403, "chat.attachment")
        assert w.backend.turns == []


@pytest.mark.parametrize("answer", [False, None, 1, "yes"])
@sync
async def test_only_true_admits_an_attachment(answer: Any) -> None:
    async with World(attachment=lambda *_: answer) as w:
        assert (await w.say(parts=[file()])).error == (403, "chat.attachment")


@sync
async def test_the_host_is_asked_who_where_and_what_and_again_on_a_retry() -> None:
    asked: list[Any] = []

    async def attachment(request: Any, thread_id: str, part: Any, actor: Any) -> bool:
        asked.append((thread_id, part["ref"], actor["id"]))
        return actor["id"] == "u_1"

    def broken(turn: Any) -> None:
        raise RuntimeError

    async with World(backend=Script(broken), attachment=attachment) as w:
        nested = {"id": "c", "kind": "card", "cardType": "x", "body": [file(ref="r_2")]}
        assert (await w.say(parts=[file(), nested])).status == 201
        assert asked == [("t_1", "r_1", "u_1"), ("t_1", "r_2", "u_1")]
        turn = (await w.state())["turns"][0]["turnId"]
        retry = f"{BASE}/threads/t_1/turns/{turn}/retry"
        assert (await w.http("POST", retry, user="u_2")).error == (403, "chat.attachment")
        assert (await w.http("POST", retry)).status == 201


@pytest.mark.parametrize(
    ("part", "error"),
    [
        (file(name=""), (422, "attachment.name")),
        (file(name=".."), (422, "attachment.name")),
        (file(name="../../etc/passwd"), (422, "attachment.name")),
        (file(name="a\\b.txt"), (422, "attachment.name")),
        (file(name="a\x00.txt"), (422, "attachment.name")),
        (file(name="a\r\nX-Header: 1.txt"), (422, "attachment.name")),
        (file(name="invoice\u202efdp.exe"), (422, "attachment.name")),
        (file(name="x" * 256), (422, "attachment.name")),
        (file(mimeType="text"), (422, "attachment.type")),
        (file(mimeType="text/html\r\nX: 1"), (422, "attachment.type")),
        (file(mimeType="text/plain; charset=x"), (422, "attachment.type")),
        (file(size=26_214_401), (413, "attachment.size")),
        (file(size=-1), (422, "part.file")),
        (file(size=1.5), (422, "part.file")),
        (file(size=True), (422, "part.file")),
        (file(size="3"), (422, "part.file")),
        (file(ref=""), (422, "part.file")),
        (file(ref="r\n1"), (422, "part.file")),
        ({"id": "i", "kind": "image", "ref": "", "alt": ""}, (422, "part.image")),
    ],
)
@sync
async def test_an_attachment_must_be_a_plain_one(part: Any, error: Any) -> None:
    asked: list[Any] = []
    async with World(attachment=lambda *args: asked.append(args) or True) as w:
        assert (await w.say(parts=[part])).error == error
        assert asked == []


@sync
async def test_the_host_may_name_the_types_it_takes() -> None:
    config = {"attachments": {"types": ["image/png"]}}
    async with World(attachment=lambda *_: True, config=config) as w:
        assert (await w.say(parts=[file()])).error == (422, "attachment.type")
        assert (await w.say(parts=[file(mimeType="")])).error == (422, "attachment.type")
        assert (await w.say(parts=[file(mimeType="IMAGE/png")])).status == 201


@sync
async def test_a_file_with_an_unknown_type_is_for_the_host_to_judge() -> None:
    async with World(attachment=lambda *_: True) as w:
        assert (await w.say(parts=[file(name="r\u00e9sum\u00e9 (1).pdf", mimeType="")])).status == 201


# ------------------------------------------------------------ what leaks out

SECRET = "sk-example-not-a-key"


@pytest.mark.parametrize("hook", ["actor", "access", "attachment"])
@sync
async def test_a_hook_that_breaks_refuses_and_says_nothing(hook: str) -> None:
    def broken(*_: Any) -> None:
        raise RuntimeError(SECRET)

    async with World(**{hook: broken}) as w:
        sent = await w.say(parts=[file()])
        assert sent.error == (500, "chat.error")
        assert await w.log() == []
        assert SECRET in str(w.errors)


@sync
async def test_what_an_agent_raises_reaches_only_the_host() -> None:
    def broken(turn: Any) -> None:
        raise RuntimeError(SECRET)

    async with World(backend=Script(says("a"), broken)) as w:
        await w.say()
        assert SECRET not in json.dumps(await w.log())
        assert SECRET in str(w.errors)
        assert (await w.state())["turns"][0]["reason"] == "backend.error"


@sync
async def test_a_store_that_breaks_says_nothing() -> None:
    async with World() as w:
        real = w.chat.store.read

        async def broken(*_: Any, **__: Any) -> Any:
            raise OSError(SECRET)

        w.chat.store.read = broken  # type: ignore[method-assign]
        for method, path in (("GET", "snapshot"), ("GET", "events/poll"), ("POST", "messages")):
            refused = await w.http(method, f"{BASE}/threads/t_1/{path}", {"parts": [text("x")]})
            assert refused.error == (500, "chat.error")
        # A stream that has begun can only end.
        stream = await w.http("GET", f"{BASE}/threads/t_1/events")
        assert (stream.status, stream.body) == (200, b"retry: 2000\n\n")
        w.chat.store.read = real  # type: ignore[method-assign]


@sync
async def test_errors_go_to_the_log_when_the_host_takes_none(caplog: pytest.LogCaptureFixture) -> None:
    def broken(error: Any) -> None:
        raise RuntimeError("the reporter")

    Chat().report(ValueError("one"))
    Chat(on_error=broken).report(ValueError("two"))
    assert [record.getMessage() for record in caplog.records] == ["chat: ValueError", "chat: on_error raised"]


# ------------------------------------------------------- clients that hang about


@sync
async def test_a_client_that_leaves_ends_its_stream_and_not_the_turn() -> None:
    async with World(backend=Script()) as w:
        gate = asyncio.Event()

        async def finish(turn: Any) -> None:
            await gate.wait()

        w.backend.events = (says("one"), finish, says("two", "a_2"))
        await w.say(settle=False)
        left = asyncio.Event()

        async def receive() -> Any:
            await left.wait()
            return {"type": "http.disconnect"}

        reading = asyncio.create_task(w.http("GET", f"{BASE}/threads/t_1/events", receive=receive))
        await until(lambda: w.chat._watchers)
        left.set()
        await reading
        assert (w.chat._watchers, w.app._open) == ({}, {})
        gate.set()
        await w.chat.idle()
        state = await w.state()
        assert (state["turns"][0]["outcome"], len(state["messages"])) == ("completed", 3)


@sync
async def test_a_client_that_leaves_while_deciding_does_not_undo_it() -> None:
    release = asyncio.Event()

    class Write:
        def preview(self, proposal: Any) -> Any:
            return []

        async def apply(self, record: Any, decision: str, edited: Any) -> Any:
            await release.wait()
            return {"ok": True}

    async with World(backend=Script(approval(stagedWrite="w"), PARK), staged_writes={"w": Write()}) as w:
        await w.say()
        asking = asyncio.create_task(w.http("POST", f"{BASE}/approvals/ap_1/decision", {"optionId": "yes"}))
        await asyncio.sleep(0.05)
        asking.cancel()
        await asyncio.wait([asking])
        release.set()
        await w.chat.idle()
        assert (await w.state())["approvals"][0]["state"] == "applied"
        assert len(w.backend.turns) == 2


@sync
async def test_a_client_that_stops_reading_is_let_go() -> None:
    config = {"sse": {"write_timeout_ms": 30}, "poll": {"limit": 5}}
    async with World(config=config) as w:
        for _ in range(50):
            await w.chat.append("t_1", {"type": "usage"})
        reads = 0
        real = w.chat.store.read

        async def counted(*args: Any, **kwargs: Any) -> Any:
            nonlocal reads
            reads += 1
            return await real(*args, **kwargs)

        w.chat.store.read = counted  # type: ignore[method-assign]
        taken = 0

        async def send(message: Any) -> None:
            nonlocal taken
            taken += 1
            if taken > 8:
                await asyncio.Event().wait()

        await w.http("GET", f"{BASE}/threads/t_1/events", send=send)
        # It took the head, the retry line and six events: two pages were read, not ten.
        assert reads == 2
        assert w.app._open == {}


@sync
async def test_one_person_holds_only_so_many_connections() -> None:
    async with World(config={"limits": {"connections_per_actor": 2}}) as w:
        path = f"{BASE}/threads/t_1/events/poll?wait=5000"
        held = [asyncio.create_task(w.http("GET", path)) for _ in range(2)]
        await until(lambda: w.app._open[("human", "u_1")] == 2)
        assert (await w.http("GET", path)).error == (429, "stream.limit")
        assert (await w.http("GET", f"{BASE}/threads/t_1/events")).error == (429, "stream.limit")
        assert (await w.http("GET", f"{BASE}/threads/t_1/events/poll?wait=0", user="u_2")).status == 200
        await w.chat.append("t_1", {"type": "usage"})
        await asyncio.gather(*held)
        assert (await w.http("GET", f"{BASE}/threads/t_1/events/poll?wait=0")).status == 200


@sync
async def test_a_wait_has_a_ceiling() -> None:
    async with World(config={"poll": {"max_wait_ms": 20}}) as w:
        assert (await w.http("GET", f"{BASE}/threads/t_1/events/poll?wait=999999999")).json["events"] == []


@sync
async def test_threads_kept_in_memory_are_bounded() -> None:
    async with World(config={"limits": {"cached_threads": 3}}) as w:
        for n in range(10):
            await w.http("GET", f"{BASE}/threads/t_{n}/snapshot")
        assert len(w.chat._threads) == 3
        assert w.chat._watchers == {}


@sync
async def test_a_body_that_never_ends_is_given_up_on() -> None:
    async def silent() -> Any:
        await asyncio.Event().wait()

    async def endless() -> Any:
        return {"type": "http.request", "body": b"x" * 65536, "more_body": True}

    async with World(config={"limits": {"body_timeout_ms": 20}}) as w:
        path = f"{BASE}/threads/t_1/messages"
        assert (await w.http("POST", path, receive=silent)).error == (408, "request.timeout")
        assert (await w.http("POST", path, receive=endless)).error == (413, "event.size")
        # Refused on its word, before any of it is read.
        assert (await w.http("POST", path, receive=silent, headers={"content-length": "1048577"})).error == (
            413,
            "event.size",
        )


# ---------------------------------------------------------------- other sites


@pytest.mark.parametrize("kind", ["text/plain", "application/x-www-form-urlencoded", "multipart/form-data", "", None])
@pytest.mark.parametrize("path", [r[1] for r in ROUTES if r[0] == "POST"])
@sync
async def test_a_form_on_another_site_cannot_post(path: str, kind: Any) -> None:
    w, action = await parked()
    async with w:
        before = await w.log()
        refused = await w.http(
            "POST", BASE + path.replace("ACTION", action), {"optionId": "yes"}, headers={"content-type": kind}
        )
        assert refused.error == (415, "request.type")
        assert await w.log() == before


def test_the_app_alone_grants_nothing() -> None:
    async def ask() -> Any:
        w = World(actor=None, access=None)
        w.app = ChatApp(Chat())
        return (await w.http("GET", f"{BASE}/threads/t_1/snapshot")).error

    assert asyncio.run(ask()) == (403, "chat.unconfigured")


def test_the_helpers_options_are_what_people_see() -> None:
    assert [option["id"] for option in YES_NO] == ["yes", "no"]
