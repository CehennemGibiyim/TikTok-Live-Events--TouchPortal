(() => {
  const HTTP_DATE_PATTERNS = [
    // IMF-fixdate: Thu, 01 Jan 2026 00:00:42 GMT
    /^(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun), \d{2} (?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) \d{4} \d{2}:\d{2}:\d{2} GMT$/,
    // Obsolete RFC850 date, still required for HTTP-date recipients.
    /^(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday), \d{2}-(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)-\d{2} \d{2}:\d{2}:\d{2} GMT$/,
    // Obsolete asctime date: Thu Jan  1 00:00:42 2026
    /^(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun) (?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) (?:\d{2}| \d) \d{2}:\d{2}:\d{2} \d{4}$/,
  ];

  const parseRetryAfter = (value, now) => {
    if (typeof value !== "string") return null;
    const normalized = value.trim();
    if (!normalized) return null;
    if (/^\d+$/.test(normalized)) {
      const delay = Number(normalized) * 1000;
      return Number.isFinite(delay) ? delay : null;
    }
    // Date.parse alone accepts non-HTTP forms such as ISO timestamps and
    // even strings like "1.5". Check the wire format before using it.
    if (!HTTP_DATE_PATTERNS.some((pattern) => pattern.test(normalized))) return null;
    const date = Date.parse(normalized);
    return Number.isFinite(date) ? Math.max(0, date - now) : null;
  };

  // EventSource cannot send X-API-Token.  This small fetch reader keeps the same
  // SSE wire format while allowing the dashboard's authenticated fetch wrapper
  // to attach the current token on every initial request and reconnect.
  window.createLiveEventStream = (url, onPayload, onError) => {
    let closed = false;
    let controller = null;
    let retryTimer = null;
    let retryAttempt = 0;
    const hasNetworkEvents = typeof window.addEventListener === "function" &&
      typeof window.removeEventListener === "function";
    let paused = hasNetworkEvents && window.navigator?.onLine === false;

    const scheduleReconnect = (error) => {
      if (closed || paused) return;
      const retryAfterMs = error?.status === 429
        ? parseRetryAfter(error.retryAfter, Date.now())
        : null;
      let delay;
      if (retryAfterMs !== null) {
        // A server-provided delay is a minimum, not something to cap or replace
        // with our local backoff. Jitter avoids simultaneous overlay reconnects.
        delay = Math.max(1000, retryAfterMs) + Math.floor(Math.random() * 1000);
      } else {
        const backoff = Math.min(30000, 3000 * (2 ** retryAttempt));
        retryAttempt += 1;
        delay = Math.min(30000, backoff + Math.floor(Math.random() * 1000));
      }
      retryTimer = setTimeout(connect, delay);
    };

    const connect = async () => {
      if (closed) return;
      // A timer that expires while offline is consumed without fetching. The
      // online handler will reconnect after its original delay has elapsed.
      retryTimer = null;
      if (paused) return;
      const attemptController = new AbortController();
      controller = attemptController;
      try {
        const response = await fetch(url, {
          cache: "no-store",
          headers: { Accept: "text/event-stream" },
          signal: attemptController.signal,
        });
        if (!response.ok) {
          const error = new Error(`Event stream HTTP ${response.status}`);
          error.status = response.status;
          error.retryAfter = response.headers?.get?.("Retry-After") ?? null;
          throw error;
        }
        if (!response.body || typeof response.body.getReader !== "function") {
          throw new Error("Streaming response is not supported");
        }
        const reader = response.body.getReader();
        const decoder = new TextDecoder();
        let buffer = "";
        while (!closed && !paused) {
          const { done, value } = await reader.read();
          if (done) throw new Error("Event stream closed");
          buffer += decoder.decode(value, { stream: true });
          let boundary = /\r?\n\r?\n/.exec(buffer);
          while (boundary) {
            const block = buffer.slice(0, boundary.index);
            buffer = buffer.slice(boundary.index + boundary[0].length);
            const data = block
              .split(/\r?\n/)
              .filter((line) => line.startsWith("data:"))
              .map((line) => line.slice(5).trimStart())
              .join("\n");
            if (data) onPayload(JSON.parse(data));
            // A complete frame or keepalive proves that the connection made
            // progress, so a later disconnect starts again at the initial delay.
            retryAttempt = 0;
            boundary = /\r?\n\r?\n/.exec(buffer);
          }
        }
        if (controller === attemptController) controller = null;
      } catch (error) {
        const isCurrentAttempt = controller === attemptController;
        attemptController.abort();
        if (closed || !isCurrentAttempt) return;
        controller = null;
        if (paused) return;
        if (typeof onError === "function") {
          try { onError(error); } catch { /* UI callbacks must not stop reconnect. */ }
        }
        // onError may revoke a token and close this stream. Do not leave even a
        // dormant timer behind in that case.
        if (closed) return;
        scheduleReconnect(error);
      }
    };

    const handleOffline = () => {
      if (closed) return;
      paused = true;
      if (controller) {
        controller.abort();
        controller = null;
      }
      // Keep a pending retry timer. If it expires offline, connect() consumes
      // it without fetching; an earlier online event must not shorten it.
    };

    const handleOnline = () => {
      if (closed) return;
      paused = false;
      if (retryTimer === null && !controller) connect();
    };

    if (hasNetworkEvents) {
      window.addEventListener("offline", handleOffline);
      window.addEventListener("online", handleOnline);
    }

    connect();
    return {
      close() {
        closed = true;
        if (hasNetworkEvents) {
          window.removeEventListener("offline", handleOffline);
          window.removeEventListener("online", handleOnline);
        }
        if (retryTimer !== null) {
          clearTimeout(retryTimer);
          retryTimer = null;
        }
        if (controller) {
          controller.abort();
          controller = null;
        }
      },
    };
  };
})();
