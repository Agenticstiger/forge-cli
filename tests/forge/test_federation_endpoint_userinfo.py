# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A ``workspaces[].endpoint`` names a place, never a login.

``federation/upstreams.yaml`` is a committed file, so an endpoint whose userinfo holds a
password is refused when the manifest loads, and so is a user name, which can be a token. The
message names the workspace and ``auth.secret_ref``, and never quotes the endpoint. An ssh
endpoint keeps its ``user@``.
"""

from __future__ import annotations

import itertools
import json
import logging
import re
from pathlib import Path
from typing import Any, Dict, Optional

import httpx
import pytest
import respx

from fluid_build.cli import apply
from fluid_build.forge.federation import (
    FederatedWorkspace,
    FederationCredentialPolicyError,
    _fetch_digest_via_catalog,
    _fetch_digest_via_http,
    load_federation_manifest,
    validate_federated_consumes,
)
from tests.forge.test_federation import _write_manifest

_PW = "Tr0ub4dor"  # pragma: allowlist secret
_HOST = "library.example"
_CONTRACT = {
    "consumes": [
        {
            "productId": "library.loans",
            "exposeId": "loans",
            "upstreamWorkspace": "library",
            "upstreamDigest": "sha256:" + "a" * 64,
        }
    ]
}
_LOGGER = "fluid.forge.federation"


def _row(endpoint: str, ws_id: str = "library") -> Dict[str, Any]:
    return {"id": ws_id, "kind": "git_registry", "endpoint": endpoint}


def _refusal(endpoint: str) -> str:
    with pytest.raises(ValueError) as caught:
        FederatedWorkspace.from_dict(_row(endpoint))
    return str(caught.value)


def _loads(endpoint: str) -> bool:
    try:
        FederatedWorkspace.from_dict(_row(endpoint))
    except ValueError:
        return False
    return True


class TestAnEndpointWithAPasswordIsRefused:
    @pytest.mark.parametrize(
        "endpoint",
        [
            *(
                f"{scheme}://reader:{_PW}@{_HOST}/mesh"
                for scheme in ("https", "http", "ssh", "git", "git+ssh", "git+https", "HTTPS")
            ),
            f"  https://reader:{_PW}@{_HOST}/mesh  ",
            f"https://:{_PW}@{_HOST}/mesh",
            f"https:///reader:{_PW}@{_HOST}/mesh",
            f"https://reader:{_PW}%3Ax@{_HOST}/mesh",  # pragma: allowlist secret
            f"https://reader%3A{_PW}@{_HOST}/mesh",
            f"https://reader%3a{_PW}@{_HOST}/mesh",
            f"https://reader:{_PW}@x@{_HOST}/mesh",
            f"https://reader:{_PW}/x@{_HOST}/mesh",
            f"https://reader:{_PW}?x@{_HOST}/mesh",
            f"https://reader:{_PW}#x@{_HOST}/mesh",
            *(f"https://reader:{first}{_PW}@{_HOST}/mesh" for first in "/?#"),
            f"https://reader%40gym.example:{_PW}/x@{_HOST}/mesh",
            f"https://reader@gym.example:{_PW}/x@{_HOST}/mesh",
            f"https://reader:%40{_PW}/x@{_HOST}/mesh",
            *(f"https://reader:@{_PW}{mark}x@{_HOST}/mesh" for mark in "/?#"),
            f"ssh://reader:@{_PW}/x@{_HOST}/mesh",
            f"https://reader%3A@{_PW}/x@{_HOST}/mesh",
            f"https://reader%3A{_PW}/x@{_HOST}/mesh",
            f"https://reader:{_PW}/x%40{_HOST}/mesh",
            f"https://reader@gym.example:{_PW}%40{_HOST}/mesh",
            f"ssh://reader%3A{_PW}/x@{_HOST}/mesh",
            f"https://reader:{_PW}@[2001:db8::1]:8443/mesh",
            f"ssh://reader:{_PW}%40{_HOST}/mesh",
            f"ftp://reader:{_PW}%40{_HOST}/mesh",
            f"ftp://reader:{_PW}@{_HOST}/mesh",
            f"reader:{_PW}@{_HOST}:org/mesh",
        ],
    )
    def test_the_message_names_the_workspace_and_the_fix(self, endpoint: str):
        message = _refusal(endpoint)
        assert "'library'" in message
        assert "holds a password" in message
        assert "auth.secret_ref" in message
        assert _PW not in message
        assert "reader" not in message
        assert "library.example" not in message

    def test_digits_after_an_encoded_colon_are_no_port(self):
        assert "holds a password" in _refusal(f"https://reader%3A12/34@{_HOST}/mesh")

    @pytest.mark.parametrize("scheme", ["https", "ssh", "git+ssh"])
    @pytest.mark.parametrize("user", ["reader", "", "reader%40gym", "reader@gym"])
    def test_every_form_is_found_but_for_two_that_read_as_an_address(self, scheme: str, user: str):
        pieces = ["a", "1", "/", "?", "#", "@", ":", "[", "]", "%2F", "%40", "%3A", "%25"]
        passwords = [*pieces, *map("".join, itertools.product(pieces, repeat=2))]
        for colon, at, password in itertools.product([":", "%3A", "%3a"], ["@", "%40"], passwords):
            endpoint = f"{scheme}://{user}{colon}{password}{at}{_HOST}/mesh"
            before, *rest = re.split(r"[/?#]", password, maxsplit=1)
            reads_as_a_port = bool(rest) and colon == ":" and before.isdigit()
            reads_as_an_ssh_path = bool(rest) and "ssh" in scheme and "@" in user
            assert not _loads(endpoint) or reads_as_a_port or reads_as_an_ssh_path, endpoint


class TestAnEndpointWithoutAPasswordIsKeptAsWritten:
    @pytest.mark.parametrize(
        "endpoint",
        [
            "https://library.example/mesh",
            "https://library.example:8443/mesh",
            f"ssh://git@{_HOST}/org/mesh.git",
            f"git+ssh://reader@{_HOST}/org/mesh.git",
            f"ssh://git@{_HOST}:org/mesh.git",
            f"ssh://git@{_HOST}:2222/org/mesh.git",
            "git://127.0.0.1:19418/mesh",
            "https://library.example/mesh@v1",
            "https://library.example:8443/mesh@v1",
            f"ssh://git@{_HOST}:org/mesh@v1",
            "https://library.example/a:b@c",
            "https://library.example:8443/mesh%40v1",
            "https://library.example/a%3Ab@c",
            "https://library.example?login=x@y",
            "https://[2001:db8::1]:8443/mesh",
        ],
    )
    def test_it_loads(self, endpoint: str):
        assert FederatedWorkspace.from_dict(_row(endpoint)).endpoint == endpoint


class TestAnEndpointWithAUserNameIsRefused:
    @pytest.mark.parametrize("kind", ["git_registry", "catalog", "http_registry"])
    @pytest.mark.parametrize(
        "endpoint",
        [
            *(f"{s}://{_PW}@{_HOST}/mesh" for s in ("https", "http", "git", "git+https", "HTTPS")),
            f"https://{_PW}:@{_HOST}/mesh",
            f"https://{_PW}@{_HOST}:8443/mesh@v1",
            f"https://{_PW}%40gym.example@{_HOST}/mesh@v1",
            f"https://{_PW}%40{_HOST}/mesh",
            f"https://{_PW}%2540{_HOST}/mesh",
            f"https:///{_PW}@{_HOST}/mesh",
            f"https://{_PW}@[2001:db8::1]:8443/mesh",
            f"https://@{_HOST}/mesh",
        ],
    )
    def test_the_message_names_both_ways_out_and_shows_nothing(self, kind: str, endpoint: str):
        with pytest.raises(ValueError) as caught:
            FederatedWorkspace.from_dict({**_row(endpoint), "kind": kind})
        message = str(caught.value)
        assert "'library'" in message and "holds a user name" in message
        assert message.index("delete") < message.index("auth.secret_ref")
        assert "without a mode nothing is sent" in message
        assert _PW not in message and _HOST not in message

    @pytest.mark.parametrize(
        "endpoint",
        ["https://", "https:///", "https://./mesh", f"https://\t/{_PW}@{_HOST}/mesh"]
        + [f"https://{_PW}\uff20{_HOST}/mesh", "https://[beds/mesh"],
    )
    def test_an_endpoint_without_a_host_is_refused(self, endpoint: str):
        """With ``https://`` a product id ``/token@host`` became the login of the request."""
        message = _refusal(endpoint)
        assert "names no host" in message and _PW not in message

    def test_no_request_leaves_with_a_name_as_its_login(self, tmp_path: Path, monkeypatch):
        """httpx sends ``https://name@host`` as an Authorization header, over http too."""
        monkeypatch.setattr("fluid_build.forge.federation._hostname_is_private", lambda host: False)
        row = {**_row(f"http://{_PW}@{_HOST}/api"), "kind": "http_registry"}
        _write_manifest(tmp_path, {"workspaces": [row]})
        with respx.mock(assert_all_called=False) as net:
            route = net.get(url__regex=".*").mock(return_value=httpx.Response(200, text="x"))
            (finding,) = validate_federated_consumes(_CONTRACT, workspace_root=tmp_path)
        assert not route.called
        assert finding.kind == "unknown-workspace" and "holds a user name" in finding.reason
        assert _PW not in finding.reason


