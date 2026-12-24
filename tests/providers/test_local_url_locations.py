# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The local provider writes no file at a location that is a URL.

An expose on platform ``local`` at ``s3://bucket/out/loans.csv`` was written to the folder
``./s3:/bucket/out``, and ``fluid apply`` reported "Data product deployed successfully". It is
refused before anything is written. ``--mode amend-and-build`` keeps writing the object:
``tests/build_runners`` covers that writer.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

from fluid_build.cli import build_parser
from fluid_build.cli.apply import run as apply_run
from fluid_build.cli.plan import run as plan_run
from fluid_build.providers.local.local import LocalProvider
from fluid_build.providers.local.planner import LocalPlanError, url_file_writes, validate_plan
from fluid_build.util.binding_paths import local_provider_landing

LOG = logging.getLogger("test.local_url_locations")


def _contract(path: str, **expose: Any) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.loans",
        "name": "Loans",
        "builds": [
            {
                "id": "loans",
                "pattern": "embedded-logic",
                "engine": "sql",
                "properties": {"sql": "SELECT 1 AS a"},
                "outputs": ["loans"],
            }
        ],
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {"platform": "local", "format": "csv", "location": {"path": path}},
                "contract": {"schema": [{"name": "a", "type": "integer"}]},
                **expose,
            }
        ],
    }


