# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid apply --mode create-only`` writes no file over one that exists.

The mode promises to fail when the target exists. A local Iceberg table kept that promise; a
CSV or Parquet file was overwritten, with exit code 0.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

pytest.importorskip("duckdb")

from fluid_build.cli import main  # noqa: E402

pytestmark = pytest.mark.unit


def _contract(*names: str) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "example.garden_v1",
        "name": "Garden",
        "metadata": {
            "layer": "Gold",
            "productType": "ADP",
            "owner": {"team": "garden", "email": "garden@example.com"},
        },
        "builds": [
            {
                "id": f"make_{name}",
                "pattern": "embedded-logic",
                "engine": "sql",
                "properties": {"sql": "SELECT 1 AS bed"},
                "outputs": [name],
            }
            for name in names
        ],
        "exposes": [
            {
                "exposeId": name,
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "csv",
                    "location": {"path": f"out/{name}.csv"},
                },
                "contract": {"schema": [{"name": "bed", "type": "integer"}]},
            }
            for name in names
        ],
    }


@pytest.fixture
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _write(contract: Dict[str, Any]) -> str:
    Path("contract.fluid.yaml").write_text(yaml.safe_dump(contract), encoding="utf-8")
    return "contract.fluid.yaml"


def _apply(target: str, *more: str) -> int:
    return main(["apply", target, "--env", "dev", "--yes", *more])


def _files(folder: Path) -> List[str]:
    return sorted(p.name for p in (folder / "out").glob("*")) if (folder / "out").is_dir() else []


def test_the_first_run_writes_and_the_second_is_refused(folder: Path, capsys, caplog) -> None:
    contract = _write(_contract("beds"))
    assert _apply(contract, "--mode", "create-only") == 0
    target = folder / "out" / "beds.csv"
    assert target.is_file()
    target.write_text("bed\n7\n", encoding="utf-8")

    capsys.readouterr()
    assert _apply(contract, "--mode", "create-only") == 1

    assert target.read_text(encoding="utf-8") == "bed\n7\n"
    got = capsys.readouterr()
    # Without white space: a console breaks a long path at its width.
    said = "".join((got.out + got.err + caplog.text).replace("│", "").split())
    assert "beds.csv" in said and "create-only" in said


def test_one_existing_target_of_two_stops_both(folder: Path) -> None:
    contract = _write(_contract("beds", "paths"))
    (folder / "out").mkdir()
    (folder / "out" / "paths.csv").write_text("bed\n7\n", encoding="utf-8")

    assert _apply(contract, "--mode", "create-only") == 1

    assert _files(folder) == ["paths.csv"]
    assert (folder / "out" / "paths.csv").read_text(encoding="utf-8") == "bed\n7\n"


def test_amend_still_writes_over_the_file(folder: Path) -> None:
    contract = _write(_contract("beds"))
    (folder / "out").mkdir()
    (folder / "out" / "beds.csv").write_text("bed\n7\n", encoding="utf-8")

    assert _apply(contract, "--mode", "amend") == 0

    assert (folder / "out" / "beds.csv").read_text(encoding="utf-8").split() == ["bed", "1"]


def test_a_dry_run_writes_nothing(folder: Path) -> None:
    contract = _write(_contract("beds"))
    assert _apply(contract, "--mode", "create-only", "--dry-run") == 0
    assert _files(folder) == []


def test_a_saved_plan_is_refused_too(folder: Path) -> None:
    contract = _write(_contract("beds"))
    planned = ["plan", contract, "--env", "dev", "--mode", "create-only", "--out", "plan.json"]
    assert main(planned) == 0
    assert _apply("plan.json", "--mode", "create-only") == 0
    target = folder / "out" / "beds.csv"
    target.write_text("bed\n7\n", encoding="utf-8")

    assert _apply("plan.json", "--mode", "create-only") == 1

    assert target.read_text(encoding="utf-8") == "bed\n7\n"


class TestTheProviderAsksBeforeAnyAction:
    @pytest.fixture
    def provider(self, folder: Path) -> Any:
        from fluid_build.providers.local.local import LocalProvider

        return LocalProvider(project="t", region="local", anchor_dir=folder)

    def test_every_existing_target_is_named(self, folder: Path, provider: Any) -> None:
        from fluid_build.providers.local.planner import LocalPlanError

        contract = _contract("beds", "paths", "ponds")
        (folder / "out").mkdir()
        (folder / "out" / "beds.csv").write_text("x", encoding="utf-8")
        # A link whose target is gone is there too: the write would go through it.
        (folder / "out" / "ponds.csv").symlink_to(folder / "out" / "gone.csv")

        with pytest.raises(LocalPlanError) as refused:
            provider.apply(
                actions=provider.plan(contract, mode="create-only"), plan={"contract": contract}
            )

        assert refused.value.code == "local_target_exists"
        assert refused.value.extras == {"exposeIds": ["beds", "ponds"]}
        assert _files(folder) == ["beds.csv", "ponds.csv"]

    def test_only_a_create_only_plan_carries_the_field(self, provider: Any) -> None:
        contract = _contract("beds")
        for mode in (None, "amend", "replace"):
            for action in provider.plan(contract, mode=mode):
                assert "create_only" not in action["payload"]
        written = [
            a["payload"]["create_only"]
            for a in provider.plan(contract, mode="create-only")
            if a["op"] == "materialize"
        ]
        assert written == [True]

    def test_a_path_outside_the_folders_is_refused_as_that(self, tmp_path, provider: Any) -> None:
        from fluid_build.providers._duckdb_sandbox import DuckDBSandboxError

        contract = _contract("beds")
        contract["exposes"][0]["binding"]["location"]["path"] = "/etc/hosts"
        with pytest.raises(DuckDBSandboxError):
            provider.apply(
                actions=provider.plan(contract, mode="create-only"), plan={"contract": contract}
            )
