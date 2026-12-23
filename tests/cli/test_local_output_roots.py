# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid test``, ``fluid contract-validation`` and ``fluid diff`` read a local output only where
``fluid verify`` reads it.

A contract may name an output in its own directory, in its workspace, or in a directory the
operator lists in ``FLUID_DUCKDB_ALLOWED_DIRS``. A path that resolves elsewhere is refused before
anything asks whether a file is there, so the answer is the same with and without one.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import pytest
import yaml

pytest.importorskip("duckdb")

from fluid_build.cli import main as cli_main  # noqa: E402
from fluid_build.cli._diff_live import ERROR, compare_live  # noqa: E402
from fluid_build.cli.contract_validation import ContractValidator  # noqa: E402
from fluid_build.cli.verify import _checked_output, _verify_local_file  # noqa: E402
from fluid_build.providers.local_validation import LocalValidationProvider  # noqa: E402

pytestmark = pytest.mark.unit

ALLOWED = "FLUID_DUCKDB_ALLOWED_DIRS"
RULE = {"id": "ids", "type": "completeness", "selector": "loan_id", "severity": "error"}
#: Part of the sentence every command prints for such a path.
REFUSED = "resolves outside the directories it may read and write"


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv(ALLOWED, raising=False)
    folder = tmp_path / "project"
    folder.mkdir()
    monkeypatch.chdir(folder)
    return folder


def _write(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("loan_id,branch\n1,north\n2,south\n")
    return path


def _contract(path: str, fmt: str = "csv") -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "library.loans",
        "name": "Loans",
        "metadata": {"owner": {"team": "library"}},
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {"platform": "local", "format": fmt, "location": {"path": path}},
                "contract": {
                    "schema": [{"name": "loan_id", "type": "integer"}],
                    "dq": {"rules": [RULE]},
                },
            }
        ],
    }


def _said(project: Path, path: str, *, use_cache: bool = False) -> List[str]:
    """Every message ``fluid test`` and ``fluid contract-validation`` report about ``path``."""
    file = project / "contract.fluid.yaml"
    file.write_text(yaml.safe_dump(_contract(path)))
    report = ContractValidator(
        contract_path=file, provider_name="local", use_cache=use_cache, track_history=False
    ).validate()
    return [f"{i.severity} {i.category} {i.message}" for i in report.issues]


# How a contract can name a file that is not in the project. Each returns the path it declares.


