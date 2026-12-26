"""Real sockets: the same conversation as the PHP server, a client that hangs up, one that stalls."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from http_server import serving
from support import Script, World, says, sync, until

HERE = Path(__file__).resolve().parent


def load(path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[path.stem] = module
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("kind", ["memory", "sqlite"])
@sync
async def test_the_answers_are_the_php_servers(kind: str, tmp_path: Any) -> None:
    from fancy_chat import SqliteStore

    recorded = json.loads((HERE / "fixtures" / "php-wire.json").read_text(encoding="utf-8"))
    player, server = load(HERE.parent / "scripts" / "record_wire.py"), load(HERE / "e2e" / "serve.py")
    app = server.build(SqliteStore(tmp_path / "chat.sqlite") if kind == "sqlite" else None)
    async with serving(app) as port:
        played = await asyncio.to_thread(player.play, port)
    await app.chat.aclose()
    assert len(recorded) == 55
    for theirs, ours in zip(recorded, played, strict=True):
        assert json.dumps(ours, sort_keys=True) == json.dumps(theirs, sort_keys=True), theirs[:3]


async def ask(port: int, path: str, limit: int = 2**20) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    while True:
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", port, limit=limit)
            break
        except OSError:
            # A busy machine can hand out a port that is still winding down.
            await asyncio.sleep(0.05)
    writer.write(f"GET {path} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
    await writer.drain()
    return reader, writer


@sync
async def test_hanging_up_mid_stream_frees_the_connection_and_a_new_one_resumes() -> None:
    gate = asyncio.Event()

    async def hold(turn: Any) -> None:
        await gate.wait()

    async with World(backend=Script(says("one"), hold, says("two", "a_2"))) as w, serving(w.app) as port:
        await w.say(settle=False)
        path = "/fancy-chat/threads/t_1/events"
        reader, writer = await ask(port, path)
        await reader.readuntil(b"id: 5\n")
        assert w.app._open[("human", "u_1")] == 1
        writer.close()
        await until(lambda: not w.app._open)
        gate.set()
        await w.chat.idle()
        assert (await w.state())["turns"][0]["outcome"] == "completed"
        reader, writer = await ask(port, f"{path}?after=5")
        first = await reader.readuntil(b"id: 7\n")
        assert b"id: 5\n" not in first
        assert b"id: 6\n" in first
        writer.close()


@sync
async def test_a_reader_that_stalls_is_dropped_with_little_held_for_it() -> None:
    config = {"sse": {"write_timeout_ms": 200}, "poll": {"limit": 10}}
    async with World(config=config) as w, serving(w.app) as port:
        for _ in range(300):
            await w.chat.append("t_1", {"type": "usage", "data": {"x": "y" * 50_000}})
        reads = 0
        real = w.chat.store.read

        async def counted(*args: Any, **kwargs: Any) -> Any:
            nonlocal reads
            reads += 1
            return await real(*args, **kwargs)

        w.chat.store.read = counted  # type: ignore[method-assign]
        _, writer = await ask(port, "/fancy-chat/threads/t_1/events", limit=1024)
        await until(lambda: w.app._open)
        await until(lambda: not w.app._open)
        # 15 MB waited for it. What a socket buffers is all it was sent.
        assert reads < 25
        writer.close()
