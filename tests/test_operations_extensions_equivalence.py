# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A contract with alerts, Airflow settings, table upkeep, compute classes or containers in
FLUID 0.7.7, and the same contract as 0.8.0 writes it, get the same findings of ``fluid
validate``, the same steps of a plan, the same OpenTofu, the same DAGs and the same output of
``fluid compute``.

Compile and generate only: nothing is applied, nothing runs tofu, and no socket connects.
"""

from __future__ import annotations

import copy
import json
import re
import socket
from pathlib import Path
from typing import Any, Callable, Dict, List, Tuple

import pytest
import yaml

from fluid_build import _forge_extensions as ext
from fluid_build.cli import main
from fluid_build.iac.packaging import PREVIEW_CONTAINER_KINDS
from fluid_build.loader import compose_contract
from tests.build_runners.spark.test_local import local_contract
from tests.cli._schedule_dag_fixtures import DEMO_CONTRACT
from tests.iac.test_iac_aws_iceberg_metadata import CONTRACT as GLUE_TABLE
from tests.test_stream_extensions_equivalence import _OPERATOR, _put_back, _without_copies

pytestmark = [pytest.mark.unit, pytest.mark.own_version]

ROOT = Path(__file__).parents[1]
PREVIEW = "0.8.0-preview.1"
IMAGE = "registry.example/library/ledger@sha256:" + "a" * 64
ROLE = "arn:aws:iam::123456789012:role/glue-optimizer"

_POLICY = """\
fluidComputePolicy: 1
environments: [dev, prod]
defaultEnvironment: dev
snowflake:
  defaultClass: transform-small
  classes:
    transform-small:
      statementTimeoutSeconds: 3600
      warehouses: {dev: DEV_TRANSFORM_XS, prod: PRD_TRANSFORM_S}
