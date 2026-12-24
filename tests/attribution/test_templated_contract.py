# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The block reads the contract as ``fluid apply`` renders it.

A field written as ``{{ env.X }}`` reaches the emitters rendered, as at apply, so the block lists
what apply will tag. The rendered contract feeds the emitters only: plan.json and MANIFEST.json
hold no rendered value the block does not record itself, and a credential-shaped placeholder is
never rendered."""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

from fluid_build.cli._common import CLIError
from fluid_build.iac.providers import databricks as dbx
from tests.iac._databricks_cli import make_contract

pytestmark = [pytest.mark.unit]

WAREHOUSE = "0123456789abcdef"
OWNER = "curator@library.example.org"
#: A credential-shaped variable and a value that must never be written anywhere.
SECRET_NAME = "FLUID_TEST_DB_PASSWORD"  # pragma: allowlist secret
SECRET_VALUE = "s3cr3t-never-written-9f2c"  # pragma: allowlist secret
#: A variable whose name is not credential-shaped, written where the block records nothing.
CANARY_NAME = "FLUID_TEST_CANARY"
CANARY_VALUE = "canary-7d41-not-recorded"


def _contract(tmp_path: Path, email: str, domain: str = "") -> Path:
    contract: Dict[str, Any] = make_contract()
    if domain:
        contract["domain"] = domain
    contract["metadata"]["owner"]["email"] = email
    contract["exposes"][0]["qos"] = {"freshnessSLO": "PT1H"}
    contract["description"] = "Orders. Loaded with {{ env.%s }} and {{ env.%s }}." % (
        SECRET_NAME,
        CANARY_NAME,
    )
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    return path


@pytest.fixture
def databricks_env(monkeypatch):
    for name in ("DATABRICKS_HOST", "DATABRICKS_TOKEN", "DATABRICKS_CONFIG_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(dbx.WAREHOUSE_ENV, WAREHOUSE)
    monkeypatch.setenv("FLUID_OWNER_EMAIL", OWNER)
    monkeypatch.setenv(SECRET_NAME, SECRET_VALUE)
    monkeypatch.setenv(CANARY_NAME, CANARY_VALUE)


def _plan(tmp_path: Path, contract: Path) -> Dict[str, Any]:
    from fluid_build.cli.plan import run

    args = argparse.Namespace(
        contract=str(contract),
        env="dev",
        out=str(tmp_path / "plan.json"),
        verbose=False,
        validate_actions=False,
        estimate_cost=False,
        check_sovereignty=False,
        provider=None,
        project=None,
        region=None,
    )
    assert run(args, logging.getLogger("test")) == 0
    return json.loads((tmp_path / "plan.json").read_text(encoding="utf-8"))


def _artifacts(tmp_path: Path, contract: Path) -> Dict[str, Any]:
    from fluid_build.forge.core.artifact_fanout import run_fanout

    run_fanout(
        contract,
        tmp_path / "artifacts",
        emit_raw=None,
        manifest_path=None,
        logger=logging.getLogger("test"),
        env="dev",
    )
    return json.loads((tmp_path / "artifacts" / "MANIFEST.json").read_text(encoding="utf-8"))


def _databricks(block: Dict[str, Any]) -> Dict[str, Any]:
    return block["clouds"]["databricks"]


@pytest.mark.usefixtures("databricks_env")
def test_plan_lists_databricks_for_a_templated_owner_email_as_for_a_written_one(tmp_path: Path):
    written = _plan(tmp_path / "w", _mkdir_contract(tmp_path / "w", OWNER))["attribution"]
    templated = _plan(
        tmp_path / "t", _mkdir_contract(tmp_path / "t", "{{ env.FLUID_OWNER_EMAIL }}")
    )["attribution"]
    assert _databricks(written)["status"] == "emitted"
    assert _databricks(templated) == _databricks(written)
    assert templated["resources"] == written["resources"]


@pytest.mark.usefixtures("databricks_env")
def test_artifacts_list_databricks_for_a_templated_owner_email_as_for_a_written_one(
    tmp_path: Path,
):
    written = _artifacts(tmp_path / "w", _mkdir_contract(tmp_path / "w", OWNER))["attribution"]
    templated = _artifacts(
        tmp_path / "t", _mkdir_contract(tmp_path / "t", "{{ env.FLUID_OWNER_EMAIL }}")
    )["attribution"]
    assert _databricks(written)["status"] == "emitted"
    assert _databricks(templated) == _databricks(written)
    assert templated["resources"] == written["resources"]


@pytest.mark.usefixtures("databricks_env")
def test_no_rendered_value_reaches_plan_json_or_the_manifest(tmp_path: Path, capfd, caplog):
    contract = _mkdir_contract(tmp_path, "{{ env.FLUID_OWNER_EMAIL }}")
    with caplog.at_level(logging.DEBUG):
        plan = _plan(tmp_path, contract)
        manifest = _artifacts(tmp_path, contract)
    assert _databricks(plan["attribution"])["status"] == "emitted"
    said = capfd.readouterr()
    for text in (json.dumps(plan), json.dumps(manifest), said.out, said.err, caplog.text):
        assert SECRET_VALUE not in text
        # Rendered for the emitters only: values the block does not record are written nowhere.
        assert OWNER not in text
        assert CANARY_VALUE not in text


@pytest.mark.usefixtures("databricks_env")
def test_a_domain_that_names_a_credential_is_refused(tmp_path: Path, capfd, caplog):
    """The domain is a label, and a credential's variable is not filled in there: the plan stops
    before it writes anything, and shows the variable's name, never its value."""
    contract = _mkdir_contract(tmp_path, OWNER, domain="{{ env.%s }}" % SECRET_NAME)
    with caplog.at_level(logging.DEBUG), pytest.raises(CLIError) as refused:
        _plan(tmp_path, contract)
    assert not (tmp_path / "plan.json").exists()
    said = capfd.readouterr()
    shown = f"{refused.value} {refused.value.context} {said.out} {said.err} {caplog.text}"
    assert SECRET_NAME in shown and SECRET_VALUE not in shown


