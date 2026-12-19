# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The DuckDB database a generated dbt profile names.

dbt-duckdb hands ``path`` to ``duckdb.connect`` unchanged, and DuckDB creates the file but not
the directories above it. forge runs dbt with the contract's directory as the working directory,
so the old default, a relative ``target/dev.duckdb``, pointed at a directory nothing made
whenever the dbt project sat in a folder of its own (``repository: ./dbt``): the first query
failed with "Cannot open file ... No such file or directory". So:

* a host run's default is ``<dbt project>/target/dev.duckdb``, with its directory made;
  a container run, whose working directory is the mounted project, keeps the relative default;
* a path the contract names is a file DuckDB would create or overwrite, so it must resolve
  inside the project's workspace (``~`` and symlinks followed, as DuckDB follows them) before any
  directory is made;
* ``:memory:`` and ``md:<name>`` (MotherDuck) are not files, a MotherDuck value with options can
  carry the token and is refused, and any other URL is refused;
* dbt renders every value of a profile as Jinja after forge checked it, so ``{{ '..' }}`` would be
  ``..`` and ``{{ env_var('NAME') }}`` a variable's value: a path with ``{{``, ``{%`` or ``{#`` is
  refused before anything is made (forge's own ``{{ env.NAME }}`` is filled in first, and fine);
* dbt prints the path back and forge records it, and a MotherDuck name is sent to the service, so a
  ``{{ env.NAME }}`` for a credential-shaped variable is not filled into it, and neither is a
  credential's value that a plan already filled in.
"""

from __future__ import annotations

import os
import sys
import types
from pathlib import Path
from typing import Any, Dict, Iterator, Optional

import pytest
import yaml

from fluid_build.build_runners.dbt import runner
from fluid_build.build_runners.dbt.profiles import (
    DbtProfileError,
    DuckDBSite,
    _build_generated_dbt_profile,
    resolve_dbt_profiles_dir,
)
from fluid_build.credentials.protected_env import is_protected_env_key

pytestmark = pytest.mark.unit

PROFILE_NAME = "garden"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in list(os.environ):
        if name.startswith("DBT_"):
            monkeypatch.delenv(name, raising=False)
    yield


def _build(path: Any = None, *, where: str = "resources", **extra: Any) -> Dict[str, Any]:
    """A local dbt-duckdb build that names its database ``path`` (in ``resources`` or
    ``properties``), or none."""
    resources: Dict[str, Any] = {}
    properties: Dict[str, Any] = {"profile": PROFILE_NAME}
    if path is not None:
        (resources if where == "resources" else properties)["path"] = path
    return {
        "id": "garden-beds",
        "engine": "dbt-duckdb",
        "repository": "./dbt",
        "properties": properties,
        "execution": {"runtime": {"platform": "local", "resources": resources}},
        **extra,
    }


class Layout:
    """``<root>/contracts/garden`` holding the contract, with its dbt project in ``dbt/``."""

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.contract_dir = self.root / "contracts" / "garden"
        self.project = self.contract_dir / "dbt"
        self.project.mkdir(parents=True)
        (self.project / "dbt_project.yml").write_text(
            f"name: {PROFILE_NAME}\nversion: '1.0'\nprofile: {PROFILE_NAME}\nconfig-version: 2\n",
            encoding="utf-8",
        )

    def site(
        self, *, container: bool = False, prepare: bool = True, workspace: Optional[Path] = None
    ) -> DuckDBSite:
        return DuckDBSite(
            project_dir=self.project,
            base=self.contract_dir,
            workspace=workspace or self.contract_dir,
            in_container=lambda: container,
            prepare=prepare,
        )

    def path_of(self, build: Dict[str, Any], site: Optional[DuckDBSite]) -> str:
        profile = _build_generated_dbt_profile(build, {"profile": PROFILE_NAME}, site=site)
        assert profile is not None
        return str(profile[PROFILE_NAME]["outputs"]["dev"]["path"])


@pytest.fixture
def layout(tmp_path: Path) -> Layout:
    return Layout(tmp_path)


def _lexists(path: Path) -> bool:
    return os.path.lexists(path)


# ── the default ─────────────────────────────────────────────────────────────


def test_a_host_run_defaults_to_a_file_under_the_dbt_project_and_makes_its_directory(layout):
    path = layout.path_of(_build(), layout.site())
    assert path == str(layout.project / "target" / "dev.duckdb")
    assert (layout.project / "target").is_dir()
    assert not _lexists(layout.contract_dir / "target"), "not next to the contract"


def test_a_dry_run_makes_no_directory(layout):
    path = layout.path_of(_build(), layout.site(prepare=False))
    assert path == str(layout.project / "target" / "dev.duckdb")
    assert not _lexists(layout.project / "target")


def test_a_container_run_keeps_the_relative_default_and_makes_nothing(layout):
    assert layout.path_of(_build(), layout.site(container=True)) == "target/dev.duckdb"
    assert not _lexists(layout.project / "target")


def test_a_caller_that_does_not_say_where_dbt_runs_keeps_the_relative_default(layout):
    assert layout.path_of(_build(), None) == "target/dev.duckdb"


def test_the_container_question_is_asked_only_of_a_duckdb_profile(layout):
    def _never() -> bool:
        raise AssertionError("a profile for another platform does not ask where dbt runs")

    site = DuckDBSite(layout.project, layout.contract_dir, layout.contract_dir, _never)
    build = _build()
    build["execution"]["runtime"]["platform"] = "postgres"
    profile = _build_generated_dbt_profile(build, {"profile": PROFILE_NAME}, site=site)
    assert profile is not None and profile[PROFILE_NAME]["outputs"]["dev"]["type"] == "postgres"


# ── a path the contract names ───────────────────────────────────────────────


@pytest.mark.parametrize("where", ["resources", "properties"])
def test_a_relative_path_is_a_file_in_the_contract_directory_and_its_directory_is_made(
    layout, where
):
    path = layout.path_of(_build("warehouse/beds.duckdb", where=where), layout.site())
    assert path == str((layout.contract_dir / "warehouse" / "beds.duckdb").resolve())
    assert (layout.contract_dir / "warehouse").is_dir()
    assert not _lexists(Path(path)), "forge makes the directory, DuckDB makes the file"


def test_a_container_run_keeps_a_path_as_written(layout):
    assert layout.path_of(_build("warehouse/beds.duckdb"), layout.site(container=True)) == (
        "warehouse/beds.duckdb"
    )
    assert not _lexists(layout.contract_dir / "warehouse")


def test_a_path_inside_the_workspace_may_go_up_to_a_sibling_directory(layout):
    path = layout.path_of(_build("../garden/dbt/target/beds.duckdb"), layout.site())
    assert path == str(layout.project / "target" / "beds.duckdb")


@pytest.mark.parametrize(
    "named",
    [
        "../outside/beds.duckdb",
        "dbt/../../../outside/beds.duckdb",
        "{outside}/beds.duckdb",
        "~/outside/beds.duckdb",
    ],
)
@pytest.mark.parametrize("where", ["resources", "properties"])
def test_a_path_outside_the_workspace_is_refused_before_anything_is_made(
    layout, monkeypatch, named, where
):
    outside = layout.root / "outside"
    monkeypatch.setenv("HOME", str(layout.root))  # where DuckDB expands ~
    value = named.replace("{outside}", str(outside))
    with pytest.raises(DbtProfileError) as caught:
        layout.path_of(_build(value, where=where), layout.site())
    error = caught.value
    field = "execution.runtime.resources.path" if where == "resources" else "build.properties.path"
    assert error.extras == {"field": field}
    assert "outside its project" in error.what and field in error.what
    assert "DBT_PROFILES_DIR" in error.fix and "target/dev.duckdb" in error.fix
    assert "outside" not in error.what.replace("outside its project", "")
    assert not _lexists(outside), "no directory is made for a path that is refused"


def test_a_symlink_that_leaves_the_workspace_is_refused(layout):
    outside = layout.root / "elsewhere"
    outside.mkdir()
    try:
        (layout.contract_dir / "shared").symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("this platform does not make symlinks")
    with pytest.raises(DbtProfileError) as caught:
        layout.path_of(_build("shared/beds.duckdb"), layout.site())
    assert "outside its project" in caught.value.what
    assert not _lexists(outside / "beds.duckdb")


def test_a_hybrid_reference_build_may_name_a_file_anywhere_in_its_repository(layout):
    (layout.root / ".git").mkdir()
    shared = layout.root / "shared"
    build = _build("../../shared/beds.duckdb", pattern="hybrid-reference")

    def written(build: Dict[str, Any]) -> str:
        found, temp = resolve_dbt_profiles_dir(
            build, layout.project, {"profile": PROFILE_NAME}, contract_dir=layout.contract_dir
        )
        assert found is not None and temp is not None
        try:
            document = yaml.safe_load((found / "profiles.yml").read_text(encoding="utf-8"))
        finally:
            temp.cleanup()
        return str(document[PROFILE_NAME]["outputs"]["dev"]["path"])

    assert written(build) == str(shared.resolve() / "beds.duckdb")
    assert shared.is_dir()
    with pytest.raises(DbtProfileError):
        written(_build("../../../beds.duckdb", pattern="hybrid-reference"))
    # The same path from an inline build (its workspace is the contract's directory):
    with pytest.raises(DbtProfileError):
        written(_build("../../shared/beds.duckdb"))


def test_a_directory_is_not_a_database_file(layout):
    (layout.contract_dir / "warehouse").mkdir()
    with pytest.raises(DbtProfileError) as caught:
        layout.path_of(_build("warehouse"), layout.site())
    assert "names a directory" in caught.value.what


def test_a_value_the_system_cannot_resolve_as_a_path_is_refused(layout):
    with pytest.raises(DbtProfileError) as caught:
        layout.path_of(_build("beds\x00.duckdb"), layout.site())
    assert "cannot be used" in caught.value.what
    assert "\x00" not in caught.value.what


def test_a_directory_that_cannot_be_made_is_reported_by_field_and_error_name(layout):
    (layout.contract_dir / "warehouse").write_text("a file, not a directory", encoding="utf-8")
    with pytest.raises(DbtProfileError) as caught:
        layout.path_of(_build("warehouse/beds.duckdb"), layout.site())
    error = caught.value
    assert "cannot create the directory for its DuckDB database" in error.what
    assert "execution.runtime.resources.path" in error.what
    assert "warehouse" not in error.what
    assert error.fix.startswith("Create the directory yourself")


@pytest.mark.skipif(
    sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="needs a directory this user cannot read",
)
def test_a_directory_dbt_cannot_read_is_left_to_dbt_on_every_python(layout):
    """Python 3.14's ``Path.is_dir()`` answers False where 3.13 raised for a directory it cannot
    look into; the path is read with ``os.stat``, so every version answers the same: forge makes
    no claim, and dbt reports what it cannot open."""
    locked = layout.contract_dir / "locked"
    locked.mkdir()
    locked.chmod(0)
    try:
        path = layout.path_of(_build("locked/beds.duckdb"), layout.site())
        assert path == str(locked.resolve() / "beds.duckdb")
    finally:
        locked.chmod(0o700)


# ── directories the operator lists ──────────────────────────────────────────


def test_a_project_env_file_cannot_list_directories():
    """The precondition of the tests below: ``FLUID_DUCKDB_ALLOWED_DIRS`` comes from the shell or
    CI environment that runs the build, so a file in a directory it lists is the operator's to
    allow (``credentials/protected_env.py``)."""
    assert is_protected_env_key("FLUID_DUCKDB_ALLOWED_DIRS")


def test_a_file_in_a_directory_the_operator_lists_is_allowed_and_its_directories_are_made(
    layout, monkeypatch
):
    shared = layout.root / "shared"
    shared.mkdir()
    monkeypatch.setenv("FLUID_DUCKDB_ALLOWED_DIRS", str(shared))
    path = layout.path_of(_build(str(shared / "reports" / "beds.duckdb")), layout.site())
    assert path == str(shared / "reports" / "beds.duckdb")
    assert (shared / "reports").is_dir()


def test_a_directory_the_operator_did_not_list_is_still_refused(layout, monkeypatch):
    (layout.root / "shared").mkdir()
    (layout.root / "other").mkdir()
    monkeypatch.setenv("FLUID_DUCKDB_ALLOWED_DIRS", str(layout.root / "shared"))
    for named in (
        str(layout.root / "other" / "beds.duckdb"),
        str(layout.root / "shared" / ".." / "other" / "beds.duckdb"),
    ):
        with pytest.raises(DbtProfileError) as caught:
            layout.path_of(_build(named), layout.site())
        assert "outside its project" in caught.value.what
        assert "FLUID_DUCKDB_ALLOWED_DIRS" in caught.value.fix
    assert not _lexists(layout.root / "other" / "beds.duckdb")


def test_a_list_the_sandbox_refuses_is_refused_here_by_variable_and_field(layout, monkeypatch):
    monkeypatch.setenv("FLUID_DUCKDB_ALLOWED_DIRS", "relative/dir")
    with pytest.raises(DbtProfileError) as caught:
        layout.path_of(_build(str(layout.root / "elsewhere" / "beds.duckdb")), layout.site())
    error = caught.value
    assert error.extras == {
        "field": "execution.runtime.resources.path",
        "variable": "FLUID_DUCKDB_ALLOWED_DIRS",
    }
    assert "cannot read FLUID_DUCKDB_ALLOWED_DIRS" in error.what
    assert not _lexists(layout.root / "elsewhere")


def test_the_list_is_not_read_for_a_path_inside_the_workspace(layout, monkeypatch):
    monkeypatch.setenv("FLUID_DUCKDB_ALLOWED_DIRS", "relative/dir")  # would be refused if read
    assert layout.path_of(_build("warehouse/beds.duckdb"), layout.site()).endswith("beds.duckdb")


# ── Jinja ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("container", [False, True])
@pytest.mark.parametrize(
    "named",
    [
        "{{ '..' }}/{{ '..' }}/escaped.duckdb",
        "warehouse/{{ env_var('GARDEN_SECRET') }}.duckdb",
        "{% raw %}x{% endraw %}.duckdb",
        "{# note #}beds.duckdb",
        "md:{{ name }}",
    ],
)
def test_a_path_dbt_would_render_as_jinja_is_refused_before_anything_is_made(
    layout, monkeypatch, container, named
):
    """A path checked as text and then rendered by dbt names another file: ``{{ '..' }}`` is
    ``..``, so a path that stayed inside the workspace as written left it. The old check let it
    through, and forge made a directory named ``{{ '..' }}`` for it."""
    monkeypatch.setenv("GARDEN_SECRET", "not-a-real-secret-value")
    with pytest.raises(DbtProfileError) as caught:
        layout.path_of(_build(named), layout.site(container=container))
    error = caught.value
    assert "a path with Jinja" in error.what and "execution.runtime.resources.path" in error.what
    assert "{{ env.NAME }}" in error.why
    assert "not-a-real-secret-value" not in error.as_json()
    assert sorted(p.name for p in layout.contract_dir.iterdir()) == ["dbt"], "nothing was made"


def test_forges_own_env_placeholder_is_filled_in_before_the_check_and_still_works(
    layout, monkeypatch
):
    monkeypatch.setenv("GARDEN_DIR", "warehouse")
    path = layout.path_of(_build("{{ env.GARDEN_DIR }}/beds.duckdb"), layout.site())
    assert path == str(layout.contract_dir / "warehouse" / "beds.duckdb")


def test_a_variable_that_makes_the_path_hold_jinja_is_refused_too(layout, monkeypatch):
    monkeypatch.setenv("GARDEN_DIR", "{{ '..' }}")
    with pytest.raises(DbtProfileError) as caught:
        layout.path_of(_build("{{ env.GARDEN_DIR }}/beds.duckdb"), layout.site())
    assert "a path with Jinja" in caught.value.what


# ── credentials ─────────────────────────────────────────────────────────────

_TOKEN = "md-token-value-0123456789"


@pytest.mark.parametrize("container", [False, True])
@pytest.mark.parametrize("where", ["resources", "properties"])
@pytest.mark.parametrize(
    "case",
    [
        ("MOTHERDUCK_TOKEN", "md:{{ env.MOTHERDUCK_TOKEN }}"),
        ("GARDEN_PASSWORD", "{{ env.GARDEN_PASSWORD }}/beds.duckdb"),
        ("GARDEN_PAT", "warehouse/{{ env.GARDEN_PAT }}.duckdb"),
        ("GARDEN_KEY", "warehouse/{{ env.GARDEN_KEY }}.duckdb"),  # the dotenv suffix rule only
        # The resolver takes any run of non-space characters as a name; so do the names read here.
        ("MD-TOKEN", "md:{{ env.MD-TOKEN }}"),
        ("spring.datasource.password", "{{ env.spring.datasource.password }}/beds.duckdb"),
    ],
)
def test_a_credential_shaped_variable_is_not_filled_into_the_path(
    layout, monkeypatch, case, where, container
):
    """The same refusal as a build's location (``_embedded_sql_io._resolve_env``): the runtime
    resolver renders any variable, and the resolved path reaches dbt's errors and logs."""
    variable, named = case
    monkeypatch.setenv(variable, _TOKEN)
    with pytest.raises(DbtProfileError) as caught:
        layout.path_of(_build(named, where=where), layout.site(container=container))
    error = caught.value
    field = "execution.runtime.resources.path" if where == "resources" else "build.properties.path"
    assert f"reads {variable}, which looks like a credential" in error.what
    assert field in error.what
    assert _TOKEN not in error.as_json() and _TOKEN not in str(error)
    assert sorted(p.name for p in layout.contract_dir.iterdir()) == ["dbt"], "nothing was made"


def test_a_path_that_already_holds_a_credentials_value_is_refused(layout, monkeypatch):
    """A plan resolves the contract's ``{{ env.* }}`` first, all but the names the redactor
    flags: a name only the suffix rule knows arrives resolved, with no name left to read."""
    monkeypatch.setenv("GARDEN_KEY", _TOKEN)
    with pytest.raises(DbtProfileError) as caught:
        layout.path_of(_build(f"warehouse/{_TOKEN}.duckdb"), layout.site())
    error = caught.value
    assert "holds the value of GARDEN_KEY, which looks like a credential" in error.what
    assert _TOKEN not in error.as_json() and _TOKEN not in str(error)
    assert sorted(p.name for p in layout.contract_dir.iterdir()) == ["dbt"], "nothing was made"


def test_a_file_named_like_a_credentials_value_is_accepted_when_no_placeholder_put_it_there(
    layout, monkeypatch
):
    """A credential-named variable is never filled into a plan's contract (the loader leaves its
    placeholder as written) and the runner refuses its placeholder by name, so a value of one
    cannot arrive in a path as text. A local test password that is a common word must not stop
    a file being named after the service."""
    monkeypatch.setenv("POSTGRES_PASSWORD", "postgres")
    monkeypatch.setenv("SERVICE_TOKEN", "garden-mirror")
    for named in ("postgres_mirror.duckdb", "garden-mirror.duckdb"):
        path = layout.path_of(_build(named), layout.site())
        assert path == str((layout.contract_dir / named).resolve())


@pytest.mark.parametrize("variable", ["POSTGRES_PASSWORD", "SERVICE_TOKEN"])
def test_the_placeholder_of_a_credential_is_refused_by_name_after_the_plans_resolver(
    layout, monkeypatch, variable
):
    """The plan's loader resolves what it may and leaves a credential-named placeholder as
    written; the runner then refuses it by name, never printing the value."""
    from fluid_build._contract_loader import resolve_contract_env_templates

    monkeypatch.setenv(variable, "postgres")
    written = "{{ env." + variable + " }}_mirror.duckdb"
    planned = resolve_contract_env_templates({"path": written})["path"]
    assert planned == written
    with pytest.raises(DbtProfileError) as caught:
        layout.path_of(_build(planned), layout.site())
    error = caught.value
    assert f"reads {variable}, which looks like a credential" in error.what
    assert "postgres" not in error.what.replace(variable, "")


def test_a_path_of_the_longest_length_passes_and_one_more_character_is_refused(layout):
    """A container run keeps the path as written and makes nothing, so the boundary is exact."""
    site = layout.site(container=True)
    assert layout.path_of(_build("a" * 1024), site) == "a" * 1024
    with pytest.raises(DbtProfileError) as caught:
        layout.path_of(_build("a" * 1025), site)
    assert "is longer than 1024 characters" in caught.value.what


def test_an_overlong_path_is_refused_the_same_whether_or_not_it_holds_a_credentials_value(
    layout, monkeypatch
):
    """The value check says yes or no for any credential in the environment, so a path of any
    length would let a contract carry thousands of guesses at one and read the answer in the
    refusal. Past the longest length the refusal does not look at the environment."""
    monkeypatch.setenv("GARDEN_PAT", _TOKEN)
    guesses = "/".join(f"guess{n:05d}" for n in range(2000))
    refusals = []
    for named in (guesses, f"{guesses}/{_TOKEN}"):
        with pytest.raises(DbtProfileError) as caught:
            layout.path_of(_build(named), layout.site())
        refusals.append(caught.value.as_json())
    assert refusals[0] == refusals[1]
    assert "GARDEN_PAT" not in refusals[0] and _TOKEN not in refusals[0]


def test_a_variable_that_is_no_credential_still_fills_the_path_while_credentials_are_set(
    layout, monkeypatch
):
    monkeypatch.setenv("MOTHERDUCK_TOKEN", _TOKEN)
    monkeypatch.setenv("GARDEN_DIR", "warehouse")
    path = layout.path_of(_build("{{ env.GARDEN_DIR }}/beds.duckdb"), layout.site())
    assert path == str(layout.contract_dir / "warehouse" / "beds.duckdb")
    assert layout.path_of(_build("md:garden"), layout.site()) == "md:garden"


@pytest.mark.parametrize("named", [None, "warehouse/beds.duckdb"])
def test_a_workspace_whose_own_path_holds_delimiters_is_refused_not_rendered(tmp_path, named):
    """The directories above the file are in the profile too, and dbt would render them."""
    braces = Layout(tmp_path / "a{{b")
    with pytest.raises(DbtProfileError) as caught:
        braces.path_of(_build(named), braces.site())
    assert "holds '{{', '{%' or '{#'" in caught.value.why
    assert not _lexists(braces.project / "target")
    assert not _lexists(braces.contract_dir / "warehouse")


# ── not files ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("container", [False, True])
@pytest.mark.parametrize("named", [":memory:", ":memory:shared", ":memory:beds-2026.v1"])
def test_memory_passes_as_written_and_makes_nothing(layout, container, named):
    """Named in-memory databases (``:memory:shared``) are shared by connections; they passed as
    written before and still do."""
    assert layout.path_of(_build(named), layout.site(container=container)) == named
    assert not _lexists(layout.project / "target")


def test_memory_with_a_path_after_it_is_a_file_name_and_stays_inside(layout):
    path = layout.path_of(_build(":memory:../escape.duckdb"), layout.site())
    assert path == str(layout.contract_dir / ":memory:.." / "escape.duckdb")


@pytest.mark.parametrize("named", ["a.b:c.duckdb", "dir/a:b.duckdb"])
def test_a_colon_after_a_dot_or_a_slash_is_part_of_a_file_name(layout, named):
    """DuckDB reads ``name:`` as an extension only when two or more letters, digits or
    underscores come before the colon: these are plain files, as they were before."""
    path = layout.path_of(_build(named), layout.site())
    assert path == str((layout.contract_dir / named).resolve())


@pytest.mark.parametrize("container", [False, True])
@pytest.mark.parametrize("named", ["md:garden", "motherduck:garden_beds", "md:"])
def test_a_motherduck_database_named_by_its_name_passes_as_written(layout, container, named):
    assert layout.path_of(_build(named), layout.site(container=container)) == named
    assert not _lexists(layout.project / "target")


@pytest.mark.parametrize(
    "named",
    [
        "md:garden?motherduck_token=sk-not-a-real-token",
        "motherduck:garden?session_name=beds",
        "md:garden/other",
        "md:garden;drop",
    ],
)
def test_a_motherduck_value_with_options_is_refused_and_never_echoed(layout, named):
    with pytest.raises(DbtProfileError) as caught:
        layout.path_of(_build(named), layout.site())
    error = caught.value
    assert "more than a name" in error.what
    assert "motherduck_token" in error.fix  # the variable to export, never the value
    text = error.as_json()
    assert "sk-not-a-real-token" not in text and "session_name" not in text


@pytest.mark.parametrize("container", [False, True])
@pytest.mark.parametrize(
    "named",
    [
        "s3://garden-bucket/beds.duckdb",
        "https://example.test/beds.duckdb",
        "file:///var/data/beds.duckdb",
        "ducklake:metadata.ducklake",
        "sqlite:beds.db",
        "sqlite:../../escape.db",
        "1ab:beds.db",
        "my_ext:beds.db",
    ],
)
def test_any_other_url_is_refused(layout, container, named):
    with pytest.raises(DbtProfileError) as caught:
        layout.path_of(_build(named), layout.site(container=container))
    assert "by URL or extension prefix" in caught.value.what
    assert "garden-bucket" not in caught.value.as_json()


# ── the runner ──────────────────────────────────────────────────────────────


def _ready_run(monkeypatch: pytest.MonkeyPatch, seen: Dict[str, Any]) -> None:
    """A host dbt that has the adapter, and a ``subprocess.run`` that records what dbt would
    find: the profile the build wrote, and whether that database's directory exists."""
    monkeypatch.setattr(runner, "_configured_dbt_command_prefix", lambda: None)
    monkeypatch.setattr(runner, "_resolve_dbt_executable", lambda: "/stub/dbt")
    monkeypatch.setattr(runner, "_dbt_command_supports_adapter", lambda *_a: True)

    def _fake_run(command, **kwargs):
        profiles = Path(command[command.index("--profiles-dir") + 1])
        document = yaml.safe_load((profiles / "profiles.yml").read_text(encoding="utf-8"))
        path = Path(document[PROFILE_NAME]["outputs"]["dev"]["path"])
        seen.update(cwd=kwargs.get("cwd"), path=path, directory_ready=path.parent.is_dir())
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(runner.subprocess, "run", _fake_run)


def _manual(build: Dict[str, Any]) -> Dict[str, Any]:
    build["execution"]["trigger"] = {"type": "manual", "iterations": 1}
    return build


def test_dbt_starts_with_its_database_directory_in_place(layout, monkeypatch):
    seen: Dict[str, Any] = {}
    _ready_run(monkeypatch, seen)
    rc = runner.execute_dbt_build(_manual(_build()), layout.project, layout.contract_dir)
    assert rc == 0
    assert seen["path"] == layout.project / "target" / "dev.duckdb"
    assert seen["directory_ready"] is True
    assert seen["cwd"] == layout.contract_dir, "dbt still runs in the contract's directory"


def test_a_dry_run_leaves_the_project_untouched(layout, monkeypatch):
    seen: Dict[str, Any] = {}
    _ready_run(monkeypatch, seen)
    rc = runner.execute_dbt_build(
        _manual(_build()), layout.project, layout.contract_dir, dry_run=True
    )
    assert rc == 0 and not seen, "dbt did not start"
    assert not _lexists(layout.project / "target")


def test_a_build_the_profile_refuses_never_starts_dbt(layout, monkeypatch, capsys):
    seen: Dict[str, Any] = {}
    _ready_run(monkeypatch, seen)
    rc = runner.execute_dbt_build(
        _manual(_build("../outside/beds.duckdb")), layout.project, layout.contract_dir
    )
    assert rc == 1 and not seen
    assert not _lexists(layout.root / "outside")


def test_a_dbt_that_cannot_be_looked_up_is_reported_by_the_command_as_it_always_was(
    layout, monkeypatch, capsys
):
    """A ``~user`` in ``DBT_EXECUTABLE`` that names nobody raises while forge looks for dbt. The
    probe that picks the database's place must not let that escape ``execute_dbt_build``, which
    answers with its error and a return code."""

    def _nobody() -> None:
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr(runner, "_configured_dbt_command_prefix", _nobody)
    assert runner._dbt_runs_in_container(_build()) is False
    rc = runner.execute_dbt_build(_manual(_build()), layout.project, layout.contract_dir)
    out = capsys.readouterr()
    assert rc == 1
    said = " ".join((out.out + out.err).split())  # the terminal wraps the line
    assert "Unable to prepare dbt build 'garden-beds': Could not determine home directory." in said


def test_the_jinja_escape_never_starts_dbt(layout, monkeypatch):
    seen: Dict[str, Any] = {}
    _ready_run(monkeypatch, seen)
    rc = runner.execute_dbt_build(
        _manual(_build("{{ '..' }}/{{ '..' }}/{{ '..' }}/escaped.duckdb")),
        layout.project,
        layout.contract_dir,
    )
    assert rc == 1 and not seen
    assert sorted(p.name for p in layout.contract_dir.iterdir()) == ["dbt"]
    assert not _lexists(layout.root.parent / "escaped.duckdb")


# ── where dbt runs is decided once ──────────────────────────────────────────


def _scenario(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    prefix = ["wrapper", "dbt"] if name == "prefix" else None
    executable = "/stub/dbt" if name in ("host", "no plugin") else None
    docker = "/stub/docker" if name in ("container", "no plugin") else None
    monkeypatch.setattr(runner, "_configured_dbt_command_prefix", lambda: prefix)
    monkeypatch.setattr(runner, "_resolve_dbt_executable", lambda: executable)
    monkeypatch.setattr(runner, "_dbt_command_supports_adapter", lambda *_a: name != "no plugin")
    monkeypatch.setattr(runner.shutil, "which", lambda _n: docker)
    monkeypatch.setattr(runner, "_refuse_unreadable_aws_credentials", lambda *_a: None)


@pytest.mark.parametrize(
    "name, container, first",
    [
        ("prefix", False, "wrapper"),
        ("host", False, "/stub/dbt"),
        ("container", True, "docker"),
        ("no plugin", True, "docker"),
    ],
)
def test_the_run_mode_the_profile_sees_is_the_one_the_command_takes(
    layout, monkeypatch, name, container, first
):
    """``build_dbt_command`` and the profile read one decision (``_dbt_launch``): they cannot
    drift into a profile written for a host run that then runs in a container."""
    _scenario(monkeypatch, name)
    build = _build()
    assert runner._dbt_runs_in_container(build) is container
    command = runner.build_dbt_command(build, layout.project)
    assert command[0] == first
    assert (command[0] == "docker") is runner._dbt_runs_in_container(build)


def test_without_a_dbt_or_docker_there_is_no_command_and_no_container(layout, monkeypatch):
    _scenario(monkeypatch, "none")
    assert runner._dbt_runs_in_container(_build()) is False
    with pytest.raises(RuntimeError, match="dbt executable not found"):
        runner.build_dbt_command(_build(), layout.project)


def test_a_dbt_without_the_plugin_and_no_docker_names_the_package(layout, monkeypatch):
    _scenario(monkeypatch, "no plugin")
    monkeypatch.setattr(runner.shutil, "which", lambda _n: None)
    with pytest.raises(RuntimeError, match=r"pip install 'dbt-duckdb==1\.11\.1'"):
        runner.build_dbt_command(_build(), layout.project)


# ── the real thing ──────────────────────────────────────────────────────────


@pytest.fixture
def real_dbt_duckdb() -> None:
    executable = runner._resolve_dbt_executable()
    if not executable or not runner._dbt_command_supports_adapter(executable, "duckdb"):
        pytest.skip("no dbt with the duckdb adapter on this machine")


def test_a_one_model_dbt_duckdb_build_with_no_path_builds_in_a_clean_directory(
    layout, real_dbt_duckdb, monkeypatch
):
    """The issue's build: a dbt project in ``dbt/`` with one model and no profiles.yml, a
    contract that names no database path, dbt run from the contract's directory."""
    monkeypatch.setenv("DBT_SEND_ANONYMOUS_USAGE_STATS", "false")
    monkeypatch.setenv("HOME", str(layout.root / "home"))  # dbt writes ~/.dbt/.user.yml
    (layout.root / "home").mkdir()
    (layout.project / "models").mkdir()
    (layout.project / "models" / "model.sql").write_text("select 1 as id\n", encoding="utf-8")
    build = _manual(_build())
    build.update(outputs=["model"], properties={"model": "model", "profile": PROFILE_NAME})
    rc = runner.execute_dbt_build(build, layout.project, layout.contract_dir)
    assert rc == 0
    assert (layout.project / "target" / "dev.duckdb").is_file()
    assert not _lexists(layout.contract_dir / "target"), "nothing lands next to the contract"
