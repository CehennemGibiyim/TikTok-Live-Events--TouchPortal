from concurrent.futures import ThreadPoolExecutor
import http.client
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from unittest.mock import MagicMock, patch

# Importing main creates its module-level client. Keep that client away from the
# user's real database regardless of test discovery order.
_TEST_ROOT = tempfile.TemporaryDirectory(prefix="tiktok-auth-tests-")
os.environ["TIKTOK_LIVE_DB_PATH"] = os.path.join(_TEST_ROOT.name, "global.db")

import main as plugin_main
import web_server


class TestAuthSecurity(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory(prefix="tiktok-auth-server-")
        self.addCleanup(self.tmpdir.cleanup)
        self.tp_patch = patch.object(plugin_main, "TPClient", MagicMock())
        self.tp_patch.start()
        self.addCleanup(self.tp_patch.stop)
        self.client = plugin_main.TikTok_Client(
            db_path=os.path.join(self.tmpdir.name, "stream.db")
        )
        self.addCleanup(self.client.stop_TikTok_Thread)

    def start_secure_server(self, max_failures=3, window_seconds=60, trusted_proxies=None):
        options = {}
        if trusted_proxies is not None:
            options["trusted_proxies"] = trusted_proxies
        with patch.object(web_server, "AUTH_MAX_FAILURES", max_failures), patch.object(
            web_server, "AUTH_WINDOW_SECONDS", window_seconds
        ), patch.dict(os.environ, {"TIKTOK_DASHBOARD_TRUSTED_PROXIES": ""}):
            server, store = web_server.start_web_server(
                "127.0.0.1", 0, self.client, auth_token="secret", **options
            )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.stop_server, server, store, thread)
        return server.server_address[1]

    @staticmethod
    def stop_server(server, store, thread):
        if store.on_state_update in plugin_main.STATE_OBSERVERS:
            plugin_main.STATE_OBSERVERS.remove(store.on_state_update)
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    def request(self, port, method, path, token=None, payload=None, forwarded_for=None):
        headers = {}
        data = None
        if token is not None:
            headers["X-API-Token"] = token
        if forwarded_for is not None:
            headers["X-Forwarded-For"] = forwarded_for
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}{path}",
            data=data,
            headers=headers,
            method=method,
        )
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read()), response.headers
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read() or b"{}"), error.headers

    def test_token_comparison_uses_constant_time_primitive(self):
        with patch.object(
            web_server.hmac,
            "compare_digest",
            wraps=web_server.hmac.compare_digest,
        ) as compare:
            self.assertTrue(web_server._tokens_equal("secret", "secret"))
            self.assertFalse(web_server._tokens_equal("secret", "wrong"))
            self.assertTrue(web_server._tokens_equal("sécret", "sécret"))
        self.assertEqual(compare.call_count, 3)

    def test_rate_limiter_expires_resets_and_isolates_clients(self):
        now = [0.0]
        limiter = web_server.AuthRateLimiter(
            max_failures=2,
            window_seconds=10,
            clock=lambda: now[0],
        )

        self.assertEqual(limiter.record_failure("first"), 0.0)
        self.assertGreater(limiter.record_failure("first"), 0.0)
        self.assertGreater(limiter.retry_after("first"), 0.0)
        self.assertEqual(limiter.retry_after("second"), 0.0)

        limiter.reset("first")
        self.assertEqual(limiter.retry_after("first"), 0.0)
        limiter.record_failure("first")
        limiter.record_failure("first")
        now[0] = 11.0
        self.assertEqual(limiter.retry_after("first"), 0.0)
        self.assertEqual(limiter.record_failure("first"), 0.0)

    def test_rate_limiter_prunes_stale_clients_on_subsequent_activity(self):
        now = [0.0]
        limiter = web_server.AuthRateLimiter(
            max_failures=2,
            window_seconds=10,
            clock=lambda: now[0],
        )
        limiter.record_failure("stale-client")
        limiter.record_failure("also-stale")
        self.assertEqual(len(limiter._failures), 2)

        now[0] = 11.0
        limiter.record_failure("fresh-client")
        self.assertNotIn("stale-client", limiter._failures)
        self.assertNotIn("also-stale", limiter._failures)
        self.assertIn("fresh-client", limiter._failures)

    def test_forwarded_client_resolution_is_opt_in_and_spoof_resistant(self):
        trusted = web_server.parse_trusted_proxies(["127.0.0.1", "10.0.0.0/8"])

        # A direct untrusted client cannot choose its limiter key with a header.
        self.assertEqual(
            web_server._resolve_client_ip("203.0.113.10", "198.51.100.8", trusted),
            "203.0.113.10",
        )
        self.assertEqual(
            web_server._resolve_client_ip("127.0.0.1", "198.51.100.8", trusted),
            "198.51.100.8",
        )
        # Walk from the trusted proxy towards the client. The closest
        # untrusted hop wins; spoofed values farther left are ignored.
        self.assertEqual(
            web_server._resolve_client_ip(
                "127.0.0.1",
                "192.0.2.200, 198.51.100.8, 10.0.0.2",
                trusted,
            ),
            "198.51.100.8",
        )
        # Malformed or entirely trusted chains fail closed to the peer key.
        self.assertEqual(
            web_server._resolve_client_ip("127.0.0.1", "not-an-ip", trusted),
            "127.0.0.1",
        )
        self.assertEqual(
            web_server._resolve_client_ip("127.0.0.1", "10.0.0.2", trusted),
            "127.0.0.1",
        )
        with self.assertRaises(ValueError):
            web_server.parse_trusted_proxies(["not-a-network"])

    def test_ipv4_mapped_proxy_networks_match_normalized_addresses(self):
        single = web_server.parse_trusted_proxies(["::ffff:127.0.0.1/128"])
        self.assertEqual(
            web_server._resolve_client_ip(
                "::ffff:127.0.0.1",
                "198.51.100.8",
                single,
            ),
            "198.51.100.8",
        )
        self.assertEqual((single[0].version, single[0].prefixlen), (4, 32))

        subnet = web_server.parse_trusted_proxies(["::ffff:10.0.0.0/104"])
        self.assertEqual((subnet[0].version, subnet[0].prefixlen), (4, 8))
        self.assertEqual(
            web_server._resolve_client_ip(
                "::ffff:10.1.2.3",
                "198.51.100.9",
                subnet,
            ),
            "198.51.100.9",
        )

        native = web_server.parse_trusted_proxies(["2001:db8::/32"])
        self.assertEqual((native[0].version, native[0].prefixlen), (6, 32))

    def test_forwarded_clients_have_independent_http_budgets_only_when_trusted(self):
        untrusted_port = self.start_secure_server(max_failures=2, window_seconds=60)
        status, _, _ = self.request(
            untrusted_port,
            "POST",
            "/api/auth",
            payload={"token": "wrong-a"},
            forwarded_for="198.51.100.1",
        )
        self.assertEqual(status, 401)
        status, _, _ = self.request(
            untrusted_port,
            "POST",
            "/api/auth",
            payload={"token": "wrong-b"},
            forwarded_for="198.51.100.2",
        )
        self.assertEqual(status, 429)

        trusted_port = self.start_secure_server(
            max_failures=2,
            window_seconds=60,
            trusted_proxies=["127.0.0.1"],
        )
        for token in ("wrong-a1", "wrong-a2"):
            status, _, _ = self.request(
                trusted_port,
                "POST",
                "/api/auth",
                payload={"token": token},
                forwarded_for="198.51.100.1",
            )
        self.assertEqual(status, 429)
        status, response, _ = self.request(
            trusted_port,
            "POST",
            "/api/auth",
            payload={"token": "secret"},
            forwarded_for="198.51.100.2",
        )
        self.assertEqual(status, 200)
        self.assertTrue(response["ok"])

    def test_wrong_tokens_are_limited_across_auth_and_protected_routes(self):
        port = self.start_secure_server(max_failures=3, window_seconds=60)

        status, _, _ = self.request(
            port, "POST", "/api/auth", payload={"token": "wrong-1"}
        )
        self.assertEqual(status, 401)
        status, _, _ = self.request(port, "GET", "/api/status", token="wrong-2")
        self.assertEqual(status, 401)
        status, response, headers = self.request(
            port, "POST", "/api/auth", payload={"token": "wrong-3"}
        )
        self.assertEqual(status, 429)
        self.assertFalse(response["ok"])
        self.assertTrue(1 <= int(headers["Retry-After"]) <= 60)

        # Reaching the limit blocks every protected route, even with the correct
        # token, until the window expires.
        status, _, _ = self.request(port, "GET", "/api/status", token="secret")
        self.assertEqual(status, 429)
        status, _, _ = self.request(
            port, "POST", "/api/auth", payload={"token": "secret"}
        )
        self.assertEqual(status, 429)

    def test_missing_tokens_do_not_consume_failure_budget(self):
        port = self.start_secure_server(max_failures=2, window_seconds=60)

        for _ in range(3):
            status, _, _ = self.request(port, "GET", "/api/status")
            self.assertEqual(status, 401)

        status, _, _ = self.request(
            port, "POST", "/api/auth", payload={"token": "wrong"}
        )
        self.assertEqual(status, 401)
        status, _, _ = self.request(port, "GET", "/api/status")
        self.assertEqual(status, 401)
        status, _, _ = self.request(
            port, "POST", "/api/auth", payload={"token": "wrong-again"}
        )
        self.assertEqual(status, 429)

    def test_blank_tokens_are_free_but_explicit_invalid_values_count(self):
        port = self.start_secure_server(max_failures=2, window_seconds=60)

        for payload in ({}, {"token": ""}, {"token": "   "}, {"token": None}):
            with self.subTest(payload=payload):
                status, _, _ = self.request(port, "POST", "/api/auth", payload=payload)
                self.assertEqual(status, 401)

        # Zero is an explicitly supplied, invalid credential rather than a
        # missing token; Python truthiness must not give it a free pass.
        status, _, _ = self.request(port, "POST", "/api/auth", payload={"token": 0})
        self.assertEqual(status, 401)
        status, _, headers = self.request(
            port, "POST", "/api/auth", payload={"token": "wrong-after-zero"}
        )
        self.assertEqual(status, 429)
        self.assertTrue(int(headers["Retry-After"]) >= 1)

    def test_successful_auth_resets_failure_budget(self):
        port = self.start_secure_server(max_failures=2, window_seconds=60)

        status, _, _ = self.request(
            port, "POST", "/api/auth", payload={"token": "wrong"}
        )
        self.assertEqual(status, 401)
        status, response, _ = self.request(
            port, "POST", "/api/auth", payload={"token": "secret"}
        )
        self.assertEqual(status, 200)
        self.assertTrue(response["ok"])

        status, _, _ = self.request(
            port, "POST", "/api/auth", payload={"token": "wrong-after-reset"}
        )
        self.assertEqual(status, 401)
        status, _, _ = self.request(
            port, "POST", "/api/auth", payload={"token": "secret"}
        )
        self.assertEqual(status, 200)
        status, _, _ = self.request(
            port, "POST", "/api/auth", payload={"token": "wrong-final-1"}
        )
        self.assertEqual(status, 401)
        status, _, _ = self.request(
            port, "POST", "/api/auth", payload={"token": "wrong-final-2"}
        )
        self.assertEqual(status, 429)


    def test_duplicate_forwarded_headers_cannot_create_fresh_budgets(self):
        port = self.start_secure_server(
            max_failures=2,
            window_seconds=60,
            trusted_proxies=["127.0.0.1"],
        )

        def authenticate(token, forwarded_values):
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                body = json.dumps({"token": token}).encode("utf-8")
                connection.putrequest("POST", "/api/auth")
                connection.putheader("Content-Type", "application/json")
                connection.putheader("Content-Length", str(len(body)))
                for value in forwarded_values:
                    connection.putheader("X-Forwarded-For", value)
                connection.endheaders(body)
                response = connection.getresponse()
                return response.status, json.loads(response.read() or b"{}")
            finally:
                connection.close()

        # Multiple field lines have the same list semantics as one comma-
        # separated field. The rightmost untrusted hop is the real client;
        # changing a spoofed leftmost line must not create a new budget.
        status, _ = authenticate(
            "wrong-a", ["203.0.113.200", "198.51.100.8"]
        )
        self.assertEqual(status, 401)
        status, _ = authenticate(
            "wrong-b", ["203.0.113.201", "198.51.100.8"]
        )
        self.assertEqual(status, 429)

    def test_malformed_unicode_token_is_a_counted_401(self):
        port = self.start_secure_server(max_failures=2, window_seconds=60)
        status, response, _ = self.request(
            port,
            "POST",
            "/api/auth",
            payload={"token": "\ud800"},
        )
        self.assertEqual(status, 401)
        self.assertFalse(response["ok"])
        self.assertFalse(web_server._tokens_equal("\ud800", "secret"))

        status, _, _ = self.request(
            port,
            "POST",
            "/api/auth",
            payload={"token": "wrong-after-surrogate"},
        )
        self.assertEqual(status, 429)

    def test_rate_limiter_enforces_budget_under_concurrency(self):
        limiter = web_server.AuthRateLimiter(
            max_failures=8,
            window_seconds=60,
            clock=lambda: 100.0,
        )
        workers = 24
        barrier = threading.Barrier(workers)

        def record_failure():
            barrier.wait(timeout=5)
            return limiter.record_failure("shared-client")

        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(lambda _: record_failure(), range(workers)))

        self.assertEqual(len(limiter._failures["shared-client"]), 8)
        self.assertEqual(sum(result == 0 for result in results), 7)
        self.assertGreater(limiter.retry_after("shared-client"), 0)


if __name__ == "__main__":
    unittest.main()
