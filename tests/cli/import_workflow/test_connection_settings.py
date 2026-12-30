# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""No credential of a Meltano, Singer or Airbyte connector is in the contract made from it."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

from fluid_build import _schema_versions
from fluid_build.cli import main
from fluid_build.cli.import_workflow._settings import connection_settings
from fluid_build.cli.import_workflow.registry import ImportReport
from fluid_build.util.acquisition_credentials import credential_variables_elsewhere, resolve_source
from fluid_build.util.env_templates import EnvTemplateError, check_host_templates

pytestmark = pytest.mark.unit

_FAKE = "fake-Zq81xWv7Lp"  # pragma: allowlist secret (invented, in every test here)
_HEX = "a1b2c3d4e5f60718293a4b5c6d7e8f90"  # pragma: allowlist secret (invented as well)
_UUID = "0f1e2d3c-aaaa-4bbb-8ccc-1234567890ab"  # pragma: allowlist secret (invented as well)


def _settings(config: Any) -> Dict[str, Any]:
    return connection_settings(config, ImportReport())


@pytest.mark.parametrize("previews", [{"0.7.7"}, set()], ids=["0.7.6", "0.7.7"])
@pytest.mark.parametrize("tool", ["meltano", "singer", "airbyte"])
def test_a_written_contract_holds_none_of_them(
    tool: str, previews: set, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd
) -> None:
    from fluid_build.build_runners.airbyte import runner

    monkeypatch.setattr(_schema_versions, "PREVIEW_VERSIONS", frozenset(previews))
    # From 0.7.7 on a contract holds no ``password``, so the connection names its variable.
    as_written = {"password": "{{ env.PASSWORD }}"}  # pragma: allowlist secret (a name)
    by_reference = {"secretRef": "env://PASSWORD"}  # pragma: allowlist secret (a name)
    password = as_written if previews else by_reference
    monkeypatch.chdir(tmp_path)
    config = {
        "host": "db.library.example",
        "password": _FAKE,
        "tunnel": {"user": "reader", "password": _FAKE},
        "accounts": [{"name": "loans", "token": _FAKE}],
        "dsn": f"postgresql://reader:{_FAKE}@db.library.example/loans",
    }
    source, flags = "tap-library.json", []
    (tmp_path / source).write_text(json.dumps(config), encoding="utf-8")
    if tool == "meltano":
        source = "."
        project = {"plugins": {"extractors": [{"name": "tap-library", "config": config}]}}
        (tmp_path / "meltano.yml").write_text(yaml.safe_dump(project), encoding="utf-8")
    elif tool == "airbyte":
        source = "library"
        flags = ["--server-url", f"https://reader:{_FAKE}@airbyte.library.example:8001/api"]

        class Client:
            def __init__(self, *_args: Any, **_kwargs: Any) -> None: ...

            def list_sources(self, **_kwargs: Any) -> List[Dict[str, Any]]:
                return [{"sourceName": "Postgres", "connectionConfiguration": config}]

            def close(self) -> None: ...

        monkeypatch.setattr(runner, "AirbyteRestClient", Client)

    assert main(["import", tool, source, *flags, "--out", "library.fluid.yaml"]) == 0

    text = (tmp_path / "library.fluid.yaml").read_text(encoding="utf-8")
    said = "".join(capfd.readouterr())
    assert _FAKE not in text and _FAKE not in said
    assert "TUNNEL_PASSWORD" in said
    assert "Settings under other names stay as written" in " ".join(said.split())
    contract = yaml.safe_load(text)
    assert contract["builds"][0]["properties"]["source"]["connection"] == {
        "host": "db.library.example",
        **password,
        "tunnel": {"user": "reader", "password": "{{ env.TUNNEL_PASSWORD }}"},
        "accounts": [{"name": "loans", "token": "{{ env.ACCOUNTS_1_TOKEN }}"}],
        "dsn": "postgresql://reader:{{ env.DSN_PASSWORD }}@db.library.example/loans",
    }
    assert credential_variables_elsewhere(contract) == []
    if tool == "airbyte":
        deployment = contract["builds"][0]["properties"]["airbyte"]["deployment"]
        assert deployment["server_url"] == "https://airbyte.library.example:8001/api"


