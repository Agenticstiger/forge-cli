# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``policy.privacy.masking`` on an AWS, GCP or Snowflake expose: a note, never a refusal.

Only forge-cli's DuckDB acquisition runner masks, at landing, before the rows leave the machine
(``build_runners/_masking.py``). A dbt model or embedded SQL that writes an AWS, GCP or
Snowflake expose applies nothing, and Snowflake has no acquisition loader at all. The contract
still validates, plans and emits (nothing breaks), so ``fluid validate`` says so and names the
columns in its notes, and ``fluid plan`` prints the same text. A note, because ``fluid ship``
runs ``fluid validate --strict``, which does not fail on a note and does on a warning.
Databricks refuses the same declaration; that gate is pinned below as unchanged.
"""

from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
import yaml

from fluid_build import engine
from fluid_build.cli import main
from fluid_build.iac import IAC_PLUGINS
from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.iac.governance_validation import validate_governance
from fluid_build.iac.masking_gate import masking_notes
from fluid_build.iac.providers import databricks as dbx

pytestmark = pytest.mark.unit

PLATFORMS = ["aws", "gcp", "snowflake"]

_LOCATIONS: Dict[str, Dict[str, Any]] = {
    "aws": {
        "format": "parquet",
        "location": {
            "database": "garden_club",
            "table": "members",
            "bucket": "garden-club-lake",
            "path": "curated/members/",
            "region": "us-east-1",
        },
    },
    "gcp": {
        "format": "bigquery_table",
        "location": {
            "project": "garden-club-proj",
            "dataset": "club",
            "table": "members",
            "region": "europe-west1",
        },
    },
    "snowflake": {
        "format": "snowflake_table",
        "location": {
            "account": "gardenclub-acct",
            "database": "CLUB",
            "schema": "PUBLIC",
            "table": "MEMBERS",
        },
    },
}

_MASKING = [{"column": "phone", "strategy": "mask", "params": {"keepLast": 4}}]


def _build(platform: str, kind: str, outputs: Optional[List[str]] = ("members",), bid="load"):
    build: Dict[str, Any] = {"id": bid}
    if kind == "dbt":
        build.update(
            pattern="hybrid-reference",
            engine="dbt",
            repository="./models/members",
            properties={"model": "members"},
        )
    elif kind == "sql":
        build.update(
            pattern="embedded-logic",
            engine="sql",
            properties={"sql": "SELECT 1 AS member_id, 'Rose' AS name, '+441632960961' AS phone"},
        )
    else:
        build.update(
            pattern="acquisition",
            engine="duckdb",
            properties={
                "source": {"kind": "filesystem", "mode": "full_refresh"},
                "sink": {"format": "parquet"},
            },
        )
    if outputs is not None:
        build["outputs"] = list(outputs)
    build["execution"] = {"trigger": {"type": "manual"}, "runtime": {"platform": platform}}
    return build


def _contract(platform: str, *writers: str, masking: Any = _MASKING, builds=None):
    """A schema-valid contract exposing ``members`` on ``platform``, written by ``writers``."""
    expose: Dict[str, Any] = {
        "exposeId": "members",
        "kind": "table",
        "binding": {"platform": platform, **copy.deepcopy(_LOCATIONS[platform])},
        "contract": {
            "schema": [
                {"name": "member_id", "type": "integer"},
                {"name": "name", "type": "string"},
                {"name": "phone", "type": "string"},
            ]
        },
    }
    if masking:
        expose["policy"] = {"privacy": {"masking": copy.deepcopy(masking)}}
    contract: Dict[str, Any] = {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": f"club.garden.members_{platform}",
        "name": "Garden Club Members",
        "description": "Members of a garden club",
        "domain": "club",
        "metadata": {"layer": "Gold", "owner": {"team": "club-secretary"}},
        "exposes": [expose],
    }
    chosen = (
        builds
        if builds is not None
        else [_build(platform, kind, bid=f"load_{i}") for i, kind in enumerate(writers)]
    )
    if chosen:
        contract["builds"] = chosen
    return contract


def _write(tmp_path: Path, contract: Dict[str, Any], name: str = "c.fluid.yaml") -> str:
    path = tmp_path / name
    path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    return str(path)


def _flat(capsys: pytest.CaptureFixture) -> str:
    captured = capsys.readouterr()
    return " ".join((captured.out + " " + captured.err).split())


_NOTES = {
    ("aws", True): (
        "exposes[members]: aws does not apply the declared policy.privacy.masking (phone). "
        "The build that writes this expose must treat these columns; fluid verify checks the "
        "landed values. An acquisition build on DuckDB applies it at landing."
    ),
    ("gcp", True): (
        "exposes[members]: gcp does not apply the declared policy.privacy.masking (phone). "
        "The build that writes this expose must treat these columns; fluid verify checks the "
        "landed values. An acquisition build on DuckDB applies it at landing."
    ),
    ("snowflake", True): (
        "exposes[members]: snowflake does not apply the declared policy.privacy.masking "
        "(phone). The build that writes this expose must treat these columns; fluid verify "
        "checks the landed values."
    ),
    ("aws", False): (
        "exposes[members]: aws does not apply the declared policy.privacy.masking (phone). "
        "No build in this contract writes this expose: whatever lands its rows must treat "
        "these columns; fluid verify checks the landed values. An acquisition build on DuckDB "
        "applies it at landing."
    ),
    ("gcp", False): (
        "exposes[members]: gcp does not apply the declared policy.privacy.masking (phone). "
        "No build in this contract writes this expose: whatever lands its rows must treat "
        "these columns; fluid verify checks the landed values. An acquisition build on DuckDB "
        "applies it at landing."
    ),
    ("snowflake", False): (
        "exposes[members]: snowflake does not apply the declared policy.privacy.masking "
        "(phone). No build in this contract writes this expose: whatever lands its rows must "
        "treat these columns; fluid verify checks the landed values."
    ),
}

_FIXES = {
    ("aws", True): (
        "Treat these columns in the build that writes this expose, or land it with an "
        "acquisition build on DuckDB where the platform has one; fluid verify checks the "
        "landed values."
    ),
    ("snowflake", True): (
        "Treat these columns in the build that writes this expose; fluid verify checks the "
        "landed values."
    ),
}
_FIXES[("gcp", True)] = _FIXES[("aws", True)]


def _expected(platform: str, *, writer: bool = True) -> str:
    return _NOTES[(platform, writer)]


def _warns(platform: str, text: str, *, writer: bool = True) -> bool:
    return _expected(platform, writer=writer) in text


# ── the note text ──────────────────────────────────────────────────────


@pytest.mark.parametrize("platform", PLATFORMS)
def test_the_text_names_the_columns_and_gives_the_hint_only_where_one_exists(platform):
    found = masking_notes(_contract(platform, "dbt"))
    assert found == [_expected(platform)]
    assert ("DuckDB" in found[0]) == (platform != "snowflake")
    assert "+4416" not in found[0]


# ── validate ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("writer", ["dbt", "sql"])
@pytest.mark.parametrize("platform", PLATFORMS)
def test_validate_notes_it_and_strict_still_passes(tmp_path, capsys, platform, writer):
    path = _write(tmp_path, _contract(platform, writer))

    code = main(["validate", path])
    assert code == 0
    out = _flat(capsys)
    assert "Valid FLUID contract" in out and "Validation Notes:" in out and _warns(platform, out)
    assert "warning(s)" not in out

    code = main(["validate", path, "--strict"])
    assert code == 0
    out = _flat(capsys)
    assert _warns(platform, out) and "treated as errors" not in out


@pytest.mark.parametrize("platform", PLATFORMS)
def test_validate_json_reports_it_under_notes_and_not_under_warnings(tmp_path, capsys, platform):
    path = _write(tmp_path, _contract(platform, "dbt"))
    code = main(["validate", path, "--strict", "--format", "json"])
    assert code == 0
    report = json.loads(capsys.readouterr().out)
    assert report["valid"] is True and report["errors"] == [] and report["warnings"] == []
    assert [n for n in report["notes"] if "policy.privacy.masking" in n] == [_expected(platform)]
    issue = next(i for i in report["issues"] if "policy.privacy.masking" in i["message"])
    assert issue["severity"] != "warning" and issue["pointer"] == "/exposes/0"
    assert issue["fix"] == _FIXES[(platform, True)]


@pytest.mark.parametrize("platform", PLATFORMS)
def test_the_validate_stage_of_ship_does_not_fail_on_it(tmp_path, capsys, platform):
    """``fluid ship`` bundles, then runs ``fluid validate <bundle> --strict``, by default."""
    from fluid_build.cli._ship_stages import ShipOptions, StageAction, _validate

    action = StageAction(num=2, name="validate")
    _validate(action, ShipOptions(contract="c.fluid.yaml"), None)  # type: ignore[arg-type]
    assert "--strict" in action.argv and action.argv[0] == "validate"

    path = _write(tmp_path, _contract(platform, "sql"))
    bundle = tmp_path / "bundle.tgz"
    code = main(["bundle", path, "--format", "tgz", "--out", str(bundle)])
    assert code == 0
    capsys.readouterr()
    code = main(["validate", str(bundle), "--strict"])
    assert code == 0
    out = _flat(capsys)
    assert "[info]" in out and _warns(platform, out)
    assert "treated as errors" not in out


@pytest.mark.parametrize("platform", ["aws", "gcp"])
def test_a_duckdb_acquisition_writer_is_not_noted_on_aws_and_gcp(tmp_path, capsys, platform):
    path = _write(tmp_path, _contract(platform, "acq"))
    code = main(["validate", path, "--strict"])
    assert code == 0
    output = _flat(capsys)
    assert "policy.privacy.masking" not in output


def test_a_duckdb_acquisition_writer_is_still_noted_on_snowflake(tmp_path, capsys):
    """No acquisition loader writes a Snowflake table: nothing lands masked rows there."""
    path = _write(tmp_path, _contract("snowflake", "acq"))
    code = main(["validate", path])
    assert code == 0
    output = _flat(capsys)
    assert _warns("snowflake", output)


@pytest.mark.parametrize("platform", PLATFORMS)
def test_a_dbt_build_beside_an_acquisition_build_is_noted(tmp_path, capsys, platform):
    path = _write(tmp_path, _contract(platform, "acq", "dbt"))
    code = main(["validate", path])
    assert code == 0
    output = _flat(capsys)
    assert _warns(platform, output)


@pytest.mark.parametrize("platform", PLATFORMS)
@pytest.mark.parametrize("masking", [None, [], {}])
def test_no_masking_no_note(tmp_path, capsys, platform, masking):
    path = _write(tmp_path, _contract(platform, "dbt", masking=masking))
    code = main(["validate", path, "--strict"])
    assert code == 0
    output = _flat(capsys)
    assert "policy.privacy.masking" not in output


@pytest.mark.parametrize("platform", ["aws", "gcp"])
def test_a_build_that_outputs_another_expose_is_not_a_writer(tmp_path, capsys, platform):
    builds = [
        _build(platform, "dbt", outputs=["something_else"], bid="models"),
        _build(platform, "acq", outputs=["members"], bid="ingest"),
    ]
    path = _write(tmp_path, _contract(platform, builds=builds))
    code = main(["validate", path, "--strict"])
    assert code == 0
    output = _flat(capsys)
    assert "policy.privacy.masking" not in output


def test_on_snowflake_a_build_that_outputs_another_expose_is_not_a_writer_either():
    builds = [_build("snowflake", "dbt", outputs=["something_else"], bid="models")]
    assert masking_notes(_contract("snowflake", builds=builds)) == [
        _expected("snowflake", writer=False)
    ]
    builds.append(_build("snowflake", "sql", outputs=["members"], bid="load"))
    assert masking_notes(_contract("snowflake", builds=builds)) == [_expected("snowflake")]


def test_one_note_per_expose_and_each_names_its_own_columns():
    contract = _contract("aws", "dbt")
    second = copy.deepcopy(contract["exposes"][0])
    second["exposeId"] = "guests"
    second["policy"]["privacy"]["masking"] = [
        {"column": "email", "strategy": "hash"},
        {"column": "phone", "strategy": "mask"},
    ]
    contract["exposes"].append(second)
    contract["builds"][0]["outputs"] = ["members", "guests"]
    found = masking_notes(contract)
    assert len(found) == 2
    assert "exposes[members]" in found[0] and "(phone)" in found[0]
    assert "exposes[guests]" in found[1] and "(email, phone)" in found[1]


@pytest.mark.parametrize("platform", ["local", "databricks"])
def test_other_platforms_get_no_note_from_this_check(platform):
    contract = _contract("aws", "dbt")
    contract["exposes"][0]["binding"] = {"platform": platform, "format": "parquet"}
    assert masking_notes(contract) == []
    assert not [w for w in validate_governance(contract)[1] if "policy.privacy.masking" in w]


def test_an_expose_that_names_no_cloud_and_no_gcp_target_is_left_alone():
    contract = _contract("gcp", "dbt")
    contract["exposes"][0]["binding"] = {"format": "parquet", "location": {"path": "x.parquet"}}
    assert masking_notes(contract) == []


# ── no build writes the expose: the same on all three clouds ──────────────


@pytest.mark.parametrize("platform", PLATFORMS)
def test_no_writing_build_is_noted_on_every_cloud(tmp_path, capsys, platform):
    path = _write(tmp_path, _contract(platform))
    assert masking_notes(_contract(platform)) == [_expected(platform, writer=False)]
    code = main(["validate", path, "--strict"])
    assert code == 0
    output = _flat(capsys)
    assert _warns(platform, output, writer=False)


@pytest.mark.parametrize("platform", PLATFORMS)
def test_builds_that_write_only_other_exposes_leave_this_one_unwritten(platform):
    builds = [_build(platform, "dbt", outputs=["something_else"], bid="models")]
    assert masking_notes(_contract(platform, builds=builds)) == [_expected(platform, writer=False)]


@pytest.mark.parametrize("platform", PLATFORMS)
def test_the_fix_text_is_exact_for_each_cloud_and_for_no_writer(platform):
    from fluid_build.iac.masking_gate import masking_findings

    assert masking_findings(_contract(platform, "dbt")) == [
        (_NOTES[(platform, True)], _FIXES[(platform, True)])
    ]
    tail = (
        "; fluid verify checks the landed values."
        if platform == "snowflake"
        else ", or land it with an acquisition build on DuckDB where the platform has one; "
        "fluid verify checks the landed values."
    )
    assert masking_findings(_contract(platform)) == [
        (_NOTES[(platform, False)], "Treat these columns in whatever lands its rows" + tail)
    ]


@pytest.mark.parametrize("platform", PLATFORMS)
def test_no_writing_build_and_no_masking_is_not_noted(platform):
    assert masking_notes(_contract(platform, masking=None)) == []


# ── plan ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("writer", ["dbt", "sql"])
@pytest.mark.parametrize("platform", PLATFORMS)
def test_plan_prints_the_note_and_still_writes_the_plan(tmp_path, capsys, platform, writer):
    path = _write(tmp_path, _contract(platform, writer))
    out = tmp_path / "plan.json"
    code = main(["plan", path, "--out", str(out)])
    assert code == 0
    output = _flat(capsys)
    assert f"Note: {_expected(platform)}" in output
    assert json.loads(out.read_text(encoding="utf-8"))["actions"]


@pytest.mark.parametrize("platform", PLATFORMS)
def test_the_note_does_not_change_the_plan_bytes(tmp_path, capsys, monkeypatch, platform):
    from fluid_build.cli import plan as plan_cmd

    path = _write(tmp_path, _contract(platform, "dbt"))
    with_warning = tmp_path / "with.json"
    code = main(["plan", path, "--out", str(with_warning)])
    assert code == 0
    output = _flat(capsys)
    assert _warns(platform, output)

    monkeypatch.setattr(plan_cmd, "_warn_unapplied_masking", lambda contract: None)
    without_warning = tmp_path / "without.json"
    code = main(["plan", path, "--out", str(without_warning)])
    assert code == 0
    output = _flat(capsys)
    assert not _warns(platform, output)

    # ``generated_at`` is the plan's clock; the digests do not cover it.
    plans = [json.loads(p.read_text(encoding="utf-8")) for p in (with_warning, without_warning)]
    for plan in plans:
        plan.pop("generated_at")
    assert plans[0] == plans[1]
    assert plans[0]["planDigest"].startswith("sha256:")
    assert "masking" not in json.dumps(plans[0].get("warnings", []))


@pytest.mark.parametrize("platform", ["aws", "gcp"])
def test_plan_is_quiet_for_an_acquisition_writer(tmp_path, capsys, platform):
    path = _write(tmp_path, _contract(platform, "acq"))
    code = main(["plan", path, "--out", str(tmp_path / "plan.json")])
    assert code == 0
    output = _flat(capsys)
    assert "policy.privacy.masking" not in output


# ── generate iac: the module is not changed by the warning ────────────────


def _module(tmp_path: Path, contract: Dict[str, Any], name: str) -> Dict[str, Any]:
    out = tmp_path / name
    assert (
        main(["generate", "iac", _write(tmp_path, contract, f"{name}.yaml"), "--out", str(out)])
        == 0
    )
    return json.loads((out / "main.tf.json").read_text(encoding="utf-8"))


def _addresses(module: Dict[str, Any]) -> Dict[str, List[str]]:
    return {kind: sorted(named) for kind, named in module.get("resource", {}).items()}


@pytest.mark.parametrize("platform", PLATFORMS)
def test_generate_iac_exits_zero_and_emits_the_same_resources_with_or_without_masking(
    tmp_path, platform
):
    masked = _module(tmp_path, _contract(platform, "dbt"), "masked")
    plain = _module(tmp_path, _contract(platform, "dbt", masking=None), "plain")
    assert _addresses(masked) == _addresses(plain) and _addresses(masked)


@pytest.mark.parametrize("platform", PLATFORMS)
def test_the_note_pathway_does_not_touch_the_emitted_module(tmp_path, monkeypatch, platform):
    from fluid_build.iac import masking_gate

    first = _module(tmp_path, _contract(platform, "dbt"), "first")
    monkeypatch.setattr(masking_gate, "masking_notes", lambda contract: [])
    second = _module(tmp_path, _contract(platform, "dbt"), "second")
    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)


def test_a_gcp_module_is_byte_identical_with_and_without_the_masking_block(tmp_path):
    masked = _module(tmp_path, _contract("gcp", "dbt"), "masked")
    plain = _module(tmp_path, _contract("gcp", "dbt", masking=None), "plain")
    assert json.dumps(masked, sort_keys=True) == json.dumps(plain, sort_keys=True)


# ── the in-process engine API a host application calls ────────────────────


@pytest.mark.parametrize("platform", PLATFORMS)
def test_engine_validate_reports_valid_with_the_note(tmp_path, platform):
    path = _write(tmp_path, _contract(platform, "dbt"))
    result = asyncio.run(engine.validate(path, strict=False, output_format="json"))
    assert result.exit_code == 0 and result.success
    report = result.artifacts["report"]
    assert report["valid"] is True and report["errors"] == []
    assert report["warnings"] == [] and _expected(platform) in report["notes"]


# ── Databricks keeps refusing, and gets no warning ────────────────────────


@pytest.mark.parametrize("writer", [None, "dbt"])
def test_databricks_is_refused_not_noted(monkeypatch, writer):
    from tests.iac.test_iac_databricks_masking_at_landing import _build as dbx_build
    from tests.iac.test_iac_databricks_masking_at_landing import _contract as dbx_contract

    monkeypatch.setenv(dbx.WAREHOUSE_ENV, "wh-0123456789abcdef")
    builds = [dbx_build("models", engine="dbt", pattern="embedded-logic")] if writer else []
    contract = dbx_contract(*builds)

    with pytest.raises(UnsupportedBindingError) as refused:
        IAC_PLUGINS["databricks"].emit(copy.deepcopy(contract))
    assert refused.value.kind == "databricks-governance-unmapped"
    assert masking_notes(contract) == []
    assert not [w for w in validate_governance(contract)[1] if "policy.privacy.masking" in w]
