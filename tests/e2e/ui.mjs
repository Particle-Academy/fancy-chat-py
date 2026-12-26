// The React UI's own transport and store against this server, unchanged.
//
//     python tests/e2e/serve.py 8766
//     FANCY_CHAT_UI=<a built fancy-chat-ui>/dist/index.js node tests/e2e/ui.mjs 8766

import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";

const { createHttpTransport, createThreadStore } = await import(pathToFileURL(process.env.FANCY_CHAT_UI).href);
const baseUrl = `http://127.0.0.1:${process.argv[2] ?? 8766}/fancy-chat`;
const headers = { "X-E2E-User": "u_e2e" };
const tag = Date.now().toString(36);

// Node has no EventSource. This one sends the header and reconnects with Last-Event-ID, as a browser does.
let opened = 0;
class EventSource {
  constructor(url) {
    this.url = url;
    this.listeners = {};
    this.run();
  }
  addEventListener(type, f) {
    (this.listeners[type] ??= []).push(f);
  }
  emit(type, event) {
    this[`on${type}`]?.(event);
    for (const f of this.listeners[type] ?? []) f(event);
  }
  async run() {
    let last = null;
    while (!this.closed) {
      this.abort = new AbortController();
      try {
        opened += 1;
        const extra = last ? { "Last-Event-ID": last } : {};
        const response = await fetch(this.url, { headers: { ...headers, ...extra }, signal: this.abort.signal });
        this.emit("open", {});
        let text = "";
        for await (const chunk of response.body.pipeThrough(new TextDecoderStream())) {
          text += chunk;
          for (let end; (end = text.indexOf("\n\n")) >= 0; text = text.slice(end + 2)) {
            const field = (name) => text.slice(0, end).split("\n").find((l) => l.startsWith(`${name}: `))?.slice(name.length + 2);
            if (field("id")) last = field("id");
            if (field("data")) this.emit(field("event") ?? "message", { data: field("data"), lastEventId: last });
          }
        }
      } catch {
        // Closed, or dropped: go round.
      }
      await new Promise((r) => setTimeout(r, 20));
    }
  }
  close() {
    this.closed = true;
    this.abort?.abort();
  }
}
globalThis.EventSource = EventSource;

async function until(what, probe) {
  for (const deadline = Date.now() + 10_000; Date.now() < deadline; await new Promise((r) => setTimeout(r, 20))) {
    const value = probe();
    if (value) return value;
  }
  throw new Error(`timed out waiting for ${what}`);
}

function client(thread, mode) {
  const transport = createHttpTransport({
    baseUrl, threadId: `${thread}_${tag}`, mode, headers: () => headers, pollWaitMs: 800, minPollGapMs: 20, retryMs: 50,
  });
  const store = createThreadStore({ transport });
  store.start();
  return { store, transport, now: () => store.getSnapshot() };
}

const say = (text) => ({ parts: [{ id: "p1", kind: "text", format: "plain", text }] });
const words = (rows) => rows.filter((r) => r.kind === "message").map((m) => m.parts.map((p) => p.text ?? "").join(""));
const pending = (c) => until("the approval", () => c.now().state.approvals.find((a) => a.state === "pending"));

for (const mode of ["poll", "sse"]) {
  const c = client(`t_${mode}`, mode);
  await c.transport.send(say("Go"));
  const approval = await pending(c);
  assert.deepEqual(words(c.now().rows), ["Go", "Ready to **send**."]);
  if (mode === "sse") await until("a reconnection", () => opened > 1);
  await c.transport.decide(approval.approvalId, { optionId: "yes" });
  const undo = await until("the undo", () => c.now().state.undos.find((u) => u.state === "open"));
  await until("the end", () => words(c.now().rows).includes("Sent."));
  await c.transport.revertUndo(undo.actionId);
  await until("the revert", () => c.now().state.undos.find((u) => u.state === "reverted"));
  await assert.rejects(c.transport.decide(approval.approvalId, { optionId: "yes" }));
  assert.equal(c.now().state.illegal, 0);
  assert.equal(c.now().missing, null);

  const again = client(`t_${mode}`, mode);
  await until("the replay", () => again.now().lastSeq >= c.now().lastSeq);
  assert.deepEqual(again.now().rows, c.now().rows);
  again.store.stop();
  c.store.stop();
  console.log(`ok ${mode}`);
}

const typed = client("t_typed", "poll");
await typed.transport.send(say("Go"));
const asked = await pending(typed);
const answer = await typed.transport.send(say("Approve."));
assert.equal(answer.delivery, "decided");
assert.equal(answer.typedDecision.approvalId, asked.approvalId);
await until("applied", () => typed.now().state.approvals.find((a) => a.state === "applied"));
typed.store.stop();
console.log("ok typed");
process.exit(0);
