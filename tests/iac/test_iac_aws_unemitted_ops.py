# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A planned AWS op the OpenTofu emitter does not translate is never dropped without a word.

``orchestration.engine: airflow`` (or ``mwaa``) with a schedule made the AWS
planner promise an ``mwaa.ensure_environment`` in ``plan.json``, and the
emitter's ``_emit_from_actions`` had no branch for it: ``main.tf.json`` held no
``aws_mwaa_environment``, ``fluid apply`` reported success, and no Airflow
environment existed. OpenTofu is the only AWS apply engine, so nothing else
created it either.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any, Dict

import pytest

from fluid_build._errors import AwsScheduleRunsNoBuildError
from fluid_build.cli import generate_iac
from fluid_build.cli._common import CLIError
from fluid_build.iac import build_module, get_iac_plugin, shadow_compare
from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.iac.providers.aws import (
    _ACTION_EMITTERS,
    _MWAA_OP,
    _OPS_NOT_YET_EMITTED,
    _OPS_OWNED_ELSEWHERE,
    _UNEMITTED_OPS,
)
from fluid_build.iac.shadow import native_logical_resources
from fluid_build.providers.aws.provider import AwsProvider
from fluid_build.providers.base import ProviderError
from tests.iac.test_iac_generate_offline import _args, _write, no_aws  # noqa: F401 (fixture)
from tests.iac.test_iac_generate_offline import _orders as _contract

pytestmark = [pytest.mark.unit, pytest.mark.provider]

ACCOUNT = "123456789012"
_AWS_LOGGER = "fluid_build.iac.providers.aws"


def _aws():
    return get_iac_plugin("aws")


def _planned(contract: Dict[str, Any]) -> list:
    """The real AWS planner's actions — the same call ``fluid apply`` makes."""
    provider = AwsProvider(account_id=ACCOUNT, region="us-east-1", logger=logging.getLogger("t"))
    return list(provider.plan(contract))


