# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Reading FLUID 0.8.0-preview.1: the bundled files, which version is read, and the tool parts
of 0.7.7 that have left the contract."""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List

import pytest

from fluid_build import _schema_versions, _tool_parts
from fluid_build._contract_loader import refuse_unknown_contract
from fluid_build._forge_extensions import (
    DATA_RULES,
    KAFKA,
    OPERATIONS,
    PLACEHOLDERS,
    PRIVACY,
    PRODUCERS,
    PROFILES,
    SNOWFLAKE,
    SPARK,
    STREAMS,
)
from fluid_build.api.contract import load_contract_from_dict
from fluid_build.build_runners._sink_changes import change_errors
from fluid_build.cli import main
from fluid_build.cli._common import CLIError
from fluid_build.forge.core.plan_digest import compute_contract_digest
from fluid_build.iac.kafka_topics import is_kafka_topic
from fluid_build.iac.packaging import PREVIEW_CONTAINER_KINDS
from fluid_build.iac.providers.kafka import contract_refusals
from fluid_build.schema_authoring import authoring_schema_path
from fluid_build.schema_manager import (
    FluidSchemaManager,
    SchemaCache,
    SchemaVersion,
    schema_validator,
)
from fluid_build.util import safe_http
from tests._infrastructure.try_preview import as_version
from tests.build_runners.test_sink_changes import _contract as sink_contract

PREVIEW = "0.8.0-preview.1"
SCHEMAS = Path(__file__).resolve().parents[1] / "fluid_build" / "schemas"
#: The preview is one fixed set of files: a changed byte is another preview.
DIGESTS = {
    "fluid-schema-0.8.0-preview.1.json": (
        "09c4c29731895d2f4851fc9d7b6e32d69ca1ea39f21f1eb9d938fcf70279b3b8"  # pragma: allowlist secret
    ),
    "0.8.0-preview.1/register.json": (
        "841c7fe43ea68062adddf0f28c3098c48e188bde26aca525b0ef9c5850f1c203"  # pragma: allowlist secret
    ),
    "0.8.0-preview.1/advice.json": (
        "ee89aed56e30e30a8e53f48f2252e8bf2d32842576fb6ced8ea05195d686e73c"  # pragma: allowlist secret
    ),
}


@pytest.fixture(scope="module")
def manager() -> FluidSchemaManager:
    return FluidSchemaManager()


def _contract(version: str = PREVIEW) -> Dict[str, Any]:
    """A small product that is right as 0.8.0 and as 0.7.7, with a place for every part."""
    return {
        "fluidVersion": version,
        "kind": "DataProduct",
        "id": "garden.orders",
        "name": "Orders",
        "metadata": {"owner": {"team": "garden"}},
        "orchestration": {"engine": "airflow", "airflow": {}},
        "packaging": {"containers": {}},
        "consumers": [{"name": "till", "type": "application"}],
        "builds": [
            {
                "id": "load",
                "pattern": "embedded-logic",
                "engine": "sql",
                "properties": {"sql": "SELECT 1 AS id", "parameters": {}},
                "execution": {
                    "runtime": {"resources": {}},
                    "orchestration": {"engine": "airflow", "airflow": {}},
                },
            }
        ],
        "exposes": [
            {
                "exposeId": "orders",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "csv",
                    "location": {"path": "out/orders.csv"},
                    "properties": {},
                    "packaging": {"containers": {}},
                },
                "iceberg": {},
                "contract": {
                    "schema": [
                        {"name": "id", "type": "integer"},
                        {
                            "name": "address",
                            "type": "record",
                            "fields": [{"name": "street", "type": "string"}],
                        },
                    ],
                    "dq": {
                        "rules": [
                            {
                                "id": "id_filled",
                                "type": "completeness",
                                "selector": "id",
                                "severity": "warn",
                            }
                        ]
                    },
                },
                "policy": {"privacy": {"masking": [{"column": "id", "strategy": "hash"}]}},
                "semantics": {
                    "entities": [{"name": "order", "type": "primary", "expr": "id"}],
                    "relationships": [
                        {
                            "name": "same_order",
                            "to": "orders",
                            "fromColumns": ["id"],
                            "toColumns": ["id"],
                            "cardinality": "one_to_one",
                        }
                    ],
                },
            }
        ],
    }


def _put(contract: Dict[str, Any], place: str, value: Any) -> None:
    """``value`` at ``place``, ``*`` standing for the first item of a list."""
    node: Any = contract
    steps = [0 if step == "*" else step for step in place.split("/")]
    for step, after in zip(steps, steps[1:], strict=False):
        if isinstance(node, dict) and step not in node:
            node[step] = [{}] if after == 0 else {}
        node = node[step]
    node[steps[-1]] = value


#: Every place, with the value written there. A topic's settings count on a Kafka topic only.
_PLACES: Dict[str, Any] = {
    place: {}
    for place in _tool_parts._MEMBERS
    # A legacy build repeats its places; ``sink.changes`` has a test with a sink of its own.
    if "build/" not in place and not place.endswith("sink/changes")
}
_PLACES.update(
    {f"exposes/*/contract/schema/*/{member}": "x" for member in _tool_parts._COLUMN_MEMBERS}
)
_PLACES.update({place: values[0] for place, (values, _name) in _tool_parts._VALUES.items()})


def _errors(manager: FluidSchemaManager, contract: Dict[str, Any]) -> List[str]:
    return manager.validate_contract(contract, offline_only=True).errors


def test_the_bundled_files_of_the_preview_are_the_published_ones() -> None:
    found = {name: hashlib.sha256((SCHEMAS / name).read_bytes()).hexdigest() for name in DIGESTS}
    assert found == DIGESTS


def test_the_hyphen_says_what_a_preview_is_and_no_preview_is_the_default() -> None:
    assert PREVIEW in FluidSchemaManager.BUNDLED_VERSIONS
    assert PREVIEW not in FluidSchemaManager.PREVIEW_VERSIONS
    assert _schema_versions.is_preview(PREVIEW)
    assert FluidSchemaManager.BUNDLED_VERSIONS[-2:] == ["0.7.7", PREVIEW]
    assert FluidSchemaManager.latest_bundled_version() == "0.7.7"


@pytest.mark.parametrize("version", ["0.8.0-preview.0", "0.8.0-preview"])
def test_an_earlier_preview_is_refused_and_told_which_one_is_read(
    manager: FluidSchemaManager, monkeypatch: pytest.MonkeyPatch, version: str
) -> None:
    def fetched(*_args: Any) -> None:
        raise AssertionError("an earlier preview was looked for on the network")

    monkeypatch.setattr(FluidSchemaManager, "_fetch_schema", fetched)
    errors = manager.validate_contract(_contract(version)).errors
    assert len(errors) == 1 and f"set fluidVersion to '{PREVIEW}'" in errors[0]
    assert manager.get_schema(version) is None
    with pytest.raises(CLIError) as refused:
        refuse_unknown_contract(_contract(version))
    assert refused.value.event == "contract_preview_replaced"
    assert "Upgrade data-product-forge" not in str(refused.value)


@pytest.mark.parametrize("version", ["0.8.0", "0.8.0-preview.2", "0.9.0"])
def test_a_later_version_is_one_this_package_does_not_know(version: str) -> None:
    with pytest.raises(CLIError) as refused:
        refuse_unknown_contract(_contract(version))
    assert refused.value.event == "contract_version_unknown"
    assert "Upgrade data-product-forge" in str(refused.value)


@pytest.mark.parametrize("version", [PREVIEW, "0.7.7"])
def test_the_base_contract_is_right(manager: FluidSchemaManager, version: str) -> None:
    assert _errors(manager, _contract(version)) == []
    assert _schema_versions.why_not_act(_contract(version)) is None


#: An old place that no extension holds, as no version read anything there.
_OF_A_BUILD = "orchestration/airflow/taskRunner"

#: The parts an extension of Forge holds, by the place of 0.7.7, and the extension.
_HELD = {
    "exposes/*/contract/dq/rules/*/type": DATA_RULES,
    "exposes/*/contract/invariants": DATA_RULES,
    "exposes/*/contract/schema/*/identifierFormat": DATA_RULES,
    "exposes/*/contract/schema/*/sharedAttribute": DATA_RULES,
    "exposes/*/semantics/entities/*/lifecycle": DATA_RULES,
    "exposes/*/semantics/relationships/*/minChildren": DATA_RULES,
    "builds/*/properties/package": STREAMS,
    "builds/*/properties/stream": STREAMS,
    "builds/*/properties/mapping": STREAMS,
    "builds/*/properties/sink/changes": STREAMS,
    "builds/*/properties/parameters/flink/management": STREAMS,
    "builds/*/properties/parameters/spark": SPARK,
    "exposes/*/binding/properties/registry": KAFKA,
    "exposes/*/contract/schema/*/protobuf": KAFKA,
    "alerts": OPERATIONS,
    "orchestration/airflow/poolPerOutputTable": OPERATIONS,
    "builds/*/execution/orchestration/airflow/poolPerOutputTable": OPERATIONS,
    "builds/*/execution/orchestration/airflow/taskRunner": OPERATIONS,
    "exposes/*/iceberg/maintenance": OPERATIONS,
    "builds/*/execution/runtime/resources/computeClass": SNOWFLAKE,
    "privacy": PRIVACY,
    "consumers/*/audience": PRIVACY,
    "consumers/*/clearance": PRIVACY,
    "exposes/*/policy/privacy/contributorKey": PRIVACY,
    "exposes/*/policy/privacy/masking/*/strategy": PRIVACY,
    "exposes/*/policy/privacy/perturbation": PRIVACY,
    "exposes/*/policy/privacy/sensitiveSums": PRIVACY,
    "exposes/*/contract/schema/*/placeholders": PLACEHOLDERS,
    "exposes/*/kind": PROFILES,
    "exposes/*/profile": PROFILES,
    "exposes/*/producer": PRODUCERS,
}


@pytest.mark.parametrize("place", sorted(_PLACES))
def test_a_tool_part_at_its_old_place_stops_in_its_own_words(
    manager: FluidSchemaManager, place: str
) -> None:
    contract = _contract()
    _put(contract, place, _PLACES[place])
    at = "/" + place.replace("*", "0")

    errors = _errors(manager, contract)

    path = tuple(int(step) if step.isdigit() else step for step in at[1:].split("/"))
    if _tool_parts.advised(path):  # the check of a contract accepts it; acting does not
        assert errors == []
        name = next(name for found, name in _tool_parts.tool_parts(contract) if found == path)
        errors = [_tool_parts.message(contract, path, name)]
    assert len(errors) == 1, errors
    assert errors[0].startswith(f"{at}: ")
    if place == _OF_A_BUILD:
        assert "a task runner is not read at the contract" in errors[0]
    elif place in _HELD:  # a part Forge reads: where it stands now
        holder = place.partition("/")[0]
        owner = f"/{holder}/0/" if holder in ("builds", "consumers", "exposes") else "/"
        assert f"stands in the extension {_HELD[place]}, at {owner}" in errors[0]
    else:
        assert "no extension of Forge can take it as it stands" in errors[0]
        assert "keep the contract on fluidVersion 0.7.7" in errors[0]
    event, reason = _schema_versions.why_not_act(contract) or ("", "")
    assert event == "contract_tool_part_not_read" and reason == errors[0]
    with pytest.raises(CLIError):
        refuse_unknown_contract(contract)


def test_the_settings_of_a_kafka_topic_stop_the_contract(manager: FluidSchemaManager) -> None:
    contract = _contract()
    binding = {
        "platform": "kafka",
        "format": "kafka_topic",
        "location": {"topic": "orders"},
        "properties": {"topic": {"partitions": 3}},
    }
    contract["exposes"][0]["binding"] = binding
    assert _errors(manager, contract) == []  # no meaning in 0.8.0, so not judged
    event, reason = _schema_versions.why_not_act(contract) or ("", "")
    assert event == "contract_tool_part_not_read"
    assert reason.startswith("/exposes/0/binding/properties/topic: ")

    other = copy.deepcopy(contract)
    other["exposes"][0]["binding"].update(platform="gcp", format="pubsub_topic")
    assert _tool_parts.tool_parts(other) == []


def test_a_legacy_build_and_a_nested_column_are_read_too() -> None:
    contract = _contract()
    contract["build"] = {"properties": {"parameters": {"spark": {}}}}
    contract["exposes"][0]["contract"]["schema"][1]["fields"][0]["sharedAttribute"] = "street"
    assert [_tool_parts.pointer(path) for path, _name in _tool_parts.tool_parts(contract)] == [
        "/build/properties/parameters/spark",
        "/exposes/0/contract/schema/1/fields/0/sharedAttribute",
    ]


@pytest.mark.parametrize("version", [PREVIEW, "0.7.6"])
def test_the_digest_of_a_loaded_080_contract_is_of_the_contract_as_written(version: str) -> None:
    written = _contract(version)
    written["build"] = written.pop("builds")[0]  # the engine reads it as ``builds``
    loaded = load_contract_from_dict(written)
    assert [build["id"] for build in loaded.contract["builds"]] == ["load"]
    digested = written if version == PREVIEW else loaded.contract
    assert loaded.digest == compute_contract_digest(digested)


@pytest.mark.parametrize("version", ["0.7.6", "0.7.7"])
def test_an_older_contract_has_no_tool_part(version: str) -> None:
    contract = _contract(version)
    for place, value in _PLACES.items():
        _put(contract, place, value)
    assert _tool_parts.tool_parts(contract) == []


def test_every_member_that_left_the_contract_has_a_place_here() -> None:
    """The members 0.7.7 added under a definition both have, and 0.8.0 does not declare."""

    def members(version: str) -> set:
        schema = json.loads((SCHEMAS / f"fluid-schema-{version}.json").read_text())
        found = set()

        def walk(node: Any, path: str) -> None:
            if not isinstance(node, dict):
                return
            for name, child in (node.get("properties") or {}).items():
                found.add(f"{path}/{name}")
                walk(child, f"{path}/{name}")
            if "items" in node:
                walk(node["items"], path)

        walk(schema, "")
        for name, definition in schema["$defs"].items():
            walk(definition, name)
        return found

    definitions = json.loads((SCHEMAS / f"fluid-schema-{PREVIEW}.json").read_text())["$defs"]
    old = members("0.7.7")
    left = old - members("0.7.6") - members(PREVIEW)
    entries = {
        place for place in left if place.rsplit("/", 1)[0] in {*old - left, *definitions, ""}
    }

    assert entries == {
        "/alerts",
        "/privacy",
        # Secrets written as a reference: no tool, and 0.8.0 takes any member there.
        "acquisitionDeployment/auth/token",
        "acquisitionSource/connection/password",
        "acquisitionSink/changes",
        "airflowOrchestration/poolPerOutputTable",
        "airflowOrchestration/taskRunner",
        "binding/properties/registry",
        "column/identifierFormat",
        "column/placeholders",
        "column/protobuf",
        "column/sharedAttribute",
        "consumerRef/audience",
        "consumerRef/clearance",
        "dqRule/check",
        "dqRule/group",
        "dqRule/when",
        "embeddedLogicPattern/mapping",
        "embeddedLogicPattern/package",
        "embeddedLogicPattern/parameters/spark",
        "embeddedLogicPattern/stream",
        "expose/iceberg/maintenance",
        "expose/producer",
        "expose/profile",
        "exposeContract/invariants",
        "exposePolicy/privacy/contributorKey",
        # Settings of the strategies shift, scale and permute, which are refused by name.
        *(
            f"exposePolicy/privacy/masking/params/{name}"
            for name in (
                "family",
                "maxDays",
                "maxPercent",
                "minDays",
                "minPercent",
                "secretEnv",
                "secretKeyring",
            )
        ),
        "exposePolicy/privacy/perturbation",
        "exposePolicy/privacy/sensitiveSums",
        *(f"packaging/containers/{name}" for name in PREVIEW_CONTAINER_KINDS),
        "runtime/resources/computeClass",
        "semanticModel/entities/lifecycle",
        "semanticRelationship/minChildren",
    }


def test_the_preview_run_reads_a_contract_of_07_as_the_preview() -> None:
    assert as_version(_contract("0.7.6"), PREVIEW)["fluidVersion"] == PREVIEW
    assert as_version({"fluidVersion": "0.7.6"}, PREVIEW) == {"fluidVersion": "0.7.6"}


def _validate_cli(
    contract: Dict[str, Any], tmp_path: Path, capsys: pytest.CaptureFixture[str], *command: str
) -> str:
    """What ``fluid validate`` (or ``command``) prints on ``contract``, on one line."""
    path = tmp_path / "contract.fluid.json"
    path.write_text(json.dumps(contract), encoding="utf-8")
    code = main([*(command or ("validate", "--offline")), str(path)])
    assert code == 1
    return " ".join("".join(capsys.readouterr()).split())


@pytest.mark.parametrize("place", sorted(p for p in _PLACES if p in _tool_parts._ADVISED))
def test_fluid_validate_refuses_a_part_the_schema_lets_through(
    place: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    contract = _contract()
    _put(contract, place, _PLACES[place])
    said = _validate_cli(contract, tmp_path, capsys)
    wanted = (
        f"stands in the extension {_HELD[place]}"
        if place in _HELD
        else "comes back as an extension of Forge"
    )
    if place == _OF_A_BUILD:
        wanted = "it is a field of a build"
    assert wanted in "".join(said.split()) or wanted in said, said
    assert "(1 error(s))" in said, said


def test_spark_settings_of_a_batch_build_stop_generate_iac(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    contract = _contract()
    contract["builds"][0]["properties"]["parameters"]["spark"] = {
        "runtime": "emr-serverless",
        "mode": "batch",
    }
    said = _validate_cli(contract, tmp_path, capsys, "generate", "iac")
    assert "/builds/0/properties/parameters/spark" in said
    assert not list(tmp_path.rglob("*.tf.json"))


def test_the_topic_and_registry_of_a_kafka_topic_are_not_just_valid(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    contract = _contract()
    contract["exposes"][0]["binding"] = {
        "platform": "kafka",
        "format": "kafka_topic",
        "location": {"topic": "orders"},
        "properties": {"topic": {"partitions": 3}, "registry": {"kind": "confluent"}},
    }
    said = _validate_cli(contract, tmp_path, capsys)
    assert "/exposes/0/binding/properties/topic" in said
    assert "/exposes/0/binding/properties/registry" in said


@pytest.mark.parametrize("changes", ["apply", "append"])
def test_changes_at_the_old_place_of_a_keyed_sink_gets_one_text(
    changes: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    contract = sink_contract(changes=changes, version=PREVIEW)
    text = _tool_parts.message(contract, ("builds", 0, "properties", "sink", "changes"), "a")

    said = _validate_cli(contract, tmp_path, capsys)

    assert f"stands in the extension {STREAMS}" in text
    assert said.count("/builds/0/properties/sink/changes:") == 1, said
    assert "must say what it does" not in said and "set the contract's fluidVersion" not in said
    assert _schema_versions.why_not_act(contract)[1].startswith("/builds/0/properties/sink/")


def test_a_keyed_change_capture_sink_has_to_say_what_it_does() -> None:
    (error,) = change_errors(sink_contract(version=PREVIEW))

    assert f"declare extensions.{STREAMS}.changes: apply" in error
    assert f"or extensions.{STREAMS}.changes: append" in error
    assert "requiredExtensions" in error
    (before,) = change_errors(sink_contract(version="0.7.7"))
    assert "declare sink.changes: apply" in before and STREAMS not in before


def _streaming(properties: Dict[str, Any]) -> Dict[str, Any]:
    contract = _contract()
    contract["builds"][0].update(engine="spark", properties=properties)
    return contract


def test_a_stream_is_one_sentence(
    manager: FluidSchemaManager, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    contract = _streaming({"stream": {"topic": "orders"}})
    assert len(_errors(manager, contract)) == 1
    said = _validate_cli(contract, tmp_path, capsys)
    assert "(1 error(s))" in said and "/builds/0/properties/stream" in said, said


def test_a_streaming_spark_job_is_not_asked_for_a_stream(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    contract = _streaming({"parameters": {"spark": {"runtime": "local", "mode": "streaming"}}})
    said = _validate_cli(contract, tmp_path, capsys)
    assert "/builds/0/properties/parameters/spark" in said
    assert "properties.stream" not in said, said


@pytest.mark.parametrize("version", [PREVIEW, "0.7.7"])
def test_a_topic_without_settings_is_not_asked_for_what_the_version_lacks(version: str) -> None:
    contract = _contract(version)
    contract["exposes"][0]["binding"] = {
        "platform": "kafka",
        "format": "kafka_topic",
        "location": {"topic": "orders"},
    }
    (refused,) = contract_refusals(contract)
    said = f"{refused} {refused.remediation}"
    if version == PREVIEW:
        assert f"binding.extensions.{KAFKA}.topic" in said
        assert "Declare binding.properties.topic" not in said
    else:
        assert "Declare binding.properties.topic" in said


def test_the_editor_schema_of_the_preview_takes_a_contract_split_into_parts() -> None:
    authoring = json.loads(authoring_schema_path(PREVIEW).read_text(encoding="utf-8"))
    split = _contract()
    split["builds"][0]["properties"]["sql"] = {"$ref": "./sql/load.sql"}
    split["exposes"][0]["contract"]["schema"] = {"$ref": "./schema/orders.yaml"}
    assert list(schema_validator(authoring).iter_errors(split)) == []


@pytest.mark.parametrize("version", ["0.8.0", "0.8.0-preview.2", "0.9.0", "1.0.0"])
def test_no_schema_from_08_on_is_downloaded(
    version: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fetched(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("a schema from 0.8 on was looked for on the network")

    monkeypatch.setattr(safe_http, "fetch_bytes", fetched)
    assert FluidSchemaManager(cache_dir=tmp_path).get_schema(version) is None


def test_a_07_version_this_package_lacks_is_still_downloaded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: List[str] = []

    def fetched(url: str, **_kwargs: Any) -> Any:
        asked.append(url)
        return 200, {}, b'{"type": "object"}'

    monkeypatch.setattr(safe_http, "fetch_bytes", fetched)
    assert FluidSchemaManager(cache_dir=tmp_path).get_schema("0.7.9") == {"type": "object"}
    assert len(asked) == 1 and (tmp_path / "contract_v0_7_9.schema.json").is_file()


def test_no_schema_from_08_on_is_written_to_the_download_cache(tmp_path: Path) -> None:
    cache = SchemaCache(tmp_path / "cache")
    cache.cache_schema(SchemaVersion.parse("0.8.0"), {"type": "object"})
    assert not (tmp_path / "cache").exists()


def test_a_cached_file_from_08_on_is_not_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # What another release on this machine left there.
    with monkeypatch.context() as earlier:
        earlier.setattr(_schema_versions, "from_08_on", lambda _version: False)
        SchemaCache(tmp_path).cache_schema(SchemaVersion.parse("0.9.0"), {"type": "object"})
    cache = SchemaCache(tmp_path)
    assert cache.get_cached_schema(SchemaVersion.parse("0.9.0")) is None
    assert cache.list_cached_versions() == []


@pytest.mark.parametrize("version", ["0.8.0", "0.9.0"])
def test_validate_says_it_does_not_know_a_later_version_and_to_upgrade(
    version: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    said = _validate_cli(_contract(version), tmp_path, capsys, "validate")
    assert "does not know" in said and "Upgrade data-product-forge" in said, said


@pytest.mark.parametrize(
    "platform,format",
    [
        ("kafka", "kafka_topic"),
        (" Kafka ", "kafka_topic"),
        ("kafka", "csv"),
        ("gcp", "kafka_topic"),
    ],
)
def test_a_kafka_topic_is_what_the_emitter_calls_one(platform: str, format: str) -> None:
    contract = _contract()
    binding = {"platform": platform, "format": format, "properties": {"topic": {}}}
    contract["exposes"][0]["binding"] = binding
    assert bool(_tool_parts.tool_parts(contract)) is is_kafka_topic(binding)
