# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid test`` reads a local file's schema from the file it names, never from another's.

The schema cache (``~/.fluid/cache``, an hour, shared by every project on a machine) keyed a
local file by the path as written in the contract. Two projects that bind the same relative file
name within the hour read each other's cached columns, so ``fluid test`` reported a missing field,
or passed against columns the file does not have; a file that was rewritten kept its old schema
for the hour. A local file is keyed by the file it resolves to, with its size, inode and times,
and a binding that no single file answers is read each time.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import MagicMock

import pytest
import yaml

duckdb = pytest.importorskip("duckdb")

from fluid_build.cli import main as cli_main  # noqa: E402
from fluid_build.cli.contract_validation import ContractValidator  # noqa: E402
from fluid_build.providers.local_validation import LocalValidationProvider  # noqa: E402

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(os.name == "nt", reason="the home folder comes from HOME on POSIX"),
]


def _write_data(directory: Path, columns: List[str], name: str = "data.parquet") -> Path:
    """One row of text, one column per name, as the parquet file ``directory/name``."""
    con = duckdb.connect()
    con.execute("CREATE TABLE t (" + ", ".join(f'"{c}" VARCHAR' for c in columns) + ")")
    con.execute("INSERT INTO t VALUES (" + ", ".join("'x'" for _ in columns) + ")")
    target = directory / name
    target.parent.mkdir(parents=True, exist_ok=True)
    con.execute(f"COPY t TO '{target.as_posix()}' (FORMAT PARQUET)")
    con.close()
    return target


def _contract(columns: List[str], path: str = "data.parquet") -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "gym.visits",
        "name": "Visits",
        "metadata": {"owner": {"team": "gym-data"}},
        "exposes": [
            {
                "exposeId": "visits",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "parquet",
                    "location": {"path": path},
                },
                "contract": {"schema": [{"name": c, "type": "string"} for c in columns]},
            }
        ],
    }


def _project(directory: Path, columns: List[str]) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    _write_data(directory, columns)
    (directory / "contract.fluid.yaml").write_text(
        yaml.safe_dump(_contract(columns)), encoding="utf-8"
    )
    return directory


