"""What any store must do, asked of both."""

from __future__ import annotations

import asyncio
import sqlite3
from typing import Any

import pytest

from fancy_chat import Chat, DuplicateRecordError, MemoryStore, SeqConflictError, SqliteStore, UndoAction
from support import START, new_store, sync, text


@pytest.fixture(params=["memory", "sqlite"])
def kind(request: pytest.FixtureRequest) -> str:
    return str(request.param)


def event(name: str = "usage", **data: Any) -> dict[str, Any]:
    actor = {"kind": "system", "id": "s"}
    return {
        "v": 1,
        "seq": 0,
        "threadId": "t",
        "at": "2025-11-15T09:46:40.000Z",
        "type": name,
        "actor": actor,
        "data": data,
    }


def ask(record_id: str) -> dict[str, Any]:
    return event("approval.requested", approval={"approvalId": record_id})


async def seqs(store: Any, after: int = 0, limit: int = 100, max_bytes: int = 10**6, thread: str = "t") -> list[int]:
    return [e["seq"] for e in (await store.read(thread, after, limit=limit, max_bytes=max_bytes)).events]


@sync
async def test_events_are_numbered_and_only_the_next_is_taken(kind: str, tmp_path: Any) -> None:
    store = new_store(kind, tmp_path) or MemoryStore()
    stored = await store.append("t", [event(), event()], after=0, now_ms=1)
    assert [e["seq"] for e in stored] == [1, 2]
    for wrong in (0, 1, 3):
        with pytest.raises(SeqConflictError):
            await store.append("t", [event()], after=wrong, now_ms=1)
    assert await seqs(store) == [1, 2]
    assert await seqs(store, 1) == [2]
    assert await seqs(store, 2) == await seqs(store, thread="other") == []
    await store.close()


@sync
async def test_a_page_is_bounded_and_never_empty_while_there_is_more(kind: str, tmp_path: Any) -> None:
    store = new_store(kind, tmp_path) or MemoryStore()
    await store.append("t", [event(big="x" * 1000) for _ in range(5)], after=0, now_ms=1)
    assert await seqs(store, limit=3) == [1, 2, 3]
    assert await seqs(store, max_bytes=2500) == [1, 2]
    assert await seqs(store, 2, max_bytes=1) == [3]
    await store.close()


@sync
async def test_an_id_belongs_to_one_thread_and_the_append_is_all_or_nothing(kind: str, tmp_path: Any) -> None:
    store = new_store(kind, tmp_path) or MemoryStore()
    await store.append("t", [ask("ap_1")], after=0, now_ms=1)
    asked = event("question.asked", question={"questionId": "ap_1"})
    for events in ([event(), ask("ap_1")], [event(), asked], [ask("ap_2"), ask("ap_2")]):
        with pytest.raises(DuplicateRecordError) as raised:
            await store.append("t_2", events, after=0, now_ms=1)
        assert raised.value.record_id in ("ap_1", "ap_2")
    assert await seqs(store, thread="t_2") == []
    assert await store.locate("ap_1") == "t"
    assert await store.locate("ap_2") is None
    await store.close()


@sync
async def test_open_turns_are_listed_until_they_settle(kind: str, tmp_path: Any) -> None:
    store = new_store(kind, tmp_path) or MemoryStore()
    for name in ("a", "b", "c"):
        await store.append(name, [event("turn.started", turnId="u")], after=0, now_ms=5)
    assert [tuple(t) for t in await store.open_threads("", 2)] == [("a", 1, 5), ("b", 1, 5)]
    assert [t.thread_id for t in await store.open_threads("b", 2)] == ["c"]
    await store.append("b", [event("turn.settled", turnId="u")], after=1, now_ms=6)
    assert [t.thread_id for t in await store.open_threads("", 9)] == ["a", "c"]
    assert not await store.claim_run("b", "u", 9)
    assert not await store.claim_run("none", "u", 9)
    await store.close()


@sync
async def test_a_run_is_claimed_once(kind: str, tmp_path: Any) -> None:
    store = new_store(kind, tmp_path) or MemoryStore()
    await store.append("t", [event("turn.started", turnId="u")], after=0, now_ms=5)
    assert [await store.claim_run("t", "u", seq) for seq in (7, 7, 6, 8, 8)] == [True, False, False, True, False]
    await store.close()


@sync
async def test_undo_actions_are_claimed_once_and_come_due_in_order(kind: str, tmp_path: Any) -> None:
    store = new_store(kind, tmp_path) or MemoryStore()
    for name, deadline in (("ud_2", 20), ("ud_z", 10), ("ud_3", 30)):
        await store.open_undo(UndoAction(name, "t", "mail", deadline, "open"))
    assert [a.action_id for a in await store.expired_undos(20, 9)] == ["ud_z", "ud_2"]
    assert [a.action_id for a in await store.expired_undos(30, 1)] == ["ud_z"]
    assert sorted(await asyncio.gather(*(store.claim_undo("ud_z", "open", "reverting") for _ in range(5)))) == [
        False
    ] * 4 + [True]
    assert (await store.undo_action("ud_z")).state == "reverting"
    assert await store.undo_action("none") is None
    assert not await store.claim_undo("none", "open", "x")
    assert [a.action_id for a in await store.expired_undos(99, 9)] == ["ud_2", "ud_3"]
    await store.close()