class TestTheOtherRefusalsQuoteOnlyAPlainEndpoint:
    @pytest.mark.parametrize(
        "endpoint, expected",
        [
            ("ftp://library.example/mesh", "scheme 'ftp' not allowed"),
            ("library.example/mesh", "must use an explicit URL scheme"),
            ("library.example:org/mesh", "must use an explicit URL scheme"),
            (f"git@{_HOST}:org/mesh", "must use an explicit URL scheme"),
            ("--upload-pack=x", "must not start with '-'"),
        ],
    )
    def test_a_plain_value_is_quoted(self, endpoint: str, expected: str):
        message = _refusal(endpoint)
        assert expected in message
        assert f"got {endpoint!r}" in message
        assert "password" not in message

    def test_an_at_sign_in_the_path_is_no_password(self):
        message = _refusal(f"git@{_HOST}:mesh@v1")
        assert "must use an explicit URL scheme" in message
        assert "endpoint holds a password" not in message

    @pytest.mark.parametrize(
        "endpoint, expected",
        [
            (f"-https://reader:{_PW}@{_HOST}/mesh", "must not start with '-'"),
            (f"reader:{_PW}/x@{_HOST}/mesh", "must use an explicit URL scheme"),
            (f"ftp:/reader:{_PW}@{_HOST}/mesh", "must use an explicit URL scheme"),
            (f"reader:{_PW}%40{_HOST}/mesh", "must use an explicit URL scheme"),
            # A user name can be a token.
            (f"ftp://{_PW}@{_HOST}/mesh", "scheme 'ftp' not allowed"),
            (f"ftp://{_PW}%40{_HOST}/mesh", "scheme 'ftp' not allowed"),
            (f"ftp://{_PW}%2540{_HOST}/mesh", "scheme 'ftp' not allowed"),
            (f"ftp://{_PW}\uff20{_HOST}/mesh", "scheme 'ftp' not allowed"),
            (f"ftp://{_HOST}/mesh?login={_PW}@x", "scheme 'ftp' not allowed"),
            (f"-https://{_PW}@{_HOST}/mesh", "must not start with '-'"),
            (f"{_PW}@{_HOST}:org/mesh", "must use an explicit URL scheme"),
            (f"git@{_HOST}:org/{_PW}@x", "must use an explicit URL scheme"),
            (f"git%40{_PW}@{_HOST}:org/mesh", "must use an explicit URL scheme"),
        ],
    )
    def test_a_value_that_may_hold_a_login_is_not(self, endpoint: str, expected: str):
        message = _refusal(endpoint)
        assert expected in message
        assert "value not shown" in message
        assert _PW not in message

    def test_neither_the_log_nor_the_finding_of_apply_shows_it(self, tmp_path: Path, caplog):
        _write_manifest(tmp_path, {"workspaces": [_row(f"ftp://{_PW}@{_HOST}/mesh")]})
        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            (finding,) = validate_federated_consumes(_CONTRACT, workspace_root=tmp_path)
        assert "scheme 'ftp' not allowed" in finding.reason
        assert "federation_workspace_rejected: id=library" in caplog.text
        assert _PW not in finding.reason + caplog.text


