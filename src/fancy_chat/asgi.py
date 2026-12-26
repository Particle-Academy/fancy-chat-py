"""The routes, as an ASGI application. No framework: any ASGI server or framework can hold it."""

from __future__ import annotations

import asyncio
import re
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, MutableMapping
from contextlib import aclosing, suppress
from dataclasses import dataclass, field
from typing import Any, TypeAlias
from urllib.parse import parse_qsl, unquote

from .chat import Chat
from .errors import ChatError
from .wire import decode, encode

Scope: TypeAlias = MutableMapping[str, Any]
Message: TypeAlias = MutableMapping[str, Any]
Receive: TypeAlias = Callable[[], Awaitable[Message]]
Send: TypeAlias = Callable[[Message], Awaitable[None]]

_CURSOR = re.compile(r"[0-9]{1,15}")
_SEQ = re.compile(r"-?[0-9]{1,15}")
_JSON_HEADERS = [
    (b"content-type", b"application/json"),
    (b"cache-control", b"no-store"),
    (b"x-content-type-options", b"nosniff"),
]
_STREAM_HEADERS = [
    (b"content-type", b"text/event-stream"),
    (b"cache-control", b"no-cache, no-transform"),
    (b"x-accel-buffering", b"no"),
    (b"x-content-type-options", b"nosniff"),
]

#: (method, path, handler). `*` stands for one segment.
_ROUTES = (
    ("POST", ("threads", "*", "messages"), "send"),
    ("GET", ("threads", "*", "events"), "stream"),
    ("GET", ("threads", "*", "events", "poll"), "poll"),
    ("GET", ("threads", "*", "snapshot"), "snapshot"),
    ("GET", ("threads", "*", "capabilities"), "capabilities"),
    ("POST", ("threads", "*", "turns", "*", "retry"), "retry"),
    ("POST", ("threads", "*", "cancel"), "cancel"),
    ("DELETE", ("threads", "*", "queue", "*"), "unsend"),
    ("POST", ("approvals", "*", "decision"), "decide"),
    ("POST", ("questions", "*", "answer"), "answer"),
    ("POST", ("undo", "*", "revert"), "revert_undo"),
)


@dataclass(frozen=True)
class Request:
    """What your `actor`, `access` and `attachment` hooks are given."""

    method: str
    path: str
    #: Names in lower case. A header sent twice is joined with a comma, a cookie with a semicolon.
    headers: Mapping[str, str]
    query: Mapping[str, str]
    #: The ASGI scope, where a middleware in front may have put a user or a session.
    scope: Scope = field(repr=False)


class _ClientGoneError(Exception):
    """The client hung up, or stopped reading."""