def _fluid_test(
    project: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> List[Dict[str, Any]]:
    """The checks of ``fluid test --cache`` run in ``project``, through the real command."""
    monkeypatch.chdir(project)
    capsys.readouterr()
    try:
        code = cli_main(["test", "contract.fluid.yaml", "--output", "json", "--cache"])
    except SystemExit as stopped:
        code = stopped.code
    document = json.loads(capsys.readouterr().out)
    checks = list(document["checks"])
    assert code in (0, None), [c.get("message") for c in checks if not c.get("passed")]
    return checks


@pytest.fixture
def shared_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """One home folder for every project of a test: the schema cache is under it."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    return home


def test_two_projects_with_one_relative_file_name_each_see_their_own_schema(
    tmp_path: Path,
    shared_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    first = _project(tmp_path / "rooms", ["room_id", "booked_on"])
    second = _project(tmp_path / "readings", ["site_id", "reading"])

    assert all(c["passed"] for c in _fluid_test(first, monkeypatch, capsys))
    assert all(c["passed"] for c in _fluid_test(second, monkeypatch, capsys))


def test_a_rewritten_file_is_read_again_within_the_hour(
    tmp_path: Path,
    shared_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    project = _project(tmp_path / "rooms", ["room_id", "booked_on"])
    assert all(c["passed"] for c in _fluid_test(project, monkeypatch, capsys))

    _write_data(project, ["room_id", "capacity", "floor"])
    (project / "contract.fluid.yaml").write_text(
        yaml.safe_dump(_contract(["room_id", "capacity", "floor"])), encoding="utf-8"
    )

    assert all(c["passed"] for c in _fluid_test(project, monkeypatch, capsys))


def test_a_file_that_did_not_change_is_still_read_from_the_cache(
    tmp_path: Path,
    shared_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """The guard that the key still lets a second run reuse what the first read: it adds no
    entry to the cache."""
    project = _project(tmp_path / "rooms", ["room_id", "booked_on"])
    cache = shared_home / ".fluid" / "cache"

    _fluid_test(project, monkeypatch, capsys)
    first_run = sorted(p.name for p in cache.glob("*.json"))
    _fluid_test(project, monkeypatch, capsys)

    assert first_run, "the first run cached nothing"
    assert sorted(p.name for p in cache.glob("*.json")) == first_run


# -- the key itself ---------------------------------------------------------------------------


def _validator(directory: Path) -> ContractValidator:
    validator = ContractValidator(directory / "contract.fluid.yaml", use_cache=False)
    validator.provider_name = "local"
    validator.validation_provider = LocalValidationProvider({"base_dir": str(directory)})
    return validator


def _key(directory: Path, path: str = "data.parquet"):
    expose = _contract(["a"], path)["exposes"][0]
    return _validator(directory)._resource_cache_key(expose, "visits")


def test_the_key_of_a_local_file_is_the_file_it_resolves_to(tmp_path: Path) -> None:
    one = tmp_path / "one"
    two = tmp_path / "two"
    target = _write_data(one, ["a"])
    _write_data(two, ["a"])

    assert _key(one) != _key(two)
    assert str(target.resolve()) in _key(one)


def test_the_key_of_an_unchanged_file_is_stable_and_a_rewrite_changes_it(tmp_path: Path) -> None:
    target = _write_data(tmp_path, ["a", "b"])
    before = _key(tmp_path)

    assert _key(tmp_path) == before

    _write_data(tmp_path, ["a", "b", "c"])
    after = _key(tmp_path)
    assert after != before

    stamp = target.stat()
    os.utime(target, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 1_000_000_000))
    assert _key(tmp_path) != after


def test_a_replaced_file_of_the_same_size_and_time_is_another_file(tmp_path: Path) -> None:
    """``cp -p``, ``rsync -t`` and ``tar`` restore the modification time, and a coarse file system
    keeps one for a second or two: size and time alone would call the replacement unchanged."""
    target = _write_data(tmp_path, ["room_id", "booked_on"])
    before = _key(tmp_path)
    stamp = target.stat()
    other = _write_data(tmp_path, ["site_id", "booked_at"], name="other.parquet")
    assert other.stat().st_size == stamp.st_size, "the two files must differ only in their columns"
    os.utime(other, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    os.replace(other, target)

    assert target.stat().st_size == stamp.st_size
    assert target.stat().st_mtime_ns == stamp.st_mtime_ns
    assert _key(tmp_path) != before


def test_a_file_written_in_place_with_its_time_restored_is_another_key(tmp_path: Path) -> None:
    """The same file, the same size and the restored modification time: only the change time,
    which no ``utime`` sets, says the bytes were written again."""
    target = _write_data(tmp_path, ["room_id", "booked_on"])
    other = _write_data(tmp_path, ["site_id", "booked_at"], name="other.parquet")
    stamp = target.stat()
    assert other.stat().st_size == stamp.st_size, "the two files must differ only in their columns"
    before = _key(tmp_path)

    time.sleep(0.05)  # a file system may keep one change time for a few milliseconds
    with open(target, "r+b") as handle:
        handle.write(other.read_bytes())
    os.utime(target, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))

    assert target.stat().st_ino == stamp.st_ino
    assert target.stat().st_size == stamp.st_size
    assert target.stat().st_mtime_ns == stamp.st_mtime_ns
    assert _key(tmp_path) != before


@pytest.mark.parametrize(
    "path",
    ["missing.parquet", "parts/*.parquet", "parts"],
    ids=["no such file", "a pattern", "a folder"],
)
def test_a_binding_that_no_single_file_answers_is_not_cached(tmp_path: Path, path: str) -> None:
    _write_data(tmp_path / "parts", ["a"], name="one.parquet")

    assert _key(tmp_path, path) is None


def test_the_path_a_binding_names_under_location_properties_is_resolved_too(
    tmp_path: Path,
) -> None:
    one = tmp_path / "one"
    two = tmp_path / "two"
    _write_data(one, ["a"])
    _write_data(two, ["a"])
    expose = _contract(["a"])["exposes"][0]
    expose["binding"]["location"] = {"properties": {"path": "data.parquet"}}

    assert _validator(one)._resource_cache_key(expose, "visits") != _validator(
        two
    )._resource_cache_key(expose, "visits")


def test_a_provider_that_resolves_no_path_is_not_cached(tmp_path: Path) -> None:
    validator = _validator(tmp_path)
    validator.validation_provider = object()

    assert validator._resource_cache_key(_contract(["a"])["exposes"][0], "visits") is None


def test_a_remote_key_is_unchanged() -> None:
    validator = ContractValidator(Path("c.yaml"), use_cache=False)
    validator.provider_name = "snowflake"
    expose = {
        "exposeId": "t",
        "binding": {
            "platform": "snowflake",
            "location": {"database": "FLUID_TEST", "schema": "FORGE", "table": "ORDERS"},
        },
    }

    assert validator._resource_cache_key(expose, "t") == "snowflake:FLUID_TEST.FORGE.ORDERS"


def test_a_relative_base_directory_does_not_make_two_projects_one_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real command hands the provider ``.``: two projects of the same file name, size and
    modification time must still differ."""
    keys = []
    for name in ("one", "two"):
        project = tmp_path / name
        target = _write_data(project, ["a"])
        os.utime(target, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
        monkeypatch.chdir(project)
        keys.append(_validator(Path("."))._resource_cache_key(_contract(["a"])["exposes"][0], "v"))

    assert keys[0] != keys[1]


def test_an_environment_variable_the_path_needs_but_is_not_set_is_no_key_and_no_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The key is never the reason a validation fails: the provider reports what it cannot read,
    as it did before."""
    monkeypatch.delenv("FLUID_TEST_UNSET_DATA_DIR", raising=False)

    assert _key(tmp_path, "{{ env.FLUID_TEST_UNSET_DATA_DIR }}/data.parquet") is None


def test_a_binding_with_no_key_is_neither_read_from_nor_written_to_the_cache(
    tmp_path: Path,
) -> None:
    """A schema read for a binding that no single file answers must not be stored under a key
    that every such binding would share."""
    from fluid_build.providers.validation_cache import ValidationCache
    from fluid_build.providers.validation_provider import FieldSchema, ResourceSchema, ResourceType

    provider = MagicMock()
    provider._resolve_path.return_value = str(tmp_path / "parts" / "*.parquet")
    provider.get_resource_schema.return_value = ResourceSchema(
        resource_type=ResourceType.TABLE,
        fully_qualified_name="parts",
        fields=[FieldSchema("a", "STRING", "NULLABLE")],
    )
    provider.validate_resource.return_value = MagicMock(issues=[], success=True)
    validator = ContractValidator(tmp_path / "contract.fluid.yaml", use_cache=False)
    validator.provider_name = "local"
    validator.validation_provider = provider
    validator.cache = ValidationCache(cache_dir=tmp_path / "cache")
    expose = _contract(["a"], "parts/*.parquet")["exposes"][0]

    validator._validate_generic_resource(expose, "exposes[0]")
    validator._validate_generic_resource(expose, "exposes[0]")

    assert list((tmp_path / "cache").glob("*.json")) == []
    assert provider.get_resource_schema.call_count == 2
