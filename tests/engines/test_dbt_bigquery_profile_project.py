# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The profiles.yml of a generated dbt project names the BigQuery project that its tables are in.

It read ``GCP_PROJECT`` only. ``fluid apply`` uses a profiles.yml that lies in the project before
it writes one of its own, so the two have to choose the same project
(``build_runners/dbt/profiles.py``, ``_bigquery_project``)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest
import yaml
from jinja2 import Environment, StrictUndefined

from fluid_build._gcp_project import DBT_PROJECT_ENV, PROJECT_ENV, TOFU_PROJECT_ENV
from fluid_build.build_runners.dbt import runner
from fluid_build.build_runners.dbt.profiles import _build_generated_dbt_profile
from fluid_build.engines.dbt.profiles import generate_profiles

pytestmark = pytest.mark.unit

ORDER = (*PROJECT_ENV, "GCP_PROJECT")


@pytest.fixture(autouse=True)
def _no_project(monkeypatch: pytest.MonkeyPatch) -> None:
    runner._RUN_PROJECT.set(None)
    for name in (DBT_PROJECT_ENV, *ORDER):
        monkeypatch.delenv(name, raising=False)


def _expose(expose_id: str, project: Optional[str] = None, **binding: Any) -> Dict[str, Any]:
    location = {"dataset": "lending", "table": expose_id}
    if project:
        location["project"] = project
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


def _contract(*exposes: Dict[str, Any], **build: Any) -> Dict[str, Any]:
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
                "execution": {"runtime": {"platform": "gcp"}},
                **build,
            }
        ],
    }


def _outputs(contract: Dict[str, Any]) -> Dict[str, Any]:
    text = generate_profiles(contract, contract["builds"][0])
    [profile] = yaml.safe_load(text or "").values()
    return profile["outputs"]


def _env_var(name: str, default: Optional[str] = None) -> str:
    """dbt's own: a variable that is set but empty is set."""
    if name in os.environ:
        return os.environ[name]
    if default is None:
        raise KeyError(name)
    return default


def _project(contract: Dict[str, Any]) -> str:
    """The project of the written profile, rendered as dbt renders it."""
    written = {output["project"] for output in _outputs(contract).values()}
    [text] = written
    return Environment(undefined=StrictUndefined).from_string(text).render(env_var=_env_var)


def _project_of_the_run(contract: Dict[str, Any]) -> str:
    """The project of the profile that ``fluid apply`` writes for a run without one."""
    build = contract["builds"][0]
    profile = _build_generated_dbt_profile(build, {"profile": "library"}, contract=contract)
    assert profile is not None
    [written] = profile.values()
    return str(written["outputs"][written["target"]]["project"])


