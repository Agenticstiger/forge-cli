# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A bundle carries the compute policy its release was made with: ``fluid bundle`` packs a snapshot
of ``fluid.compute.yaml`` under the MANIFEST digest, ``fluid plan`` records what the class is under
``planDigest``, and a bundle is read from its snapshot only, never from the file on disk."""

from __future__ import annotations

import io
import json
import logging
import tarfile
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
import yaml

import fluid_build.cli as cli_mod
from fluid_build import compute_policy as cp
from fluid_build import compute_snapshot
from fluid_build.cli import _apply_release_archive as arc
from fluid_build.cli import verify
from fluid_build.cli._common import CLIError
from fluid_build.cli.apply import run as apply_run
from fluid_build.cli.bundle import bundle_contract_id, materialize_contract
from fluid_build.cli.bundle import run as bundle_run
from fluid_build.cli.plan import run as plan_run
from fluid_build.cli.validate import run as validate_run
from fluid_build.cli.validate import validate_loaded_contract
from fluid_build.forge.core.bundle import COMPUTE_POLICY_MEMBER, build_bundle_tgz, write_tgz
from fluid_build.forge.core.plan_digest import read_bundle_digest
from tests.cli.test_verify_release_binding import _args, _release

pytestmark = pytest.mark.unit

LOG = logging.getLogger("test.bundle_compute_policy")

_POLICY = """\
fluidComputePolicy: 1
environments: [dev, prod]
defaultEnvironment: dev
snowflake:
  defaultClass: transform-small
  classes:
    transform-small:
      statementTimeoutSeconds: 3600
      warehouses: {dev: DEV_XS, prod: PRD_S}
"""


def _contract(**resources: Any) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "silver.shelf.loans",
        "name": "Loans",
        "metadata": {"layer": "Silver", "owner": {"team": "library-data"}},
        "builds": [
            {
                "id": "transform",
                "pattern": "embedded-logic",
                "engine": "sql",
                "properties": {"sql": "select 1 as LOAN_ID"},
                "execution": {
                    "trigger": {"type": "manual"},
                    "runtime": {"platform": "snowflake", "resources": resources},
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
                    "location": {"database": "SHELF_DB", "schema": "LENDING", "table": "LOANS"},
                },
                "contract": {"schema": [{"name": "LOAN_ID", "type": "integer"}]},
            }
        ],
    }


@pytest.fixture(autouse=True)
def _workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FLUID_ENV", raising=False)
    return tmp_path


def _run(run: Any, *argv: str) -> int:
    return run(cli_mod.build_parser().parse_args(list(argv)), LOG)


def _write(tmp_path: Path, contract: Dict[str, Any], policy: Optional[str] = _POLICY) -> None:
    (tmp_path / "contract.fluid.yaml").write_text(yaml.safe_dump(contract, sort_keys=False))
    if policy is not None:
        (tmp_path / cp.POLICY_FILENAME).write_text(policy)


def _bundle(*extra: str) -> int:
    return _run(
        bundle_run,
        "bundle",
        "contract.fluid.yaml",
        "--format",
        "tgz",
        "--out",
        "out.tgz",
        *extra,
    )


def _members(path: str = "out.tgz") -> List[str]:
    with tarfile.open(path) as tar:
        return tar.getnames()


def _plan(source: str, *extra: str) -> Dict[str, Any]:
    assert _run(plan_run, "plan", source, "--out", "plan.json", *extra) == 0
    return json.loads(Path("plan.json").read_text())


# ------------------------------------------------------------------ fluid bundle


def test_the_bundle_holds_the_policy_bytes_under_the_manifest(tmp_path: Path) -> None:
    _write(tmp_path, _contract(computeClass="transform-small"))
    assert _bundle() == 0
    with tarfile.open("out.tgz") as tar:
        packed = tar.extractfile(COMPUTE_POLICY_MEMBER).read()
        manifest = json.loads(tar.extractfile("MANIFEST.json").read())
    assert packed == _POLICY.encode()
    assert COMPUTE_POLICY_MEMBER in manifest["files"]


def test_a_default_class_is_snapshotted_for_a_contract_that_names_none(tmp_path: Path) -> None:
    _write(tmp_path, _contract())
    assert _bundle() == 0
    assert COMPUTE_POLICY_MEMBER in _members()


def test_no_policy_file_means_no_snapshot(tmp_path: Path) -> None:
    _write(tmp_path, _contract(), policy=None)
    assert _bundle() == 0
    assert COMPUTE_POLICY_MEMBER not in _members()


def test_an_unusable_policy_at_the_root_refuses_the_bundle(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(tmp_path, _contract(), policy="fluidComputePolicy: 9\n")
    assert _bundle() != 0
    assert not Path("out.tgz").exists()
    assert cp.POLICY_FILENAME in capsys.readouterr().err


@pytest.mark.parametrize("named", [False, True], ids=["no-class", "class-named"])
def test_a_policy_above_the_trusted_root_is_not_packed(tmp_path: Path, named: bool) -> None:
    """A workspace above a contract that is in no repository is not the contract's."""
    product = tmp_path / "product"
    product.mkdir()
    contract = _contract(**({"computeClass": "transform-small"} if named else {}))
    (product / "contract.fluid.yaml").write_text(yaml.safe_dump(contract, sort_keys=False))
    (tmp_path / "fluid.workspace.yaml").write_text("version: 1\n")
    (tmp_path / cp.POLICY_FILENAME).write_text(_POLICY)
    code = _run(
        bundle_run,
        "bundle",
        "product/contract.fluid.yaml",
        "--format",
        "tgz",
        "--out",
        "out.tgz",
    )
    if named:
        assert code != 0 and not Path("out.tgz").exists()
    else:
        assert code == 0 and COMPUTE_POLICY_MEMBER not in _members()


