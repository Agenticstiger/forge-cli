# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The Snowflake output-port driver signs in with a passphrase-protected key.

The driver reads ``SNOWFLAKE_PRIVATE_KEY_PATH`` and gives the connector the key file. A key that
is protected by a passphrase needs the connector to be given the passphrase too
(``private_key_file_pwd``), or it stops with "Private key is encrypted but no passphrase was
provided". The driver reads ``SNOWFLAKE_PRIVATE_KEY_PASSPHRASE``, the variable the Snowflake
provider, the dbt profile and the catalog read. The value is never logged, never shown and never
part of the connection identity: only whether one is set is.

The connector is replaced by a stand-in module that records what it was given, so nothing signs
in and the tests run whether or not the connector is installed.
"""

from __future__ import annotations

import logging
import sys
from types import ModuleType
from typing import Any, Dict, List

import pytest

from fluid_build.output_ports.mcp.drivers.base import UnsupportedBindingError
from fluid_build.output_ports.mcp.drivers.snowflake import SnowflakeDriver

# Built at runtime so no credential-shaped literal is committed.
PASSPHRASE = "".join(["potting", "-", "shed", "-", "lantern"])
OTHER_PASSPHRASE = "".join(["seed", "-", "tray", "-", "ladder"])
KEY_FILE = "/keys/garden.p8"

_EXPOSE = {
    "exposeId": "beds",
    "kind": "table",
    "contract": {"schema": [{"name": "BED_ID", "type": "STRING"}]},
    "binding": {
        "platform": "snowflake",
        "format": "snowflake_table",
        "location": {"database": "GARDEN", "schema": "BEDS", "table": "PLOTS"},
    },
}


class _Stop(Exception):
    """What the stand-in connector raises, so no connection is ever made."""


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    recorded: List[Dict[str, Any]] = []

    def connect(**kwargs: Any) -> Any:
        recorded.append(kwargs)
        raise _Stop

    connector = ModuleType("snowflake.connector")
    connector.connect = connect  # type: ignore[attr-defined]
    package = ModuleType("snowflake")
    package.connector = connector  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "snowflake", package)
    monkeypatch.setitem(sys.modules, "snowflake.connector", connector)
    for name in (
        "SNOWFLAKE_PASSWORD",
        "SNOWFLAKE_PRIVATE_KEY_PATH",
        "SNOWFLAKE_PRIVATE_KEY_PASSPHRASE",
        "SNOWFLAKE_WAREHOUSE",
        "SNOWFLAKE_ROLE",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SNOWFLAKE_ACCOUNT", "garden-shed")
    monkeypatch.setenv("SNOWFLAKE_USER", "GARDENER")
    return recorded


def _driver() -> SnowflakeDriver:
    return SnowflakeDriver(expose=dict(_EXPOSE), contract={})


def _sign_in() -> None:
    with pytest.raises(_Stop):
        _driver()._get_connection()


class TestThePassphraseReachesTheConnector:
    def test_a_protected_key_is_given_its_passphrase(self, calls, monkeypatch):
        monkeypatch.setenv("SNOWFLAKE_PRIVATE_KEY_PATH", KEY_FILE)
        monkeypatch.setenv("SNOWFLAKE_PRIVATE_KEY_PASSPHRASE", PASSPHRASE)
        _sign_in()
        assert calls[0]["private_key_file"] == KEY_FILE
        assert calls[0]["private_key_file_pwd"] == PASSPHRASE
        assert "password" not in calls[0]

    @pytest.mark.parametrize("value", [None, ""])
    def test_a_key_without_a_passphrase_signs_in_as_before(self, calls, monkeypatch, value):
        monkeypatch.setenv("SNOWFLAKE_PRIVATE_KEY_PATH", KEY_FILE)
        if value is not None:
            monkeypatch.setenv("SNOWFLAKE_PRIVATE_KEY_PASSPHRASE", value)
        _sign_in()
        assert calls[0]["private_key_file"] == KEY_FILE
        assert "private_key_file_pwd" not in calls[0]

    def test_a_password_sign_in_carries_no_key_and_no_passphrase(self, calls, monkeypatch):
        monkeypatch.setenv("SNOWFLAKE_PASSWORD", OTHER_PASSPHRASE)
        monkeypatch.setenv("SNOWFLAKE_PRIVATE_KEY_PATH", KEY_FILE)
        monkeypatch.setenv("SNOWFLAKE_PRIVATE_KEY_PASSPHRASE", PASSPHRASE)
        _sign_in()
        assert calls[0]["password"] == OTHER_PASSPHRASE
        assert "private_key_file" not in calls[0] and "private_key_file_pwd" not in calls[0]

    def test_a_passphrase_with_no_key_file_is_not_enough_to_sign_in(self, calls, monkeypatch):
        monkeypatch.setenv("SNOWFLAKE_PRIVATE_KEY_PASSPHRASE", PASSPHRASE)
        with pytest.raises(UnsupportedBindingError) as refused:
            _driver()._get_connection()
        assert calls == []
        assert PASSPHRASE not in str(refused.value)


class TestThePassphraseIsNeverShown:
    def test_it_is_in_no_log_record_no_error_and_no_representation(
        self, calls, monkeypatch, caplog, capfd, recwarn
    ):
        monkeypatch.setenv("SNOWFLAKE_PRIVATE_KEY_PATH", KEY_FILE)
        monkeypatch.setenv("SNOWFLAKE_PRIVATE_KEY_PASSPHRASE", PASSPHRASE)
        driver = _driver()
        with caplog.at_level(logging.DEBUG):
            with pytest.raises(_Stop) as stopped:
                driver._get_connection()
            identity = driver._connection_identity()
            shown = [repr(driver), str(driver.descriptor()), repr(identity), str(stopped.value)]
        assert PASSPHRASE not in caplog.text
        printed = capfd.readouterr()
        assert PASSPHRASE not in printed.out + printed.err
        assert not [w for w in recwarn if PASSPHRASE in str(w.message)]
        assert not [text for text in shown if PASSPHRASE in text]

    def test_the_connection_identity_records_only_whether_one_is_set(self, calls, monkeypatch):
        monkeypatch.setenv("SNOWFLAKE_PRIVATE_KEY_PATH", KEY_FILE)
        without = _driver()._connection_identity()
        monkeypatch.setenv("SNOWFLAKE_PRIVATE_KEY_PASSPHRASE", PASSPHRASE)
        with_one = _driver()._connection_identity()
        monkeypatch.setenv("SNOWFLAKE_PRIVATE_KEY_PASSPHRASE", OTHER_PASSPHRASE)
        another = _driver()._connection_identity()
        assert without != with_one
        assert with_one == another
        assert PASSPHRASE not in repr(with_one) and OTHER_PASSPHRASE not in repr(another)
