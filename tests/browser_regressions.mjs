import assert from "node:assert/strict";
import fs from "node:fs";
import { createRequire } from "node:module";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const require = createRequire(import.meta.url);
// Keep jsdom out of the plugin's runtime dependencies. Run these integration
// checks with TIKTOK_JSDOM_PATH pointing at an isolated jsdom installation.
const { JSDOM, VirtualConsole } = require(process.env.TIKTOK_JSDOM_PATH || "jsdom");
const root = fileURLToPath(new URL("../", import.meta.url));
const indexHtml = fs.readFileSync(path.join(root, "docs/index.html"), "utf8");
const appJs = fs.readFileSync(path.join(root, "docs/app.js"), "utf8");
const overlayHtml = fs.readFileSync(path.join(root, "docs/overlay.html"), "utf8");
const overlayJs = fs.readFileSync(path.join(root, "docs/overlay.js"), "utf8");
const sseJs = fs.readFileSync(path.join(root, "docs/sse.js"), "utf8");
const TOKEN_KEY = "tiktoklive_api_token";
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function waitFor(predicate, label) {
  for (let i = 0; i < 150; i++) {
    if (predicate()) return;
    await sleep(10);
  }
  throw new Error(`Timed out: ${label}`);
}

function fakeResponse(status, data, headers = {}) {
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: new Headers(headers),
    json: async () => data,
  };
}

function appHarness({ storedToken = null, onAuth, onStatus, onEvents } = {}) {
  const errors = [];
  const virtualConsole = new VirtualConsole();
  virtualConsole.on("jsdomError", (error) => errors.push(error));
  const dom = new JSDOM(indexHtml, {
    url: "https://dashboard.test/",
    runScripts: "outside-only",
    virtualConsole,
  });
  const { window } = dom;
  window.Headers = Headers;
  if (storedToken === null) window.localStorage.removeItem(TOKEN_KEY);
  else window.localStorage.setItem(TOKEN_KEY, storedToken);

  const requests = [];
  const streamCloseCounts = [];
  let streamStarts = 0;
  let streamCloses = 0;
  window.createLiveEventStream = (url, onPayload, onError) => {
    const streamIndex = streamStarts;
    streamStarts += 1;
    streamCloseCounts[streamIndex] = 0;
    const stream = {
      close() {
        streamCloses += 1;
        streamCloseCounts[streamIndex] += 1;
      },
    };
    if (onEvents) {
      // Let startSSE assign eventSource before the mocked response arrives.
      Promise.resolve().then(() => window.fetch(url)).then((response) => {
        if (!response.ok) {
          const error = new Error(`Event stream HTTP ${response.status}`);
          error.status = response.status;
          onError(error);
        }
      });
    }
    return stream;
  };
  window.fetch = async (input, init = {}) => {
    const url = String(typeof input === "string" ? input : input.url);
    const headers = new Headers(init.headers || {});
    requests.push({
      url,
      method: init.method || "GET",
      token: headers.get("X-API-Token") || "",
    });
    if (url.endsWith("/api/auth")) {
      return onAuth ? onAuth() : fakeResponse(401, { ok: false, error: "Invalid API token" });
    }
    if (url.endsWith("/api/health")) {
      return fakeResponse(200, { ok: true, authRequired: true });
    }
    if (url.endsWith("/api/status")) {
      return onStatus ? onStatus() : fakeResponse(401, { ok: false, error: "Unauthorized" });
    }
    if (url.endsWith("/api/catalog")) {
      return fakeResponse(200, { plugin: {}, settings: [], categories: [], stats: {} });
    }
    if (url.endsWith("/api/events") && onEvents) return onEvents();
    return fakeResponse(404, { ok: false });
  };
  window.eval(appJs);
  return {
    window,
    requests,
    errors,
    get streamStarts() { return streamStarts; },
    get streamCloses() { return streamCloses; },
    get streamCloseCounts() { return streamCloseCounts; },
    close() { window.close(); },
  };
}

async function submitToken(window, token) {
  const input = window.document.getElementById("apiTokenInput");
  const form = window.document.getElementById("authForm");
  input.value = token;
  form.dispatchEvent(new window.Event("submit", { bubbles: true, cancelable: true }));
}

function dispatchTokenStorageEvent(window, oldValue, newValue) {
  // A real storage event is delivered to other documents, not the writer.
  // Dispatch it explicitly to model this window as the receiving tab.
  window.dispatchEvent(new window.StorageEvent("storage", {
    key: TOKEN_KEY,
    oldValue,
    newValue,
    storageArea: window.localStorage,
    url: window.location.href,
  }));
}