@pytest.fixture
def provider(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> LocalProvider:
    monkeypatch.chdir(tmp_path)
    return LocalProvider(project="t", region="local", anchor_dir=tmp_path)


def _left(folder: Path) -> List[str]:
    return sorted(str(p.relative_to(folder)) for p in folder.rglob("*"))


@pytest.mark.parametrize("scheme", ["s3", "S3", "gs", "abfss", "https"])
def test_a_url_location_is_refused_before_anything_is_written(
    provider: LocalProvider, tmp_path: Path, scheme: str
) -> None:
    contract = _contract(f"{scheme}://shelf/out/loans.csv")
    with pytest.raises(LocalPlanError) as refused:
        provider.apply(actions=provider.plan(contract), plan={"contract": contract})
    assert refused.value.code == "local_object_store_unsupported"
    assert "shelf/out/loans.csv" in str(refused.value)
    assert ("amend-and-build" in str(refused.value.fix)) is (scheme.lower() == "s3")
    assert _left(tmp_path) == []


@pytest.mark.parametrize("fmt", ["csv", "parquet"])
@pytest.mark.parametrize("path", ["gs://shelf/out/loans", " gs://shelf/out/loans", " s3://shelf/a"])
def test_a_contract_applied_without_a_plan_is_refused_too(
    provider: LocalProvider, tmp_path: Path, fmt: str, path: str
) -> None:
    """The ``.parquet`` suffix rule folded ``gs://`` to ``gs:/``, which read as a local path."""
    contract = _contract(path)
    contract["exposes"][0]["binding"]["format"] = fmt
    with pytest.raises(LocalPlanError) as refused:
        provider.apply(plan={"contract": contract})
    assert refused.value.code == "local_object_store_unsupported"
    assert _left(tmp_path) == []


def test_a_parquet_output_at_s3_goes_to_the_bucket(
    provider: LocalProvider, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: List[Any] = []
    monkeypatch.setattr(provider, "_attach_object_stores", lambda *_a: None)
    monkeypatch.setattr(
        provider, "_copy_relation_to_uri", lambda _con, _rel, uri, fmt: sent.append((uri, fmt))
    )
    contract = _contract("S3://shelf/out/loans")
    contract["exposes"][0]["binding"]["format"] = "parquet"
    result = provider.apply(plan={"contract": contract})
    assert result["failed"] == 0, result
    assert sent == [("s3://shelf/out/loans", "parquet")]  # as declared: where verify reads it
    assert not [name for name in _left(tmp_path) if name.lower().startswith("s3:")]


@pytest.mark.parametrize(
    ("path", "landed"),
    [
        ("s3://shelf/out/loans", "s3://shelf/out/loans"),
        ("s3://shelf/loans.csv", "s3://shelf/loans.csv"),
        ("out/loans.csv", str(Path("out/loans.parquet"))),
    ],
)
def test_the_parquet_suffix_rule_leaves_a_url_as_declared(path: str, landed: str) -> None:
    assert local_provider_landing(path, "parquet") == (landed, "parquet")


@pytest.mark.parametrize("mark", ["?X-Amz-Signature=", ";sig=", "#"])
def test_the_message_shows_no_signature_or_password(provider: LocalProvider, mark: str) -> None:
    url = f"https://reader:hunter2?secret@shelf.test/loans.csv{mark}abcdef0123456789"
    payload = {"path": f" {url}", "source_table": "t"}
    action = {"op": "materialize", "resource_id": "loans", "payload": payload}
    with pytest.raises(LocalPlanError) as refused:
        provider.apply(actions=[action])
    unsourced = provider.apply(actions=[{"op": "copy", "dst": url}])["results"][0]["error"]
    _, problems = validate_plan([action], LOG)
    assert problems == ["loans: the local provider cannot write https://shelf.test/loans.csv"]
    for text in (str(refused.value), unsourced):
        assert "shelf.test/loans.csv" in text
        for secret in ("hunter2", "secret", "abcdef0123456789"):
            assert secret not in text


@pytest.mark.parametrize(
    "location", ["s3://shelf", "s3://shelf/out/", " s3://shelf/a.csv", "s3:///a"]
)
def test_a_sql_output_must_name_an_s3_object(
    provider: LocalProvider, tmp_path: Path, location: str
) -> None:
    with pytest.raises(LocalPlanError) as refused:
        provider.apply(actions=[{"op": "sql", "sql": "SELECT 1 AS a", "outputs": [location]}])
    assert "name the object" in refused.value.fix
    assert _left(tmp_path) == []


def test_the_plan_of_the_provider_reports_it(provider: LocalProvider) -> None:
    valid, problems = validate_plan(provider.plan(_contract("s3://shelf/out/loans.csv")), LOG)
    assert not valid
    assert problems == ["loans: the local provider cannot write s3://shelf/out/loans.csv"]


@pytest.mark.parametrize("path", ["out/loans.csv", "out/s3/loans.csv", "out/a:b.csv"])
def test_a_local_path_is_written(provider: LocalProvider, tmp_path: Path, path: str) -> None:
    contract = _contract(path)
    result = provider.apply(actions=provider.plan(contract), plan={"contract": contract})
    assert result["failed"] == 0, result
    assert (tmp_path / path).read_text("utf-8") == "a\n1\n"


def test_an_expose_a_build_runner_lands_is_skipped_and_leaves_no_folder(
    provider: LocalProvider, tmp_path: Path
) -> None:
    action = {"op": "materialize", "path": "s3://shelf/out/loans.csv", "landed_by": ["ingest"]}
    result = provider.apply(actions=[action])
    assert (result["applied"], result["failed"]) == (0, 0)
    assert result["results"][0]["dst"] == "s3://shelf/out/loans.csv"
    assert {name.split("/")[0] for name in _left(tmp_path)} == {"runtime"}  # the run's own log


def test_which_steps_write_a_file_at_a_url() -> None:
    s3, gs = "s3://shelf/a.csv", "gs://shelf/a.csv"
    assert (
        url_file_writes(
            [
                {"op": "sql", "sql": "SELECT 1", "outputs": [{"path": s3, "format": "csv"}, s3]},
                {"op": "load_data", "path": s3},
                {"op": "copy", "src": s3, "dst": "a.csv"},
                {"op": "materialize", "path": s3, "landed_by": ["ingest"]},
                {"op": "noop", "path": s3},
            ]
        )
        == []
    )
    assert url_file_writes(
        [
            {"op": "sql", "sql": "SELECT 1", "outputs": gs},
            {"op": "copy", "src": "a.csv", "dst": s3},
            {
                "op": "materialize",
                "resource_id": "loans",
                "payload": {"path": s3, "source_table": "t", "landed_by": ["ingest"]},
            },
        ]
    ) == [("action_0", gs), ("action_1", s3), ("loans", s3)]


class TestPlanAndDryRunSayWhatTheApplyRefuses:
    """``fluid plan`` and ``fluid apply --dry-run`` go on, and warn of what the apply refuses."""

    def _run(self, folder: Path, path: str, *argv: str) -> int:
        contract = {
            **_contract(path),
            "domain": "library",
            "metadata": {"layer": "Bronze", "owner": {"team": "library-team"}},
        }
        (folder / "contract.fluid.yaml").write_text(yaml.safe_dump(contract), "utf-8")
        command = {"plan": plan_run, "apply": apply_run}[argv[0]]
        return command(build_parser().parse_args([*argv]), LOG)

    @pytest.fixture(autouse=True)
    def _in_a_project(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        for name in ("FLUID_ENV", "FLUID_PROVIDER"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.chdir(tmp_path)

    PLAN = ("plan", "contract.fluid.yaml", "--out", "plan.json")
    DRY_RUN = ("apply", "contract.fluid.yaml", "--dry-run", "--yes")

    @pytest.mark.parametrize("argv", [PLAN, DRY_RUN], ids=["plan", "dry-run"])
    def test_a_url_location_is_named(
        self, tmp_path: Path, capsys: pytest.CaptureFixture, argv: Any
    ) -> None:
        assert self._run(tmp_path, "s3://shelf/out/loans.csv", *argv) == 0

        said = " ".join(capsys.readouterr().out.split())
        assert said.count("Warning: `fluid apply` will refuse") == 1
        assert "s3://shelf/out/loans.csv" in said
        assert "--mode amend-and-build" in said
        assert not [p for p in _left(tmp_path) if p.startswith("s3:")]

    @pytest.mark.parametrize("argv", [PLAN, DRY_RUN], ids=["plan", "dry-run"])
    def test_a_local_path_is_not(
        self, tmp_path: Path, capsys: pytest.CaptureFixture, argv: Any
    ) -> None:
        assert self._run(tmp_path, "out/loans.csv", *argv) == 0
        assert "will refuse" not in capsys.readouterr().out

    def test_a_plan_for_the_mode_that_writes_there_is_not(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        argv = (*self.PLAN, "--mode", "amend-and-build")
        assert self._run(tmp_path, "s3://shelf/out/loans.csv", *argv) == 0
        assert "will refuse" not in capsys.readouterr().out
