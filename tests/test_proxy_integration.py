import http.client
import json
import os
import socket
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock, patch

# Keep module-level plugin state away from the user's real database.
_TEST_ROOT = tempfile.TemporaryDirectory(prefix="tiktok-proxy-integration-tests-")
os.environ["TIKTOK_LIVE_DB_PATH"] = os.path.join(_TEST_ROOT.name, "global.db")

import main as plugin_main
import web_server


class ForwardingProxy:
    """Small HTTP proxy which appends the actual socket peer to XFF."""

    def __init__(self, target_port, source_ip):
        self.target_port = target_port
        self.source_ip = source_ip
        self.forwarded_headers = []
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(handler):
                proxy.forward(handler)

            def log_message(self, format, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def forward(self, handler):
        length = int(handler.headers.get("Content-Length", "0") or 0)
        body = handler.rfile.read(length)
        incoming = (handler.headers.get("X-Forwarded-For") or "").strip()
        peer = handler.client_address[0]
        forwarded = f"{incoming}, {peer}" if incoming else peer
        self.forwarded_headers.append(forwarded)
        headers = {
            "Content-Type": handler.headers.get("Content-Type", "application/json"),
            "X-Forwarded-For": forwarded,
        }
        for name in ("X-API-Token", "Authorization"):
            value = handler.headers.get(name)
            if value:
                headers[name] = value

        connection = http.client.HTTPConnection(
            "127.0.0.1",
            self.target_port,
            timeout=5,
            source_address=(self.source_ip, 0),
        )
        try:
            connection.request("POST", handler.path, body=body, headers=headers)
            response = connection.getresponse()
            payload = response.read()
            handler.send_response(response.status)
            for name in ("Content-Type", "Retry-After"):
                value = response.getheader(name)
                if value:
                    handler.send_header(name, value)
            handler.send_header("Content-Length", str(len(payload)))
            handler.end_headers()
            handler.wfile.write(payload)
        except (OSError, http.client.HTTPException) as exc:
            handler.send_error(502, str(exc))
        finally:
            connection.close()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


class TestProxyIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Distinct source addresses let the dashboard distinguish the real
        # client from both proxies. Skip rather than fail on hosts without
        # loopback aliases (some macOS/Windows configurations).
        for ip in ("127.0.0.2", "127.0.0.3", "127.0.0.4", "127.0.0.5"):
            try:
                with socket.socket() as sock:
                    sock.bind((ip, 0))
            except OSError as exc:
                raise unittest.SkipTest(f"Loopback source aliases are unavailable: {exc}")

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory(prefix="tiktok-proxy-integration-")
        self.addCleanup(self.tmpdir.cleanup)
        self.tp_patch = patch.object(plugin_main, "TPClient", MagicMock())
        self.tp_patch.start()
        self.addCleanup(self.tp_patch.stop)
        self.client = plugin_main.TikTok_Client(
            db_path=os.path.join(self.tmpdir.name, "stream.db")
        )
        self.addCleanup(self.client.stop_TikTok_Thread)

    def start_dashboard(self):
        with patch.object(web_server, "AUTH_MAX_FAILURES", 2), patch.object(
            web_server, "AUTH_WINDOW_SECONDS", 60
        ), patch.dict(os.environ, {"TIKTOK_DASHBOARD_TRUSTED_PROXIES": ""}):
            server, store = web_server.start_web_server(
                "127.0.0.1",
                0,
                self.client,
                auth_token="secret",
                trusted_proxies=["127.0.0.2", "127.0.0.3"],
            )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.stop_dashboard, server, store, thread)
        return server.server_address[1]

    @staticmethod
    def stop_dashboard(server, store, thread):
        if store.on_state_update in plugin_main.STATE_OBSERVERS:
            plugin_main.STATE_OBSERVERS.remove(store.on_state_update)
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    def start_proxy(self, target_port, source_ip):
        proxy = ForwardingProxy(target_port, source_ip)
        self.addCleanup(proxy.close)
        return proxy

    def authenticate(self, port, source_ip, token, spoofed_for):
        connection = http.client.HTTPConnection(
            "127.0.0.1",
            port,
            timeout=5,
            source_address=(source_ip, 0),
        )
        try:
            connection.request(
                "POST",
                "/api/auth",
                body=json.dumps({"token": token}).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "X-Forwarded-For": spoofed_for,
                },
            )
            response = connection.getresponse()
            return response.status, json.loads(response.read() or b"{}")
        finally:
            connection.close()

    def test_two_proxy_chain_uses_real_client_and_ignores_spoofed_leftmost(self):
        dashboard_port = self.start_dashboard()
        proxy2 = self.start_proxy(dashboard_port, "127.0.0.3")
        proxy1 = self.start_proxy(proxy2.port, "127.0.0.2")

        status, _ = self.authenticate(
            proxy1.port, "127.0.0.4", "wrong-a", "203.0.113.200"
        )
        self.assertEqual(status, 401)
        self.assertEqual(
            proxy1.forwarded_headers[-1],
            "203.0.113.200, 127.0.0.4",
        )
        self.assertEqual(
            proxy2.forwarded_headers[-1],
            "203.0.113.200, 127.0.0.4, 127.0.0.2",
        )

        # A different spoofed leftmost value must not create a fresh budget.
        status, _ = self.authenticate(
            proxy1.port, "127.0.0.4", "wrong-b", "203.0.113.201"
        )
        self.assertEqual(status, 429)

        # Another real client behind the same proxies has an independent budget.
        status, response = self.authenticate(
            proxy1.port, "127.0.0.5", "secret", "203.0.113.202"
        )
        self.assertEqual(status, 200)
        self.assertTrue(response["ok"])

        # The first client remains locked even when it supplies the valid token.
        status, _ = self.authenticate(
            proxy1.port, "127.0.0.4", "secret", "203.0.113.203"
        )
        self.assertEqual(status, 429)


if __name__ == "__main__":
    unittest.main()