function setTokenFromOtherTab(window, token) {
  const oldValue = window.localStorage.getItem(TOKEN_KEY);
  if (token === null) window.localStorage.removeItem(TOKEN_KEY);
  else window.localStorage.setItem(TOKEN_KEY, token);
  dispatchTokenStorageEvent(window, oldValue, token);
}

function overlaySnapshot(instanceId, events = []) {
  return {
    instanceId,
    status: "Connected",
    metrics: {
      viewers: "1",
      likes: "2",
      totalDiamonds: "3",
      streamUptimeFormatted: "00:01:00",
      peakViewers: "1",
    },
    goals: { diamonds: { current: 0, target: 100, progress: 0 } },
    poll: { active: false },
    leaderboard: { topGifters: [], topChatters: [] },
    topViewers: [],
    messages: [],
    events,
    giftAlert: { seq: 0 },
    customAlert: { seq: 0 },
    fxTrigger: { seq: 0 },
    wheel: { seq: 0 },
  };
}

function overlayEvent(id, summary) {
  return {
    id,
    time: "12:00:00",
    kind: "newFollower",
    user: "Viewer",
    summary,
  };
}

function overlayAuthHarness(
  onEvents,
  onStatus = () => fakeResponse(200, overlaySnapshot("instance")),
  { manualInitRetry = false, realSSE = false } = {},
) {
  const errors = [];
  const virtualConsole = new VirtualConsole();
  virtualConsole.on("jsdomError", (error) => errors.push(error));
  const dom = new JSDOM(overlayHtml, {
    url: "https://overlay.test/",
    runScripts: "outside-only",
    virtualConsole,
  });
  const { window } = dom;
  window.Headers = Headers;
  window.localStorage.setItem(TOKEN_KEY, "old-token");
  const requests = [];
  const streamCloseCounts = [];
  const initRetries = new Map();
  let streamStarts = 0;
  let streamCloses = 0;
  let nextInitRetryId = -1;

  if (manualInitRetry) {
    const nativeSetTimeout = window.setTimeout.bind(window);
    const nativeClearTimeout = window.clearTimeout.bind(window);
    window.setTimeout = (callback, delay, ...args) => {
      if (delay !== 3000) return nativeSetTimeout(callback, delay, ...args);
      const id = nextInitRetryId--;
      initRetries.set(id, callback);
      return id;
    };
    window.clearTimeout = (id) => {
      if (initRetries.has(id)) initRetries.delete(id);
      else nativeClearTimeout(id);
    };
  }

  window.fetch = async (input, init = {}) => {
    const url = String(typeof input === "string" ? input : input.url);
    const headers = new Headers(init.headers || {});
    requests.push({ url, token: headers.get("X-API-Token") || "" });
    if (url.endsWith("/api/health")) {
      return fakeResponse(200, { ok: true, authRequired: true });
    }
    if (url.endsWith("/api/status")) return onStatus();
    if (url.endsWith("/api/events")) return onEvents();
    return fakeResponse(404, { ok: false });
  };
  if (realSSE) {
    // Exercise the actual fetch reader as well as the overlay wrapper. Its
    // initial connect starts before the factory returns, which is an important
    // authentication-race boundary.
    window.AbortController = AbortController;
    window.TextDecoder = TextDecoder;
    window.eval(sseJs);
    const factory = window.createLiveEventStream;
    window.createLiveEventStream = (...args) => {
      const streamIndex = streamStarts;
      streamStarts += 1;
      streamCloseCounts[streamIndex] = 0;
      const stream = factory(...args);
      const close = stream.close.bind(stream);
      stream.close = () => {
        streamCloses += 1;
        streamCloseCounts[streamIndex] += 1;
        close();
      };
      return stream;
    };
  } else {
    window.createLiveEventStream = (url, onPayload, onError) => {
      const streamIndex = streamStarts;
      streamStarts += 1;
      streamCloseCounts[streamIndex] = 0;
      const stream = {
        close() {
          streamCloses += 1;
          streamCloseCounts[streamIndex] += 1;
        },
      };
      // Let overlay init assign eventSource before the mocked response arrives.
      Promise.resolve().then(() => window.fetch(url)).then((response) => {
        if (!response.ok) {
          const error = new Error(`Event stream HTTP ${response.status}`);
          error.status = response.status;
          onError(error);
        }
      });
      return stream;
    };
  }

  return {
    window,
    requests,
    errors,
    get streamStarts() { return streamStarts; },
    get streamCloses() { return streamCloses; },
    get streamCloseCounts() { return streamCloseCounts; },
    get pendingInitRetries() { return initRetries.size; },
    runInitRetry() {
      const entry = initRetries.entries().next().value;
      assert.ok(entry, "an overlay init retry must be pending");
      const [id, callback] = entry;
      initRetries.delete(id);
      callback();
    },
    close() { window.close(); },
  };
}

