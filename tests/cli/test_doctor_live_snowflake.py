# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid doctor --contract ... --live`` checks the Snowflake identity, read-only.

It signs in the way ``fluid verify`` and the Snowflake provider sign in
(``get_connection_params``), capped at the live check timeout, asks
``SELECT CURRENT_USER(), CURRENT_ROLE()`` without switching to a warehouse, and says ok,
failed or skipped without naming the account, the user or the server's message. A browser
sign-in is never started. The stand-in for the connector records what it was asked.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

from fluid_build.cli import _preflight as pf
from tests._infrastructure import live_snowflake

pytestmark = [pytest.mark.unit, pytest.mark.snowflake]

CONTRACT = (
    Path(__file__).resolve().parents[1] / "fixtures" / "preflight" / "snowflake_table.fluid.yaml"
)
# Built at runtime so no credential-shaped literal is committed.
PASSWORD = "".join(["garden", "-", "hose", "-", "reel"])


class _Cursor:
    def __init__(self, log: List[str]) -> None:
        self.log = log

    def __enter__(self) -> "_Cursor":
        return self

    def __exit__(self, *exc: Any) -> None:
        return None

    def execute(self, sql: str, *args: Any) -> None:
        self.log.append(sql)

    def fetchall(self) -> List[tuple]:
        return [("GARDENER", "PLANTER")]


class _Connection:
    def __init__(self, log: List[str]) -> None:
        self.log = log
        self.closed = False

    def cursor(self) -> _Cursor:
        return _Cursor(self.log)

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def clean_env(monkeypatch, tmp_path) -> Path:
    """No Snowflake setting from this machine, and no project files to read one from."""
    for name in list(os.environ):
        if name.startswith(("SNOWFLAKE_", "SF_", "AWS_", "FLUID_CREDENTIAL")):
            monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(os, "isatty", lambda fd: False)
    return tmp_path


@pytest.fixture
def connector(monkeypatch, clean_env) -> Dict[str, Any]:
    """``snowflake.connector.connect`` replaced by a stand-in that records its call."""
    pytest.importorskip("snowflake.connector")
    import snowflake.connector

    seen: Dict[str, Any] = {"kwargs": None, "sql": [], "probe": None}

    def connect(**kwargs: Any) -> _Connection:
        seen["kwargs"] = kwargs
        seen["probe"] = os.environ.get("SNOWFLAKE_DISABLE_PLATFORM_DETECTION")
        return _Connection(seen["sql"])

    monkeypatch.setattr(snowflake.connector, "connect", connect)
    monkeypatch.setenv("SNOWFLAKE_ACCOUNT", "garden-shed")
    monkeypatch.setenv("SNOWFLAKE_USER", "GARDENER")
    monkeypatch.setenv("SNOWFLAKE_PASSWORD", PASSWORD)
    monkeypatch.setenv("SNOWFLAKE_ROLE", "PLANTER")
    monkeypatch.setenv("SNOWFLAKE_WAREHOUSE", "POTTING_WH")
    return seen


def test_the_identity_check_asks_who_the_credential_is(connector: Dict[str, Any]) -> None:
    rows = pf.run_live_checks(["snowflake"], {}, None)
    assert rows == [
        {"check": "snowflake-identity", "status": "ok", "detail": "CURRENT_USER answered"}
    ]
    kwargs = connector["kwargs"]
    assert kwargs["login_timeout"] == pf._LIVE_TIMEOUT_S
    assert kwargs["network_timeout"] == pf._LIVE_TIMEOUT_S
    # Identity only: no warehouse runs, no database or schema is switched to.
    assert kwargs.get("warehouse") is None
    assert kwargs.get("database") is None
    assert connector["sql"] == ["USE ROLE PLANTER", "SELECT CURRENT_USER(), CURRENT_ROLE()"]