class TestMwaaEnvironmentIsRefused:
    def test_the_op_is_refused_with_its_environment_and_a_way_out(self):
        with pytest.raises(UnsupportedBindingError) as excinfo:
            _aws().emit(
                _contract(),
                [{"op": "mwaa.ensure_environment", "environment_name": "mwaa-orders"}],
            )
        err = excinfo.value
        assert err.kind == "mwaa-environment-not-emitted"
        assert "mwaa-orders" in str(err)
        assert "network_configuration" in str(err)
        assert err.remediation, "the CLI renders these as next steps"
        (keep_airflow,) = [step for step in err.remediation if "schedule-sync" in step]
        assert "create the MWAA environment 'mwaa-orders' yourself" in keep_airflow
        # MWAA's schedule-sync dispatch reads --destination, never --environment-name.
        assert "--scheduler mwaa --dags-dir dags --destination s3://" in keep_airflow
        assert "--environment-name" not in keep_airflow
        (without,) = [step for step in err.remediation if step.startswith("To schedule without")]
        assert "amend-and-build" in without and "fluid generate schedule" in without
        assert "'none'" not in without and "EventBridge" not in without
        assert without.startswith("To schedule without an MWAA environment from forge")

    def test_the_printed_keep_airflow_commands_run_as_printed(self, tmp_path):
        """The DAG goes into dags/<contract id>/: schedule-sync's default
        (product delete scope) refuses a loose file at the top of --dags-dir."""
        from fluid_build.cli.schedule_sync import _product_scopes

        with pytest.raises(UnsupportedBindingError) as excinfo:
            _aws().emit(_contract(orchestration=_AIRFLOW), [])
        (keep_airflow,) = [step for step in excinfo.value.remediation if "schedule-sync" in step]
        output = re.search(r"--output (\S+?)`", keep_airflow).group(1)
        assert output == "dags/offline_orders"
        dag = tmp_path / output / "offline_orders_dag.py"
        dag.parent.mkdir(parents=True)
        dag.write_text("# generated\n")
        assert _product_scopes(tmp_path / "dags") == ["offline_orders"]

    def test_an_id_schedule_sync_cannot_use_as_a_directory_prints_a_placeholder(self):
        with pytest.raises(UnsupportedBindingError) as excinfo:
            _aws().emit(_contract(id="sales orders/v1", orchestration=_AIRFLOW), [])
        (keep_airflow,) = [step for step in excinfo.value.remediation if "schedule-sync" in step]
        assert "--output dags/<product-id>`" in keep_airflow

    @pytest.mark.parametrize("engine", ["airflow", "mwaa"])
    def test_the_planned_path_fails_before_a_module_is_built(self, engine):
        contract = _contract(orchestration={"engine": engine, "schedule": "0 * * * *"})
        actions = _planned(contract)
        # The plan promises the environment: provider.py calls _plan_schedule
        # unconditionally, so this is the path `fluid apply` takes.
        assert any(a.get("op") == "mwaa.ensure_environment" for a in actions)
        with pytest.raises(UnsupportedBindingError) as excinfo:
            build_module(_aws(), contract, actions=actions)
        assert excinfo.value.kind == "mwaa-environment-not-emitted"
        assert "mwaa-offline_orders" in str(excinfo.value)

    def test_a_named_existing_environment_is_still_refused(self):
        # orchestration.mwaa.environmentName names the environment, but the
        # planned op still asks for it to exist — OpenTofu cannot ensure that.
        contract = _contract(
            orchestration={
                "engine": "airflow",
                "schedule": "0 * * * *",
                "mwaa": {
                    "environmentName": "shared-airflow",
                    "dagS3Path": "s3://shared-airflow-dags/dags/",
                },
            }
        )
        # Both paths: the plan's op, and no plan at all (the planner failed).
        for actions in (_planned(contract), []):
            with pytest.raises(UnsupportedBindingError) as excinfo:
                build_module(_aws(), contract, actions=actions)
            err = excinfo.value
            assert "shared-airflow" in str(err)
            # The user already runs it: the way out pushes the DAG to the
            # folder the contract says it reads, and does not say to create one.
            (keep_airflow,) = [step for step in err.remediation if "schedule-sync" in step]
            assert "names the existing MWAA environment 'shared-airflow'" in keep_airflow
            assert "--destination s3://shared-airflow-dags/dags/" in keep_airflow
            assert "yourself" not in keep_airflow

    def test_a_control_character_in_the_dag_path_is_not_printed(self):
        contract = _contract(
            orchestration={**_AIRFLOW, "mwaa": {"dagS3Path": "s3://b/dags/\x1b[2J"}}
        )
        with pytest.raises(UnsupportedBindingError) as excinfo:
            _aws().emit(contract, [])
        assert not any("\x1b" in step for step in excinfo.value.remediation)

    def test_a_schedule_without_airflow_is_refused_by_the_planner(self):
        contract = _contract(orchestration={"schedule": "rate(1 hour)"})
        with pytest.raises(AwsScheduleRunsNoBuildError):
            _planned(contract)

    def test_no_orchestration_is_unaffected(self):
        contract = _contract()
        module = json.loads(build_module(_aws(), contract, actions=_planned(contract)))
        assert set(module["resource"]) == {
            "aws_glue_catalog_database",
            "aws_glue_catalog_table",
            "aws_s3_bucket",
        }


class TestGenerateIac:
    @pytest.fixture(autouse=True)
    def _account(self, no_aws: None, monkeypatch: pytest.MonkeyPatch) -> None:
        # After no_aws, which clears it: the EventBridge path names the account.
        monkeypatch.setenv("AWS_ACCOUNT_ID", ACCOUNT)

    def _run(self, tmp_path: Path, contract: Dict[str, Any]) -> Path:
        out = tmp_path / "out"
        generate_iac.run(_args(_write(tmp_path, contract), out), logging.getLogger("t"))
        return out

    def test_airflow_with_a_schedule_is_a_typed_cli_error(self, tmp_path):
        contract = _contract(orchestration={"engine": "airflow", "schedule": "0 * * * *"})
        with pytest.raises(CLIError) as excinfo:
            self._run(tmp_path, contract)
        error = excinfo.value
        assert (error.event, error.context["kind"]) == (
            "unsupported_binding",
            "mwaa-environment-not-emitted",
        )
        assert any("schedule-sync" in step for step in error.context["remediation"])
        # Refused before the output directory is even created.
        assert not (tmp_path / "out").exists()

    def test_a_schedule_without_airflow_is_refused_and_writes_nothing(self, tmp_path):
        with pytest.raises(AwsScheduleRunsNoBuildError):
            schedule = {"engine": "none", "schedule": "rate(1 hour)"}
            self._run(tmp_path, _contract(orchestration=schedule))
        assert not (tmp_path / "out").exists()


