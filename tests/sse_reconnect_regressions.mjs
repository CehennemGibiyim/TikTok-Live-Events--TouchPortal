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

function harness(t, fetchImpl, { now = Date.UTC(2026, 0, 1), onLine = true } = {}) {
  const timers = new Map();
  const fetchCalls = [];
  let nextTimerId = 1;
  let stream = null;
  const math = Object.create(Math);
  math.random = () => 0;
  const TestDate = class extends Date {
    constructor(...args) { super(...(args.length ? args : [now])); }
    static now() { return now; }
  };

  class TestAbortController {
    constructor() {
      this.signal = { aborted: false };
    }

    abort() {
      this.signal.aborted = true;
    }
  }

  const window = {};
  const listeners = new Map();
  window.navigator = { onLine };
  window.addEventListener = (type, callback) => {
    if (!listeners.has(type)) listeners.set(type, new Set());
    listeners.get(type).add(callback);
  };
  window.removeEventListener = (type, callback) => {
    listeners.get(type)?.delete(callback);
  };
  const setOnline = (nextOnLine) => {
    window.navigator.onLine = nextOnLine;
    const type = nextOnLine ? "online" : "offline";
    for (const callback of listeners.get(type) || []) callback();
  };
  const listenerCount = (type) => listeners.get(type)?.size || 0;
  const context = vm.createContext({
    window,
    console,
    TextDecoder,
    AbortController: TestAbortController,
    Date: TestDate,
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
    setOnline,
    listenerCount,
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
  for (const [value, expected] of [["42", 42000], ["0", 1000]]) {
    const h = harness(t, () => streamResponse({
      status: 429,
      headers: { "Retry-After": value },
    }));
    h.start();
    await waitFor(() => h.timers.size === 1, `rate-limited reconnect timer for ${value}`);
    assert.equal(h.timers.values().next().value.delay, expected);
  }
});

test("429 honors every HTTP-date Retry-After format", async (t) => {
  const now = Date.UTC(2026, 0, 1);
  const dates = [
    "Thu, 01 Jan 2026 00:00:42 GMT",
    "Thursday, 01-Jan-26 00:00:42 GMT",
    "Thu Jan  1 00:00:42 2026",
  ];
  for (const value of dates) {
    const h = harness(t, () => streamResponse({
      status: 429,
      headers: { "Retry-After": value },
    }), { now });
    h.start();
    await waitFor(() => h.timers.size === 1, `HTTP-date reconnect timer for ${value}`);
    assert.equal(h.timers.values().next().value.delay, 42000);
  }
});

test("a past HTTP-date uses the minimum reconnect delay", async (t) => {
  const now = Date.UTC(2026, 0, 1);
  const value = new Date(now - 42000).toUTCString();
  const h = harness(t, () => streamResponse({
    status: 429,
    headers: { "Retry-After": value },
  }), { now });
  h.start();
  await waitFor(() => h.timers.size === 1, "past HTTP-date reconnect timer");
  assert.equal(h.timers.values().next().value.delay, 1000);
});

test("malformed Retry-After values fall back to local backoff", async (t) => {
  const values = ["not-a-date", " ", "1.5", "-1", "2026-01-01T00:00:42Z"];
  for (const value of values) {
    const h = harness(t, () => streamResponse({
      status: 429,
      headers: { "Retry-After": value },
    }));
    h.start();
    await waitFor(() => h.timers.size === 1, `malformed Retry-After timer for ${value}`);
    assert.equal(h.timers.values().next().value.delay, 3000, JSON.stringify(value));
  }
});

test("an initially offline stream waits for the online event", async (t) => {
  const h = harness(t, () => streamResponse({
    chunks: [() => new Promise(() => {})],
  }), { onLine: false });
  h.start();
  await sleep(20);
  assert.equal(h.fetchCalls.length, 0, "offline stream must not start fetching");
  assert.equal(h.listenerCount("online"), 1);
  assert.equal(h.listenerCount("offline"), 1);

  h.setOnline(true);
  await waitFor(() => h.fetchCalls.length === 1, "initial online reconnect");
});

test("offline aborts the active request and online reconnects once", async (t) => {
  const signals = [];
  const h = harness(t, (url, init) => {
    signals.push(init.signal);
    return streamResponse({ chunks: [() => new Promise(() => {})] });
  });
  const stream = h.start();
  await waitFor(() => h.fetchCalls.length === 1, "active request");
  h.setOnline(false);
  assert.equal(signals[0].aborted, true, "offline must abort the active request");

  h.setOnline(true);
  await waitFor(() => h.fetchCalls.length === 2, "online replacement request");
  await sleep(20);
  assert.equal(h.fetchCalls.length, 2, "online event duplicated the reconnect");
  stream.close();
  assert.equal(h.listenerCount("online"), 0);
  assert.equal(h.listenerCount("offline"), 0);
});

test("a retry timer due while offline does not fetch until online", async (t) => {
  const h = harness(t, () => { throw new Error("offline"); });
  h.start();
  await waitFor(() => h.timers.size === 1, "initial retry timer");
  h.setOnline(false);
  assert.equal(h.timers.size, 1, "offline must preserve the pending retry schedule");

  await h.fireNextTimer();
  assert.equal(h.fetchCalls.length, 1, "offline timer fired a fetch");
  assert.equal(h.timers.size, 0);
  h.setOnline(true);
  await waitFor(() => h.fetchCalls.length === 2, "online fetch after due offline timer");
  await waitFor(() => h.timers.size === 1, "next backoff after online failure");
  assert.equal(h.timers.values().next().value.delay, 6000);
});

test("online does not bypass a pending Retry-After timer", async (t) => {
  const h = harness(t, () => streamResponse({
    status: 429,
    headers: { "Retry-After": "42" },
  }));
  h.start();
  await waitFor(() => h.timers.size === 1, "rate-limit timer");
  assert.equal(h.timers.values().next().value.delay, 42000);

  h.setOnline(false);
  h.setOnline(true);
  await sleep(20);
  assert.equal(h.fetchCalls.length, 1, "online bypassed Retry-After");
  assert.equal(h.timers.size, 1);
  assert.equal(h.timers.values().next().value.delay, 42000);

  await h.fireNextTimer();
  await waitFor(() => h.fetchCalls.length === 2, "retry after the original delay");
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
