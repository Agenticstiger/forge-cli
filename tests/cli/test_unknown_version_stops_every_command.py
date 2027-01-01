# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A command that acts refuses a contract this Forge does not know.

A ``fluidVersion`` this package bundles no schema for, or a ``requiredExtensions`` entry, means
Forge would ignore a part of the contract without knowing what it says. Every command of the
parser is classed here as one that acts or one that does not, so a new command cannot be added
without somebody deciding which it is.
"""

from __future__ import annotations

import argparse
import copy
import json
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

from fluid_build import _schema_versions
from fluid_build.cli import build_parser, main
from fluid_build.forge.core.artifact_fanout import DEFAULT_EMIT, EMIT_KEYS
from fluid_build.forge.core.plan_digest import inject_digests
from fluid_build.schema_manager import SchemaCache, SchemaVersion

pytestmark = pytest.mark.unit

CONTRACT = "contract.fluid.yaml"
#: A closed port: nothing a command tries to reach may answer, on the unfixed code either.
NOWHERE = "http://127.0.0.1:9"

_BASE: Dict[str, Any] = {
    "fluidVersion": "0.7.5",
    "kind": "DataProduct",
    "id": "example.garden_orders",
    "name": "Garden orders",
    "description": "Orders of a garden shop.",
    "domain": "garden",
    "metadata": {"layer": "Bronze", "owner": {"team": "data-platform"}},
    "builds": [
        {
            "id": "orders",
            "pattern": "embedded-logic",
            "engine": "sql",
            "properties": {"sql": "SELECT 1 AS id"},
            "execution": {"trigger": {"type": "schedule", "cron": "0 3 * * *"}},
            "outputs": ["orders"],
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
            },
            "contract": {"schema": [{"name": "id", "type": "integer"}]},
        }
    ],
}

#: What Forge does not know: (fluidVersion, a schema of it in the download cache, extra members,
#: what the refusal names).
UNKNOWN = {
    "version": ("9.9.9", False, {}, "9.9.9"),
    "downloaded": ("0.7.8", True, {}, "0.7.8"),
    "extension": ("0.7.5", False, {"requiredExtensions": ["com.example.costs"]}, "example.costs"),
}

#: Every command that acts on a contract or gives a verdict about one: its arguments after the
#: command's own words. ``{c}`` is the contract file, ``{b}`` a bundle of it.
ACTS: Dict[str, List[str]] = {
    "plan": ["{c}"],
    "apply": ["{c}", "--yes"],
    "ship": ["{c}", "--dry-run"],
    "verify": ["{c}"],
    "preview create": ["{c}", "--from-env", "prod", "--pr", "1"],
    "preview destroy": ["{c}", "--from-env", "prod", "--pr", "1"],
    "preview sweep": ["{c}", "--from-env", "prod", "--expired", "--dry-run"],
    "contract-tests": ["{c}"],
    "contract-validation": ["{c}"],
    "test": ["{c}"],
    "profile": ["{c}", "--source", "orders"],
    "privacy-audit": ["{c}", "--source", "a.csv", "--synthetic", "b.csv", "--without-holdout"],
    "mask": ["{c}", "--in", "a.csv", "--out", "masked"],
    "scaffold-composer": ["{c}", "--out-dir", "composer"],
    "generate-airflow": ["{c}", "-o", "airflow.py"],
    "generate transformation": ["{c}", "-o", "transformation"],
    "generate schedule": ["{c}", "--scheduler", "airflow", "-o", "dags"],
    "generate ci": ["{c}"],
    "generate standard": ["{c}", "--format", "odcs", "-o", "odcs.yaml"],
    "generate artifacts": ["{b}", "--out", "artifacts"],
    "generate dbt-tests": ["{c}", "-o", "schema.yml"],
    "generate iac": ["{c}"],
    "generate vector": ["{c}"],
    "generate flink": ["{c}"],
    "generate pyspark-schema": ["{c}"],
    "export": ["{c}", "--engine", "airflow", "-o", "export"],
    "export-opds": ["{c}", "--out", "opds.json"],
    "odps export": ["{c}", "--out", "odps.json"],
    "odps-bitol export": ["{c}", "--out", "bitol.yaml"],
    "odcs export": ["{c}", "--out", "odcs.yaml"],
    "mcp output-port serve": ["{c}"],
    "mcp output-port list": ["{c}"],
    "mcp output-port doctor": ["{c}"],
    "datamesh-manager publish": ["{c}", "--dry-run", "--api-url", NOWHERE, "--api-key", "x"],
    "datamesh-manager promote": ["{c}", "--dry-run", "--api-url", NOWHERE, "--api-key", "x"],
    "publish": ["{c}", "--dry-run", "--target", f"datamesh-manager:{NOWHERE}"],
    "genie apply": ["{c}", "--estate", "garden", "--dry-run"],
    "secrets check": ["{c}"],
    "policy check": ["{c}"],
    "policy compile": ["{c}"],
    "policy-check": ["{c}"],
    "policy-compile": ["{c}"],
    "bundle": ["{c}", "--format", "tgz", "-o", "out.tgz"],
    "compute resolve": ["{c}"],
    "diff": ["{c}"],
}

_NOTHING = "takes no contract"
_AUTHORING = "writes or edits a contract; it builds and publishes nothing"
_READS = "reads; it builds, publishes and serves nothing"

#: Every other command of the parser, and why it does not refuse.
DOES_NOT_ACT: Dict[str, str] = {
    "validate": "reports on the contract and says so in a note",
    "viz-graph": _READS,
    "docs": _READS,
    "split": _AUTHORING,
    "viz-plan": _READS,
    "status": _READS,
    "stats": _READS,
    "datamesh-manager status": _READS,
    "contract digest": _READS,
    "contract apply-suggestion": _AUTHORING,
    "contract upgrade": _AUTHORING,
    "contract migrate-product-type": _AUTHORING,
    "compute classes": "reads the compute policy, not the contract",
    "preview list": "lists the project's own records",
    "retention sweep": "tested by its own class below: it leaves the product unswept",
    "schedule-sync": "pushes DAG files and reads no contract",
    "policy apply": "reads bindings.json, which policy compile does not write for such a contract",
    "policy-apply": "reads bindings.json, which policy compile does not write for such a contract",
    "validate-artifacts": "reads a folder of generated artifacts",
    "verify-signature": "reads the bytes of a bundle",
    "rollback": "reads the state an apply wrote",
    "genie remove": "trashes a space by the estate's id",
    "init": _AUTHORING,
    "demo": "runs the built-in contract",
    "import": _AUTHORING,
    "product-new": _AUTHORING,
    "product-add": _AUTHORING,
    "forge": _AUTHORING,
    "forge data-model from-ddl": _AUTHORING,
    "forge data-model from-intent": _AUTHORING,
    "forge data-model from-source": _AUTHORING,
    "forge data-model validate": _READS,
    "forge data-model diff": _READS,
    "forge data-model learn": _AUTHORING,
    "forge data-model dump-ddl": _NOTHING,
    "mcp": _NOTHING,
    "mcp serve": "serves the authoring tools",
    "mcp output-port": _NOTHING,
    "generate": _NOTHING,
    "policy": _NOTHING,
    "runs status": _NOTHING,
    "runs verify-release": "checks the bytes of a sealed release",
    "runs receipt record": "records a report about a sealed release",
    "runs receipt check": "reads receipts of a sealed release",
    "runs deploy": "copies the files a sealed release pins; fluid ship refuses to seal one",
    "runs logs": _NOTHING,
    "runs diff": _NOTHING,
    "workspace": _NOTHING,
    "workspace init": _NOTHING,
    "workspace info": _NOTHING,
    "workspace team list": _NOTHING,
    "workspace team add": _NOTHING,
    "workspace version create": _AUTHORING,
    "workspace version list": _NOTHING,
    "workspace changes create": _AUTHORING,
    "workspace changes list": _NOTHING,
    "workspace changes review": _NOTHING,
    "workspace changes approve": _NOTHING,
    "workspace activity": _NOTHING,
    **{
        name: _NOTHING
        for name in (
            "skills",
            "skills update",
            "skills show",
            "skills compile",
            "skills install",
            "plugins",
            "plugins list",
            "exporters",
            "scaffold-ide",
            "doctor",
            "providers",
            "provider-init",
            "version",
            "roadmap",
            "odps",
            "odps import",
            "odps validate",
            "odps info",
            "odps-bitol validate",
            "odps-bitol info",
            "odcs import",
            "odcs validate",
            "odcs info",
            "datamesh-manager list",
            "datamesh-manager get",
            "datamesh-manager delete",
            "datamesh-manager teams",
            "datamesh-manager wipe",
            "datamesh-manager list-contracts",
            "datamesh-manager get-contract",
            "datamesh-manager delete-contract",
            "ai",
            "ai setup",
            "ai status",
            "ai models",
            "ai test",
            "secrets login",
            "secrets verify",
            "secrets rotate",
            "market",
            "auth",
            "auth login",
            "auth status",
            "auth logout",
            "auth list",
            "auth doctor",
            "marketplace",
            "marketplace search",
            "marketplace info",
            "marketplace instantiate",
            "marketplace categories",
            "config",
            "config list",
            "config set",
            "config get",
            "ide",
            "ide setup",
            "ide lsp start",
            "ide lsp completions",
            "ide completion",
            "ide validate",
            "agents",
            "agents list",
            "agents show",
            "agents prune",
            "describe",
        )
    },
}


#: A compute policy, which ``compute resolve`` asks for before it reads the contract.
_POLICY = """\
fluidComputePolicy: 1
environments: [dev]
defaultEnvironment: dev
snowflake:
  defaultClass: small
  classes:
    small:
      statementTimeoutSeconds: 3600
      limits: {type: STANDARD, maxSize: SMALL}
      warehouses: {dev: DEV_XS}