class TestEveryOtherOp:
    # A non-string op is named too, not a TypeError from hashing it.
    @pytest.mark.parametrize(
        ("action", "named"),
        [
            ({"op": "glue.ensure_crawler", "id": "c"}, "op='glue.ensure_crawler' id='c'"),
            ({"id": "x"}, "op=None id='x'"),
            ({"id": "x", "op": ["glue", "ensure_job"]}, "op=['glue', 'ensure_job'] id='x'"),
        ],
    )
    def test_an_op_with_no_translation_is_named_in_a_warning(self, action, named, caplog):
        caplog.set_level(logging.WARNING, logger=_AWS_LOGGER)
        resources = _aws().emit(_contract(), [action])
        # The data plane is still emitted: the op is named, not fatal.
        assert "aws_glue_catalog_table" in resources
        (record,) = [r for r in caplog.records if "planned_op_not_emitted" in r.getMessage()]
        assert named in record.getMessage()

    def test_a_control_character_in_an_op_does_not_reach_the_terminal(self, caplog):
        caplog.set_level(logging.WARNING, logger=_AWS_LOGGER)
        _aws().emit(_contract(), [{"op": "x\x1b[31m", "id": "i\x1b[0m"}])
        (record,) = [r for r in caplog.records if "planned_op_not_emitted" in r.getMessage()]
        assert "\x1b" not in record.getMessage()
        assert "x\\x1b[31m" in record.getMessage()

    @pytest.mark.parametrize(
        "op",
        [
            # The data plane: emit() derives these from exposes[].
            "s3.ensure_bucket",
            "glue.ensure_database",
            "glue.ensure_table",
            "glue.ensure_iceberg_table",
            # Build steps the build runners execute, never provisioned.
            "dbt.prepare_profile",
            "athena.execute_query",
            # The pre-replace backup the apply's rollback writer records.
            "aws.s3.copy_prefix",
        ],
    )
    def test_an_op_provisioned_or_run_elsewhere_passes_quietly(self, op, caplog):
        caplog.set_level(logging.WARNING, logger=_AWS_LOGGER)
        _aws().emit(_contract(), [{"op": op, "id": "a"}])
        assert not [r for r in caplog.records if op in r.getMessage()]

    @pytest.mark.parametrize("op", sorted(_OPS_NOT_YET_EMITTED))
    def test_a_known_op_with_no_emitter_is_refused_with_its_source_and_a_way_out(self, op):
        """usteZAAb: an apply that exits 0 without the access policy, view or schedule
        the contract declares reports a promise the tool does not keep."""
        with pytest.raises(UnsupportedBindingError) as excinfo:
            _aws().emit(_contract(), [{"op": op, "id": "a"}])
        err = excinfo.value
        assert err.kind == "aws-op-not-emitted"
        assert op in str(err) and "from " in str(err)
        assert err.remediation

    def test_every_unemitted_op_is_named_at_once(self):
        ops = sorted(_OPS_NOT_YET_EMITTED)
        with pytest.raises(UnsupportedBindingError) as excinfo:
            _aws().emit(_contract(), [{"op": op, "id": op} for op in ops])
        assert all(op in str(excinfo.value) for op in ops)

    # A task's ``s3.ensure_bucket`` names a bucket exposes[] may not declare.
    @pytest.mark.parametrize("op", ["glue.run_job", "s3.ensure_bucket"])
    def test_an_orchestration_task_is_named_in_a_warning(self, op, caplog):
        caplog.set_level(logging.WARNING, logger=_AWS_LOGGER)
        task = {
            "id": "task_1",
            "op": op,
            "orchestration": {"task_id": "task_1", "depends_on": [], "engine": "airflow"},
        }
        _aws().emit(_contract(), [task])
        (record,) = [r for r in caplog.records if op in r.getMessage()]
        assert "aws_orchestration_task_not_emitted" in record.getMessage()