class TestARefusedRowIsReportedAsRefused:
    def test_the_other_rows_load_and_the_log_holds_no_password(self, tmp_path: Path, caplog):
        rows = [
            _row(f"https://reader:{_PW}@{_HOST}/mesh"),
            _row("https://garden.example/mesh", "garden"),
        ]
        _write_manifest(tmp_path, {"workspaces": rows})
        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            manifest = load_federation_manifest(tmp_path)
        assert [ws.id for ws in manifest.workspaces] == ["garden"]
        assert list(manifest.rejected) == ["library"]
        assert "federation_workspace_rejected: id=library" in caplog.text
        assert "auth.secret_ref" in caplog.text
        assert _PW not in caplog.text

    def test_the_finding_says_why_the_workspace_is_missing(self, tmp_path: Path):
        _write_manifest(tmp_path, {"workspaces": [_row(f"https://reader:{_PW}@{_HOST}/mesh")]})
        (finding,) = validate_federated_consumes(_CONTRACT, workspace_root=tmp_path)
        assert finding.kind == "unknown-workspace"
        assert "refused" in finding.reason
        assert "auth.secret_ref" in finding.reason
        assert "credential helper. The pinned digest was NOT checked." in finding.reason
        assert "not declared" not in finding.reason
        assert _PW not in finding.reason

    def test_an_undeclared_workspace_keeps_its_message(self, tmp_path: Path):
        row = _row(f"https://reader:{_PW}@{_HOST}/mesh", "gym")
        _write_manifest(tmp_path, {"workspaces": [row]})
        (finding,) = validate_federated_consumes(_CONTRACT, workspace_root=tmp_path)
        assert finding.kind == "unknown-workspace"
        assert "not declared in federation/upstreams.yaml" in finding.reason
        assert "refused" not in finding.reason

    def test_a_number_as_the_workspace_is_quoted_as_written(self, tmp_path: Path):
        contract = {"consumes": [{**_CONTRACT["consumes"][0], "upstreamWorkspace": 2024}]}
        (finding,) = validate_federated_consumes(contract, workspace_root=tmp_path)
        assert finding.reason.startswith("Federated workspace 2024 not declared in ")

    @pytest.mark.parametrize("good_first", [True, False])
    def test_a_good_row_with_the_same_id_wins(self, tmp_path: Path, good_first: bool):
        rows = [
            _row("https://library.example/mesh"),
            _row(f"https://reader:{_PW}@{_HOST}/mesh"),
        ]
        _write_manifest(tmp_path, {"workspaces": [*(rows if good_first else reversed(rows))]})
        manifest = load_federation_manifest(tmp_path)
        assert [ws.endpoint for ws in manifest.workspaces] == ["https://library.example/mesh"]
        assert manifest.rejected == {}

    @pytest.mark.parametrize("ws_id", ["../library", "a b", "", None])
    def test_a_row_without_a_valid_id_is_not_listed(self, tmp_path: Path, ws_id: Any):
        row = {"kind": "git_registry", "endpoint": "https://library.example/mesh"}
        _write_manifest(tmp_path, {"workspaces": [row if ws_id is None else {**row, "id": ws_id}]})
        manifest = load_federation_manifest(tmp_path)
        assert manifest.workspaces == []
        assert manifest.rejected == {}

    def test_a_missing_key_is_named(self, tmp_path: Path):
        _write_manifest(tmp_path, {"workspaces": [{"id": "library", "kind": "git_registry"}]})
        manifest = load_federation_manifest(tmp_path)
        assert "missing the key 'endpoint'" in manifest.rejected["library"]

    def test_another_refusal_is_masked(self, tmp_path: Path):
        token = "ghp_" + "a1B2" * 9
        _write_manifest(tmp_path, {"workspaces": [_row(f"ftp://library.example/{token}/mesh")]})
        (finding,) = validate_federated_consumes(_CONTRACT, workspace_root=tmp_path)
        assert "scheme 'ftp' not allowed" in finding.reason
        assert "]. The pinned digest" in finding.reason
        assert token not in finding.reason

    def test_apply_prints_the_reason_and_no_password(self, tmp_path: Path, monkeypatch, caplog):
        _write_manifest(tmp_path, {"workspaces": [_row(f"https://reader:{_PW}@{_HOST}/mesh")]})
        monkeypatch.chdir(tmp_path)
        logger = logging.getLogger("test.federation.endpoint")
        with caplog.at_level(logging.WARNING):
            apply._warn_on_federated_consumes_drift(
                apply.argparse.Namespace(no_verify_federation=False), _CONTRACT, logger
            )
        (line,) = [m for m in caplog.messages if m.startswith("apply_consumes_drift")]
        payload = json.loads(line.partition("Details: ")[2])
        assert payload["counts_by_kind"] == {"unknown-workspace": 1}
        assert "auth.secret_ref" in payload["first_violation"]
        assert _PW not in caplog.text


