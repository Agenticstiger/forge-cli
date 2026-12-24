# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""An acquisition build names a credential only where its runner signs in.

Everything reads a local file or a contract: nothing here opens a connection.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

from fluid_build.util.acquisition_credentials import (
    credential_variables_elsewhere,
    resolve_for_runner,
    resolve_source,
)

pytestmark = [pytest.mark.unit]

_VALUE = "members-from-the-shell"
_HELD = "{{ env.PARTNER_API_TOKEN }}"


@pytest.fixture(autouse=True)
def _the_variable_is_set(monkeypatch, tmp_path):
    monkeypatch.setenv("PARTNER_API_TOKEN", _VALUE)
    monkeypatch.chdir(tmp_path)


def _at(path: str, value: Any = _HELD, *, kind: str = "postgres") -> Dict[str, Any]:
    """An acquisition's properties with ``value`` at the dotted ``path``."""
    properties: Dict[str, Any] = {"source": {"kind": kind, "connection": {"host": "db"}}}
    node = properties
    *parents, last = path.split("/")
    for key in parents:
        node = node.setdefault(key, {})
    node[last] = value
    return properties


_ELSEWHERE = [
    "source/reader/options/filename",
    "source/reader/options/token",
    "source/streams",
    "source/cursor_field",
    "source/connection/uri",
    "source/connection/database",
    "source/connection/schema",
    "source/connection/topic.prefix",
    "source/connection/transforms.password.static.value",
    "source/connection/stream_maps/loans/api_token",
    "sink/partitionBy",
    "quality/gates",
    "delivery/idempotencyKey",
    "cost/chargeback/team",
    "duckdb/extensions",
    "dlt/pipeline_name",
    "airbyte/workspace_id",
    "airbyte/destination_config/destination_path",
    "kafka-connect/connector_name",
    "kafka-connect/sink_topics",
    "kafka-connect/sink_connector_config/transforms.token.static.value",
    "kafka-connect/sink_connector_config/iceberg.tables",
    "kafka-connect/sink_connector_config/iceberg.table.token.commit-branch",
    "kafka-connect/sink_connector_config/iceberg.catalog.table-default.password",
    "kafka-connect/iceberg_catalog_overrides/iceberg.catalog.table-override.password",
    "kafka-connect/iceberg_catalog_overrides/iceberg.catalog.s3.write.tags.token",
    "kafka-connect/sink_connector_config/iceberg.catalog.s3.delete.tags.token",
    "kafka-connect/sink_connector_config/iceberg.catalog.client.assume-role.tags.token",
    "kafka-connect/sink_connector_config/iceberg.tables.auto-create-props.token",
    "debezium/server/sink/config/table-default.password",
    "debezium/extra_config/snapshot/select.statement.overrides.token",
    "meltano/target_config/streamMaps/loans/secret",
    "debezium/server_name",
    "debezium/extra_config/transforms.add.static.value",
    "debezium/extra_config/predicates.secret.pattern",
    "debezium/extra_config/snapshot.select.statement.overrides.token",
    "meltano/dataset_name",
    "meltano/target_config/default_target_schema",
    "meltano/target_config/stream_maps/loans/secret",
    "meltano/target_config/stream_map_config/token",
]
_SIGNING_IN = [
    "source/connection/password",
    "source/connection/user",
    "source/connection/username",
    "source/connection/api_token",
    "source/connection/headers/X-Tenant",
    "source/connection/s3/key_id",
    "source/connection/s3/session_token",
    "source/connection/gcs/key_id",
    "source/connection/azure/client_id",
    "source/connection/azure/account_key",
    "source/connection/client_id",
    "source/connection/database.password",
    "source/connection/connection.user",
    "source/connection/sasl.jaas.config",
    "source/connection/ssl.key",
    "source/connection/ssl.keystore.key",
    "source/connection/passcode",
    "source/connection/clientId",
    "source/connection/accessKeyId",
    "source/connection/kafka.api.key",
    "source/connection/mongodb.connection.string",
    "source/connection/salesforce.consumer.key",
    "source/connection/tunnel_method/ssh_key",
    "kafka-connect/sink_connector_config/snowflake.private.key",
    "kafka-connect/sink_connector_config/aws.access.key.id",
    "kafka-connect/sink_connector_config/azblob.account.key",
    "kafka-connect/sink_connector_config/azure.datalake.gen2.access.key",
    "meltano/target_config/keyfile_json",
    "airbyte/destination_config/service_account_json",
    "airbyte/destination_config/password",
    "airbyte/deployment/auth/value",
    "debezium/extra_config/schema.history.internal.producer.sasl.jaas.config",
    "debezium/server/sink/config/headers",
    "debezium/server/sink/config/header.X-Tenant",
    "kafka-connect/sink_connector_config/iceberg.catalog.header.x",
    "kafka-connect/iceberg_catalog_overrides/iceberg.catalog.s3.access-key-id",
    "kafka-connect/schema_registry/username",
    "meltano/deployment/auth/value",
    "meltano/target_config/user",
    "dlt/source_config/api_token",
]


