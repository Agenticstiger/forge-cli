# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid compute classes`` and ``fluid compute resolve``: what the compute policy says."""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
import yaml

from fluid_build import compute_policy as cp
from fluid_build.cli import compute as compute_cmd
from fluid_build.cli._common import CLIError

pytestmark = pytest.mark.unit

LOG = logging.getLogger("test.compute_command")

_POLICY = """\
fluidComputePolicy: 1
environments: [dev, prod]
defaultEnvironment: dev
snowflake:
  defaultClass: transform-small
  classes:
    transform-small:
      description: dbt builds that scan up to about 10 GB
      statementTimeoutSeconds: 3600
      limits: {type: STANDARD, maxSize: SMALL}
      warehouses: {dev: DEV_TRANSFORM_XS, prod: PRD_TRANSFORM_S}
    serve-bi:
      statementTimeoutSeconds: 300
      warehouses: {dev: DEV_BI, prod: PRD_BI}
"""


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fluid")
    compute_cmd.register(parser.add_subparsers(dest="command"))
    return parser


def _contract(*builds: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.lending.loans_v1",
        "name": "Library Loans",
        "builds": list(builds),
    }


def _build(build_id: str, platform: str = "snowflake", **resources: Any) -> Dict[str, Any]:
    return {
        "id": build_id,
        "execution": {"runtime": {"platform": platform, "resources": resources}},
    }


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "fluid.workspace.yaml").write_text("version: 1\n")
    (tmp_path / cp.POLICY_FILENAME).write_text(_POLICY)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _write(workspace: Path, contract: Dict[str, Any]) -> str:
    path = workspace / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract, sort_keys=False))
    return str(path)


def _run(argv: List[str], capsys: pytest.CaptureFixture) -> str:
    args = _parser().parse_args(["compute", *argv])
    assert args.func(args, LOG) == 0
    return capsys.readouterr().out


def _refused(argv: List[str]) -> CLIError:
    args = _parser().parse_args(["compute", *argv])
    with pytest.raises(CLIError) as caught:
        args.func(args, LOG)
    return caught.value


def test_the_command_is_registered_with_its_two_subcommands() -> None:
    parser = _parser()
    assert parser.parse_args(["compute", "classes"]).func is compute_cmd.run_classes
    assert parser.parse_args(["compute", "resolve", "c.yaml"]).func is compute_cmd.run_resolve
    with pytest.raises(SystemExit):
        parser.parse_args(["compute", "nope"])


def test_classes_lists_every_class_with_the_warehouse_of_each_environment(
    workspace: Path, capsys: pytest.CaptureFixture
) -> None:
    out = " ".join(_run(["classes"], capsys).split())
    assert "environments dev, prod (default dev)" in out
    assert "snowflake classes (default: transform-small)" in out
    assert "transform-small dev: DEV_TRANSFORM_XS prod: PRD_TRANSFORM_S timeout 3600s" in out
    assert "limits maxSize=SMALL type=STANDARD" in out
    assert "serve-bi dev: DEV_BI prod: PRD_BI timeout 300s" in out


def test_classes_for_one_environment_lists_its_warehouse_only(
    workspace: Path, capsys: pytest.CaptureFixture
) -> None:
    out = " ".join(_run(["classes", "--env", "prod"], capsys).split())
    assert "transform-small PRD_TRANSFORM_S" in out and "serve-bi PRD_BI" in out
    assert "DEV_BI" not in out


def test_classes_json_is_one_document(workspace: Path, capsys: pytest.CaptureFixture) -> None:
    document = json.loads(_run(["classes", "--env", "prod", "--json"], capsys))
    assert document["environment"] == "prod"
    assert document["policy"]["file"] == "fluid.compute.yaml"
    assert document["policy"]["digest"].startswith("sha256:")
    assert document["snowflake"]["defaultClass"] == "transform-small"
    by_name = {c["name"]: c for c in document["snowflake"]["classes"]}
    assert by_name["transform-small"]["warehouse"] == "PRD_TRANSFORM_S"
    assert by_name["transform-small"]["statementTimeoutSeconds"] == 3600
    assert by_name["transform-small"]["limits"] == {"type": "STANDARD", "maxSize": "SMALL"}
    all_environments = json.loads(_run(["classes", "--json"], capsys))
    first = all_environments["snowflake"]["classes"][0]
    assert first["warehouses"] == {"dev": "DEV_TRANSFORM_XS", "prod": "PRD_TRANSFORM_S"}


def test_classes_names_an_environment_the_policy_does_not_map(workspace: Path) -> None:
    refused = _refused(["classes", "--env", "qa"])
    assert refused.event == "compute_environment_unknown"
    assert "dev, prod" in refused.context["error"]


def test_no_policy_file_is_said_with_the_fix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    refused = _refused(["classes"])
    assert refused.event == "compute_policy_missing"
    assert "fluid.compute.yaml" in refused.context["error"]
    assert refused.context["remediation"]


def test_a_policy_that_is_no_policy_is_refused_with_its_kind(workspace: Path) -> None:
    (workspace / cp.POLICY_FILENAME).write_text("fluidComputePolicy: 9\nenvironments: [dev]\n")
    refused = _refused(["classes"])
    assert refused.event == "compute_policy_invalid"


def test_resolve_says_where_each_class_came_from_and_what_it_is(
    workspace: Path, capsys: pytest.CaptureFixture
) -> None:
    path = _write(
        workspace,
        _contract(_build("named", computeClass="serve-bi"), _build("plain"), _build("o", "aws")),
    )
    out = " ".join(_run(["resolve", path, "--env", "prod"], capsys).split())  # the console wraps
    assert (
        "builds[named].execution.runtime.resources: serve-bi (contract) -> PRD_BI in prod, "
        "statement timeout 300s" in out
    )
    assert (
        "builds[plain].execution.runtime.resources: transform-small (policy default) -> "
        "PRD_TRANSFORM_S in prod, statement timeout 3600s" in out
    )
    assert "builds[o]" not in out  # a build that does not run on Snowflake has no class


