# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Both connection guards read the pinned address; they never look it up.

The acquisition guard and the managed Flink catalog guard share ``pinned_verdict``, which
parses the value a connection is pinned to and refuses one that is not an IP address,
unless the operator chose or listed the host.
"""

from __future__ import annotations

import socket
from types import SimpleNamespace
from typing import Any, Callable

import pytest

from fluid_build._net import _is_metadata_address, hostname_scope, parsed_address
from fluid_build.build_runners._deployment_host_policy import (
    ALLOWLIST_ENV,
    DeploymentHostError,
    host_verdict,
    pinned_verdict,
    refuse_unless_host_allowed,
    request_guard,
)
from fluid_build.streaming.policy import (
    HOST_ALLOWLIST_ENV,
    FlinkPolicyError,
    catalog_request_guard,
    refuse_unless_catalog_host_allowed,
)

pytestmark = pytest.mark.unit

# An address, so that the guards' own check of the URL needs no name lookup either.
URL = "https://10.0.0.5:8083"


@pytest.fixture
def no_name_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(host: Any, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"getaddrinfo was asked about {host!r}")

    monkeypatch.setattr(socket, "getaddrinfo", refuse)


def _request(host: str) -> Any:
    return SimpleNamespace(url=SimpleNamespace(host=host))


def _acquisition(url: str) -> Callable[[Any], None]:
    return request_guard(url, engine="debezium")


def _catalog(url: str) -> Callable[[Any], None]:
    return catalog_request_guard(url, role="Iceberg catalog")


BOTH = pytest.mark.parametrize(
    ("guard_for", "error"),
    [(_acquisition, DeploymentHostError), (_catalog, FlinkPolicyError)],
    ids=["acquisition", "catalog"],
)


class TestAValueThatIsNotAnAddress:
    @BOTH
    @pytest.mark.parametrize(
        "pinned", ["connect.garden.test", "localhost", "127.1", "2130706433", "10.0.0.1%a.test"]
    )
    def test_both_guards_refuse_it(self, guard_for, error, pinned):
        with pytest.raises(error) as refused:
            guard_for(URL)(_request(pinned))
        assert "was not pinned to an IP address" in refused.value.why

    @pytest.mark.usefixtures("no_name_lookup")
    @pytest.mark.parametrize(
        ("allowed", "code"),
        [
            ({"environ": {}}, "not-pinned"),
            ({"environ": {ALLOWLIST_ENV: "garden.test"}}, None),
            ({"environ": {}, "operator_supplied": True}, None),
        ],
        ids=["unlisted", "listed", "operator"],
    )
    def test_it_is_never_looked_up(self, allowed, code):
        verdict = pinned_verdict("https://connect.garden.test", "connect.garden.test", **allowed)
        assert (verdict and verdict.code) == code

    @BOTH
    def test_a_listed_name_that_resolves_to_metadata_is_refused(
        self, guard_for, error, monkeypatch
    ):
        monkeypatch.setenv(ALLOWLIST_ENV, "garden.test")
        monkeypatch.setenv(HOST_ALLOWLIST_ENV, "garden.test")
        answer = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 0))]
        monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: answer)
        with pytest.raises(error) as refused:
            guard_for("https://connect.garden.test")(_request("connect.garden.test"))
        assert "metadata" in refused.value.why


@pytest.mark.usefixtures("no_name_lookup")
class TestTheAddressIsReadNotLookedUp:
    @pytest.mark.parametrize(
        ("pinned", "code"),
        [
            ("10.1.2.3", None),
            ("127.0.0.1", None),
            ("::1", None),
            ("fd00::1", None),
            ("100.64.1.2", None),
            ("::ffff:10.1.2.3", None),
            ("64:ff9b:1::a01:203", None),  # local-use NAT64 of 10.1.2.3
            ("93.184.216.34", "public"),
            ("::ffff:93.184.216.34", "public"),
            ("2606:2800:220:1:248:1893:25c8:1946", "public"),
            ("169.254.169.254", "link-local"),
            ("fe80::1%eth0", "link-local"),
            ("0.0.0.0", "link-local"),
            ("fd00:ec2::254", "link-local"),
            ("::ffff:169.254.169.254", "link-local"),
            ("64:ff9b::a9fe:a9fe", "link-local"),
            ("64:ff9b:1::a9fe:a9fe", "link-local"),
        ],
    )
    def test_an_unlisted_host(self, pinned, code):
        verdict = pinned_verdict("https://connect.garden.test", pinned, environ={})
        assert (verdict and verdict.code) == code

    @pytest.mark.parametrize("pinned", ["93.184.216.34", "64:ff9b:1::a9fe:a9fe"])
    def test_a_listed_host_reaches_its_public_address_and_never_metadata(self, pinned):
        listed = {ALLOWLIST_ENV: "garden.test"}
        verdict = pinned_verdict("https://connect.garden.test", pinned, environ=listed)
        assert (verdict and verdict.code) == (None if pinned == "93.184.216.34" else "link-local")


class TestLocalUseNat64:
    @pytest.mark.parametrize(
        "address",
        [
            # 169.254.169.254 as RFC 6052 places it after a /48, /56, /64 and /96 prefix.
            "64:ff9b:1:a9fe:a9:fe00::",
            "64:ff9b:1:a9:fe:a9fe::",
            "64:ff9b:1:0:a9:fea9:fe00:0",
            "64:ff9b:1::a9fe:a9fe",
            "64:ff9b:1::6464:64c8",  # 100.100.100.200
        ],
    )
    def test_metadata_is_seen_at_every_prefix_length(self, address):
        assert _is_metadata_address(parsed_address(address)) is True

    @pytest.mark.parametrize(
        "address",
        [
            "64:ff9b:1::a00:5",
            "64:ff9b:1:a00:0:500::",
            "64:ff9b:1::5db8:d822",
            "64:ff9b:2::a9fe:a9fe",
        ],
    )
    def test_an_ordinary_address_is_not_metadata(self, address):
        assert _is_metadata_address(parsed_address(address)) is False


class TestANameNoResolverAccepts:
    @pytest.mark.parametrize(
        "host",
        ["a..b", "x" * 64 + ".garden.test", "א1.garden.test"],
        ids=["empty", "long", "right-to-left"],
    )
    def test_it_is_a_typed_refusal(self, host, monkeypatch):
        monkeypatch.setenv(ALLOWLIST_ENV, host)
        monkeypatch.setenv(HOST_ALLOWLIST_ENV, host)
        assert hostname_scope(host) == "unresolved"
        assert host_verdict(f"http://{host}/").code == "bad-name"
        with pytest.raises(DeploymentHostError) as refused:
            refuse_unless_host_allowed(f"http://{host}/", engine="debezium")
        assert "is not a name that can be looked up" in refused.value.why
        with pytest.raises(FlinkPolicyError) as refused:
            refuse_unless_catalog_host_allowed(f"http://{host}/", role="Iceberg catalog")
        assert "is not a name that can be looked up" in refused.value.why

    def test_the_other_callers_do_not_call_it_a_metadata_address(self, monkeypatch):
        from fluid_build.providers.local.iceberg_publish import catalog_url_problem
        from fluid_build.streaming.policy import refuse_unless_gateway_allowed

        url = "http://" + "x" * 64 + ".garden.test:8181"
        monkeypatch.setenv(ALLOWLIST_ENV, "garden.test")
        assert "cannot be read" in catalog_url_problem(url)[0]
        with pytest.raises(FlinkPolicyError) as refused:
            refuse_unless_gateway_allowed(url)
        assert "is not a name that can be looked up" in refused.value.why