"""

#: A route of each kind that forge renders, with every member a route may have.
_ROUTES: List[Dict[str, Any]] = [
    {
        "name": "team_mail",
        "kind": "email",
        "events": ["failure", "retry"],
        "connection": "smtp_default",
        "to": ["data-team@example.com"],
        "from": "airflow@example.com",
        "severity": "warning",
    },
    {"name": "chat", "kind": "slack", "events": ["failure", "success", "sla_miss"]},
    {"name": "pager", "kind": "webhook", "connection": "zenduty_hook", "format": "zenduty"},
    {
        "name": "ops",
        "kind": "webhook",
        "connection": "opsgenie_hook",
        "format": "opsgenie",
        "events": ["failure"],
        "severity": "critical",
    },
]
_ALERTS: Dict[str, Any] = {"sla": "PT4H", "defaults": False, "routes": _ROUTES}


def _file(path: str) -> Callable[[], Dict[str, Any]]:
    return lambda: compose_contract(ROOT / path).document


def _scheduled(airflow: Dict[str, Any]) -> Dict[str, Any]:
    """A scheduled build with alerts and the Airflow settings ``airflow``."""
    contract = yaml.safe_load(DEMO_CONTRACT)
    contract["fluidVersion"] = "0.7.7"
    # From 0.8.0 on a password is named by secretRef alone, which is no part of this comparison.
    del contract["builds"][0]["properties"]["source"]["connection"]["password"]
    contract["alerts"] = copy.deepcopy(_ALERTS)
    contract["builds"][0]["execution"]["orchestration"] = {"engine": "airflow", "airflow": airflow}
    return contract


def _runner_of_a_build() -> Dict[str, Any]:
    runner = {"kind": "kubernetes", "image": IMAGE, "release": "/releases/subscriptions"}
    return _scheduled({"poolPerOutputTable": True, "taskRunner": runner})


def _pools_of_the_contract() -> Dict[str, Any]:
    contract = _scheduled({})
    del contract["builds"][0]["execution"]["orchestration"]
    contract["orchestration"] = {"engine": "airflow", "airflow": {"poolPerOutputTable": True}}
    return contract


def _runner_of_the_contract() -> Dict[str, Any]:
    """A task runner of the contract, which Forge refuses: it is a field of a build."""
    contract = _pools_of_the_contract()
    contract["orchestration"]["airflow"]["taskRunner"] = {"kind": "container", "image": IMAGE}
    return contract


def _warehouse_class(named: bool) -> Callable[[], Dict[str, Any]]:
    def contract() -> Dict[str, Any]:
        resources = {"computeClass": "transform-small"} if named else {"warehouse": "W"}
        return {
            "fluidVersion": "0.7.7",
            "kind": "DataProduct",
            "id": "library.lending.loans_v1",
            "name": "Library Loans",
            "metadata": {"owner": {"team": "library"}},
            "builds": [
                {
                    "id": "load",
                    "pattern": "embedded-logic",
                    "engine": "sql",
                    "properties": {"sql": "SELECT 1 AS loan_id"},
                    "outputs": ["loans"],
                    "execution": {
                        "runtime": {"platform": "snowflake", "resources": resources},
                        "trigger": {"type": "schedule", "schedule": "0 5 * * *"},
                    },
                }
            ],
            "exposes": [
                {
                    "exposeId": "loans",
                    "kind": "table",
                    "binding": {
                        "platform": "snowflake",
                        "format": "snowflake_table",
                        "location": {"database": "D", "schema": "S", "table": "LOANS"},
                    },
                    "contract": {"schema": [{"name": "loan_id", "type": "integer"}]},
                }
            ],
        }

    return contract


def _spark_upkeep() -> Dict[str, Any]:
    """A stream on this machine whose Iceberg table Spark maintains, every member set."""
    contract = local_contract()
    contract["exposes"][0]["iceberg"] = {
        "maintenance": {
            "backend": "spark",
            "schedule": "0 3 * * *",
            "timezone": "Europe/Zurich",
            "build": "ingest-orders",
            "compaction": {"enabled": True, "targetFileSizeMb": 256, "minInputFiles": 5},
            "rewriteManifests": {"enabled": True},
            "expireSnapshots": {"enabled": True, "olderThan": "P7D", "retainLast": 5},
            "removeOrphanFiles": {"enabled": True, "olderThan": "P3D"},
        }
    }
    return contract


def _glue_upkeep() -> Dict[str, Any]:
    contract = copy.deepcopy(GLUE_TABLE)
    contract["exposes"][0]["iceberg"] = {
        "maintenance": {
            "backend": "glue",
            "roleArn": ROLE,
            "runEveryHours": 12,
            "compaction": {},
            "expireSnapshots": {"olderThan": "P3D", "retainLast": 2, "cleanExpiredFiles": False},
            "removeOrphanFiles": {"olderThan": "P3D"},
        }
    }
    return contract


def _containers() -> Dict[str, Any]:
    """Every container of 0.7.7, at the contract and at a binding."""
    contract = copy.deepcopy(GLUE_TABLE)
    kinds = {kind: "shared" for kind in PREVIEW_CONTAINER_KINDS}
    contract["packaging"] = {"mode": "isolated", "pool": "lake", "containers": kinds}
    contract["exposes"][0]["binding"]["packaging"] = {
        "containers": {"athenaWorkgroup": "isolated", "kmsKey": "isolated"}
    }
    return contract


#: Each contract of 0.7.7 in ``examples/`` and ``tests/fixtures`` that uses one of these parts,
#: then made-up ones with every member the schemas allow.
CONTRACTS: Dict[str, Tuple[Callable[[], Dict[str, Any]], str]] = {
    "aws-streaming": (_file("tests/fixtures/packaging/aws_streaming_iceberg_077.yaml"), ""),
    "produced-protobuf": (
        _file("tests/fixtures/schema_registry/produced_protobuf_077.yaml"),
        "--provider aws",
    ),
    "produced-subjects": (
        _file("tests/fixtures/schema_registry/produced_subjects_077.yaml"),
        "--provider aws",
    ),
    "runner-of-a-build": (_runner_of_a_build, ""),
    "pools-of-the-contract": (_pools_of_the_contract, ""),
    "compute-class": (_warehouse_class(True), ""),
    "spark-upkeep": (_spark_upkeep, ""),
    "glue-upkeep": (_glue_upkeep, "--provider aws"),
    "containers": (_containers, "--provider aws"),
}


def forms(name: str) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """The contract ``name`` of 0.7.7, and the same one as ``into_extensions`` moves it."""
    old = CONTRACTS[name][0]()
    moved, left = ext.into_extensions(old)
    assert left == [], left
    new = {**moved, "fluidVersion": PREVIEW}
    required = [extension for extension, _path in ext.required_by(new)]
    if required:
        new["requiredExtensions"] = required
    return old, new


def test_every_contract_with_a_part_is_listed() -> None:
    held = {ext.OPERATIONS, ext.SNOWFLAKE}
    found = set()
    for folder in ("examples", "tests/fixtures"):
        for path in (ROOT / folder).rglob("*.y*ml"):
            try:
                document = yaml.safe_load(path.read_text(encoding="utf-8"))
            except (UnicodeDecodeError, yaml.YAMLError):
                continue  # a template, or several documents
            if not isinstance(document, dict) or document.get("fluidVersion") != "0.7.7":
                continue
            containers = (document.get("packaging") or {}).get("containers") or {}
            if set(containers) & set(PREVIEW_CONTAINER_KINDS) or any(
                move.target[1] in held for move in ext.moves(document)
            ):
                found.add(str(path.relative_to(ROOT)))
    listed = {
        "tests/fixtures/packaging/aws_streaming_iceberg_077.yaml",
        "tests/fixtures/schema_registry/produced_protobuf_077.yaml",
        "tests/fixtures/schema_registry/produced_subjects_077.yaml",
    }
    assert found <= listed and "tests/fixtures/packaging/aws_streaming_iceberg_077.yaml" in found


def test_the_made_up_contracts_hold_every_part() -> None:
    seen = set()
    for contract in (*(made() for made, _flags in CONTRACTS.values()), _runner_of_the_contract()):
        seen |= {(move.target[1], *move.target[2:]) for move in ext.moves(contract)}

    assert seen >= {
        (name, *row["new"].split("/"))
        for name in (ext.OPERATIONS, ext.SNOWFLAKE)
        for row in ext._entries()[name]["moves"]
    }


@pytest.fixture
def operator(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "home").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("COLUMNS", "200")
    for variable in ("FLUID_PROVIDER", "AWS_PROFILE", "AWS_ACCESS_KEY_ID", "AWS_ENDPOINT_URL"):
        monkeypatch.delenv(variable, raising=False)
    for variable, value in _OPERATOR.items():
        monkeypatch.setenv(variable, value)
    monkeypatch.setenv("FLUID_SCHEDULE_IMAGE_ALLOWLIST", "registry.example/library")
    monkeypatch.setenv("FLUID_SPARK_LOCAL_NAMESPACE_ALLOWLIST", "fluid/commerce")
    monkeypatch.setenv("FLUID_SPARK_CONTRACT_SQL_ALLOWLIST", "commerce.orders-stream")

    def refused(*_args: Any) -> None:
        raise OSError("no test of the forms connects anywhere")

    monkeypatch.setattr(socket.socket, "connect", refused)
    # Reading a subject of a registry asks the cloud; both forms ask the same.
    monkeypatch.setattr(
        "fluid_build.schema_registry.verify.attach_registry_checks", lambda plan, *a, **k: plan
    )
    return tmp_path


def _run(
    home: Path, monkeypatch: pytest.MonkeyPatch, name: str, argv: str
) -> Dict[str, Tuple[Any, Path]]:
    """The exit code of ``fluid <argv>`` and the folder of it, for each form."""
    found = {}
    for form, contract in zip(("old", "new"), forms(name), strict=True):
        folder = home / form / "product"
        folder.mkdir(parents=True)
        (folder / "fluid.workspace.yaml").write_text("version: 1\n", encoding="utf-8")
        (folder / "fluid.compute.yaml").write_text(_POLICY, encoding="utf-8")
        (folder / "contract.fluid.yaml").write_text(
            yaml.safe_dump(contract, sort_keys=False), encoding="utf-8"
        )
        monkeypatch.chdir(folder)
        found[form] = (main(argv.split()), folder)
    return found


def _as_0_7_7(text: str) -> str:
    """``text`` with each place of an extension as 0.7.7 names it."""
    places = (
        (
            f"builds[].extensions.{ext.OPERATIONS}.airflow",
            "builds[].execution.orchestration.airflow",
        ),
        (f"extensions.{ext.OPERATIONS}.icebergMaintenance", "iceberg.maintenance"),
        (f"extensions.{ext.OPERATIONS}.alerts", "alerts"),
        (f"extensions.{ext.OPERATIONS}.airflow", "orchestration.airflow"),
        (f"extensions.{ext.SNOWFLAKE}.computeClass", "resources.computeClass"),
        (f"/extensions/{ext.OPERATIONS}/icebergMaintenance", "/iceberg/maintenance"),
        (f"/extensions/{ext.OPERATIONS}/alerts", "/alerts"),
    )
    for new, old in places:
        text = text.replace(new, old)
    return text.replace(PREVIEW, "0.7.7")


def _differs(new: Any, old: Any, at: str = "") -> str:
    """The first place where two forms differ, with both values; ``""`` when they do not."""
    if isinstance(new, dict) and isinstance(old, dict):
        keys = sorted(set(new) | set(old), key=str)
        pairs = ((key, new.get(key, "<none>"), old.get(key, "<none>")) for key in keys)
    elif isinstance(new, list) and isinstance(old, list) and len(new) == len(old):
        pairs = zip(range(len(new)), new, old, strict=True)
    else:
        return "" if new == old else f"{at}: {new!r:.200} != {old!r:.200}"
    return next((found for k, a, b in pairs if (found := _differs(a, b, f"{at}/{k}"))), "")


def _alike(text: str, folder: Path) -> str:
    text = text.replace(str(folder.resolve()), "<folder>").replace(str(folder), "<folder>")
    return text.replace(PREVIEW, "0.7.7")


@pytest.mark.parametrize("name", CONTRACTS)
def test_validate_has_no_new_error(
    operator: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    found = _run(operator, monkeypatch, name, "validate contract.fluid.yaml --report report.json")

    said: Dict[str, List[Tuple[str, str]]] = {}
    for form, (_code, folder) in found.items():
        report = json.loads((folder / "report.json").read_text(encoding="utf-8"))
        said[form] = sorted(
            (issue["severity"], _as_0_7_7(_alike(issue["message"], folder)))
            for issue in report["issues"]
            if issue["severity"] in ("error", "warning")
        )
    assert said["new"] == said["old"]
    assert found["new"][0] == found["old"][0] == 0, said["old"]


@pytest.mark.parametrize("name", CONTRACTS)
def test_the_same_steps_of_a_plan(
    operator: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    argv = f"plan contract.fluid.yaml --out plan.json {CONTRACTS[name][1]}"

    found = _run(operator, monkeypatch, name, argv)

    steps = {}
    for form, (code, folder) in found.items():
        assert code == 0
        plan = (folder / "plan.json").read_text(encoding="utf-8")
        assert ext.READ_MARK not in plan
        actions = _put_back(json.loads(plan)["actions"])
        steps[form] = json.loads(_alike(json.dumps(actions, default=str), folder))
    assert _differs(steps["new"], steps["old"]) == ""


@pytest.mark.parametrize("name", CONTRACTS)
def test_the_same_opentofu(operator: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    argv = f"generate iac contract.fluid.yaml --out tofu {CONTRACTS[name][1]}"

    found = _run(operator, monkeypatch, name, argv)

    modules = {}
    for form, (code, folder) in found.items():
        files = sorted((folder / "tofu").rglob("*.tf.json"))
        texts = [json.loads(path.read_text(encoding="utf-8")) for path in files]
        # The copy of the contract beside a table keeps no extension's content: it differs.
        written = _alike(json.dumps(_without_copies(texts)), folder)
        modules[form] = [code, json.loads(_without_listing(written))]
    assert _differs(modules["new"], modules["old"]) == ""


def _without_listing(module: str) -> str:
    """``module`` without the contract that the comment of a table repeats: it is the copy of
    the contract there, and holds no extension's content."""
    return re.sub(r"FLUID contract:\\n```yaml.*?```", "<contract>", module)


