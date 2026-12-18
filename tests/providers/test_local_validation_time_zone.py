# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The local judge reads timestamps in UTC, whatever zone the machine is in.

DuckDB takes its session zone from the machine and a cast of a ``TIMESTAMPTZ`` to a ``DATE``, or
of a zone-less timestamp to an instant (a freshness rule's ``CURRENT_TIMESTAMP - MAX(col)``),
goes through it, as does ``CURRENT_DATE``. So the verdict of ``reading_date = DATE(reading_ts)``
over a UTC-adjusted parquet column (what Spark, pandas and Arrow write) passed in UTC and failed
in Auckland, and the age of a zone-less timestamp was off by the machine's offset, negative in
Los Angeles.
The judge's connection now sets the session zone to UTC before the sandbox locks the
configuration. It is set once connected and not as a start-up option, which makes DuckDB load
its ICU extension while it connects: that needs a network or a writable home folder.

DuckDB reads the machine's zone when a process starts, so each zone runs in a child process
whose ``TZ`` is set (``_local_zone_child.py``).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Optional

import pytest

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(os.name == "nt", reason="the machine's zone comes from TZ on POSIX"),
]

duckdb = pytest.importorskip("duckdb")

CHILD = Path(__file__).with_name("_local_zone_child.py")
ZONES = ["UTC", "America/Los_Angeles", "Pacific/Auckland"]


def _judge_in(zone: str, work: Path, *, home: Optional[Path] = None) -> Dict[str, Any]:
    env = {**os.environ, "TZ": zone}
    if home is not None:
        env["HOME"] = str(home)
    done = subprocess.run(
        [sys.executable, str(CHILD), str(work)],
        capture_output=True,
        text=True,
        env=env,
        timeout=300,
    )
    assert done.returncode == 0, done.stderr[-800:]
    report = json.loads(done.stdout.strip().splitlines()[-1])
    if report["process_zone"] != zone:
        pytest.skip(f"this DuckDB does not take its zone from TZ ({report['process_zone']})")
    return report


@pytest.mark.parametrize("zone", ZONES)
def test_the_judge_runs_in_utc_whatever_the_machines_zone_is(zone: str, tmp_path: Path) -> None:
    assert _judge_in(zone, tmp_path)["judge_zone"] == "UTC"


@pytest.mark.parametrize("zone", ZONES)
def test_a_date_of_a_timestamp_with_a_zone_is_the_date_in_utc(zone: str, tmp_path: Path) -> None:
    """20:00 UTC on 1 March is the 2nd in Auckland: the rule holds in every zone, or in none."""
    report = _judge_in(zone, tmp_path)

    assert report["date_rule"] == [{"id": "date_follows", "passed": True}]


@pytest.mark.parametrize("zone", ZONES)
def test_the_age_of_a_timestamp_without_a_zone_is_the_same_in_every_zone(
    zone: str, tmp_path: Path
) -> None:
    """The file holds the UTC wall clock of ten minutes ago: its age is ten minutes in UTC, and
    was 13 hours more in Auckland and 8 hours less in Los Angeles, where it came out negative."""
    report = _judge_in(zone, tmp_path)

    age = int(report["freshness_zoneless"]["actual"].rstrip("s"))
    assert 590 <= age <= 900
    assert report["freshness_zoneless"]["passed"] is True


def test_today_is_the_date_in_utc_in_every_zone(tmp_path: Path) -> None:
    """``CURRENT_DATE`` was the machine's own date. A zone 14 hours ahead of UTC and one 11 hours
    behind it: at every hour of the day at least one of them is on another date than UTC, so the
    plain connection of the same process (the control) differs there and the judge's does not."""
    reports = []
    for name, zone in (("ahead", "Pacific/Kiritimati"), ("behind", "Pacific/Pago_Pago")):
        (tmp_path / name).mkdir()
        reports.append(_judge_in(zone, tmp_path / name))

    assert [r["judge_today_is_utc"] for r in reports] == [True, True]
    assert not all(r["process_today_is_utc"] for r in reports)


@pytest.mark.parametrize("zone", ZONES)
def test_the_age_of_a_timestamp_with_a_zone_never_depended_on_it(zone: str, tmp_path: Path) -> None:
    """An instant is an instant: this one is unchanged, the guard that the pin moves nothing
    that was right."""
    report = _judge_in(zone, tmp_path)

    age = int(report["freshness_with_zone"]["actual"].rstrip("s"))
    assert 590 <= age <= 900
    assert report["freshness_with_zone"]["passed"] is True


