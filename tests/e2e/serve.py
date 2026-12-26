"""A server to drive a real client against. NOT for production: whoever a header names is let in.

    python tests/e2e/serve.py 8766

The agent, the header (`X-E2E-User`) and the thread it writes are those of the PHP package's own
end-to-end server, so the same client script runs against either.
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Any

from fancy_chat import ENGLISH_TYPED_APPROVAL_PHRASES, Chat, ChatApp, TurnInput

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from http_server import serving


def text(words: str, part_id: str = "p", kind: str = "plain") -> dict[str, Any]:
    return {"id": part_id, "kind": "text", "format": kind, "text": words}


class Agent:
    async def start(self, turn: TurnInput) -> AsyncIterator[Mapping[str, Any]]:
        run, turn_id = {"runId": f"r_{turn.turn_id}"}, turn.turn_id
        if turn.kind == "resume":
            words = "Sent." if turn.approval and turn.approval["state"] == "applied" else "Not sent."
            message = {"id": f"done_{turn_id}", "role": "assistant", "parts": [text(words)]}
            yield {"type": "message.created", **run, "data": {"message": message}}
            return
        called, answer = {"toolCallId": f"tc_{turn_id}"}, {"messageId": f"a_{turn_id}"}
        yield {"type": "thinking.started", **run}
        yield {"type": "thinking.delta", **run, "data": {"text": "Find the list."}}
        yield {"type": "thinking.completed", **run}
        yield {"type": "tool.called", **run, "data": {**called, "name": "search", "args": {"q": "team"}}}
        yield {"type": "tool.result", **run, "data": {**called, "outcome": "ok", "durationMs": 7}}
        message = {"id": f"a_{turn_id}", "role": "assistant", "parts": []}
        yield {"type": "message.created", **run, "data": {"message": message}}
        yield {"type": "part.started", **run, "data": {**answer, "part": text("Ready ", kind="markdown")}}
        yield {"type": "part.delta", **run, "data": {**answer, "partId": "p", "text": "to **send**"}}
        yield {"type": "part.delta", **run, "data": {**answer, "partId": "p", "text": "."}}
        yield {"type": "part.completed", **run, "data": {**answer, "partId": "p"}}
        approval = {
            "approvalId": f"ap_{turn_id}",
            "title": "Send the email?",
            "summary": "To the team",
            "stagedWrite": "e2e-send",
            "proposal": {"to": "the team"},
            "options": [
                {"id": "yes", "kind": "allow-once", "label": "Send"},
                {"id": "no", "kind": "reject-once", "label": "Cancel"},
            ],
        }
        yield {"type": "approval.requested", **run, "data": {"approval": approval}}
        yield {"type": "turn.transition", "data": {"action": "park"}}

    async def cancel(self, thread_id: str, turn_id: str, mode: str, confirm_wait_ms: int) -> str:
        return "ok"

    def capabilities(self) -> Mapping[str, bool]:
        return {"steering": False, "cancel": True, "approvals": True}


class Email:
    """The staged write, and the undo of it."""

    chat: Chat

    def preview(self, proposal: dict[str, Any]) -> list[dict[str, Any]]:
        return [text(f"Send to {proposal.get('to', 'the team')}", "pv")]

    async def apply(self, approval: dict[str, Any], decision: str, edited: Any) -> dict[str, Any]:
        thread_id = await self.chat.store.locate(approval["approvalId"])
        if thread_id is not None:
            await self.chat.open_undo(thread_id, "e2e-send", "Email sent", 30000)
        return {"ok": True}

    def commit(self, action_id: str, thread_id: str) -> None: ...

    def revert(self, action_id: str, thread_id: str) -> None: ...


def build(store: Any = None) -> ChatApp:
    email = Email()

    def actor(request: Any) -> dict[str, str] | None:
        who = request.headers.get("x-e2e-user")
        return {"kind": "human", "id": who} if who else None

    chat = Chat(
        actor=actor,
        access=lambda request, thread_id, ability: True,
        backend=Agent(),
        store=store,
        staged_writes={"e2e-send": email},
        undoables={"e2e-send": email},
        config={
            "sse": {"max_duration_ms": 1000, "heartbeat_ms": 500, "interval_ms": 50},
            "poll": {"max_wait_ms": 800, "interval_ms": 50},
            "typed_approval": {"enabled": True, "phrases": {"en": ENGLISH_TYPED_APPROVAL_PHRASES}},
        },
    )
    email.chat = chat
    return ChatApp(chat)


async def main(port: int) -> None:
    async with serving(build(), port) as bound:
        print(f"listening on {bound}", flush=True)
        await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(main(int(sys.argv[1]) if len(sys.argv) > 1 else 0))