#: A pod needs a namespace, which is the operator's to name.
_DAG_FLAGS = {"runner-of-a-build": "--task-namespace data --task-secret postgres"}


def _dags(folder: Path) -> Dict[str, str]:
    out = folder / "dags"
    return {
        # The comments of a 0.8.0 DAG name a place of an extension; nothing else differs.
        str(path.relative_to(out)): _as_0_7_7(_alike(path.read_text(encoding="utf-8"), folder))
        for path in sorted(out.rglob("*"))
        if path.is_file()
    }


@pytest.mark.parametrize("name", CONTRACTS)
def test_the_same_dags(operator: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    argv = "generate schedule contract.fluid.yaml --scheduler airflow -o dags"

    found = _run(operator, monkeypatch, name, f"{argv} {_DAG_FLAGS.get(name, '')}")

    assert found["new"][0] == found["old"][0]
    assert _dags(found["new"][1]) == _dags(found["old"][1])


def test_the_dags_hold_what_the_parts_say(
    operator: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without this, two empty folders would be alike."""
    argv = "generate schedule contract.fluid.yaml --scheduler airflow -o dags"

    found = _run(
        operator, monkeypatch, "runner-of-a-build", f"{argv} {_DAG_FLAGS['runner-of-a-build']}"
    )

    assert found["new"][0] == 0, capsys.readouterr()
    text = "".join(_dags(found["new"][1]).values())
    for wanted in (IMAGE, "zenduty_hook", "data-team@example.com", "/releases/subscriptions"):
        assert wanted in text


@pytest.mark.parametrize("name", CONTRACTS)
def test_the_same_output_of_compute(
    operator: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    said = {}
    for form, contract in zip(("old", "new"), forms(name), strict=True):
        folder = operator / form / "product"
        folder.mkdir(parents=True)
        (folder / "fluid.workspace.yaml").write_text("version: 1\n", encoding="utf-8")
        (folder / "fluid.compute.yaml").write_text(_POLICY, encoding="utf-8")
        (folder / "contract.fluid.yaml").write_text(
            yaml.safe_dump(contract, sort_keys=False), encoding="utf-8"
        )
        monkeypatch.chdir(folder)
        capsys.readouterr()
        code = main("compute resolve contract.fluid.yaml --json".split())
        said[form] = (code, _alike(capsys.readouterr().out, folder))
    # A 0.8.0 file has the class in the extension, and the answer names it there; nothing else
    # of the answer differs.
    code, answer = said["new"]
    for build in forms(name)[0].get("builds", []):
        old_place = f"builds[{build['id']}].execution.runtime.resources"
        new_place = f"builds[{build['id']}].extensions.{ext.SNOWFLAKE}.computeClass"
        assert f'"{old_place}"' not in answer
        answer = answer.replace(new_place, old_place)
    assert (code, answer) == said["old"]
    assert said["old"][0] == 0
    if name == "compute-class":
        assert "transform-small" in said["old"][1] and "DEV_TRANSFORM_XS" in said["old"][1]
        assert f"extensions.{ext.SNOWFLAKE}.computeClass" in said["new"][1]


def test_a_task_runner_of_the_contract_is_refused_in_both_forms(
    operator: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    said = {}
    old = _runner_of_the_contract()
    new = {**ext.into_extensions(old)[0], "fluidVersion": PREVIEW}
    for form, contract in (("old", old), ("new", new)):
        folder = operator / form
        folder.mkdir()
        (folder / "contract.fluid.yaml").write_text(
            yaml.safe_dump(contract, sort_keys=False), encoding="utf-8"
        )
        monkeypatch.chdir(folder)
        assert main("validate contract.fluid.yaml --report report.json".split()) == 1
        report = json.loads((folder / "report.json").read_text(encoding="utf-8"))
        (said[form],) = [i["message"] for i in report["issues"] if i["severity"] == "error"]

    assert "orchestration.airflow.taskRunner is not read" in said["old"]
    assert "a task runner is not read at the contract" in said["new"]
    assert f"builds[].extensions.{ext.OPERATIONS}.airflow.taskRunner" in said["new"]
