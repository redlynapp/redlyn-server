"""How rate limits key a caller's address (core/deps.client_ip)."""

from __future__ import annotations

import pytest

from redlyn.core.deps import rate_key_for_ip


@pytest.mark.parametrize(
    ("host", "key"),
    [
        ("203.0.113.7", "203.0.113.7"),
        # One home or server gets a whole /64: changing the low bits is still the same caller.
        ("2001:db8:1:2:aaaa:bbbb:cccc:dddd", "2001:db8:1:2::/64"),
        ("2001:db8:1:2::1", "2001:db8:1:2::/64"),
        ("2001:db8:1:3::1", "2001:db8:1:3::/64"),
        ("::ffff:198.51.100.4", "198.51.100.4"),  # an IPv4 caller on a dual-stack socket
        ("testclient", "testclient"),
    ],
)
def test_ipv6_callers_count_by_their_64(host, key):
    assert rate_key_for_ip(host) == key