@pytest.mark.parametrize(
    "setting",
    [
        {"credentials": {"kind": "client", "refresh": _FAKE}},
        {"passwords": {"admin": _FAKE}},
        {"settings": [{"name": "DB_PASSWORD", "value": _FAKE}]},
        {"headers": {"Authorization": f"Bearer {_FAKE}"}},
        {"url": f"https://reader:{_FAKE}@library.example/api"},
        {"jdbc_url": f"jdbc:postgresql://library.example/loans?user=u&password={_FAKE}"},
        {"options": f"host=library.example password={_FAKE}"},
        {"pwd": _FAKE},
        {"a": {"b": [{"c": {"passphrase": _FAKE}}]}},
        {"service_account_json": json.dumps({"private_key": _FAKE})},
        {"primary_key": _FAKE},
        {"primary_key": "aZq81xWv7Lp2Kd"},
        {"tunnel": {"ssh_key": "gardenia"}},
        {"db": {"password": 12}},
        {"db": {"identity": b"gardenia"}},
        {"headers": [{"name": "Authorization", "value": "gardenia"}]},
        {"headers": [{"header": "Cookie", "value": "gardenia"}]},
        {"http": {"headers": [{"key": "X-Api-Key", "value": "gardenia"}]}},
        {"pwds": {"admin": "gardenia"}},
        {"pwds": {"user": "gardenia"}},
        {"tunnel": {"pwds": {"admin": "gardenia"}}},
        {"primary_key": _HEX},
        {"unique_key": [_HEX]},
        {"secrets": {"db": 44712345}},
        {"credentials": {"account_pin_code": 44712345}},
        {"key": "gardenia", "value": "x"},
        {"username": _HEX, "api_key": _HEX},
        {"db": {"user": _HEX, "password": _HEX}},
        {"credentials": {"header": f"Token {_HEX}"}},
        {"credentials": {"header": {"X-Tenant": "gardenia"}}},
        {"api_key": {"name": _HEX}},
        {"token_url": f"https://{_HEX}:{_FAKE}@library.example/x"},
        {"secret_url": f"https://reader:{_FAKE}@library.example/hooks/{_HEX}"},
        {"variables": [{"name": "DB_PWD", "value": "gardenia"}]},
        {"auth": {"url": f"https://library.example/{_HEX}"}},
        {"auth": {"webhook_url": "https://library.example/gardenia"}},
        {"connection_url": f"postgresql://reader:{_FAKE}@library.example/d?sslpassword=gardenia"},
    ],
    ids=lambda setting: next(iter(setting)),
)
def test_each_shape_a_credential_comes_in(setting: Dict[str, Any]) -> None:
    report = ImportReport()
    made = json.dumps(connection_settings(setting, report))
    assert "{{ env." in made
    for text in (made, str(report)):
        invented = (_FAKE, _HEX, "aZq81xWv7Lp2Kd", "gardenia", "44712345")
        assert not [held for held in invented if held in text]
    assert len(report.required_defaults) == made.count("{{ env.")


@pytest.mark.parametrize(
    "setting",
    [
        {f"https://reader:{_FAKE}@library.example/api": {"token": "x"}},
        {f"https://reader:{_FAKE}@library.example/api": "x"},
        {"tokens": {_FAKE.replace("-", ""): "reader"}},
        {"tokens": {_HEX: "reader"}},
        {"api_keys": {_UUID: "reader"}},
        {"tokens": {"gardenia-1x": "reader"}},
        {"credentials": {_HEX: "reader"}},
    ],
)
def test_a_credential_in_a_key_is_written_nowhere(setting: Dict[str, Any]) -> None:
    report = ImportReport()
    text = (json.dumps(connection_settings(setting, report)) + str(report)).upper()
    for held in ("ZQ81XWV7LP", "A1B2C3", "0F1E2D3C", "GARDENIA"):
        assert held not in text
    assert "give it the name the connector knows" in report.required_defaults[0]


def test_a_password_elsewhere_under_another_name_goes_too() -> None:
    passphrase = "correct-horse-battery-staple"
    made = _settings({"password": passphrase, "sasl": {"config": passphrase}})
    assert passphrase not in json.dumps(made)
    login = {"username": "scott", "password": "gardenia"}  # pragma: allowlist secret
    made = _settings({**login, "connect": "scott/gardenia"})
    assert "gardenia" not in json.dumps(made) and made["username"] == "scott"


def test_no_setting_is_lost_to_another_of_its_name() -> None:
    made = _settings({1: {"a": "b"}, "1": {"a": "c"}})
    assert [block["a"] for block in made.values()] == ["b", "c"]
    made = _settings({"tokens": {_HEX: "reader", "entry_1": "writer"}})
    assert len(made["tokens"]) == 2


@pytest.mark.parametrize(
    "setting",
    [
        {"oauth": {"token_url": "https://library.example/t"}},
        {"api": {"token_endpoint": "https://library.example/t"}},
        {"auth": {"url": "https://library.example/oauth"}},
        {"auth": {"host": "library.example", "port": 8443}},
        {"credentials": {"host": "library.example:8443"}},
        {"connection_url": "postgresql://library.example/loans"},
    ],
)
def test_an_address_without_a_sign_in_stays(setting: Dict[str, Any]) -> None:
    report = ImportReport()
    assert connection_settings(setting, report) == setting
    assert report.required_defaults == []


