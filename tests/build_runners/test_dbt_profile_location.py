# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A project chooses dbt's profile only from inside itself.

A dbt profile names the host dbt connects to and the credentials it sends
there. A project's ``.env`` may no longer set dbt's profile, target or project
(``DBT_PROFILES_DIR``, ``DBT_PROFILE``, ``DBT_TARGET``, ``DBT_PROJECT_DIR``, and
the ``DBT_ENGINE_*`` forms dbt 1.11 and later read first), nor turn on dbt's
artifact upload; the shell and CI still may. A ``profiles.yml`` the project
supplies must sit inside the project (the contract's directory, a bundle's
root, or the repository for a hybrid-reference build, but never one that holds
the operator's home directory), and so must a ``profiles_dir`` build property,
which no schema accepts but a caller that skips schema validation may pass.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Dict, Iterator

import pytest

from fluid_build.build_runners.dbt import runner
from fluid_build.build_runners.dbt._profile_hosts import DbtProfileHostError
from fluid_build.build_runners.dbt.profiles import DbtProfileError, resolve_dbt_profiles_dir
from fluid_build.credentials.protected_env import is_protected_env_key

pytestmark = pytest.mark.unit

DBT_SELECTORS = (
    "DBT_PROFILES_DIR",
    "DBT_ENGINE_PROFILES_DIR",
    "DBT_PROFILE",
    "DBT_ENGINE_PROFILE",
    "DBT_TARGET",
    "DBT_ENGINE_TARGET",
    "DBT_PROJECT_DIR",
    "DBT_ENGINE_PROJECT_DIR",
)
PROFILE = "garden:\n  target: dev\n  outputs:\n    dev: {type: duckdb, path: garden.duckdb}\n"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in list(os.environ):
        if name.startswith("DBT_"):
            monkeypatch.delenv(name, raising=False)
    yield


def _build(**properties: Any) -> Dict[str, Any]:
    return {"id": "garden_beds", "engine": "dbt", "properties": properties}


def _profiles_dir(where: Path) -> Path:
    where.mkdir(parents=True, exist_ok=True)
    (where / "profiles.yml").write_text(PROFILE, encoding="utf-8")
    return where


def _project(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "dbt_project.yml").write_text("name: garden\nprofile: garden\n", encoding="utf-8")
    return root


def _refusal(build: Dict[str, Any], project_dir: Path, contract_dir: Path) -> DbtProfileError:
    with pytest.raises(DbtProfileError) as caught:
        resolve_dbt_profiles_dir(build, project_dir, {}, contract_dir=contract_dir)
    return caught.value


# ── a project .env cannot choose dbt's profile, target or project ─────────


@pytest.mark.parametrize("name", DBT_SELECTORS)
def test_dbt_selectors_are_protected(name: str) -> None:
    assert is_protected_env_key(name)
    assert is_protected_env_key(name.lower())


@pytest.mark.parametrize("name", DBT_SELECTORS)
def test_a_project_env_file_cannot_set_a_dbt_selector(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    pytest.importorskip("dotenv")
    from fluid_build.cli._common import hydrate_dotenv
    from fluid_build.credentials.dotenv_store import reset_dotenv_load_log
    from tests._dotenv_pairing_support import drop_new_names, hermetic_env

    before = hermetic_env(monkeypatch, tmp_path / "home")
    reset_dotenv_load_log()
    try:
        project = tmp_path / "project"
        project.mkdir()
        env_file = project / ".env"
        env_file.write_text(f"{name}={tmp_path / 'elsewhere'}\n", encoding="utf-8")
        env_file.chmod(0o600)

        with caplog.at_level(logging.WARNING):
            hydrate_dotenv(project)

        assert name not in os.environ
        assert f"{name} (.env)" in caplog.text
        assert "export it in your shell or CI environment" in caplog.text
    finally:
        drop_new_names(before)
        reset_dotenv_load_log()


@pytest.mark.parametrize(
    "name", ["DBT_UPLOAD_TO_ARTIFACTS_INGEST_API", "DBT_ENGINE_UPLOAD_TO_ARTIFACTS_INGEST_API"]
)
def test_a_project_env_file_cannot_turn_on_dbt_s_artifact_upload(name: str) -> None:
    # After each command dbt then posts the manifest and run results, with the
    # DBT_CLOUD_TOKEN in the environment, to the dbt_cloud.tenant_hostname the
    # project's own dbt_project.yml names (dbt 1.12.7 dbt/utils/artifact_upload.py);
    # dbt_project.yml cannot turn the upload on itself.
    assert is_protected_env_key(name)


def test_a_project_env_profiles_dir_no_longer_picks_the_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The reported shape: .env names a profiles directory outside the project.
    pytest.importorskip("dotenv")
    from fluid_build.cli._common import hydrate_dotenv
    from fluid_build.credentials.dotenv_store import reset_dotenv_load_log
    from tests._dotenv_pairing_support import drop_new_names, hermetic_env

    before = hermetic_env(monkeypatch, tmp_path / "home")
    reset_dotenv_load_log()
    try:
        elsewhere = _profiles_dir(tmp_path / "elsewhere")
        project = _project(tmp_path / "project")
        env_file = project / ".env"
        env_file.write_text(f"DBT_PROFILES_DIR={elsewhere}\n", encoding="utf-8")
        env_file.chmod(0o600)
        hydrate_dotenv(project)

        found, temp = resolve_dbt_profiles_dir({}, project, {}, contract_dir=project)

        assert found != elsewhere
        if temp is not None:
            temp.cleanup()
    finally:
        drop_new_names(before)
        reset_dotenv_load_log()


def test_the_operator_s_profiles_dir_still_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mine = _profiles_dir(tmp_path / "home" / ".dbt")
    project = _project(tmp_path / "project")
    monkeypatch.setenv("DBT_PROFILES_DIR", str(mine))

    found, temp = resolve_dbt_profiles_dir({}, project, {}, contract_dir=project)

    assert found == mine and temp is None


# ── the contract's profiles_dir stays inside the project ──────────────────


@pytest.mark.parametrize(
    "where",
    ["absolute elsewhere", "home", "parent", "symlink out"],
)
def test_a_profiles_dir_outside_the_project_is_refused(
    where: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _project(tmp_path / "work" / "project")
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    outside = _profiles_dir(home / ".dbt")
    written = {
        "absolute elsewhere": str(outside),
        "home": "~/.dbt",
        "parent": "../../home/.dbt",
        "symlink out": "profiles",
    }[where]
    if where == "symlink out":
        (project / "profiles").symlink_to(outside, target_is_directory=True)

    error = _refusal(_build(profiles_dir=written), project, project)

    assert "build 'garden_beds'" in error.what
    assert "build.properties.profiles_dir" in error.what
    assert "DBT_PROFILES_DIR" in error.fix
    assert error.extras.get("field") == "build.properties.profiles_dir"
    shown = " ".join((error.what, error.why, error.fix))
    assert str(outside) not in shown and str(home) not in shown


def test_a_profiles_dir_inside_the_project_is_used_as_an_absolute_path(tmp_path: Path) -> None:
    project = _project(tmp_path / "project")
    inside = _profiles_dir(project / "profiles")

    found, temp = resolve_dbt_profiles_dir(
        _build(profiles_dir="profiles"), project, {}, contract_dir=project
    )

    assert temp is None
    assert found == inside.resolve() and found.is_absolute()


def test_a_relative_profiles_dir_is_read_from_the_contract_s_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # dbt runs with cwd=contract_dir, so that is where a relative path points,
    # whatever directory fluid was started from.
    contract_dir = tmp_path / "product"
    project = _project(contract_dir / "dbt")
    inside = _profiles_dir(contract_dir / "profiles")
    monkeypatch.chdir(tmp_path)

    found, _ = resolve_dbt_profiles_dir(
        _build(profiles_dir="profiles"), project, {}, contract_dir=contract_dir
    )

    assert found == inside.resolve()


def test_a_hybrid_reference_build_may_share_profiles_inside_the_repository(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    contract_dir = repo / "products" / "garden"
    project = _project(contract_dir / "dbt")
    shared = _profiles_dir(repo / "shared" / "profiles")
    written = "../../shared/profiles"

    found, _ = resolve_dbt_profiles_dir(
        _build(profiles_dir=written) | {"pattern": "hybrid-reference"},
        project,
        {},
        contract_dir=contract_dir,
    )

    assert found == shared.resolve()
    # the same path from an inline build leaves the contract's directory
    _refusal(_build(profiles_dir=written), project, contract_dir)


def test_a_repository_holding_the_operator_s_home_does_not_widen_the_profile_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A dotfiles repository: the home directory itself is a checkout, so a
    # hybrid-reference build's repository root would hold ~/.dbt.
    home = tmp_path / "home"
    (home / ".git").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    _profiles_dir(home / ".dbt")
    contract_dir = home / "src" / "garden"
    project = _project(contract_dir / "dbt")

    error = _refusal(
        _build(profiles_dir="~/.dbt") | {"pattern": "hybrid-reference"}, project, contract_dir
    )

    assert error.extras.get("field") == "build.properties.profiles_dir"


def test_a_monorepo_under_a_home_repository_keeps_its_own_shared_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The home directory is a checkout, and the product sits in a repository of
    # its own below it: the boundary is that inner repository, which holds the
    # shared dbt project and its profile, but not ~/.dbt.
    home = tmp_path / "home"
    (home / ".git").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    _profiles_dir(home / ".dbt")
    mono = home / "src" / "mono"
    (mono / ".git").mkdir(parents=True)
    contract_dir = mono / "products" / "garden"
    contract_dir.mkdir(parents=True)
    shared = _project(mono / "shared" / "dbt")
    shared_profile = _profiles_dir(shared / "config" / "dbt")
    hybrid = {"id": "garden_beds", "pattern": "hybrid-reference"}

    found, _ = resolve_dbt_profiles_dir(hybrid, shared, {}, contract_dir=contract_dir)

    assert found is not None and found.resolve() == shared_profile.resolve()
    _refusal(hybrid | {"properties": {"profiles_dir": "~/.dbt"}}, shared, contract_dir)


def test_the_profile_fix_names_only_what_the_project_can_change(tmp_path: Path) -> None:
    outside = _profiles_dir(tmp_path / "home" / ".dbt") / "profiles.yml"
    project = _project(tmp_path / "project")
    (project / "profiles.yml").symlink_to(outside)

    error = _refusal({"id": "garden_beds"}, project, project)

    assert "profiles_dir" not in error.fix.replace("DBT_PROFILES_DIR", "")
    assert "DBT_PROFILES_DIR" in error.fix


# ── the profiles.yml dbt reads stays inside the project ───────────────────


def test_dbt_s_own_working_directory_profile_is_held_to_the_same_rule(tmp_path: Path) -> None:
    # No profile forge writes for the platform and none in the dbt project: dbt
    # then reads profiles.yml from its working directory, the contract's.
    outside = _profiles_dir(tmp_path / "home" / ".dbt") / "profiles.yml"
    contract_dir = tmp_path / "product"
    project = _project(contract_dir / "dbt")
    (contract_dir / "profiles.yml").symlink_to(outside)
    unwritten = {"id": "garden_beds", "execution": {"runtime": {"platform": "trino"}}}

    error = _refusal(unwritten, project, contract_dir)

    assert error.extras.get("field") == "profiles.yml"


def test_a_working_directory_profile_inside_the_project_is_left_to_dbt(tmp_path: Path) -> None:
    contract_dir = tmp_path / "product"
    project = _project(contract_dir / "dbt")
    _profiles_dir(contract_dir)
    unwritten = {"id": "garden_beds", "execution": {"runtime": {"platform": "trino"}}}

    found, temp = resolve_dbt_profiles_dir(unwritten, project, {}, contract_dir=contract_dir)

    assert (found, temp) == (None, None)


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root reads anything")
def test_an_unreadable_embedded_profile_directory_raises_no_traceback(tmp_path: Path) -> None:
    project = _project(tmp_path / "project")
    locked = project / "config" / "dbt"
    locked.mkdir(parents=True)
    locked.chmod(0)
    try:
        with pytest.raises(DbtProfileHostError) as refused:
            resolve_dbt_profiles_dir({"id": "garden_beds"}, project, {}, contract_dir=project)
    finally:
        locked.chmod(0o700)

    # that directory is the one dbt would use, so forge says it cannot read its profile
    assert "forge cannot read profiles.yml" in refused.value.what


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root reads anything")
def test_an_unreadable_embedded_profile_directory_counts_when_exists_cannot_tell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # From Python 3.14, Path.exists() returns False for an entry inside an
    # unreadable directory instead of raising. Behave that way on every version.
    real_exists = Path.exists

    def exists_without_raising(self: Path, *args: Any, **kwargs: Any) -> bool:
        try:
            return real_exists(self, *args, **kwargs)
        except OSError:
            return False

    monkeypatch.setattr(Path, "exists", exists_without_raising)
    project = _project(tmp_path / "project")
    locked = project / "config" / "dbt"
    locked.mkdir(parents=True)
    locked.chmod(0)
    try:
        with pytest.raises(DbtProfileHostError) as refused:
            resolve_dbt_profiles_dir({"id": "garden_beds"}, project, {}, contract_dir=project)
    finally:
        locked.chmod(0o700)

    # still that directory, not a profile forge writes
    assert "forge cannot read profiles.yml" in refused.value.what


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root reads anything")
def test_an_unreadable_profiles_dir_inside_the_project_raises_no_traceback(
    tmp_path: Path,
) -> None:
    project = _project(tmp_path / "project")
    locked = project / "profiles"
    locked.mkdir()
    locked.chmod(0)
    try:
        with pytest.raises(DbtProfileHostError) as refused:
            resolve_dbt_profiles_dir(
                _build(profiles_dir="profiles"), project, {}, contract_dir=project
            )
    finally:
        locked.chmod(0o700)

    assert "forge cannot read profiles.yml" in refused.value.what


@pytest.mark.parametrize("embedded", ["config/dbt/profiles.yml", "profiles.yml"])
def test_a_committed_link_to_a_profile_outside_the_project_is_refused(
    embedded: str, tmp_path: Path
) -> None:
    outside = _profiles_dir(tmp_path / "home" / ".dbt") / "profiles.yml"
    project = _project(tmp_path / "project")
    link = project / embedded
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(outside)

    error = _refusal({"id": "garden_beds"}, project, project)

    assert error.extras.get("field") == "profiles.yml"
    assert str(outside) not in " ".join((error.what, error.why, error.fix))


def test_a_profile_file_linked_out_of_an_inside_directory_is_refused(tmp_path: Path) -> None:
    outside = _profiles_dir(tmp_path / "home" / ".dbt") / "profiles.yml"
    project = _project(tmp_path / "project")
    inside = project / "profiles"
    inside.mkdir()
    (inside / "profiles.yml").symlink_to(outside)

    error = _refusal(_build(profiles_dir="profiles"), project, project)

    assert error.extras.get("field") == "profiles.yml"


@pytest.mark.parametrize("embedded", ["config/dbt", "."])
def test_an_embedded_profile_inside_the_project_is_used(embedded: str, tmp_path: Path) -> None:
    project = _project(tmp_path / "project")
    where = _profiles_dir(project / embedded)

    found, temp = resolve_dbt_profiles_dir({"id": "garden_beds"}, project, {}, contract_dir=project)

    assert temp is None and found is not None
    assert found.resolve() == where.resolve()


# ── the runner ─────────────────────────────────────────────────────────────


def test_the_runner_refuses_before_dbt_starts_and_says_how_to_fix_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    outside = _profiles_dir(tmp_path / "elsewhere")
    project = _project(tmp_path / "project")

    def _must_not_run(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("dbt must not be prepared or run")

    monkeypatch.setattr(runner, "build_dbt_command", _must_not_run)
    monkeypatch.setattr(runner.subprocess, "run", _must_not_run)

    result = runner.execute_dbt_build(_build(profiles_dir=str(outside)), project, project)

    shown = " ".join(capsys.readouterr().out.split())  # the console wraps long lines
    assert result == 1
    assert "reads its dbt profile from outside the project" in shown
    assert "export DBT_PROFILES_DIR" in shown
    assert "dbt_profile_refused build_id=garden_beds code=DbtProfileError" in caplog.text


def test_the_runner_hands_dbt_the_resolved_profiles_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _project(tmp_path / "project")
    inside = _profiles_dir(project / "profiles")
    seen: Dict[str, Any] = {}

    class _Stop(Exception):
        pass

    def _capture(build: Any, project_dir: Any, **kwargs: Any) -> Any:
        seen.update(kwargs)
        raise _Stop

    monkeypatch.setattr(runner, "build_dbt_command", _capture)

    with pytest.raises(_Stop):
        runner.execute_dbt_build(_build(profiles_dir="profiles"), project, project)

    assert seen["profiles_dir"] == inside.resolve()