test("invalid form token is never persisted", async () => {
  const harness = appHarness();
  try {
    const { window } = harness;
    await sleep(30);
    await submitToken(window, "bad");
    await waitFor(
      () => window.document.getElementById("toast").textContent.includes("Geçersiz"),
      "invalid-token toast",
    );
    assert.equal(window.localStorage.getItem(TOKEN_KEY), null);
    assert.equal(window.document.querySelector("#authForm button").disabled, false);
    assert.deepEqual(harness.errors, []);
  } finally {
    harness.close();
  }
});

test("valid token is stored only after authentication succeeds", async () => {
  let releaseAuth;
  const harness = appHarness({
    onAuth: () => new Promise((resolve) => {
      releaseAuth = () => resolve(fakeResponse(200, { ok: true, authRequired: true }));
    }),
  });
  try {
    const { window } = harness;
    await sleep(30);
    await submitToken(window, "good");
    await waitFor(() => typeof releaseAuth === "function", "pending auth request");
    assert.equal(window.localStorage.getItem(TOKEN_KEY), null);
    assert.equal(window.document.querySelector("#authForm button").disabled, true);
    releaseAuth();
    await waitFor(
      () => window.document.getElementById("toast").textContent.includes("doğrulandı"),
      "successful-auth toast",
    );
    assert.equal(window.localStorage.getItem(TOKEN_KEY), "good");
    assert.equal(window.document.querySelector("#authForm button").disabled, false);
    assert.deepEqual(harness.errors, []);
  } finally {
    harness.close();
  }
});

test("background 401 clears a bad token without opening anonymous SSE", async () => {
  const harness = appHarness({ storedToken: "bad" });
  try {
    const { window } = harness;
    await waitFor(() => window.localStorage.getItem(TOKEN_KEY) === null, "background token clearance");
    await waitFor(
      () => window.document.getElementById("toast").textContent.includes("tekrar giriş"),
      "background-401 toast",
    );
    const requestCount = harness.requests.length;
    await sleep(60);
    const lateBadRequests = harness.requests.slice(requestCount).filter((request) => request.token === "bad");
    assert.deepEqual(lateBadRequests, []);
    assert.equal(harness.streamStarts, 0, "auth-required SSE must wait for a verified token");
    assert.equal(window.document.getElementById("authBanner").classList.contains("hidden"), false);
    assert.deepEqual(harness.errors, []);
  } finally {
    harness.close();
  }
});

test("429 displays Retry-After and does not persist the token", async () => {
  const harness = appHarness({
    onAuth: () => fakeResponse(
      429,
      { ok: false, retryAfter: 42 },
      { "Retry-After": "42" },
    ),
  });
  try {
    const { window } = harness;
    await sleep(30);
    await submitToken(window, "bad");
    await waitFor(
      () => window.document.getElementById("toast").textContent.includes("42"),
      "rate-limit toast",
    );
    assert.match(window.document.getElementById("toast").textContent, /42 saniye/);
    assert.equal(window.localStorage.getItem(TOKEN_KEY), null);
    assert.deepEqual(harness.errors, []);
  } finally {
    harness.close();
  }
});

test("late 401 for an old token cannot erase a newly verified token", async () => {
  let releaseStatus;
  const harness = appHarness({
    storedToken: "old-bad",
    onStatus: () => new Promise((resolve) => {
      releaseStatus = () => resolve(fakeResponse(401, { ok: false }));
    }),
    onAuth: () => fakeResponse(200, { ok: true, authRequired: true }),
  });
  try {
    const { window } = harness;
    await waitFor(() => typeof releaseStatus === "function", "pending old status request");
    await submitToken(window, "good");
    await waitFor(() => window.localStorage.getItem(TOKEN_KEY) === "good", "new token storage");
    releaseStatus();
    await sleep(40);
    assert.equal(window.localStorage.getItem(TOKEN_KEY), "good");
    assert.deepEqual(harness.errors, []);
  } finally {
    harness.close();
  }
});

test("late status 401 after same-token reauth preserves the verified session", async () => {
  let releaseOldStatus;
  let statusCalls = 0;
  const harness = appHarness({
    storedToken: "same-token",
    onStatus: () => {
      statusCalls += 1;
      if (statusCalls === 1) {
        return new Promise((resolve) => {
          releaseOldStatus = () => resolve(fakeResponse(401, { ok: false }));
        });
      }
      return fakeResponse(200, overlaySnapshot("instance"));
    },
    onAuth: () => fakeResponse(200, { ok: true, authRequired: true }),
  });
  try {
    const { window } = harness;
    await waitFor(() => typeof releaseOldStatus === "function", "pending old status request");
    await submitToken(window, "same-token");
    await waitFor(
      () => window.document.getElementById("toast").textContent.includes("doğrulandı"),
      "same-token reauthentication",
    );

    releaseOldStatus();
    await sleep(50);
    assert.equal(window.localStorage.getItem(TOKEN_KEY), "same-token");
    assert.equal(window.document.getElementById("authBanner").classList.contains("hidden"), true);
    assert.deepEqual(harness.errors, []);
  } finally {
    harness.close();
  }
});

