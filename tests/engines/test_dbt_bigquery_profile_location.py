# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""dbt runs in the location of the BigQuery datasets that ``fluid apply`` creates.

The profiles.yml of a generated project said ``US`` whatever the contract says, and the profile
that a run writes itself did not read the binding. BigQuery finds a dataset in its own location
only, and dbt creates a missing one in that of the profile."""

from __future__ import annotations

import itertools
import json
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import pytest
import yaml
from jinja2 import Environment, StrictUndefined

from fluid_build._gcp_project import DBT_LOCATION_ENV, DBT_PROJECT_ENV, PROJECT_ENV
from fluid_build.build_runners.dbt import runner
from fluid_build.build_runners.dbt.profiles import DbtProfileError, _build_generated_dbt_profile
from fluid_build.engines.dbt.profiles import generate_profiles
from fluid_build.iac.providers.gcp import GcpIacPlugin

pytestmark = pytest.mark.unit

ZURICH = "europe-west6"


@pytest.fixture(autouse=True)
def _no_place(monkeypatch: pytest.MonkeyPatch) -> None:
    runner._RUN_PLACE.set({})
    for name in (DBT_LOCATION_ENV, DBT_PROJECT_ENV, *PROJECT_ENV, "GCP_PROJECT", "GCP_REGION"):
        monkeypatch.delenv(name, raising=False)


def _expose(
    expose_id: str, region: Optional[str] = None, dataset: str = "lending", **binding: Any
) -> Dict[str, Any]:
    location = {"project": "library-prod", "dataset": dataset, "table": expose_id}
    if region:
        location["region"] = region
    return {
        "exposeId": expose_id,
        "kind": "table",
        "binding": {
            "platform": "gcp",
            "format": "bigquery_table",
            "location": location,
            **binding,
        },
        "contract": {"schema": [{"name": "loan_id", "type": "string"}]},
    }


def _contract(
    *exposes: Dict[str, Any], location: Optional[str] = None, **build: Any
) -> Dict[str, Any]:
    runtime: Dict[str, Any] = {"platform": "gcp"}
    if location:
        runtime["resources"] = {"location": location}
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.loans",
        "name": "Library loans",
        "metadata": {"owner": {"team": "library"}},
        "exposes": list(exposes),
        "builds": [
            {
                "id": "loans_model",
                "engine": "dbt-bigquery",
                "pattern": "hybrid-reference",
                "properties": {"model": "loans"},
                "execution": {"runtime": runtime},
                **build,
            }
        ],
    }


def _env_var(name: str, default: Optional[str] = None) -> str:
    """dbt's own: a variable that is set but empty is set."""
    if name in os.environ:
        return os.environ[name]
    if default is None:
        raise KeyError(name)
    return default


def _in_the_file(contract: Dict[str, Any]) -> str:
    """The location in the written profile, rendered as dbt renders it."""
    [profile] = yaml.safe_load(generate_profiles(contract, contract["builds"][0]) or "").values()
    [text] = {output["location"] for output in profile["outputs"].values()}
    return Environment(undefined=StrictUndefined).from_string(text).render(env_var=_env_var)


def _of_the_run(contract: Dict[str, Any]) -> str:
    """The location in the profile that ``fluid apply`` writes for a run without one."""
    build = contract["builds"][0]
    profile = _build_generated_dbt_profile(build, {"profile": "library"}, contract=contract)
    assert profile is not None
    [written] = profile.values()
    return str(written["outputs"][written["target"]]["location"])


def _of_the_module(contract: Dict[str, Any]) -> Set[str]:
    datasets = GcpIacPlugin().emit(contract)["google_bigquery_dataset"]
    return {dataset["location"] for dataset in datasets.values()}


def _apply(
    applied: Dict[str, Any], written: Dict[str, Any], folder: Path
) -> Tuple[int, List[Optional[str]]]:
    """``fluid apply`` of ``applied`` with the project that was generated for ``written``: the
    exit code, and what each dbt it starts reads as the location."""
    folder.mkdir(parents=True, exist_ok=True)
    text = generate_profiles(written, written["builds"][0]) or ""
    [name] = yaml.safe_load(text)
    (folder / "profiles.yml").write_text(text, "utf-8")
    (folder / "dbt_project.yml").write_text(f"name: {name}\nprofile: {name}\n", "utf-8")
    seen: List[Optional[str]] = []

    def run(command: List[str], **kwargs: Any) -> "subprocess.CompletedProcess[str]":
        seen.append(kwargs["env"].get(DBT_LOCATION_ENV))
        return subprocess.CompletedProcess(command, 0, "", "")

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(runner, "_configured_dbt_command_prefix", lambda: ["dbt"])
        patched.setattr(runner.subprocess, "run", run)
        build = applied["builds"][0]
        code = runner.execute_dbt_build(build, folder, folder, contract=applied, delay=0)
    return code, seen


