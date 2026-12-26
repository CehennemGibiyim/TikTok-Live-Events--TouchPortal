import assert from "node:assert/strict";
import fs from "node:fs/promises";
import http from "node:http";
import { createRequire } from "node:module";
import { tmpdir } from "node:os";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

// Optional test-only dependencies; nothing here is a plugin/runtime dependency.
const modulesPath = process.env.TIKTOK_CHROMIUM_PATH;
const snapshotPath = process.env.TIKTOK_BROWSER_SNAPSHOT;
if (!modulesPath || !snapshotPath) {
  throw new Error("TIKTOK_CHROMIUM_PATH and TIKTOK_BROWSER_SNAPSHOT are required");
}
const require = createRequire(import.meta.url);
const moduleUrl = (...parts) => pathToFileURL(path.join(modulesPath, ...parts)).href;
const { chromium: pw } = require(path.join(modulesPath, "playwright-core"));
const { default: Chromium } = await import(moduleUrl("@sparticuz", "chromium", "build", "index.js"));
const { inflate } = await import(moduleUrl("@sparticuz", "chromium", "build", "lambdafs.js"));
const { setupLambdaEnvironment } = await import(moduleUrl("@sparticuz", "chromium", "build", "helper.js"));

// The package only auto-extracts these libraries on Amazon Linux. Explicitly
// inflating them also lets the optional test run on minimal Debian containers.
await inflate(path.join(modulesPath, "@sparticuz", "chromium", "bin", "al2023.tar.br"));
setupLambdaEnvironment(path.join(tmpdir(), "al2023", "lib"));

const root = fileURLToPath(new URL("../docs", import.meta.url));
const snapshot = JSON.parse(await fs.readFile(snapshotPath, "utf8"));
const types = {
  ".html": "text/html; charset=utf-8",
  ".js": "text/javascript; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".json": "application/json",
};
const streams = new Set();
const eventRequests = [];
let rejectGood = false;
let reconnectMode = false;
let reconnectEventCount = 0;
const reconnectTokens = [];
let syncMode = false;
let syncCurrentToken = "";
const syncEventTokens = [];
const syncStatusTokens = [];
let holdOld = false;
let holdOldStatus = false;
let oldGateOpen = false;
let releaseOldGate;
const oldGate = new Promise((resolve) => { releaseOldGate = resolve; });
const releaseOld = () => { oldGateOpen = true; releaseOldGate(); };
const waitForOldGate = () => oldGateOpen ? Promise.resolve() : oldGate;