test("late dashboard 401 for same-token reauth cannot close replacement SSE", async () => {
  let releaseOldEvents;
  const oldEvents = new Promise((resolve) => {
    releaseOldEvents = () => resolve(fakeResponse(401, { ok: false }));
  });
  let eventCalls = 0;
  const harness = appHarness({
    storedToken: "same-token",
    onStatus: () => fakeResponse(200, overlaySnapshot("instance")),
    onAuth: () => fakeResponse(200, { ok: true, authRequired: true }),
    onEvents: () => {
      eventCalls += 1;
      return eventCalls === 1 ? oldEvents : fakeResponse(200, { ok: true });
    },
  });
  try {
    const { window } = harness;
    await waitFor(() => harness.streamStarts === 1, "initial dashboard stream");
    await waitFor(
      () => harness.requests.some((request) => request.url.endsWith("/api/events")),
      "pending initial dashboard stream request",
    );

    // Re-authenticate with the same credential through the real form handler.
    await submitToken(window, "same-token");
    await waitFor(() => harness.streamStarts === 2, "replacement dashboard stream");
    assert.equal(window.localStorage.getItem(TOKEN_KEY), "same-token");
    assert.equal(harness.streamCloseCounts[0], 1);
    assert.equal(harness.streamCloseCounts[1], 0);

    // The retired request fails only after the replacement is active.
    releaseOldEvents();
    await sleep(50);
    assert.equal(window.localStorage.getItem(TOKEN_KEY), "same-token");
    assert.equal(harness.streamStarts, 2);
    assert.equal(harness.streamCloseCounts[0], 1);
    assert.equal(harness.streamCloseCounts[1], 0);
    assert.deepEqual(harness.errors, []);
  } finally {
    harness.close();
  }
});

test("dashboard storage token replacement retires old SSE and ignores late 401", async () => {
  let releaseOldEvents;
  const oldEvents = new Promise((resolve) => {
    releaseOldEvents = () => resolve(fakeResponse(401, { ok: false }));
  });
  let eventCalls = 0;
  const harness = appHarness({
    storedToken: "old-token",
    onStatus: () => fakeResponse(200, overlaySnapshot("instance")),
    onEvents: () => {
      eventCalls += 1;
      return eventCalls === 1 ? oldEvents : fakeResponse(200, { ok: true });
    },
  });
  try {
    const { window } = harness;
    await waitFor(() => harness.streamStarts === 1, "initial dashboard stream");
    await waitFor(
      () => harness.requests.some((request) => request.url.endsWith("/api/events")),
      "pending old dashboard stream",
    );

    setTokenFromOtherTab(window, "new-token");
    await waitFor(() => harness.streamStarts === 2, "storage-triggered replacement stream");
    assert.equal(harness.streamCloseCounts[0], 1);
    assert.equal(harness.streamCloseCounts[1], 0);
    assert.deepEqual(
      harness.requests.filter((request) => request.url.endsWith("/api/events")).map((request) => request.token),
      ["old-token", "new-token"],
    );

    releaseOldEvents();
    await sleep(50);
    assert.equal(window.localStorage.getItem(TOKEN_KEY), "new-token");
    assert.equal(harness.streamCloseCounts[1], 0);
    assert.equal(window.document.getElementById("authBanner").classList.contains("hidden"), true);
    assert.deepEqual(harness.errors, []);
  } finally {
    harness.close();
  }
});

test("dashboard storage logout closes SSE and a later login reopens it", async () => {
  const harness = appHarness({
    storedToken: "old-token",
    onStatus: () => fakeResponse(200, overlaySnapshot("instance")),
    onEvents: () => fakeResponse(200, { ok: true }),
  });
  try {
    const { window } = harness;
    await waitFor(() => harness.streamStarts === 1, "initial dashboard stream");
    setTokenFromOtherTab(window, null);
    await waitFor(() => harness.streamCloses === 1, "storage-triggered dashboard logout");
    assert.equal(window.localStorage.getItem(TOKEN_KEY), null);
    assert.equal(window.document.getElementById("authBanner").classList.contains("hidden"), false);
    await sleep(40);
    assert.equal(harness.streamStarts, 1, "logout must not open anonymous SSE");

    setTokenFromOtherTab(window, "new-token");
    await waitFor(() => harness.streamStarts === 2, "storage-triggered dashboard login");
    assert.equal(harness.streamCloseCounts[1], 0);
    assert.equal(window.document.getElementById("authBanner").classList.contains("hidden"), true);
    assert.deepEqual(harness.errors, []);
  } finally {
    harness.close();
  }
});

