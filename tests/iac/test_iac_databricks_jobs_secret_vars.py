# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A Databricks job build's ``properties.vars`` never carries a rendered ``{{ env.* }}`` value.

The job's settings hold ``dbt build --vars`` in clear for everyone who can view the job, and
``main.tf.json`` and the OpenTofu state hold it too. ``fluid validate`` refused a template there,
while ``generate iac``, ``plan`` and ``apply`` rendered it first, so a variable whose name did not
look like a credential (``DB_PASS``) was stored as written.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict

import pytest

from fluid_build.cli._common import resolve_env_templates_in_contract
from fluid_build.observability.secret_redactor import is_sensitive_key_name

from ._databricks_cli import make_contract, write_contract
from .test_iac_databricks_jobs import GIT, _compile, _contract, _kinds

pytestmark = [pytest.mark.unit, pytest.mark.databricks]

SECRET = "garden-gate-s3cret"  # pragma: allowlist secret


# ── a job build's vars are never rendered ─────────────────────────────────────


def _templated_vars(name: str = "DB_PASS") -> Dict[str, Any]:
    return _contract(builds__0__properties__vars={"pw": "{{ env.%s }}" % name})


@pytest.mark.parametrize("name", ["DB_PASS", "DB_PW", "SALT", "LIBRARY_CARD"])
def test_a_job_builds_vars_stay_templated_whatever_the_variable_is_called(monkeypatch, name):
    monkeypatch.setenv(name, SECRET)
    resolved = resolve_env_templates_in_contract(_templated_vars(name))

    assert resolved["builds"][0]["properties"]["vars"] == {"pw": "{{ env.%s }}" % name}
    assert SECRET not in json.dumps(resolved)
    assert "databricks-job-vars-template" in _kinds(_compile(resolved))


def test_the_rest_of_a_job_contract_still_renders(monkeypatch):
    monkeypatch.setenv("SHELF", "fiction")
    contract = _templated_vars()
    contract["builds"][0]["properties"]["model"] = "{{ env.SHELF }}"
    resolved = resolve_env_templates_in_contract(contract)

    assert resolved["builds"][0]["properties"]["model"] == "fiction"


def test_an_unset_variable_in_job_vars_is_the_vars_refusal_not_a_missing_variable():
    resolved = resolve_env_templates_in_contract(_templated_vars("UNSET_LIBRARY_PIN"))
    assert "databricks-job-vars-template" in _kinds(_compile(resolved))


@pytest.mark.parametrize(
    "platform", ["local", "{{ env.LIBRARY_RUNTIME }}"], ids=["written", "templated"]
)
def test_a_local_dbt_builds_vars_still_render(monkeypatch, platform):
    monkeypatch.setenv("LIBRARY_RUNTIME", "local")
    monkeypatch.setenv("SHELF", "fiction")
    contract = _contract(builds__0__properties__vars={"shelf": "{{ env.SHELF }}"})
    contract["builds"][0]["execution"]["runtime"]["platform"] = platform
    resolved = resolve_env_templates_in_contract(contract)

    assert resolved["builds"][0]["properties"]["vars"] == {"shelf": "fiction"}


def test_holding_the_vars_back_does_not_change_the_contract_passed_in(monkeypatch):
    monkeypatch.setenv("DB_PASS", SECRET)
    contract = _templated_vars()
    before = json.dumps(contract, sort_keys=True)
    resolve_env_templates_in_contract(contract)

    assert json.dumps(contract, sort_keys=True) == before


@pytest.mark.parametrize("name", ["DB_PASS", "DB_PW", "SALT", "db-pw", "Pass", "LDAP_PASS_FILE"])
def test_short_password_and_salt_names_are_credential_shaped(name):
    assert is_sensitive_key_name(name)


@pytest.mark.parametrize("name", ["PASSED_ROWS", "BYPASS_CACHE", "COMPASS", "PWA_URL", "SALTY"])
def test_words_that_only_contain_them_are_not(name):
    assert not is_sensitive_key_name(name)


def test_the_snowflake_twin_masks_the_same_names():
    from fluid_build.providers.snowflake.util.logging import redact_dict

    masked = redact_dict({"db_pass": SECRET, "pw": SECRET, "salt": SECRET, "rows_passed": 3})

    assert SECRET not in json.dumps(masked)
    assert masked["rows_passed"] == 3