class _FakeConnection:
    """A connection that refuses the zone the way a DuckDB without a ``TimeZone`` setting does."""

    def __init__(self, error: Exception) -> None:
        self.error = error
        self.statements: list = []

    def execute(self, sql: str) -> "_FakeConnection":
        self.statements.append(sql)
        raise self.error


def _recording_connect(monkeypatch: pytest.MonkeyPatch, connection: Any = None) -> list:
    """Replace the sandbox's connect in the provider with one that records its keyword
    arguments, runs the ``before_lock`` hook on ``connection`` the way the sandbox does, and
    returns ``connection``."""
    from fluid_build.providers import local_validation

    seen: list = []

    def spy(database: Any, **kwargs: Any) -> Any:
        seen.append(kwargs)
        con = connection if connection is not None else duckdb.connect()
        if kwargs.get("before_lock") is not None:
            kwargs["before_lock"](con)
        return con

    monkeypatch.setattr(local_validation, "secure_duckdb_connect", spy)
    return seen


def _provider(tmp_path: Path) -> Any:
    from fluid_build.providers import local_validation

    return local_validation.LocalValidationProvider({"base_dir": str(tmp_path)})


def test_the_zone_is_set_once_connected_and_not_as_a_start_up_option(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A start-up ``TimeZone`` makes DuckDB load its ICU extension while it connects, which
    fails offline and without a writable home folder (and the pin would silently not apply).
    ``SET GLOBAL`` after connecting needs neither, and reaches the cursors of the connection."""
    from fluid_build.providers._duckdb_sandbox import DuckDBAllowlist

    seen = _recording_connect(monkeypatch)

    connection = _provider(tmp_path)._connect(allow=DuckDBAllowlist.none())
    try:
        assert "TimeZone" not in (seen[0].get("config") or {})
        assert callable(seen[0]["before_lock"])
        zone = "SELECT current_setting('TimeZone')"
        assert connection.execute(zone).fetchone() == ("UTC",)
        assert connection.cursor().execute(zone).fetchone() == ("UTC",)
    finally:
        connection.close()


def test_a_duckdb_without_a_zone_setting_still_connects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A DuckDB built without ICU has no ``TimeZone`` setting, so nothing there depends on a
    zone: the judge connects, and never fails a run over the pin."""
    from fluid_build.providers._duckdb_sandbox import DuckDBAllowlist

    fake = _FakeConnection(
        duckdb.CatalogException('Catalog Error: unrecognized configuration parameter "TimeZone"')
    )
    _recording_connect(monkeypatch, fake)

    assert _provider(tmp_path)._connect(allow=DuckDBAllowlist.none()) is fake
    assert fake.statements == ["SET GLOBAL TimeZone = 'UTC'"]


def test_another_error_of_setting_the_zone_is_not_taken_for_a_missing_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a refusal that names ``TimeZone`` is let go: any other error of the connection is
    raised, so the pin is never dropped by accident."""
    from fluid_build.providers._duckdb_sandbox import DuckDBAllowlist

    fake = _FakeConnection(duckdb.IOException("IO Error: cannot write the temporary file"))
    _recording_connect(monkeypatch, fake)

    with pytest.raises(duckdb.IOException):
        _provider(tmp_path)._connect(allow=DuckDBAllowlist.none())


def test_a_start_up_option_of_the_caller_keeps_its_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The memory limit of a run with expression rules is passed on as it is, and a caller
    that names a zone itself is not overruled: nothing sets one after it."""
    from fluid_build.providers._duckdb_sandbox import DuckDBAllowlist

    seen = _recording_connect(monkeypatch)
    provider = _provider(tmp_path)

    provider._connect(allow=DuckDBAllowlist.none(), config={"memory_limit": "64MB"}).close()
    provider._connect(allow=DuckDBAllowlist.none(), config={"TimeZone": "Asia/Tokyo"}).close()

    assert seen[0]["config"] == {"memory_limit": "64MB"} and callable(seen[0]["before_lock"])
    assert seen[1]["config"] == {"TimeZone": "Asia/Tokyo"} and seen[1]["before_lock"] is None


def test_setting_the_zone_downloads_nothing(tmp_path: Path) -> None:
    """With an empty home folder, a DuckDB that loads ICU to take a start-up zone downloads it
    into that folder (and fails where it cannot). Setting the zone once connected leaves it
    empty."""
    home = tmp_path / "home"
    home.mkdir()
    work = tmp_path / "work"
    work.mkdir()

    report = _judge_in("Pacific/Auckland", work, home=home)

    assert report["judge_zone"] == "UTC"
    assert [p.name for p in home.rglob("*.duckdb_extension*")] == []