def _relative(project: Path, file: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    return os.path.relpath(file, project)


def _absolute(project: Path, file: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    return str(file)


def _variable(project: Path, file: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("LOANS_DIR", str(file.parent))
    return "{{ env.LOANS_DIR }}/" + file.name


def _linked_file(project: Path, file: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    (project / "loans.csv").symlink_to(file)
    return "loans.csv"


def _linked_folder(project: Path, file: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    (project / "data").symlink_to(file.parent, target_is_directory=True)
    return f"data/{file.name}"


_LINKS = pytest.mark.skipif(os.name == "nt", reason="a link needs a right most accounts lack")
WAYS = [
    pytest.param(_relative, id="relative"),
    pytest.param(_absolute, id="absolute"),
    pytest.param(_variable, id="variable"),
    pytest.param(_linked_file, id="linked-file", marks=_LINKS),
    pytest.param(_linked_folder, id="linked-folder", marks=_LINKS),
]
Way = Callable[[Path, Path, pytest.MonkeyPatch], str]


@pytest.fixture
def outside(tmp_path: Path) -> Path:
    folder = tmp_path / "elsewhere"
    folder.mkdir()
    return folder / "loans.csv"


# ── refused, and alike with and without a file ─────────────────────────────


@pytest.mark.parametrize("use_cache", [False, True], ids=["live", "cache"])
@pytest.mark.parametrize("way", WAYS)
def test_an_output_elsewhere_is_refused_the_same_with_and_without_a_file(
    project: Path,
    outside: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    way: Way,
    use_cache: bool,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    declared = way(project, outside, monkeypatch)
    without = _said(project, declared, use_cache=use_cache)
    _write(outside)
    with_a_file = _said(project, declared, use_cache=use_cache)
    assert with_a_file == without
    refused = [m for m in without if REFUSED in m]
    assert sorted(m.split()[:2] for m in refused) == [["error", "binding"], ["error", "quality"]]
    for message in without:
        assert "does not exist" not in message and "not found" not in message
        assert "branch" not in message


@pytest.mark.parametrize("way", WAYS)
def test_diff_does_not_look_at_an_output_elsewhere(
    project: Path, outside: Path, monkeypatch: pytest.MonkeyPatch, way: Way
) -> None:
    contract = _contract(way(project, outside, monkeypatch))
    (without,) = compare_live(contract, project).exposes
    _write(outside)
    (with_a_file,) = compare_live(contract, project).exposes
    assert with_a_file == without
    assert without.status == ERROR and REFUSED in without.detail
    assert not without.columns


@pytest.mark.parametrize("way", WAYS)
def test_every_command_says_what_verify_says(
    project: Path, outside: Path, monkeypatch: pytest.MonkeyPatch, way: Way
) -> None:
    contract = _contract(way(project, _write(outside), monkeypatch))
    expose = contract["exposes"][0]
    verify = _verify_local_file("loans", expose, "csv", project)["error"]
    provider = LocalValidationProvider({"base_dir": str(project)})
    assert REFUSED in verify
    assert provider.resource_refusal(expose) == verify
    (diff,) = compare_live(contract, project).exposes
    assert diff.detail == verify


def test_the_provider_refuses_by_itself(project: Path, outside: Path) -> None:
    """A caller that does not ask first gets the refusal, not the file."""
    expose = _contract(str(_write(outside)))["exposes"][0]
    provider = LocalValidationProvider({"base_dir": str(project)})
    with pytest.raises(Exception, match=REFUSED):
        provider.get_resource_schema(expose)
    (issue,) = provider.run_quality_checks(expose, [RULE])
    assert issue.severity == "error" and REFUSED in issue.message
    (missing,) = provider.validate_resource(expose, None).issues
    assert REFUSED in missing.message and "does not exist" not in missing.message


def test_nothing_looks_for_the_file_of_a_refused_output(
    project: Path, outside: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    contract = _contract(str(_write(outside)))
    expose = contract["exposes"][0]
    looked: List[str] = []
    for name in ("exists", "is_file", "stat"):
        real = getattr(Path, name)

        def spy(self: Path, *args: Any, _real: Any = real, **kwargs: Any) -> Any:
            if self.name == outside.name:
                looked.append(str(self))
            return _real(self, *args, **kwargs)

        monkeypatch.setattr(Path, name, spy)
    provider = LocalValidationProvider({"base_dir": str(project)})
    with pytest.raises(Exception, match=REFUSED):
        provider.get_resource_schema(expose)
    provider.run_quality_checks(expose, [RULE])
    compare_live(contract, project)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    _said(project, str(outside), use_cache=True)
    assert looked == []


def test_a_cached_schema_does_not_answer_for_a_refused_output(
    project: Path, outside: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    declared = str(_write(outside))
    monkeypatch.setenv(ALLOWED, str(outside.parent))
    for _ in range(2):
        assert any("branch" in m for m in _said(project, declared, use_cache=True))
    monkeypatch.delenv(ALLOWED)
    said = _said(project, declared, use_cache=True)
    assert any(REFUSED in m for m in said) and not any("branch" in m for m in said)


@pytest.mark.parametrize("command", ["test", "contract-validation"])
def test_the_commands_fail(
    project: Path, outside: Path, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    (project / "c.yaml").write_text(yaml.safe_dump(_contract(str(_write(outside)))))
    assert cli_main([command, "c.yaml"]) == 1
    said = "".join(capsys.readouterr().out.split())
    assert ALLOWED in said and "branch" not in said


# ── read as before ─────────────────────────────────────────────────────────


def _is_read(project: Path, path: str) -> None:
    said = _said(project, path)
    assert not [m for m in said if m.startswith("error") and "Schema" not in m], said
    assert any("branch" in m for m in said), "the file was read"
    (diff,) = compare_live(_contract(path), project).exposes
    assert [c.column for c in diff.columns if c.column == "branch"] == ["branch"]


def test_an_output_in_the_project_is_read(project: Path) -> None:
    _write(project / "out/loans.csv")
    _is_read(project, "out/loans.csv")
    _is_read(project, str(project / "out/loans.csv"))


@_LINKS
def test_a_link_that_stays_in_the_project_is_followed(project: Path) -> None:
    (project / "latest.csv").symlink_to(_write(project / "out/loans.csv"))
    _is_read(project, "latest.csv")


def test_an_output_of_the_workspace_is_read(tmp_path: Path, project: Path) -> None:
    (tmp_path / "fluid.workspace.yaml").write_text("{}\n")
    _write(tmp_path / "shared/loans.csv")
    _is_read(project, "../shared/loans.csv")


@pytest.mark.parametrize("way", WAYS)
def test_a_directory_the_operator_allows_is_read(
    project: Path, outside: Path, monkeypatch: pytest.MonkeyPatch, way: Way
) -> None:
    declared = way(project, _write(outside), monkeypatch)
    monkeypatch.setenv(ALLOWED, str(outside.parent))
    _is_read(project, declared)


@_LINKS
def test_a_contract_folder_reached_through_a_link_is_the_real_one(
    tmp_path: Path, project: Path
) -> None:
    (tmp_path / "fluid.workspace.yaml").write_text("{}\n")
    _write(tmp_path / "shared/loans.csv")
    links = tmp_path / "links/deep"
    links.mkdir(parents=True)
    (links / "project").symlink_to(project, target_is_directory=True)
    (project / "contract.fluid.yaml").write_text(yaml.safe_dump(_contract("../shared/loans.csv")))
    report = ContractValidator(
        contract_path=links / "project/contract.fluid.yaml",
        provider_name="local",
        track_history=False,
    ).validate()
    assert any("branch" in i.message for i in report.issues)


@_LINKS
def test_a_contract_file_that_is_a_link_is_the_real_one(tmp_path: Path, project: Path) -> None:
    _write(project / "out/loans.csv")
    (project / "contract.fluid.yaml").write_text(yaml.safe_dump(_contract("out/loans.csv")))
    link = tmp_path / "elsewhere/contract.fluid.yaml"
    link.parent.mkdir()
    link.symlink_to(project / "contract.fluid.yaml")
    report = ContractValidator(
        contract_path=link, provider_name="local", track_history=False
    ).validate()
    assert any("branch" in i.message for i in report.issues)


@pytest.mark.parametrize("declared", ["relative", "absolute"])
def test_a_bundle_reads_an_output_of_the_project_it_was_made_from(
    project: Path, capsys: pytest.CaptureFixture[str], declared: str
) -> None:
    file = _write(project / "out/loans.csv")
    contract = _contract(str(file) if declared == "absolute" else "out/loans.csv")
    (project / "contract.fluid.yaml").write_text(yaml.safe_dump(contract))
    bundle = "runtime/bundle.tgz"
    assert cli_main(["bundle", "contract.fluid.yaml", "--format", "tgz", "--out", bundle]) == 0
    capsys.readouterr()
    cli_main(["contract-validation", bundle])
    said = capsys.readouterr().out
    assert "branch" in said and ALLOWED not in said


def test_a_folder_named_like_a_home_is_a_folder_of_the_project(project: Path) -> None:
    _write(project / "~/loans.csv")
    provider = LocalValidationProvider({"base_dir": "."})
    schema = provider.get_resource_schema(_contract("~/loans.csv")["exposes"][0])
    assert schema is not None and [f.name for f in schema.fields] == ["loan_id", "branch"]


@pytest.mark.parametrize("path", ["out/none.csv", "s3://library/loans.csv"])
def test_a_file_that_is_not_there_is_reported_as_before(project: Path, path: str) -> None:
    said = _said(project, path)
    assert any(
        f"File '{path}' does not exist" in m or "none.csv' does not exist" in m for m in said
    )
    assert not [m for m in said if REFUSED in m]


def test_a_report_names_a_missing_file_as_the_contract_does(project: Path) -> None:
    """Not by the machine's path, which differs between a laptop and a CI runner."""
    (project / "contract.fluid.yaml").write_text(yaml.safe_dump(_contract("out/none.csv")))
    report = ContractValidator(
        contract_path=Path("contract.fluid.yaml"), provider_name="local", track_history=False
    ).validate()
    said = [i.message for i in report.issues]
    assert any("File 'out/none.csv' does not exist" in m for m in said), said
    assert str(project) not in " ".join(said)


@pytest.mark.parametrize(
    ("location", "within", "words"),
    [
        ("/elsewhere/loans.csv", ["/project"], REFUSED),
        ("/elsewhere/loans.csv", [None], "its directory is not one an output may be read from"),
        ("a\0b.csv", ["/project"], "which cannot be read as a path"),
    ],
    ids=["elsewhere", "no-root", "no-path"],
)
def test_verify_keeps_its_words(
    monkeypatch: pytest.MonkeyPatch, location: str, within: List[Optional[str]], words: str
) -> None:
    monkeypatch.delenv(ALLOWED, raising=False)
    _file, problem = _checked_output(location, "loans.csv", within)
    assert problem is not None and words in problem["error"]
