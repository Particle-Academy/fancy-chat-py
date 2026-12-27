# fancy-chat

**An agent chat server**: durable threads, answers that stream and survive a dropped
connection, and approvals only a person can give. You bring the agent and say who may do
what. Nothing is allowed until you say so.

Python twin of `particle-academy/fancy-chat-php`, with the same wire format (chat-v1), so
the React interface `@particle-academy/fancy-chat-ui` works against it unchanged. Standard
library only, async, fully typed, and served by any ASGI server.

```python
import asyncio

from fancy_chat import Chat


class Agent:
    """Drafts an email, waits for a person, then says how it went."""

    async def start(self, turn):
        if turn.kind == "resume":
            words = "Sent." if turn.approval["state"] == "approved" else "Not sent."
            message = {"id": "m_2", "parts": [{"id": "p", "kind": "text", "format": "plain", "text": words}]}
            yield {"type": "message.created", "data": {"message": message}}
            return
        options = [
            {"id": "yes", "kind": "allow-once", "label": "Send"},
            {"id": "no", "kind": "reject-once", "label": "Cancel"},
        ]
        approval = {"approvalId": "a_1", "title": "Send the email?", "options": options}
        yield {"type": "approval.requested", "data": {"approval": approval}}
        yield {"type": "turn.transition", "data": {"action": "park"}}

    async def cancel(self, thread_id, turn_id, mode, confirm_wait_ms):
        return "not-running"

    def capabilities(self):
        return {"approvals": True}


async def main():
    chat = Chat(
        # Who is this request? Your own sign-in decides. None means nobody.
        actor=lambda request: {"kind": "human", "id": request["user"]} if request.get("user") else None,
        # May they do this in this thread? Abilities: read, write, cancel, decide.
        access=lambda request, thread_id, ability: thread_id == "t_1",
        backend=Agent(),
    )
    ana = {"user": "ana"}
    part = {"id": "p", "kind": "text", "format": "plain", "text": "Email the team"}
    await chat.send(ana, "t_1", {"parts": [part]})
    await chat.idle()
    thread = (await chat.snapshot(ana, "t_1"))["snapshot"]
    print(thread["turns"][0]["state"])  # awaiting-human

    await chat.decide(ana, "a_1", {"optionId": "yes"})
    await chat.idle()
    thread = (await chat.snapshot(ana, "t_1"))["snapshot"]
    print(thread["messages"][-1]["parts"][0]["text"])  # Sent.
    await chat.aclose()


asyncio.run(main())
```

To serve it, `app = ChatApp(chat)` is an ASGI application with every route.

<!-- fancy-agents-note:start -->
> **For agents.** This package is not listed on the Fancy MCP catalog server
> yet. The server, `https://ui.particle.academy/mcp` (streamable HTTP, no API key; MCP id
> `fancy-ui`), lists the released Fancy packages with install commands and
> reference. How to use this package in your app: [AGENTS.md](https://github.com/Particle-Academy/fancy-chat-py/blob/main/AGENTS.md).
<!-- fancy-agents-note:end -->

## Install

```bash
pip install fancy-chat-core
```

The import is `fancy_chat`. The package named `fancychat` on PyPI is not ours. Python 3.11 or
newer. No dependencies.

## What your app provides

| You provide | Why |
|---|---|
| **Authentication**: `actor(request)` | The package has no users. It believes what you return, and nothing in a request's body. |
| **Policy**: `access(request, thread_id, ability)` | Only `True` allows. Left out, everything is refused. |
| **The agent**: `backend` | An `AgentBackend`: a method that yields events, one that cancels, and what it can do. |
| **Files**: `attachment(...)` | Asked about each file and image a person attaches. Left out, attachments are refused. |
| **Persistence**: `store` | `MemoryStore` forgets on restart. `SqliteStore(path)` keeps threads in one file that several processes can share. For anything else, implement `Store`. |

Request actors come from the host's resolver. Backend events may supply an agent
actor `{"kind": "agent", "id": "...", "label": "..."}` too. A non-empty string
label is retained in the event and inherited by messages without an explicit
author, including live snapshots, checkpoint replay and reload. Empty or
non-string labels and unknown backend actor fields are dropped. Labels are
display text only: ownership and approvals still compare kind and id.

## What it does

- **Every thread is a numbered log.** Clients follow it by long-poll or server-sent events,
  and come back with their last number after a dropped connection. Old events fold into a
  checkpoint.
- **Turns go on when the client leaves.** A message sent meanwhile waits in a queue.
- **Approvals and questions.** The agent's turn parks, and runs again once people have
  decided all of it. The first decision stands, only a human can make one, and none counts
  after `expiresAt`.
- **Staged writes and undo.** An approved change is made once. Your code can open a time in
  which a person takes it back.
- **Editing and resending, retrying, cancelling, quick replies**, and typed approval
  ("approve"), which is off by default.

## Safety

- **Deny by default.** An unbound hook refuses, and so does any answer but `True`.
- **What an agent sends is checked like what a person sends.** It cannot speak as a person,
  approve, or settle someone else's turn. What was refused is noted in the log.
- **Everything has a limit**: bodies, nesting, events, parts, streamed text, queues, open
  connections, a turn's time, and a client that stops reading. A wrong setting raises; none
  can be switched off by a typo.
- **Errors are codes.** What went wrong goes to `on_error`, never to a client.

What it cannot do for you: a file's name, size and type are what the client says they are, so
check the stored file yourself. Rate limits belong to the server in front.

## Parity

The suite runs all 240 cases of the table the PHP and Node packages share, and plays a
conversation recorded from the PHP package's own server, which must be answered the same. The
differences are listed in
[CONTRIBUTING.md](https://github.com/Particle-Academy/fancy-chat-py/blob/main/CONTRIBUTING.md).

MIT.