@sync
async def test_pruning_folds_what_it_drops(kind: str, tmp_path: Any) -> None:
    store = new_store(kind, tmp_path) or MemoryStore()
    await store.append("t", [event("message.created", message={"id": f"m_{n}"}) for n in range(10)], after=0, now_ms=1)
    await store.prune("t", 4)
    await store.prune("t", 4)
    await store.prune("t", 6)
    await store.prune("none", 4)
    page = await store.read("t", 5, limit=100, max_bytes=10**6)
    assert (page.reset["lastSeq"], len(page.reset["messages"])) == (6, 6)
    assert [e["seq"] for e in page.events] == [7, 8, 9, 10]
    assert (await store.read("t", 6, limit=100, max_bytes=10**6)).reset is None
    await store.prune("t", 1)
    assert (await store.read("t", 0, limit=100, max_bytes=10**6)).reset["lastSeq"] == 9
    await store.append("t", [event()], after=10, now_ms=1)
    assert await seqs(store, 9) == [10, 11]
    await store.close()


@sync
async def test_what_is_read_is_nobodys_to_change(kind: str, tmp_path: Any) -> None:
    store = new_store(kind, tmp_path) or MemoryStore()
    mine = event(items=[1])
    await store.append("t", [mine], after=0, now_ms=1)
    mine["data"]["items"].append(2)
    (await store.read("t", 0, limit=1, max_bytes=9999)).events[0]["data"]["items"].append(3)
    assert (await store.read("t", 0, limit=1, max_bytes=9999)).events[0]["data"] == {"items": [1]}
    await store.close()


@sync
async def test_two_servers_on_one_file_agree(tmp_path: Any) -> None:
    """Two chats, two connections: every append is kept, in one order, with no gap."""
    path = tmp_path / "chat.sqlite"
    chats = [Chat(store=SqliteStore(path), clock=lambda: START) for _ in range(2)]
    message = {"role": "assistant", "parts": [text("x")]}
    jobs = [
        chats[n % 2].append("t", {"type": "message.created", "data": {"message": {"id": f"m_{n}", **message}}})
        for n in range(40)
    ]
    assert sorted(e["seq"] for e in await asyncio.gather(*jobs)) == list(range(1, 41))
    first, second = [await chat.thread_state("t") for chat in chats]
    assert first == second
    assert (len(first["messages"]), first["illegal"]) == (40, 0)
    for chat in chats:
        await chat.aclose()


@sync
async def test_a_thread_outlives_the_server(tmp_path: Any) -> None:
    for n in (1, 2):
        chat = Chat(store=SqliteStore(tmp_path / "chat.sqlite"))
        assert (await chat.append("t", {"type": "usage"}))["seq"] == n
        await chat.aclose()


@sync
async def test_a_file_from_a_later_version_is_not_touched(tmp_path: Any) -> None:
    path = tmp_path / "chat.sqlite"
    db = sqlite3.connect(path)
    db.execute("PRAGMA user_version = 99")
    db.close()
    store = SqliteStore(path)
    with pytest.raises(RuntimeError, match="schema 99"):
        await store.locate("x")
    await store.close()


@sync
async def test_a_new_file_another_server_is_opening_is_waited_for(tmp_path: Any) -> None:
    # SQLite's own busy timeout does not cover the switch to WAL.
    path = tmp_path / "chat.sqlite"
    other = sqlite3.connect(path, isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    store = SqliteStore(path)
    reading = asyncio.create_task(store.locate("a_1"))
    try:
        await asyncio.sleep(0.1)
        assert not reading.done()
        other.execute("ROLLBACK")
        assert await reading is None
    finally:
        other.close()
        await store.close()


@sync
async def test_a_file_that_stays_locked_is_given_up_on(tmp_path: Any) -> None:
    path = tmp_path / "chat.sqlite"
    other = sqlite3.connect(path, isolation_level=None)
    other.execute("BEGIN EXCLUSIVE")
    store = SqliteStore(path, busy_timeout_ms=50)
    try:
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            await store.locate("a_1")
    finally:
        other.close()
        await store.close()


@sync
async def test_a_write_waits_for_another_servers_before_it_reads(tmp_path: Any) -> None:
    store = SqliteStore(tmp_path / "chat.sqlite")
    event = {"type": "usage", "data": {}}
    await store.append("t_1", [event], after=0, now_ms=START)
    other = sqlite3.connect(tmp_path / "chat.sqlite", isolation_level=None)
    try:
        other.execute("BEGIN IMMEDIATE")
        writing = asyncio.create_task(store.append("t_1", [event], after=1, now_ms=START))
        await asyncio.sleep(0.1)
        other.execute("INSERT INTO fancy_chat_threads (id, seq, last_ms) VALUES ('t_2', 1, 1)")
        other.execute("COMMIT")
        assert [e["seq"] for e in await writing] == [2]
    finally:
        other.close()
        await store.close()