const server = http.createServer(async (req, res) => {
  const url = new URL(req.url, "http://browser.test");
  const token = req.headers["x-api-token"] || "";
  const send = (status, body, headers = {}) => {
    if (res.destroyed) return;
    res.writeHead(status, { "Content-Type": "application/json", ...headers });
    res.end(typeof body === "string" ? body : JSON.stringify(body));
  };
  if (url.pathname === "/api/health") {
    return send(200, { ok: true, authRequired: true });
  }
  if (url.pathname === "/api/auth" && req.method === "POST") {
    let body = "";
    for await (const chunk of req) body += chunk;
    const submittedToken = JSON.parse(body).token;
    const valid = submittedToken === "good-token" || (syncMode && submittedToken === "next-token");
    if (syncMode && valid) syncCurrentToken = submittedToken;
    return send(valid ? 200 : 401, valid ? { ok: true } : { error: "invalid" });
  }
  if (url.pathname === "/api/events") {
    if (syncMode) {
      syncEventTokens.push(token);
      if (!syncCurrentToken || token !== syncCurrentToken) {
        return send(401, { error: "unauthorized" });
      }
      res.writeHead(200, {
        "Content-Type": "text/event-stream",
        "Cache-Control": "no-cache",
        Connection: "keep-alive",
      });
      res.write(`data: ${JSON.stringify({ type: "snapshot", snapshot })}\n\n`);
      streams.add(res);
      req.on("close", () => streams.delete(res));
      return;
    }
    if (reconnectMode) {
      reconnectEventCount += 1;
      reconnectTokens.push(token);
      if (token !== "good-token") {
        return send(401, { error: "unauthorized" });
      }
      if (reconnectEventCount === 1) {
        // A real EOF must drive the fetch reader into its reconnect path.
        res.writeHead(200, {
          "Content-Type": "text/event-stream",
          "Cache-Control": "no-cache",
        });
        res.write(`data: ${JSON.stringify({ type: "snapshot", snapshot })}\n\n`);
        res.end();
        return;
      }
      if (reconnectEventCount === 2) {
        // The next attempt is rate-limited; the reader must honor the header
        // and make another authenticated attempt instead of stopping.
        return send(429, { error: "rate limited" }, { "Retry-After": "1" });
      }
      const reconnected = {
        ...snapshot,
        metrics: { ...snapshot.metrics, viewers: "33" },
      };
      res.writeHead(200, {
        "Content-Type": "text/event-stream",
        "Cache-Control": "no-cache",
        Connection: "keep-alive",
      });
      // CRLF is intentional: a parser which only recognizes LF LF cannot
      // produce the viewer update asserted below.
      res.write(`data: ${JSON.stringify({ type: "snapshot", snapshot: reconnected })}\r\n\r\n`);
      streams.add(res);
      req.on("close", () => streams.delete(res));
      return;
    }
    eventRequests.push(token);
    if (token === "old-token" && holdOld) await waitForOldGate();
    if (token !== "good-token" || rejectGood) {
      return send(401, { error: "unauthorized" });
    }
    res.writeHead(200, {
      "Content-Type": "text/event-stream",
      "Cache-Control": "no-cache",
      Connection: "keep-alive",
    });
    res.write(`data: ${JSON.stringify({ type: "snapshot", snapshot })}\n\n`);
    streams.add(res);
    req.on("close", () => streams.delete(res));
    return;
  }
  if (url.pathname === "/api/status") {
    if (syncMode) {
      syncStatusTokens.push(token);
      if (!syncCurrentToken || token !== syncCurrentToken) {
        return send(401, { error: "unauthorized" });
      }
      return send(200, snapshot);
    }
    if (token === "old-token" && holdOldStatus) {
      await waitForOldGate();
      return send(401, { error: "revoked while request was pending" });
    }
    // The first old-token status represents the token before revocation. A
    // later pending request receives 401 after the user has logged in again.
    if (token === "old-token" && !holdOldStatus) return send(200, snapshot);
    if (token !== "good-token" || rejectGood) {
      return send(401, { error: "unauthorized" });
    }
    return send(200, snapshot);
  }
  if (url.pathname === "/api/catalog") return send(404, { error: "not used" });
  if (!url.pathname.startsWith("/api/")) {
    try {
      const relativePath = url.pathname === "/" ? "index.html" : decodeURIComponent(url.pathname.slice(1));
      const filePath = path.resolve(root, relativePath);
      if (filePath !== root && !filePath.startsWith(root + path.sep)) {
        return send(403, { error: "forbidden" });
      }
      const data = await fs.readFile(filePath);
      res.writeHead(200, { "Content-Type": types[path.extname(filePath)] || "application/octet-stream" });
      return res.end(data);
    } catch {
      return send(404, { error: "not found" });
    }
  }
  return send(404, { error: "not used" });
});

await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
const base = `http://127.0.0.1:${server.address().port}`;
const browser = await pw.launch({
  args: Chromium.args,
  executablePath: await Chromium.executablePath(),
  headless: Chromium.headless,
});
const errors = [];
const push = (data) => {
  for (const res of streams) res.write(`data: ${JSON.stringify(data)}\n\n`);
};
const waitForCondition = async (predicate, label, attempts = 200) => {
  for (let attempt = 0; attempt < attempts; attempt += 1) {
    if (predicate()) return;
    await new Promise((resolve) => setTimeout(resolve, 50));
  }
  throw new Error(`Timed out waiting for ${label}`);
};