@pytest.mark.parametrize(
    "argv",
    [
        ["generate", "iac", "{path}", "--out", "{out}"],
        ["apply", "{path}", "--mode", "dry-run", "--yes"],
    ],
)
def test_the_cli_refuses_templated_job_vars_and_never_shows_the_value(
    tmp_path, capsys, monkeypatch, argv
):
    from fluid_build.cli import main
    from fluid_build.iac import runner

    # The test lanes have no `tofu`. Apply refuses the vars while it emits, before any `tofu`
    # call, so a stand-in path is enough: a call that reached it would fail the test.
    monkeypatch.setattr(runner, "tofu_path", lambda: "/usr/bin/tofu")
    monkeypatch.setattr(runner, "require_tofu_version", lambda: None)
    # Not a credential-shaped name: the job's vars must stay templated because of where they
    # go, not because of what the variable is called.
    monkeypatch.setenv("LIBRARY_CARD", SECRET)
    monkeypatch.setenv("DATABRICKS_WAREHOUSE_ID", "wh-0123456789abcdef")
    monkeypatch.chdir(tmp_path)
    contract = make_contract()
    contract["builds"] = [
        {
            "id": "dbt_daily",
            "engine": "dbt",
            "pattern": "hybrid-reference",
            "repository": GIT,
            "properties": {"model": "orders", "vars": {"pw": "{{ env.LIBRARY_CARD }}"}},
            "outputs": ["orders"],
            "execution": {"runtime": {"platform": "databricks"}},
        }
    ]
    path, out = Path(write_contract(tmp_path, contract)), tmp_path / "iac"
    rc = main([part.format(path=path, out=out) for part in argv])
    shown = capsys.readouterr()

    assert rc != 0
    assert "properties.vars holds an {{ env.* }} template" in " ".join(
        (shown.out + shown.err).split()
    )
    assert SECRET not in shown.out + shown.err
    written = [p for p in tmp_path.rglob("*") if p.is_file() and p != path]
    assert not any(SECRET in p.read_text(encoding="utf-8", errors="replace") for p in written)


@pytest.mark.parametrize(
    "field, value, env",
    [
        ("platform", "{{ env.LIBRARY_RUNTIME }}", {"LIBRARY_RUNTIME": "databricks"}),
        ("engine", "{{ env.LIBRARY_ENGINE }}", {"LIBRARY_ENGINE": "dbt"}),
    ],
)
def test_a_build_that_becomes_a_job_build_once_rendered_keeps_its_vars_templated(
    monkeypatch, field, value, env
):
    monkeypatch.setenv("LIBRARY_CARD", SECRET)
    for name, rendered in env.items():
        monkeypatch.setenv(name, rendered)
    contract = _templated_vars("LIBRARY_CARD")
    build = contract["builds"][0]
    if field == "platform":
        build["execution"]["runtime"]["platform"] = value
    else:
        build["engine"] = value
    resolved = resolve_env_templates_in_contract(contract)

    assert SECRET not in json.dumps(resolved)
    assert "databricks-job-vars-template" in _kinds(_compile(resolved))


def test_an_unset_variable_in_a_local_builds_vars_is_still_named(monkeypatch):
    from fluid_build.util.env_templates import EnvTemplateError

    monkeypatch.setenv("LIBRARY_RUNTIME", "local")
    monkeypatch.delenv("UNSET_SHELF", raising=False)
    contract = _contract(builds__0__properties__vars={"shelf": "{{ env.UNSET_SHELF }}"})
    contract["builds"][0]["execution"]["runtime"]["platform"] = "{{ env.LIBRARY_RUNTIME }}"
    with pytest.raises(EnvTemplateError, match="UNSET_SHELF"):
        resolve_env_templates_in_contract(contract)


def test_the_vars_handed_back_are_not_the_callers_own_object():
    contract = _templated_vars()
    resolved = resolve_env_templates_in_contract(contract)
    held = resolved["builds"][0]["properties"]["vars"]

    assert held == contract["builds"][0]["properties"]["vars"]
    assert held is not contract["builds"][0]["properties"]["vars"]
