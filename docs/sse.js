(() => {
  // EventSource cannot send X-API-Token.  This small fetch reader keeps the same
  // SSE wire format while allowing the dashboard's authenticated fetch wrapper
  // to attach the current token on every initial request and reconnect.
  window.createLiveEventStream = (url, onPayload, onError) => {
    let closed = false;
    let controller = null;
    let retryTimer = null;

    const connect = async () => {
      if (closed) return;
      controller = new AbortController();
      try {
        const response = await fetch(url, {
          cache: "no-store",
          headers: { Accept: "text/event-stream" },
          signal: controller.signal,
        });
        if (!response.ok) throw new Error(`Event stream HTTP ${response.status}`);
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
          let boundary = buffer.indexOf("\n\n");
          while (boundary >= 0) {
            const block = buffer.slice(0, boundary);
            buffer = buffer.slice(boundary + 2);
            const data = block
              .split("\n")
              .filter((line) => line.startsWith("data:"))
              .map((line) => line.slice(5).trimStart())
              .join("\n");
            if (data) onPayload(JSON.parse(data));
            boundary = buffer.indexOf("\n\n");
          }
        }
      } catch (error) {
        if (closed) return;
        if (typeof onError === "function") {
          try { onError(error); } catch { /* UI callbacks must not stop reconnect. */ }
        }
        retryTimer = setTimeout(connect, 3000);
      }
    };

    connect();
    return {
      close() {
        closed = true;
        clearTimeout(retryTimer);
        if (controller) controller.abort();
      },
    };
  };
})();