class TestTheRule:
    @pytest.mark.parametrize("path", _ELSEWHERE)
    def test_a_setting_that_signs_in_to_nothing(self, path):
        value = [_HELD] if path in {"source/streams", "sink/partitionBy"} else _HELD
        contract = {"builds": [{"properties": _at(path, value)}]}
        field = "builds[0].properties." + path.replace("/", ".")
        ((found, name),) = credential_variables_elsewhere(contract)
        assert found.startswith(field) and name == "PARTNER_API_TOKEN"
        assert _VALUE not in str(resolve_for_runner(contract))

    @pytest.mark.parametrize("path", _SIGNING_IN)
    def test_a_connection(self, path):
        contract = {"builds": [{"properties": _at(path)}]}
        assert credential_variables_elsewhere(contract) == []
        assert str(resolve_for_runner(contract)).count(_VALUE) == 1
        assert str(resolve_for_runner(contract["builds"][0])).count(_VALUE) == 1

    @pytest.mark.parametrize("kind", ["filesystem", "sqlite", "duckdb", "http", "postgres"])
    def test_a_path_signs_in_to_nothing(self, kind):
        """A path is a place, not a sign-in."""
        uri = _at("source/connection/uri", f"s3://library/{_HELD}.csv", kind=kind)
        assert len(credential_variables_elsewhere({"builds": [{"properties": uri}]})) == 1

    def test_the_rest_of_the_contract_keeps_the_placeholder(self):
        contract = {
            "id": "library.loans",
            "description": _HELD,
            "exposes": [{"contract": {"schema": [{"name": _HELD}]}}],
            "builds": [
                {"id": _HELD, "properties": _at("source/connection/password")},
                {"properties": {"sql": _HELD}},
                "x",
            ],
        }
        resolved = resolve_for_runner(contract)
        assert str(resolved).count(_VALUE) == 1
        assert resolved["builds"][0]["properties"]["source"]["connection"]["password"] == _VALUE
        assert resolved["builds"][2] == "x"

    def test_the_source_alone_reads_as_the_build_does(self, monkeypatch):
        monkeypatch.setenv("BRANCH", " north ")
        source = _at("source/connection/password")["source"]
        source["reader"] = {"options": {"filename": _HELD, "delim": "{{ env.BRANCH }}"}}
        resolved = resolve_source(source)
        assert resolved["connection"]["password"] == _VALUE
        assert resolved["reader"]["options"] == {"filename": _HELD, "delim": " north "}

    def test_an_unset_variable_is_still_an_error_that_names_every_one(self, monkeypatch):
        from fluid_build.util.env_templates import EnvTemplateError

        monkeypatch.delenv("ORDERS_PASSWORD", raising=False)
        monkeypatch.delenv("BRANCH", raising=False)
        properties = _at("source/connection/password", "{{ env.ORDERS_PASSWORD }}")
        properties["source"]["cursor_field"] = "{{ env.BRANCH }}"
        with pytest.raises(EnvTemplateError) as unset:
            resolve_for_runner({"builds": [{"properties": properties}]})
        assert unset.value.extras["missing"] == ["BRANCH", "ORDERS_PASSWORD"]

    def test_the_source_alone_names_every_unset_variable_too(self, monkeypatch):
        from fluid_build.util.env_templates import EnvTemplateError

        for name in ("ORDERS_PASSWORD", "BRANCH"):
            monkeypatch.delenv(name, raising=False)
        source = _at("source/connection/password", "{{ env.ORDERS_PASSWORD }}")["source"]
        with pytest.raises(EnvTemplateError) as unset:
            resolve_source({**source, "cursor_field": "{{ env.BRANCH }}"})
        assert unset.value.extras["missing"] == ["BRANCH", "ORDERS_PASSWORD"]

    def test_what_stays_as_written_gets_no_word(self, caplog):
        with caplog.at_level("DEBUG"):
            resolve_for_runner({"description": _HELD, "builds": [{"properties": {"sql": _HELD}}]})
        assert "PARTNER_API_TOKEN" not in caplog.text

    @pytest.mark.parametrize("shape", [{}, {"builds": None}, {"builds": [1, {"properties": 1}]}])
    def test_other_shapes(self, shape):
        assert credential_variables_elsewhere(shape) == []
        assert resolve_for_runner(shape) == shape