@pytest.mark.parametrize(
    "policy",
    [None, "fluidComputePolicy: 9\n"],
    ids=["no-policy-file", "policy-not-valid"],
)
def test_a_class_with_no_usable_policy_is_not_bundled(
    tmp_path: Path, policy: Optional[str], capsys: pytest.CaptureFixture[str]
) -> None:
    _write(tmp_path, _contract(computeClass="transform-small"), policy=policy)
    assert _bundle() != 0
    assert not Path("out.tgz").exists()
    assert cp.POLICY_FILENAME in capsys.readouterr().err


def test_a_class_the_policy_does_not_define_is_not_bundled(tmp_path: Path) -> None:
    _write(tmp_path, _contract(computeClass="serve-bi"))
    assert _bundle() != 0
    assert not Path("out.tgz").exists()


def test_a_contract_without_snowflake_packs_nothing(tmp_path: Path) -> None:
    contract = _contract()
    contract["builds"][0]["execution"]["runtime"]["platform"] = "local"
    contract["exposes"][0]["binding"] = {
        "platform": "local",
        "format": "csv",
        "location": {"path": "out/loans.csv"},
    }
    _write(tmp_path, contract)
    assert _bundle() == 0
    assert COMPUTE_POLICY_MEMBER not in _members()


def test_the_bundle_says_that_it_carries_no_policy(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    product = tmp_path / "product"
    product.mkdir()
    _write(product, _contract(), policy=None)
    (tmp_path / "fluid.workspace.yaml").write_text("version: 1\n")
    (tmp_path / cp.POLICY_FILENAME).write_text(_POLICY)
    assert (
        _run(
            bundle_run,
            "bundle",
            "product/contract.fluid.yaml",
            "--format",
            "tgz",
            "--out",
            "out.tgz",
        )
        == 0
    )
    printed = capsys.readouterr()
    said = " ".join([printed.out, printed.err, *(r.getMessage() for r in caplog.records)])
    assert "carries no compute policy" in " ".join(said.split())


# ------------------------------------------------------------------ fluid plan


def test_plan_records_class_warehouse_and_source(tmp_path: Path) -> None:
    _write(tmp_path, _contract(computeClass="transform-small"))
    plan = _plan("contract.fluid.yaml", "--env", "prod")
    assert plan["attribution"]["compute"] == [
        {
            "build": "transform",
            "class": "transform-small",
            "source": "contract",
            "environment": "prod",
            "warehouse": "PRD_S",
            "statementTimeoutSeconds": 3600,
            "statementQueuedTimeoutSeconds": None,
        }
    ]


def test_plan_of_a_bundle_reads_the_snapshot_not_the_file(tmp_path: Path) -> None:
    _write(tmp_path, _contract(computeClass="transform-small"))
    assert _bundle() == 0
    (tmp_path / cp.POLICY_FILENAME).write_text(_POLICY.replace("DEV_XS", "EDITED_XL"))
    plan = _plan("out.tgz")
    assert [row["warehouse"] for row in plan["attribution"]["compute"]] == ["DEV_XS"]


def test_plan_of_a_bundle_without_a_snapshot_reads_no_policy(tmp_path: Path) -> None:
    _write(tmp_path, _contract(), policy=None)
    assert _bundle() == 0
    (tmp_path / cp.POLICY_FILENAME).write_text(_POLICY)
    assert "compute" not in _plan("out.tgz")["attribution"]


def test_a_contract_warehouse_is_not_recorded_as_the_default_class(tmp_path: Path) -> None:
    _write(tmp_path, _contract(warehouse="MY_WH"))
    assert _plan("contract.fluid.yaml")["attribution"]["compute"] == []


def test_plan_records_the_default_class_of_a_build_with_no_resources(tmp_path: Path) -> None:
    contract = _contract()
    del contract["builds"][0]["execution"]["runtime"]["resources"]
    _write(tmp_path, contract)
    rows = _plan("contract.fluid.yaml")["attribution"]["compute"]
    assert [(r["warehouse"], r["source"]) for r in rows] == [("DEV_XS", "policy default")]


@pytest.mark.parametrize(
    "execution",
    [None, {"trigger": {"type": "manual"}}],
    ids=["no-execution", "no-runtime"],
)
def test_a_dbt_snowflake_build_with_no_platform_gets_the_default_class(
    execution: Optional[Dict[str, Any]],
) -> None:
    build: Dict[str, Any] = {"id": "model", "engine": "dbt-snowflake"}
    if execution is not None:
        build["execution"] = execution
    policy = cp.parse_policy(_POLICY.encode())
    decisions = cp.build_decisions({"builds": [build]}, policy, "prod")
    assert [(d.build, d.warehouse) for d in decisions] == [("model", "PRD_S")]


def test_a_warehouse_on_the_binding_leaves_the_row_out(tmp_path: Path) -> None:
    contract = _contract()
    contract["exposes"][0]["binding"]["location"]["warehouse"] = "MY_WH"
    _write(tmp_path, contract)
    assert _plan("contract.fluid.yaml")["attribution"]["compute"] == []


def test_a_recorded_warehouse_edited_in_the_plan_is_refused_by_apply(tmp_path: Path) -> None:
    _write(tmp_path, _contract(computeClass="transform-small"))
    plan = _plan("contract.fluid.yaml")
    plan["attribution"]["compute"][0]["warehouse"] = "BIG_XL"
    Path("plan.json").write_text(json.dumps(plan))
    with pytest.raises(CLIError) as caught:
        _run(apply_run, "apply", "plan.json", "--dry-run")
    assert "plan-tamper" in json.dumps(caught.value.context) + caught.value.event


def test_a_member_over_the_size_cap_is_a_policy_problem(tmp_path: Path) -> None:
    contract = _contract(computeClass="transform-small")
    _write(tmp_path, contract)
    build_bundle_tgz(contract, Path("out.tgz"), compute_policy=b"#" * (cp.MAX_POLICY_BYTES + 1))
    with pytest.raises(cp.ComputePolicyError) as caught:
        compute_snapshot.read_bundle_policy("out.tgz")
    assert caught.value.kind == "compute-policy-too-large"
    with pytest.raises(CLIError) as planned:
        _plan("out.tgz")
    assert planned.value.event == "plan_bundle_invalid"


# ------------------------------------------------------------------ fluid validate


@pytest.mark.parametrize("member", ["no-policy", "link", "declared-link"])
def test_a_bad_member_is_reported_for_a_contract_that_names_no_class(
    tmp_path: Path, member: str, capsys: pytest.CaptureFixture[str]
) -> None:
    contract = _contract()
    _write(tmp_path, contract)
    policy = None if member == "link" else b"fluidComputePolicy: 9\n"
    build_bundle_tgz(contract, Path("out.tgz"), compute_policy=policy)
    if member != "no-policy":
        with tarfile.open("out.tgz") as tar:
            kept = [
                (m, tar.extractfile(m).read())
                for m in tar.getmembers()
                if m.isfile() and m.name != COMPUTE_POLICY_MEMBER
            ]
        with tarfile.open("out.tgz", "w:gz") as tar:
            entry = tarfile.TarInfo(COMPUTE_POLICY_MEMBER)
            entry.type = tarfile.SYMTYPE
            entry.linkname = "MANIFEST.json"
            tar.addfile(entry)
            for info, data in kept:
                tar.addfile(info, io.BytesIO(data))
    if member == "declared-link":
        # The MANIFEST check refuses this one before the policy is read.
        assert _run(validate_run, "validate", "out.tgz", "--offline") != 0
        assert cli_mod.main(["doctor", "--contract", "out.tgz"]) != 0
        return
    assert compute_snapshot.bundle_findings(contract, "out.tgz")
    assert _run(validate_run, "validate", "out.tgz", "--offline") != 0
    capsys.readouterr()
    cli_mod.main(["doctor", "--contract", "out.tgz", "--json"])
    report = json.loads(capsys.readouterr().out)
    assert cp.POLICY_FILENAME in json.dumps(report["capabilities"])


def test_validate_strict_accepts_the_member(tmp_path: Path) -> None:
    _write(tmp_path, _contract(computeClass="transform-small"))
    assert _bundle() == 0
    assert _run(validate_run, "validate", "out.tgz", "--offline", "--strict") == 0


def test_a_bundle_is_checked_for_the_environment_it_was_built_for(tmp_path: Path) -> None:
    """The class has no warehouse for prod, and the bundle was built for dev."""
    _write(
        tmp_path,
        _contract(computeClass="transform-small"),
        policy=_POLICY.replace(", prod: PRD_S", ""),
    )
    assert _bundle("--env", "dev") == 0
    assert _run(validate_run, "validate", "out.tgz", "--offline") == 0


def test_validate_of_a_bundle_checks_against_the_snapshot(tmp_path: Path) -> None:
    _write(tmp_path, _contract(computeClass="transform-small"))
    assert _bundle() == 0
    (tmp_path / cp.POLICY_FILENAME).unlink()
    assert _run(validate_run, "validate", "out.tgz", "--offline") == 0


def test_a_snapshot_that_is_no_policy_is_refused(tmp_path: Path) -> None:
    contract = _contract(computeClass="transform-small")
    _write(tmp_path, contract)
    build_bundle_tgz(contract, Path("out.tgz"), compute_policy=b"fluidComputePolicy: 9\n")
    with pytest.raises(CLIError) as caught:
        _plan("out.tgz")
    assert caught.value.event == "plan_bundle_invalid"
    assert _run(validate_run, "validate", "out.tgz", "--offline") != 0


def test_a_snapshot_changed_after_the_bundle_was_written_is_refused(tmp_path: Path) -> None:
    _write(tmp_path, _contract(computeClass="transform-small"))
    assert _bundle() == 0
    with tarfile.open("out.tgz") as tar:
        files = {m.name: tar.extractfile(m).read() for m in tar.getmembers() if m.isfile()}
    files[COMPUTE_POLICY_MEMBER] = files[COMPUTE_POLICY_MEMBER].replace(b"DEV_XS", b"BIG_XL")
    write_tgz(Path("out.tgz"), files)
    with pytest.raises(CLIError):
        _plan("out.tgz")


# ------------------------------------------------------------------ a release


def test_a_release_unpacks_the_snapshot(tmp_path: Path) -> None:
    _write(tmp_path, _contract(computeClass="transform-small"))
    assert _bundle() == 0
    data = Path("out.tgz").read_bytes()
    scanned = arc.scan(data)
    dest = tmp_path / "unpacked"
    dest.mkdir()
    arc.extract(data, scanned, dest)
    arc.check_manifest(dest, scanned.manifest["digest"])
    assert (dest / COMPUTE_POLICY_MEMBER).read_text() == _POLICY


@pytest.mark.parametrize("link", [tarfile.LNKTYPE, tarfile.SYMTYPE], ids=["hard", "symbolic"])
def test_a_policy_member_that_is_a_link_is_refused(tmp_path: Path, link: bytes) -> None:
    """A link is no file, so the MANIFEST does not cover what it leads to."""
    _write(tmp_path, _contract(computeClass="transform-small"), policy=None)
    build_bundle_tgz(_contract(computeClass="transform-small"), Path("plain.tgz"))
    other = _POLICY.replace("DEV_XS", "BIG_XL").encode()
    with tarfile.open("plain.tgz") as tar:
        members = [(m, tar.extractfile(m).read()) for m in tar.getmembers() if m.isfile()]
    resolved = next(m.name for m, _ in members if m.name.startswith("contract.resolved"))
    with tarfile.open("out.tgz", "w:gz") as tar:
        first = tarfile.TarInfo(resolved)
        first.size = len(other)
        tar.addfile(first, io.BytesIO(other))
        entry = tarfile.TarInfo(COMPUTE_POLICY_MEMBER)
        entry.type = link
        entry.linkname = resolved
        tar.addfile(entry)
        for member, data in members:
            tar.addfile(member, io.BytesIO(data))
    with pytest.raises(cp.ComputePolicyError):
        compute_snapshot.read_bundle_policy("out.tgz")
    with pytest.raises(CLIError) as caught:
        _plan("out.tgz")
    assert caught.value.event == "plan_bundle_invalid"


def test_doctor_on_a_bundle_checks_against_the_snapshot(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(tmp_path, _contract(computeClass="transform-small"))
    assert _bundle() == 0
    (tmp_path / cp.POLICY_FILENAME).unlink()
    cli_mod.main(["doctor", "--contract", "out.tgz", "--json"])
    report = json.loads(capsys.readouterr().out)
    assert cp.POLICY_FILENAME not in json.dumps(report["capabilities"])


def test_verify_rebuilds_the_same_bundle_digest(tmp_path: Path) -> None:
    """``fluid verify --release`` compares the contract's bundle digest with the sealed one."""
    _write(tmp_path, _contract(computeClass="transform-small"))
    assert _bundle() == 0
    sealed = read_bundle_digest(Path("out.tgz"))
    assert verify._contract_bundle_digest("contract.fluid.yaml", None) == sealed


def test_the_loaded_contract_of_a_bundle_is_checked_against_the_snapshot(tmp_path: Path) -> None:
    """The door a catalog publish takes."""
    contract = _contract(computeClass="transform-small")
    _write(tmp_path, contract)
    assert _bundle() == 0
    (tmp_path / cp.POLICY_FILENAME).unlink()
    result = validate_loaded_contract(contract, contract_path="out.tgz", plugins=False)
    assert [m for m in result.errors if cp.POLICY_FILENAME in m] == []


def _released_contract() -> Dict[str, Any]:
    """The product the sealed release is of."""
    return {**_contract(computeClass="transform-small"), "id": "acme.orders"}


def _sealed_without_a_policy(env: str = "dev") -> str:
    """The digest a release sealed before bundles carried a policy."""
    compiled, _ = materialize_contract(Path("contract.fluid.yaml"), env, LOG)
    return build_bundle_tgz(
        compiled, Path("old.tgz"), contract_id=bundle_contract_id(compiled), dbt_projects={}
    )


def _verify_block(tmp_path: Path, digest: str) -> Dict[str, Any]:
    release = tmp_path / "rel-dev"
    if not release.exists():
        release = _release(tmp_path, "dev", digest)
    args = _args(Path("contract.fluid.yaml"), "dev", release, tmp_path / "report.json")
    return verify._release_block(args, "acme.orders")


def test_verify_passes_a_release_whose_bundle_carries_no_policy(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(tmp_path, _released_contract())
    sealed = _sealed_without_a_policy()
    block = _verify_block(tmp_path, sealed)
    assert block["contract_digest"] == sealed
    assert "carries no compute policy" in capsys.readouterr().out


def test_verify_refuses_a_changed_contract_against_a_release_without_a_policy(
    tmp_path: Path,
) -> None:
    _write(tmp_path, _released_contract())
    sealed = _sealed_without_a_policy()
    changed = _released_contract()
    changed["name"] = "Loans, renamed"
    _write(tmp_path, changed)
    with pytest.raises(CLIError) as caught:
        _verify_block(tmp_path, sealed)
    assert "was sealed from" in str(caught.value.context["message"])


def test_verify_refuses_a_policy_edited_after_sealing(tmp_path: Path) -> None:
    _write(tmp_path, _released_contract())
    assert _bundle("--env", "dev") == 0
    sealed = read_bundle_digest(Path("out.tgz"))
    assert _verify_block(tmp_path, sealed)["contract_digest"] == sealed
    (tmp_path / cp.POLICY_FILENAME).write_text(_POLICY.replace("DEV_XS", "BIG_XL"))
    with pytest.raises(CLIError) as caught:
        _verify_block(tmp_path, sealed)
    message = str(caught.value.context["message"])
    assert cp.POLICY_FILENAME in message
    assert verify._contract_bundle_digest("contract.fluid.yaml", "dev") in message


@pytest.mark.parametrize(
    "resources, today",
    [
        ({"computeClass": "transform-small"}, _POLICY.replace("transform-small", "renamed")),
        ({}, "fluidComputePolicy: 9\n"),
    ],
    ids=["class-renamed", "policy-invalid"],
)
def test_verify_passes_an_old_release_though_the_policy_cannot_be_used_today(
    tmp_path: Path, resources: Dict[str, Any], today: str
) -> None:
    _write(tmp_path, {**_contract(**resources), "id": "acme.orders"}, policy=today)
    sealed = _sealed_without_a_policy()
    assert _verify_block(tmp_path, sealed)["contract_digest"] == sealed


def test_verify_passes_an_old_release_where_the_policy_is_no_longer_trusted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A CI image or an unpacked archive: no ``.git``, a workspace file that names no root."""
    product = tmp_path / "product"
    product.mkdir()
    (tmp_path / "fluid.workspace.yaml").write_text("name: library\n")
    (tmp_path / cp.POLICY_FILENAME).write_text(_POLICY)
    _write(product, _released_contract(), policy=None)
    monkeypatch.chdir(product)
    sealed = _sealed_without_a_policy()
    assert _verify_block(tmp_path, sealed)["contract_digest"] == sealed


def test_verify_refuses_a_release_with_a_policy_when_the_policy_is_broken_today(
    tmp_path: Path,
) -> None:
    _write(tmp_path, _released_contract())
    assert _bundle("--env", "dev") == 0
    sealed = read_bundle_digest(Path("out.tgz"))
    (tmp_path / cp.POLICY_FILENAME).write_text("fluidComputePolicy: 9\n")
    with pytest.raises(CLIError) as caught:
        _verify_block(tmp_path, sealed)
    message = str(caught.value.context["message"])
    assert "was not compared" in message and cp.POLICY_FILENAME in message


def test_verify_refuses_a_release_that_pins_no_bundle_digest(tmp_path: Path) -> None:
    _write(tmp_path, _released_contract(), policy="fluidComputePolicy: 9\n")
    with pytest.raises(CLIError):
        _verify_block(tmp_path, "")