test("storage login supersedes a pending dashboard auth response", async () => {
  let releaseAuth;
  const harness = appHarness({
    storedToken: "old-token",
    onStatus: () => fakeResponse(200, overlaySnapshot("instance")),
    onEvents: () => fakeResponse(200, { ok: true }),
    onAuth: () => new Promise((resolve) => {
      releaseAuth = () => resolve(fakeResponse(200, { ok: true, authRequired: true }));
    }),
  });
  try {
    const { window } = harness;
    await waitFor(() => harness.streamStarts === 1, "initial dashboard stream");
    await submitToken(window, "stale-login");
    await waitFor(() => typeof releaseAuth === "function", "pending dashboard auth");

    setTokenFromOtherTab(window, "new-token");
    await sleep(30);
    releaseAuth();
    await sleep(50);
    assert.equal(window.localStorage.getItem(TOKEN_KEY), "new-token");
    assert.equal(harness.streamStarts, 2);
    assert.deepEqual(
      harness.requests.filter((request) => request.url.endsWith("/api/events")).map((request) => request.token),
      ["old-token", "new-token"],
    );
    assert.equal(window.document.querySelector("#authForm button").disabled, false);
    assert.deepEqual(harness.errors, []);
  } finally {
    harness.close();
  }
});

test("dashboard 401 respects a shared token write before storage event delivery", async () => {
  let releaseOldEvents;
  const oldEvents = new Promise((resolve) => {
    releaseOldEvents = () => resolve(fakeResponse(401, { ok: false }));
  });
  let eventCalls = 0;
  const harness = appHarness({
    storedToken: "old-token",
    onStatus: () => fakeResponse(200, overlaySnapshot("instance")),
    onEvents: () => {
      eventCalls += 1;
      return eventCalls === 1 ? oldEvents : fakeResponse(200, { ok: true });
    },
  });
  try {
    const { window } = harness;
    await waitFor(() => harness.streamStarts === 1, "initial dashboard stream");
    await waitFor(
      () => harness.requests.some((request) => request.url.endsWith("/api/events")),
      "pending old dashboard stream",
    );

    // Shared storage changes synchronously in the writer; this tab's storage
    // event is still queued. The late 401 must already observe the new value.
    window.localStorage.setItem(TOKEN_KEY, "new-token");
    releaseOldEvents();
    await sleep(40);
    assert.equal(window.localStorage.getItem(TOKEN_KEY), "new-token");
    assert.equal(harness.streamCloseCounts[0], 0);

    dispatchTokenStorageEvent(window, "old-token", "new-token");
    await waitFor(() => harness.streamStarts === 2, "replacement after queued storage event");
    assert.equal(harness.streamCloseCounts[0], 1);
    assert.equal(harness.streamCloseCounts[1], 0);
    assert.deepEqual(harness.errors, []);
  } finally {
    harness.close();
  }
});

test("shared token write supersedes pending auth before storage event delivery", async () => {
  let releaseAuth;
  const harness = appHarness({
    storedToken: "old-token",
    onStatus: () => fakeResponse(200, overlaySnapshot("instance")),
    onEvents: () => fakeResponse(200, { ok: true }),
    onAuth: () => new Promise((resolve) => {
      releaseAuth = () => resolve(fakeResponse(200, { ok: true, authRequired: true }));
    }),
  });
  try {
    const { window } = harness;
    await waitFor(() => harness.streamStarts === 1, "initial dashboard stream");
    await submitToken(window, "stale-login");
    await waitFor(() => typeof releaseAuth === "function", "pending dashboard auth");

    window.localStorage.setItem(TOKEN_KEY, "new-token");
    releaseAuth();
    await sleep(50);
    assert.equal(window.localStorage.getItem(TOKEN_KEY), "new-token");
    assert.equal(harness.streamStarts, 1, "stale auth opened a stream before the storage event");

    dispatchTokenStorageEvent(window, "old-token", "new-token");
    await waitFor(() => harness.streamStarts === 2, "replacement after queued storage event");
    assert.deepEqual(
      harness.requests.filter((request) => request.url.endsWith("/api/events")).map((request) => request.token),
      ["old-token", "new-token"],
    );
    assert.equal(window.document.querySelector("#authForm button").disabled, false);
    assert.deepEqual(harness.errors, []);
  } finally {
    harness.close();
  }
});

