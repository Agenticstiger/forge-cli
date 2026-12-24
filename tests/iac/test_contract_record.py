# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The contract a module writes beside a table is the one its author wrote, masked.

A Glue table holds the contract in its ``fluid_contract`` parameter, a Snowflake table in its
comment. Whoever may read the table's entry reads it.
"""

from __future__ import annotations

import copy
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, Iterator, List

import pytest
import yaml

from fluid_build._contract_loader import resolve_contract_env_templates
from fluid_build.cli import build_parser
from fluid_build.cli._apply_opentofu_engine import _load_contract
from fluid_build.cli._common import resolve_env_templates_in_contract
from fluid_build.cli._verify_athena import _contract_record_dimension
from fluid_build.engine import _isolated_environment
from fluid_build.iac.contract_record import contract_record_yaml, record_holds_more
from fluid_build.iac.providers.aws import AwsIacPlugin, _recorded_product_id
from fluid_build.iac.providers.snowflake import SnowflakeIacPlugin
from fluid_build.iac.providers.snowflake_ownership import product_of
from fluid_build.observability import secret_redactor
from fluid_build.util import env_templates

pytestmark = pytest.mark.unit

LOG = logging.getLogger("test.contract_record")
ROOT = Path(__file__).resolve().parents[2]
PASSWORD = "plum-orchard-4471"  # pragma: allowlist secret
#: Longer than a line YAML writes, so it is folded there.
SENTENCE = "the old oak behind the third greenhouse " * 3 + "keeps the key"

BINDINGS = {
    "glue": {
        "platform": "aws",
        "format": "parquet",
        "location": {
            "database": "raw",
            "table": "readings",
            "bucket": "garden-readings",
            "path": "raw/readings/",
            "region": "eu-central-1",
        },
    },
    "glue-iceberg": {
        "platform": "aws",
        "format": "iceberg",
        "location": {
            "database": "raw",
            "table": "readings",
            "bucket": "garden-readings",
            "path": "raw/readings/",
            "region": "eu-central-1",
        },
    },
    "snowflake": {
        "platform": "snowflake",
        "format": "snowflake_table",
        "location": {"database": "GARDEN", "schema": "RAW", "table": "READINGS"},
    },
}
TARGETS = pytest.mark.parametrize("target", sorted(BINDINGS))


@pytest.fixture(autouse=True)
def _nothing_filled_yet() -> Iterator[None]:
    before = dict(env_templates._FILLED)
    env_templates._FILLED.clear()
    yield
    env_templates._FILLED.clear()
    env_templates._FILLED.update(before)


def _contract(target: str, connection: Any = None, **fields: Any) -> Dict[str, Any]:
    properties: Dict[str, Any] = {"sql": "SELECT 1"}
    if connection is not None:
        properties["connection"] = connection
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "garden.readings",
        "name": "Readings",
        "domain": "garden",
        "metadata": {"layer": "Gold", "owner": {"team": "garden"}},
        "builds": [
            {
                "id": "load",
                "pattern": "embedded-logic",
                "engine": "sql",
                "properties": properties,
                "outputs": ["readings"],
            }
        ],
        "exposes": [
            {
                "exposeId": "readings",
                "kind": "table",
                "binding": copy.deepcopy(BINDINGS[target]),
                "contract": {"schema": [{"name": "bed_id", "type": "string"}]},
            }
        ],
        **fields,
    }


def _resources(target: str, contract: Dict[str, Any]) -> Dict[str, Any]:
    plugin = SnowflakeIacPlugin() if target == "snowflake" else AwsIacPlugin()
    return plugin.emit(contract, [])


def _record(target: str, contract: Dict[str, Any]) -> str:
    """The recorded contract, as the module of ``target`` writes it."""
    resources = _resources(target, contract)
    if target == "snowflake":
        (table,) = resources["snowflake_table"].values()
        return table["comment"].split("```yaml\n", 1)[1].rsplit("\n```", 1)[0]
    (table,) = resources["aws_glue_catalog_table"].values()
    return table["parameters"]["fluid_contract"]


@TARGETS
@pytest.mark.parametrize(
    "name", ["DATABASE_URL", "PG_DSN", "SOURCE_LOGIN", "WAREHOUSE_CONNECTION", "PG_PASSWORD"]
)
@pytest.mark.parametrize("value", [f"postgres://reader:{PASSWORD}@db.garden.test/raw", PASSWORD])
def test_a_filled_in_variable_is_recorded_as_its_placeholder(
    target: str, name: str, value: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(name, value)
    placeholder = "{{ env.%s }}" % name
    contract = resolve_env_templates_in_contract(_contract(target, {"source": placeholder}))

    assert PASSWORD not in json.dumps(_resources(target, contract))
    recorded = yaml.safe_load(_record(target, contract))
    assert recorded["builds"][0]["properties"]["connection"] == {"source": placeholder}


@TARGETS
def test_a_variable_inside_a_text_is_recorded_as_its_placeholder(
    target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SOURCE_HOST", "db.garden.test")
    written = "jdbc:postgresql://{{ env.SOURCE_HOST }}/raw"
    contract = resolve_env_templates_in_contract(_contract(target, {"source": written}))

    recorded = yaml.safe_load(_record(target, contract))
    assert recorded["builds"][0]["properties"]["connection"] == {"source": written}


@TARGETS
def test_a_placeholder_under_a_credential_key_stays(
    target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SOURCE_LOGIN", PASSWORD)
    contract = resolve_env_templates_in_contract(
        _contract(target, {"password": "{{ env.SOURCE_LOGIN }}"})
    )

    assert PASSWORD not in json.dumps(_resources(target, contract))
    recorded = yaml.safe_load(_record(target, contract))
    # The comment as a whole is masked once more, by its text: ``password:`` hides what follows.
    shown = "***REDACTED***" if target == "snowflake" else "{{ env.SOURCE_LOGIN }}"
    assert recorded["builds"][0]["properties"]["connection"] == {"password": shown}


@TARGETS
@pytest.mark.parametrize(
    "connection",
    [
        {"password": PASSWORD},
        {"password": PASSWORD, "note": f"ask for {PASSWORD}"},
        {"url": f"postgres://reader:{PASSWORD}@db.garden.test/raw"},
        {"options": [{"client_secret": PASSWORD}]},
        {"passwords": [PASSWORD]},
        {"db_pwd": PASSWORD},
    ],
    ids=["password", "elsewhere", "url", "nested", "list", "pwd"],
)
def test_a_credential_in_the_contract_is_masked(target: str, connection: Any) -> None:
    contract = _contract(target, connection)

    assert PASSWORD not in json.dumps(_resources(target, contract))
    recorded = yaml.safe_load(_record(target, contract))
    assert recorded["id"] == "garden.readings"
    assert recorded["exposes"] == contract["exposes"]


@TARGETS
def test_a_credential_that_yaml_folds_over_lines_is_masked(target: str) -> None:
    record = _record(target, _contract(target, {"password": SENTENCE, "note": SENTENCE}))
    assert "greenhouse" not in record


@TARGETS
def test_the_owner_of_a_table_is_read_from_its_record(
    target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRODUCT", "garden.readings")
    contract = resolve_env_templates_in_contract(
        _contract(target, {"password": PASSWORD}, id="{{ env.PRODUCT }}")
    )

    if target == "snowflake":
        (table,) = _resources(target, contract)["snowflake_table"].values()
        assert product_of(table["comment"]) == "garden.readings"
    assert _recorded_product_id(_record(target, contract)) == "garden.readings"


def _shipped() -> List[Path]:
    found = [
        path
        for folder in ("fluid_build", "examples")
        for path in sorted((ROOT / folder).rglob("*.fluid.yaml"))
    ]
    assert len(found) > 20
    return found


@pytest.mark.parametrize("path", _shipped(), ids=lambda p: str(p.relative_to(ROOT)))
@pytest.mark.parametrize("sort_keys", [True, False])
def test_a_contract_with_nothing_to_hide_is_recorded_byte_for_byte(
    path: Path, sort_keys: bool
) -> None:
    contract = yaml.safe_load(path.read_text("utf-8"))
    if not isinstance(contract, dict):
        pytest.skip("not one contract")
    assert contract_record_yaml(contract, sort_keys=sort_keys) == yaml.safe_dump(
        contract, sort_keys=sort_keys
    )


def test_a_part_the_contract_repeats_is_written_once_as_before() -> None:
    shared = [{"name": "bed_id", "type": "string"}]
    contract = {"id": "garden.readings", "a": shared, "b": shared}
    written = contract_record_yaml(contract, sort_keys=False)
    assert written == yaml.safe_dump(contract, sort_keys=False)
    assert "*id001" in written


@pytest.mark.parametrize(
    "written",
    [
        "postgresql://reader:{{ env.PGPASSWORD }}@db.garden.test/raw",
        "postgresql://{{ env.PGUSER }}:{{ env.PGPASSWORD }}@{{ env.PGHOST }}/raw",
        "{{ env.PGPASSWORD }}",
    ],
)
def test_a_placeholder_for_a_password_is_not_a_password(
    written: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("PGUSER", "PGPASSWORD", "PGHOST"):
        monkeypatch.setenv(name, PASSWORD)
    author = _contract("glue", {"source": written, "password": "{{ env.PGPASSWORD }}"})
    recorded = _record("glue", resolve_env_templates_in_contract(copy.deepcopy(author)))

    connection = yaml.safe_load(recorded)["builds"][0]["properties"]["connection"]
    assert connection == {"source": written, "password": "{{ env.PGPASSWORD }}"}
    assert not record_holds_more(recorded, author)


@pytest.mark.parametrize(
    "key,written",
    [
        ("password", "{{env.PREFIX}}%s{{env.SUFFIX}}"),
        ("password", "{{ env.PREFIX }}%s"),
        ("source", "{{env.SCHEME}}://reader:%s@{{env.HOST}}"),  # pragma: allowlist secret
        ("source", "{{ env.PREFIX }}password=%s"),
        ("source", "{{ env.PREFIX }}Bearer %s"),
    ],
)
def test_a_credential_between_placeholders_is_masked(
    key: str, written: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in {"PREFIX": "a", "SUFFIX": "b", "SCHEME": "postgres", "HOST": "h"}.items():
        monkeypatch.setenv(name, value)
    contract = _contract("glue", {key: written % PASSWORD})
    assert PASSWORD not in _record("glue", resolve_env_templates_in_contract(contract))


@pytest.mark.parametrize(
    "written",
    [
        "{{ env.DB_LOGIN:-%s }}",
        "{{env.DB_LOGIN|default('%s')}}",
        "{{ secrets.DB:%s }}",
    ],
)
def test_a_default_inside_a_placeholder_is_masked(written: str) -> None:
    assert PASSWORD not in _record("glue", _contract("glue", {"password": written % PASSWORD}))


@pytest.mark.parametrize("key", ["vaultKeyring", "arn", "keyArn"])
def test_a_credential_that_a_reference_repeats_is_masked_elsewhere(key: str) -> None:
    contract = _contract("glue", {"password": PASSWORD, key: PASSWORD, "note": f"ask {PASSWORD}"})
    connection = yaml.safe_load(_record("glue", contract))["builds"][0]["properties"]["connection"]
    hidden = "***REDACTED***"
    assert connection == {"password": hidden, key: hidden, "note": f"ask {hidden}"}


@pytest.mark.parametrize(
    "connection",
    [
        {"secretKeyring": "garden.keys"},  # pragma: allowlist secret
        {
            "maskKeySecretArn": "arn:aws:secretsmanager:eu-central-1:000000000000:secret:beds"  # pragma: allowlist secret
        },
        {"source": "arn:aws:secretsmanager:eu-central-1:000000000000:secret:beds-a1B2c3"},
        {"auth": "none"},
        {"auth": "msk-iam", "note": "the brokers sign in with msk-iam"},
        {"authentication": "oauth"},
        {"first_pass": 1, "num_pass": 3},
        {"auth_mode": "oauth", "password_file": "/run/beds"},
        {"minPasswordLength": 12, "max_tokens": 4096, "port": 5432},
        {"author": "Ann", "note": "Ann waters the beds"},
        {"parameters": [{"name": "region", "value": "eu-central-1"}]},
        {"columns": [{"name": "password", "type": "string", "default": "unset"}]},
    ],
)
def test_a_field_that_only_names_a_secret_is_recorded_as_it_is(connection: Any) -> None:
    contract = _contract("glue", connection)
    recorded = contract_record_yaml(contract, sort_keys=False)
    assert recorded == yaml.safe_dump(contract, sort_keys=False)
    assert not record_holds_more(recorded, contract)


@pytest.mark.parametrize(
    "connection",
    [
        {"password": 44712290},
        {"token": 44712290},
        {"api_key": 44712290},
        {"password": {"value": "44712290"}},
        {"secret": {"value": 44712290}},
        {"password": ["44712290"]},
        {"env": [{"name": "DB_PASSWORD", "value": "44712290"}]},
    ],
)
def test_a_password_of_any_type_is_masked(connection: Any) -> None:
    assert "44712290" not in _record("glue", _contract("glue", connection))


def test_a_credential_under_authentication_is_masked_wherever_it_stands() -> None:
    contract = _contract("glue", {"authentication": PASSWORD, "note": f"ask {PASSWORD}"})
    assert PASSWORD not in _record("glue", contract)


def test_the_vars_of_a_build_whose_engine_is_a_variable_are_recorded_as_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BUILD_ENGINE", "dbt")
    monkeypatch.setenv("SOURCE_LOGIN", PASSWORD)
    written = _contract("glue")
    written["builds"][0]["engine"] = "{{ env.BUILD_ENGINE }}"
    written["builds"][0]["properties"]["vars"] = {"source": "{{ env.SOURCE_LOGIN }}"}
    contract = resolve_env_templates_in_contract(copy.deepcopy(written))

    assert contract["builds"][0]["properties"]["vars"] == {"source": PASSWORD}
    assert yaml.safe_load(_record("glue", contract))["builds"] == written["builds"]


def test_a_contract_without_an_id_is_recorded_as_written(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SOURCE_LOGIN", PASSWORD)
    written = {"name": "Readings", "source": "{{ env.SOURCE_LOGIN }}"}
    contract = resolve_env_templates_in_contract(dict(written))
    assert yaml.safe_load(contract_record_yaml(contract, sort_keys=False)) == written


def test_the_order_of_the_fields_does_not_change_the_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("SOURCE_REGION", "DR_REGION"):
        monkeypatch.setenv(name, "eu-central-1")
    written = {"id": "p", "z": "{{ env.SOURCE_REGION }}", "a": "{{ env.DR_REGION }}"}
    written["region"] = "eu-central-1"
    records = set()
    for order in (list(written), sorted(written), sorted(written, reverse=True)):
        env_templates._FILLED.clear()
        contract = resolve_env_templates_in_contract({key: written[key] for key in order})
        records.add(contract_record_yaml(contract, sort_keys=True))
    assert len(records) == 1


#: A credential in a mapping or an entry, which the key above it or beside it names.
IN_A_MAPPING = {
    "a mapping of passwords": {"passwords": {"admin": PASSWORD}},
    "of a plain word": {"passwords": {"admin": "plumorchard"}},
    "by a user": {"passwords": {"etl_user": PASSWORD, "user": PASSWORD, "stage": PASSWORD}},
    "of an app": {"passwds": {"app_id": PASSWORD}, "passphrases": {"admin_host": PASSWORD}},
    "a mapping of tokens": {"tokens": {"prod": PASSWORD, "stage": PASSWORD, "region": PASSWORD}},
    "a mapping of secrets": {"secrets": {"beds": PASSWORD, "env": PASSWORD}},
    "a mapping of keys": {"apiKeys": {"prod_env": PASSWORD}, "apikeys": {"prod": PASSWORD}},
    "a mapping under password": {"password": {"raw": PASSWORD}},
    "a mapping under token": {"token": {"current": PASSWORD, "previous": PASSWORD}},
    "a word as the value": {"password": {"value": "plumorchard"}, "token": {"text": PASSWORD}},
    "an address as the value": {
        "secret": {"value": f"https://api.garden.test/hook/{PASSWORD}"},
        "passwords": {"value": f"https://api.garden.test/hook/{PASSWORD}"},
    },
    "an entry of one word": {
        "env": [{"name": name, "value": "plumorchard"} for name in ("token", "TOKEN", "secret")]
    },
    "an entry called pwd": {
        "env": [{"key": key, "value": "plumorchard"} for key in ("pwd", "passwd", "passphrase")]
    },
    "from one to the other": {
        "passwords": {"source": "Winter!4471plum-orchard-4471", "owner": PASSWORD}
    },
    "by a settings word": {
        "tokens": {"provider": "Zq8vN2mK4pL7wR1t"},  # pragma: allowlist secret
        "api_keys": {"project": "Zq8vN2mK4pL7wR1t"},  # pragma: allowlist secret
        "secret": {"source": "Zq8vN2mK4pL7wR1t"},  # pragma: allowlist secret
    },
    "one for each place": {"password": {"prod": PASSWORD}, "client_secret": {"test": PASSWORD}},
    "two mappings deep": {"passwords": {"prod": {"admin": PASSWORD}}},
    "a list in a mapping": {"api_keys": {"prod": [PASSWORD]}},
    "an entry with key": {"env": [{"key": "DB_PASSWORD", "value": PASSWORD}]},
    "an entry with name": {"env": [{"name": "DB_PASSWORD", "value": PASSWORD}]},
    "an entry of a variable": {
        "env": [{"name": "FLUID_ENCRYPTION_KEY", "value": "Zq8vN2mK4pL7wR1t"}]
    },
    "an entry in capitals": {"env": [{"Name": "DB_PASSWORD", "Value": PASSWORD}]},
    "an entry of several": {"env": [{"name": "API_TOKENS", "values": [PASSWORD]}]},
    "an entry in lower case": {"env": [{"value": PASSWORD, "key": "db.password"}]},
    "an entry of a plain word": {"env": [{"key": "DB_PASSWORD", "value": "plumorchard"}]},
    "a number": {"passwords": {"admin": 44712290}},
    "a number as text": {"passwords": {"admin": "44712290"}, "password": {"raw": "44712290"}},
    "a random author": {"author": "Zq8vN2mK4pL7wR1t"},  # pragma: allowlist secret
    "a random provider": {"auth_provider": "Zq8vN2mK4pL7wR1t"},  # pragma: allowlist secret
}
#: The same shapes with nothing to hide: where a credential is kept, or how much of something.
NOT_IN_A_MAPPING = [
    {"password": {"secretRef": {"name": "beds", "key": "pw"}}},
    {"password": {"valueFrom": {"secretKeyRef": {"name": "beds", "key": "pw"}}}},
    {"password": {"policy": "strong", "max_age_seconds": 86400, "env": "DB_LOGIN2"}},
    {"secret": {"name": "GardenDbPassword2024", "key": "dbPassword2024x"}},
    {"passwords": {"provider": "vault", "policy": "strong-2", "source": "kv/garden"}},
    {"password": {"description": "The hash", "method": "SHA256", "dataType": "string"}},
    {"secret": {"name": "beds", "path": "kv/garden", "provider": "vault", "version": "3"}},
    {"secret": {"project": "garden-test", "version": "latest"}},
    {"secret": {"namespace": "garden-prod2", "vault": "beds2", "mount": "kv2", "field": "pw"}},
    {"secrets": {"beds": "vault://kv/garden/beds", "manager": "aws2", "prefix": "garden2"}},
    {"secrets": {"beds": "garden-secret", "manager": "aws", "region": "eu-central-1"}},
    {"tokens": {"algorithm": "RS256", "region": "eu-central-1"}},
    {"secrets": {"beds": "arn:aws:secretsmanager:eu-central-1:000000000000:secret:beds"}},
    {"tokens": {"prompt": 4000, "completion": 12000, "model": "beds-4", "unit": "word"}},
    {"token": {"type": "bearer", "audience": "garden2", "ttl": "3600s", "lifetime": "1h"}},
    {"api_keys": {"owner": "garden2", "rate_per_hour": 4000}},
    {"env": [{"key": "REGION", "value": "eu-central-1"}, {"name": "beds", "value": "twelve"}]},
    {"columns": [{"key": "token", "value": "event_date"}]},
    {"env": [{"name": "SECRET_NAME", "value": "beds2"}, {"name": "SORT_KEY", "value": "bed2"}]},
    {
        "env": [
            {"name": "S3_KEY", "value": "raw/readings/2024"},
            {"name": "HASH_KEY", "value": "b2"},
        ]
    },
    {"passwords": {"admin": "{{ secrets.ADMIN }}"}},
    {"auth": {"mode": "jwt", "issuer": "https://garden.test", "audience": "beds"}},
]


@TARGETS
@pytest.mark.parametrize("shape", IN_A_MAPPING.values(), ids=IN_A_MAPPING)
def test_a_credential_in_a_mapping_is_masked(target: str, shape: Any) -> None:
    contract = _contract(target, shape)
    module = json.dumps(_resources(target, contract))
    assert PASSWORD not in module
    for value in ("44712290", "plumorchard", "Zq8vN2mK4pL7wR1t"):
        assert value not in module
    old = yaml.safe_dump(contract, sort_keys=False)
    assert record_holds_more(old, contract)
    assert not record_holds_more(contract_record_yaml(contract, sort_keys=False), contract)


@TARGETS
def test_a_credential_in_a_mapping_is_masked_wherever_it_stands(target: str) -> None:
    contract = _contract(target, {"passwords": {"admin": PASSWORD}, "note": f"ask {PASSWORD}"})
    assert PASSWORD not in json.dumps(_resources(target, contract))


@pytest.mark.parametrize("shape", NOT_IN_A_MAPPING, ids=str)
def test_a_mapping_that_holds_no_credential_is_recorded_as_it_is(shape: Any) -> None:
    contract = _contract("glue", shape)
    recorded = contract_record_yaml(contract, sort_keys=False)
    assert recorded == yaml.safe_dump(contract, sort_keys=False)
    assert not record_holds_more(recorded, contract)


class TestAValueTheEnvironmentHolds:
    """The record is the same on every machine, but for a credential no word looks like."""

    @pytest.fixture(autouse=True)
    def _known(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(secret_redactor, "_known_secret_set", set())
        monkeypatch.setattr(secret_redactor, "_known_secrets", ())

    @TARGETS
    def test_a_short_one_changes_nothing(self, target: str) -> None:
        contract = _contract(target, {"path": "test/raw"}, description="A test of the beds")
        before = _resources(target, contract)
        secret_redactor.register_secret("test", credential_key=True)
        assert _resources(target, contract) == before

    @TARGETS
    def test_a_long_one_is_masked(self, target: str) -> None:
        secret_redactor.register_secret(PASSWORD)
        contract = _contract(target, {"note": PASSWORD})
        assert PASSWORD not in json.dumps(_resources(target, contract))

    @TARGETS
    def test_a_short_one_inside_a_long_one_leaves_nothing_of_it(self, target: str) -> None:
        connection = {
            "password": "ab12",  # pragma: allowlist secret
            "api_key": "Zq7-ab12-Plumorchard",  # pragma: allowlist secret
            "note": "",
        }  # pragma: allowlist secret
        connection["note"] = f"use {connection['api_key']} here"
        assert "umorchard" not in json.dumps(_resources(target, _contract(target, connection)))

    @TARGETS
    def test_a_short_one_of_the_contract_itself_is_masked(self, target: str) -> None:
        contract = _contract(target, {"password": "x9q4", "note": "ask x9q4, not x9q40"})
        recorded = yaml.safe_load(_record(target, contract))
        connection = recorded["builds"][0]["properties"]["connection"]
        assert connection["note"] == "ask ***REDACTED***, not x9q40"


class TestAsWritten:
    def _filled(self, contract: Any, monkeypatch: pytest.MonkeyPatch, **env: str) -> Any:
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        return resolve_env_templates_in_contract(contract)

    def test_a_contract_with_no_variable_is_returned_as_it_is(self) -> None:
        contract = resolve_env_templates_in_contract({"id": "p", "a": ["b"]})
        assert env_templates.as_written(contract) is contract

    def test_a_short_value_is_put_back_in_its_own_field_only(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        written = {"id": "p", "stage": "{{ env.STAGE }}", "word": "dev"}
        assert env_templates.as_written(self._filled(written, monkeypatch, STAGE="dev")) == written

    def test_a_value_whose_field_moved_is_put_back(self, monkeypatch: pytest.MonkeyPatch) -> None:
        got = self._filled({"id": "p", "a": [{"x": "{{ env.STAGE }}"}]}, monkeypatch, STAGE="dev")
        moved = {"id": "p", "b": got["a"][0]["x"]}
        assert env_templates.as_written(moved) == {"id": "p", "b": "{{ env.STAGE }}"}

    def test_a_short_value_whose_field_moved_among_others_is_put_back(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        written = {"id": "p", "a": "{{ env.PIN }}", "l": [{"x": "one"}, {"x": "{{ env.PIN }}"}]}
        got = self._filled(written, monkeypatch, PIN="4471x")
        del got["l"][0]
        assert "4471x" not in json.dumps(env_templates.as_written(got))

    def test_a_contract_rendered_in_two_steps_is_put_back_to_the_first(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        written = {"id": "p", "a": "{{ env.LOGIN }}", "b": "{{ env.LOGIN }}@{{ env.PLACE }}"}
        once = resolve_contract_env_templates(copy.deepcopy(written))
        monkeypatch.setenv("LOGIN", PASSWORD)
        first = resolve_contract_env_templates(once)
        assert first["b"] == PASSWORD + "@{{ env.PLACE }}"
        assert env_templates.as_written(self._filled(first, monkeypatch, PLACE="h")) == written

    def test_an_engine_call_forgets_what_it_filled_in(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with _isolated_environment():
            got = self._filled({"id": "p", "a": "{{ env.LOGIN }}"}, monkeypatch, LOGIN=PASSWORD)
            assert env_templates.as_written(got)["a"] == "{{ env.LOGIN }}"
        assert env_templates._FILLED == {}

    def test_a_long_value_is_put_back_wherever_it_stands(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        written = {"id": "p", "a": "{{ env.LOGIN }}", "b": PASSWORD}
        got = env_templates.as_written(self._filled(written, monkeypatch, LOGIN=PASSWORD))
        assert got == {"id": "p", "a": "{{ env.LOGIN }}", "b": "{{ env.LOGIN }}"}

    def test_a_contract_never_shows_a_placeholder_of_another_product(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        other = {"id": "garden.beds", "stage": "{{ env.STAGE }}"}
        self._filled(other, monkeypatch, STAGE="production-eu")
        for own in ({"id": "p", "stage": "production-eu"}, {"id": "q", "a": "{{ env.MINE }}"}):
            contract = self._filled(copy.deepcopy(own), monkeypatch, MINE="production-eu")
            assert env_templates.as_written(contract) == own

    def test_a_product_that_was_not_rendered_here_shows_no_value(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        got = self._filled({"id": "p", "a": "{{ env.LOGIN }}"}, monkeypatch, LOGIN=PASSWORD)
        assert env_templates.as_written({**got, "id": "q"})["a"] == "{{ env.LOGIN }}"

    def test_the_module_may_be_written_in_another_thread(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        written = _contract("glue", {"source": "{{ env.LOGIN }}"})
        contract = self._filled(written, monkeypatch, LOGIN=PASSWORD)
        with ThreadPoolExecutor(1) as pool:
            assert PASSWORD not in pool.submit(_record, "glue", contract).result()


class TestEveryWayAContractReachesTheModule:
    """``fluid apply`` reads a contract file, a bundle or a plan made from either."""

    VARIABLES = {
        "SOURCE_LOGIN": PASSWORD,
        "SOURCE_URL": f"postgres://r:{PASSWORD}@db.garden.test/x",
    }

    @pytest.fixture(autouse=True)
    def _in_a_project(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        for name in ("FLUID_ENV", "FLUID_PROVIDER"):
            monkeypatch.delenv(name, raising=False)
        for name, value in self.VARIABLES.items():
            monkeypatch.setenv(name, value)
        monkeypatch.chdir(tmp_path)

    def _run(self, *argv: str) -> None:
        args = build_parser().parse_args([*argv])
        assert args.func(args, LOG) == 0, argv

    def _source(self, target: str) -> str:
        contract = _contract(target)
        contract["builds"][0]["properties"]["parameters"] = {
            "login": "{{ env.SOURCE_LOGIN }}",
            "source": "{{ env.SOURCE_URL }}",
        }
        Path("contract.fluid.yaml").write_text(yaml.safe_dump(contract), "utf-8")
        return "contract.fluid.yaml"

    @TARGETS
    @pytest.mark.parametrize("way", ["file", "plan", "bundle", "plan of a bundle"])
    def test_no_value_reaches_the_module(self, target: str, way: str) -> None:
        source = self._source(target)
        if "bundle" in way:
            self._run("bundle", source, "--format", "tgz", "--out", "bundle.tgz")
            source = "bundle.tgz"
        if "plan" in way:
            self._run("plan", source, "--out", "plan.json")
            assert PASSWORD not in Path("plan.json").read_text("utf-8")
            source = "plan.json"
        args = build_parser().parse_args(["apply", source, "--yes"])

        contract = _load_contract(args, LOG)

        parameters = contract["builds"][0]["properties"]["parameters"]
        assert parameters["login"] == PASSWORD  # filled in, as the apply needs it
        assert PASSWORD not in json.dumps(_resources(target, contract))


class TestARecordOfAnEarlierVersion:
    """``fluid verify`` warns of it, and never shows what it found."""

    WRITTEN = {"password": "{{ env.SOURCE_LOGIN }}", "source": "{{ env.SOURCE_URL }}"}

    def _dimension(self, held: Dict[str, Any], written: Dict[str, Any]) -> Any:
        table = {"Parameters": {"fluid_contract": yaml.safe_dump(held, sort_keys=False)}}
        return _contract_record_dimension(table, written, "raw.readings")

    @pytest.mark.parametrize(
        "connection",
        [{"password": PASSWORD}, {"source": PASSWORD}, {"source": f"pg://r:{PASSWORD}@h.test/x"}],
        ids=["credential", "variable", "url"],
    )
    def test_it_is_named_without_the_value(self, connection: Dict[str, str]) -> None:
        written = _contract("glue", dict(self.WRITTEN))
        held = _contract("glue", {**self.WRITTEN, **connection})

        found = self._dimension(held, written)

        assert found["status"] == "warn"
        assert "raw.readings" in found["message"]
        assert PASSWORD not in json.dumps(found)

    def test_a_record_written_today_is_not_named(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SOURCE_LOGIN", PASSWORD)
        monkeypatch.setenv("SOURCE_URL", f"pg://r:{PASSWORD}@h.test/x")
        written = _contract("glue", dict(self.WRITTEN))
        filled = resolve_env_templates_in_contract(copy.deepcopy(written))
        assert not record_holds_more(_record("glue", filled), written)

    @pytest.mark.parametrize(
        "connection",
        [
            {"password": "{{ env.A }}-{{ env.B }}"},
            {"url": "jdbc:postgresql://h.test/x?user=r&password={{ env.P }}&ssl=true"},
        ],
    )
    def test_a_record_written_today_with_a_masked_placeholder_is_not_named(
        self, connection: Dict[str, str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for name in ("A", "B", "P"):
            monkeypatch.setenv(name, PASSWORD)
        monkeypatch.setenv("PRODUCT", "garden.readings")
        written = _contract("glue", connection, id="{{ env.PRODUCT }}")
        filled = resolve_env_templates_in_contract(copy.deepcopy(written))
        recorded = _record("glue", filled)
        assert PASSWORD not in recorded
        assert not record_holds_more(recorded, written)

    def test_a_value_in_a_binding_or_a_moved_build_is_named(self) -> None:
        written = _contract("glue")
        written["exposes"][0]["binding"]["location"]["login"] = "{{ env.SOURCE_LOGIN }}"
        held = _contract("glue")
        held["exposes"][0]["binding"]["location"]["login"] = PASSWORD
        assert self._dimension(held, written)

        written = _contract("glue", dict(self.WRITTEN))
        held = _contract("glue", {**self.WRITTEN, "source": PASSWORD})
        written["builds"].insert(0, {"id": "first"})
        assert self._dimension(held, written)

    def test_a_filled_in_location_is_not_named(self) -> None:
        written = _contract("glue")
        written["exposes"][0]["binding"]["location"]["bucket"] = "{{ env.BUCKET }}"
        assert self._dimension(_contract("glue"), written) is None

    @pytest.mark.parametrize(
        "recorded", [None, "", "a: [", "- a", "a: 2024-02-30", "a: &a [*a]", 3]
    )
    def test_a_table_without_a_readable_record_is_not_named(self, recorded: Any) -> None:
        assert not record_holds_more(recorded, _contract("glue"))