class ChatApp:
    """Serves a `Chat` under a prefix.

    Run as an application of its own, it also runs `chat.maintain()`, and closes the chat when
    the server stops. Mounted inside another, the lifespan is the outer one's: do both there.
    """

    def __init__(self, chat: Chat, *, prefix: str = "/fancy-chat", maintain_ms: int | None = 1000) -> None:
        if prefix != "" and (not prefix.startswith("/") or prefix.endswith("/")):
            raise ValueError("chat: `prefix` starts with a slash and does not end with one.")
        if maintain_ms is not None and maintain_ms < 1:
            raise ValueError("chat: `maintain_ms` is 1 or more, or None to run no upkeep.")
        self.chat = chat
        self._prefix = [segment for segment in prefix.split("/") if segment]
        self._maintain_ms = maintain_ms
        self._open: Counter[tuple[str, str]] = Counter()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self._lifespan(receive, send)
        elif scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1000})
        elif scope["type"] == "http":
            await self._http(scope, receive, send)

    async def _lifespan(self, receive: Receive, send: Send) -> None:
        upkeep = None
        while True:
            message = await receive()
            if message["type"] == "lifespan.startup":
                if self._maintain_ms is not None:
                    upkeep = asyncio.create_task(self.chat.maintain(self._maintain_ms))
                await send({"type": "lifespan.startup.complete"})
            elif message["type"] == "lifespan.shutdown":
                if upkeep is not None:
                    upkeep.cancel()
                    await asyncio.wait([upkeep])
                await self.chat.aclose()
                await send({"type": "lifespan.shutdown.complete"})
                return

    async def _http(self, scope: Scope, receive: Receive, send: Send) -> None:
        with suppress(_ClientGoneError):
            try:
                handler, ids = self._route(scope)
                request = _request(scope)
                if handler in ("stream", "poll"):
                    await self._read(handler, request, ids[0], receive, send)
                    return
                answer = await self._answer(handler, request, ids, receive)
                await _respond(send, 201 if handler in ("send", "retry") else 200, answer)
            except ChatError as error:
                await _respond(send, error.status, {"error": error.error})
            except (_ClientGoneError, asyncio.CancelledError):
                raise
            except Exception as error:
                # What went wrong is the host's to know.
                self.chat.report(error)
                await _respond(send, 500, {"error": "chat.error"})

    def _route(self, scope: Scope) -> tuple[str, list[str]]:
        # The raw path, so that an encoded slash in an id is not a separator.
        raw = scope.get("raw_path")
        path = raw.decode("latin-1") if raw else scope["path"]
        root = scope.get("root_path", "").rstrip("/")
        if path.startswith(f"{root}/"):
            path = path[len(root) :]
        segments = path.split("/")[1:]
        if raw:
            try:
                segments = [unquote(segment, errors="strict") for segment in segments]
            except UnicodeDecodeError:
                raise ChatError("route.unknown", 404) from None
        size = len(self._prefix)
        if segments[:size] != self._prefix:
            raise ChatError("route.unknown", 404)
        segments, known = segments[size:], False
        for method, shape, handler in _ROUTES:
            if len(shape) == len(segments) and all(a in ("*", b) for a, b in zip(shape, segments, strict=True)):
                known = True
                if method == scope["method"]:
                    return handler, [b for a, b in zip(shape, segments, strict=True) if a == "*"]
        raise ChatError("route.method", 405) if known else ChatError("route.unknown", 404)

    async def _answer(self, handler: str, request: Request, ids: list[str], receive: Receive) -> Any:
        chat = self.chat
        if handler == "capabilities":
            return await chat.capabilities(request, ids[0])
        if handler == "snapshot":
            at = request.query.get("at", "")
            return await chat.snapshot(request, ids[0], int(at) if _SEQ.fullmatch(at) else None)
        if handler == "unsend":
            return await chat.unsend(request, *ids)
        body = await self._body(request, receive)
        if handler == "retry":
            return await chat.retry(request, *ids)
        if handler == "revert_undo":
            return await chat.revert_undo(request, ids[0])
        act = {"send": chat.send, "cancel": chat.cancel, "decide": chat.decide, "answer": chat.answer}[handler]
        return await act(request, ids[0], body)

    async def _body(self, request: Request, receive: Receive) -> dict[str, Any]:
        """The JSON object sent, or an empty one when it is not one.

        The content type is required because it is what stops another site's form: a browser
        asks before it sends JSON across origins, and sends a form without asking.
        """
        kind = request.headers.get("content-type", "").partition(";")[0].strip().lower()
        if kind != "application/json":
            raise ChatError("request.type", 415)
        limits = self.chat.config["limits"]
        most = limits["body_bytes"]
        length = request.headers.get("content-length", "")
        if _CURSOR.fullmatch(length) and int(length) > most:
            raise ChatError("event.size", 413)
        body = bytearray()
        try:
            async with asyncio.timeout(limits["body_timeout_ms"] / 1000):
                more = True
                while more:
                    message = await receive()
                    if message["type"] == "http.disconnect":
                        raise _ClientGoneError
                    body += message.get("body", b"")
                    if len(body) > most:
                        raise ChatError("event.size", 413)
                    more = message.get("more_body", False)
        except TimeoutError:
            raise ChatError("request.timeout", 408) from None
        try:
            value = decode(bytes(body), limits["json_depth"])
        except ValueError:
            return {}
        return value if isinstance(value, dict) else {}

    async def _read(self, handler: str, request: Request, thread_id: str, receive: Receive, send: Send) -> None:
        """A request that may stay open. It ends when the client goes; the turn does not."""
        actor = await self.chat.resolve_actor(request)
        who = (actor["kind"], actor["id"])
        if self._open[who] >= self.chat.config["limits"]["connections_per_actor"]:
            raise ChatError("stream.limit", 429)
        self._open[who] += 1
        serve = asyncio.create_task(self._serve(handler, request, thread_id, send))
        gone = asyncio.create_task(_until_gone(receive))
        try:
            await asyncio.wait([serve, gone], return_when=asyncio.FIRST_COMPLETED)
            if not serve.done():
                raise _ClientGoneError
            await serve
        finally:
            for task in (serve, gone):
                task.cancel()
            await asyncio.wait([serve, gone])
            self._open[who] -= 1
            if not self._open[who]:
                del self._open[who]

    async def _serve(self, handler: str, request: Request, thread_id: str, send: Send) -> None:
        query = request.query
        after = _cursor(query.get("after"))
        if handler == "poll":
            wait = _SEQ.fullmatch(query.get("wait", ""))
            await _respond(send, 200, await self.chat.poll(request, thread_id, after, int(wait[0]) if wait else None))
            return
        last = request.headers.get("last-event-id")
        frames = await self.chat.stream(request, thread_id, after if last is None else _cursor(last))
        seconds = self.chat.config["sse"]["write_timeout_ms"] / 1000
        async with aclosing(frames):
            await _write(send, {"type": "http.response.start", "status": 200, "headers": _STREAM_HEADERS}, seconds)
            try:
                async for frame in frames:
                    body = {"type": "http.response.body", "body": frame.encode(), "more_body": True}
                    await _write(send, body, seconds)
            except (_ClientGoneError, asyncio.CancelledError):
                raise
            except Exception as error:
                # The answer has begun, so end it here: the client comes back with its cursor.
                self.chat.report(error)
            await _write(send, {"type": "http.response.body", "body": b""}, seconds)


def _request(scope: Scope) -> Request:
    headers: dict[str, str] = {}
    for raw_name, raw_value in scope["headers"]:
        name, value = raw_name.decode("latin-1").lower(), raw_value.decode("latin-1")
        glue = "; " if name == "cookie" else ", "
        headers[name] = f"{headers[name]}{glue}{value}" if name in headers else value
    query = dict(parse_qsl(scope.get("query_string", b"").decode("latin-1"), keep_blank_values=True))
    return Request(scope["method"], scope["path"], headers, query, scope)


def _cursor(value: str | None) -> int:
    return int(value) if value is not None and _CURSOR.fullmatch(value) else 0


async def _until_gone(receive: Receive) -> None:
    while (await receive())["type"] != "http.disconnect":
        pass


async def _write(send: Send, message: Message, seconds: float) -> None:
    """Sends, and gives up on a client that has stopped reading."""
    try:
        async with asyncio.timeout(seconds):
            await send(message)
    except (TimeoutError, OSError):
        raise _ClientGoneError from None


async def _respond(send: Send, status: int, body: Any) -> None:
    await send({"type": "http.response.start", "status": status, "headers": _JSON_HEADERS})
    await send({"type": "http.response.body", "body": encode(body).encode()})