"""


def _leaves(parser: argparse.ArgumentParser, words: tuple = ()) -> List[str]:
    """Every command a user can type, as its words."""
    groups = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    if not groups:
        return [" ".join(words)]
    found: List[str] = []
    for group in groups:
        seen: set = set()
        for name, sub in group.choices.items():
            if id(sub) not in seen:  # an alias is the same parser under a second name
                seen.add(id(sub))
                found.extend(_leaves(sub, (*words, name)))
    if words and parser.get_default("func"):
        found.append(" ".join(words))
    return found


def test_every_command_is_classed_as_one_that_acts_or_one_that_does_not() -> None:
    commands = set(_leaves(build_parser(None)))
    classed = set(ACTS) | set(DOES_NOT_ACT)
    assert not commands - classed, "say in ACTS or DOES_NOT_ACT what these do"
    assert not classed - commands, "these are no commands any more"
    assert not set(ACTS) & set(DOES_NOT_ACT)


@pytest.fixture
def work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty project folder, HOME outside it, and no way out of the machine."""
    home, folder = tmp_path / "home", tmp_path / "work"
    home.mkdir()
    folder.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(folder)
    monkeypatch.setenv("COLUMNS", "1000")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    for name in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY"):
        monkeypatch.setenv(name, NOWHERE)
    for name in ("FLUID_ENV", "FLUID_PROVIDER", "FLUID_RUN_ID", "FLUID_CC_ENDPOINT"):
        monkeypatch.delenv(name, raising=False)
    return folder


