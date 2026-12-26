import http.client
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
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


class NginxProxy:
    """Real nginx reverse proxy with observable outgoing XFF chains."""

    def __init__(self, binary, target_port, source_ip, parent_dir, host="127.0.0.1"):
        self.root = Path(tempfile.mkdtemp(prefix="nginx-proxy-", dir=parent_dir))
        self.access_log = self.root / "access.log"
        self.error_log = self.root / "error.log"
        self.output = ""
        self._closed = False
        self.host = host
        self.address_family = socket.AF_INET6 if ":" in host else socket.AF_INET
        route_host = f"[{host}]" if self.address_family == socket.AF_INET6 else host
        with socket.socket(self.address_family, socket.SOCK_STREAM) as sock:
            sock.bind((host, 0))
            self.port = sock.getsockname()[1]

        config = self.root / "nginx.conf"
        config.write_text(
            f"""worker_processes 1;
pid "{self.root}/nginx.pid";
error_log "{self.error_log}" info;

events {{
    worker_connections 64;
}}

http {{
    log_format proxy_chain 'remote=$remote_addr incoming="$http_x_forwarded_for" outgoing="$proxy_add_x_forwarded_for"';
    access_log "{self.access_log}" proxy_chain;
    client_body_temp_path "{self.root}/client_body_temp";
    proxy_temp_path "{self.root}/proxy_temp";
    fastcgi_temp_path "{self.root}/fastcgi_temp";
    uwsgi_temp_path "{self.root}/uwsgi_temp";
    scgi_temp_path "{self.root}/scgi_temp";

    server {{
        listen {route_host}:{self.port};
        location / {{
            proxy_pass http://{route_host}:{target_port};
            proxy_http_version 1.1;
            proxy_set_header Host $host;
            proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
            proxy_bind {source_ip};
            proxy_connect_timeout 2s;
            proxy_read_timeout 5s;
        }}
    }}
}}
""",
            encoding="utf-8",
        )
        self.process = subprocess.Popen(
            [
                binary,
                "-p",
                f"{self.root}{os.sep}",
                "-c",
                str(config),
                "-g",
                "daemon off;",
            ],
            cwd=self.root,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            self._wait_until_listening()
        except Exception:
            self.close()
            raise

    def _diagnostics(self):
        sections = []
        for path in (self.error_log, self.access_log):
            if path.exists():
                content = path.read_text(encoding="utf-8", errors="replace")
                sections.append(f"{path.name}:\n{content[-4000:]}")
        if self.output:
            sections.append(f"process output:\n{self.output[-4000:]}")
        return "\n".join(sections)

    def _wait_until_listening(self):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise RuntimeError(
                    "nginx exited during startup\n" + self._diagnostics()
                )
            try:
                with socket.create_connection(
                    (self.host, self.port), timeout=0.1
                ):
                    return
            except OSError:
                time.sleep(0.05)
        raise RuntimeError("nginx did not listen within 5 seconds\n" + self._diagnostics())

    def _read_forwarded_headers(self):
        if not self.access_log.exists():
            return []
        entries = []
        for line in self.access_log.read_text(
            encoding="utf-8", errors="replace"
        ).splitlines():
            match = re.match(
                r'^remote=\S+ incoming="[^"]*" outgoing="([^"]*)"$', line
            )
            if match and match.group(1) != "-":
                entries.append(match.group(1))
        return entries

    @property
    def forwarded_headers(self):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            entries = self._read_forwarded_headers()
            if entries:
                return entries
            if self.process.poll() is not None:
                break
            time.sleep(0.02)
        raise AssertionError(
            "nginx did not log an outgoing XFF chain\n" + self._diagnostics()
        )

    def close(self):
        if self._closed:
            return
        self._closed = True
        if self.process.poll() is None:
            self.process.terminate()
        try:
            output, _ = self.process.communicate(timeout=3)
        except subprocess.TimeoutExpired:
            self.process.kill()
            output, _ = self.process.communicate(timeout=3)
        self.output = output or self.output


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

    def start_dashboard(self, host="127.0.0.1", trusted_proxies=None):
        if trusted_proxies is None:
            trusted_proxies = ["127.0.0.2", "127.0.0.3"]
        with patch.object(web_server, "AUTH_MAX_FAILURES", 2), patch.object(
            web_server, "AUTH_WINDOW_SECONDS", 60
        ), patch.dict(os.environ, {"TIKTOK_DASHBOARD_TRUSTED_PROXIES": ""}):
            server, store = web_server.start_web_server(
                host,
                0,
                self.client,
                auth_token="secret",
                trusted_proxies=trusted_proxies,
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

    def authenticate(
        self, port, source_ip, token, spoofed_for, host="127.0.0.1"
    ):
        if spoofed_for is None:
            forwarded_values = []
        elif isinstance(spoofed_for, (list, tuple)):
            forwarded_values = spoofed_for
        else:
            forwarded_values = [spoofed_for]
        connection = http.client.HTTPConnection(
            host,
            port,
            timeout=5,
            source_address=(source_ip, 0),
        )
        try:
            body = json.dumps({"token": token}).encode("utf-8")
            host_header = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
            connection.putrequest("POST", "/api/auth", skip_host=True)
            connection.putheader("Host", host_header)
            connection.putheader("Content-Type", "application/json")
            connection.putheader("Content-Length", str(len(body)))
            for value in forwarded_values:
                connection.putheader("X-Forwarded-For", value)
            connection.endheaders(body)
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

    def test_malformed_leftmost_does_not_change_real_client_budget(self):
        dashboard_port = self.start_dashboard()
        proxy2 = self.start_proxy(dashboard_port, "127.0.0.3")
        proxy1 = self.start_proxy(proxy2.port, "127.0.0.2")

        status, _ = self.authenticate(
            proxy1.port, "127.0.0.4", "wrong-a", "203.0.113.200"
        )
        self.assertEqual(status, 401)

        # The real client and trusted proxy are to the right of this invalid
        # spoof value. Once the closest untrusted hop is found, values farther
        # left must not move the request to a different limiter budget.
        status, _ = self.authenticate(
            proxy1.port, "127.0.0.4", "wrong-b", "not-an-ip"
        )
        self.assertEqual(status, 429)
        self.assertEqual(proxy1.forwarded_headers[-1], "not-an-ip, 127.0.0.4")
        self.assertEqual(
            proxy2.forwarded_headers[-1], "not-an-ip, 127.0.0.4, 127.0.0.2"
        )

        status, _ = self.authenticate(
            proxy1.port, "127.0.0.4", "wrong-c", "203.0.113.201"
        )
        self.assertEqual(status, 429)


class TestDashboardSocketFamily(unittest.TestCase):
    def test_ipv6_literal_binds_an_ipv6_socket(self):
        if not socket.has_ipv6:
            self.skipTest("IPv6 is unavailable")
        try:
            with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as sock:
                sock.bind(("::1", 0))
        except OSError as exc:
            self.skipTest(f"IPv6 loopback is unavailable: {exc}")

        store = MagicMock()
        with patch.dict(os.environ, {
            "TIKTOK_DASHBOARD_TOKEN": "",
            "TIKTOK_DASHBOARD_TRUSTED_PROXIES": "",
        }):
            handler = web_server.create_handler(store)
        server = web_server.DashboardHTTPServer(("::1", 0), handler, store)
        self.addCleanup(server.server_close)

        self.assertEqual(server.socket.family, socket.AF_INET6)
        self.assertGreater(server.server_address[1], 0)


class TestRealNginxProxyIntegration(TestProxyIntegration):
    """Run the same chain through two real nginx reverse proxies."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        configured = os.environ.get("TIKTOK_NGINX_BINARY")
        cls.nginx_binary = shutil.which(configured or "nginx")
        if not cls.nginx_binary:
            if configured:
                raise RuntimeError(
                    f"TIKTOK_NGINX_BINARY is not executable: {configured}"
                )
            raise unittest.SkipTest(
                "Set TIKTOK_NGINX_BINARY to run the real two-proxy nginx integration"
            )

    def start_proxy(self, target_port, source_ip, host="127.0.0.1"):
        proxy = NginxProxy(
            self.nginx_binary,
            target_port,
            source_ip,
            self.tmpdir.name,
            host=host,
        )
        self.addCleanup(proxy.close)
        return proxy

    def test_duplicate_forwarded_fields_are_combined_by_real_nginx(self):
        dashboard_port = self.start_dashboard()
        proxy2 = self.start_proxy(dashboard_port, "127.0.0.3")
        proxy1 = self.start_proxy(proxy2.port, "127.0.0.2")

        status, _ = self.authenticate(
            proxy1.port,
            "127.0.0.4",
            "wrong-a",
            ["203.0.113.200", "198.51.100.8"],
        )
        self.assertEqual(status, 401)
        self.assertEqual(
            proxy1.forwarded_headers[-1],
            "203.0.113.200, 198.51.100.8, 127.0.0.4",
        )
        self.assertEqual(
            proxy2.forwarded_headers[-1],
            "203.0.113.200, 198.51.100.8, 127.0.0.4, 127.0.0.2",
        )

        status, _ = self.authenticate(
            proxy1.port,
            "127.0.0.4",
            "wrong-b",
            ["203.0.113.201", "198.51.100.8"],
        )
        self.assertEqual(status, 429)

    def test_ipv6_loopback_chain_fails_closed_when_all_hops_are_trusted(self):
        if not socket.has_ipv6:
            self.skipTest("IPv6 is unavailable")
        try:
            with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as sock:
                sock.bind(("::1", 0))
        except OSError as exc:
            self.skipTest(f"IPv6 loopback is unavailable: {exc}")

        dashboard_port = self.start_dashboard(
            host="::1",
            trusted_proxies=["::1"],
        )
        proxy2 = self.start_proxy(dashboard_port, "::1", host="::1")
        proxy1 = self.start_proxy(proxy2.port, "::1", host="::1")

        status, _ = self.authenticate(
            proxy1.port, "::1", "wrong-a", "::1", host="::1"
        )
        self.assertEqual(status, 401)
        self.assertEqual(proxy1.forwarded_headers[-1], "::1, ::1")
        self.assertEqual(proxy2.forwarded_headers[-1], "::1, ::1, ::1")

        # With every real hop on trusted ::1, the resolver must fall back to
        # the socket peer rather than trusting a spoofable leftmost value.
        # Expanded and compressed forms of ::1 therefore share one budget.
        status, _ = self.authenticate(
            proxy1.port,
            "::1",
            "wrong-b",
            "0:0:0:0:0:0:0:1",
            host="::1",
        )
        self.assertEqual(status, 429)


if __name__ == "__main__":
    unittest.main()
