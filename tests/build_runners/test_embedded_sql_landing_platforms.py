# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""An inline-SQL build on the local engine lands only what it can write.

``fluid apply --mode amend-and-build`` with an expose on a platform this path has no landing
for (``kubernetes``, ``kafka``, ``other``) wrote ``location.path`` as a local file and
exited 0. It is refused before the SQL runs. What landed where the contract says still does.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

from fluid_build.build_runners._embedded_sql_io import (
    ConsumesResolutionError,
    EmbeddedSqlLandingError,
    object_store_landing,
    refuse_unlandable_first_expose,
)
from fluid_build.cli import main

pytestmark = pytest.mark.unit

BUILD_MODES = ["amend-and-build", "replace-and-build"]
UNSERVED = ["kubernetes", "kafka", "confluent", "postgres", "other", "kuberntes"]


def _contract(platform: Any, *, mode_build: str = "embedded-logic") -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "silver.library.loans_v1",
        "name": "Library loans",
        "domain": "library",
        "metadata": {"layer": "Silver", "owner": {"team": "library"}},
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {
                    "platform": platform,
                    "format": "csv",
                    "location": {"path": "out/loans.csv"},
                },
                "contract": {"schema": [{"name": "loan_id", "type": "string"}]},
            }
        ],
        "builds": [
            {
                "id": "make_loans",
                "pattern": mode_build,
                "engine": "sql",
                "properties": {"sql": "select 'a' as loan_id"},
                "execution": {"runtime": {"platform": "local"}},
                "outputs": ["loans"],
            }
        ],
    }


def _apply(tmp_path: Path, contract: Dict[str, Any], mode: str, *flags: str) -> int:
    path = tmp_path / "loans.fluid.yaml"
    path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    return main(["apply", str(path), "--mode", mode, "--yes", *flags])


@pytest.fixture(autouse=True)
def _project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FLUID_PROVIDER", raising=False)


@pytest.mark.parametrize("mode", BUILD_MODES)
@pytest.mark.parametrize("flags", [(), ("--dry-run",)], ids=["run", "dry-run"])
def test_apply_refuses_it_and_writes_nothing(tmp_path, capsys, mode, flags):
    pytest.importorskip("duckdb")
    allow = ("--allow-data-loss",) if mode.startswith("replace") else ()
    assert _apply(tmp_path, _contract("kubernetes"), mode, *allow, *flags) != 0
    shown = capsys.readouterr()
    assert "cannot land a kubernetes binding" in " ".join((shown.out + shown.err).split())
    assert not (tmp_path / "out").exists()


def test_a_local_expose_is_still_written(tmp_path):
    pytest.importorskip("duckdb")
    assert _apply(tmp_path, _contract("local"), "amend-and-build") == 0
    assert (tmp_path / "out" / "loans.csv").exists()


def _lands(platform: Any, **location: Any) -> str:
    """Where the build would land the expose: ``local``, an ``s3://`` URI, or ``refused``."""
    contract = _contract(platform)
    contract["exposes"][0]["binding"]["location"] = location
    try:
        landing = object_store_landing(contract, contract["builds"][0])
    except EmbeddedSqlLandingError:
        return "refused"
    return "local" if landing is None else "s3"


BUCKET = {"bucket": "library-shelves", "path": "loans", "region": "eu-west-1"}


@pytest.mark.parametrize(
    ("platform", "local_path", "with_bucket", "s3_path"),
    [
        (None, "local", "local", "s3"),
        ("", "local", "local", "s3"),
        ("local", "local", "local", "s3"),
        (" Local ", "local", "local", "s3"),
        ("duckdb", "local", "local", "s3"),
        ("aws", "local", "s3", "s3"),
        ("AWS", "local", "s3", "s3"),
        ("s3", "local", "s3", "s3"),
        ("glue", "local", "s3", "s3"),
        ("athena", "local", "s3", "s3"),
        ("redshift", "local", "s3", "s3"),
        ("pgvector", "local", "local", "s3"),
        *[(platform, "refused", "refused", "s3") for platform in UNSERVED],
        *[
            (p, "refused", "refused", "refused")
            for p in ("gcp", "azure", "snowflake", "databricks")
        ],
    ],
)
def test_where_each_platform_lands(platform, local_path, with_bucket, s3_path):
    assert _lands(platform, path="out/loans.csv") == local_path
    assert _lands(platform, **BUCKET) == with_bucket
    assert _lands(platform, path="s3://library-shelves/loans/", region="eu-west-1") == s3_path


@pytest.mark.parametrize("platform", UNSERVED)
def test_the_refusal_names_the_expose_the_platform_and_what_to_do(platform):
    contract = _contract(platform)
    build = contract["builds"][0]
    for refuse in (object_store_landing, refuse_unlandable_first_expose):
        with pytest.raises(EmbeddedSqlLandingError) as refused:
            refuse(contract, build)
        assert f"expose loans: the embedded-SQL path cannot land a {platform} binding" in (
            refused.value.what
        )
        assert "Bind the expose as local" in refused.value.fix
        assert f"To write to {platform}, use an engine that can" in refused.value.fix
        assert "dbt" not in refused.value.fix


class TestATemplatedPlatform:
    """The contract this path judges still holds its ``{{ env.* }}`` templates."""

    def test_it_is_judged_by_its_value(self, monkeypatch):
        contract = _contract("{{ env.LOANS_PLATFORM }}")
        monkeypatch.setenv("LOANS_PLATFORM", "local")
        assert object_store_landing(contract, contract["builds"][0]) is None
        monkeypatch.setenv("LOANS_PLATFORM", "kubernetes")
        with pytest.raises(EmbeddedSqlLandingError, match="cannot land a kubernetes binding"):
            object_store_landing(contract, contract["builds"][0])

    def test_aws_lands_in_its_bucket(self, monkeypatch):
        contract = _contract("{{ env.LOANS_PLATFORM }}")
        contract["exposes"][0]["binding"]["location"]["bucket"] = "library-shelves"
        monkeypatch.setenv("LOANS_PLATFORM", "aws")
        landing = object_store_landing(contract, contract["builds"][0])
        assert landing is not None and "s3://library-shelves/" in str(landing)

    @pytest.mark.parametrize("platform", ["aws", "{{ env.LOANS_PLATFORM }}", "glue"])
    def test_a_partitioned_table_is_refused_however_aws_is_written(self, monkeypatch, platform):
        monkeypatch.setenv("LOANS_PLATFORM", "aws")
        contract = _contract(platform)
        contract["exposes"][0]["binding"].update(
            format="parquet",
            location={
                **BUCKET,
                "database": "library",
                "table": "loans",
                "partitionBy": ["loan_id"],
            },
        )
        with pytest.raises(EmbeddedSqlLandingError, match="partitioned by"):
            object_store_landing(contract, contract["builds"][0])

    def test_an_unset_variable_is_named(self, monkeypatch):
        monkeypatch.delenv("LOANS_PLATFORM", raising=False)
        contract = _contract("{{ env.LOANS_PLATFORM }}")
        with pytest.raises(ConsumesResolutionError, match="binding.platform needs LOANS_PLATFORM"):
            object_store_landing(contract, contract["builds"][0])