test("local background 401 does not cancel a pending valid login", async () => {
  let releaseAuth;
  let statusCalls = 0;
  const harness = appHarness({
    storedToken: "old-token",
    onStatus: () => {
      statusCalls += 1;
      return statusCalls === 1
        ? fakeResponse(200, overlaySnapshot("instance"))
        : fakeResponse(401, { ok: false });
    },
    onEvents: () => fakeResponse(200, { ok: true }),
    onAuth: () => new Promise((resolve) => {
      releaseAuth = () => resolve(fakeResponse(200, { ok: true, authRequired: true }));
    }),
  });
  try {
    const { window } = harness;
    await waitFor(() => harness.streamStarts === 1, "initial dashboard stream");
    await submitToken(window, "new-token");
    await waitFor(() => typeof releaseAuth === "function", "pending valid login");

    const backgroundStatus = await window.fetch("/api/status");
    assert.equal(backgroundStatus.status, 401);
    assert.equal(window.localStorage.getItem(TOKEN_KEY), null);
    assert.equal(harness.streamCloseCounts[0], 1);

    releaseAuth();
    await waitFor(() => window.localStorage.getItem(TOKEN_KEY) === "new-token", "valid login after background 401");
    await waitFor(() => harness.streamStarts === 2, "replacement stream after valid login");
    assert.equal(harness.streamCloseCounts[1], 0);
    assert.equal(window.document.getElementById("authBanner").classList.contains("hidden"), true);
    assert.deepEqual(harness.errors, []);
  } finally {
    harness.close();
  }
});

test("failed same-token reauth revokes and closes the current dashboard stream", async () => {
  const harness = appHarness({
    storedToken: "same-token",
    onStatus: () => fakeResponse(200, overlaySnapshot("instance")),
    onEvents: () => fakeResponse(200, { ok: true }),
    onAuth: () => fakeResponse(401, { ok: false, error: "Invalid API token" }),
  });
  try {
    const { window } = harness;
    await waitFor(() => harness.streamStarts === 1, "initial dashboard stream");
    await submitToken(window, "same-token");
    await waitFor(
      () => window.document.getElementById("toast").textContent.includes("Geçersiz"),
      "failed same-token reauth",
    );
    await sleep(40);
    assert.equal(window.localStorage.getItem(TOKEN_KEY), null);
    assert.equal(harness.streamCloseCounts[0], 1);
    assert.equal(harness.streamStarts, 1, "failed reauth must not leave an anonymous reconnect");
    assert.equal(window.document.getElementById("authBanner").classList.contains("hidden"), false);
    assert.deepEqual(harness.errors, []);
  } finally {
    harness.close();
  }
});

test("failed different-token login preserves the current dashboard session", async () => {
  const harness = appHarness({
    storedToken: "good-token",
    onStatus: () => fakeResponse(200, overlaySnapshot("instance")),
    onEvents: () => fakeResponse(200, { ok: true }),
    onAuth: () => fakeResponse(401, { ok: false, error: "Invalid API token" }),
  });
  try {
    const { window } = harness;
    await waitFor(() => harness.streamStarts === 1, "initial dashboard stream");
    await submitToken(window, "bad-new-token");
    await waitFor(
      () => window.document.getElementById("toast").textContent.includes("Geçersiz"),
      "failed different-token login",
    );
    await sleep(40);
    assert.equal(window.localStorage.getItem(TOKEN_KEY), "good-token");
    assert.equal(harness.streamStarts, 1);
    assert.equal(harness.streamCloses, 0);
    assert.deepEqual(harness.errors, []);
  } finally {
    harness.close();
  }
});

test("overlay restart isolates sequence numbers and rejects stale instances", async () => {
  const errors = [];
  const virtualConsole = new VirtualConsole();
  virtualConsole.on("jsdomError", (error) => errors.push(error));
  const dom = new JSDOM(overlayHtml, {
    url: "https://overlay.test/?hide=fx,goals,poll,pinned,customalert,top,leaderboard,chat",
    runScripts: "outside-only",
    virtualConsole,
  });
  const { window } = dom;
  window.Headers = Headers;
  let publish;
  window.createLiveEventStream = (url, onPayload) => {
    publish = onPayload;
    return { close() {} };
  };
  window.fetch = async (input) => {
    const url = String(typeof input === "string" ? input : input.url);
    if (url.endsWith("/api/health")) return fakeResponse(200, { ok: true });
    if (url.endsWith("/api/status")) {
      return fakeResponse(200, overlaySnapshot("old-instance", [overlayEvent(1, "old-initial-history")]));
    }
    return fakeResponse(404, { ok: false });
  };

  const alertPopup = window.document.getElementById("alertPopup");
  const alertText = window.document.getElementById("alertText");
  let alertWrites = 0;
  const observer = new window.MutationObserver(() => { alertWrites += 1; });
  observer.observe(alertText, { childList: true, characterData: true, subtree: true });
  const send = async (snapshot) => {
    publish({ type: "snapshot", snapshot });
    await sleep(20);
  };

  try {
    window.eval(overlayJs);
    await waitFor(() => typeof publish === "function", "overlay SSE initialization");
    await sleep(20);
    assert.equal(alertPopup.classList.contains("hidden"), true, "initial history must not replay");

    await send(overlaySnapshot("new-instance"));
    await send(overlaySnapshot("new-instance", [overlayEvent(1, "new-instance-event")]));
    assert.equal(alertPopup.classList.contains("hidden"), false);
    assert.match(alertText.textContent, /new-instance-event/);
    const writesAfterNewEvent = alertWrites;

    await send(overlaySnapshot("new-instance", [overlayEvent(1, "new-instance-event")]));
    assert.equal(alertWrites, writesAfterNewEvent, "duplicate event must be ignored");

    await send(overlaySnapshot("old-instance"));
    await send(overlaySnapshot("old-instance", [overlayEvent(2, "stale-old-event")]));
    assert.equal(alertPopup.classList.contains("hidden"), false);
    assert.match(alertText.textContent, /new-instance-event/);
    assert.equal(alertWrites, writesAfterNewEvent, "stale instance caused another alert");
    assert.deepEqual(errors, []);
  } finally {
    observer.disconnect();
    window.close();
  }
});