def _download(version: str) -> None:
    """Put a schema of ``version`` where ``fluid validate`` leaves one it downloaded."""
    bundled = Path(_schema_versions.__file__).parent / "schemas" / "fluid-schema-0.7.7.json"
    schema = json.loads(bundled.read_text(encoding="utf-8"))
    schema["properties"]["fluidVersion"] = {"type": "string"}
    SchemaCache().cache_schema(SchemaVersion.parse(version), schema)


def _contract(kind: str) -> Dict[str, Any]:
    version, downloaded, extra, _named = UNKNOWN[kind]
    contract = {**copy.deepcopy(_BASE), "fluidVersion": version, **extra}
    if downloaded:
        _download(version)
    return contract


def _write(contract: Dict[str, Any]) -> None:
    Path(CONTRACT).write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")


def _bundle_as_a_newer_forge_would(monkeypatch: pytest.MonkeyPatch) -> str:
    """``fluid bundle`` of the contract with the refusal off: the archive a Forge that knows
    the version would have written."""
    with monkeypatch.context() as patched:
        patched.setattr(_schema_versions, "why_not_act", lambda _contract: None, raising=False)
        made = str(Path.cwd().parent / "made.tgz")
        assert main(["bundle", CONTRACT, "--format", "tgz", "-o", made]) == 0
    return made


