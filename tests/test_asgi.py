"""The routes: where they are, what they accept, and life inside another application."""

from __future__ import annotations

import asyncio
from typing import Any

from fancy_chat import ChatApp
from support import Script, World, says, sync, text, until


@sync
async def test_an_address_nobody_serves() -> None:
    async with World() as w:
        for path in (
            "/",
            "/fancy-chat",
            "/fancy-chat/threads",
            "/threads/t_1/snapshot",
            "/another-app/threads/t_1/snapshot",
            "/fancy-chat/threads/t_1/snapshot/",
            "/fancy-chat/threads/%ff/snapshot",
        ):
            assert (await w.http("GET", path)).error == (404, "route.unknown")
        for method in ("POST", "HEAD", "OPTIONS"):
            assert (await w.http(method, "/fancy-chat/threads/t_1/snapshot")).error == (405, "route.method")


@sync
async def test_answers_are_json_nobody_keeps() -> None:
    async with World() as w:
        for response in (await w.http("GET", "/fancy-chat/threads/t_1/capabilities"), await w.http("GET", "/x")):
            assert response.headers == {
                "content-type": "application/json",
                "cache-control": "no-store",
                "x-content-type-options": "nosniff",
            }


@sync
async def test_mounted_under_a_path_with_and_without_a_raw_one() -> None:
    async with World() as w:
        w.app = ChatApp(w.chat, prefix="")
        path = "/api/chat/threads/t_1/snapshot"
        for raw in (path.encode(), None):
            assert (await w.http("GET", path, root_path="/api/chat", raw_path=raw)).status == 200
        assert (await w.http("GET", "/threads/t_1/snapshot", root_path="/api/chat")).status == 200
        assert (await w.http("GET", "/api/chatter/threads", root_path="/api/chat")).error == (404, "route.unknown")


@sync
async def test_a_slash_in_an_id_is_not_a_separator_and_is_decoded_once() -> None:
    async with World() as w:
        for name, error in (("t%2F1", (422, "thread.id")), ("t%255F1", (422, "thread.id"))):
            assert (await w.http("GET", f"/fancy-chat/threads/{name}/snapshot")).error == error
        assert (
            await w.http("GET", "/fancy-chat/threads/t/1/snapshot", raw_path=b"/fancy-chat/threads/t%2F1/snapshot")
        ).error == (422, "thread.id")
        path = "/fancy-chat/threads/t%5F1/snapshot"
        assert (await w.http("GET", path)).status == 200
        assert (await w.http("GET", path, raw_path=None)).error == (422, "thread.id")


@sync
async def test_the_hooks_see_the_request() -> None:
    seen: list[Any] = []

    def actor(request: Any) -> Any:
        seen.append(request)
        return {"kind": "human", "id": "u_1", "label": "Ann"}

    async with World(actor=actor) as w:
        await w.http(
            "GET", "/fancy-chat/threads/t_1/snapshot?profile=side&x=", headers={"cookie": "a=1"}, state={"user": 5}
        )
        [request] = seen
        assert (request.method, request.path) == ("GET", "/fancy-chat/threads/t_1/snapshot")
        assert (request.query, request.headers["cookie"]) == ({"profile": "side", "x": ""}, "a=1")
        assert request.scope["state"] == {"user": 5}
        await w.say()
        assert (await w.state())["messages"][0]["author"] == {"kind": "human", "id": "u_1", "label": "Ann"}


@sync
async def test_headers_sent_twice_are_joined() -> None:
    seen: list[Any] = []
    async with World(actor=lambda request: seen.append(request.headers)) as w:
        scope = {
            "type": "http",
            "method": "GET",
            "path": "/fancy-chat/threads/t_1/snapshot",
            "headers": [(b"cookie", b"a=1"), (b"Cookie", b"b=2"), (b"x-a", b"1"), (b"x-a", b"2")],
        }

        async def nothing(message: Any = None) -> Any: ...

        await w.app(scope, nothing, nothing)
        assert seen == [{"cookie": "a=1; b=2", "x-a": "1, 2"}]


@sync
async def test_a_body_may_come_in_pieces_and_an_unknown_client_id_is_ignored() -> None:
    pieces = iter(
        [
            b'{"parts": [{"id": "p", "kind": "te',
            b'xt", "format": "plain", "text": "caf\xc3',
            b'\xa9"}], "clientMessageId": "c_1"}',
        ]
    )

    async def receive() -> Any:
        body = next(pieces)
        return {"type": "http.request", "body": body, "more_body": not body.endswith(b"}")}

    async with World() as w:
        assert (await w.http("POST", "/fancy-chat/threads/t_1/messages", receive=receive)).status == 201
        await w.chat.idle()
        assert w.backend.turns[0].parts == [text("caf\u00e9")]


@sync
async def test_a_client_that_leaves_mid_body_sent_nothing() -> None:
    async def receive() -> Any:
        return {"type": "http.disconnect"}

    async with World() as w:
        response = await w.http("POST", "/fancy-chat/threads/t_1/messages", receive=receive)
        assert (response.status, await w.log()) == (0, [])


@sync
async def test_the_servers_life_starts_upkeep_and_ends_the_chat() -> None:
    w = World()
    w.app = ChatApp(w.chat, maintain_ms=5)
    calls: list[str] = []

    async def reap() -> int:
        calls.append("reap")
        return 0

    w.chat.reap = reap  # type: ignore[method-assign]
    incoming: asyncio.Queue[Any] = asyncio.Queue()
    sent: list[str] = []

    async def send(message: Any) -> None:
        sent.append(message["type"])

    life = asyncio.create_task(w.app({"type": "lifespan"}, incoming.get, send))
    incoming.put_nowait({"type": "lifespan.startup"})
    await until(lambda: len(calls) > 1)
    incoming.put_nowait({"type": "lifespan.shutdown"})
    await life
    assert sent == ["lifespan.startup.complete", "lifespan.shutdown.complete"]
    before = len(calls)
    await asyncio.sleep(0.03)
    assert len(calls) == before


@sync
async def test_the_servers_life_without_upkeep() -> None:
    w = World()
    w.app = ChatApp(w.chat, maintain_ms=None)
    w.chat.maintain = None  # type: ignore[method-assign,assignment]
    incoming = iter(["startup", "shutdown"])
    sent: list[str] = []

    async def receive() -> Any:
        return {"type": f"lifespan.{next(incoming)}"}

    async def send(message: Any) -> None:
        sent.append(message["type"])

    await w.app({"type": "lifespan"}, receive, send)
    assert sent == ["lifespan.startup.complete", "lifespan.shutdown.complete"]


@sync
async def test_a_socket_is_closed() -> None:
    sent: list[Any] = []

    async def send(message: Any) -> None:
        sent.append(message)

    async with World() as w:
        await w.app({"type": "websocket"}, None, send)  # type: ignore[arg-type]
    assert sent == [{"type": "websocket.close", "code": 1000}]


@sync
async def test_no_backend_says_so() -> None:
    async with World(backend=Script(says("x"))) as w:
        w.chat._backend = None
        assert (await w.say()).error == (503, "chat.backend")
        assert (await w.http("POST", "/fancy-chat/threads/t_1/turns/u_1/retry")).error == (503, "chat.backend")
        assert (await w.http("GET", "/fancy-chat/threads/t_1/capabilities")).json == {
            "capabilities": {"steering": False, "cancel": False, "approvals": False}
        }