@pytest.mark.parametrize(
    ("of_build", "region", "second", "from_env"),
    list(
        itertools.product(
            [None, "asia-northeast1"],
            [None, ZURICH, "EU"],
            [None, "no region", "the same"],
            [None, "", "europe-west1"],
        )
    ),
)
def test_the_file_the_run_and_the_module_agree(
    of_build: Optional[str],
    region: Optional[str],
    second: Optional[str],
    from_env: Optional[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The second table is in the dataset of the first one, whose expose decides for both."""
    if from_env is not None:
        monkeypatch.setenv("GCP_REGION", from_env)
    exposes = [_expose("loans", region)]
    if second:
        exposes.append(_expose("members", region if second == "the same" else None))
    contract = _contract(*exposes, location=of_build)
    [module] = _of_the_module(contract)
    # What the module cannot know: the build's own word, and GCP_REGION where no binding has one.
    expected = of_build or region or from_env or module
    assert _in_the_file(contract) == _of_the_run(contract) == expected
    if not of_build and (region or not from_env):
        assert expected == module


@pytest.mark.parametrize("first", [None, "EU"], ids=["no-region", "another-region"])
def test_a_later_table_that_names_another_region_stops_the_run(
    first: Optional[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The module creates the dataset for its first expose and does not read what a later one
    says, and that first expose may belong to another build."""
    exposes = [_expose("members", first), _expose("loans", ZURICH)]
    contract = _contract(*exposes, outputs=["loans"])
    [module] = _of_the_module(contract)
    assert module == (first or "US")
    for from_env in ("", ZURICH):  # GCP_REGION does not move the dataset
        monkeypatch.setenv("GCP_REGION", from_env)
        with pytest.raises(DbtProfileError, match=f"'lending' in {ZURICH}") as stopped:
            _of_the_run(contract)
        assert f"creates it in {module}: expose 'members'" in stopped.value.what
        assert "cannot move a dataset" in stopped.value.fix
        with pytest.raises(KeyError, match=DBT_LOCATION_ENV):
            _in_the_file(contract)
        assert _apply(contract, contract, tmp_path) == (1, [])
    of_build = _contract(*exposes, location=ZURICH)
    assert _in_the_file(of_build) == _of_the_run(of_build) == ZURICH


@pytest.mark.parametrize(
    ("regions", "expected", "warns"),
    [
        ([None], "US", True),
        ([ZURICH], ZURICH, False),
        ([None, ZURICH], ZURICH, False),
        ([ZURICH, "EU"], None, False),
    ],
    ids=["unknown", "named", "named-later", "two-regions"],
)
def test_a_shared_dataset_is_where_a_binding_says(
    regions: List[Optional[str]],
    expected: Optional[str],
    warns: bool,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The module looks it up and never creates it, so no region is not ``US``: not known."""
    contract = _contract(*(_expose(f"loans_{n}", region) for n, region in enumerate(regions)))
    contract["packaging"] = {"mode": "shared", "pool": "library-pool"}
    assert "google_bigquery_dataset" not in GcpIacPlugin().emit(contract)
    if expected is None:
        with pytest.raises(DbtProfileError, match="several regions"):
            _of_the_run(contract)
        return
    assert _in_the_file(contract) == _of_the_run(contract) == expected
    assert ("is shared and not created here" in caplog.text) is warns
    if warns:
        monkeypatch.setenv("GCP_REGION", ZURICH)
        assert _in_the_file(contract) == _of_the_run(contract) == ZURICH


def test_a_shared_dataset_of_unknown_region_does_not_stop_the_run(
    caplog: pytest.LogCaptureFixture,
) -> None:
    contract = _contract(_expose("loans", ZURICH), _expose("members", dataset="archive"))
    contract["exposes"][1]["binding"]["packaging"] = {"mode": "shared", "pool": "library-pool"}
    assert _of_the_module(contract) == {ZURICH}
    assert _in_the_file(contract) == _of_the_run(contract) == ZURICH
    assert "archive" in caplog.text


def test_only_the_tables_of_the_build_count() -> None:
    files = {"project": "library-prod", "bucket": "library-scans", "region": "us-east1"}
    contract = _contract(
        _expose("loans", ZURICH),
        _expose("members", "EU", dataset="archive"),
        _expose("scans", format="gcs_file", location=files),
        outputs=["loans", "scans"],
    )
    assert _in_the_file(contract) == _of_the_run(contract) == ZURICH


def test_a_build_without_a_table_in_bigquery_takes_the_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    files = {"project": "library-prod", "bucket": "library-scans", "region": "us-east1"}
    scans = _expose("scans", format="gcs_file", location=files)
    contract = _contract(_expose("loans", ZURICH), scans, outputs=["scans"])
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "library-prod")
    assert _in_the_file(contract) == _of_the_run(contract) == "US"


def test_one_location_in_two_spellings_is_one() -> None:
    exposes = [_expose("loans", "EU"), _expose("scans", "eu"), _expose("members", "eu", "archive")]
    contract = _contract(*exposes)
    assert _of_the_run(contract).lower() == _in_the_file(contract).lower() == "eu"


@pytest.mark.parametrize("other", ["EU", None], ids=["another-region", "no-region"])
def test_datasets_in_several_locations_stop_the_run(
    other: Optional[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    contract = _contract(_expose("loans", ZURICH), _expose("members", other, dataset="archive"))
    with pytest.raises(DbtProfileError, match="several locations") as stopped:
        _of_the_run(contract)
    assert str(other or "US") in str(stopped.value.what) and ZURICH in str(stopped.value.what)
    with pytest.raises(KeyError, match=DBT_LOCATION_ENV):
        _in_the_file(contract)
    assert _apply(contract, contract, tmp_path) == (1, [])
    monkeypatch.setenv(DBT_LOCATION_ENV, "EU")
    assert _apply(contract, contract, tmp_path) == (0, ["EU"])


def test_apply_runs_dbt_in_the_location_of_its_overlay(tmp_path: Path) -> None:
    """The file is written once; ``--env prod`` changes the contract, not the file."""
    dev, prod = _contract(_expose("loans")), _contract(_expose("loans", ZURICH))
    assert _in_the_file(dev) == "US"
    assert _apply(prod, dev, tmp_path) == (0, [ZURICH])
    assert _apply(dev, dev, tmp_path) == (0, ["US"])


@pytest.mark.parametrize("written", ["{{ env.PLACE }}", "${PLACE}", "{{ env_var('PLACE') }}"])
def test_a_variable_of_the_build_is_filled_in(
    written: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dev, prod = _contract(_expose("loans")), _contract(_expose("loans"), location=written)
    monkeypatch.setenv("PLACE", ZURICH)
    assert _in_the_file(prod) == ZURICH
    assert _apply(prod, dev, tmp_path) == (0, [ZURICH])
    monkeypatch.delenv("PLACE")
    assert _apply(prod, dev, tmp_path) == (1, [])


def test_a_region_in_the_environment_beside_a_binding_without_one_is_named(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The module creates that dataset in US, so BigQuery will not find it in the other place."""
    monkeypatch.setenv("GCP_REGION", ZURICH)
    with caplog.at_level(logging.WARNING):
        assert _of_the_run(_contract(_expose("loans"))) == ZURICH
    assert "binding.location.region" in caplog.text
    caplog.clear()
    for quiet in (_contract(_expose("loans", ZURICH)), _contract(_expose("loans"), location="EU")):
        _of_the_run(quiet)
    monkeypatch.setenv("GCP_REGION", "us")
    _of_the_run(_contract(_expose("loans")))
    assert not caplog.text


def test_a_container_gets_the_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (DBT_LOCATION_ENV, "GCP_REGION"):
        monkeypatch.setenv(name, ZURICH)
    assert {DBT_LOCATION_ENV, "GCP_REGION"} <= set(runner._container_env("bigquery"))


@pytest.mark.integration
@pytest.mark.slow
def test_the_real_dbt_reads_the_location(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """dbt-duckdb takes the place of dbt-bigquery; dbt renders every field of a profile alike."""
    dbt = shutil.which("dbt") or str(Path(sys.executable).parent / "dbt")
    if not Path(dbt).is_file():
        pytest.skip("dbt CLI not available")
    contract = _contract(_expose("loans"))
    [profile] = yaml.safe_load(generate_profiles(contract, contract["builds"][0]) or "").values()
    schema = profile["outputs"]["dev"]["location"]
    output = {"type": "duckdb", "path": ":memory:", "schema": schema}
    text = yaml.safe_dump({"library": {"target": "dev", "outputs": {"dev": output}}})
    (tmp_path / "profiles.yml").write_text(text, "utf-8")
    (tmp_path / "dbt_project.yml").write_text("name: library\nprofile: library\n", "utf-8")
    (tmp_path / "models").mkdir()
    (tmp_path / "models/loans.sql").write_text("select 1 as loan_id", "utf-8")
    monkeypatch.setenv("GCP_REGION", "")
    for expected, place in (("US", ""), ("zurich", "zurich")):
        monkeypatch.setenv(DBT_LOCATION_ENV, place)
        command = [dbt, "parse", "--project-dir", ".", "--profiles-dir", "."]
        done = subprocess.run(command, capture_output=True, text=True, cwd=tmp_path, timeout=300)
        if "Could not find adapter type duckdb" in done.stdout + done.stderr:
            pytest.skip("dbt-duckdb not installed")
        assert done.returncode == 0, done.stdout + done.stderr
        manifest = json.loads((tmp_path / "target/manifest.json").read_text("utf-8"))
        assert manifest["nodes"]["model.library.loans"]["schema"] == expected
