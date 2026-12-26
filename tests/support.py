"""A host to test against: a scripted agent, a clock that stands still, and an ASGI client."""

from __future__ import annotations

import asyncio
import atexit
import functools
import inspect
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from typing import Any

from fancy_chat import Chat, ChatApp, SqliteStore, TurnInput

START = 1763200000000

YES_NO = [
    {"id": "yes", "kind": "allow-once", "label": "Yes"},
    {"id": "no", "kind": "reject-once", "label": "No"},
]


# One loop for all tests. On Windows a loop opens a pair of sockets, and a sweep that makes
# hundreds of thousands of loops runs out of ports.
_RUNNER = asyncio.Runner()
atexit.register(_RUNNER.close)


def sync(test: Callable[..., Coroutine[Any, Any, None]]) -> Callable[..., None]:
    """Runs an async test, and fails it when it hangs."""

    @functools.wraps(test)
    def run(*args: Any, **kwargs: Any) -> None:
        async def bounded() -> None:
            try:
                async with asyncio.timeout(20):
                    await test(*args, **kwargs)
            finally:
                left = asyncio.all_tasks() - {asyncio.current_task()}
                for task in left:
                    task.cancel()
                await asyncio.gather(*left, return_exceptions=True)

        _RUNNER.run(bounded())

    run.__signature__ = inspect.signature(test)  # type: ignore[attr-defined]
    return run


def text(words: str, part_id: str = "p") -> dict[str, Any]:
    return {"id": part_id, "kind": "text", "format": "plain", "text": words}


def file(**over: Any) -> dict[str, Any]:
    return {"id": "f", "kind": "file", "name": "a.txt", "mimeType": "text/plain", "size": 3, "ref": "r_1", **over}


def says(words: str, message_id: str = "a_1", **over: Any) -> dict[str, Any]:
    message = {"id": message_id, "role": "assistant", "parts": [text(words)], **over}
    return {"type": "message.created", "data": {"message": message}}


def approval(approval_id: str = "ap_1", **over: Any) -> dict[str, Any]:
    record = {"approvalId": approval_id, "title": "Send it?", "options": YES_NO, **over}
    return {"type": "approval.requested", "data": {"approval": record}}


def question(question_id: str = "q_1", **over: Any) -> dict[str, Any]:
    fields = [{"id": "when", "type": "single", "required": True, "options": [{"id": "now", "label": "Now"}]}]
    return {
        "type": "question.asked",
        "data": {"question": {"questionId": question_id, "prompt": "When?", "fields": fields, **over}},
    }


PARK = {"type": "turn.transition", "data": {"action": "park"}}


class Script:
    """A backend that yields what it was told to. A resume says "Done." unless told otherwise."""

    def __init__(self, *events: Any, resume: Any = None, cancel: str | None = "ok") -> None:
        self.events = events
        self.resume = resume
        self.outcome = cancel
        self.turns: list[TurnInput] = []
        self.cancels: list[tuple[str, str, str, int]] = []
        self.gate: asyncio.Event | None = None
        self.closed = 0
        self.able = {"steering": False, "cancel": cancel is not None, "approvals": True}

    async def start(self, turn: TurnInput) -> AsyncIterator[Any]:
        self.turns.append(turn)
        events = self.events
        if turn.kind == "resume":
            events = self.resume if self.resume is not None else (says("Done.", f"done_{len(self.turns)}"),)
        try:
            for event in events:
                if callable(event):
                    event = event(turn)
                    if inspect.isawaitable(event):
                        event = await event
                if event is not None:
                    yield event
        finally:
            self.closed += 1

    async def cancel(self, thread_id: str, turn_id: str, mode: str, confirm_wait_ms: int) -> str:
        self.cancels.append((thread_id, turn_id, mode, confirm_wait_ms))
        return self.outcome or "unsupported"

    def capabilities(self) -> dict[str, bool]:
        return self.able


async def wait_here(turn: TurnInput) -> None:
    """A step of a script that never ends."""
    await asyncio.Event().wait()


class Response:
    def __init__(self) -> None:
        self.status = 0
        self.headers: dict[str, str] = {}
        self.body = b""

    @property
    def json(self) -> Any:
        return json.loads(self.body)

    @property
    def error(self) -> Any:
        return self.status, self.json["error"]