test("overlay stream 401 revokes the current token and closes SSE", async () => {
  const harness = overlayAuthHarness(
    () => fakeResponse(401, { ok: false }),
    undefined,
    { realSSE: true },
  );
  try {
    const { window } = harness;
    window.eval(overlayJs);
    await waitFor(() => harness.streamStarts === 1, "overlay authenticated stream");
    await waitFor(() => harness.streamCloses === 1, "overlay stream close after 401");
    assert.equal(window.localStorage.getItem(TOKEN_KEY), null);
    assert.deepEqual(harness.errors, []);
  } finally {
    harness.close();
  }
});

test("overlay status 401 cannot open an anonymous replacement stream", async () => {
  const harness = overlayAuthHarness(
    () => fakeResponse(200, { ok: true }),
    () => fakeResponse(401, { ok: false }),
  );
  try {
    const { window } = harness;
    window.eval(overlayJs);
    await sleep(60);
    assert.equal(window.localStorage.getItem(TOKEN_KEY), null);
    assert.equal(harness.streamStarts, 0);
    assert.deepEqual(harness.errors, []);
  } finally {
    harness.close();
  }
});

test("late overlay 401 for an old token preserves its replacement", async () => {
  let releaseEvents;
  const pendingEvents = new Promise((resolve) => {
    releaseEvents = () => resolve(fakeResponse(401, { ok: false }));
  });
  const harness = overlayAuthHarness(() => pendingEvents);
  try {
    const { window } = harness;
    window.eval(overlayJs);
    await waitFor(
      () => harness.requests.some((request) => request.url.endsWith("/api/events")),
      "pending old-token stream",
    );
    window.localStorage.setItem(TOKEN_KEY, "new-token");
    releaseEvents();
    await sleep(40);
    assert.equal(window.localStorage.getItem(TOKEN_KEY), "new-token");
    assert.equal(harness.streamCloses, 0);
    assert.deepEqual(harness.errors, []);
  } finally {
    harness.close();
  }
});

test("late overlay 401 from a retired init cannot close replacement SSE", async () => {
  let releaseOldEvents;
  const oldEvents = new Promise((resolve) => {
    releaseOldEvents = () => resolve(fakeResponse(401, { ok: false }));
  });
  let eventCalls = 0;
  let statusCalls = 0;
  const harness = overlayAuthHarness(
    () => {
      eventCalls += 1;
      return eventCalls === 1 ? oldEvents : fakeResponse(200, { ok: true });
    },
    () => {
      statusCalls += 1;
      return statusCalls === 2
        ? fakeResponse(401, { ok: false })
        : fakeResponse(200, overlaySnapshot("instance"));
    },
    { manualInitRetry: true },
  );
  try {
    const { window } = harness;
    window.eval(overlayJs);
    await waitFor(() => harness.streamStarts === 1, "initial overlay stream");
    await waitFor(
      () => harness.requests.some((request) => request.url.endsWith("/api/events")),
      "pending initial stream request",
    );

    // A current 401 retires the first init and schedules its public retry.
    const response = await window.fetch("/api/status");
    assert.equal(response.status, 401);
    assert.equal(window.localStorage.getItem(TOKEN_KEY), null);
    assert.equal(harness.streamCloseCounts[0], 1);
    await waitFor(() => harness.pendingInitRetries === 1, "manual init retry");

    // Re-authenticate with the same credential and open a replacement stream.
    window.localStorage.setItem(TOKEN_KEY, "old-token");
    harness.runInitRetry();
    await waitFor(() => harness.streamStarts === 2, "replacement overlay stream");
    assert.equal(harness.streamCloseCounts[1], 0);

    // The retired request now fails. Its late response must not revoke the
    // replacement login or close the replacement stream.
    releaseOldEvents();
    await sleep(40);
    assert.equal(window.localStorage.getItem(TOKEN_KEY), "old-token");
    assert.equal(harness.streamStarts, 2);
    assert.equal(harness.streamCloseCounts[0], 1);
    assert.equal(harness.streamCloseCounts[1], 0);
    assert.deepEqual(harness.errors, []);
  } finally {
    harness.close();
  }
});