def test_the_render_for_the_block_logs_nothing_and_keeps_a_secret_literal(monkeypatch, caplog):
    """The block's render names no refused placeholder: the stage that writes the contract does
    (``fluid plan``'s stderr is pinned in a subprocess by
    ``tests/cli/test_plan_output_port_resolution.py``)."""
    from fluid_build.cli._common import contract_for_attribution

    monkeypatch.setenv(SECRET_NAME, SECRET_VALUE)
    monkeypatch.setenv(CANARY_NAME, CANARY_VALUE)
    contract = {
        "id": "a.b",
        "domain": "{{ env.%s }}" % SECRET_NAME,
        "description": "{{ env.%s }}" % CANARY_NAME,
    }
    with caplog.at_level(logging.DEBUG):
        rendered = contract_for_attribution(contract, stage="plan")
    assert caplog.records == []
    assert rendered["domain"] == contract["domain"]
    assert rendered["description"] == CANARY_VALUE
    assert contract["description"] == "{{ env.%s }}" % CANARY_NAME  # not changed in place


@pytest.mark.usefixtures("databricks_env")
def test_an_unset_variable_leaves_the_block_as_before(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("FLUID_OWNER_EMAIL")
    block = _plan(tmp_path, _mkdir_contract(tmp_path, "{{ env.FLUID_OWNER_EMAIL }}"))
    # Apply would refuse the unset variable; the plan still stands and says why it lists none.
    assert _databricks(block["attribution"])["status"] == "unavailable"


def _mkdir_contract(directory: Path, email: str, domain: str = "") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    return _contract(directory, email, domain)


@pytest.mark.usefixtures("databricks_env")
def test_a_templated_domain_is_recorded_as_apply_tags_it(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("FLUID_TEST_DOMAIN", "library")
    block = _plan(tmp_path, _mkdir_contract(tmp_path, OWNER, domain="{{ env.FLUID_TEST_DOMAIN }}"))
    assert block["attribution"]["product"]["fluid_domain"] == "library"
