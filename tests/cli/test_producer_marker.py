# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``exposes[].producer``: a topic whose records are written outside forge-cli.

A product that publishes a stream used to be unable to ship unless a Flink build claimed
the stream, even when no Flink job writes it (a source system, a connector, a simulator
does). The marker says who writes the records, so ``fluid apply`` applies what forge-cli
serves and leaves the stream to its producer. It never says who creates the topic.
"""

from __future__ import annotations

import copy
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
import yaml

from fluid_build.cli import build_parser
from fluid_build.cli._common import CLIError
from fluid_build.cli.apply import _declared_platforms, _simple_apply_provider
from fluid_build.cli.apply import run as apply_run
from fluid_build.schema_manager import FluidSchemaManager
from fluid_build.util.contract import (
    declares_external_producer,
    get_expose_producer,
    written_outside_forge,
)

pytestmark = pytest.mark.unit

LOG = logging.getLogger("test.producer_marker")
COLUMNS = [
    {"name": "meter_id", "type": "string", "required": True},
    {"name": "kwh", "type": "double"},
]


def _topic(
    expose_id: str = "readings_stream",
    *,
    producer: Optional[Dict[str, Any]] = None,
    kind: str = "topic",
    platform: str = "kafka",
) -> Dict[str, Any]:
    expose: Dict[str, Any] = {
        "exposeId": expose_id,
        "kind": kind,
        "binding": {
            "platform": platform,
            "format": "kafka_topic",
            "location": {"topic": f"example.{expose_id}"},
            "serialization": {"value": "json"},
        },
        "contract": {"schema": COLUMNS},
    }
    if producer is not None:
        expose["producer"] = producer
    return expose


def _table(expose_id: str = "readings") -> Dict[str, Any]:
    return {
        "exposeId": expose_id,
        "kind": "table",
        "binding": {
            "platform": "local",
            "format": "parquet",
            "location": {"path": f"runtime/out/{expose_id}.parquet"},
        },
        "contract": {"schema": COLUMNS},
    }


def _sql_build(
    outputs: Optional[List[str]] = None, build_id: str = "readings_job"
) -> Dict[str, Any]:
    build: Dict[str, Any] = {
        "id": build_id,
        "pattern": "embedded-logic",
        "engine": "sql",
        "properties": {"sql": "SELECT 'M-1' AS meter_id, CAST(42.5 AS DOUBLE) AS kwh"},
    }
    if outputs is not None:
        build["outputs"] = outputs
    return build


def _flink_build(outputs: Optional[List[str]] = None) -> Dict[str, Any]:
    build: Dict[str, Any] = {
        "id": "stream_job",
        "pattern": "embedded-logic",
        "engine": "flink",
        "properties": {"language": "flink_sql", "sql": "INSERT INTO a SELECT * FROM b"},
    }
    if outputs is not None:
        build["outputs"] = outputs
    return build


def _contract(exposes: List[Dict[str, Any]], builds: Optional[List[Dict[str, Any]]] = None):
    contract: Dict[str, Any] = {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "example.meter_readings_v1",
        "name": "Meter readings",
        "domain": "energy",
        "metadata": {"layer": "Bronze", "owner": {"team": "metering-team"}},
        "exposes": copy.deepcopy(exposes),
    }
    if builds:
        contract["builds"] = copy.deepcopy(builds)
    return contract


EXTERNAL = {"kind": "external", "system": "meter gateway"}


@pytest.fixture(autouse=True)
def _providers_discovered() -> None:
    from fluid_build import providers as registry

    if "local" not in registry.PROVIDERS:
        registry.discover_providers(LOG, force=True)


def _validate(contract: Dict[str, Any]):
    return FluidSchemaManager().validate_contract(copy.deepcopy(contract), offline_only=True)


class TestTheHelper:
    def test_a_marked_topic_is_written_outside_forge(self) -> None:
        contract = _contract([_topic(producer=EXTERNAL), _table()], [_sql_build(["readings"])])
        assert written_outside_forge(contract, "readings_stream") is True

    def test_an_unmarked_topic_no_build_writes_is_not(self) -> None:
        contract = _contract([_topic(), _table()], [_sql_build(["readings"])])
        assert written_outside_forge(contract, "readings_stream") is False

    def test_the_table_beside_it_is_not(self) -> None:
        contract = _contract([_topic(producer=EXTERNAL), _table()], [_sql_build(["readings"])])
        assert written_outside_forge(contract, "readings") is False

    def test_a_job_outside_forge_still_counts(self) -> None:
        contract = _contract([_topic()], [_flink_build(["readings_stream"])])
        assert written_outside_forge(contract, "readings_stream") is True

    def test_a_marker_on_a_table_is_never_trusted(self) -> None:
        table = _table()
        table["producer"] = EXTERNAL
        contract = _contract([table], [_sql_build(["readings"])])
        assert declares_external_producer(table) is False
        assert written_outside_forge(contract, "readings") is False

    @pytest.mark.parametrize("kind", ["topic", "stream"])
    def test_topic_and_stream_may_carry_it(self, kind: str) -> None:
        assert declares_external_producer(_topic(kind=kind, producer=EXTERNAL)) is True

    @pytest.mark.parametrize("producer", [None, "external", {"kind": "internal"}, {}, []])
    def test_anything_but_kind_external_is_no_marker(self, producer: Any) -> None:
        expose = _topic()
        if producer is not None:
            expose["producer"] = producer
        assert get_expose_producer(expose) is None
        assert declares_external_producer(expose) is False

    def test_a_contract_with_no_exposes_or_odd_shapes_answers_no(self) -> None:
        assert written_outside_forge({}, "x") is False
        assert written_outside_forge({"exposes": ["x", None], "builds": "y"}, "x") is False


class TestValidate:
    def test_the_marker_is_valid_on_a_topic(self) -> None:
        result = _validate(
            _contract([_topic(producer=EXTERNAL), _table()], [_sql_build(["readings"])])
        )
        assert result.is_valid, result.errors
        assert not result.warnings

    def test_kind_external_is_the_only_kind(self) -> None:
        result = _validate(_contract([_topic(producer={"kind": "connector"})]))
        assert not result.is_valid

    def test_unknown_keys_are_refused(self) -> None:
        result = _validate(_contract([_topic(producer={"kind": "external", "owner": "x"})]))
        assert not result.is_valid

    def test_a_marker_on_a_table_is_an_error(self) -> None:
        table = _table()
        table["producer"] = EXTERNAL
        result = _validate(_contract([table], [_sql_build(["readings"])]))
        assert not result.is_valid
        message = next(e for e in result.errors if "producer" in e)
        assert "exposes[0].producer" in message
        assert "topic and stream only" in message
        assert result.issue_meta[message][0] == "contract_producer_invalid"
        assert result.issue_meta[message][1] == "/exposes/0/producer"

    def test_a_build_that_names_the_expose_is_an_error_naming_both(self) -> None:
        contract = _contract(
            [_topic(producer=EXTERNAL), _table()],
            [_sql_build(["readings", "readings_stream"])],
        )
        result = _validate(contract)
        assert not result.is_valid
        message = next(e for e in result.errors if "producer" in e)
        assert "builds[0]" in message
        assert "'readings_stream'" in message

    def test_a_flink_build_that_names_it_is_also_refused(self) -> None:
        result = _validate(
            _contract([_topic(producer=EXTERNAL)], [_flink_build(["readings_stream"])])
        )
        assert not result.is_valid

    def test_a_build_with_no_outputs_does_not_block_and_gets_a_note(self) -> None:
        result = _validate(_contract([_topic(producer=EXTERNAL), _table()], [_sql_build()]))
        assert result.is_valid, result.errors
        assert not result.warnings
        note = next(n for n in result.notes if "producer" in n)
        assert "builds[0] declares no outputs" in note
        assert result.issue_meta[note][0] == "contract_producer_unclear_writer"

    def test_a_build_naming_only_another_expose_gives_no_note(self) -> None:
        result = _validate(
            _contract([_topic(producer=EXTERNAL), _table()], [_sql_build(["readings"])])
        )
        assert not any("producer" in n for n in result.notes)

    def test_a_contract_with_no_builds_is_valid(self) -> None:
        result = _validate(_contract([_topic(producer=EXTERNAL)]))
        assert result.is_valid, result.errors


class TestReadGrantOverATopic:
    """Nothing applies a grant on a Kafka topic, so a declared one must not read as done."""

    @staticmethod
    def _with_grant(permissions: Optional[List[str]]) -> Dict[str, Any]:
        contract = _contract([_topic(producer=EXTERNAL), _table()], [_sql_build(["readings"])])
        grant: Dict[str, Any] = {"principal": "group:analysts@example.com"}
        if permissions is not None:
            grant["permissions"] = permissions
        contract["accessPolicy"] = {"grants": [grant]}
        return contract

    @pytest.mark.parametrize("permissions", [None, ["read"], ["select"], ["query", "write"]])
    def test_a_read_grant_warns(self, permissions: Optional[List[str]]) -> None:
        result = _validate(self._with_grant(permissions))
        assert result.is_valid
        warning = next(w for w in result.warnings if "Kafka topic" in w)
        assert "exposes[0]" in warning
        assert result.issue_meta[warning][0] == "contract_topic_grant_not_enforced"

    def test_a_write_only_grant_does_not(self) -> None:
        assert not _validate(self._with_grant(["write"])).warnings

    def test_no_grant_no_warning(self) -> None:
        assert not _validate(
            _contract([_topic(producer=EXTERNAL), _table()], [_sql_build(["readings"])])
        ).warnings

    def test_a_table_only_contract_does_not_warn(self) -> None:
        contract = _contract([_table()], [_sql_build(["readings"])])
        contract["accessPolicy"] = {"grants": [{"principal": "group:a@example.com"}]}
        assert not _validate(contract).warnings

    @staticmethod
    def _scoped(resources: Any) -> Dict[str, Any]:
        contract = _contract([_topic(producer=EXTERNAL), _table()], [_sql_build(["readings"])])
        contract["accessPolicy"] = {
            "grants": [
                {
                    "principal": "group:analysts@example.com",
                    "permissions": ["read"],
                    "resources": resources,
                }
            ]
        }
        return contract

    def test_a_grant_scoped_to_another_expose_does_not_warn(self) -> None:
        # Issue #1280: the grant names the table only, so nothing reads over the topic.
        result = _validate(self._scoped(["$.exposes[?(@.exposeId=='readings')]"]))
        assert result.is_valid, result.errors
        assert not result.warnings

    @pytest.mark.parametrize(
        "resources",
        [
            ["$.exposes[?(@.exposeId=='readings_stream')]"],
            ['$.exposes[?(@.exposeId == "readings_stream")]'],
            ["$.exposes[*]"],
            ["$.exposes"],
            ["$.exposes[?(@.exposeId=='readings')]", "$.exposes[?(@.exposeId=='readings_stream')]"],
            [],
        ],
    )
    def test_a_grant_whose_scope_covers_the_topic_warns(self, resources: List[str]) -> None:
        result = _validate(self._scoped(resources))
        warning = next(w for w in result.warnings if "Kafka topic" in w)
        assert "exposes[0]" in warning
        assert "remove the grant from this contract" not in warning
        assert result.issue_meta[warning][0] == "contract_topic_grant_not_enforced"

    def test_a_grant_whose_scope_cannot_be_read_warns_by_name(self) -> None:
        result = _validate(self._scoped(["$.datasets[0]"]))
        warning = next(w for w in result.warnings if "Kafka topic" in w)
        assert "'$.datasets[0]'" in warning
        assert result.issue_meta[warning][0] == "contract_topic_grant_not_enforced"

    def test_only_the_covered_topic_warns(self) -> None:
        contract = _contract(
            [_topic(producer=EXTERNAL), _topic("other_stream", producer=EXTERNAL), _table()],
            [_sql_build(["readings"])],
        )
        contract["accessPolicy"] = {
            "grants": [
                {
                    "principal": "group:a@example.com",
                    "resources": ["$.exposes[?(@.exposeId=='other_stream')]"],
                }
            ]
        }
        warnings = [w for w in _validate(contract).warnings if "Kafka topic" in w]
        assert len(warnings) == 1
        assert warnings[0].startswith("exposes[1]")


class TestApplyChoosesAProvider:
    def test_a_marked_topic_is_passed_over(self) -> None:
        contract = _contract([_topic(producer=EXTERNAL), _table()], [_sql_build(["readings"])])
        assert _simple_apply_provider(contract, LOG) == "local"

    def test_the_declared_platform_is_flagged_outside(self) -> None:
        contract = _contract([_topic(producer=EXTERNAL), _table()], [_sql_build(["readings"])])
        lands, _runs = _declared_platforms(contract)
        assert [(w, p, o) for w, p, o in lands] == [
            ("exposes[0].binding.platform", "kafka", True),
            ("exposes[1].binding.platform", "local", False),
        ]

    def test_an_unmarked_topic_is_still_refused(self) -> None:
        contract = _contract([_topic(), _table()], [_sql_build(["readings"])])
        with pytest.raises(CLIError) as exc:
            _simple_apply_provider(contract, LOG)
        assert exc.value.event == "apply_platform_unsupported"
        assert "exposes[0].binding.platform: kafka" in exc.value.context["error"]

    def test_a_mistyped_platform_is_still_refused_when_marked_beside_it(self) -> None:
        # The marker covers the topic it sits on, not the other exposes.
        other = _table("other")
        other["binding"]["platform"] = "kafak"
        contract = _contract([_topic(producer=EXTERNAL), other], [_sql_build(["other"])])
        with pytest.raises(CLIError):
            _simple_apply_provider(contract, LOG)

    def test_the_fix_text_names_producer_first(self) -> None:
        from fluid_build._error_catalog import suggestions_for

        fixes = suggestions_for("apply_platform_unsupported")
        assert "producer: {kind: external}" in fixes[0]
        assert "engine: flink" in fixes[1]


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FLUID_ENV", raising=False)
    monkeypatch.delenv("FLUID_PROVIDER", raising=False)
    return tmp_path


def _apply(contract: Dict[str, Any], *flags: str) -> int:
    Path("contract.fluid.yaml").write_text(yaml.safe_dump(contract, sort_keys=False), "utf-8")
    args = build_parser().parse_args(["apply", "contract.fluid.yaml", *flags, "--yes"])
    return apply_run(args, LOG)


def _landed(root: Path) -> List[str]:
    return sorted(p.name for p in root.rglob("*") if p.suffix in (".csv", ".parquet"))


class TestFluidApply:
    def test_the_table_lands_and_the_topic_is_left_alone(
        self, workspace: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        contract = _contract([_table(), _topic(producer=EXTERNAL)], [_sql_build(["readings"])])
        with caplog.at_level(logging.DEBUG):
            assert _apply(contract) == 0
        landed = _landed(workspace)
        assert "readings.parquet" in landed
        assert not [name for name in landed if name.startswith("readings_stream")]
        assert "Expose output missing path" not in caplog.text

    def test_a_build_with_no_outputs_does_not_land_the_topic(self, workspace: Path) -> None:
        # With no ``outputs`` the build may write any expose; the marker says that one is
        # written elsewhere, so it is not landed as a placeholder file.
        contract = _contract([_topic(producer=EXTERNAL), _table()], [_sql_build()])
        assert _apply(contract) == 0
        assert "readings_stream.csv" not in _landed(workspace)

    def test_a_contract_with_only_the_marked_topic_applies_and_lands_nothing(
        self, workspace: Path
    ) -> None:
        assert _apply(_contract([_topic(producer=EXTERNAL)])) == 0
        assert _landed(workspace) == []

    def test_the_same_contract_without_the_marker_is_refused(self, workspace: Path) -> None:
        with pytest.raises(CLIError) as exc:
            _apply(_contract([_topic()]))
        assert exc.value.event == "apply_platform_unsupported"
        assert _landed(workspace) == []


class TestTheLocalPlannerNeverGivesAMarkedExposeAPath:
    def test_no_materialize_action_and_no_placeholder(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        from fluid_build.providers.local.planner import plan_actions

        contract = _contract([_topic(producer=EXTERNAL), _table()], [_sql_build()])
        with caplog.at_level(logging.DEBUG):
            actions = plan_actions(contract, LOG)
        materialized = [a["resource_id"] for a in actions if a["op"] == "materialize"]
        assert "readings_stream" not in materialized
        assert "readings" in materialized
        assert "Expose output missing path" not in caplog.text

    def test_without_the_marker_a_build_with_no_outputs_is_still_ambiguous(self) -> None:
        from fluid_build.providers.local.planner import plan_actions
        from fluid_build.util.contract import BuildOutputsError

        contract = _contract([_topic(), _table()], [_sql_build()])
        with pytest.raises(BuildOutputsError) as exc:
            plan_actions(contract, LOG)
        assert exc.value.code == "build_outputs_undeclared"


class TestOdcsExport:
    """ODCS has no field for the marker, so it rides in ``fluidExtras`` like every
    FLUID-native key, and comes back on import."""

    def test_the_marker_survives_a_round_trip(self) -> None:
        from fluid_build.providers.odcs import OdcsProvider

        provider = OdcsProvider()
        contract = _contract([_topic(producer=EXTERNAL), _table()], [_sql_build(["readings"])])
        odcs = provider.render(contract)
        carried = [
            p for p in (odcs.get("customProperties") or []) if p.get("property") == "fluidExtras"
        ]
        assert carried and "external" in yaml.safe_dump(carried[0]["value"])
        again = provider.import_contract(odcs)
        topic = next(e for e in again["exposes"] if e["exposeId"] == "readings_stream")
        assert topic["producer"] == EXTERNAL


class TestPolicyCompileSaysWhyForATopic:
    def test_the_warning_names_the_expose_and_the_broker(self) -> None:
        from fluid_build.policy.compiler import compile_policy

        contract = _contract([_topic(producer=EXTERNAL)])
        contract["accessPolicy"] = {"grants": [{"principal": "group:a@example.com"}]}
        _bindings, warnings = compile_policy(contract)
        assert any(
            w.startswith("Unsupported platform/format: kafka/kafka_topic")
            and "'readings_stream'" in w
            and "ACLs" in w
            for w in warnings
        )


def _materialized(contract: Dict[str, Any]) -> List[str]:
    from fluid_build.providers.local.planner import plan_actions

    return [a["resource_id"] for a in plan_actions(contract, LOG) if a["op"] == "materialize"]


def _masking_exposes(contract: Dict[str, Any]) -> List[str]:
    from fluid_build.providers.local.planner import local_masking_exposes

    return [m.expose_id for m in local_masking_exposes(contract)]


def _output_exposes(contract: Dict[str, Any]) -> List[str]:
    from fluid_build.util.contract import build_output_exposes

    return [e["exposeId"] for e in build_output_exposes(contract, contract["builds"][0])]


def _writers(contract: Dict[str, Any]) -> List[str]:
    from fluid_build.util.contract import builds_writing_expose

    return [b["id"] for b in builds_writing_expose("readings_stream", contract["builds"])]


def _unscheduled(contract: Dict[str, Any]) -> bool:
    from fluid_build.util.contract import has_only_unscheduled_builds

    return has_only_unscheduled_builds(contract)


def _lands(contract: Dict[str, Any]) -> List[Any]:
    return [(w, p, o) for w, p, o in _declared_platforms(contract)[0]]


#: Each reader of "who writes this expose" or "what does this build write", asked about one
#: topic beside one table (the topic is listed second). ``unmarked`` is what the reader said
#: before the marker existed, a build naming both exposes; ``marked`` is the answer once the
#: topic says something else writes it, which validate allows only with the build naming just
#: the table.
_READERS = [
    ("written_outside_forge", lambda c: written_outside_forge(c, "readings_stream"), False, True),
    (
        "declared platforms",
        lambda c: [o for _w, _p, o in _lands(c)],
        [False, False],
        [False, True],
    ),
    ("local planner, materialized", _materialized, ["readings", "readings_stream"], ["readings"]),
    ("local masking exposes", _masking_exposes, [], []),
    ("builds writing the topic", _writers, ["job"], []),
    ("build outputs, named", _output_exposes, ["readings", "readings_stream"], ["readings"]),
    ("only unscheduled builds", _unscheduled, False, False),
]


class TestEveryReaderOfTheExposeQuestion:
    """A marked topic changes the answers that are about who writes the expose, and no other."""

    @staticmethod
    def _pair(marked: bool) -> Dict[str, Any]:
        topic = _topic(producer=EXTERNAL if marked else None)
        build = _sql_build(["readings", "readings_stream"] if not marked else ["readings"], "job")
        return _contract([_table(), topic], [build])

    @pytest.mark.parametrize("name, read, unmarked, marked", _READERS, ids=[r[0] for r in _READERS])
    def test_unmarked_answers_are_as_before(self, name, read, unmarked, marked) -> None:
        assert read(self._pair(False)) == unmarked

    @pytest.mark.parametrize("name, read, unmarked, marked", _READERS, ids=[r[0] for r in _READERS])
    def test_marked_answers_move_only_where_the_marker_belongs(
        self, name, read, unmarked, marked
    ) -> None:
        assert read(self._pair(True)) == marked


class TestGenerateSchedule:
    def test_a_marked_expose_gets_no_task_and_no_asset(
        self, workspace: Path, capsys: pytest.CaptureFixture
    ) -> None:
        from fluid_build.cli import main

        build = _sql_build(["readings"], "load_readings")
        build["execution"] = {
            "trigger": {"type": "schedule", "cron": "0 2 * * *"},
            "runtime": {"platform": "local"},
        }
        contract = _contract([_table(), _topic(producer=EXTERNAL)], [build])
        Path("contract.fluid.yaml").write_text(yaml.safe_dump(contract, sort_keys=False), "utf-8")
        assert main(["generate", "schedule", "contract.fluid.yaml", "-o", "dags"]) == 0
        capsys.readouterr()
        dag = next(Path("dags").glob("*.py")).read_text("utf-8")
        assert "load_readings" in dag
        assert "readings_stream" not in dag


def _scheduled(build: Dict[str, Any]) -> Dict[str, Any]:
    build["execution"] = {
        "trigger": {"type": "schedule", "cron": "0 2 * * *"},
        "runtime": {"platform": "local"},
    }
    return build


class TestABuildWithNoOutputsBesideAMarkedTopic:
    """A build with no ``outputs`` counts as writing every expose, which is the case most
    likely to make a reader treat a marked topic as written by forge-cli. Each reader of
    ``builds_writing_expose`` that can see a Kafka topic is pinned here; the others take
    only exposes bound to their own cloud, which a Kafka binding never is."""

    @staticmethod
    def _contract() -> Dict[str, Any]:
        topic = _topic(producer=EXTERNAL)
        topic["policy"] = {
            "privacy": {"masking": [{"column": "meter_id", "strategy": "hash"}]},
        }
        return _contract([_table(), topic], [_scheduled(_sql_build())])

    def test_the_airflow_dag_declares_no_asset_for_the_topic(
        self, workspace: Path, capsys: pytest.CaptureFixture
    ) -> None:
        from fluid_build.cli import main

        Path("contract.fluid.yaml").write_text(yaml.safe_dump(self._contract(), sort_keys=False))
        assert main(["generate", "schedule", "contract.fluid.yaml", "-o", "dags"]) == 0
        capsys.readouterr()
        dag = next(Path("dags").glob("*.py")).read_text("utf-8")
        assert "readings_job" in dag
        assert "readings_stream" not in dag
        assert "/readings'" in dag  # the table's own asset is still declared

    def test_a_dataset_trigger_on_the_topic_names_no_forge_writer(self) -> None:
        from fluid_build.schedulers.airflow.fluid_apply import scheduled_dags

        contract = self._contract()
        contract["builds"].append(
            {
                "id": "react",
                "pattern": "embedded-logic",
                "engine": "sql",
                "outputs": ["readings"],
                "properties": {"sql": "SELECT 1 AS meter_id"},
                "execution": {
                    "trigger": {
                        "type": "dataset",
                        "datasets": [{"productId": contract["id"], "exposeId": "readings_stream"}],
                    },
                    "runtime": {"platform": "local"},
                },
            }
        )
        # The topic is updated by its producer, not by a task of this product: the trigger
        # is accepted, where a table nothing updates is refused ("would never fire").
        assert scheduled_dags(contract)

    def test_no_databricks_job_is_provisioned_for_it(self) -> None:
        from fluid_build.build_runners.base import _writes_a_databricks_table

        contract = self._contract()
        assert _writes_a_databricks_table(contract, contract["builds"][0]) is False

    def test_the_masking_note_names_the_producer_and_no_build(self) -> None:
        from fluid_build.iac.masking_gate import _noted_cloud, masking_findings

        contract = self._contract()
        assert _noted_cloud(contract["exposes"][1]["binding"]) is None
        ((note, fix),) = masking_findings(contract)
        assert note.startswith("exposes[readings_stream]: ")
        assert "the producer outside forge-cli that writes this expose (meter gateway)" in fix
        assert fix in note and "build" not in note

    @pytest.mark.parametrize("platform", ["aws", "gcp", "kafka", "local"])
    def test_so_it_does_for_a_stream_on_any_target(self, platform: str) -> None:
        from fluid_build.iac.masking_gate import masking_notes

        contract = self._contract()
        contract["exposes"][1].update(kind="stream", producer={"kind": "external"})
        contract["exposes"][1]["binding"]["platform"] = platform
        (note,) = masking_notes(contract)
        assert f"masking (meter_id) on {platform}. Treat these columns in the producer" in note
        assert "that writes this expose, and look" in note and "build" not in note

    def test_a_topic_that_a_flink_build_writes_keeps_the_build(self) -> None:
        from fluid_build.iac.masking_gate import masking_notes

        contract = self._contract()
        del contract["exposes"][1]["producer"]
        contract["builds"] = [_flink_build(["readings_stream"])]
        (note,) = masking_notes(contract)
        assert "Treat these columns in the build that writes this expose" in note

    @pytest.mark.parametrize("cloud", ["databricks", "aws", "gcp", "snowflake"])
    def test_a_kafka_binding_is_no_cloud_expose(self, cloud: str) -> None:
        from fluid_build.iac.provider_match import is_cloud

        assert is_cloud(_topic(producer=EXTERNAL)["binding"], cloud) is False

    def test_the_local_planner_plans_the_table_only(self) -> None:
        assert _materialized(self._contract()) == ["readings"]


class TestDefectsFoundInReview:
    def test_a_builds_value_that_is_no_list_does_not_crash_validate(self) -> None:
        contract = _contract([_topic(producer=EXTERNAL)])
        contract["builds"] = 5
        errors = _validate(contract).errors
        assert errors and not any("not iterable" in e for e in errors)

    def test_an_access_policy_that_is_no_object_does_not_crash_validate(self) -> None:
        contract = _contract([_table()], [_sql_build(["readings"])])
        contract["accessPolicy"] = "x"
        errors = _validate(contract).errors
        assert errors and not any("has no attribute" in e for e in errors)

    @pytest.mark.parametrize("platform, fmt", [("aws", "kafka_topic"), ("kafka", "s3_file")])
    def test_the_grant_warning_only_covers_what_the_compiler_cannot_grant(
        self, platform: str, fmt: str
    ) -> None:
        topic = _topic()
        topic["binding"].update({"platform": platform, "format": fmt})
        topic["binding"]["location"] = {"bucket": "b", "path": "x/y"}
        contract = _contract([topic])
        contract["accessPolicy"] = {"grants": [{"principal": "group:a@example.com"}]}
        assert not [w for w in _validate(contract).warnings if "Kafka topic" in w]

    def test_a_stage_output_that_names_the_marked_expose_is_an_error(self) -> None:
        build = {
            "id": "staged",
            "pattern": "multi-stage",
            "engine": "sql",
            "properties": {
                "stages": [
                    {
                        "name": "s1",
                        "outputs": ["readings_stream", "readings"],
                        "properties": {"sql": "SELECT 1 AS meter_id"},
                    }
                ]
            },
        }
        result = _validate(_contract([_topic(producer=EXTERNAL), _table()], [build]))
        assert any("builds[0] names 'readings_stream'" in e for e in result.errors)

    def test_a_helper_multi_stage_build_beside_a_marked_only_contract_applies(
        self, workspace: Path
    ) -> None:
        helper = {
            "id": "helper",
            "pattern": "multi-stage",
            "engine": "sql",
            "properties": {
                "stages": [
                    {"name": "s1", "outputs": ["tmp"], "properties": {"sql": "SELECT 1 AS a"}}
                ]
            },
        }
        assert _apply(_contract([_topic(producer=EXTERNAL)], [helper])) == 0
