# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Databricks dbt jobs: contract input that a job would take and not honour.

Each case is a value ``fluid validate`` used to pass (or that stopped the binding check),
which the job would then ignore or fail on at apply. The rule of
``iac/providers/databricks_jobs.py`` is that such input is refused with a fix-it.
"""

from __future__ import annotations

import json
from typing import Any, Dict

import pytest

from fluid_build.util.cron import unix_to_quartz

from .test_iac_databricks_jobs import _compile, _contract, _job, _kinds, _refused, _task

pytestmark = [pytest.mark.unit, pytest.mark.databricks]


# ── fluid validate tolerates templates the apply path resolves ────────────────


@pytest.mark.parametrize(
    "overrides",
    [
        {"builds__0__repository": "https://github.com/o/r?tag={{ env.RELEASE_TAG }}"},
        {"builds__0__execution__trigger": {"type": "schedule", "cron": "{{ env.NIGHTLY }}"}},
        {
            "builds__0__execution__trigger": {
                "type": "schedule",
                "cron": "0 2 * * *",
                "timezone": "{{ env.LIBRARY_TZ }}",
            }
        },
    ],
)
def test_validate_does_not_refuse_a_template_the_apply_path_resolves(overrides):
    compiled = _compile(_contract(**overrides), validating=True)

    assert not {"databricks-job-git-ref", "databricks-job-cron", "databricks-job-timezone"} & set(
        _kinds(compiled)
    )


def test_the_emit_path_still_refuses_a_template_left_in_the_ref():
    contract = _contract("https://github.com/o/r?tag={{ env.RELEASE_TAG }}")
    _refused(contract, "git-ref")


# ── cron steps Quartz rejects ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    "expression", ["*/60 * * * *", "0 */24 * * *", "0 0 */32 * *", "0 0 1 */13 *", "0 0 * * */8"]
)
def test_a_step_above_the_fields_maximum_is_refused(expression):
    with pytest.raises(ValueError, match="step of"):
        unix_to_quartz(expression)


@pytest.mark.parametrize("expression", ["*/59 * * * *", "0 */23 * * *", "0 0 */31 * *"])
def test_a_step_at_the_fields_maximum_converts(expression):
    assert unix_to_quartz(expression)


def test_a_job_with_such_a_step_is_refused_at_validate():
    contract = _contract(builds__0__execution__trigger={"type": "schedule", "cron": "*/60 * * * *"})
    assert "databricks-job-cron" in _kinds(_compile(contract, validating=True))


# ── time zones Databricks reads as Java zone ids ──────────────────────────────


@pytest.mark.parametrize("timezone", ["europe/zurich", "America", "Factory", "posixrules"])
def test_a_name_that_is_not_an_exact_zone_id_is_refused(timezone):
    contract = _contract(
        builds__0__execution__trigger={
            "type": "schedule",
            "cron": "0 2 * * *",
            "timezone": timezone,
        }
    )
    _refused(contract, "timezone")


def test_an_exact_zone_id_is_kept():
    contract = _contract(
        builds__0__execution__trigger={
            "type": "schedule",
            "cron": "0 2 * * *",
            "timezone": "Europe/Zurich",
        }
    )
    assert _job(_compile(contract))["schedule"]["timezone_id"] == "Europe/Zurich"


# ── retries the job would not apply ───────────────────────────────────────────


def test_a_continuous_job_with_retries_retries_on_failure_and_says_who_counts():
    contract = _contract(
        builds__0__execution__trigger={"type": "continuous"},
        builds__0__execution__retries={"maxAttempts": 3, "initialDelay": "30s"},
    )
    compiled = _compile(contract)

    assert _job(compiled)["continuous"] == {
        "pause_status": "UNPAUSED",
        "task_retry_mode": "ON_FAILURE",
    }
    assert "max_retries" not in _task(compiled)
    assert "min_retry_interval_millis" not in _task(compiled)
    assert any("continuous" in w and "maxAttempts" in w for w in compiled.warnings)


def test_a_continuous_job_without_retries_sets_no_retry_mode():
    contract = _contract(builds__0__execution__trigger={"type": "continuous"})
    assert _job(_compile(contract))["continuous"] == {"pause_status": "UNPAUSED"}


@pytest.mark.parametrize(
    "retries", [{"initialDelay": "30s"}, {"initialDelay": "30s", "maxAttempts": 1}]
)
def test_an_interval_with_no_retry_is_refused(retries):
    _refused(_contract(builds__0__execution__retries=retries), "retries")


def test_an_interval_with_retries_is_kept():
    contract = _contract(builds__0__execution__retries={"initialDelay": "30s", "maxAttempts": 3})
    task = _task(_compile(contract))
    assert (task["max_retries"], task["min_retry_interval_millis"]) == (2, 30000)


# ── one build, one schema ─────────────────────────────────────────────────────


def _second_expose(schema: str) -> Dict[str, Any]:
    contract = _contract()
    second = json.loads(json.dumps(contract["exposes"][0]))
    second["exposeId"] = "returns"
    second["binding"]["location"] = {"database": "Main", "schema": schema, "table": "returns"}
    contract["exposes"].append(second)
    contract["builds"][0]["outputs"] = ["orders", "returns"]
    return contract


def test_a_build_that_writes_two_schemas_is_refused():
    compiled = _compile(_second_expose("archive"), validating=True)
    assert "databricks-job-multi-schema" in _kinds(compiled)


def test_a_build_that_writes_two_tables_of_one_schema_is_kept():
    assert "databricks-job-multi-schema" not in _kinds(_compile(_second_expose("sales")))


# ── a malformed value is a refusal, never an unchecked contract ────────────────


def test_an_unbalanced_ipv6_repository_url_is_refused():
    _refused(_contract("https://[::1/o/r?tag=v1"), "git-url")


def test_validate_does_not_count_a_templated_schema_as_a_second_schema():
    compiled = _compile(_second_expose("{{ env.LIBRARY_SCHEMA }}"), validating=True)
    assert "databricks-job-multi-schema" not in _kinds(compiled)


def test_validate_does_not_read_a_wholly_templated_repository_as_a_local_project(tmp_path):
    compiled = _compile(_contract("{{ env.LIBRARY_REPO }}"), tmp_path, validating=True)
    assert not [kind for kind in _kinds(compiled) if kind.startswith("databricks-job-project")]


def test_a_continuous_job_with_one_attempt_sets_no_task_retry_field():
    contract = _contract(
        builds__0__execution__trigger={"type": "continuous"},
        builds__0__execution__retries={"maxAttempts": 1},
    )
    assert "max_retries" not in _task(_compile(contract))
