# Contributing to fancy-chat (Python)

Notes for anyone, human or agent, working ON this package's code. How to USE the
package is in [AGENTS.md](./AGENTS.md); what it is, is in [README.md](./README.md).
`CLAUDE.md` is a symlink to this file, so Claude Code reads these notes when it
works in this repo.

The Python twin of `particle-academy/fancy-chat-php` (the reference for the server) and
`@particle-academy/fancy-chat-js` (the contract, in TypeScript). Process rules live in the
envelope's `RULES.md` and are not repeated here.

## Where things are

- `contract.py`: the envelope, the state machines, who may decide, plan steps, typed approval.
  `parts.py`: what a message part may hold. `suggestions.py`: quick replies. `status.py`: what
  the agent is doing, and ordering events on arrival. `wire.py`: JSON and times. All pure.
- `projection.py`: the thread as its events make it. Pure, and it never raises: an event that
  makes no sense is counted in `illegal`.
- `chat.py`: `Chat`, the server. `asgi.py`: the routes. `config.py`: the settings.
- `store.py`: the storage port and `MemoryStore`. `sqlite.py`: `SqliteStore`.
- `backend.py`: the port for an agent. `machines.json`: the state machines.

## Invariants a change must keep

- **The shared table decides.** `conformance/chat-v1.json` and `machines.json` are byte for byte
  the files in the PHP and Node packages (fancy-conformance has no chat suite), and the suite asserts their
  SHA-256 and the number of cases. Change them everywhere or nowhere.
- **Every change to a thread is one `_commit`.** Its planner decides on the thread as it is, and
  runs again when someone else appended first, so it only reads. Never check in one step and
  append in another: that is how something happens twice.
- **Every event passes `_stamp`**, which checks its shape, depth and size. What cannot be
  encoded must never be stored, because nobody could read that thread again.
- **Every unbound hook refuses**, and only `True` allows. `access` is asked before anything
  about a thread is said, except whether an approval, question or action id exists.
- **Nothing in a body names the actor, a turn or a thread.**
- **A backend is not trusted.** `_from_backend` lists what it may send. A new event type that
  belongs to the server or a person goes into `_NOT_A_BACKENDS`.
- **Requests are shown only when the backend's generator has ended.** Before that there is no
  paused run to resume.
- **A turn that settles withdraws what it still waited for**, in the same append
  (`_withdraw_settled`), whoever settled it.
- **A stop settles a turn only when nothing of it can be running**: the backend said `ok`, or the
  run never began. For a resume, `_never_began` takes the claim, so its job cannot run later.
- **An approved change is made by the one caller whose decision was recorded.**
- **A client that goes away stops its own reading and nothing else.** Work that changes a thread
  runs under `_whole`.
- **One page is read at a time, after the last one was sent.** Nothing is buffered per client.
- **What an exception says goes to `report`**, never into a thread or a response.
- **No regular expression that can backtrack, and no recursion over input without a limit.**
- **Zero runtime dependencies**, proven by a CI job.

## Where this port leaves PHP, on purpose

The stored and streamed events are the same. These are not:

- **A message that decides an approval** (typed approval) goes into the log together with the
  decision, or not at all. PHP appends them one by one, in another order.
- **A body must be sent as `application/json`** (415 `request.type`), within `limits.body_bytes`
  and `limits.body_timeout_ms`.
- **More codes**: `route.unknown`, `route.method`, `request.type`, `request.timeout`,
  `stream.limit`, `chat.error`, `chat.busy`, `chat.attachment`, `attachment.*`,
  `approval.expired`. PHP leaves the first ones to Laravel.
- **A decision that loses a race** gets `approval.state`. PHP says `approval.in-flight` while
  the first is being made. Both are 409.
- **An unknown setting raises.**
- **Jobs name a turn and hold no text.**
- **Requests are held until the backend's generator ends**, and events after its `park` are
  refused as `turn.parked`.

- **A stopped run is closed at its next event.** PHP lets it run on and discards what it says.
- **`reap` closes expired approvals at once.** PHP waits until the thread has been silent.
- **A job has no expiry.** PHP's queue tickets last a day. Here a job for a turn that ended does
  nothing, and `reap` ends a turn whose job was lost.

Not ported: Laravel's routes, tables, commands and queue, and the backend for the Prism harness.

## Where PHP and Node disagree

- There is no registry of extra part kinds, as in PHP. Any `x-<app>.<name>` is accepted.
- A table cell that is a list or an object reads as JSON in plain text, as in PHP.
- `[]` and `{}` are different values, as in Node.

## Testing

```bash
python -m venv .venv && .venv/Scripts/python -m pip install -e . --group dev
pytest
python tests/sabotage.py    # every mutation must be caught
ruff check . && ruff format --check . && mypy
```

The suite needs nothing but this repo. A missing, empty or changed shared table fails it.

`tests/fixtures/php-wire.json` is what the PHP package's end-to-end server (0.6.0) answered to
the conversation in `scripts/record_wire.py`. Never edit it by hand. To record it again, with
a fancy-chat-php checkout that has its dependencies installed:

```bash
FANCY_CHAT_E2E_DB=e2e.sqlite FANCY_CHAT_E2E_TYPED=1 FANCY_CHAT_E2E_SSE_MS=1000 \
  FANCY_CHAT_E2E_POLL_MS=800 FANCY_CHAT_E2E_UNDO_MS=30000 \
  php -S 127.0.0.1:8765 ../fancy-chat-php/tests/e2e/serve.php
python scripts/record_wire.py 8765 > tests/fixtures/php-wire.json
```

`tests/fixtures/php-reference.json` holds the same package's answers to the inputs that
`tests/variants.py` makes, broken in every place:

```bash
python scripts/record_reference.py ../fancy-chat-php > tests/fixtures/php-reference.json
```

`tests/e2e/ui.mjs` drives `tests/e2e/serve.py` with the transport and store of a built
fancy-chat-ui, over long-poll and server-sent events. Run it when the wire changes.

## Changelog

Update `CHANGELOG.md` in the same commit as the change.
