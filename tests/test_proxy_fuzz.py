import ipaddress
import os
import random
import tempfile
import unittest

# Keep any incidental plugin initialization away from the user's database.
_TEST_ROOT = tempfile.TemporaryDirectory(prefix="tiktok-proxy-fuzz-tests-")
os.environ["TIKTOK_LIVE_DB_PATH"] = os.path.join(_TEST_ROOT.name, "global.db")

import web_server


_NETWORK_VALUES = ("127.0.0.0/8", "10.0.0.0/8", "2001:db8::/32")
_PEERS = (
    "127.0.0.1",
    "127.0.0.2",
    "10.0.0.1",
    "10.255.255.255",
    "11.0.0.1",
    "192.0.2.1",
    "2001:db8::1",
    "2001:db9::1",
    "::1",
    "::ffff:127.0.0.1",
    "::ffff:192.0.2.1",
    "not-an-ip",
    "",
)
_HOPS = (
    "203.0.113.200",
    "198.51.100.8",
    "127.0.0.2",
    "10.0.0.2",
    "10.255.255.255",
    "11.0.0.1",
    "2001:db8::1",
    "2001:db9::1",
    "::1",
    "::ffff:192.0.2.1",
    "::ffff:198.51.100.1",
    "not-an-ip",
    "",
    " ",
    "[2001:db8::1]",
    "192.0.2.1:80",
)


def _canonical(address):
    mapped = getattr(address, "ipv4_mapped", None)
    return mapped if mapped is not None else address


def _reference_trusted(address, networks):
    return any(
        address.version == network.version and address in network
        for network in networks
    )


def _reference_resolve(peer, forwarded_for, networks):
    """Independent right-to-left oracle using only the stdlib IP types."""
    try:
        peer_address = _canonical(ipaddress.ip_address(peer.strip()))
    except ValueError:
        return str(peer)

    peer_key = str(peer_address)
    if not _reference_trusted(peer_address, networks) or not forwarded_for:
        return peer_key

    # Deliberately parse lazily: values left of the selected client are not
    # allowed to change the result, including malformed values.
    for value in reversed(forwarded_for.split(",")):
        try:
            address = _canonical(ipaddress.ip_address(value.strip()))
        except ValueError:
            return peer_key
        if not _reference_trusted(address, networks):
            return str(address)
    return peer_key


class TestProxyResolverDifferential(unittest.TestCase):
    def test_deterministic_structured_fuzz_matches_independent_oracle(self):
        rng = random.Random(0x5EED2026)
        networks = tuple(ipaddress.ip_network(value) for value in _NETWORK_VALUES)
        trusted = web_server.parse_trusted_proxies(_NETWORK_VALUES)

        for case in range(2000):
            peer = rng.choice(_PEERS)
            if rng.random() < 0.08:
                forwarded_for = None
            else:
                forwarded_for = ", ".join(
                    rng.choice(_HOPS) for _ in range(rng.randrange(0, 8))
                )
            expected = _reference_resolve(peer, forwarded_for, networks)
            with self.subTest(case=case, peer=peer, forwarded_for=forwarded_for):
                self.assertEqual(
                    web_server._resolve_client_ip(peer, forwarded_for, trusted),
                    expected,
                )

    def test_leftmost_mutations_cannot_change_the_selected_real_client(self):
        trusted = web_server.parse_trusted_proxies(["127.0.0.2", "127.0.0.3"])
        right_side = "127.0.0.4, 127.0.0.2"
        mutations = (
            "203.0.113.200",
            "203.0.113.201",
            "not-an-ip",
            "",
            " ",
            "[2001:db8::1]",
            "192.0.2.1:80",
            "fe80::1%lo",
            "fe80::1%eth0",
        )

        for mutation in mutations:
            with self.subTest(mutation=mutation):
                self.assertEqual(
                    web_server._resolve_client_ip(
                        "127.0.0.3", f"{mutation}, {right_side}", trusted
                    ),
                    "127.0.0.4",
                )

    def test_malformed_close_hops_and_trusted_chains_fail_closed(self):
        trusted = web_server.parse_trusted_proxies(["127.0.0.2", "127.0.0.3"])
        for forwarded_for in (
            "203.0.113.200, not-an-ip",
            "203.0.113.200, 127.0.0.2, not-an-ip",
            "203.0.113.200, 127.0.0.2,",
        ):
            with self.subTest(forwarded_for=forwarded_for):
                self.assertEqual(
                    web_server._resolve_client_ip(
                        "127.0.0.3", forwarded_for, trusted
                    ),
                    "127.0.0.3",
                )

        self.assertEqual(
            web_server._resolve_client_ip(
                "127.0.0.3", "127.0.0.2, 127.0.0.3", trusted
            ),
            "127.0.0.3",
        )

    def test_cidr_boundaries_and_mapped_normalization(self):
        cases = (
            ("10.0.0.0/8", "10.255.255.255", "198.51.100.8"),
            ("10.0.0.0/8", "11.0.0.0", "11.0.0.0"),
            ("2001:db8::/32", "2001:db8:ffff::1", "198.51.100.8"),
            ("2001:db8::/32", "2001:db9::1", "2001:db9::1"),
            ("::ffff:192.0.2.0/120", "::ffff:192.0.2.255", "198.51.100.8"),
            ("::ffff:192.0.2.0/120", "::ffff:192.0.3.0", "192.0.3.0"),
            ("127.0.0.1/32", "127.0.0.1", "198.51.100.8"),
            ("127.0.0.1/32", "127.0.0.2", "127.0.0.2"),
        )
        for network, peer, expected in cases:
            with self.subTest(network=network, peer=peer):
                trusted = web_server.parse_trusted_proxies([network])
                self.assertEqual(
                    web_server._resolve_client_ip(
                        peer, "198.51.100.8", trusted
                    ),
                    expected,
                )

    def test_invalid_network_configuration_is_rejected(self):
        for value in (
            "not-a-network",
            "300.1.1.1",
            "2001:db8:::1",
            "10.0.0.0/33",
            "2001:db8::/129",
        ):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    web_server.parse_trusted_proxies([value])


if __name__ == "__main__":
    unittest.main()