try {
  const context = await browser.newContext();
  const page = await context.newPage();
  page.on("pageerror", (error) => errors.push(String(error)));
  const streamUrls = [];
  page.on("request", (request) => {
    if (request.url().includes("/api/events")) streamUrls.push(request.url());
  });
  await page.goto(base + "/index.html");
  await page.locator("#authBanner:not(.hidden)").waitFor();
  await page.waitForTimeout(250);
  assert.equal(streamUrls.length, 0, "auth-required dashboard must not open anonymous SSE");

  await page.locator("#apiTokenInput").fill("bad-token");
  await page.locator("#authForm button").click();
  await page.waitForTimeout(150);
  assert.equal(await page.evaluate(() => localStorage.getItem("tiktoklive_api_token")), null);
  assert.equal(streamUrls.length, 0);

  await page.locator("#apiTokenInput").fill("good-token");
  await page.locator("#authForm button").click();
  await page.waitForFunction(() => localStorage.getItem("tiktoklive_api_token") === "good-token");
  await waitForCondition(
    () => streamUrls.length === 1 && streams.size === 1,
    "dashboard authenticated SSE",
  );
  assert.equal(streamUrls.length, 1);
  assert.equal(await page.locator("#metricViewers").textContent(), "0");
  console.log("PASS real Chromium auth form, storage, anonymous-SSE guard, authenticated stream");

  // Load the actual overlay document used as an OBS browser source. Only its
  // HTTP/SSE transport is mocked; HTML, CSS and JavaScript are the real files.
  assert.equal(streams.size, 1);
  const overlay = await context.newPage();
  overlay.on("pageerror", (error) => errors.push(String(error)));
  await overlay.goto(base + "/overlay.html");
  // The HTML starts at zero, so waiting for that text does not prove that the
  // overlay's status request and SSE connection completed. Wait for the server
  // to register the second authenticated stream before publishing frames.
  await waitForCondition(() => streams.size === 2, "overlay authenticated SSE");
  assert.equal(await overlay.evaluate(() => localStorage.getItem("tiktoklive_api_token")), "good-token");
  const changed = { ...snapshot, metrics: { ...snapshot.metrics, viewers: "11" } };
  push({ type: "snapshot", snapshot: changed });
  await overlay.waitForFunction(() => document.getElementById("ovViewers").textContent === "11");
  const restarted = {
    ...snapshot,
    instanceId: "new-process",
    metrics: { ...snapshot.metrics, viewers: "22" },
  };
  push({ type: "snapshot", snapshot: restarted });
  await overlay.waitForFunction(() => document.getElementById("ovViewers").textContent === "22");
  push({ type: "snapshot", snapshot: changed });
  await overlay.waitForTimeout(250);
  assert.equal(
    await overlay.locator("#ovViewers").textContent(),
    "22",
    "retired instance snapshot must be ignored",
  );
  console.log("PASS real Chromium OBS overlay document, token propagation, restart retired-instance guard");
  await overlay.close();
  await waitForCondition(() => streams.size === 1, "overlay SSE close");
  assert.equal(streams.size, 1);

  rejectGood = true;
  push({ type: "state" });
  await page.waitForFunction(() => localStorage.getItem("tiktoklive_api_token") === null);
  await page.locator("#authBanner:not(.hidden)").waitFor();
  await waitForCondition(() => streams.size === 0, "SSE close after background 401");
  assert.equal(streams.size, 0, "background 401 must close the authenticated stream");
  rejectGood = false;
  console.log("PASS real Chromium background 401 clears token and closes SSE");

  // Start with an old token, then hold a later status request and the old SSE.
  // After a successful new login, release the old 401. It must not erase the
  // newly verified token or close the replacement stream.
  holdOld = true;
  holdOldStatus = false;
  const lateContext = await browser.newContext();
  await lateContext.addInitScript(() => {
    try { localStorage.setItem("tiktoklive_api_token", "old-token"); } catch { /* about:blank */ }
  });
  const latePage = await lateContext.newPage();
  latePage.on("pageerror", (error) => errors.push(String(error)));
  const oldStatus = latePage.waitForRequest((request) => (
    request.url().endsWith("/api/status") && request.headers()["x-api-token"] === "old-token"
  ));
  const oldStream = latePage.waitForRequest((request) => (
    request.url().endsWith("/api/events") && request.headers()["x-api-token"] === "old-token"
  ));
  await latePage.goto(base + "/index.html");
  await Promise.all([oldStatus, oldStream]);

  holdOldStatus = true;
  const pendingOldStatus = latePage.waitForRequest((request) => (
    request.url().endsWith("/api/status") && request.headers()["x-api-token"] === "old-token"
  ));
  await latePage.evaluate(() => {
    window.pendingOldStatus = fetch("/api/status").then((response) => response.status);
  });
  await pendingOldStatus;
  await latePage.locator("#apiTokenInput").fill("good-token");
  const goodStream = latePage.waitForRequest((request) => (
    request.url().endsWith("/api/events") && request.headers()["x-api-token"] === "good-token"
  ));
  await latePage.locator("#authForm button").click();
  await latePage.waitForFunction(() => localStorage.getItem("tiktoklive_api_token") === "good-token");
  await goodStream;
  releaseOld();
  await latePage.waitForTimeout(350);
  assert.equal(
    await latePage.evaluate(() => localStorage.getItem("tiktoklive_api_token")),
    "good-token",
    "late old 401 erased new token",
  );
  assert.equal(
    await latePage.locator("#authBanner").evaluate((element) => element.classList.contains("hidden")),
    true,
  );
  assert.equal(eventRequests.filter((token) => token === "good-token").length >= 1, true);
  console.log("PASS real Chromium late old-request 401 preserves newly verified token");

  // Use a fresh document so the reconnect scenario cannot be affected by the
  // earlier auth/restart pages. The actual production scripts remain in use.
  await lateContext.close();
  await context.close();
  await waitForCondition(() => streams.size === 0, "previous Chromium streams close");
  reconnectMode = true;
  const reconnectContext = await browser.newContext();
  await reconnectContext.addInitScript(() => {
    try { localStorage.setItem("tiktoklive_api_token", "good-token"); } catch { /* about:blank */ }
  });
  const reconnectPage = await reconnectContext.newPage();
  reconnectPage.on("pageerror", (error) => errors.push(String(error)));
  await reconnectPage.goto(base + "/index.html");
  await waitForCondition(
    () => reconnectEventCount >= 3,
    "authenticated reconnect after EOF and 429",
    400,
  );
  await reconnectPage.waitForFunction(
    () => document.getElementById("metricViewers").textContent === "33",
  );
  assert.deepEqual(
    reconnectTokens.slice(0, 3),
    ["good-token", "good-token", "good-token"],
    "every reconnect must retain the authenticated token",
  );
  console.log("PASS real Chromium EOF/429 reconnect, authenticated retry, CRLF frame");
  await reconnectContext.close();
  await waitForCondition(() => streams.size === 0, "reconnect SSE close");
  reconnectMode = false;

  // Real storage events require same-origin documents in one browser context.
  // Use two dashboards and one overlay so both closure-based dashboard auth and
  // the overlay's init generation are exercised across tab boundaries.
  syncMode = true;
  syncCurrentToken = "";
  const syncContext = await browser.newContext();
  const syncDashboard = await syncContext.newPage();
  const syncOverlay = await syncContext.newPage();
  syncDashboard.on("pageerror", (error) => errors.push(String(error)));
  syncOverlay.on("pageerror", (error) => errors.push(String(error)));
  await syncDashboard.goto(base + "/index.html");
  await syncOverlay.goto(base + "/overlay.html");
  await syncDashboard.locator("#authBanner:not(.hidden)").waitFor();
  await syncDashboard.waitForTimeout(200);
  assert.equal(syncEventTokens.length, 0, "logged-out tabs must not open anonymous SSE");
  assert.equal(streams.size, 0);

  const syncLogin = async (token) => {
    // The form is hidden after login; dispatch its real handler so this race
    // scenario can re-authenticate without changing production visibility UI.
    await syncDashboard.evaluate((submittedToken) => {
      document.getElementById("apiTokenInput").value = submittedToken;
      document.getElementById("authForm").dispatchEvent(
        new Event("submit", { bubbles: true, cancelable: true }),
      );
    }, token);
    await syncDashboard.waitForFunction(
      (expected) => localStorage.getItem("tiktoklive_api_token") === expected,
      token,
    );
  };

  await syncLogin("good-token");
  await waitForCondition(
    () => syncEventTokens.filter((token) => token === "good-token").length === 2 && streams.size === 2,
    "immediate overlay login from a real storage event",
    40,
  );

  const syncOtherDashboard = await syncContext.newPage();
  syncOtherDashboard.on("pageerror", (error) => errors.push(String(error)));
  await syncOtherDashboard.goto(base + "/index.html");
  await waitForCondition(
    () => syncEventTokens.length === 3 && streams.size === 3,
    "second dashboard authenticated stream",
  );

  await syncLogin("next-token");
  await waitForCondition(
    () => (
      syncEventTokens.filter((token) => token === "next-token").length === 3 &&
      syncStatusTokens.filter((token) => token === "next-token").length >= 3 &&
      streams.size === 3
    ),
    "all tabs replace their credential and stream",
    40,
  );
  assert.deepEqual(syncEventTokens, [
    "good-token", "good-token", "good-token",
    "next-token", "next-token", "next-token",
  ]);

  // Revoke on the server, then let the source dashboard's real fetch wrapper
  // perform logout. The other two documents must receive the removal event.
  const eventCountBeforeLogout = syncEventTokens.length;
  syncCurrentToken = "";
  const logoutStatus = await syncDashboard.evaluate(() => (
    fetch("/api/status").then((response) => response.status)
  ));
  assert.equal(logoutStatus, 401);
  await waitForCondition(() => streams.size === 0, "cross-tab storage logout closes every stream");
  await syncDashboard.waitForTimeout(250);
  assert.equal(syncEventTokens.length, eventCountBeforeLogout, "logout caused another stream attempt");
  assert.equal(syncEventTokens.includes(""), false, "logout caused anonymous SSE");
  assert.equal(await syncDashboard.evaluate(() => localStorage.getItem("tiktoklive_api_token")), null);
  await syncDashboard.locator("#authBanner:not(.hidden)").waitFor();
  await syncOtherDashboard.locator("#authBanner:not(.hidden)").waitFor();

  const eventCountBeforeRelogin = syncEventTokens.length;
  await syncLogin("good-token");
  await waitForCondition(
    () => syncEventTokens.length === eventCountBeforeRelogin + 3 && streams.size === 3,
    "all tabs re-authenticate after cross-tab logout",
    40,
  );
  assert.deepEqual(syncEventTokens.slice(eventCountBeforeRelogin), [
    "good-token", "good-token", "good-token",
  ]);
  console.log("PASS real Chromium cross-tab storage login, replacement, logout and re-login");
  await syncContext.close();
  await waitForCondition(() => streams.size === 0, "cross-tab Chromium streams close");
  syncMode = false;
  syncCurrentToken = "";

  const networkContext = await browser.newContext();
  await networkContext.addInitScript(() => {
    try { localStorage.setItem("tiktoklive_api_token", "good-token"); } catch { /* about:blank */ }
  });
  const networkPage = await networkContext.newPage();
  networkPage.on("pageerror", (error) => errors.push(String(error)));
  const eventCountBeforeNetwork = eventRequests.length;
  await networkPage.goto(base + "/index.html");
  await waitForCondition(
    () => eventRequests.length === eventCountBeforeNetwork + 1 && streams.size === 1,
    "network test initial authenticated stream",
  );

  await networkContext.setOffline(true);
  await waitForCondition(() => streams.size === 0, "offline abort closes the active stream");
  const eventCountWhileOffline = eventRequests.length;
  await networkPage.waitForTimeout(300);
  assert.equal(eventRequests.length, eventCountWhileOffline, "offline pause generated a reconnect");

  await networkContext.setOffline(false);
  await waitForCondition(
    () => eventRequests.length === eventCountWhileOffline + 1 && streams.size === 1,
    "immediate authenticated reconnect after online",
    40,
  );
  assert.equal(eventRequests.at(-1), "good-token");
  await networkPage.waitForTimeout(100);
  assert.equal(eventRequests.length, eventCountWhileOffline + 1, "online duplicated the reconnect");
  console.log("PASS real Chromium offline pause and online authenticated reconnect");
  await networkContext.close();
  await waitForCondition(() => streams.size === 0, "network test stream close");

  console.log("Chromium version", browser.version());
  assert.deepEqual(errors, []);
} finally {
  releaseOld();
  rejectGood = false;
  reconnectMode = false;
  syncMode = false;
  syncCurrentToken = "";
  for (const res of streams) res.end();
  await browser.close();
  await new Promise((resolve) => server.close(resolve));
}