@pytest.mark.parametrize(
    "setting",
    [
        {"oauth": {"token_url": "https://library.example/t?client=gardenia"}},
        {"token_uri": "https://library.example/t"},
        {"connection_url": f"postgresql://reader:{_FAKE}@library.example/loans"},
    ],
)
def test_the_report_agrees_with_apply_about_an_address(setting: Dict[str, Any]) -> None:
    report = ImportReport()
    made = connection_settings(setting, report)
    with pytest.raises(EnvTemplateError):
        check_host_templates(made)
    (said,) = report.required_defaults
    assert "fills no credential in inside a URL or a host" in said and ", set " not in said


def test_a_setting_that_is_no_credential_stays() -> None:
    settings = {
        "host": "db.library.example",
        "port": 5432,
        "user": "reader",
        "start_date": "2026-01-01",
        "ssl": True,
        "note": "",
        "url": "https://library.example/api?page=2",
        "replication_key": "SystemModstamp",
        "streams": {"loans": {"key_properties": ["Id"], "max_tokens": 10, "author": "Ada"}},
        "s3": {"key_prefix": "raw/", "port": 9000},
        "options": [{"key": "region", "value": "eu"}],
        "auth": {"auth_type": "oauth2"},
        "tables": ["loans", "members"],
        "password": None,
    }
    assert _settings(settings) == settings
    assert _settings(None) == {} == _settings("text")


def test_no_two_settings_share_a_variable() -> None:
    made = _settings(
        {
            "tunnel": {"password": _FAKE},
            "tunnel_password": f"{_FAKE}2",
            "tunnel.password": f"{_FAKE}3",
            "pwd": f"{_FAKE}4",
        }
    )
    assert made == {
        "tunnel": {"password": "{{ env.TUNNEL_PASSWORD }}"},
        "tunnel_password": "{{ env.TUNNEL_PASSWORD_2 }}",
        "tunnel.password": "{{ env.TUNNEL_PASSWORD_3 }}",
        "pwd": "{{ env.PWD_SECRET }}",  # PWD is the shell's working folder
    }


def test_a_setting_only_its_key_makes_doubtful_has_an_ordinary_variable() -> None:
    """``fluid apply`` fills an ordinary variable in anywhere, and a credential's only at a sign-in."""
    settings = {"keyspace": "loans", "key_file_location": "/keys/a.json", "key_prefix": "raw/"}
    made = _settings(settings)
    assert made == {name: f"{{{{ env.{name.upper()} }}}}" for name in settings}
    contract = {"builds": [{"properties": {"source": {"kind": "x", "connection": made}}}]}
    assert credential_variables_elsewhere(contract) == []


def test_a_word_that_is_also_the_password_stays_where_it_is_none() -> None:
    names = ("host", "user", "password", "db")
    settings = {name: "postgres" for name in names}
    assert _settings(settings) == {**settings, "password": "{{ env.PASSWORD }}"}


def test_a_reference_that_is_there_stays_and_keeps_its_name() -> None:
    settings = {
        "password": "{{ env.TUNNEL_PASSWORD }}",
        "url": "https://{{ env.LIBRARY_HOST }}/api",
        "tunnel": {"password": _FAKE},
    }
    assert _settings(settings) == {
        **settings,
        "tunnel": {"password": "{{ env.TUNNEL_PASSWORD_2 }}"},
    }


def test_a_runner_gets_the_credential_back(monkeypatch: pytest.MonkeyPatch) -> None:
    config = {"password": f"{_FAKE}2", "tunnel": {"password": _FAKE}}
    source = {"kind": "postgres", "connection": _settings(config)}
    check_host_templates(source)
    monkeypatch.setenv("PASSWORD", f"{_FAKE}2")
    monkeypatch.setenv("TUNNEL_PASSWORD", _FAKE)
    assert resolve_source(source)["connection"] == config


def test_the_report_says_that_a_password_in_a_url_has_to_move() -> None:
    report = ImportReport()
    made = connection_settings({"dsn": f"postgresql://u:{_FAKE}@db.example/loans"}, report)
    (said,) = report.required_defaults
    assert "source.connection.dsn" in said and "a setting of its own" in said
    with pytest.raises(EnvTemplateError, match="DSN_PASSWORD"):
        check_host_templates(made)
    report = ImportReport()
    connection_settings({"options": f"host=library.example password={_FAKE}"}, report)
    assert "move it there" in report.required_defaults[0]