@pytest.mark.parametrize(
    ("first", "then"), list(zip(ORDER, (*ORDER[1:], "GCP_PROJECT"), strict=True))
)
def test_the_variables_are_read_in_the_order_of_the_run(
    first: str, then: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(then, "library-later")
    monkeypatch.setenv(first, "library-first")
    contract = _contract(_expose("loans"))
    assert _project(contract) == _project_of_the_run(contract) == "library-first"


def test_a_variable_that_is_set_but_empty_is_not_set(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ORDER[:-1]:
        monkeypatch.setenv(name, "")
    monkeypatch.setenv("GCP_PROJECT", "library-dev")
    contract = _contract(_expose("loans"))
    assert _project(contract) == _project_of_the_run(contract) == "library-dev"


def test_without_a_project_dbt_names_the_variable_to_set() -> None:
    with pytest.raises(KeyError, match="GOOGLE_CLOUD_PROJECT"):
        _project(_contract(_expose("loans")))


def test_the_project_of_the_tables_wins_over_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ORDER:
        monkeypatch.setenv(name, "library-other")
    contract = _contract(_expose("loans", "library-prod"), _expose("members", "library-prod"))
    assert _project(contract) == _project_of_the_run(contract) == "library-prod"


def test_the_project_of_the_build_wins_over_that_of_its_tables() -> None:
    contract = _contract(_expose("loans", "library-prod"))
    contract["builds"][0]["execution"]["runtime"]["resources"] = {"project": "library-build"}
    assert _project(contract) == _project_of_the_run(contract) == "library-build"


@pytest.mark.parametrize("where", ["binding", "build"])
def test_a_placeholder_of_the_contract_stays_a_variable(
    where: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    placeholder = "{{ env.LIBRARY_PROJECT }}"
    other = "{{env.LIBRARY_PROJECT}}"  # the same variable, written another way
    named = (placeholder, other) if where == "binding" else ("library-x", "library-x")
    contract = _contract(_expose("loans", named[0]), _expose("members", named[1]))
    if where == "build":
        contract["builds"][0]["execution"]["runtime"]["resources"] = {"project": placeholder}
    for project in ("library-dev", "library-prod"):
        monkeypatch.setenv("LIBRARY_PROJECT", project)
        assert _project(contract) == _project_of_the_run(contract) == project


def test_only_the_tables_of_the_build_count() -> None:
    files = {"project": "library-files", "bucket": "library-scans", "path": "loans/"}
    contract = _contract(
        _expose("loans", "library-prod"),
        _expose("members", "library-archive"),
        _expose("scans", format="gcs_file", location=files),
        outputs=["loans", "scans"],
    )
    assert _project(contract) == _project_of_the_run(contract) == "library-prod"


def test_tables_in_several_projects_leave_it_to_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GCP_PROJECT", "library-env")
    contract = _contract(_expose("loans", "library-prod"), _expose("members", "library-archive"))
    assert _project(contract) == _project_of_the_run(contract) == "library-env"


@pytest.mark.parametrize("name", [None, *ORDER])
def test_a_table_without_a_project_is_where_opentofu_creates_it(
    name: Optional[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """OpenTofu reads four of the variables; the others do not say where that table is."""
    if name:
        monkeypatch.setenv(name, "library-env")
    contract = _contract(_expose("loans", "library-prod"), _expose("members"))
    expected = "library-env" if name in TOFU_PROJECT_ENV else "library-prod"
    assert _project(contract) == _project_of_the_run(contract) == expected


def test_text_beside_a_placeholder_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STAGE", "prod")
    contract = _contract(_expose("loans", "library-{{ env.STAGE }}-1"))
    assert _project(contract) == _project_of_the_run(contract) == "library-prod-1"


# ── fluid apply hands dbt the project of its run ───────────────────────────


def _apply(
    applied: Dict[str, Any], written: Dict[str, Any], folder: Path, **options: Any
) -> Tuple[int, List[Optional[str]]]:
    """``fluid apply`` of ``applied`` with the project that was generated for ``written``: the
    exit code, and what each dbt it starts reads as the project."""
    (folder / "models").mkdir(parents=True, exist_ok=True)
    text = generate_profiles(written, written["builds"][0])
    [(name, profile)] = yaml.safe_load(text or "").items()
    profile["outputs"].update(options.pop("outputs", {}))
    profile["target"] = options.pop("target", profile["target"])
    (folder / "profiles.yml").write_text(yaml.safe_dump({name: profile}), "utf-8")
    (folder / "dbt_project.yml").write_text(f"name: {name}\nprofile: {name}\n", "utf-8")
    seen: List[Optional[str]] = []

    def run(_command: List[str], **kwargs: Any) -> "subprocess.CompletedProcess[str]":
        seen.append(kwargs["env"].get(DBT_PROJECT_ENV))
        return subprocess.CompletedProcess(_command, 0, "", "")

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(runner, "_configured_dbt_command_prefix", lambda: ["dbt"])
        patched.setattr(runner.subprocess, "run", run)
        build = applied["builds"][0]
        options = {"contract": applied, "delay": 0, **options}
        code = runner.execute_dbt_build(build, folder, folder, **options)
    return code, seen


def test_apply_builds_in_the_project_of_the_contract_it_applies(tmp_path: Path) -> None:
    """The file is written once; ``--env prod`` changes the contract, not the file."""
    dev, prod = (_contract(_expose("loans", f"library-{env}")) for env in ("dev", "prod"))
    assert _apply(prod, dev, tmp_path) == (0, ["library-prod"])
    assert DBT_PROJECT_ENV not in os.environ  # for dbt alone
    assert _apply(dev, dev, tmp_path) == (0, ["library-dev"])
    target = "{{ env_var('LIBRARY_TARGET', 'prod') }}"
    assert _apply(prod, dev, tmp_path, target=target) == (0, ["library-prod"])


def test_apply_stops_where_nothing_tells_the_project(
    tmp_path: Path, capsys: pytest.CaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The file would name the one project it was written with."""
    dev = _contract(_expose("loans", "library-dev"), _expose("members", "library-dev"))
    prod = _contract(_expose("loans", "library-prod"), _expose("members", "library-shared"))
    assert _apply(prod, dev, tmp_path) == (1, [])
    said = " ".join("".join(capsys.readouterr()).split())
    assert "library-prod, library-shared" in said and "resources.project" in said
    monkeypatch.setenv(DBT_PROJECT_ENV, "library-mine")
    assert _apply(prod, dev, tmp_path) == (0, ["library-mine"])


@pytest.mark.parametrize(
    "written",
    ["{{ env.LIBRARY }}-1", "${LIBRARY}-1", "{{ env_var('LIBRARY') }}-1"]
    + ["{{ env_var('NOT_SET', 'library-prod') }}-1"],
)
def test_a_variable_of_the_overlay_is_filled_in(
    written: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In each way a contract can write one. The file has the project from before the overlay."""
    dev, prod = (_contract(_expose("loans", "library-dev")) for _ in range(2))
    prod["builds"][0]["execution"]["runtime"]["resources"] = {"project": written}
    monkeypatch.setenv("LIBRARY", "library-prod")
    assert _apply(prod, dev, tmp_path) == (0, ["library-prod-1"])


@pytest.mark.parametrize("written", ["${LIBRARY}", "{{ env_var('LIBRARY') }}"])
def test_apply_stops_at_a_variable_that_is_not_set(
    written: str, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    dev, prod = (_contract(_expose("loans", "library-dev")) for _ in range(2))
    prod["builds"][0]["execution"]["runtime"]["resources"] = {"project": written}
    assert _apply(prod, dev, tmp_path) == (1, [])
    assert "that is not set" in " ".join("".join(capsys.readouterr()).split())


def test_a_relative_profiles_folder_starts_at_the_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dev, prod = (_contract(_expose("loans", f"library-{env}")) for env in ("dev", "prod"))
    folder = tmp_path / "product"
    (tmp_path / "elsewhere").mkdir()
    monkeypatch.chdir(tmp_path / "elsewhere")
    monkeypatch.setenv("DBT_PROFILES_DIR", ".")
    assert _apply(prod, dev, folder) == (0, ["library-prod"])


def test_a_container_and_the_next_build_get_their_own_project(tmp_path: Path) -> None:
    """The container inherits each variable by name from the process that starts it."""
    prod = _contract(_expose("loans", "library-prod"))
    _apply(prod, prod, tmp_path)
    assert runner._container_env("bigquery")[DBT_PROJECT_ENV] == "library-prod"
    assert runner._host_env()[DBT_PROJECT_ENV] == "library-prod"
    prod["builds"][0]["properties"]["target"] = "own"
    own = {"type": "bigquery", "method": "oauth", "project": "library-own", "dataset": "lending"}
    assert _apply(prod, prod, tmp_path, outputs={"own": own}) == (0, [None])


def test_a_profile_that_does_not_ask_is_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The author's own target, in a contract whose project cannot be told."""
    dev = _contract(_expose("loans", "library-dev"))
    prod = _contract(_expose("loans", "library-prod"), _expose("members", "library-shared"))
    prod["builds"][0]["properties"]["target"] = "own"
    prod["builds"][0]["execution"]["runtime"]["resources"] = {"dataset": "{{ env.NOT_SET }}"}
    own = {"type": "bigquery", "method": "oauth", "project": "library-own", "dataset": "lending"}
    assert _apply(prod, dev, tmp_path, outputs={"own": own}) == (0, [None])
    monkeypatch.setenv(DBT_PROJECT_ENV, "library-mine")
    assert _apply(prod, dev, tmp_path, outputs={"own": own}) == (0, ["library-mine"])


def test_dbt_in_a_container_gets_every_variable_the_profile_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ORDER:
        monkeypatch.setenv(name, "library-prod")
    assert set(ORDER) <= set(runner._container_env("bigquery"))


@pytest.mark.integration
@pytest.mark.slow
def test_the_real_dbt_reads_the_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``dbt parse`` renders the target it uses; dbt-duckdb takes the place of dbt-bigquery."""
    dbt = shutil.which("dbt") or str(Path(sys.executable).parent / "dbt")
    if not Path(dbt).is_file():
        pytest.skip("dbt CLI not available")
    project = _outputs(_contract(_expose("loans")))["dev"]["project"]
    output = {"type": "duckdb", "path": ":memory:", "schema": project.replace("-", "_")}
    (tmp_path / "profiles.yml").write_text(
        yaml.safe_dump({"library": {"target": "dev", "outputs": {"dev": output}}}), "utf-8"
    )
    (tmp_path / "dbt_project.yml").write_text("name: library\nprofile: library\n", "utf-8")
    (tmp_path / "models").mkdir()
    (tmp_path / "models/loans.sql").write_text("select 1 as loan_id", "utf-8")
    monkeypatch.setenv("GOOGLE_PROJECT", "")
    monkeypatch.setenv("CLOUDSDK_CORE_PROJECT", "library_dev")

    def parse() -> "subprocess.CompletedProcess[str]":
        command: List[str] = [dbt, "parse", "--project-dir", ".", "--profiles-dir", "."]
        return subprocess.run(command, capture_output=True, text=True, cwd=tmp_path, timeout=300)

    done = parse()
    if "Could not find adapter type duckdb" in done.stdout + done.stderr:
        pytest.skip("dbt-duckdb not installed")
    assert done.returncode == 0, done.stdout + done.stderr
    manifest = json.loads((tmp_path / "target/manifest.json").read_text("utf-8"))
    assert manifest["nodes"]["model.library.loans"]["schema"] == "library_dev"
    monkeypatch.delenv("CLOUDSDK_CORE_PROJECT")
    done = parse()
    assert done.returncode != 0 and "GOOGLE_CLOUD_PROJECT" in done.stdout + done.stderr