def _alerts(**channel: Any) -> Dict[str, Any]:
    return {"builds": [], "observability": {"alert": {"channels": [{"kind": "x", **channel}]}}}


class TestAnAlert:
    def test_a_webhook_s_address_is_a_variable_with_another_name(self, monkeypatch):
        from fluid_build.util.env_templates import check_host_templates

        address = "https://hooks.library.example/loans"
        monkeypatch.setenv("ALERT_WEBHOOK_URL", address)
        contract = _alerts(url="{{ env.ALERT_WEBHOOK_URL }}")
        check_host_templates(contract)
        assert credential_variables_elsewhere(contract) == []
        resolved = resolve_for_runner(contract)
        assert resolved["observability"]["alert"]["channels"][0]["url"] == address

    @pytest.mark.parametrize(
        "channel",
        [
            {"url": _HELD},
            {"url": f"https://elsewhere.example/{_HELD}"},
            {"path": f"out/{_HELD}.ndjson"},
            {"path": "out/$PARTNER_API_TOKEN.ndjson"},
            {"path": "out/${PARTNER_API_TOKEN}.ndjson"},
        ],
    )
    def test_no_address_and_no_file_carries_a_value(self, channel):
        contract = _alerts(**channel)
        ((field, name),) = credential_variables_elsewhere(contract)
        assert field.startswith("observability.alert.channels[0].")
        assert name == "PARTNER_API_TOKEN" and _VALUE not in str(resolve_for_runner(contract))

    def test_a_file_channel_expands_other_variables_only(self, monkeypatch, caplog, tmp_path):
        from fluid_build.build_runners._alerter import channels_from_config

        monkeypatch.setenv("BRANCH", "north")
        kept = {"kind": "file", "path": str(tmp_path / "$BRANCH.ndjson")}
        dropped = {"kind": "file", "path": str(tmp_path / "$PARTNER_API_TOKEN.ndjson")}
        assert len(channels_from_config({"channels": [kept]})) == 2
        assert len(channels_from_config({"channels": [kept, dropped]})) == 2
        assert "PARTNER_API_TOKEN" in caplog.text and _VALUE not in caplog.text


def _file_contract(folder: Path, **source: Any) -> Path:
    (folder / "data").mkdir()
    (folder / "data" / "in.csv").write_text("id,name\n1,a\n", encoding="utf-8")
    document = {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "library.loans",
        "name": "Loans",
        "domain": "library",
        "metadata": {
            "layer": "Bronze",
            "owner": {"team": "desk", "email": "desk@library.example.org"},
        },
        "builds": [
            {
                "id": "land",
                "pattern": "acquisition",
                "engine": "duckdb",
                "properties": {
                    "source": {
                        "kind": "filesystem",
                        "mode": "full_refresh",
                        "connection": {},
                        "streams": ["data/in.csv"],
                        **source,
                    }
                },
                "outputs": ["loans"],
                "execution": {"trigger": {"type": "manual"}, "runtime": {"platform": "local"}},
            }
        ],
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "version": "1.0.0",
                "binding": {
                    "platform": "local",
                    "format": "parquet",
                    "location": {"path": "out/loans.parquet"},
                },
                "contract": {
                    "schemaPolicy": "evolve_safe",
                    "schema": [
                        {"name": "id", "type": "integer"},
                        {"name": "name", "type": "string"},
                    ],
                },
            }
        ],
    }
    path = folder / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    return path


def _files_holding_the_value(folder: Path) -> list:
    return [
        p
        for p in folder.rglob("*")
        if _VALUE in p.name or (p.is_file() and _VALUE.encode() in p.read_bytes())
    ]


