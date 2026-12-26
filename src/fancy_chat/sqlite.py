"""A store in one SQLite file, shared by every process on the machine."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import time
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from typing import TypeVar

from .contract import Event
from .errors import DuplicateRecordError, SeqConflictError
from .projection import apply_event, empty_state
from .store import OpenThread, Page, UndoAction, record_id, turn_id
from .wire import encode

T = TypeVar("T")

VERSION = 1
_SCHEMA = """
CREATE TABLE fancy_chat_threads (
    id TEXT PRIMARY KEY, seq INTEGER NOT NULL, last_ms INTEGER NOT NULL,
    floor INTEGER NOT NULL DEFAULT 0, checkpoint TEXT
) WITHOUT ROWID;
CREATE TABLE fancy_chat_events (
    thread_id TEXT NOT NULL, seq INTEGER NOT NULL, event TEXT NOT NULL, PRIMARY KEY (thread_id, seq)
);
CREATE TABLE fancy_chat_records (id TEXT PRIMARY KEY, thread_id TEXT NOT NULL) WITHOUT ROWID;
CREATE TABLE fancy_chat_turns (
    thread_id TEXT NOT NULL, turn_id TEXT NOT NULL, claimed INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (thread_id, turn_id)
) WITHOUT ROWID;
CREATE TABLE fancy_chat_undo (
    id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, kind TEXT NOT NULL,
    deadline_ms INTEGER NOT NULL, state TEXT NOT NULL
) WITHOUT ROWID;
CREATE INDEX fancy_chat_undo_due ON fancy_chat_undo (state, deadline_ms);
"""


class SqliteStore:
    """Runs its queries on one thread of its own, so none blocks the event loop.

    `close()` it when the app stops.
    """

    def __init__(self, path: str | os.PathLike[str], *, busy_timeout_ms: int = 10000) -> None:
        self._path = os.fspath(path)
        self._busy = busy_timeout_ms / 1000
        self._db: sqlite3.Connection | None = None
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="fancy-chat-sqlite")

    async def _run(self, work: Callable[[sqlite3.Connection], T], *, write: bool = False) -> T:
        def call() -> T:
            db = self._db or self._open()
            with _transaction(db, "IMMEDIATE" if write else "DEFERRED"):
                return work(db)

        return await asyncio.get_running_loop().run_in_executor(self._worker, call)

    def _open(self) -> sqlite3.Connection:
        db = sqlite3.connect(self._path, timeout=self._busy, isolation_level=None, check_same_thread=False)
        try:
            self._to_wal(db)
            db.execute("PRAGMA synchronous = NORMAL")
            with _transaction(db, "IMMEDIATE"):
                [version] = db.execute("PRAGMA user_version").fetchone()
                if version == 0:
                    for statement in _SCHEMA.split(";"):
                        db.execute(statement)
                    db.execute(f"PRAGMA user_version = {VERSION}")
                elif version != VERSION:
                    raise RuntimeError(f"the chat database has schema {version}; this package reads {VERSION}")
        except BaseException:
            db.close()
            raise
        self._db = db
        return db

    def _to_wal(self, db: sqlite3.Connection) -> None:
        """SQLite's busy timeout does not cover this switch, so waiting for another process that
        is opening the same new file is done here.
        """
        deadline = time.monotonic() + self._busy
        while True:
            try:
                db.execute("PRAGMA journal_mode = WAL")
                return
            except sqlite3.OperationalError as error:
                if error.sqlite_errorcode & 0xFF != sqlite3.SQLITE_BUSY or time.monotonic() >= deadline:
                    raise
            time.sleep(0.01)

    async def append(self, thread_id: str, events: Sequence[Event], *, after: int, now_ms: int) -> list[Event]:
        stored = [{**event, "seq": after + index} for index, event in enumerate(events, 1)]
        texts = [encode(event) for event in stored]

        def work(db: sqlite3.Connection) -> list[Event]:
            row = db.execute("SELECT seq FROM fancy_chat_threads WHERE id = ?", (thread_id,)).fetchone()
            if (row[0] if row else 0) != after:
                raise SeqConflictError(thread_id)
            db.execute(
                "INSERT INTO fancy_chat_threads (id, seq, last_ms) VALUES (?, ?, ?)"
                " ON CONFLICT (id) DO UPDATE SET seq = excluded.seq, last_ms = excluded.last_ms",
                (thread_id, after + len(stored), now_ms),
            )
            for event, text in zip(stored, texts, strict=True):
                db.execute("INSERT INTO fancy_chat_events VALUES (?, ?, ?)", (thread_id, event["seq"], text))
                claim = record_id(event)
                if claim is not None:
                    added = db.execute("INSERT OR IGNORE INTO fancy_chat_records VALUES (?, ?)", (claim, thread_id))
                    if added.rowcount != 1:
                        raise DuplicateRecordError(claim)
                turn = (thread_id, turn_id(event))
                if event["type"] == "turn.started":
                    db.execute("INSERT OR IGNORE INTO fancy_chat_turns (thread_id, turn_id) VALUES (?, ?)", turn)
                elif event["type"] == "turn.settled":
                    db.execute("DELETE FROM fancy_chat_turns WHERE thread_id = ? AND turn_id = ?", turn)
            return stored

        return await self._run(work, write=True)

    async def read(self, thread_id: str, after: int, *, limit: int, max_bytes: int) -> Page:
        def work(db: sqlite3.Connection) -> tuple[str | None, list[str]]:
            row = db.execute(
                "SELECT checkpoint FROM fancy_chat_threads WHERE id = ? AND floor > ?", (thread_id, after)
            ).fetchone()
            found: list[str] = []
            left = max_bytes
            for [text] in db.execute(
                "SELECT event FROM fancy_chat_events WHERE thread_id = ? AND seq > ? ORDER BY seq LIMIT ?",
                (thread_id, after, limit),
            ):
                left -= len(text.encode())
                if found and left < 0:
                    break
                found.append(text)
            return (row[0] if row else None), found

        checkpoint, texts = await self._run(work)
        return Page(json.loads(checkpoint) if checkpoint else None, [json.loads(text) for text in texts])

    async def prune(self, thread_id: str, keep: int) -> None:
        def work(db: sqlite3.Connection) -> None:
            row = db.execute("SELECT seq, floor, checkpoint FROM fancy_chat_threads WHERE id = ?", (thread_id,))
            seq, floor, checkpoint = row.fetchone() or (0, 0, None)
            cut = seq - keep
            if cut <= floor:
                return
            state = json.loads(checkpoint) if checkpoint else empty_state()
            for [text] in db.execute(
                "SELECT event FROM fancy_chat_events WHERE thread_id = ? AND seq <= ? ORDER BY seq", (thread_id, cut)
            ):
                apply_event(state, json.loads(text))
            db.execute(
                "UPDATE fancy_chat_threads SET floor = ?, checkpoint = ? WHERE id = ?", (cut, encode(state), thread_id)
            )
            db.execute("DELETE FROM fancy_chat_events WHERE thread_id = ? AND seq <= ?", (thread_id, cut))

        await self._run(work, write=True)

    async def locate(self, record_id: str) -> str | None:
        def work(db: sqlite3.Connection) -> str | None:
            row = db.execute("SELECT thread_id FROM fancy_chat_records WHERE id = ?", (record_id,)).fetchone()
            return row[0] if row else None

        return await self._run(work)

    async def open_threads(self, after: str, limit: int) -> list[OpenThread]:
        def work(db: sqlite3.Connection) -> list[OpenThread]:
            rows = db.execute(
                "SELECT id, seq, last_ms FROM fancy_chat_threads"
                " WHERE id IN (SELECT thread_id FROM fancy_chat_turns WHERE thread_id > ?) ORDER BY id LIMIT ?",
                (after, limit),
            )
            return [OpenThread(*row) for row in rows]

        return await self._run(work)

    async def claim_run(self, thread_id: str, turn_id: str, seq: int) -> bool:
        def work(db: sqlite3.Connection) -> bool:
            done = db.execute(
                "UPDATE fancy_chat_turns SET claimed = ? WHERE thread_id = ? AND turn_id = ? AND claimed < ?",
                (seq, thread_id, turn_id, seq),
            )
            return done.rowcount == 1

        return await self._run(work, write=True)

    async def open_undo(self, action: UndoAction) -> None:
        await self._run(lambda db: db.execute("INSERT INTO fancy_chat_undo VALUES (?, ?, ?, ?, ?)", action), write=True)

    async def undo_action(self, action_id: str) -> UndoAction | None:
        def work(db: sqlite3.Connection) -> UndoAction | None:
            row = db.execute("SELECT * FROM fancy_chat_undo WHERE id = ?", (action_id,)).fetchone()
            return UndoAction(*row) if row else None

        return await self._run(work)

    async def claim_undo(self, action_id: str, current: str, to: str) -> bool:
        def work(db: sqlite3.Connection) -> bool:
            done = db.execute(
                "UPDATE fancy_chat_undo SET state = ? WHERE id = ? AND state = ?", (to, action_id, current)
            )
            return done.rowcount == 1

        return await self._run(work, write=True)

    async def expired_undos(self, now_ms: int, limit: int) -> list[UndoAction]:
        def work(db: sqlite3.Connection) -> list[UndoAction]:
            rows = db.execute(
                "SELECT * FROM fancy_chat_undo WHERE state = 'open' AND deadline_ms <= ? ORDER BY deadline_ms LIMIT ?",
                (now_ms, limit),
            )
            return [UndoAction(*row) for row in rows]

        return await self._run(work)

    async def close(self) -> None:
        def work() -> None:
            if self._db is not None:
                self._db.close()
                self._db = None

        await asyncio.get_running_loop().run_in_executor(self._worker, work)
        self._worker.shutdown(wait=False)


@contextmanager
def _transaction(db: sqlite3.Connection, mode: str) -> Iterator[None]:
    db.execute(f"BEGIN {mode}")
    try:
        yield
    except BaseException:
        db.execute("ROLLBACK")
        raise
    db.execute("COMMIT")
