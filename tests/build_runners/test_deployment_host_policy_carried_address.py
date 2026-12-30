# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The deployment host rule judges an IPv6 address by the IPv4 address it carries, too.

Some IPv6 ranges only stand for an IPv4 address behind a gateway or a tunnel. The address itself
is in no public range, and the connection ends at the IPv4 address. A gate that refuses hosts that
are not public keeps its own answer. No name is looked up: every answer here is a stand-in.
"""

from __future__ import annotations

import ipaddress
import socket
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from fluid_build._net import (
    _hostname_is_link_local,
    _hostname_is_private,
    hostname_scope,
    is_public_address,
)
from fluid_build.build_runners._deployment_host_policy import (
    ALLOWLIST_ENV,
    DeploymentHostError,
    host_verdict,
    pinned_verdict,
    request_guard,
)
from fluid_build.streaming.policy import FlinkPolicyError, catalog_request_guard
from fluid_build.util.safe_http import UnsafeURLError, resolve_and_validate

pytestmark = pytest.mark.unit

HOST = "connect.garden.test"
URL = f"https://{HOST}:8083"


def _hextets(four: str) -> str:
    number = int(ipaddress.IPv4Address(four))
    return f"{number >> 16:x}:{number & 0xFFFF:x}"


def _teredo(four: str) -> str:
    """``four`` as the client, whose bits Teredo inverts; the server is a private one."""
    number = int(ipaddress.IPv4Address(four)) ^ 0xFFFFFFFF
    return f"2001:0:a00:1:0:0:{number >> 16:x}:{number & 0xFFFF:x}"


WAYS = {
    "NAT64": lambda four: f"64:ff9b::{_hextets(four)}",
    "local NAT64": lambda four: f"64:ff9b:1::{_hextets(four)}",
    "6to4": lambda four: f"2002:{_hextets(four)}::1",
    "Teredo": _teredo,
    "IPv4-translated": lambda four: f"::ffff:0:{_hextets(four)}",
    "IPv4-compatible": lambda four: f"::{_hextets(four)}",
}
EACH_WAY = pytest.mark.parametrize("way", WAYS.values(), ids=WAYS)

PUBLIC = "93.184.216.34"
INSIDE = ["10.1.2.3", "172.16.0.9", "192.168.1.5", "100.100.100.100", "127.0.0.1"]


@pytest.fixture
def answers(monkeypatch: pytest.MonkeyPatch) -> Dict[str, List[str]]:
    """What a lookup of a name answers. An address needs none."""
    names: Dict[str, List[str]] = {}

    def lookup(host: Any, *_args: Any, **_kwargs: Any) -> List[Any]:
        try:
            found = [str(ipaddress.ip_address(str(host).split("%", 1)[0]))]
        except ValueError:
            if host not in names:
                raise socket.gaierror(socket.EAI_NONAME, "no such name") from None
            found = names[host]
        family = {4: socket.AF_INET, 6: socket.AF_INET6}
        return [
            (family[ipaddress.ip_address(a).version], socket.SOCK_STREAM, 6, "", (a, 0))
            for a in found
        ]

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.delenv(ALLOWLIST_ENV, raising=False)
    return names


def _pinned(address: str) -> Any:
    return SimpleNamespace(url=SimpleNamespace(host=address))


class TestAPublicOne:
    @EACH_WAY
    def test_needs_an_entry(self, answers, way):
        address = way(PUBLIC)
        answers[HOST] = [address]
        for url in (URL, f"https://[{address}]:8083"):
            verdict = host_verdict(url, environ={})
            assert verdict is not None and verdict.code == "public", address

    @EACH_WAY
    def test_needs_one_where_the_request_is_pinned(self, way):
        verdict = pinned_verdict(URL, way(PUBLIC), environ={})
        assert verdict is not None and (verdict.code, verdict.pinned) == ("public", way(PUBLIC))

    @EACH_WAY
    def test_stops_both_guards_of_a_request(self, answers, monkeypatch, way):
        answers[HOST] = ["10.1.2.3"]
        with pytest.raises(DeploymentHostError):
            request_guard(URL, engine="debezium")(_pinned(way(PUBLIC)))
        inside = "https://10.1.2.3"
        with pytest.raises(FlinkPolicyError):
            catalog_request_guard(inside, role="Iceberg catalog")(_pinned(way(PUBLIC)))

    @EACH_WAY
    def test_beside_a_private_one_is_a_mixed_answer(self, answers, way):
        answers[HOST] = ["10.1.2.3", way(PUBLIC)]
        verdict = host_verdict(URL, environ={})
        assert verdict is not None and verdict.code == "mixed"

    @EACH_WAY
    def test_passes_with_an_entry(self, answers, way):
        answers[HOST] = [way(PUBLIC)]
        listed = {ALLOWLIST_ENV: "garden.test"}
        assert host_verdict(URL, environ=listed) is None
        assert pinned_verdict(URL, way(PUBLIC), environ=listed) is None
        assert host_verdict(URL, environ={}, operator_supplied=True) is None

    @pytest.mark.parametrize("length", [48, 56, 64])
    def test_counts_at_each_length_a_local_prefix_can_have(self, length):
        """RFC 6052, section 2.2: the IPv4 address follows the prefix, around bits 64 to 71. This
        one is public at its own length only: read at another, it is a private one."""
        prefix = bytearray(ipaddress.IPv6Address("64:ff9b:1::").packed)
        spots = {48: (6, 7, 9, 10), 56: (7, 9, 10, 11), 64: (9, 10, 11, 12)}[length]
        for spot, byte in zip(spots, ipaddress.IPv4Address("93.10.10.10").packed, strict=True):
            prefix[spot] = byte
        verdict = pinned_verdict(URL, str(ipaddress.IPv6Address(bytes(prefix))), environ={})
        assert verdict is not None and verdict.code == "public"

    def test_counts_as_the_server_of_teredo_too(self):
        address = f"2001:0:{_hextets(PUBLIC)}:0:0:f5fe:fffc"  # the client is 10.1.0.3
        verdict = pinned_verdict(URL, address, environ={})
        assert verdict is not None and verdict.code == "public"


class TestAPrivateOne:
    @EACH_WAY
    @pytest.mark.parametrize("four", INSIDE)
    def test_needs_no_entry_as_before(self, answers, way, four):
        answers[HOST] = [way(four)]
        assert host_verdict(URL, environ={}) is None
        assert pinned_verdict(URL, way(four), environ={}) is None

    @pytest.mark.parametrize("address", ["::1", "fd00::5", "fd12:3456::1", "::ffff:10.1.2.3"])
    def test_that_carries_nothing_public_is_judged_as_before(self, answers, address):
        answers[HOST] = [address]
        assert host_verdict(URL, environ={}) is None
        assert pinned_verdict(URL, address, environ={}) is None


class TestAGateThatRefusesHostsThatAreNotPublic:
    """Its safe answer for these ranges is the old one."""

    @EACH_WAY
    @pytest.mark.parametrize("four", [PUBLIC, "10.1.2.3"])
    def test_still_refuses_them(self, answers, way, four):
        address = way(four)
        answers[HOST] = [address]
        assert not is_public_address(address)
        assert hostname_scope(HOST) == "non_public"
        assert _hostname_is_private(HOST)
        with pytest.raises(UnsafeURLError):
            resolve_and_validate(HOST)

    @EACH_WAY
    @pytest.mark.parametrize("four", ["169.254.169.254", "100.100.100.200"])
    def test_metadata_is_refused_whatever_the_list_says(self, answers, way, four):
        address = way(four)
        answers[HOST] = [address]
        assert _hostname_is_link_local(HOST)
        listed = {ALLOWLIST_ENV: "garden.test"}
        for verdict in (
            host_verdict(URL, environ=listed),
            pinned_verdict(URL, address, environ=listed),
        ):
            assert verdict is not None and verdict.code == "link-local"