test("overlay storage token replacement restarts SSE and rejects late 401", async () => {
  let releaseOldEvents;
  const oldEvents = new Promise((resolve) => {
    releaseOldEvents = () => resolve(fakeResponse(401, { ok: false }));
  });
  let eventCalls = 0;
  const harness = overlayAuthHarness(() => {
    eventCalls += 1;
    return eventCalls === 1 ? oldEvents : fakeResponse(200, { ok: true });
  });
  try {
    const { window } = harness;
    window.eval(overlayJs);
    await waitFor(() => harness.streamStarts === 1, "initial overlay stream");
    await waitFor(
      () => harness.requests.some((request) => request.url.endsWith("/api/events")),
      "pending old overlay stream",
    );

    setTokenFromOtherTab(window, "new-token");
    await waitFor(() => harness.streamStarts === 2, "storage-triggered overlay replacement");
    assert.equal(harness.streamCloseCounts[0], 1);
    assert.equal(harness.streamCloseCounts[1], 0);
    assert.deepEqual(
      harness.requests.filter((request) => request.url.endsWith("/api/events")).map((request) => request.token),
      ["old-token", "new-token"],
    );

    releaseOldEvents();
    await sleep(50);
    assert.equal(window.localStorage.getItem(TOKEN_KEY), "new-token");
    assert.equal(harness.streamCloseCounts[1], 0);
    assert.deepEqual(harness.errors, []);
  } finally {
    harness.close();
  }
});

test("overlay storage logout closes SSE and a later login reopens it immediately", async () => {
  const harness = overlayAuthHarness(
    () => fakeResponse(200, { ok: true }),
    undefined,
    { manualInitRetry: true },
  );
  try {
    const { window } = harness;
    window.eval(overlayJs);
    await waitFor(() => harness.streamStarts === 1, "initial overlay stream");
    setTokenFromOtherTab(window, null);
    await waitFor(() => harness.streamCloses === 1, "storage-triggered overlay logout");
    await waitFor(() => harness.pendingInitRetries === 1, "logged-out overlay retry");
    await sleep(40);
    assert.equal(harness.streamStarts, 1, "overlay logout must not open anonymous SSE");
    assert.equal(
      harness.requests.filter((request) => request.url.endsWith("/api/events") && !request.token).length,
      0,
    );

    setTokenFromOtherTab(window, "new-token");
    await waitFor(() => harness.streamStarts === 2, "immediate storage-triggered overlay login");
    assert.equal(harness.pendingInitRetries, 0);
    assert.equal(harness.streamCloseCounts[1], 0);
    assert.deepEqual(harness.errors, []);
  } finally {
    harness.close();
  }
});

test("overlay never opens anonymous SSE when auth is required", async () => {
  const errors = [];
  const virtualConsole = new VirtualConsole();
  virtualConsole.on("jsdomError", (error) => errors.push(error));
  const dom = new JSDOM(overlayHtml, {
    url: "https://overlay.test/",
    runScripts: "outside-only",
    virtualConsole,
  });
  const { window } = dom;
  window.Headers = Headers;
  window.localStorage.removeItem(TOKEN_KEY);
  let nativeStarts = 0;
  let fetchStarts = 0;
  window.EventSource = class {
    constructor(url) {
      nativeStarts += 1;
      this.url = url;
    }
    close() {}
  };
  window.createLiveEventStream = () => {
    fetchStarts += 1;
    return { close() {} };
  };
  window.fetch = async (input) => {
    const url = String(typeof input === "string" ? input : input.url);
    if (url.endsWith("/api/health")) {
      return fakeResponse(200, { ok: true, authRequired: true });
    }
    if (url.endsWith("/api/status")) {
      return fakeResponse(401, { ok: false, error: "Unauthorized" });
    }
    return fakeResponse(404, { ok: false });
  };

  try {
    window.eval(overlayJs);
    await sleep(100);
    assert.equal(nativeStarts, 0, "native EventSource must not be anonymous");
    assert.equal(fetchStarts, 0, "fetch SSE must not be anonymous");
    assert.deepEqual(errors, []);
  } finally {
    window.close();
  }
});