class World:
    def __init__(self, store: Any = None, backend: Any = None, **options: Any) -> None:
        self.time = START
        self.errors: list[BaseException] = []
        self.settled: list[tuple[Any, ...]] = []
        self.backend = backend if backend is not None else Script(says("Hello."))
        options.setdefault("actor", self.actor)
        options.setdefault("access", lambda request, thread_id, ability: True)
        options.setdefault("on_settled", lambda *args: self.settled.append(args))
        self.chat = Chat(
            backend=self.backend, store=store, clock=lambda: self.time, on_error=self.errors.append, **options
        )
        self.app = ChatApp(self.chat)

    @staticmethod
    def actor(request: Any) -> dict[str, Any] | None:
        who = request.headers.get("x-user", "u_1")
        kind, _, name = who.rpartition(":")
        return {"kind": kind or "human", "id": name} if name else None

    async def __aenter__(self) -> World:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.chat.aclose()

    async def http(
        self,
        method: str,
        path: str,
        body: Any = None,
        *,
        user: str = "u_1",
        headers: dict[str, str] | None = None,
        raw: bytes | None = None,
        send: Callable[[Any], Awaitable[None]] | None = None,
        receive: Callable[[], Awaitable[Any]] | None = None,
        **scope: Any,
    ) -> Response:
        response = Response()
        path, _, query = path.partition("?")
        given = {
            "x-user": user,
            **({"content-type": "application/json"} if method == "POST" else {}),
            **(headers or {}),
        }
        content = raw if raw is not None else json.dumps(body if body is not None else {}).encode()
        sent = iter([{"type": "http.request", "body": content, "more_body": False}])

        async def ask() -> Any:
            for message in sent:
                return message
            await asyncio.Event().wait()

        async def take(message: Any) -> None:
            if message["type"] == "http.response.start":
                response.status = message["status"]
                response.headers = {k.decode(): v.decode() for k, v in message["headers"]}
            else:
                response.body += message.get("body", b"")
            if send is not None:
                await send(message)

        whole = {
            "type": "http",
            "method": method,
            "path": path,
            "raw_path": path.encode(),
            "query_string": query.encode(),
            "headers": [(k.encode(), v.encode()) for k, v in given.items() if v is not None],
            **scope,
        }
        await self.app(whole, receive or ask, take)
        return response

    async def say(self, words: str = "Hi", thread: str = "t_1", *, settle: bool = True, **body: Any) -> Response:
        response = await self.http("POST", f"/fancy-chat/threads/{thread}/messages", {"parts": [text(words)], **body})
        if settle:
            await self.chat.idle()
        return response

    async def decide(self, option: Any = "yes", approval_id: str = "ap_1", **over: Any) -> Response:
        response = await self.decide_now(option, approval_id, **over)
        await self.chat.idle()
        return response

    async def decide_now(self, option: Any = "yes", approval_id: str = "ap_1", **over: Any) -> Response:
        """Without waiting for what follows, so an agent's own script can do it."""
        user = over.pop("user", "u_1")
        path = f"/fancy-chat/approvals/{approval_id}/decision"
        return await self.http("POST", path, {"optionId": option, **over}, user=user)

    async def state(self, thread: str = "t_1") -> dict[str, Any]:
        return await self.chat.thread_state(thread)

    async def log(self, thread: str = "t_1") -> list[dict[str, Any]]:
        return (await self.chat.store.read(thread, 0, limit=100000, max_bytes=10**9)).events

    async def types(self, thread: str = "t_1") -> list[str]:
        names = []
        for event in await self.log(thread):
            action = event["data"].get("action")
            names.append(f"{event['type']}:{action}" if action else event["type"])
        return names

    async def refusals(self, thread: str = "t_1") -> list[str]:
        return [e["data"]["error"] for e in await self.log(thread) if e["type"] == "x-fancy-chat.refused"]


def new_store(kind: str, tmp_path: Any) -> Any:
    return SqliteStore(tmp_path / "chat.sqlite") if kind == "sqlite" else None


async def until(what: Callable[[], Any], seconds: float = 5) -> None:
    async with asyncio.timeout(seconds):
        while True:
            found = what()
            if inspect.isawaitable(found):
                found = await found
            if found:
                return
            await asyncio.sleep(0.005)
