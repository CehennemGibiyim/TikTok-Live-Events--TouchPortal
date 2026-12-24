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

function appHarness({ storedToken = null, onAuth, onStatus } = {}) {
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
  let streamStarts = 0;
  let streamCloses = 0;
  window.createLiveEventStream = () => {
    streamStarts += 1;
    return { close() { streamCloses += 1; } };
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
    return fakeResponse(404, { ok: false });
  };
  window.eval(appJs);
  return {
    window,
    requests,
    errors,
    get streamStarts() { return streamStarts; },
    get streamCloses() { return streamCloses; },
    close() { window.close(); },
  };
}

async function submitToken(window, token) {
  const input = window.document.getElementById("apiTokenInput");
  const form = window.document.getElementById("authForm");
  input.value = token;
  form.dispatchEvent(new window.Event("submit", { bubbles: true, cancelable: true }));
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