class TestTheModeSaysHowTheCredentialIsSent:
    """``auth.secret_ref`` replaces a password in the endpoint for both HTTP kinds."""

    _VALUE = "cmVhZGVyOmZha2UtdmFsdWU="  # pragma: allowlist secret

    def _sent(self, monkeypatch, kind: str, mode: Optional[str], endpoint: str) -> httpx.Request:
        monkeypatch.setenv("LIBRARY_LOGIN", self._VALUE)
        monkeypatch.setattr("fluid_build.forge.federation._hostname_is_private", lambda host: False)
        auth = {"secret_ref": "LIBRARY_LOGIN"}  # pragma: allowlist secret
        if mode:
            auth["mode"] = mode
        ws = FederatedWorkspace.from_dict(
            {"id": "library", "kind": kind, "endpoint": endpoint, "auth": auth}
        )
        fetch = _fetch_digest_via_catalog if kind == "catalog" else _fetch_digest_via_http
        digest = "sha256:" + "a" * 64
        body = {"json": {"digest": digest}} if kind == "catalog" else {"text": digest}
        with respx.mock:
            route = respx.get(url__regex=".*").mock(return_value=httpx.Response(200, **body))
            assert fetch(ws, "library.loans", "1") == digest
        return route.calls.last.request

    @pytest.mark.parametrize("kind", ["catalog", "http_registry"])
    @pytest.mark.parametrize(
        "mode, scheme",
        [
            ("basic", "Basic"),
            ("BASIC", "Basic"),
            ("bearer", "Bearer"),
            ("oidc", "Bearer"),
            ("http_token", "Bearer"),
            ("token", "Bearer"),
            ("github_token", None),
            ("none", None),
            (None, None),
        ],
    )
    def test_the_header(self, monkeypatch, kind: str, mode: Optional[str], scheme: Optional[str]):
        monkeypatch.setenv("FLUID_FEDERATION_SECRET_REF_ALLOWLIST", f"LIBRARY_LOGIN@{_HOST}")
        request = self._sent(monkeypatch, kind, mode, f"https://{_HOST}/api")
        expected = f"{scheme} {self._VALUE}" if scheme else None
        assert request.headers.get("Authorization") == expected

    @pytest.mark.parametrize("kind, sent", [("catalog", True), ("http_registry", False)])
    def test_a_catalog_token_is_for_a_catalog(self, monkeypatch, kind: str, sent: bool):
        monkeypatch.setenv("FLUID_FEDERATION_SECRET_REF_ALLOWLIST", f"LIBRARY_LOGIN@{_HOST}")
        request = self._sent(monkeypatch, kind, "catalog_token", f"https://{_HOST}/api")
        expected = f"Bearer {self._VALUE}" if sent else None
        assert request.headers.get("Authorization") == expected

    @pytest.mark.parametrize("kind", ["catalog", "http_registry"])
    @pytest.mark.parametrize(
        "url_scheme, allowed", [("http", f"LIBRARY_LOGIN@{_HOST}"), ("https", "")]
    )
    def test_a_basic_login_follows_the_credential_policy(
        self, monkeypatch, kind: str, url_scheme: str, allowed: str
    ):
        monkeypatch.setenv("FLUID_FEDERATION_SECRET_REF_ALLOWLIST", allowed)
        with pytest.raises(FederationCredentialPolicyError) as refused:
            self._sent(monkeypatch, kind, "basic", f"{url_scheme}://{_HOST}/api")
        assert "'LIBRARY_LOGIN'" in str(refused.value)
        assert self._VALUE not in str(refused.value)
