"""Backend display metadata survives storage without becoming an identity."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

import pytest

from fancy_chat import MemoryStore, SqliteStore, project_thread
from support import PARK, Script, World, approval, says, sync


@pytest.fixture(params=["memory", "sqlite"])
def store_kind(request: pytest.FixtureRequest) -> str:
    return str(request.param)


def store_for(kind: str, path: Any) -> Any:
    return MemoryStore() if kind == "memory" else SqliteStore(path / "chat.sqlite")


def labeled(actor: dict[str, Any]) -> Script:
    return Script(*({**event, "actor": actor} for event in (says("Hello", "reply"), approval(), PARK)))


@pytest.mark.parametrize(
    ("label", "kept"),
    [
        ("Guide", "Guide"),
        ("Zoë Example", "Zoë Example"),
        ("0", "0"),
        (" ", " "),
        ("", None),
        (42, None),
        (False, None),
        (None, None),
        (["name"], None),
        ({"name": "Guide"}, None),
    ],
)
@sync
async def test_backend_label_events_live_state_and_replay(
    store_kind: str, tmp_path: Any, label: Any, kept: str | None
) -> None:
    actor = {"kind": "agent", "id": "guide", "label": label, "avatar": "discard", "permissions": {"decide": True}}
    expected = {"kind": "agent", "id": "guide", **({"label": kept} if kept is not None else {})}
    async with World(store_for(store_kind, tmp_path), labeled(actor)) as world:
        assert (await world.say()).status == 201
        events = await world.log()
        agent_events = [event for event in events if event["actor"]["id"] == "guide"]
        assert len(agent_events) == 3
        assert all(event["actor"] == expected for event in agent_events)
        assert not await world.refusals()
        assert (await world.state())["messages"][1]["author"] == expected
        assert project_thread(events).state["messages"][1]["author"] == expected


@sync
async def test_no_backend_label_preserves_the_prior_shape(store_kind: str, tmp_path: Any) -> None:
    async with World(
        store_for(store_kind, tmp_path), labeled({"kind": "agent", "id": "guide", "ignored": True})
    ) as world:
        await world.say()
        assert (await world.state())["messages"][1]["author"] == {"kind": "agent", "id": "guide"}


@sync
async def test_label_checkpoint_reset_and_store_reload(store_kind: str, tmp_path: Any) -> None:
    actor = {"kind": "agent", "id": "guide", "label": "Guide"}
    store = store_for(store_kind, tmp_path)
    async with World(store, labeled(actor)) as world:
        await world.say()
        await store.prune("t_1", 1)
        page = await store.read("t_1", 0, limit=100, max_bytes=10**6)
        assert page.reset is not None
        assert page.reset["messages"][1]["author"] == actor
        reset = (await world.http("GET", "/fancy-chat/threads/t_1/events/poll?after=0&wait=0")).json["events"]
        assert reset[0]["type"] == "thread.reset"
        assert project_thread(reset).state["messages"][1]["author"] == actor
    reopened = store_for("sqlite", tmp_path) if store_kind == "sqlite" else store
    async with World(reopened) as world:
        assert (await world.state())["messages"][1]["author"] == actor


@sync
async def test_labels_do_not_change_message_ownership_or_supersede(store_kind: str, tmp_path: Any) -> None:
    who = {"kind": "human", "id": "owner", "label": "Before"}
    async with World(
        store_for(store_kind, tmp_path),
        labeled({"kind": "agent", "id": "guide", "label": "Guide"}),
        actor=lambda request: dict(who),
    ) as world:
        first = (await world.say("First")).json["messageId"]
        queued = (await world.say("Queued")).json["messageId"]
        who["id"] = "other"
        assert (await world.http("DELETE", f"/fancy-chat/threads/t_1/queue/{queued}")).status == 403
        assert (await world.say("Edit", supersedes=first)).status == 422
        who.update(id="owner", label="After")
        assert (await world.http("DELETE", f"/fancy-chat/threads/t_1/queue/{queued}")).status == 200
        assert (await world.say("Edit", supersedes=first)).status == 201


@sync
async def test_approval_actor_labels_do_not_replace_kind_and_id(store_kind: str, tmp_path: Any) -> None:
    async with World(
        store_for(store_kind, tmp_path),
        Script(approval(), PARK),
        actor=lambda request: {"kind": "human", "id": "owner", "label": "Current"},
    ) as world:
        await world.say()
        assert (await world.decide()).status == 200
        events = await world.log()
        for event in events:
            if event["type"] == "approval.decided":
                event["data"]["decidedBy"]["label"] = "Earlier"
        assert project_thread(events).state["approvals"][0]["state"] == "approved"
        for field, value in [("id", "other"), ("kind", "agent")]:
            bad = deepcopy(events)
            for event in bad:
                if event["type"] == "approval.decided":
                    event["data"]["decidedBy"][field] = value
            assert project_thread(bad).state["illegal"] > 0
