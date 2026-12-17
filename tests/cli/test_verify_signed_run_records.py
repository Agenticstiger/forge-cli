# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid verify`` reads a run record from the contract folder only if this machine signed it
for the product and build whose folder holds it.

A record that is unsigned, edited, renamed, or copied from another product's or build's folder
is not used: the check reads as not checkable, never as passed. A check that needs the latest
run is not checkable while such a record is newer than the newest one this machine signed; the
masking check, whose record vouches for a file's exact bytes, still finds an older signed one.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict

import pytest

from fluid_build.build_runners._state import FileStateStore
from fluid_build.cli._acquisition_stage_ext import (
    latest_run_record,
    verify_acquisition,
)
from fluid_build.cli._transformation_stage_ext import verify_transformation
from fluid_build.cli._verify_athena import _landed_rows
from fluid_build.cli._verify_bigquery import _loaded_into
from fluid_build.cli._verify_masking import LandedFile, apply_run_record
from fluid_build.cli._verify_reconcile_lineage import _observed_streams_for_build
from fluid_build.providers.local import iceberg_publish as publish_mod
from fluid_build.util import record_trust
from tests._signed_run_records import write_signed, write_unsigned

pytestmark = pytest.mark.unit

PRODUCT, BUILD = "garden.beds", "sow"
OTHER_PRODUCT, OTHER_BUILD = "garden.herbs", "plant"
OLD, NEW = "0101M30000000000A1", "0101M30000000000A9"  # run ids sort by time
LOCATION = "s3://garden/beds"
TABLE = "garden.beds.seedlings"


def _acquisition_record(run_id: str, rows: int) -> Dict[str, Any]:
    return {
        "run_id": run_id,
        "state": "succeeded",
        "records_total": rows,
        "dlq_records": 0,
        "streams": [{"name": "seedlings", "records": rows}],
        "facets": {
            "engine": "duckdb",
            "landed": {
                "mode": "full_refresh",
                "rows_from": "write",
                "destinations": {"seedlings": f"{LOCATION}/part.parquet"},
            },
            "bigquery_load": {"table": TABLE, "rows": rows},
        },
    }


def _acquisition_contract() -> Dict[str, Any]:
    return {
        "id": PRODUCT,
        "builds": [
            {"id": BUILD, "pattern": "acquisition", "engine": "duckdb", "outputs": ["seedlings"]}
        ],
        "exposes": [{"exposeId": "seedlings"}],
    }


def _dbt_contract() -> Dict[str, Any]:
    return {
        "id": PRODUCT,
        "builds": [{"id": BUILD, "pattern": "embedded-logic", "engine": "dbt"}],
    }


def _copy_signed(source: Path, workdir: Path, product_id: str, build_id: str) -> Path:
    """Put a copy of the signed record at ``source`` in another folder, signed again with this
    machine's key, as a record copied from a folder of the same machine reads."""
    record = json.loads(source.read_text(encoding="utf-8"))
    return write_unsigned(workdir, product_id, build_id, record_trust.sign(record))


# ── the chokepoint ───────────────────────────────────────────────────────


def test_the_state_store_binds_and_signs_each_record_it_keeps(tmp_path: Path) -> None:
    path = write_signed(tmp_path, PRODUCT, BUILD, _acquisition_record(OLD, 3))

    record = json.loads(path.read_text(encoding="utf-8"))
    assert record["bound"] == {"product_id": PRODUCT, "build_id": BUILD}
    assert record_trust.is_trusted_for(record, PRODUCT, BUILD)
    assert not record_trust.is_trusted_for(record, OTHER_PRODUCT, BUILD)
    assert not record_trust.is_trusted_for(record, PRODUCT, OTHER_BUILD)


def test_a_record_a_writer_already_signed_stays_valid_after_the_store_keeps_it(
    tmp_path: Path,
) -> None:
    signed = record_trust.sign(_acquisition_record(OLD, 3))
    FileStateStore(tmp_path / ".fluid").write_run_record(PRODUCT, BUILD, signed)

    kept = json.loads(
        (tmp_path / ".fluid/runs" / PRODUCT / BUILD / "runs" / f"{OLD}.json").read_text()
    )
    assert record_trust.is_trusted_for(kept, PRODUCT, BUILD)


# ── acquisition verify, a dbt gate and lineage reconcile ─────────────────


def test_an_unsigned_record_alone_is_not_used_by_acquisition_verify(tmp_path: Path) -> None:
    write_unsigned(tmp_path, PRODUCT, BUILD, _acquisition_record(NEW, 50))

    assert latest_run_record(tmp_path, PRODUCT, BUILD) is None
    (result,) = verify_acquisition(_acquisition_contract(), tmp_path)
    assert not result.all_passed
    (check,) = result.checks
    assert check.name == "run_record_present" and check.detail.startswith("not checkable")


