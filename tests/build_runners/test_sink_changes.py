# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``sink.changes``: what a change-data-capture build's Iceberg sink does with each change.

``apply`` upserts by the primary key and removes deleted rows on the embedded Debezium
Server sink; ``append`` writes every event. On 0.7.7 a derived embedded sink that writes a
table with a key column must declare one of the two; an older contract keeps the implicit
upsert of ``metadata.primaryKey``.
"""

from __future__ import annotations

import copy
import re
from pathlib import Path
from typing import Any, Dict, Optional

import pytest

from fluid_build.build_runners._sink_changes import change_errors, sink_properties
from fluid_build.build_runners.debezium.iceberg_sink import emit_debezium_iceberg_sink_config
from fluid_build.build_runners.debezium.runner import execute_debezium_build
from fluid_build.build_runners.kafka_connect.iceberg_sink_validation import (
    iceberg_sink_preflight,
    validate_iceberg_sink,
)
from fluid_build.providers._iceberg_catalog import (
    GLUE_CATALOG_IMPL,
    S3_FILE_IO,
    ResolvedIcebergCatalog,
)

pytestmark = [pytest.mark.unit]

_BINDING = {
    "platform": "aws",
    "format": "iceberg",
    "location": {"database": "garden", "table": "plots", "bucket": "lake", "region": "us-east-1"},
}


def _contract(
    *,
    changes: Optional[str] = None,
    primary_key: Any = ("plot_id",),
    engine: str = "debezium",
    server_sink: Optional[Dict[str, Any]] = None,
    version: str = "0.7.7",
) -> Dict[str, Any]:
    sink: Dict[str, Any] = {"format": "iceberg"}
    if changes is not None:
        sink["changes"] = changes
    props: Dict[str, Any] = {
        "source": {
            "kind": "postgres",
            "connection": {"host": "db", "port": 5432, "database": "garden", "user": "u"},
            "mode": "cdc",
            "streams": ["public.plots"],
        },
        "sink": sink,
    }
    if engine == "debezium":
        props["debezium"] = {
            "deployment": {"mode": "embedded"},
            "server": {"sink": server_sink if server_sink is not None else {"type": "iceberg"}},
        }
    else:
        props["kafka-connect"] = {}
    metadata: Dict[str, Any] = {"layer": "Bronze", "owner": {"team": "garden"}}
    columns = [
        {"name": "plot_id", "type": "integer"},
        {"name": "crop", "type": "string"},
    ]
    for column in columns:
        if column["name"] in (primary_key or ()):
            column["semanticType"] = "primary_key"
    return {
        "fluidVersion": version,
        "kind": "DataProduct",
        "id": "bronze.garden_plots",
        "name": "Garden plots",
        "metadata": metadata,
        "builds": [
            {
                "id": "ingest",
                "pattern": "acquisition",
                "engine": engine,
                "capabilities": ["cdc", "streaming"],
                "properties": props,
                "outputs": ["plots"],
            }
        ],
        "exposes": [
            {
                "exposeId": "plots",
                "kind": "table",
                "binding": copy.deepcopy(_BINDING),
                "contract": {"schema": columns},
            }
        ],
    }


def _glue(**kw: Any) -> ResolvedIcebergCatalog:
    base: Dict[str, Any] = dict(
        catalog_type="glue",
        warehouse="s3://lake/wh",
        fq_table="garden.plots",
        catalog_impl=GLUE_CATALOG_IMPL,
        io_impl=S3_FILE_IO,
        region="us-east-1",
    )
    base.update(kw)
    return ResolvedIcebergCatalog(**base)


# ── the sink properties ─────────────────────────────────────────────────────


def test_apply_upserts_and_removes_deleted_rows():
    cfg = emit_debezium_iceberg_sink_config(
        _glue(id_columns=("plot_id",)), upsert=sink_properties("apply")
    )
    assert cfg["upsert"] == "true"
    assert cfg["upsert-keep-deletes"] == "false"
    assert cfg["create-identifier-fields"] == "true"


def test_append_writes_every_event():
    cfg = emit_debezium_iceberg_sink_config(
        _glue(id_columns=("plot_id",)), upsert=sink_properties("append")
    )
    assert cfg["upsert"] == "false"
    assert "upsert-keep-deletes" not in cfg


def test_a_primary_key_alone_no_longer_turns_upsert_on_in_the_preview():
    cfg = emit_debezium_iceberg_sink_config(_glue(id_columns=("plot_id",)), upsert={})
    assert "upsert" not in cfg
    assert "upsert-keep-deletes" not in cfg


def test_an_older_contract_keeps_the_implicit_upsert_of_metadata_primary_key():
    cfg = emit_debezium_iceberg_sink_config(_glue(id_columns=("plot_id",)), upsert=None)
    assert cfg["upsert"] == "true"
    assert cfg["create-identifier-fields"] == "true"
    assert "upsert-keep-deletes" not in cfg


def test_an_operator_override_still_wins_in_the_emitter():
    cfg = emit_debezium_iceberg_sink_config(
        _glue(), upsert=sink_properties("apply"), overrides={"format-version": "2"}
    )
    assert cfg["format-version"] == "2"
    assert cfg["upsert"] == "true"


# ── what fluid validate and the preflight refuse ────────────────────────────


def _errors(contract: Dict[str, Any]):
    return validate_iceberg_sink(contract)[0]


def test_apply_with_a_primary_key_is_clean():
    assert _errors(_contract(changes="apply")) == []


def test_append_with_a_primary_key_is_clean():
    assert _errors(_contract(changes="append")) == []


def test_no_key_and_no_choice_appends_as_before():
    assert _errors(_contract(primary_key=())) == []


def test_a_primary_key_without_a_choice_is_refused_naming_both():
    errors = _errors(_contract())
    assert len(errors) == 1, errors
    message = errors[0]
    assert "sink.changes: apply" in message
    assert "sink.changes: append" in message
    assert "a key no longer turns on, by itself, the upsert that kept deleted rows" in message
    assert "(plot_id)" in message


@pytest.mark.parametrize("version", ["0.7.6", "0.7.5", "0.7.3"])
def test_an_older_contract_with_a_key_is_not_refused(version):
    assert _errors(_contract(version=version)) == []


def test_apply_without_a_primary_key_is_refused():
    errors = _errors(_contract(changes="apply", primary_key=()))
    assert any(
        "declares no primary key column" in e and "semanticType: primary_key" in e for e in errors
    ), errors


def test_apply_on_kafka_connect_is_refused():
    errors = _errors(_contract(changes="apply", engine="kafka-connect"))
    assert any("not supported on Kafka Connect" in e for e in errors), errors


def test_append_on_kafka_connect_is_clean_of_change_errors():
    contract = _contract(changes="append", engine="kafka-connect")
    assert change_errors(contract) == []


def test_apply_on_an_engine_that_does_not_read_it_is_refused():
    contract = _contract(changes="apply")
    contract["builds"][0]["engine"] = "dlt"
    contract["builds"][0]["properties"].pop("debezium")
    errors = change_errors(contract)
    assert len(errors) == 1 and "would append every change" in errors[0], errors


def test_apply_on_a_bring_your_own_debezium_build_is_refused():
    contract = _contract(changes="apply")
    contract["builds"][0]["properties"]["debezium"]["deployment"]["mode"] = "bring-your-own"
    errors = change_errors(contract)
    assert len(errors) == 1 and "would append every change" in errors[0], errors


def test_changes_on_a_hand_written_config_is_refused():
    contract = _contract(changes="apply", server_sink={"type": "iceberg", "config": {}})
    errors = change_errors(contract)
    assert len(errors) == 1 and "written as it is" in errors[0], errors


def test_a_hand_written_config_without_changes_is_left_alone():
    contract = _contract(server_sink={"type": "iceberg", "config": {"upsert": "true"}})
    assert change_errors(contract) == []


@pytest.mark.parametrize(
    "key",
    [
        "upsert",
        "upsert-keep-deletes",
        "create-identifier-fields",
        "nested-as-variant",
        "allow-field-addition",
        "upsert-op-field",
    ],
)
def test_an_override_that_would_make_apply_append_is_refused(key):
    contract = _contract(
        changes="apply",
        server_sink={"type": "iceberg", "iceberg_sink_enabled": True, "config": {key: "true"}},
    )
    errors = change_errors(contract)
    assert len(errors) == 1 and key in errors[0] and "decides" in errors[0], errors


def test_an_override_of_another_key_is_accepted():
    contract = _contract(
        changes="apply",
        server_sink={
            "type": "iceberg",
            "iceberg_sink_enabled": True,
            "config": {"format-version": "2"},
        },
    )
    assert change_errors(contract) == []


def test_the_preflight_refuses_what_validate_refuses():
    message = iceberg_sink_preflight(_contract(), "ingest")
    assert message is not None and "sink.changes: apply" in message


def test_the_upsert_mode_refusal_names_the_debezium_sink():
    contract = _contract(engine="kafka-connect", primary_key=())
    contract["builds"][0]["properties"]["kafka-connect"] = {"streamingSink": {"upsertMode": True}}
    errors = _errors(contract)
    assert any(
        "upsertMode is not supported" in e and "appends every record" in e and "sink.changes" in e
        for e in errors
    ), errors


# ── the schema ──────────────────────────────────────────────────────────────


def _schema_errors(contract: Dict[str, Any]):
    from fluid_build.schema_manager import FluidSchemaManager

    return FluidSchemaManager().validate_contract(contract, offline_only=True)


def test_the_schema_takes_changes_in_the_preview():
    result = _schema_errors(_contract(changes="apply"))
    assert not any("changes" in str(e) for e in result.errors), result.errors


def test_the_schema_refuses_an_unknown_value():
    result = _schema_errors(_contract(changes="merge"))
    assert not result.is_valid
    assert any("changes" in str(e) for e in result.errors), result.errors


def test_a_stable_contract_with_changes_is_told_to_declare_the_preview():
    result = _schema_errors(_contract(changes="apply", version="0.7.6"))
    assert not result.is_valid
    assert any(
        "'changes'" in str(e) and "set the contract's fluidVersion to 0.7.7" in str(e)
        for e in result.errors
    ), result.errors


# ── the runner and fluid plan ───────────────────────────────────────────────


def _properties(contract: Dict[str, Any], tmp_path: Path) -> str:
    # No server binary on PATH: the runner fails after writing the config.
    execute_debezium_build(contract["builds"][0], contract, tmp_path, dry_run=False)
    path = tmp_path / ".fluid" / "debezium" / contract["id"] / "ingest" / "application.properties"
    assert path.exists()
    return path.read_text()


def test_the_runner_writes_apply_into_the_server_config(tmp_path: Path):
    text = _properties(_contract(changes="apply"), tmp_path)
    assert "debezium.sink.iceberg.upsert=true" in text
    assert "debezium.sink.iceberg.upsert-keep-deletes=false" in text
    assert "debezium.sink.iceberg.create-identifier-fields=true" in text


def test_the_runner_writes_append_into_the_server_config(tmp_path: Path):
    text = _properties(_contract(changes="append"), tmp_path)
    assert "debezium.sink.iceberg.upsert=false" in text
    assert "upsert-keep-deletes" not in text


def test_the_runner_writes_no_upsert_for_a_table_without_a_key(tmp_path: Path):
    text = _properties(_contract(primary_key=()), tmp_path)
    assert "debezium.sink.iceberg.upsert" not in text


def test_the_runner_keeps_the_implicit_upsert_of_a_stable_contract(tmp_path: Path):
    contract = _contract(version="0.7.6")
    contract["metadata"]["primaryKey"] = ["plot_id"]
    text = _properties(contract, tmp_path)
    assert "debezium.sink.iceberg.upsert=true" in text
    assert "debezium.sink.iceberg.create-identifier-fields=true" in text
    assert "upsert-keep-deletes" not in text


def test_the_runner_writes_no_config_for_an_undeclared_choice(tmp_path: Path, capsys):
    contract = _contract()
    rc = execute_debezium_build(contract["builds"][0], contract, tmp_path, dry_run=False)
    assert rc != 0
    assert "sink.changes" in " ".join(capsys.readouterr().err.split())
    path = tmp_path / ".fluid" / "debezium" / contract["id"] / "ingest" / "application.properties"
    assert not path.exists()


def test_fluid_plan_refuses_an_undeclared_choice():
    from fluid_build.cli._common import CLIError
    from fluid_build.cli.plan import refuse_sink_changes

    with pytest.raises(CLIError) as raised:
        refuse_sink_changes(_contract())
    assert raised.value.event == "sink_changes_refused"


def test_fluid_plan_accepts_a_stable_contract_with_a_key():
    from fluid_build.cli.plan import refuse_sink_changes

    refuse_sink_changes(_contract(version="0.7.6"))


def test_fluid_plan_accepts_a_declared_choice():
    from fluid_build.cli.plan import refuse_sink_changes

    refuse_sink_changes(_contract(changes="apply"))


# ── a stable contract plans byte for byte as before ─────────────────────────


def _plan_bytes(contract: Dict[str, Any], tmp_path: Path, monkeypatch) -> bytes:
    import yaml

    from fluid_build.cli import main

    monkeypatch.chdir(tmp_path)
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract, sort_keys=False))
    out = tmp_path / "plan.json"
    if out.exists():
        out.unlink()
    assert main(["plan", str(path), "--out", str(out)]) == 0
    # Every byte but the wall-clock time the plan was written at.
    return re.sub(rb'"generated_at": [0-9.]+', b'"generated_at": 0', out.read_bytes())


def test_a_stable_contract_with_a_key_plans_as_without_the_check(tmp_path, monkeypatch):
    contract = _contract(version="0.7.6")
    with_check = _plan_bytes(contract, tmp_path, monkeypatch)
    monkeypatch.setattr(
        "fluid_build.build_runners._sink_changes.change_errors", lambda contract: []
    )
    assert _plan_bytes(contract, tmp_path, monkeypatch) == with_check


def test_a_preview_contract_with_a_key_and_no_choice_does_not_plan(tmp_path, monkeypatch, capsys):
    import yaml

    from fluid_build.cli import main

    monkeypatch.chdir(tmp_path)
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(_contract(), sort_keys=False))
    rc = main(["plan", str(path), "--out", str(tmp_path / "plan.json")])
    captured = capsys.readouterr()
    text = " ".join((captured.out + captured.err).split())
    assert rc == 1
    assert "sink_changes_refused" in text or "SINK_CHANGES_REFUSED" in text, text
    assert not (tmp_path / "plan.json").exists()


# ── a key column with any other sink is left as it was ──────────────────────


def _kafka_connect_with_a_key() -> Dict[str, Any]:
    contract = _contract(engine="kafka-connect")
    contract["builds"][0]["properties"]["source"]["mode"] = "incremental_append"
    return contract


def _debezium_to_another_sink_with_a_key() -> Dict[str, Any]:
    contract = _contract(server_sink={"type": "kinesis", "config": {"region": "us-east-1"}})
    contract["builds"][0]["properties"].pop("sink")
    return contract


@pytest.mark.parametrize(
    "make", [_kafka_connect_with_a_key, _debezium_to_another_sink_with_a_key], ids=["kc", "kinesis"]
)
def test_a_key_column_with_any_other_sink_needs_no_choice(make):
    assert change_errors(make()) == []


@pytest.mark.parametrize(
    "make", [_kafka_connect_with_a_key, _debezium_to_another_sink_with_a_key], ids=["kc", "kinesis"]
)
def test_a_key_column_with_any_other_sink_plans_as_without_the_check(make, tmp_path, monkeypatch):
    contract = make()
    with_check = _plan_bytes(contract, tmp_path, monkeypatch)
    monkeypatch.setattr(
        "fluid_build.build_runners._sink_changes.change_errors", lambda contract: []
    )
    assert _plan_bytes(contract, tmp_path, monkeypatch) == with_check


@pytest.mark.parametrize("key", ["create-identifier-fields", "allow-field-addition"])
def test_append_leaves_the_table_settings_to_the_operator(key):
    contract = _contract(
        changes="append",
        server_sink={"type": "iceberg", "iceberg_sink_enabled": True, "config": {key: "false"}},
    )
    assert change_errors(contract) == []


# ── several written tables, the key shapes, odd versions and shapes ─────────


def _two_tables(second_key: Any) -> Dict[str, Any]:
    contract = _contract(changes="apply")
    second = copy.deepcopy(contract["exposes"][0])
    second["exposeId"] = "harvests"
    second["binding"]["location"]["table"] = "harvests"
    for column in second["contract"]["schema"]:
        column.pop("semanticType", None)
        if column["name"] in second_key:
            column["semanticType"] = "primary_key"
    contract["exposes"].append(second)
    contract["builds"][0]["outputs"] = ["plots", "harvests"]
    return contract


def test_apply_needs_a_key_on_every_written_table():
    errors = change_errors(_two_tables(()))
    assert len(errors) == 1 and "harvests declares no primary key column" in errors[0], errors


def test_apply_with_a_key_on_every_written_table_is_clean():
    assert change_errors(_two_tables(("crop",))) == []


@pytest.mark.parametrize(
    "marks, keyed",
    [
        ({"semanticType": "primary_key"}, True),
        ({"semanticType": "identifier"}, True),
        ({"labels": {"constraint": "primary_key"}}, True),
        ({"labels": {"constraint": "unique"}}, False),
        ({"semanticType": "email"}, False),
    ],
)
def test_only_the_primary_key_shapes_count_as_the_key(marks, keyed):
    contract = _contract(primary_key=())
    contract["exposes"][0]["contract"]["schema"][0].update(marks)
    assert bool(change_errors(contract)) is keyed


@pytest.mark.parametrize("version", ["", "0.7", "seven", "0.8.0", None])
def test_an_unreadable_or_later_version_gets_the_preview_rules(version):
    contract = _contract()
    if version is None:
        contract.pop("fluidVersion")
    else:
        contract["fluidVersion"] = version
    assert len(change_errors(contract)) == 1


@pytest.mark.parametrize("where", ["server", "sink", "config"])
@pytest.mark.parametrize("value", ["x", ["a"]])
def test_a_debezium_block_that_is_not_a_mapping_does_not_crash_the_plan_gate(where, value):
    from fluid_build.cli.plan import refuse_sink_changes

    contract = _contract(version="0.7.6")
    dbz = contract["builds"][0]["properties"]["debezium"]
    if where == "server":
        dbz["server"] = value
    elif where == "sink":
        dbz["server"]["sink"] = value
    else:
        dbz["server"]["sink"]["config"] = value
    refuse_sink_changes(contract)


def test_an_override_that_names_the_namespace_still_needs_a_key_on_every_table():
    contract = _two_tables(())
    contract["builds"][0]["properties"]["debezium"]["server"]["sink"] = {
        "type": "iceberg",
        "iceberg_sink_enabled": True,
        "config": {"table-namespace": "garden"},
    }
    errors = change_errors(contract)
    assert len(errors) == 1 and "harvests declares no primary key column" in errors[0], errors


def test_an_override_that_names_the_namespace_reads_every_named_table_for_a_key():
    contract = _contract(primary_key=())
    second = copy.deepcopy(contract["exposes"][0])
    second["exposeId"] = "harvests"
    second["binding"]["location"]["table"] = "harvests"
    second["contract"]["schema"][0]["semanticType"] = "primary_key"
    contract["exposes"].append(second)
    contract["builds"][0]["outputs"] = ["plots", "harvests"]
    contract["builds"][0]["properties"]["debezium"]["server"]["sink"] = {
        "type": "iceberg",
        "iceberg_sink_enabled": True,
        "config": {"table-namespace": "garden"},
    }
    errors = change_errors(contract)
    assert len(errors) == 1 and "(plot_id)" in errors[0], errors