def _run(argv, capsys):
    from fluid_build.cli import main

    code = main([str(a) for a in argv])
    out = capsys.readouterr()
    return code, out.out + out.err


class TestALandedFile:
    _READER = {"format": "csv", "options": {"filename": _HELD}}

    @pytest.mark.parametrize("through", ["apply", "the runner alone"])
    def test_no_column_is_named_after_a_value(self, tmp_path, capsys, through):
        from fluid_build.build_runners.base import _execute_acquisition_build

        path = _file_contract(tmp_path, reader=self._READER)
        if through == "apply":
            code, shown = _run(["apply", path, "--yes", "--mode", "amend-and-build"], capsys)
        else:
            contract = yaml.safe_load(path.read_text())
            code = _execute_acquisition_build(
                contract["builds"][0], contract, tmp_path, dry_run=False
            )
            shown = "".join(capsys.readouterr())
        flat = "".join(shown.split())
        assert code == 1 and "source.reader.options.filename" in flat, shown
        assert "Asign-inbelongsunderitsownkey" in flat, shown
        assert _VALUE not in shown and _files_holding_the_value(tmp_path) == []

    @pytest.mark.parametrize("flags,expected", [([], 0), (["--strict"], 1)])
    def test_validate_warns(self, tmp_path, capsys, flags, expected):
        path = _file_contract(tmp_path, reader=self._READER)
        code, shown = _run(["validate", path, *flags], capsys)
        assert code == expected and "asettingthatisnosign-in" in "".join(shown.split()), shown

    @pytest.mark.parametrize("command", [["plan", "--out", "p.json"], ["apply", "--yes"]])
    def test_plan_and_apply_stop_at_their_own_gate(self, tmp_path, capsys, command):
        path = _file_contract(tmp_path, reader=self._READER)
        code, shown = _run([command[0], path, *command[1:]], capsys)
        assert code == 1 and "credential-variable-in-a-setting" in shown, shown

    def test_the_run_s_own_context_keeps_the_placeholder(self, tmp_path):
        from fluid_build.build_runners._acquisition_common import build_acquisition_run_context

        contract = yaml.safe_load(_file_contract(tmp_path, reader=self._READER).read_text())
        ctx = build_acquisition_run_context(
            contract["builds"][0], contract, tmp_path, sample_rows=None
        )
        assert ctx.source.reader.options["filename"] == _HELD

    def test_a_client_that_quotes_its_password_is_masked(self, tmp_path, monkeypatch, capsys):
        from fluid_build.build_runners import base
        from fluid_build.observability.secret_redactor import (
            forget_known_secrets,
            redact_secret_text,
        )

        monkeypatch.setenv("LIBRARY_KEY", "made-up-library-value")
        contract = yaml.safe_load(_file_contract(tmp_path).read_text())
        contract["builds"][0]["properties"]["source"]["connection"][
            "password"
        ] = "{{ env.LIBRARY_KEY }}"
        try:
            base._execute_acquisition_build(contract["builds"][0], contract, tmp_path, dry_run=True)
            assert "made-up-library-value" not in redact_secret_text("x made-up-library-value y")
        finally:
            forget_known_secrets()

    def test_the_same_file_lands_without_it(self, tmp_path, capsys):
        path = _file_contract(tmp_path, reader={"format": "csv", "options": {"filename": "f"}})
        code, shown = _run(["apply", path, "--yes", "--mode", "amend-and-build"], capsys)
        assert code == 0 and (tmp_path / "out" / "loans.parquet").exists(), shown


def test_a_snowflake_passcode_signs_in(monkeypatch):
    """``SNOWFLAKE_PASSCODE`` is held back by its name, and the connector asks for it."""
    monkeypatch.setenv("SNOWFLAKE_PASSCODE", "084211")
    held = "{{ env.SNOWFLAKE_PASSCODE }}"
    signing_in = {"builds": [{"properties": _at("source/connection/passcode", held)}]}
    assert credential_variables_elsewhere(signing_in) == []
    assert "084211" in str(resolve_for_runner(signing_in))
    named = {"builds": [{"properties": _at("source/connection/database", held)}]}
    assert len(credential_variables_elsewhere(named)) == 1
    assert "084211" not in str(resolve_for_runner(named))