def test_an_unsigned_record_newer_than_a_signed_one_makes_acquisition_verify_not_checkable(
    tmp_path: Path,
) -> None:
    """The newer record may be a later run's (another machine's, or one whose key could not be
    kept): the older signed one is not the latest run, so it does not stand in for it."""
    write_signed(tmp_path, PRODUCT, BUILD, _acquisition_record(OLD, 7))
    newer = write_unsigned(tmp_path, PRODUCT, BUILD, _acquisition_record(NEW, 0))

    assert latest_run_record(tmp_path, PRODUCT, BUILD) is None
    (result,) = verify_acquisition(_acquisition_contract(), tmp_path)
    assert not result.all_passed
    (check,) = result.checks
    assert check.detail.startswith("not checkable") and newer.name in check.detail

    newer.unlink()
    record = latest_run_record(tmp_path, PRODUCT, BUILD)
    assert record is not None and record["records_total"] == 7


def test_a_signed_record_renamed_to_sort_newer_is_not_used(tmp_path: Path) -> None:
    """A record is used only under its own run id: an older one put back under a newer name
    does not pass for the latest run."""
    old = write_signed(tmp_path, PRODUCT, BUILD, _acquisition_record(OLD, 7))
    (old.parent / f"{NEW}.json").write_bytes(old.read_bytes())

    assert latest_run_record(tmp_path, PRODUCT, BUILD) is None
    (result,) = verify_acquisition(_acquisition_contract(), tmp_path)
    assert result.checks[0].detail.startswith("not checkable")


def test_a_record_signed_before_records_were_bound_is_not_checkable(tmp_path: Path) -> None:
    """A record this machine signed under an earlier release names no product or build."""
    write_unsigned(tmp_path, PRODUCT, BUILD, record_trust.sign(_acquisition_record(NEW, 7)))

    assert latest_run_record(tmp_path, PRODUCT, BUILD) is None
    (result,) = verify_acquisition(_acquisition_contract(), tmp_path)
    assert result.checks[0].detail.startswith("not checkable")


def test_a_cursor_without_a_signed_run_record_is_not_evidence_of_a_read(tmp_path: Path) -> None:
    cursors = tmp_path / ".fluid" / "runs" / PRODUCT / BUILD / "cursors"
    cursors.mkdir(parents=True)
    (cursors / "seeds.json").write_text("{}", encoding="utf-8")

    assert _observed_streams_for_build(tmp_path, PRODUCT, BUILD) == (set(), False)

    write_signed(tmp_path, PRODUCT, BUILD, _acquisition_record(NEW, 5))
    assert _observed_streams_for_build(tmp_path, PRODUCT, BUILD) == ({"seedlings", "seeds"}, True)


@pytest.mark.timeout(20)
def test_a_pipe_among_the_run_records_stops_no_reader(tmp_path: Path) -> None:
    """A named pipe that ends in ``.json`` is not read: opening it would wait for a writer."""
    import os

    from fluid_build.cli import _verify_masking

    pipe = tmp_path / ".fluid" / "runs" / PRODUCT / BUILD / "runs" / f"{NEW}.json"
    pipe.parent.mkdir(parents=True)
    os.mkfifo(pipe)
    expose = _iceberg_expose()
    source = tmp_path / "seedlings.parquet"
    source.write_bytes(b"rows")

    assert latest_run_record(tmp_path, PRODUCT, BUILD) is None
    assert _verify_masking._read_record(pipe) is None
    assert publish_mod.publish_state(expose, tmp_path, str(source)) is not None


def test_an_unsigned_record_is_not_used_by_a_dbt_gate(tmp_path: Path) -> None:
    write_unsigned(
        tmp_path,
        PRODUCT,
        BUILD,
        {"run_id": NEW, "state": "succeeded", "facets": {"tests_total": 4, "tests_passed": 4}},
    )

    (result,) = verify_transformation(_dbt_contract(), tmp_path)
    assert not result.all_passed
    (check,) = result.checks
    assert check.name == "run_record_present" and check.detail.startswith("not checkable")


