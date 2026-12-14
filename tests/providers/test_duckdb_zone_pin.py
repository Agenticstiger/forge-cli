# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``pin_session_zone_to_utc``: the one place a connection that lands rows takes UTC as its zone.

It is ``SET GLOBAL`` once connected, and not a start-up ``TimeZone`` option: a start-up option
makes a DuckDB whose zone support is an extension load ICU while it connects, which the sandbox
does not allow, and the connection then fails. A DuckDB built without ICU has no setting to
pin: the pin goes on, and says so once.
"""

from __future__ import annotations

import logging
from typing import Any

import pytest

pytestmark = pytest.mark.unit

duckdb = pytest.importorskip("duckdb")

from fluid_build.providers import _duckdb_compat  # noqa: E402
from fluid_build.providers._duckdb_compat import pin_session_zone_to_utc  # noqa: E402


class _Refusing:
    """A connection that refuses the way the DuckDB named in ``error`` does."""

    def __init__(self, error: Exception) -> None:
        self.error = error
        self.statements: list = []

    def execute(self, sql: str) -> Any:
        self.statements.append(sql)
        raise self.error


@pytest.fixture(autouse=True)
def _report_again(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_duckdb_compat, "_ZONE_SETTING_REPORTED", False)


def test_the_zone_of_the_connection_and_of_its_cursors_is_utc() -> None:
    con = duckdb.connect()
    try:
        assert pin_session_zone_to_utc(con) is True
        zone = "SELECT current_setting('TimeZone')"
        assert con.execute(zone).fetchall() == [("UTC",)]
        assert con.cursor().execute(zone).fetchall() == [("UTC",)]
    finally:
        con.close()


def test_the_zone_is_not_a_start_up_option() -> None:
    fake = _Refusing(duckdb.CatalogException('unrecognized configuration parameter "TimeZone"'))

    assert pin_session_zone_to_utc(fake) is False

    assert fake.statements == ["SET GLOBAL TimeZone = 'UTC'"]


def test_a_duckdb_without_a_zone_setting_goes_on_and_says_so_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake = _Refusing(duckdb.CatalogException('unrecognized configuration parameter "TimeZone"'))

    with caplog.at_level(logging.WARNING, logger=_duckdb_compat.LOG.name):
        assert pin_session_zone_to_utc(fake) is False
        assert pin_session_zone_to_utc(fake) is False

    warnings = [r for r in caplog.records if "no_time_zone_setting" in r.getMessage()]
    assert len(warnings) == 1
    assert "without ICU" in warnings[0].getMessage()


def test_another_error_is_raised_and_the_pin_is_never_dropped_by_accident() -> None:
    fake = _Refusing(duckdb.IOException("IO Error: cannot write the temporary file"))

    with pytest.raises(duckdb.IOException):
        pin_session_zone_to_utc(fake)


def test_a_pin_that_runs_after_the_lock_is_raised_and_not_taken_for_a_missing_setting() -> None:
    """DuckDB's refusal of a locked configuration names ``TimeZone`` too."""
    fake = _Refusing(
        duckdb.InvalidInputException(
            'Invalid Input Error: Cannot change configuration option "TimeZone" - the '
            "configuration has been locked"
        )
    )

    with pytest.raises(duckdb.InvalidInputException):
        pin_session_zone_to_utc(fake)


def test_a_failure_to_load_icu_that_names_the_setting_is_raised() -> None:
    """Not a DuckDB without the setting: a run whose bytes would follow the machine's zone
    without anyone being told."""
    fake = _Refusing(duckdb.IOException("IO Error: Could not load the ICU extension for TimeZone"))

    with pytest.raises(duckdb.IOException):
        pin_session_zone_to_utc(fake)