def test_resolve_uses_the_policys_default_environment_when_given_none(
    workspace: Path, capsys: pytest.CaptureFixture
) -> None:
    path = _write(workspace, _contract(_build("named", computeClass="serve-bi")))
    document = json.loads(_run(["resolve", path, "--json"], capsys))
    (decision,) = document["decisions"]
    assert decision == {
        "build": "named",
        "field": "builds[named].execution.runtime.resources",
        "class": "serve-bi",
        "source": "contract",
        "environment": "dev",
        "warehouse": "DEV_BI",
        "statementTimeoutSeconds": 300,
        "applied": False,  # the build has nothing a runner applies a class to
    }


def test_resolve_refuses_an_unknown_class_with_the_findings_text(workspace: Path) -> None:
    path = _write(workspace, _contract(_build("named", computeClass="transform-xl")))
    refused = _refused(["resolve", path, "--env", "prod"])
    assert refused.event == "compute_class_invalid"
    assert "'transform-xl' is not in fluid.compute.yaml" in refused.context["error"]
    assert "Defined: transform-small, serve-bi." in refused.context["error"]


def test_resolve_says_when_no_build_runs_on_snowflake(
    workspace: Path, capsys: pytest.CaptureFixture
) -> None:
    path = _write(workspace, _contract(_build("o", "aws")))
    assert "No build of this contract runs on Snowflake" in _run(["resolve", path], capsys)


def test_resolve_says_when_a_build_has_no_class_and_the_policy_no_default(
    workspace: Path, capsys: pytest.CaptureFixture
) -> None:
    (workspace / cp.POLICY_FILENAME).write_text(
        _POLICY.replace("  defaultClass: transform-small\n", "")
    )
    path = _write(workspace, _contract(_build("plain")))
    out = " ".join(_run(["resolve", path], capsys).split())
    assert "no computeClass, and the policy has no snowflake.defaultClass" in out


def test_resolve_changes_nothing_on_disk(workspace: Path, capsys: pytest.CaptureFixture) -> None:
    path = _write(workspace, _contract(_build("named", computeClass="serve-bi")))
    before = sorted(p.name for p in workspace.iterdir())
    _run(["resolve", path, "--env", "prod"], capsys)
    assert sorted(p.name for p in workspace.iterdir()) == before


# --- what ``fluid validate`` adds ------------------------------------------------------------


def _findings(workspace: Path, contract: Dict[str, Any], env: Optional[str] = None) -> List[str]:
    return cp.validation_findings(contract, _write(workspace, contract), env)


def test_validate_finds_the_policy_from_the_contract_and_checks_every_environment(
    workspace: Path,
) -> None:
    ok = _contract(_build("named", computeClass="transform-small"))
    assert _findings(workspace, ok) == []
    assert _findings(workspace, _contract(_build("named", computeClass="nope")))[0].startswith(
        "builds[named].execution.runtime.resources.computeClass 'nope' is not in"
    )


def test_validate_reports_a_missing_policy_and_a_bad_one(tmp_path: Path) -> None:
    contract = _contract(_build("named", computeClass="serve-bi"))
    (message,) = cp.validation_findings(contract, tmp_path / "contract.fluid.yaml")
    assert "needs fluid.compute.yaml at the workspace root" in message
    (tmp_path / cp.POLICY_FILENAME).write_text("fluidComputePolicy: 1\n")
    (message,) = cp.validation_findings(contract, tmp_path / "contract.fluid.yaml")
    assert "environments" in message


def test_validate_for_one_environment_checks_that_one(workspace: Path) -> None:
    (workspace / cp.POLICY_FILENAME).write_text(
        _POLICY.replace("warehouses: {dev: DEV_BI, prod: PRD_BI}", "warehouses: {dev: DEV_BI}")
    )
    contract = _contract(_build("named", computeClass="serve-bi"))
    assert _findings(workspace, contract, "dev") == []
    (message,) = _findings(workspace, contract, "prod")
    assert "has no warehouse for 'prod'" in message
    assert len(_findings(workspace, contract)) == 1  # no environment: every one the policy lists


def test_resolve_names_a_contract_that_is_not_there_before_it_looks_at_the_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)  # no policy here either: the missing contract is the first fact
    refused = _refused(["resolve", "typo.fluid.yaml"])
    assert refused.event == "contract_file_not_found"
    assert refused.context["path"] == "typo.fluid.yaml"


@pytest.mark.parametrize("name", ["bundle.tgz", "bundle.tar.gz", "BUNDLE.TGZ"])
def test_resolve_refuses_a_bundle_for_now(workspace: Path, name: str) -> None:
    (workspace / name).write_bytes(b"x")
    refused = _refused(["resolve", str(workspace / name)])
    assert refused.event == "compute_bundle_unsupported"


def test_resolve_uses_one_environment_for_the_overlay_and_the_warehouses(
    workspace: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    from fluid_build import _contract_loader

    seen: List[Optional[str]] = []
    real = _contract_loader.load_contract_with_overlay

    def spy(path: str, env: Optional[str], logger: Any) -> Any:
        seen.append(env)
        return real(path, env, logger)

    monkeypatch.setattr(_contract_loader, "load_contract_with_overlay", spy)
    path = _write(workspace, _contract(_build("named", computeClass="serve-bi")))
    _run(["resolve", path], capsys)
    _run(["resolve", path, "--env", "prod"], capsys)
    assert seen == ["dev", "prod"]  # the policy's default environment, then the one given