_AIRFLOW = {"engine": "airflow", "schedule": "0 * * * *"}


def _upper_case_table() -> Dict[str, Any]:
    """Valid to ``fluid validate``; the AWS planner's Glue name check refuses it."""
    contract = _contract(orchestration=dict(_AIRFLOW))
    contract["exposes"][0]["binding"]["location"]["table"] = "Orders"
    return contract


def _cyclic_tasks() -> Dict[str, Any]:
    """``orchestration.tasks`` that depend on each other: the planner raises."""
    task = {"type": "provider_action", "action": "aws.glue.run_job", "params": {}}
    return _contract(
        orchestration={
            **_AIRFLOW,
            "tasks": [
                {**task, "taskId": "a", "dependsOn": ["b"]},
                {**task, "taskId": "b", "dependsOn": ["a"]},
            ],
        }
    )


class TestThePlannerFailing:
    """The planner failing on another field does not let the environment drop.

    ``native_actions`` returned ``[]`` when the native planner raised something
    that is not a refusal, so the emitter saw no ``mwaa.ensure_environment`` and
    wrote the data plane alone, exit 0. The emitter reads the contract for it too.
    """

    @pytest.mark.parametrize("make", [_upper_case_table, _cyclic_tasks], ids=["glue-name", "cycle"])
    def test_the_contract_is_refused_without_a_plan(self, make):
        contract = make()
        with pytest.raises(ProviderError):
            _planned(contract)
        with pytest.raises(UnsupportedBindingError) as excinfo:
            _aws().emit(contract, [])
        assert excinfo.value.kind == "mwaa-environment-not-emitted"
        assert "mwaa-offline_orders" in str(excinfo.value)

    def test_generate_iac_is_refused(self, no_aws, monkeypatch, tmp_path):
        monkeypatch.setenv("AWS_ACCOUNT_ID", ACCOUNT)
        out = tmp_path / "out"
        with pytest.raises(CLIError) as excinfo:
            generate_iac.run(
                _args(_write(tmp_path, _upper_case_table()), out), logging.getLogger("t")
            )
        # The planner ran and refused its own plan, so ``native_actions`` raises
        # it (``PlanValidationError``) before the emitter's backstop is reached;
        # the cycle case, a planner failure that is not a refusal of the plan,
        # still gets that backstop (above).
        assert excinfo.value.event == "generate_iac_failed"
        assert "Plan validation failed" in excinfo.value.context["error"]
        assert not out.exists()

    @pytest.mark.parametrize(
        "orchestration",
        [
            None,
            {"schedule": "rate(1 hour)"},
            {"engine": "airflow"},
            # The planner does not strip the engine: this one is EventBridge.
            {"engine": "airflow ", "schedule": "0 * * * *"},
            {"engine": None, "schedule": "0 * * * *"},
        ],
    )
    def test_a_contract_that_asks_for_no_mwaa_still_emits_without_a_plan(self, orchestration):
        contract = _contract() if orchestration is None else _contract(orchestration=orchestration)
        assert "aws_glue_catalog_table" in _aws().emit(contract, [])

    @pytest.mark.parametrize("engine", ["AIRFLOW", "mwaa"])
    def test_the_engine_is_matched_as_the_planner_matches_it(self, engine):
        contract = _contract(orchestration={"engine": engine, "schedule": "0 * * * *"})
        assert any(a.get("op") == _MWAA_OP for a in _planned(contract))
        with pytest.raises(UnsupportedBindingError):
            _aws().emit(contract, [])


def _two_clouds(other: str) -> Dict[str, Any]:
    """A contract whose first expose is on ``other`` and whose second is on AWS."""
    contract = _contract()
    first = {
        "gcp": {
            "platform": "gcp",
            "format": "bigquery_table",
            "location": {"project": "p-1", "dataset": "ds", "table": "t", "region": "US"},
        },
        "snowflake": {
            "platform": "snowflake",
            "format": "snowflake_table",
            "location": {"database": "DB", "schema": "S", "table": "T", "account": "acct"},
        },
    }[other]
    contract["exposes"].insert(
        0,
        {
            "exposeId": f"{other}_orders",
            "kind": "table",
            "binding": first,
            "contract": {"schema": [{"name": "id", "type": "string"}]},
        },
    )
    return contract