def test_an_unsigned_record_is_not_used_by_lineage_reconcile(tmp_path: Path) -> None:
    newer = write_unsigned(tmp_path, PRODUCT, BUILD, _acquisition_record(NEW, 5))

    assert _observed_streams_for_build(tmp_path, PRODUCT, BUILD) == (set(), False)

    write_signed(tmp_path, PRODUCT, BUILD, _acquisition_record(OLD, 5))
    assert _observed_streams_for_build(tmp_path, PRODUCT, BUILD) == (set(), False)

    newer.unlink()
    assert _observed_streams_for_build(tmp_path, PRODUCT, BUILD) == ({"seedlings"}, True)


@pytest.mark.parametrize(
    "target", [(OTHER_PRODUCT, BUILD), (PRODUCT, OTHER_BUILD)], ids=["product", "build"]
)
def test_a_signed_record_copied_into_another_folder_is_not_used(
    tmp_path: Path, target: Any
) -> None:
    source = write_signed(tmp_path, PRODUCT, BUILD, _acquisition_record(NEW, 9))
    copied = _copy_signed(source, tmp_path, *target)
    assert record_trust.is_trusted(json.loads(copied.read_text(encoding="utf-8")))

    assert latest_run_record(tmp_path, *target) is None
    assert _observed_streams_for_build(tmp_path, *target) == (set(), False)
    assert latest_run_record(tmp_path, PRODUCT, BUILD) is not None


# ── the Athena and BigQuery landed rows ──────────────────────────────────


def test_athena_landed_rows_skip_an_unsigned_record(tmp_path: Path) -> None:
    newer = write_unsigned(tmp_path, PRODUCT, BUILD, _acquisition_record(NEW, 99))
    total, info = _landed_rows(_acquisition_contract(), "seedlings", tmp_path, LOCATION)
    assert total is None and info["note"].startswith("not checkable")

    # An older signed record does not stand in for the newer run it cannot vouch for.
    write_signed(tmp_path, PRODUCT, BUILD, _acquisition_record(OLD, 12))
    total, info = _landed_rows(_acquisition_contract(), "seedlings", tmp_path, LOCATION)
    assert total is None and info["note"].startswith("not checkable")

    newer.unlink()
    total, info = _landed_rows(_acquisition_contract(), "seedlings", tmp_path, LOCATION)
    assert total == 12 and info["run_id"] == OLD


def test_athena_landed_rows_do_not_use_a_record_of_another_build(tmp_path: Path) -> None:
    source = write_signed(tmp_path, OTHER_PRODUCT, BUILD, _acquisition_record(NEW, 99))
    _copy_signed(source, tmp_path, PRODUCT, BUILD)

    total, info = _landed_rows(_acquisition_contract(), "seedlings", tmp_path, LOCATION)

    assert total is None and info["note"].startswith("not checkable")


def test_bigquery_landed_rows_skip_an_unsigned_record(tmp_path: Path) -> None:
    kwargs: Dict[str, Any] = {"wrote_into": _loaded_into, "embedded_sql_records": True}
    newer = write_unsigned(tmp_path, PRODUCT, BUILD, _acquisition_record(NEW, 99))
    total, info = _landed_rows(_acquisition_contract(), "seedlings", tmp_path, TABLE, **kwargs)
    assert total is None and info["note"].startswith("not checkable")

    write_signed(tmp_path, PRODUCT, BUILD, _acquisition_record(OLD, 12))
    total, info = _landed_rows(_acquisition_contract(), "seedlings", tmp_path, TABLE, **kwargs)
    assert total is None and info["note"].startswith("not checkable")

    newer.unlink()
    total, info = _landed_rows(_acquisition_contract(), "seedlings", tmp_path, TABLE, **kwargs)
    assert total == 12


# ── publish_state ────────────────────────────────────────────────────────


def _publish_record(expose: Dict[str, Any], source: Path, run_id: str) -> Dict[str, Any]:
    names = publish_mod._rendered(expose, unset="defer")
    mark = {
        "expose_id": expose["exposeId"],
        "table": f"{names['namespace']}.{names['table']}",
        "warehouse": names["warehouse"],
        "catalog_uri": names["uri"],
    }
    return {
        "run_id": run_id,
        "state": "succeeded",
        "facets": {
            "iceberg_publish_expose": mark,
            "iceberg_publish": {"source_sha256": publish_mod._sha256(str(source))},
        },
    }


def _iceberg_expose() -> Dict[str, Any]:
    return {
        "exposeId": "seedlings",
        "binding": {
            "platform": "local",
            "format": "iceberg",
            "location": {
                "catalog": "rest",
                "uri": "http://localhost:8181/catalog",
                "warehouse": "garden",
                "database": "beds",
                "table": "seedlings",
            },
        },
    }


