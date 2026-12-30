# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid import`` writes a connector's password as the version it names takes it: below 0.7.7
``password: '{{ env.NAME }}'``, from 0.7.7 on ``secretRef: env://NAME``, with the allowlist entry
the secret policy asks for in the report."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest
import yaml

from fluid_build import _schema_versions
from fluid_build._schema_versions import at_least, latest_bundled_version
from fluid_build.cli import main
from fluid_build.cli.import_workflow._settings import connection_settings
from fluid_build.cli.import_workflow.registry import ImportReport
from fluid_build.secrets.policy import ALLOWLIST_ENV

pytestmark = pytest.mark.unit

_PASSWORD = "fake-Zq81xWv7Lp"  # pragma: allowlist secret (invented, in every test here)
_API_KEY = "fake-Hn42kPt9Rm"  # pragma: allowlist secret (invented as well)
_HOST = "db.library.example"
_HELD = {
    "a password": {"password": _PASSWORD},
    "an API key": {"api_key": _API_KEY},
    "both": {"password": _PASSWORD, "api_key": _API_KEY},
}
_LINE = re.compile(rf'export {ALLOWLIST_ENV}="([^"$`\\]*)"')


@pytest.fixture(autouse=True)
def _no_allowlist(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ALLOWLIST_ENV, raising=False)