def test_the_connector_does_not_probe_other_clouds_while_it_signs_in(
    connector: Dict[str, Any],
) -> None:
    """The connector asks AWS STS and the instance metadata endpoints which cloud it runs on
    at each sign-in; the identity check touches only Snowflake."""
    pf.run_live_checks(["snowflake"], {}, None)
    assert connector["probe"] == "true"
    assert "SNOWFLAKE_DISABLE_PLATFORM_DETECTION" not in os.environ


def test_an_operator_choice_about_the_probe_is_kept(monkeypatch, connector: Dict[str, Any]) -> None:
    monkeypatch.setenv("SNOWFLAKE_DISABLE_PLATFORM_DETECTION", "false")
    pf.run_live_checks(["snowflake"], {}, None)
    assert connector["probe"] == "false"
    assert os.environ["SNOWFLAKE_DISABLE_PLATFORM_DETECTION"] == "false"


def test_a_refused_sign_in_shows_the_error_number_never_the_message(
    monkeypatch, connector: Dict[str, Any]
) -> None:
    import snowflake.connector
    from snowflake.connector.errors import DatabaseError

    def refuse(**kwargs: Any) -> None:
        raise DatabaseError(
            msg="Incorrect username or password was specified for GARDENER at garden-shed",
            errno=390100,
        )

    monkeypatch.setattr(snowflake.connector, "connect", refuse)
    row = pf.run_live_checks(["snowflake"], {}, None)[0]
    assert row == {
        "check": "snowflake-identity",
        "status": "failed",
        "detail": "DatabaseError 390100",
    }


@pytest.mark.parametrize(
    "settings, kind",
    [
        ({}, "snowflake-account-unset"),
        ({"SNOWFLAKE_ACCOUNT": "garden-shed"}, "snowflake-user-unset"),
        (
            {"SNOWFLAKE_ACCOUNT": "garden-shed", "SNOWFLAKE_USER": "GARDENER"},
            "snowflake-credential-unset",
        ),
    ],
)
def test_a_missing_setting_is_named_by_its_kind(
    monkeypatch, clean_env, settings: Dict[str, str], kind: str
) -> None:
    pytest.importorskip("snowflake.connector")
    # The credential chain falls back to the login name for the Snowflake user.
    for name in ("USER", "LOGNAME", "LOGIN"):
        monkeypatch.delenv(name, raising=False)
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    row = pf.run_live_checks(["snowflake"], {}, None)[0]
    assert row == {
        "check": "snowflake-identity",
        "status": "failed",
        "detail": f"SnowflakeSignInRefused {kind}",
    }


def test_a_browser_sign_in_is_never_started(monkeypatch, connector: Dict[str, Any]) -> None:
    monkeypatch.delenv("SNOWFLAKE_PASSWORD")
    monkeypatch.setenv("SNOWFLAKE_AUTHENTICATOR", "externalbrowser")
    row = pf.run_live_checks(["snowflake"], {}, None)[0]
    assert row["status"] == "skipped"
    assert "browser" in row["detail"]
    assert connector["kwargs"] is None


def test_an_unreadable_private_key_is_named_by_its_kind(
    monkeypatch, connector: Dict[str, Any], tmp_path: Path
) -> None:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.BestAvailableEncryption(b"compost-heap-key"),
    )
    path = tmp_path / "rsa_key.p8"
    path.write_bytes(pem)
    monkeypatch.delenv("SNOWFLAKE_PASSWORD")
    monkeypatch.setenv("SNOWFLAKE_PRIVATE_KEY_PATH", str(path))
    monkeypatch.setenv("SNOWFLAKE_PRIVATE_KEY_PASSPHRASE", "not-the-compost-key")
    row = pf.run_live_checks(["snowflake"], {}, None)[0]
    assert row == {
        "check": "snowflake-identity",
        "status": "failed",
        "detail": "SnowflakeSignInRefused snowflake-private-key-unreadable",
    }
    assert connector["kwargs"] is None


