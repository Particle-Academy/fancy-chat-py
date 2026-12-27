# Changelog

All notable changes to `fancy-chat-core` (the Python twin of fancy-chat) are documented here.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

> **Pre-1.0: breaking changes land in MINOR releases.** Read this file before
> upgrading a minor.

## [Unreleased]

## [0.1.1] - 2026-12-27

### Fixed

- Preserve non-empty string labels on backend agent actors in events, inherited
  message authors, snapshots, checkpoint replay and reload. Empty/non-string
  labels and unknown actor fields remain omitted. Labels do not affect kind/id
  ownership or approvals; actors without labels keep the same shape.

## [0.1.0] - 2026-12-26

First release.

### Added

**What it does**

- **`Chat`**, the server: sending, queueing, streaming, resuming, approvals, questions, staged
  writes, undo, cancelling, retrying, editing and resending, quick replies and typed approval.
- **`ChatApp`**, all eleven routes as an ASGI application. No web framework is assumed.
- **`AgentBackend`**, the port for your agent. No backend is included.
- **`Store`**, the storage port, with `MemoryStore` for one process and `SqliteStore` for a file
  that several processes share.
- **The chat-v1 contract** as pure functions: envelopes, message parts, the state machines, the
  projection, agent status, and ordering events on arrival.

**Security behaviour**

- Nothing is allowed until you say so: an unbound hook refuses, and only `True` allows.
- Only a human may decide, answer, send, cancel or undo, and who that is comes only from your
  `actor` hook. The first decision stands, and none counts after `expiresAt`.
- An agent cannot speak as a person, edit what a person wrote, approve, or show anything after
  it parked.
- Every file and image a person attaches is checked, then put to your `attachment` hook.
- A stop counts whatever the backend makes of it: nothing the turn says afterwards is shown, and
  what it asked is withdrawn.
- An approved change with no writer registered for it fails at once, as `apply.unregistered`.
- What went wrong goes to `on_error`. Clients see a code.
- A setting nobody knows, or one out of range, raises.

**Defaults**

- A body is at most 1 MB, an event 256 KB, a part 64 KB, streamed text 1 MB a part, and JSON 64
  levels deep. A message has at most 64 parts, and 20 messages wait in a queue.
- A person may hold 32 connections open in one process. A client that stops reading for 20
  seconds is let go.
- A turn ends after 10 minutes, and so does one that has been silent that long. One that waits
  for a person does not.
- 10,000 events are kept per thread. Older ones fold into a checkpoint.

**Next to the PHP and Node packages**

- The wire is the same: the suite runs all 240 shared cases, and plays a conversation recorded
  from the server of `particle-academy/fancy-chat-php` 0.6.0.
- PHP's Laravel routes, tables and commands, and its backend for the Prism harness, are not here.
- The rest is in [CONTRIBUTING.md](https://github.com/Particle-Academy/fancy-chat-py/blob/main/CONTRIBUTING.md).

**Dependencies**

- None at run time. `pytest`, `ruff` and `mypy` for development.
