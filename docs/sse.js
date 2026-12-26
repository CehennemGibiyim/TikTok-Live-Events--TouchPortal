(() => {
  // EventSource cannot send X-API-Token.  This small fetch reader keeps the same
  // SSE wire format while allowing the dashboard's authenticated fetch wrapper
  // to attach the current token on every initial request and reconnect.
  window.createLiveEventStream = (url, onPayload, onError) => {
    let closed = false;
    let controller = null;
    let retryTimer = null;
    let retryAttempt = 0;

    const scheduleReconnect = (error) => {
      if (closed) return;
      const retryAfter = Number(error?.retryAfter);
      const hasRetryAfter = error?.status === 429 &&
        error?.retryAfter !== null &&
        error?.retryAfter !== "" &&
        Number.isFinite(retryAfter) &&
        retryAfter >= 0;
      let delay;
      if (hasRetryAfter) {
        // A server-provided delay is a minimum, not something to cap or replace
        // with our local backoff. Jitter avoids simultaneous overlay reconnects.
        delay = Math.max(1000, retryAfter * 1000) + Math.floor(Math.random() * 1000);
      } else {
        const backoff = Math.min(30000, 3000 * (2 ** retryAttempt));
        retryAttempt += 1;
        delay = Math.min(30000, backoff + Math.floor(Math.random() * 1000));
      }
      retryTimer = setTimeout(connect, delay);
    };

    const connect = async () => {
      if (closed) return;
      retryTimer = null;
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
        while (!closed) {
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
        if (typeof onError === "function") {
          try { onError(error); } catch { /* UI callbacks must not stop reconnect. */ }
        }
        // onError may revoke a token and close this stream. Do not leave even a
        // dormant timer behind in that case.
        if (closed) return;
        scheduleReconnect(error);
      }
    };

    connect();
    return {
      close() {
        closed = true;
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