@pytest.fixture(params=["0.7.6", "0.7.7"])
def default(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    """Both sides of the line in ``_schema_versions`` that names the previews."""
    previews = frozenset({"0.7.7"} if request.param == "0.7.6" else ())
    monkeypatch.setattr(_schema_versions, "PREVIEW_VERSIONS", previews)
    assert latest_bundled_version() == request.param
    return str(request.param)


def _import(
    tool: str,
    config: Dict[str, Any],
    folder: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture,
) -> Tuple[Dict[str, Any], str]:
    """``fluid import <tool>`` of ``config``: the contract written, and what was printed."""
    monkeypatch.chdir(folder)
    source, flags = "tap-library.json", []
    if tool == "singer":
        (folder / source).write_text(json.dumps(config), encoding="utf-8")
    elif tool == "meltano":
        source = "."
        project = {"plugins": {"extractors": [{"name": "tap-library", "config": config}]}}
        (folder / "meltano.yml").write_text(yaml.safe_dump(project), encoding="utf-8")
    else:
        from fluid_build.build_runners.airbyte import runner

        class Client:
            def __init__(self, *_args: Any, **_kwargs: Any) -> None: ...

            def list_sources(self, **_kwargs: Any) -> List[Dict[str, Any]]:
                return [{"sourceName": "Postgres", "connectionConfiguration": config}]

            def close(self) -> None: ...

        monkeypatch.setattr(runner, "AirbyteRestClient", Client)
        source, flags = "library", ["--server-url", "https://airbyte.library.example/api"]
    capfd.readouterr()
    assert main(["import", tool, source, *flags, "--out", "library.fluid.yaml"]) == 0
    said = "".join(capfd.readouterr())
    contract = yaml.safe_load((folder / "library.fluid.yaml").read_text(encoding="utf-8"))
    return contract, said


def _connection(contract: Dict[str, Any]) -> Dict[str, Any]:
    return contract["builds"][0]["properties"]["source"]["connection"]


def _allow_what_the_report_says(said: str, monkeypatch: pytest.MonkeyPatch) -> Optional[str]:
    lines = _LINE.findall(said)
    assert len(lines) == said.count(f"export {ALLOWLIST_ENV}") <= 1
    if not lines:
        return None
    monkeypatch.setenv(ALLOWLIST_ENV, lines[0])
    return lines[0]


@pytest.mark.parametrize("tool", ["airbyte", "singer", "meltano"])
@pytest.mark.parametrize("held", _HELD)
@pytest.mark.parametrize("host", [_HOST, None], ids=["with a host", "without"])
def test_what_an_import_writes_is_valid_in_the_version_it_names(
    default: str,
    tool: str,
    held: str,
    host: Optional[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture,
) -> None:
    config = {"username": "reader", **({"host": host} if host else {}), **_HELD[held]}
    contract, said = _import(tool, config, tmp_path, monkeypatch, capfd)

    written = (tmp_path / "library.fluid.yaml").read_text(encoding="utf-8")
    for secret in (_PASSWORD, _API_KEY):
        assert secret not in written and secret not in said
    assert contract["fluidVersion"] == default
    connection = _connection(contract)
    by_reference = default == "0.7.7" and "password" in _HELD[held]
    if by_reference:
        named = "env://PASSWORD"  # pragma: allowlist secret (a name, no value)
        assert connection["secretRef"] == named and "password" not in connection
        entry = _allow_what_the_report_says(said, monkeypatch)
        assert entry == (f"PASSWORD@{host}" if host else "PASSWORD")
        assert "set PASSWORD\n" not in said  # said once, as the reference
    else:
        assert "secretRef" not in connection
        assert connection.get("password") == (
            "{{ env.PASSWORD }}" if "password" in _HELD[held] else None
        )
        assert _allow_what_the_report_says(said, monkeypatch) is None
    if "api_key" in _HELD[held]:
        assert connection["api_key"] == "{{ env.API_KEY }}"
    assert main(["validate", "library.fluid.yaml"]) == 0, capfd.readouterr().out


@pytest.mark.parametrize("tool", ["airbyte", "singer", "meltano"])
def test_without_the_entry_a_0_7_7_import_is_refused(
    tool: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture
) -> None:
    monkeypatch.setattr(_schema_versions, "PREVIEW_VERSIONS", frozenset())
    _import(tool, {"host": _HOST, "password": _PASSWORD}, tmp_path, monkeypatch, capfd)
    assert main(["validate", "library.fluid.yaml"]) == 1


@pytest.mark.parametrize(
    "config, entry",
    [
        ({"host": "localhost"}, None),
        ({"host": "127.0.0.1", "port": 5432}, None),
        ({"uri": f"postgresql://{_HOST},replica.library.example/loans"}, "both"),
        # One setting with two hosts: no entry names it, so the one for any host.
        ({"host": f"{_HOST},replica.library.example"}, "PASSWORD"),
        # Behind a tunnel ``localhost`` is the far machine.
        ({"host": "localhost", "ssh_tunnel": {"host": "jump.example", "enable": True}}, "tunnel"),
        ({"uri": "postgresql://db.library.example/loans"}, f"PASSWORD@{_HOST}"),
        ({"subdomain": "library"}, "PASSWORD"),
        ({"host": "bücherei.example.org"}, "PASSWORD@bücherei.example.org"),
    ],
    ids=["local", "loopback", "two", "list", "tunnel", "uri", "no host", "other letters"],
)
def test_the_entry_is_the_one_the_secret_policy_takes(
    config: Dict[str, Any],
    entry: Optional[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture,
) -> None:
    monkeypatch.setattr(_schema_versions, "PREVIEW_VERSIONS", frozenset())
    _contract, said = _import(
        "singer", {**config, "password": _PASSWORD}, tmp_path, monkeypatch, capfd
    )
    expected = {
        "both": f"PASSWORD@{_HOST},PASSWORD@replica.library.example",
        "tunnel": "PASSWORD@jump.example,PASSWORD@localhost",
    }.get(entry or "", entry)
    assert _allow_what_the_report_says(said, monkeypatch) == expected
    words = " ".join(said.split())
    assert ("a setting of the connection names several" in words) == (
        entry == "PASSWORD" and "," in str(config)
    )
    assert ("the connection names none that can be checked" in words) == ("subdomain" in config)
    assert main(["validate", "library.fluid.yaml"]) == 0, capfd.readouterr().out


@pytest.mark.parametrize("host", ['x";touch pwned;"', "$(touch pwned)", "$PG_HOST", "a b"])
def test_a_host_the_line_cannot_hold_allows_no_other_host(
    host: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture
) -> None:
    monkeypatch.setattr(_schema_versions, "PREVIEW_VERSIONS", frozenset())
    config = {"host": host, "password": _PASSWORD}
    _contract, said = _import("singer", config, tmp_path, monkeypatch, capfd)
    assert f"add PASSWORD@<that host> to {ALLOWLIST_ENV}" in " ".join(said.split())
    assert f"export {ALLOWLIST_ENV}" not in said and host not in said


def test_a_host_from_a_variable_is_said_in_words(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture
) -> None:
    monkeypatch.setattr(_schema_versions, "PREVIEW_VERSIONS", frozenset())
    config = {"host": "{{ env.LIBRARY_HOST }}", "password": _PASSWORD}
    contract, said = _import("singer", config, tmp_path, monkeypatch, capfd)
    assert _connection(contract)["secretRef"] == "env://PASSWORD"  # pragma: allowlist secret (name)
    assert f"add PASSWORD@<that host> to {ALLOWLIST_ENV}" in " ".join(said.split())
    assert f"export {ALLOWLIST_ENV}" not in said
    assert main(["validate", "library.fluid.yaml"]) == 0, capfd.readouterr().out


def _settings(config: Dict[str, Any], version: str = "0.7.7") -> Tuple[Dict[str, Any], str]:
    report = ImportReport()
    made = connection_settings(config, report, version=version)
    return made, "\n".join(report.required_defaults)


class TestFrom077:
    def test_a_reference_that_is_there_names_its_own_variable(self) -> None:
        made, said = _settings({"host": _HOST, "password": "{{ env.LIBRARY_PW }}"})
        named = "env://LIBRARY_PW"  # pragma: allowlist secret (a name, no value)
        assert made == {"host": _HOST, "secretRef": named}
        assert f'export {ALLOWLIST_ENV}="LIBRARY_PW@{_HOST}"' in said

    @pytest.mark.parametrize(
        "password",
        [None, "", True, {"value": _PASSWORD}, [_PASSWORD], "{{ env.NOT-A-NAME }}"],
        ids=repr,
    )
    def test_a_password_that_is_no_variable_is_left_out(self, password: Any) -> None:
        made, said = _settings({"host": _HOST, "password": password})
        assert made == {"host": _HOST}
        assert "source.connection.password is left out" in said
        assert "by hand" in said and ", set " not in said and _PASSWORD not in said

    def test_a_secret_ref_of_the_source_that_is_none_is_left_out(self) -> None:
        config = {
            "secretRef": _PASSWORD,
            "password": _PASSWORD,
            "tunnel": {"secretRef": "{{ env.TUNNEL }}", "password": _PASSWORD},
        }
        made, said = _settings(config)
        assert made == {
            "secretRef": "env://PASSWORD",  # pragma: allowlist secret (a name)
            "tunnel": {"password": "{{ env.TUNNEL_PASSWORD }}"},
        }
        assert "source.connection.secretRef of the source is left out" in said
        assert "source.connection.tunnel.secretRef of the source is left out" in said
        assert "set SECRETREF" not in said and _PASSWORD not in said

    @pytest.mark.parametrize("version", ["0.7.1", "0.7.5", "0.7.6"])
    def test_below_it_nothing_is_another(self, version: str) -> None:
        config = {"host": _HOST, "password": _PASSWORD, "secretRef": "x", "api_key": _API_KEY}
        assert _settings(config, version) == _settings_without_a_version(config)


def _settings_without_a_version(config: Dict[str, Any]) -> Tuple[Dict[str, Any], str]:
    report = ImportReport()
    return connection_settings(config, report), "\n".join(report.required_defaults)


@pytest.mark.parametrize(
    "version, is_it",
    [("0.7.6", False), ("0.7.7", True), ("0.7.10", True), ("0.8", True), ("0.10.0", True)],
)
def test_the_version_is_compared_by_its_numbers(version: str, is_it: bool) -> None:
    assert at_least(version, "0.7.7") is is_it