def test_a_missing_private_key_file_is_named_by_its_kind(
    monkeypatch, connector: Dict[str, Any], tmp_path: Path
) -> None:
    monkeypatch.delenv("SNOWFLAKE_PASSWORD")
    monkeypatch.setenv("SNOWFLAKE_PRIVATE_KEY_PATH", str(tmp_path / "no_such_key.p8"))
    row = pf.run_live_checks(["snowflake"], {}, None)[0]
    assert row["detail"] == "SnowflakeSignInRefused snowflake-private-key-unreadable"
    assert connector["kwargs"] is None


def test_a_sign_in_that_answers_no_identity_fails(monkeypatch, connector: Dict[str, Any]) -> None:
    monkeypatch.setattr(_Cursor, "fetchall", lambda self: [])
    row = pf.run_live_checks(["snowflake"], {}, None)[0]
    assert row["detail"] == "SnowflakeSignInRefused snowflake-identity-unanswered"


def test_without_the_connector_the_check_is_skipped(monkeypatch, clean_env) -> None:
    monkeypatch.setitem(sys.modules, "snowflake.connector", None)
    monkeypatch.setenv("SNOWFLAKE_ACCOUNT", "garden-shed")
    row = pf.run_live_checks(["snowflake"], {}, None)[0]
    assert row["status"] == "skipped"


def test_an_os_error_number_is_shown_and_its_text_is_not() -> None:
    detail = pf._failure(ConnectionRefusedError(61, "refused by greenhouse.example:443"))
    assert detail == "ConnectionRefusedError 61"


def test_the_identity_capability_offers_the_live_check() -> None:
    assert "snowflake" in pf._LIVE_IDENTITY


def _doctor(cwd: Path, env: Dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "fluid_build.cli", "doctor", "--contract", str(CONTRACT)]
        + ["--operation", "apply", "--live", "--json"],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )


def _identity(report: Dict[str, Any]) -> tuple:
    rows = [r for r in report["live_checks"] if r["check"] == "snowflake-identity"]
    caps = [
        c["class"]
        for c in report["capabilities"]
        if c["area"] == "identity" and c["target"] == "snowflake"
    ]
    return rows, caps


def test_doctor_live_without_an_account_reports_the_kind(tmp_path: Path) -> None:
    pytest.importorskip("snowflake.connector")
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("SNOWFLAKE_", "SF_", "AWS_", "FLUID_CREDENTIAL"))
    }
    env.update(
        NO_COLOR="1",
        HOME=str(tmp_path),
        PYTHON_KEYRING_BACKEND="keyring.backends.null.Keyring",
        SNOWFLAKE_PASSWORD=PASSWORD,
    )
    result = _doctor(tmp_path, env)
    assert PASSWORD not in result.stdout + result.stderr
    rows, caps = _identity(json.loads(result.stdout))
    assert rows == [
        {
            "check": "snowflake-identity",
            "status": "failed",
            "detail": "SnowflakeSignInRefused snowflake-account-unset",
        }
    ]
    assert caps == [pf.UNSUPPORTED]


@pytest.mark.integration
def test_doctor_live_on_a_real_account(tmp_path: Path) -> None:
    """Opt-in: ``FLUID_IAC_LIVE_SNOWFLAKE=1`` and a Snowflake credential in the environment."""
    reason = live_snowflake.skip_reason()
    if reason:
        pytest.skip(reason)
    env = {**os.environ, "NO_COLOR": "1"}
    result = _doctor(tmp_path, env)
    for name in ("SNOWFLAKE_PASSWORD", "SNOWFLAKE_PRIVATE_KEY_PASSPHRASE", "SNOWFLAKE_OAUTH_TOKEN"):
        if os.environ.get(name):
            assert os.environ[name] not in result.stdout + result.stderr
    # The report names no account and no user (an INFO log line may name the account).
    for name in ("SNOWFLAKE_ACCOUNT", "SNOWFLAKE_USER"):
        assert os.environ[name] not in result.stdout
    rows, caps = _identity(json.loads(result.stdout))
    assert rows == [
        {"check": "snowflake-identity", "status": "ok", "detail": "CURRENT_USER answered"}
    ]
    assert caps == [pf.EXACT]