class TestAMultiCloudContract:
    """``--provider aws`` on a contract whose first expose is on another cloud.

    ``native_actions`` plans with the first expose's provider, so that cloud's
    ops reach the AWS emitter. Refusing them as unknown AWS ops failed the AWS
    half of the contract, which the ambiguous-provider error tells the user to
    apply with ``--provider aws``.
    """

    @pytest.mark.parametrize("other", ["gcp", "snowflake"])
    def test_generate_iac_writes_the_aws_module(self, other, no_aws, monkeypatch, tmp_path):
        monkeypatch.setenv("AWS_ACCOUNT_ID", ACCOUNT)
        out = tmp_path / "out"
        args = _args(_write(tmp_path, _two_clouds(other)), out)
        args.provider = "aws"
        generate_iac.run(args, logging.getLogger("t"))
        module = json.loads((out / "main.tf.json").read_text(encoding="utf-8"))
        assert {"aws_glue_catalog_table", "aws_s3_bucket"} <= set(module["resource"])

    def test_another_clouds_op_is_named_not_refused(self, caplog):
        caplog.set_level(logging.WARNING, logger=_AWS_LOGGER)
        resources = _aws().emit(
            _two_clouds("gcp"), [{"op": "bq.ensure_dataset", "id": "dataset_ds"}]
        )
        assert "aws_glue_catalog_table" in resources
        (record,) = [r for r in caplog.records if "bq.ensure_dataset" in r.getMessage()]
        assert record.levelno == logging.WARNING

    @pytest.mark.parametrize("other", ["gcp", "snowflake"])
    def test_airflow_is_refused_though_another_cloud_planned(
        self, other, no_aws, monkeypatch, tmp_path
    ):
        # The first expose's planner runs and returns its own ops, so the AWS
        # planner that plans the environment never does: the refusal must
        # follow the contract's request, not the ops that came back.
        monkeypatch.setenv("AWS_ACCOUNT_ID", ACCOUNT)
        contract = _two_clouds(other)
        contract["orchestration"] = dict(_AIRFLOW)
        out = tmp_path / "out"
        args = _args(_write(tmp_path, contract), out)
        args.provider = "aws"
        with pytest.raises(CLIError) as excinfo:
            generate_iac.run(args, logging.getLogger("t"))
        assert (excinfo.value.event, excinfo.value.context["kind"]) == (
            "unsupported_binding",
            "mwaa-environment-not-emitted",
        )
        assert not out.exists()

    @pytest.mark.parametrize(
        "foreign",
        [
            [{"op": "bq.ensure_dataset", "id": "dataset_ds"}],
            [{"op": "sf.table.ensure", "id": "t"}],
            # FLUID_PROVIDER=local plans with LocalProvider.
            [{"op": "materialize", "id": "m"}],
        ],
        ids=["gcp", "snowflake", "local"],
    )
    def test_another_clouds_ops_do_not_stand_in_for_the_environment(self, foreign):
        contract = _two_clouds("gcp")
        contract["orchestration"] = dict(_AIRFLOW)
        with pytest.raises(UnsupportedBindingError) as excinfo:
            _aws().emit(contract, foreign)
        assert excinfo.value.kind == "mwaa-environment-not-emitted"
        assert "mwaa-offline_orders" in str(excinfo.value)


_AWS_PLANNER = Path(generate_iac.__file__).resolve().parents[1] / "providers" / "aws"
_OP_LITERAL = re.compile(r"""["']op["']\s*:\s*["']([A-Za-z0-9_.]+)["']""")


def _classified() -> set:
    return set(_ACTION_EMITTERS) | _OPS_OWNED_ELSEWHERE | _OPS_NOT_YET_EMITTED | {_MWAA_OP}