def _files(folder: Path) -> List[str]:
    """What the folder holds, without a run's own bookkeeping: ``.fluid/`` and the reports
    ``fluid ship`` writes of a stage that failed."""
    found = (path.relative_to(folder) for path in folder.rglob("*") if path.is_file())
    return sorted(
        str(path)
        for path in found
        if ".fluid" not in path.parts and not str(path).startswith("runtime/ship-")
    )


def _run(argv: List[str], capfd: pytest.CaptureFixture, caplog: pytest.LogCaptureFixture):
    capfd.readouterr()
    caplog.clear()
    try:
        code = main(argv)
    except SystemExit as stopped:  # argparse, and a command that exits itself
        code = stopped.code
    out, err = capfd.readouterr()
    return code, " ".join(f"{out} {err} {caplog.text}".split())


def _assert_refused(code: Any, said: str, kind: str) -> None:
    assert code == 1, f"exit {code}: {said[-2000:]}"  # what plan answers for such a contract
    assert "does not know" in said, said[-2000:]
    assert UNKNOWN[kind][3] in said, said[-2000:]
    assert "syntax is valid" not in said, "the advice for a file that cannot be read"


@pytest.mark.parametrize("kind", sorted(UNKNOWN))
@pytest.mark.parametrize("command", sorted(ACTS))
def test_a_command_that_acts_refuses(
    command: str,
    kind: str,
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _write(_contract(kind))
    if command == "compute resolve":
        Path("fluid.compute.yaml").write_text(_POLICY, encoding="utf-8")
    bundle = ""
    if "{b}" in ACTS[command]:
        bundle = _bundle_as_a_newer_forge_would(monkeypatch)
    args = [a.replace("{c}", CONTRACT).replace("{b}", bundle) for a in ACTS[command]]
    before = _files(work)

    code, said = _run([*command.split(), *args], capfd, caplog)

    _assert_refused(code, said, kind)
    assert _files(work) == before, "something was written before the refusal"


@pytest.mark.parametrize(
    "extra, code",
    [
        ({"fluidVersion": "9.9.9"}, "ERR_CONTRACT_VERSION_UNKNOWN"),
        ({"requiredExtensions": ["com.example.costs"]}, "ERR_CONTRACT_REQUIRED_EXTENSION_UNKNOWN"),
        (
            {"fluidVersion": "0.8.0-preview.1", "alerts": [{"name": "late"}]},
            "ERR_CONTRACT_TOOL_PART_NOT_READ",
        ),
    ],
    ids=["version", "extension", "tool-part"],
)
def test_fluid_test_gives_the_code_of_the_refusal(
    extra: Dict[str, Any],
    code: str,
    work: Path,
    capfd: pytest.CaptureFixture,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _write({**copy.deepcopy(_BASE), **extra})

    exit_code, said = _run(["test", CONTRACT], capfd, caplog)

    assert exit_code == 1 and code in said, said[-2000:]
    assert "ERR_CONTRACT_LOAD_FAILED" not in said, said[-2000:]


#: ``--emit`` takes each of these through a reader of its own; ``odps`` is the old name of ``opds``.
EMITS = [*EMIT_KEYS, "odps", ",".join(DEFAULT_EMIT)]


@pytest.mark.parametrize("given", ["{b}", "{c}"], ids=["bundle", "contract"])
@pytest.mark.parametrize("kind", sorted(UNKNOWN))
@pytest.mark.parametrize("emit", EMITS)
def test_every_emit_of_generate_artifacts_refuses(
    emit: str,
    kind: str,
    given: str,
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture,
    caplog: pytest.LogCaptureFixture,
) -> None:
    contract = _contract(kind)
    contract["extensions"] = {"customScaffold": {"bundles": []}}
    _write(contract)
    source = _bundle_as_a_newer_forge_would(monkeypatch) if given == "{b}" else CONTRACT
    before = _files(work)

    argv = ["generate", "artifacts", source, "--out", "artifacts", "--emit", emit]
    code, said = _run(argv, capfd, caplog)

    _assert_refused(code, said, kind)
    assert _files(work) == before, "something was written before the refusal"


@pytest.mark.parametrize(
    "command", ["validate", "viz-graph", "docs", "split", "datamesh-manager status"]
)
def test_a_command_that_only_reads_still_reads(
    command: str, work: Path, capfd: pytest.CaptureFixture, caplog: pytest.LogCaptureFixture
) -> None:
    _write(_contract("version"))
    args = {
        "viz-graph": [CONTRACT, "--format", "dot", "-o", "graph.dot"],
        "docs": ["--src", ".", "--out", "site"],
        "datamesh-manager status": [CONTRACT, "--api-url", NOWHERE, "--api-key", "x"],
    }.get(command, [CONTRACT])

    _code, said = _run([*command.split(), *args], capfd, caplog)

    assert "Nothing was built" not in said, said[-2000:]


@pytest.mark.parametrize("kind", sorted(UNKNOWN))
class TestWhatApplyIsGiven:
    """``fluid apply`` with a plan, a bundle or a sealed release of such a contract."""

    def test_a_plan(self, kind, work, capfd, caplog) -> None:
        plan = {"format_version": "0.7.5", "mode": "amend", "actions": []}
        plan["contract"] = _contract(kind)
        Path("plan.json").write_text(
            json.dumps(inject_digests(plan, bundle_path=None)), encoding="utf-8"
        )
        before = _files(work)
        code, said = _run(["apply", "plan.json", "--yes"], capfd, caplog)
        _assert_refused(code, said, kind)
        assert _files(work) == before

    def test_a_bundle(self, kind, work, monkeypatch, capfd, caplog) -> None:
        _write(_contract(kind))
        bundle = _bundle_as_a_newer_forge_would(monkeypatch)
        before = _files(work)
        code, said = _run(["apply", bundle, "--yes"], capfd, caplog)
        _assert_refused(code, said, kind)
        assert _files(work) == before

    @pytest.mark.parametrize("flags", [[], ["--mode", "dry-run"]], ids=["apply", "dry-run"])
    def test_a_sealed_release(self, kind, flags, work, monkeypatch, capfd, caplog) -> None:
        from tests.cli._release_tars import seal

        release = work.parent / "release"
        with monkeypatch.context() as patched:
            patched.setattr(_schema_versions, "why_not_act", lambda _c: None, raising=False)
            seal(release, _contract(kind))
        code, said = _run(["apply", str(release), "--env", "dev", "--yes", *flags], capfd, caplog)
        _assert_refused(code, said, kind)
        assert _files(work) == []
        assert not (work / ".fluid" / "release").exists(), "the release was unpacked"


@pytest.mark.parametrize("kind", sorted(UNKNOWN))
def test_diff_of_two_contracts_cannot_compare_one_it_does_not_know(
    kind: str, work: Path, capfd: pytest.CaptureFixture, caplog: pytest.LogCaptureFixture
) -> None:
    """Exit 2, as for any contract it cannot compare: 1 means breaking changes here."""
    _write(_contract(kind))
    Path("before.fluid.yaml").write_text(yaml.safe_dump(_BASE), encoding="utf-8")

    code, said = _run(["diff", CONTRACT, "--baseline", "before.fluid.yaml"], capfd, caplog)

    assert code == 2, said[-2000:]
    assert "does not know" in said and UNKNOWN[kind][3] in said, said[-2000:]


class TestRetentionLeavesTheProductUnswept:
    """Retention deletes data, so a ``retention`` block Forge cannot fully read settles nothing."""

    def _old_run(self, work: Path) -> Path:
        import os

        product = work / ".fluid" / "runs" / "example.garden_orders"
        old = product / "orders" / "runs" / "run-1.json"
        old.parent.mkdir(parents=True)
        old.write_text("{}", encoding="utf-8")
        os.utime(old, (0, 0))
        return old

    def test_a_contract_it_knows_is_swept(self, work, capfd, caplog) -> None:
        _write(copy.deepcopy(_BASE))
        old = self._old_run(work)
        code, said = _run(["retention", "sweep", CONTRACT], capfd, caplog)
        assert code == 0, said
        assert not old.exists()

    @pytest.mark.parametrize("kind", sorted(UNKNOWN))
    def test_a_contract_it_does_not_know_is_not(self, kind, work, capfd, caplog) -> None:
        _write(_contract(kind))
        old = self._old_run(work)
        code, said = _run(["retention", "sweep", CONTRACT], capfd, caplog)
        _assert_refused(code, said, kind)
        assert old.exists()
