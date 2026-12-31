# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``policy.privacy.masking`` that an acquisition build surely does not apply: refused on every
target and for every ``fluidVersion``, by one finding, before anything runs."""

from __future__ import annotations

import copy
import itertools
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

import pytest
import yaml

from fluid_build.build_runners import base
from fluid_build.build_runners._acquisition_destination import refused_destination
from fluid_build.build_runners.debezium.runner import build_connector_config
from fluid_build.cli import main
from fluid_build.iac.governance_validation import validate_governance
from fluid_build.iac.masking_gate import masking_errors, masking_notes, plain_loader_problem
from fluid_build.iac.providers.databricks import validate_databricks_binding

pytestmark = [pytest.mark.unit]

VERSIONS = ["0.7.1", "0.7.2", "0.7.3", "0.7.4", "0.7.5", "0.7.6", "0.7.7"]
LOADERS = ["dlt", "meltano", "airbyte", "debezium", "kafka-connect"]
#: The engines that refused a local output already, without a setting that treats a column.
REFUSED_BEFORE = ("dlt", "meltano", "airbyte")
#: The engines a gate of this kind never speaks of: what they do to a column is their own.
OTHERS = ["duckdb", "dbt", "sql", "python", "spark"]

_PLACES: Dict[str, Tuple[str, Dict[str, Any]]] = {
    "local": ("parquet", {"path": "out/members.parquet"}),
    "aws": ("parquet", {"bucket": "library-lake", "path": "members/", "region": "eu-central-1"}),
    "gcp": (
        "bigquery_table",
        {"project": "library-example", "dataset": "library", "table": "members"},
    ),
    "azure": ("parquet", {"bucket": "library-lake", "path": "members/"}),
    "postgres": ("postgres_table", {"database": "library", "schema": "public", "table": "members"}),
    "redshift": ("redshift_table", {"database": "library", "table": "members"}),
    "snowflake": (
        "snowflake_table",
        {"account": "library-example", "database": "LIBRARY", "schema": "PUBLIC", "table": "M"},
    ),
    "databricks": ("delta_table", {"database": "library", "schema": "public", "table": "members"}),
    "kafka": ("kafka_topic", {"topic": "library.members"}),
    "pgvector": ("pgvector_table", {"database": "library", "table": "members"}),
    "confluent": ("kafka_topic", {"topic": "library.members"}),
    "kubernetes": ("other", {}),
    "other": ("other", {}),
}
TARGETS = list(_PLACES)
#: Where an acquisition build on DuckDB writes.
DUCKDB_WRITES = ("local", "aws", "gcp", "azure", "databricks")
EMITTERS = ("snowflake", "databricks")
#: The targets on which this gate speaks; on the others the emitter does.
GATED = [target for target in TARGETS if target not in EMITTERS]

_SALT = {"column.mask.hash.v2.SHA-256.with.salt.shelf": "public.members.email"}
_SMT = {"transforms": "mask", "transforms.mask.type": "MaskField$Value"}

#: ``(engine, name) -> (what is merged into the build's properties, whether that treats a column)``.
SETTINGS: Dict[Tuple[str, str], Tuple[Dict[str, Any], bool]] = {
    **{(engine, "none"): ({}, False) for engine in LOADERS},
    ("dlt", "source module"): ({"dlt": {"source_module": "sources/members.py"}}, True),
    ("dlt", "own destination"): ({"dlt": {"destination": "sinks.masked"}}, True),
    ("dlt", "dlt's destination"): ({"dlt": {"destination": "dlt.destinations.postgres"}}, False),
    ("dlt", "dataset name"): ({"dlt": {"dataset_name": "bronze"}}, False),
    ("meltano", "stream maps"): (
        {"source": {"connection": {"stream_maps": {"members": {"email": "md5(email)"}}}}},
        True,
    ),
    ("meltano", "a tap"): ({"meltano": {"tap": "tap-postgres"}}, False),
    ("airbyte", "a connector image"): ({"airbyte": {"connector_image": "airbyte/x:1"}}, False),
    ("airbyte", "destination config"): ({"airbyte": {"destination_config": {"a": "b"}}}, False),
    ("debezium", "column.mask"): ({"debezium": {"extra_config": _SALT}}, True),
    ("debezium", "column.truncate"): (
        {"debezium": {"extra_config": {"column.truncate.to.4.chars": "public.members.email"}}},
        True,
    ),
    ("debezium", "column.exclude.list"): (
        {"debezium": {"extra_config": {"column.exclude.list": "public.members.email"}}},
        True,
    ),
    ("debezium", "transforms"): ({"debezium": {"extra_config": _SMT}}, True),
    ("debezium", "own connector"): (
        {"debezium": {"connector_class": "org.example.MaskingConnector"}},
        True,
    ),
    ("debezium", "forge's connector"): (
        {"debezium": {"connector_class": "io.debezium.connector.postgresql.PostgresConnector"}},
        False,
    ),
    ("debezium", "heartbeat"): (
        {"debezium": {"extra_config": {"heartbeat.interval.ms": "1000"}}},
        False,
    ),
    ("debezium", "empty transforms"): ({"debezium": {"extra_config": {"transforms": ""}}}, False),
    ("debezium", "server gets no extra_config"): (
        {"debezium": {"deployment": {"mode": "embedded"}, "extra_config": _SALT}},
        False,
    ),
    ("kafka-connect", "sink transforms"): (
        {"kafka-connect": {"sink_connector_config": _SMT}},
        True,
    ),
    ("kafka-connect", "plain sink"): (
        {
            "kafka-connect": {
                "sink_connector_config": {
                    "connector.class": "io.confluent.connect.jdbc.JdbcSinkConnector",
                    "value.converter": "org.apache.kafka.connect.json.JsonConverter",
                }
            }
        },
        False,
    ),
    ("kafka-connect", "sink of its own"): (
        {"kafka-connect": {"sink_connector_config": {"connector.class": "org.example.Sink"}}},
        True,
    ),
    ("kafka-connect", "own connector"): (
        {"kafka-connect": {"connector_class": "org.example.MaskingSource"}},
        True,
    ),
    ("kafka-connect", "derived sink transforms"): (
        {"sink": {"format": "iceberg"}, "kafka-connect": {"iceberg_catalog_overrides": _SMT}},
        True,
    ),
    ("kafka-connect", "overrides without a sink"): (
        {"kafka-connect": {"iceberg_catalog_overrides": _SMT}},
        False,
    ),
    ("kafka-connect", "a JDBC connection is not sent whole"): (
        {"source": {"connection": {"transforms": "mask"}}},
        False,
    ),
    ("kafka-connect", "another connection is"): (
        {"source": {"kind": "filesystem", "connection": {"transforms": "mask"}}},
        True,
    ),
    ("kafka-connect", "a source query"): (
        {"source": {"kind": "filesystem", "connection": {"query": "SELECT md5(email)"}}},
        True,
    ),
    ("kafka-connect", "a query timeout"): (
        {"source": {"kind": "filesystem", "connection": {"query.timeout.ms": "5"}}},
        False,
    ),
}


def _contract(
    engine: str,
    target: str,
    setting: Optional[Dict[str, Any]] = None,
    *,
    version: str = "0.7.6",
    masked: bool = True,
) -> Dict[str, Any]:
    source = {
        "kind": "postgres",
        "connection": {"host": "db.example.com", "database": "library", "user": "reader"},
        "mode": "full_refresh",
        "streams": ["members"],
    }
    properties: Dict[str, Any] = {"source": source}
    if engine in ("dbt", "sql", "python", "spark"):
        properties = {"sql": "SELECT 1"}
    for key, value in copy.deepcopy(setting or {}).items():
        if key == "source":
            value = {**source, **value, "connection": value["connection"]}
        properties[key] = value
    build = {
        "id": "members",
        "pattern": "acquisition" if "source" in properties else "embedded-logic",
        "engine": engine,
        "outputs": ["members"],
        "properties": properties,
    }
    form, location = _PLACES[target]
    expose: Dict[str, Any] = {
        "exposeId": "members",
        "kind": "table",
        "binding": {
            "platform": "aws" if target == "redshift" else target,
            "format": form,
            "location": dict(location),
        },
        "contract": {"schema": [{"name": "email", "type": "string"}]},
    }
    if masked:
        expose["policy"] = {"privacy": {"masking": [{"column": "email", "strategy": "hash"}]}}
    return {
        "fluidVersion": version,
        "kind": "DataProduct",
        "id": "bronze.library.members_v1",
        "name": "Members",
        "description": "Members of a library.",
        "domain": "library",
        "metadata": {"layer": "Bronze", "owner": {"team": "library-team"}},
        "builds": [build],
        "exposes": [expose],
    }


def _problem(contract: Dict[str, Any]) -> Optional[str]:
    """What the dispatcher of the runners is told: the decision itself, on every target."""
    return plain_loader_problem(contract["builds"][0], contract)


def _cases() -> Iterator[Tuple[str, str, str]]:
    for (engine, name), target in itertools.product(SETTINGS, TARGETS):
        yield engine, name, target


def _refused_before(engine: str, name: str, target: str) -> bool:
    """The decision as it was: a local output of a plain loader without stream maps or a
    source module."""
    treated = name in ("source module", "stream maps")
    return target == "local" and engine in REFUSED_BEFORE and not treated


class TestEveryTargetAndVersion:
    @pytest.mark.parametrize("version", VERSIONS)
    @pytest.mark.parametrize("target", GATED)
    @pytest.mark.parametrize("engine", LOADERS)
    def test_a_build_that_surely_masks_nothing_has_one_error_and_no_note(
        self, engine, target, version
    ):
        contract = _contract(engine, target, version=version)
        (error,) = masking_errors(contract)
        assert "nothing would apply policy.privacy.masking of members (email)" in error
        assert masking_notes(contract) == []

    @pytest.mark.parametrize(("engine", "name", "target"), list(_cases()))
    def test_refused_is_what_was_refused_and_what_surely_masks_nothing(self, engine, name, target):
        setting, treats = SETTINGS[(engine, name)]
        contract = _contract(engine, target, setting)
        refused = _problem(contract) is not None
        assert refused is not treats
        if _refused_before(engine, name, target):
            # The one result that loosens: a destination of the author's own.
            assert refused or name == "own destination"
        assert bool(masking_errors(contract)) is (refused and target not in EMITTERS)
        if not refused and target not in EMITTERS:
            assert len(masking_notes(contract)) == 1
        unmasked = _contract(engine, target, setting, masked=False)
        assert _problem(unmasked) is None
        assert masking_errors(unmasked) == [] and masking_notes(unmasked) == []

    @pytest.mark.parametrize("target", TARGETS)
    @pytest.mark.parametrize("engine", OTHERS)
    def test_other_builds_are_never_refused(self, engine, target):
        contract = _contract(engine, target)
        assert masking_errors(contract) == []
        assert masking_errors(contract, validating=True) == []

    @pytest.mark.parametrize("target", ["local", "postgres"])
    def test_stream_maps_of_a_singer_target_count_off_this_machine(self, target):
        setting = {"meltano": {"target_config": {"stream_maps": {"members": {}}}}}
        refused = _problem(_contract("meltano", target, setting)) is not None
        assert refused is (target == "local")

    def test_an_expose_that_a_producer_outside_writes_is_not_the_builds(self):
        contract = _contract("dlt", "kafka")
        contract["exposes"][0].update(kind="stream", producer={"kind": "external"})
        assert masking_errors(contract) == []


class TestOneRefusalOfOneFault:
    @pytest.mark.parametrize("engine", LOADERS)
    def test_on_snowflake_the_emitter_speaks(self, engine):
        contract = _contract(engine, "snowflake")
        assert masking_errors(contract, validating=True) == []
        assert masking_errors(contract) == []
        (error,) = [e for e in validate_governance(contract)[0] if "masking" in e]
        assert "nothing applies it on Snowflake" in error

    @pytest.mark.parametrize("engine", LOADERS)
    def test_on_databricks_the_emitter_speaks(self, engine):
        contract = _contract(engine, "databricks")
        assert masking_errors(contract, validating=True) == []
        assert masking_errors(contract) == []
        errors, _ = validate_databricks_binding(contract, {})
        (error,) = [e for e in errors if "policy.privacy.masking" in e]
        assert "applies no mask" in error

    @pytest.mark.parametrize("cloud", EMITTERS)
    def test_a_contract_on_two_clouds_is_refused_by_plan_and_apply(self, cloud):
        """``--provider aws`` builds the AWS module only, so the other emitter does not speak."""
        contract = _contract("dlt", cloud)
        other = _contract("dlt", "aws", masked=False)["exposes"][0]
        contract["exposes"].append({**other, "exposeId": "shelves"})
        assert len(masking_errors(contract)) == 1
        assert masking_errors(contract, validating=True) == []


class TestABuildThatNamesNoOutputBesideSeveralExposes:
    """The connector runners post their connector for such a build, so it is judged too."""

    @staticmethod
    def _two(engine: str, outputs: Optional[List[str]]) -> Dict[str, Any]:
        contract = _contract(engine, "aws")
        other = _contract(engine, "aws", masked=False)["exposes"][0]
        contract["exposes"].append({**other, "exposeId": "shelves"})
        build = contract["builds"][0]
        del build["outputs"]
        if outputs is not None:
            build["outputs"] = outputs
        return contract

    @pytest.mark.parametrize("outputs", [None, []], ids=["none", "an empty list"])
    @pytest.mark.parametrize("engine", ["debezium", "kafka-connect"])
    def test_a_connector_build_is_refused(self, engine, outputs):
        (error,) = masking_errors(self._two(engine, outputs))
        assert "of members (email)" in error

    @pytest.mark.parametrize("engine", ["debezium", "kafka-connect"])
    def test_not_for_an_expose_that_another_build_names(self, engine):
        contract = self._two(engine, None)
        contract["builds"].append(
            {"id": "model", "engine": "dbt", "pattern": "hybrid-reference", "outputs": ["members"]}
        )
        assert masking_errors(contract) == []

    @pytest.mark.parametrize("engine", ["dlt", "meltano", "airbyte"])
    def test_a_loader_runner_refuses_the_outputs_itself(self, engine):
        assert masking_errors(self._two(engine, None)) == []


class TestTheConnectorThatNamesNoOutputBesideAnotherBuild:
    """Naming the outputs of either build ends the refusal, so the message says so."""

    _END = "name the `outputs` of one of the two builds."
    _MODEL = {"id": "model", "engine": "dbt", "pattern": "hybrid-reference"}

    def _beside(self, engine: str) -> Dict[str, Any]:
        contract = TestABuildThatNamesNoOutputBesideSeveralExposes._two(engine, None)
        contract["builds"].append({**self._MODEL, "outputs": ["shelves"]})
        return contract

    @pytest.mark.parametrize("engine", ["debezium", "kafka-connect"])
    def test_the_message_ends_with_what_to_name(self, engine):
        contract = self._beside(engine)
        (error,) = masking_errors(contract)
        assert error.endswith(self._END)
        assert (_problem(contract) or "").endswith(self._END)

        contract["builds"][1]["outputs"] = ["members"]
        assert masking_errors(contract) == []

    @pytest.mark.parametrize("engine", ["debezium", "kafka-connect"])
    def test_not_for_a_build_alone_or_one_that_names_the_masked_output(self, engine):
        alone = TestABuildThatNamesNoOutputBesideSeveralExposes._two(engine, None)
        named = self._beside(engine)
        named["builds"][0]["outputs"] = ["members"]
        for contract in (alone, named):
            (error,) = masking_errors(contract)
            assert "name the `outputs`" not in error


class _Ran(Exception):
    pass


class TestNothingRuns:
    @pytest.mark.parametrize("target", TARGETS)
    @pytest.mark.parametrize("engine", LOADERS)
    def test_the_dispatcher_refuses_before_the_runner(
        self, engine, target, tmp_path, monkeypatch, capsys
    ):
        def ran(*_a: Any, **_k: Any) -> int:
            raise _Ran

        name = engine.replace("-", "_")
        monkeypatch.setattr(f"fluid_build.build_runners.{name}.runner.execute_{name}_build", ran)
        contract = _contract(engine, target)
        build = contract["builds"][0]
        assert base._execute_acquisition_build(build, contract, tmp_path, dry_run=False) == 1
        assert "nothing would apply" in " ".join(capsys.readouterr().out.split())

    @pytest.mark.parametrize("command", ["validate", "plan", "apply --yes --mode amend-and-build"])
    @pytest.mark.parametrize("target", ["postgres", "kafka", "pgvector"])
    def test_every_command_refuses(self, target, command, tmp_path, monkeypatch, capsys, caplog):
        monkeypatch.chdir(tmp_path)
        contract = _contract("debezium", target)
        Path("c.fluid.yaml").write_text(yaml.safe_dump(contract), encoding="utf-8")
        name, *flags = command.split()
        try:
            code = main(["--no-color", name, "c.fluid.yaml", *flags])
        except SystemExit as stop:
            code = int(stop.code or 0)
        said = " ".join(("".join(capsys.readouterr()) + caplog.text).split())
        assert code != 0, said[-600:]
        assert "nothing would apply" in said


class TestTheWayOutWorks:
    """Each refusal names what to change; the change made as named, the build passes."""

    @pytest.mark.parametrize("mode", ["full_refresh", "incremental_append", "cdc"])
    @pytest.mark.parametrize("target", GATED)
    @pytest.mark.parametrize("engine", LOADERS)
    def test_followed_as_written(self, engine, target, mode):
        contract = _contract(engine, target)
        contract["builds"][0]["properties"]["source"]["mode"] = mode
        (error,) = masking_errors(contract)
        build = contract["builds"][0]
        appends = target in ("local", "gcp")
        written = mode == "full_refresh" or (mode == "incremental_append" and appends)
        if "an acquisition build on DuckDB of its own" in error:
            assert target in DUCKDB_WRITES and written
            build["engine"] = "duckdb"
            assert refused_destination(contract["exposes"], 1) == ""
        else:
            assert "An acquisition build on DuckDB cannot do that here" in error
            assert "Keep policy.privacy.masking" in error
            assert target not in DUCKDB_WRITES or not written
            _treat(build, error)
        assert masking_errors(contract) == []

    @pytest.mark.parametrize("target", ["local", "aws", "gcp"])
    def test_an_iceberg_table_is_not_sent_to_duckdb(self, target):
        contract = _contract("dlt", target)
        contract["exposes"][0]["binding"]["format"] = "iceberg"
        (error,) = masking_errors(contract)
        assert "cannot do that here" in error

    def test_a_rule_that_duckdb_cannot_apply_is_not_sent_there(self):
        contract = _contract("dlt", "local")
        contract["exposes"][0]["policy"]["privacy"]["masking"][0]["strategy"] = "k_anonymity"
        (error,) = masking_errors(contract)
        assert "cannot do that here" in error

    def test_a_source_that_duckdb_cannot_read_is_not_sent_there(self):
        contract = _contract("dlt", "local")
        contract["builds"][0]["properties"]["source"]["kind"] = "salesforce"
        (error,) = masking_errors(contract)
        assert "cannot do that here" in error and "properties.dlt.source_module" in error

    def test_a_kafka_connect_sink_is_named_where_there_is_one(self):
        setting = {"sink": {"format": "iceberg"}}
        contract = _contract("kafka-connect", "postgres", setting)
        (error,) = masking_errors(contract)
        assert "iceberg_sink_enabled: true" in error
        contract["builds"][0]["properties"]["kafka-connect"] = {
            "iceberg_sink_enabled": True,
            "sink_connector_config": dict(_SMT),
        }
        assert masking_errors(contract) == []


def _treat(build: Dict[str, Any], error: str) -> None:
    """Make the change that ``error`` names."""
    properties: Dict[str, Any] = build["properties"]
    if "properties.debezium.extra_config" in error:
        build["engine"] = "debezium"
        properties["debezium"] = {"extra_config": dict(_SALT)}
    elif "properties.kafka-connect.sink_connector_config" in error:
        properties["kafka-connect"] = {"sink_connector_config": dict(_SMT)}
    elif "stream_maps in properties.source.connection" in error:
        properties["source"]["connection"]["stream_maps"] = {"members": {"email": "md5(email)"}}
    else:
        assert "properties.dlt.source_module" in error, error
        build["engine"] = "dlt"
        properties["dlt"] = {"source_module": "sources/members.py"}


class TestASettingThatCountsReachesTheConnector:
    def test_extra_config_is_in_the_connector_config(self):
        config = build_connector_config(
            "postgres",
            connection={"host": "db.example.com"},
            streams=["public.members"],
            server_name="library",
            snapshot_mode="initial",
            extra=dict(_SALT),
        )
        assert set(_SALT.items()) <= set(config.items())