class TestThePlannerVocabulary:
    """Every op the AWS planner can produce is emitted or classified.

    The two allowlists in ``iac/providers/aws.py`` are a second copy of the
    planner's vocabulary; this is what ties them together, the way dbt-core's
    adapter tests assert every materialization an adapter ships is handled.
    An op this fails on is warned about at apply, never provisioned.
    """

    def test_every_op_literal_in_the_planner_is_classified(self):
        found = {}
        for path in sorted(_AWS_PLANNER.rglob("*.py")):
            if "tests" in path.relative_to(_AWS_PLANNER).parts:
                continue
            for op in _OP_LITERAL.findall(path.read_text(encoding="utf-8")):
                found.setdefault(op, path.relative_to(_AWS_PLANNER).as_posix())
        # The scan must see the planner, or it proves nothing.
        assert {"glue.ensure_table", _MWAA_OP, "aws.s3.copy_prefix"} <= set(found)
        unclassified = {op: where for op, where in found.items() if op not in _classified()}
        assert unclassified == {}, (
            "planner ops the AWS OpenTofu emitter neither emits nor classifies: add each to "
            "_ACTION_EMITTERS, _OPS_OWNED_ELSEWHERE or _OPS_NOT_YET_EMITTED"
        )

    def test_a_destructive_plan_is_classified(self):
        # mode="replace" adds the phase-3 snapshot ops the default plan skips.
        contract = _contract()
        contract["exposes"][0]["binding"]["format"] = "glue_table"
        actions = AwsProvider(
            account_id=ACCOUNT, region="us-east-1", logger=logging.getLogger("t")
        ).plan(contract, mode="replace")
        ops = {a.get("op") for a in actions}
        assert "aws.s3.copy_prefix" in ops
        assert ops - _classified() == set()
        # And the emitter takes the whole plan: nothing refused, nothing unknown.
        json.loads(build_module(_aws(), contract, actions=actions))

    def test_the_lists_do_not_overlap(self):
        lists = [set(_ACTION_EMITTERS), set(_OPS_OWNED_ELSEWHERE), set(_OPS_NOT_YET_EMITTED)]
        assert sum(len(x) for x in lists) == len(set().union(*lists))
        assert not any(_MWAA_OP in x for x in lists)


class TestShadow:
    def test_an_environment_op_is_a_logical_resource(self):
        # Were the refusal ever removed, --shadow would report the dropped
        # environment as a native-only gap instead of leaving it out.
        found = native_logical_resources(
            [{"op": "mwaa.ensure_environment", "environment_name": "mwaa-orders"}]
        )
        assert {(r.kind, r.identity) for r in found} == {("environment", "mwaa-orders")}

    def test_shadow_compare_surfaces_the_refusal(self):
        with pytest.raises(UnsupportedBindingError):
            shadow_compare(
                _contract(),
                plugin=_aws(),
                native_actions=[{"op": "mwaa.ensure_environment", "environment_name": "e"}],
            )


# ── usteZAAb: refused at validate and plan too, from the planner's own ops ──


def _policies(contract: Dict[str, Any]) -> Dict[str, Any]:
    """``metadata.policies`` on an expose whose binding names ``binding.database``: the
    planner plans ``iam.bind_glue_database`` for it."""
    contract.setdefault("metadata", {})["policies"] = {"read": ["role:analysts"]}
    contract["exposes"][0]["binding"]["database"] = "orders_db"
    return contract


def _view(contract: Dict[str, Any]) -> Dict[str, Any]:
    expose = contract["exposes"][0]
    expose["kind"] = "view"
    expose["binding"]["query"] = "SELECT 1 AS one"
    return contract


def _scheduled(contract: Dict[str, Any]) -> Dict[str, Any]:
    contract["execution"] = {"trigger": {"type": "schedule", "schedule": "0 * * * *"}}
    return contract


def _s3_policies(contract: Dict[str, Any]) -> Dict[str, Any]:
    contract.setdefault("metadata", {})["policies"] = {"read": ["role:analysts"]}
    contract["exposes"][0]["binding"] = {"platform": "s3", "bucket": "orders-raw"}
    return contract


def _redshift(contract: Dict[str, Any]) -> Dict[str, Any]:
    contract["exposes"][0]["binding"] = {
        "platform": "redshift",
        "cluster": "c",
        "schema": "sales",
        "table": "orders",
    }
    return contract


_PLANNED_BY = [
    (_policies, "iam.bind_glue_database"),
    (_s3_policies, "iam.bind_s3_bucket"),
    (_view, "athena.create_view"),
    (_redshift, "redshift.ensure_schema"),
    (_redshift, "redshift.ensure_table"),
    (_scheduled, "events.ensure_schedule"),
]


