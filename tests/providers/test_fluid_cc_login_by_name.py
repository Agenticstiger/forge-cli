# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The Command Center gets no login from a contract: the name of the variable that holds one, a mask
for one written into the contract, and everything else as before."""

from __future__ import annotations

import copy
import json
import logging
from typing import Any, Dict

import pytest
import yaml

from fluid_build.build_runners.catalog_registrars._provider_adapter import ProviderBackedRegistrar
from fluid_build.cli._apply_cc_report import _contract_facts
from fluid_build.cli._common import resolve_contract_env_templates
from fluid_build.providers.catalogs.fluid_cc import provider
from fluid_build.providers.catalogs.fluid_cc.sent_contract import Withheld, without_logins

from .test_fluid_cc_publish_lineage import (  # noqa: F401 - cc is a fixture
    API_KEY,
    ORG_A,
    SYNC_PATH,
    _document,
    _publish,
    cc,
)

_FILLED = "gardenia9"
_WRITTEN = "begonia-44-written"
_URL = f"postgresql://reader:{_FILLED}@db.library.example/loans"
_MASK = "***REDACTED***"


_CONNECTIONS = [
    (
        "connection_string",
        "mongodb+srv://reader:{{ env.LIBRARY_ENTRY }}@c.library.example/?retryWrites=true&w=majority",
    ),
    (
        "connection_string",
        "mongodb://reader:{{ env.LIBRARY_ENTRY }}@db.library.example:27017/?authSource=admin&replicaSet=rs0",
    ),
    (
        "connection_string",
        "Server=tcp:db.library.example,1433;Database=d;User ID=r;Password={{ env.LIBRARY_ENTRY }};"
        "Encrypt=True;Connection Timeout=30;",
    ),
    (
        "sasl.jaas.config",
        "org.apache.kafka.common.security.plain.PlainLoginModule required "
        'username="r" password="{{ env.LIBRARY_ENTRY }}";',
    ),
]


def _contract(**connection: Any) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "library.loans",
        "name": "Loans",
        "description": "Loans of the library.",
        "metadata": {
            "layer": "Gold",
            "owner": {"team": "library", "email": "desk@library.example"},
        },
        "builds": [
            {
                "id": "load",
                "pattern": "acquisition",
                "engine": "dlt",
                "properties": {"source": {"kind": "postgres", "connection": connection}},
            }
        ],
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {
                    "platform": "snowflake",
                    "format": "snowflake_table",
                    "location": {
                        "database": "{{ env.LIBRARY_DB }}",
                        "schema": "PUBLIC",
                        "table": "LOANS",
                    },
                },
                "contract": {
                    "schema": [
                        {"name": "loan_id", "type": "integer"},
                        {"name": "token", "type": "string"},
                    ]
                },
            }
        ],
    }


@pytest.fixture(autouse=True)
def variables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(provider, "_SAID", set())
    monkeypatch.setenv("DATABASE_URL", _URL)
    monkeypatch.setenv("LIBRARY_DB", "library_prod")
    monkeypatch.setenv("LIBRARY_HOST", "db.library.example")
    monkeypatch.setenv("LIBRARY_ENTRY", _FILLED)
    monkeypatch.setenv("LIBRARY_READER", "reader")


def _connection(contract: Dict[str, Any]) -> Dict[str, Any]:
    return contract["builds"][0]["properties"]["source"]["connection"]


def _file(tmp_path: Any, contract: Dict[str, Any]) -> Any:
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    return path


def test_no_request_holds_a_login(cc, tmp_path, monkeypatch, capsys, caplog) -> None:  # noqa: F811
    contract = _contract(
        url="{{ env.DATABASE_URL }}", host="{{ env.LIBRARY_HOST }}", password=_WRITTEN
    )
    contract["description"] = f"Ask the desk for {_WRITTEN}."
    contract["metadata"]["tags"] = [f"old-{_WRITTEN}"]
    with caplog.at_level(logging.DEBUG):
        assert _publish(cc, monkeypatch, tmp_path, _file(tmp_path, contract)) == 0
    sent = json.dumps(cc.requests)
    for login in (_FILLED, _WRITTEN):
        assert login not in sent and login not in caplog.text

    (version,) = cc.versions
    (create,) = cc.calls("POST", "/api/v1/assets")
    assert create["body"]["contract_yaml"] == version["contract_yaml"]
    stored = yaml.safe_load(version["contract_yaml"])
    assert _connection(stored) == {
        "url": "{{ env.DATABASE_URL }}",
        "host": "db.library.example",
        "password": _MASK,
    }
    assert stored["exposes"][0]["binding"]["location"]["database"] == "library_prod"
    assert create["body"]["metadata"]["location"]["database"] == "library_prod"
    assert create["body"]["metadata"]["fluid_contract_id"] == stored["id"] == "library.loans"

    said = [r.getMessage() for r in caplog.records if "gets no login" in r.getMessage()]
    assert len(said) == 1 and "\n" not in said[0]
    assert "{{ env.DATABASE_URL }} instead of the value" in said[0]
    assert "builds[0].properties.source.connection.password" in said[0]
    (result,) = _document(capsys)
    assert result["details"]["withheld"]["variables"] == ["DATABASE_URL"]


def test_a_contract_without_a_login_is_sent_as_before(
    cc, tmp_path, monkeypatch, capsys, caplog  # noqa: F811
) -> None:
    contract = _contract(host="{{ env.LIBRARY_HOST }}", password="{{ env.LIBRARY_PASSWORD }}")
    assert _publish(cc, monkeypatch, tmp_path, _file(tmp_path, contract)) == 0
    filled = resolve_contract_env_templates(copy.deepcopy(contract))
    assert cc.versions[0]["contract_yaml"] == yaml.safe_dump(filled, sort_keys=False)
    assert "gets no login" not in caplog.text
    assert "withheld" not in _document(capsys)[0]["details"]


def test_the_same_contract_is_one_version_and_apply_reports_its_hash(
    cc, tmp_path, monkeypatch, capsys  # noqa: F811
) -> None:
    contract = _contract(url="{{ env.DATABASE_URL }}", password=_WRITTEN)
    path = _file(tmp_path, contract)
    assert _publish(cc, monkeypatch, tmp_path, path) == 0
    assert _publish(cc, monkeypatch, tmp_path, path) == 0
    assert len(cc.versions) == 1
    facts = _contract_facts(resolve_contract_env_templates(copy.deepcopy(contract)))
    assert facts["contract_hash"] == cc.versions[0]["contract_hash"]


def test_a_dry_run_names_the_product_and_sends_nothing(
    cc, tmp_path, monkeypatch, capsys, caplog  # noqa: F811
) -> None:
    path = _file(tmp_path, _contract(url="{{ env.DATABASE_URL }}"))
    assert _publish(cc, monkeypatch, tmp_path, path, "--dry-run") == 0
    assert cc.requests == []
    shown = capsys.readouterr().out
    assert _FILLED not in shown and "{{ env.DATABASE_URL }}" in shown
    assert caplog.text.count("library.loans: The Command Center gets no login") == 1


def test_a_build_that_registers_its_product_sends_none_either(cc, caplog) -> None:  # noqa: F811
    contract = resolve_contract_env_templates(_contract(url="{{ env.DATABASE_URL }}"))
    registrar = ProviderBackedRegistrar(
        target="fluid-command-center",
        provider_name="fluid_cc",
        config={
            "endpoint": cc.url,
            "auth": {"type": "api_key", "api_key": API_KEY},
            "organization_id": ORG_A["id"],
        },
    )
    for expose in ("loans", "readers"):
        result = registrar.register("library.loans", expose, contract, {})
        assert result.succeeded, result.error
    assert caplog.text.count("gets no login") == 1
    assert cc.calls("POST", SYNC_PATH) and _FILLED not in json.dumps(cc.requests)


@pytest.mark.parametrize(
    ("written", "sent"),
    [
        ("{{ env.LIBRARY_ENTRY }}", "{{ env.LIBRARY_ENTRY }}"),
        (44712345, _MASK),
        (f"{{{{ env.LIBRARY_HOST }}}}{_WRITTEN}", _MASK),
    ],
    ids=["a variable", "a number", "a variable beside a written login"],
)
def test_a_password_goes_by_name_or_is_masked(written: Any, sent: Any) -> None:
    filled = resolve_contract_env_templates(_contract(password=written))
    held = Withheld()
    found = _connection(without_logins(filled, held))["password"]
    assert held and found == sent


@pytest.mark.parametrize(
    ("key", "written"),
    [
        ("url", "postgresql://reader:{{ env.LIBRARY_ENTRY }}@db.library.example/loans"),
        (
            "url",
            "postgresql://{{ env.LIBRARY_READER }}:{{ env.LIBRARY_ENTRY }}@db.library.example/x",
        ),
        (
            "dsn",
            "host={{ env.LIBRARY_HOST }} user=reader password={{ env.LIBRARY_ENTRY }} dbname=x",
        ),
        (
            "url",
            "jdbc:postgresql://{{ env.LIBRARY_HOST }}/x?user=r&password={{ env.LIBRARY_ENTRY }}",
        ),
        ("connection_string", "Server={{ env.LIBRARY_HOST }};Uid=r;Pwd={{ env.LIBRARY_ENTRY }};"),
        ("Authorization", "Bearer {{ env.LIBRARY_ENTRY }}"),
        ("api_token", "{{ env.LIBRARY_ENTRY }}"),
        ("db_pwd", "{{ env.LIBRARY_ENTRY }}"),
        ("Authorization", "Token token={{ env.LIBRARY_ENTRY }}"),
        ("credentials", "reader:{{ env.LIBRARY_ENTRY }}"),
        *_CONNECTIONS,
    ],
)
def test_a_text_whose_login_is_a_variable_goes_as_written(key: str, written: str) -> None:
    held = Withheld()
    filled = resolve_contract_env_templates(_contract(**{key: written}))
    assert _connection(without_logins(filled, held)) == {key: written}
    assert "LIBRARY_ENTRY" in held.variables and held.fields == []


def test_a_login_written_beside_variables_is_masked_in_its_place() -> None:
    url = f"postgresql://{{{{ env.LIBRARY_READER }}}}:{_WRITTEN}@{{{{ env.LIBRARY_HOST }}}}/loans"
    held = Withheld()
    sent = without_logins(resolve_contract_env_templates(_contract(url=url)), held)
    assert _connection(sent)["url"] == url.replace(_WRITTEN, _MASK)
    assert held.fields == ["builds[0].properties.source.connection.url"]


@pytest.mark.parametrize(
    "written",
    [
        f"Server={{{{ env.LIBRARY_HOST }}}};Uid=reader;Sid={_WRITTEN}",
        f"Server={{{{ env.LIBRARY_HOST }}}};{_WRITTEN} User ID=reader",
        f"https://hooks.library.example/{_WRITTEN}?to={{{{ env.LIBRARY_READER }}}}",
        f"use {{{{ env.LIBRARY_READER }}}} at https://hooks.library.example/{_WRITTEN}",
        f"host={{{{ env.LIBRARY_HOST }}}} password={{{{ env.PW | default('{_WRITTEN}') }}}}",
    ],
)
def test_a_written_login_under_another_name_is_masked_beside_a_variable(written: str) -> None:
    held = Withheld()
    filled = resolve_contract_env_templates(_contract(credentials=written))
    assert _connection(without_logins(filled, held)) == {"credentials": _MASK}
    assert held.fields == ["builds[0].properties.source.connection.credentials"]


@pytest.mark.parametrize(("key", "written"), _CONNECTIONS)
def test_a_connection_whose_password_is_never_filled_in_changes_nothing(
    key: str, written: str
) -> None:
    contract = _contract(**{key: written.replace("LIBRARY_ENTRY", "LIBRARY_PASSWORD")})
    filled = resolve_contract_env_templates(contract)
    assert without_logins(filled) is filled


@pytest.mark.parametrize("key", ["db_pwd", "dbPwd", "DB_PWD", "database.pwd", "sa_pwd"])
@pytest.mark.parametrize(
    "written", [_WRITTEN, [_WRITTEN], 44712345], ids=["text", "list", "number"]
)
def test_a_key_that_ends_in_pwd_names_a_login(key: str, written: Any) -> None:
    sent = _connection(without_logins(_contract(**{key: written})))
    assert sent == {key: [_MASK] if isinstance(written, list) else _MASK}


_NAMES = (
    "passcode",
    "access_key",
    "accessKey",
    "master_key",
    "encryption_key",
    "storage_key",
    "ssh_key",
    "sas",
    "signature",
    "sig",
    "cookie",
    "creds",
    "otp",
    "pin_code",
    "dsn",
)


@pytest.mark.parametrize("key", _NAMES)
@pytest.mark.parametrize("held", ["Zq8Lw3Xv7Nb2Rt5K", _WRITTEN], ids=["random", "words"])
def test_every_name_of_a_login_is_known(
    key: str, held: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    withheld = Withheld()
    assert _connection(without_logins(_contract(**{key: held}), withheld)) == {key: _MASK}
    assert withheld.fields == [f"builds[0].properties.source.connection.{key}"]

    monkeypatch.setenv("LIBRARY_ENTRY", held)
    withheld, written = Withheld(), {key: "{{ env.LIBRARY_ENTRY }}"}
    filled = resolve_contract_env_templates(_contract(**written))
    assert _connection(without_logins(filled, withheld)) == written
    assert withheld.variables == ["LIBRARY_ENTRY"] and withheld.fields == []


def test_a_dry_run_names_the_field_of_such_a_login(
    cc, tmp_path, monkeypatch, capsys, caplog  # noqa: F811
) -> None:
    path = _file(tmp_path, _contract(passcode=_WRITTEN))
    assert _publish(cc, monkeypatch, tmp_path, path, "--dry-run") == 0
    assert _WRITTEN not in capsys.readouterr().out
    assert "builds[0].properties.source.connection.passcode" in caplog.text


@pytest.mark.parametrize(
    ("written", "sent"),
    [
        ({"passcode": 44712345}, {"passcode": _MASK}),
        ({"access_keys": ["Zq8Lw3Xv7Nb2Rt5K"]}, {"access_keys": [_MASK]}),
        ({"passcodes": [_WRITTEN]}, {"passcodes": [_MASK]}),
        ({"access_key": {"value": _WRITTEN}}, {"access_key": {"value": _MASK}}),
        ({"cookies": {"sid": "Zq8Lw3Xv7Nb2Rt5K"}}, {"cookies": {"sid": _MASK}}),
        (
            {"options": [{"name": "passcode", "value": _WRITTEN}]},
            {"options": [{"name": "passcode", "value": _MASK}]},
        ),
    ],
    ids=["a number", "a list", "another list", "a block", "several", "an entry"],
)
def test_such_a_name_is_read_in_every_form(written: Dict[str, Any], sent: Dict[str, Any]) -> None:
    assert _connection(without_logins(_contract(**written))) == sent


@pytest.mark.parametrize(
    "connection",
    [
        {"key_file": "/run/keys/library.pem", "ssh_key": "~/.ssh/id_ed25519"},
        {"service_account_json": "keys/library-reader.json"},
        {"encryption_key": "alias/library", "master_key": "vault://kv/library"},
        {"encryption_key": "projects/p/locations/eu/keyRings/r/cryptoKeys/k"},
        {"encryption_key": "projects/p/locations/eu/keyRings/r/cryptoKeys/k/cryptoKeyVersions/3"},
        {"encryption_key": "arn:aws:kms:eu-west-1:111122223333:key/abc"},
        {"dsn": "host=db.library.example user=reader dbname=loans"},
        {"dsn": "postgresql://reader@db.library.example/loans"},
        {"dsn": "LibraryLoans", "cookies": "accept", "auth": "oauth2"},
        {"passcode": "${LIBRARY_PASSCODE}", "access_key_ref": "library/key"},
        {"passcode": "{{ secrets.library }}", "access_key": "{{ env.LIBRARY_ACCESS_KEY }}"},
        {"signature": "loans by branch", "signature_required": True, "token_limit": 4000},
        {"master_key": "loan_id", "columns": {"passcode": "string", "pin": "integer"}},
        {"cookie_consent": "consent given", "pin": 12},
        {"creds": {"username": "LibraryReader2026", "ref": "LibraryEntry2026"}},
        {"schemaSignature": f"sha256:{'a1b2c3d4' * 8}", "signature": f"sha256:{'0f' * 32}"},
        {"access_keys": ["library-reader", "library-writer"]},
    ],
    ids=str,
)
def test_a_name_with_such_a_word_and_no_login_changes_nothing(connection: Dict[str, Any]) -> None:
    withheld = Withheld()
    contract = _contract(**connection)
    assert without_logins(contract, withheld) is contract and not withheld


def test_a_written_login_is_not_taken_for_the_variable_that_holds_the_same() -> None:
    held = Withheld()
    contract = _contract(password=_FILLED, note="{{ env.LIBRARY_ENTRY }}")
    sent = _connection(without_logins(resolve_contract_env_templates(contract), held))
    assert sent == {"password": _MASK, "note": "{{ env.LIBRARY_ENTRY }}"}
    assert held.fields == ["builds[0].properties.source.connection.password"]


@pytest.mark.parametrize("entry", ["postgres", "library"])
@pytest.mark.parametrize("password", ["postgres", "{{ env.LIBRARY_ENTRY }}"])
def test_an_ordinary_word_as_a_password_hides_no_other_word(
    monkeypatch: pytest.MonkeyPatch, entry: str, password: str
) -> None:
    monkeypatch.setenv("LIBRARY_ENTRY", entry)
    contract = _contract(username="postgres", password=password)
    contract["description"] = "Loans of the library, from postgres."
    filled = resolve_contract_env_templates(copy.deepcopy(contract))
    sent = without_logins(filled)
    masked = password == "postgres"  # pragma: allowlist secret
    _connection(filled)["password"] = _MASK if masked else password
    assert sent == filled


def test_what_this_process_holds_decides_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    from fluid_build.observability import secret_redactor

    monkeypatch.setenv("LIBRARY_PASSWORD", "snowflake-44")
    monkeypatch.setattr(
        secret_redactor, "_known_secrets", {"snowflake", "library", "postgres", "snowflake-44"}
    )
    contract = _contract(username="postgres", host="{{ env.LIBRARY_HOST }}", pool="snowflake-44")
    filled = resolve_contract_env_templates(contract)
    assert without_logins(filled) is filled


@pytest.mark.parametrize(
    "text",
    [
        "The auth token: expires hourly.",
        "Session token: opaque id of the web session",
        "password: never stored here",
        "Bearer tokens are stored hashed",
        "token: hashed value",
        "select token = other from x",
    ],
)
def test_a_sentence_about_a_login_is_none(text: str) -> None:
    contract = _contract(host="db.library.example")
    contract["description"] = text
    contract["exposes"][0]["contract"]["schema"][1]["description"] = text
    assert without_logins(contract) is contract


@pytest.mark.parametrize(
    "reference",
    [
        "vault://kv/library",
        "${LIBRARY_PASSWORD}",
        "env://LIBRARY_PASSWORD",
        "projects/p/secrets/s/versions/latest",
        "{{ secrets.library }}",
        "{{ env.LIBRARY_PASSWORD }}",
    ],
)
def test_where_a_login_is_kept_is_none(reference: str) -> None:
    contract = _contract(password=reference, token=reference)
    assert without_logins(contract) is contract


def test_a_login_in_a_key_is_named_too() -> None:
    held = Withheld()
    contract = _contract(sources={_URL: "loans"})
    assert _FILLED not in yaml.safe_dump(without_logins(contract, held))
    assert held.fields and _FILLED not in held.message()


def test_what_a_variable_holds_is_masked_where_the_contract_repeats_it() -> None:
    contract = _contract(password="{{ env.LIBRARY_ENTRY }}")
    contract["description"] = f"At {{{{ env.LIBRARY_HOST }}}} the word is {_FILLED}."
    sent = without_logins(resolve_contract_env_templates(contract))
    assert _FILLED not in yaml.safe_dump(sent)
    assert sent["description"] == f"At {{{{ env.LIBRARY_HOST }}}} the word is {_MASK}."


def test_a_contract_with_nothing_to_hide_is_the_same_object() -> None:
    contract = resolve_contract_env_templates(_contract(host="{{ env.LIBRARY_HOST }}"))
    assert without_logins(contract) is contract


def test_the_contract_that_was_given_is_not_changed() -> None:
    filled = resolve_contract_env_templates(_contract(url="{{ env.DATABASE_URL }}"))
    before = copy.deepcopy(filled)
    without_logins(filled)
    assert filled == before


# -- a login that its place names, and its own key does not ---------------------------------

_LINK = "https://feed.library.example/loans"
_SHAPES = {
    "a parameter of a link": (
        lambda login: {"feed": f"{_LINK}?sslpassword={login}&page=2"},
        lambda sent: sent["feed"],
    ),
    "the user name of a link": (
        lambda login: {"feed": f"https://{login}@feed.library.example/loans"},
        lambda sent: sent["feed"],
    ),
    "a header in one text": (
        lambda login: {"headers": ["Accept: text/csv", f"X-Api-Key: {login}"]},
        lambda sent: sent["headers"][1],
    ),
    "a pair": (
        lambda login: {"options": [["region", "eu"], ["password", login]]},
        lambda sent: sent["options"][1][1],
    ),
    "a name and a value": (
        lambda login: {"options": [{"name": "password", "value": login}]},
        lambda sent: sent["options"][0]["value"],
    ),
    "a flag": (
        lambda login: {"args": ["--region", "eu", "--password", login]},
        lambda sent: sent["args"][3],
    ),
}
_LONG = "gardenia9begonia4tulip"


def _name_the_places(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LIBRARY_LONG", _LONG)
    monkeypatch.setenv("LIBRARY_PART", "a1")
    monkeypatch.setenv("LIBRARY_ASK", "?sslpassword=")
    monkeypatch.setenv("LIBRARY_HEADER", "X-Api-Key")
    monkeypatch.setenv("LIBRARY_NAME", "password")
    monkeypatch.setenv("LIBRARY_FLAG", "--password")


@pytest.mark.parametrize("shape", _SHAPES)
def test_a_login_its_place_names_goes_by_the_name_of_the_variable(
    shape: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LIBRARY_LONG", _LONG)
    written = _SHAPES[shape][0]("{{ env.LIBRARY_LONG }}")
    held = Withheld()
    sent = without_logins(resolve_contract_env_templates(_contract(**written)), held)
    assert _connection(sent) == written
    assert held.variables == ["LIBRARY_LONG"] and held.fields == []
    # What stands beside the login is sent filled in.
    assert sent["exposes"][0]["binding"]["location"]["database"] == "library_prod"


@pytest.mark.parametrize(
    "written",
    [
        {"headers": ["Authorization: Bearer {{ env.LIBRARY_LONG }}"]},
        {"headers": ["Cookie: sid={{ env.LIBRARY_LONG }}; Path=/"]},
        {"headers": ["Set-Cookie: sid={{ env.LIBRARY_LONG }}; Path=/; HttpOnly"]},
        {"note": "Authorization: Bearer {{ env.LIBRARY_LONG }}"},
        {"headers": ["{{ env.LIBRARY_HEADER }}: {{ env.LIBRARY_LONG }}"]},
        {"options": [["{{ env.LIBRARY_NAME }}", "{{ env.LIBRARY_LONG }}"]]},
        {"args": ["{{ env.LIBRARY_FLAG }}", "{{ env.LIBRARY_LONG }}"]},
        {"note": "Cookie: sid={{ env.LIBRARY_LONG }}"},
    ],
)
def test_what_stands_beside_the_variable_and_is_no_login_goes_as_written(
    written: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _name_the_places(monkeypatch)
    held = Withheld()
    sent = without_logins(resolve_contract_env_templates(_contract(**written)), held)
    # A name that a variable holds is no login: beside one it is sent filled in or by name.
    assert _LONG not in yaml.safe_dump(sent) and _MASK not in yaml.safe_dump(sent)
    assert "LIBRARY_LONG" in held.variables and held.fields == []


@pytest.mark.parametrize("shape", _SHAPES)
def test_a_login_its_place_names_is_masked_when_it_is_written(shape: str) -> None:
    build, read = _SHAPES[shape]
    held = Withheld()
    sent = without_logins(resolve_contract_env_templates(_contract(**build(_LONG))), held)
    assert _LONG not in yaml.safe_dump(sent) and _MASK in read(_connection(sent))
    assert held.variables == [] and len(held.fields) == 1
    assert held.fields[0].startswith("builds[0].properties.source.connection.")


@pytest.mark.parametrize(
    "written",
    [
        {"feed": f"{_LINK}{{{{ env.LIBRARY_ASK }}}}{_LONG}"},
        {"headers": [f"{{{{ env.LIBRARY_HEADER }}}}: {_LONG}"]},
        {"options": [["{{ env.LIBRARY_NAME }}", _LONG]]},
        {"args": ["{{ env.LIBRARY_FLAG }}", _LONG]},
        {"options": [["{{ env.LIBRARY_NAME }}", f"{{{{ env.LIBRARY_PART }}}}{_LONG}"]]},
        {
            "headers": [
                {"name": "{{ env.LIBRARY_HEADER }}", "value": f"{{{{ env.LIBRARY_PART }}}}{_LONG}"}
            ]
        },
        {"args": ["{{ env.LIBRARY_FLAG }}", f"{{{{ env.LIBRARY_PART }}}}{_LONG}"]},
        {"headers": [f"{{{{ env.LIBRARY_HEADER }}}}: {{{{ env.LIBRARY_PART }}}}{_LONG}"]},
        {"feed": f"https://{{{{ env.LIBRARY_PART }}}}{_LONG}77@feed.library.example/loans"},
        {"headers": [f"Cookie: sid={{{{ env.LIBRARY_PART }}}}; entry={_LONG}"]},
    ],
)
def test_a_written_login_that_a_variable_names_is_not_shown(
    written: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the filled-in text says that it is one: the author's would show it."""
    _name_the_places(monkeypatch)
    held = Withheld()
    sent = without_logins(resolve_contract_env_templates(_contract(**written)), held)
    assert _LONG not in yaml.safe_dump(sent) and held.fields


def test_both_logins_of_one_text_are_out() -> None:
    link = f"{_LINK}?sslpassword={{{{ env.LIBRARY_ENTRY }}}}&api_key={_LONG}"
    held = Withheld()
    sent = without_logins(resolve_contract_env_templates(_contract(feed=link)), held)
    assert _connection(sent)["feed"] == link.replace(_LONG, _MASK)
    assert held.variables == ["LIBRARY_ENTRY"] and len(held.fields) == 1


def test_what_only_looks_like_such_a_place_is_sent_as_it_is() -> None:
    contract = resolve_contract_env_templates(
        _contract(
            feed=f"{_LINK}?key=opening-hours&page=2",
            headers=["Accept: text/csv"],
            options=[["pass", "Passed"], ["region", "eu"]],
            args=["--password-file", "/run/entry", "--no-password", "--region", "eu"],
            unique_keys=[["token", "region"]],
        )
    )
    held = Withheld()
    assert without_logins(contract, held) is contract and not held