def test_publish_state_does_not_take_an_unsigned_record_as_the_publish(tmp_path: Path) -> None:
    expose = _iceberg_expose()
    source = tmp_path / "seedlings.parquet"
    source.write_bytes(b"rows")
    newer = write_unsigned(tmp_path, PRODUCT, BUILD, _publish_record(expose, source, NEW))

    state = publish_mod.publish_state(expose, tmp_path, str(source))

    assert state is not None and state[0] == "untrusted"
    assert f"{NEW}.json" in state[1]

    # A newer publish this machine did not sign may be the table's last one: still untrusted.
    write_signed(tmp_path, PRODUCT, BUILD, _publish_record(expose, source, OLD))
    state = publish_mod.publish_state(expose, tmp_path, str(source))
    assert state is not None and state[0] == "untrusted"

    newer.unlink()
    assert publish_mod.publish_state(expose, tmp_path, str(source)) is None


def test_publish_state_never_shows_an_odd_file_name(tmp_path: Path) -> None:
    expose = _iceberg_expose()
    source = tmp_path / "seedlings.parquet"
    source.write_bytes(b"rows")
    record = _publish_record(expose, source, NEW)
    write_unsigned(tmp_path, PRODUCT, BUILD, record, name="\x1b[31mbeds.json")

    state = publish_mod.publish_state(expose, tmp_path, str(source))

    assert state is not None and state[0] == "untrusted"
    assert "\x1b" not in state[1] and "beds.json" not in state[1]


def test_publish_state_does_not_use_a_signed_record_copied_from_another_product(
    tmp_path: Path,
) -> None:
    expose = _iceberg_expose()
    source = tmp_path / "seedlings.parquet"
    source.write_bytes(b"rows")
    kept = write_signed(tmp_path, OTHER_PRODUCT, BUILD, _publish_record(expose, source, NEW))
    _copy_signed(kept, tmp_path, PRODUCT, BUILD)
    kept.unlink()

    state = publish_mod.publish_state(expose, tmp_path, str(source))

    assert state is not None and state[0] == "untrusted"


# ── masking ──────────────────────────────────────────────────────────────


def _masking_record(path: Path, run_id: str) -> Dict[str, Any]:
    from fluid_build.build_runners._landed_files import file_digest

    now = file_digest(path)
    assert now is not None
    return {
        "run_id": run_id,
        "state": "succeeded",
        "facets": {
            "landed": {
                "mode": "full_refresh",
                "files": {"seedlings": {"path": str(path), **now}},
            },
            "masking": {"expose": "seedlings", "columns": {"weight": {"strategy": "scale"}}},
        },
    }


def _masking() -> Dict[str, Any]:
    return {"columns": [{"column": "weight", "strategy": "scale", "status": "info"}]}


def _landed(tmp_path: Path) -> LandedFile:
    path = tmp_path / "out" / "seedlings.csv"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("weight\n1\n", encoding="utf-8")
    return LandedFile(PRODUCT, "seedlings", path, tmp_path)


def test_masking_does_not_use_an_unsigned_record(tmp_path: Path) -> None:
    landed = _landed(tmp_path)
    write_unsigned(tmp_path, PRODUCT, BUILD, _masking_record(landed.path, NEW))
    untrusted: Any = []

    out = apply_run_record(_masking(), landed, untrusted)

    assert out["columns"][0]["status"] == "info"
    assert [name for name, _ in untrusted] == [f"{NEW}.json"]


def test_masking_does_not_use_a_signed_record_of_another_build(tmp_path: Path) -> None:
    landed = _landed(tmp_path)
    kept = write_signed(tmp_path, PRODUCT, OTHER_BUILD, _masking_record(landed.path, NEW))
    _copy_signed(kept, tmp_path, PRODUCT, BUILD)
    kept.unlink()

    out = apply_run_record(_masking(), landed, [])

    assert out["columns"][0]["status"] == "info"


def test_masking_finds_the_signed_record_below_many_unsigned_newer_ones(tmp_path: Path) -> None:
    landed = _landed(tmp_path)
    bound = {"product_id": PRODUCT, "build_id": BUILD}
    signed = record_trust.sign({**_masking_record(landed.path, OLD), "bound": bound})
    write_unsigned(tmp_path, PRODUCT, BUILD, signed)
    for number in range(201):
        write_unsigned(
            tmp_path, PRODUCT, BUILD, _masking_record(landed.path, f"0101M4{number:012d}")
        )
    untrusted: Any = []

    out = apply_run_record(_masking(), landed, untrusted)

    assert out["columns"][0]["status"] == "pass"
    assert out["columns"][0]["evidence"]["run_id"] == OLD
    assert untrusted == []