class TestRefusedBeforeApply:
    @pytest.mark.parametrize(("shape", "op"), _PLANNED_BY)
    def test_the_real_planner_plans_the_op(self, shape, op):
        assert op in {a.get("op") for a in _planned_raw(shape(_contract()))}

    @pytest.mark.parametrize(("shape", "op"), _PLANNED_BY)
    def test_fluid_plan_refuses_it(self, shape, op):
        """``fluid plan`` runs ``AwsProvider.plan``; a :class:`PlanValidationError` is
        what ``generate iac`` and ``apply`` re-raise rather than skip as best-effort."""
        from fluid_build.providers._plan_validation import PlanValidationError

        with pytest.raises(PlanValidationError) as excinfo:
            _planned(shape(_contract()))
        assert op in str(excinfo.value)

    @pytest.mark.parametrize(("shape", "op"), _PLANNED_BY)
    def test_fluid_validate_refuses_it(self, shape, op):
        from fluid_build.iac.governance_validation import aws_plan_errors

        errors = aws_plan_errors(shape(_contract()))
        assert any(op in e for e in errors), errors

    # Not platform s3: generate iac resolves no provider for it (an empty module).
    @pytest.mark.parametrize(("shape", "op"), [p for p in _PLANNED_BY if p[0] is not _s3_policies])
    def test_generate_iac_refuses_it(self, shape, op, tmp_path, no_aws):  # noqa: F811
        from fluid_build.providers._plan_validation import PlanValidationError

        out, log = tmp_path / "out", logging.getLogger("t")
        # No 0.7 schema has these shapes, so the command stops at its schema check.
        with pytest.raises(CLIError) as excinfo:
            generate_iac.run(_args(_write(tmp_path, shape(_contract())), out), log)
        assert excinfo.value.event == "generate_iac_contract_invalid"
        assert not out.exists()
        # Behind it the planner's refusal still ends the run: ``native_actions`` re-raises it
        # rather than fall back to the data plane alone.
        with pytest.raises(PlanValidationError) as behind:
            generate_iac.native_actions(shape(_contract()), log, offline=True, target="aws")
        assert op in str(behind.value)

    def test_the_schedule_remedy_is_a_valid_contract_that_plans_nothing_on_aws(self):
        """The refusal's way out for events.ensure_schedule: a schema-valid orchestration
        whose own scheduler runs the schedule, so AWS plans no schedule resources."""
        from fluid_build.schema_manager import FluidSchemaManager

        contract = _contract(orchestration={"engine": "dagster", "schedule": "0 * * * *"})
        result = FluidSchemaManager().validate_contract(contract)
        assert result.is_valid, result.errors
        ops = {a.get("op") for a in _planned(contract)}
        assert not ops & _OPS_NOT_YET_EMITTED
        assert not {"eventbridge.ensure_schedule", "lambda.ensure_function"} & ops
        remedy = _UNEMITTED_OPS["events.ensure_schedule"][1]
        assert "amend-and-build" in remedy and "fluid generate schedule" in remedy

    def test_the_redshift_remedy_does_not_promise_a_schema_or_table(self):
        from fluid_build.iac.providers.aws import _UNEMITTED_OPS

        for op in ("redshift.ensure_schema", "redshift.ensure_table"):
            assert "never a schema or table" in _UNEMITTED_OPS[op][1]

    def test_validate_prints_nothing_the_planner_logs(self, capsys, caplog):
        """The planner logs as it plans; that is fluid plan's output, not validate's."""
        from fluid_build.iac.governance_validation import aws_plan_errors

        caplog.set_level(logging.DEBUG)
        aws_plan_errors(_contract())
        assert not [r for r in caplog.records if "planning_completed" in r.getMessage()]
        assert "planning_completed" not in capsys.readouterr().err

    def test_a_contract_that_plans_none_of_them_validates_clean(self):
        from fluid_build.iac.governance_validation import aws_plan_errors

        assert aws_plan_errors(_contract()) == []


def _planned_raw(contract: Dict[str, Any]) -> list:
    from fluid_build.providers.aws.plan.planner import plan_actions

    return plan_actions(contract, ACCOUNT, "us-east-1", logging.getLogger("t"))
