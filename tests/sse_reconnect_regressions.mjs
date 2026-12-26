import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";
import vm from "node:vm";

const source = fs.readFileSync(new URL("../docs/sse.js", import.meta.url), "utf8");
const encoder = new TextEncoder();
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function waitFor(predicate, label) {
  for (let attempt = 0; attempt < 200; attempt += 1) {
    if (predicate()) return;
    await sleep(5);
  }
  throw new Error(`Timed out: ${label}`);
}

function streamResponse({ status = 200, headers = {}, chunks = [] } = {}) {
  let index = 0;
  const reader = {
    async read() {
      if (index >= chunks.length) return { done: true, value: undefined };
      const chunk = chunks[index++];
      if (chunk instanceof Error) throw chunk;
      if (typeof chunk === "function") return chunk();
      return {
        done: false,
        value: typeof chunk === "string" ? encoder.encode(chunk) : chunk,
      };
    },
  };
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: new Headers(headers),
    body: { getReader: () => reader },
  };
}

function harness(t, fetchImpl) {
  const timers = new Map();
  const fetchCalls = [];
  let nextTimerId = 1;
  let stream = null;
  const math = Object.create(Math);
  math.random = () => 0;

  class TestAbortController {
    constructor() {
      this.signal = { aborted: false };
    }

    abort() {
      this.signal.aborted = true;
    }
  }

  const window = {};
  const context = vm.createContext({
    window,
    console,
    TextDecoder,
    AbortController: TestAbortController,
    Math: math,
    setTimeout(callback, delay) {
      const id = nextTimerId++;
      timers.set(id, { callback, delay });
      return id;
    },
    clearTimeout(id) {
      timers.delete(id);
    },
    async fetch(url, init = {}) {
      fetchCalls.push({ url, init });
      return fetchImpl(url, init, fetchCalls.length);
    },
  });
  vm.runInContext(source, context, { filename: "docs/sse.js" });

  t.after(() => {
    if (stream) stream.close();
  });

  return {
    timers,
    fetchCalls,
    start(onPayload = () => {}, onError = undefined) {
      stream = window.createLiveEventStream("/api/events", onPayload, onError);
      return stream;
    },
    async fireNextTimer() {
      const entry = timers.entries().next().value;
      assert.ok(entry, "a reconnect timer must be pending");
      const [id, timer] = entry;
      timers.delete(id);
      await timer.callback();
    },
  };
}

test("failed connections use capped exponential backoff", async (t) => {
  const h = harness(t, () => { throw new Error("offline"); });
  h.start();
  for (const expected of [3000, 6000, 12000, 24000, 30000, 30000]) {
    await waitFor(() => h.timers.size === 1, `retry timer for ${expected}ms`);
    const timer = h.timers.values().next().value;
    assert.equal(timer.delay, expected);
    await h.fireNextTimer();
  }
});

test("429 honors Retry-After instead of the default retry delay", async (t) => {
  const h = harness(t, () => streamResponse({
    status: 429,
    headers: { "Retry-After": "42" },
  }));
  h.start();
  await waitFor(() => h.timers.size === 1, "rate-limited reconnect timer");
  assert.equal(h.timers.values().next().value.delay, 42000);
});

test("a failed attempt is aborted before reconnecting", async (t) => {
  let signal;
  const h = harness(t, (url, init) => {
    signal = init.signal;
    return streamResponse({ chunks: [new Error("connection reset")] });
  });
  h.start();
  await waitFor(() => h.timers.size === 1, "reconnect after reset");
  assert.equal(signal.aborted, true);
});

test("close inside onError does not leave a reconnect timer", async (t) => {
  const h = harness(t, () => { throw new Error("offline"); });
  const stream = h.start(() => {}, () => stream.close());
  await sleep(30);
  assert.equal(h.timers.size, 0);
  assert.equal(h.fetchCalls.length, 1);
});

test("split CRLF frames are parsed without waiting for another chunk", async (t) => {
  const payloads = [];
  const h = harness(t, () => streamResponse({
    chunks: [
      'data: {"type":"snapshot","snapshot":{"ok":true}}\r\n',
      "\r\n",
      () => new Promise(() => {}),
    ],
  }));
  h.start((payload) => payloads.push(payload));
  await waitFor(() => payloads.length === 1, "CRLF snapshot payload");
  assert.equal(payloads[0].snapshot.ok, true);
  assert.equal(h.timers.size, 0);
});

test("close clears a pending retry and aborts the active request", async (t) => {
  let signal;
  const h = harness(t, (url, init) => {
    signal = init.signal;
    return streamResponse({ chunks: [() => new Promise(() => {})] });
  });
  const stream = h.start();
  await waitFor(() => h.fetchCalls.length === 1, "pending request");
  stream.close();
  assert.equal(signal.aborted, true);
  assert.equal(h.timers.size, 0);
  await h.fireNextTimer().then(
    () => assert.fail("closed stream unexpectedly left a retry timer"),
    () => {},
  );
  assert.equal(h.fetchCalls.length, 1);
});

test("a valid frame resets the backoff after earlier failures", async (t) => {
  const payloads = [];
  const h = harness(t, (url, init, attempt) => {
    if (attempt <= 2) throw new Error("offline");
    return streamResponse({
      chunks: ['data: {"type":"snapshot"}\n\n', new Error("closed")],
    });
  });
  h.start((payload) => payloads.push(payload));
  await waitFor(() => h.timers.size === 1, "first failure");
  await h.fireNextTimer();
  await waitFor(() => h.timers.size === 1, "second failure");
  await h.fireNextTimer();
  await waitFor(() => payloads.length === 1 && h.timers.size === 1, "post-snapshot retry");
  assert.equal(h.timers.values().next().value.delay, 3000);
});
