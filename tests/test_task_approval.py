# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A task that asks for an approval is never written or started by forge.

No scheduler file of ours waits for an approval, so ``accessControl.approvalRequired`` refuses
every command that would write one, for Airflow, Dagster and Prefect. ``requiredRoles`` and
``approvers`` alone stop nothing, and a note says that they are not checked.
"""

from __future__ import annotations

import argparse
import logging

import pytest
import yaml

from fluid_build.cli import scaffold_composer
from fluid_build.cli._common import CLIError
from fluid_build.cli.plan import _gate_contract_for_plan_or_apply
from fluid_build.forge.core.artifact_fanout import FanoutError, run_fanout
from fluid_build.iac.governance_notes import governance_findings
from fluid_build.schedulers import get_scheduler
from fluid_build.schedulers._approval import (
    ApprovalNotWaitedError,
    approval_places,
    refuse_unapproved_schedule,
)
from fluid_build.schedulers.airflow import fluid_apply, render_dag
from fluid_build.schedulers.dagster import render_job
from fluid_build.schedulers.prefect import render_flow

APPROVAL = {"approvalRequired": True}
ROLES = {"requiredRoles": ["librarian"], "approvers": ["head@example.com"]}


def _builds_contract(control):
    """A scheduled build, beside an Airflow block whose task declares ``control``."""
    return {
        "id": "gold.library_loans",
        "name": "Library loans",
        "orchestration": {
            "engine": "airflow",
            "airflow": {
                "dagId": "library_loans",
                "tasks": [{"taskId": "load", "type": "bash", "accessControl": control}],
            },
        },
        "builds": [
            {
                "id": "load",
                "engine": "sql",
                "properties": {"sql": "select 1 as a"},
                "execution": {"trigger": {"type": "schedule", "cron": "0 2 * * *"}},
            }
        ],
    }


def _tasks_contract(engine, control):
    """Hand-declared ``orchestration.tasks``, which each engine renders."""
    return {
        "id": "gold.library_loans",
        "name": "Library loans",
        "provider": "gcp",
        "orchestration": {
            "engine": engine,
            "schedule": "0 2 * * *",
            "tasks": [
                {
                    "taskId": "bucket",
                    "type": "provider_action",
                    "action": "gcp.gcs.ensure_bucket",
                    "params": {"bucket": "city-library-loans"},
                    "accessControl": control,
                }
            ],
        },
    }


CONFIG = {"project": "city-library", "region": "europe-west6"}


class TestEveryWriterRefuses:
    def test_fluid_apply_dags(self):
        with pytest.raises(ApprovalNotWaitedError, match="approvalRequired"):
            fluid_apply.render_fluid_apply_dags(
                _builds_contract(APPROVAL), env=None, contract_path="contract.fluid.yaml"
            )

    def test_airflow_orchestration_tasks(self):
        with pytest.raises(ApprovalNotWaitedError, match=r"tasks\[bucket\]"):
            render_dag(_tasks_contract("airflow", APPROVAL), provider_config=dict(CONFIG))

    def test_dagster(self):
        with pytest.raises(ApprovalNotWaitedError):
            render_job(_tasks_contract("dagster", APPROVAL), provider_config=dict(CONFIG))

    def test_prefect(self):
        with pytest.raises(ApprovalNotWaitedError):
            render_flow(_tasks_contract("prefect", APPROVAL), provider_config=dict(CONFIG))

    @pytest.mark.parametrize("engine", ["airflow", "dagster", "prefect"])
    def test_every_engine_through_its_generate(self, engine):
        with pytest.raises(ApprovalNotWaitedError):
            get_scheduler(engine).generate(
                _tasks_contract(engine, APPROVAL), provider="gcp", provider_config=dict(CONFIG)
            )

    def test_plan_and_apply_where_work_is_scheduled(self):
        with pytest.raises(ApprovalNotWaitedError):
            refuse_unapproved_schedule(_builds_contract(APPROVAL))

    def test_plan_and_apply_of_a_contract_that_schedules_nothing(self):
        contract = _builds_contract(APPROVAL)
        contract["builds"][0]["execution"]["trigger"] = {"type": "manual"}
        refuse_unapproved_schedule(contract)

    def test_the_way_out_of_the_message_keeps_the_field(self):
        """The message says to declare the task in a build that is started by hand."""
        task = {"taskId": "load", "type": "bash", "accessControl": APPROVAL}
        execution = {"trigger": {"type": "manual"}, "orchestration": {"airflow": {"tasks": [task]}}}
        contract = {"id": "gold.library_loans", "builds": [{"id": "load", "execution": execution}]}
        refuse_unapproved_schedule(contract)
        execution["trigger"] = {"type": "schedule", "cron": "0 2 * * *"}
        with pytest.raises(ApprovalNotWaitedError, match="execution.trigger.type is manual"):
            refuse_unapproved_schedule(contract)


class TestRolesAloneStopNothing:
    def test_a_dag_is_written_with_a_note(self, caplog):
        with caplog.at_level(logging.WARNING, logger="fluid_build.schedulers._approval"):
            files = fluid_apply.render_fluid_apply_dags(
                _builds_contract(ROLES), env=None, contract_path="contract.fluid.yaml"
            )
        assert files
        assert "checks neither the roles" in caplog.text

    def test_validate_plan_and_apply_get_the_note(self):
        notes = [note for note, _fix in governance_findings(_builds_contract(ROLES))]
        assert any("requiredRoles" in note and "approvers" in note for note in notes)

    def test_nothing_is_said_without_access_control(self):
        assert approval_places(_builds_contract({})) == ([], [])


class TestWhereATaskIsDeclared:
    @pytest.mark.parametrize(
        "block",
        [
            {"airflow": {"tasks": [{"taskId": "t", "accessControl": APPROVAL}]}},
            {
                "airflow": {
                    "taskGroups": [
                        {"groupId": "g", "tasks": [{"taskId": "t", "accessControl": APPROVAL}]}
                    ]
                }
            },
            {"airflow": {"taskDefaults": {"accessControl": APPROVAL}}},
            {"tasks": [{"name": "t", "accessControl": APPROVAL}]},
        ],
    )
    @pytest.mark.parametrize("place", ["top", "build", "legacy build"])
    def test_found(self, block, place):
        build = {"id": "load", "execution": {"orchestration": block}}
        contract = {
            "top": {"orchestration": block},
            "build": {"builds": [build]},
            "legacy build": {"build": build},
        }[place]
        asks, _unchecked = approval_places(contract)
        assert len(asks) == 1

    @pytest.mark.parametrize("value", [False, None, "false"])
    def test_not_asked(self, value):
        contract = {"orchestration": {"tasks": [{"accessControl": {"approvalRequired": value}}]}}
        assert approval_places(contract) == ([], [])


def _whole_contract(control):
    """:func:`_builds_contract` as the schema takes it, for the commands that check it."""
    return {
        **_builds_contract(control),
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "metadata": {"layer": "Gold", "owner": {"team": "library", "email": "a@example.com"}},
        "builds": [
            {
                "id": "load",
                "pattern": "embedded-logic",
                "engine": "sql",
                "properties": {"sql": "select 1 as a"},
                "execution": {"trigger": {"type": "schedule", "cron": "0 2 * * *"}},
            }
        ],
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "csv",
                    "location": {"path": "loans.csv"},
                },
                "contract": {"schema": [{"name": "a", "type": "integer"}]},
            }
        ],
    }


class TestTheCommands:
    @pytest.mark.parametrize("command", ["plan", "apply", "generate iac"])
    def test_the_gate_of_plan_and_apply(self, command):
        with pytest.raises(CLIError) as refused:
            _gate_contract_for_plan_or_apply(
                _whole_contract(APPROVAL), logging.getLogger("test"), command=command
            )
        assert refused.value.event == "task_approval_not_waited"

    def test_the_gate_lets_roles_alone_through(self):
        _gate_contract_for_plan_or_apply(
            _whole_contract(ROLES), logging.getLogger("test"), command="apply"
        )

    def test_a_served_contract_schedules_nothing(self):
        _gate_contract_for_plan_or_apply(
            _whole_contract(APPROVAL),
            logging.getLogger("test"),
            command="mcp output-port serve",
            served_only=True,
        )

    def test_generate_artifacts_refuses_before_it_clears_anything(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        contract = tmp_path / "contract.fluid.yaml"
        contract.write_text(yaml.safe_dump(_whole_contract(APPROVAL)), encoding="utf-8")
        earlier = tmp_path / "out" / "schedule" / "gold.library_loans" / "earlier.py"
        earlier.parent.mkdir(parents=True)
        earlier.write_text("# an earlier run\n", encoding="utf-8")
        with pytest.raises(FanoutError, match="approvalRequired"):
            run_fanout(
                contract,
                tmp_path / "out",
                emit_raw="schedule",
                manifest_path=None,
                logger=logging.getLogger("test"),
                env="",
            )
        assert earlier.exists()

    def test_scaffold_composer_writes_no_dag(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        contract = tmp_path / "contract.fluid.yaml"
        contract.write_text(yaml.safe_dump(_whole_contract(APPROVAL)), encoding="utf-8")
        args = argparse.Namespace(
            contract="contract.fluid.yaml", env=None, out_dir=str(tmp_path / "dags"), force=False
        )
        with pytest.raises(CLIError) as refused:
            scaffold_composer.run(args, logging.getLogger("test"))
        assert "approvalRequired" in str(refused.value.context)
        assert not (tmp_path / "dags").exists()
