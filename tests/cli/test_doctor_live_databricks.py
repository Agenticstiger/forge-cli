# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid doctor --contract ... --live`` checks the Databricks identity, read-only.

It asks the workspace who the credential is (``current_user.me()``, the SCIM ``Me``
read) through the same credential policy ``fluid apply`` uses, bounded by the live
check timeout, and says ok, failed or skipped without naming the identity. The stand-in
workspace is ``tests/iac/_fake_databricks.py``.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Dict, Iterator

import pytest

from fluid_build.cli import _preflight as pf

pytestmark = [pytest.mark.unit, pytest.mark.databricks]

CONTRACT = (
    Path(__file__).resolve().parents[1] / "fixtures" / "preflight" / "databricks_table.fluid.yaml"
)
# Built at runtime so no credential-shaped literal is committed.
TOKEN = "".join(["fake", "-", "garden", "-", "token"])


@pytest.fixture
def workspace(monkeypatch, tmp_path) -> Iterator[str]:
    pytest.importorskip("databricks.sdk")
    from tests.iac._fake_databricks import FakeDatabricks

    fake = FakeDatabricks().start()
    for name in list(os.environ):
        if name.startswith(("DATABRICKS_", "ARM_", "GOOGLE_")):
            monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("DATABRICKS_HOST", fake.endpoint)
    monkeypatch.setenv("DATABRICKS_TOKEN", TOKEN)
    try:
        yield fake.endpoint
    finally:
        fake.stop()


def test_the_identity_check_reads_the_workspace(workspace: str) -> None:
    rows = pf.run_live_checks(["databricks"], {}, None)
    assert rows == [
        {"check": "databricks-identity", "status": "ok", "detail": "current_user.me answered"}
    ]


def test_a_refused_credential_fails_with_its_kind_only(workspace: str, monkeypatch) -> None:
    monkeypatch.delenv("DATABRICKS_HOST")
    rows = pf.run_live_checks(["databricks"], {}, None)
    assert rows == [
        {
            "check": "databricks-identity",
            "status": "failed",
            "detail": "UnsupportedBindingError databricks-host-unset",
        }
    ]


def test_a_rejected_token_fails_with_the_error_code_not_the_message(
    workspace: str, monkeypatch
) -> None:
    from databricks.sdk.errors import PermissionDenied

    def _denied(*_a, **_k):
        raise PermissionDenied(
            "user gardener@example.com may not do this", error_code="PERMISSION_DENIED"
        )

    monkeypatch.setattr(
        pf,
        "_databricks_client",
        lambda: type("C", (), {"current_user": type("U", (), {"me": staticmethod(_denied)})()})(),
    )
    row = pf.run_live_checks(["databricks"], {}, None)[0]
    assert row["status"] == "failed"
    assert row["detail"] == "PermissionDenied PERMISSION_DENIED"


@pytest.mark.parametrize(
    "code",
    [
        "\x1b[2J PERMISSION_DENIED",
        "user gardener@example.test may not read this workspace",
        "PERMISSION_DENIED" + "X" * 64,
        "",
    ],
)
def test_a_code_that_is_not_a_fixed_word_is_not_repeated(code: str) -> None:
    # The SDK takes error_code from the response body, so a hostile or broken workspace
    # chooses it: only a short word made of letters, digits, '_' and '-' is repeated.
    pytest.importorskip("databricks.sdk")
    from databricks.sdk.errors import PermissionDenied

    detail = pf._failure(PermissionDenied("denied", error_code=code))
    assert detail == "PermissionDenied"


def test_a_fixed_code_is_repeated() -> None:
    pytest.importorskip("databricks.sdk")
    from databricks.sdk.errors import PermissionDenied

    detail = pf._failure(PermissionDenied("denied", error_code="PERMISSION_DENIED"))
    assert detail == "PermissionDenied PERMISSION_DENIED"


def test_without_the_sdk_the_check_is_skipped(monkeypatch) -> None:
    monkeypatch.setitem(sys.modules, "databricks.sdk", None)
    monkeypatch.setenv("DATABRICKS_HOST", "https://adb-1.azuredatabricks.net")
    monkeypatch.setenv("DATABRICKS_TOKEN", TOKEN)
    row = pf.run_live_checks(["databricks"], {}, None)[0]
    assert row["status"] == "skipped"


def test_a_workspace_that_never_answers_fails_within_the_timeout(monkeypatch, tmp_path) -> None:
    pytest.importorskip("databricks.sdk")
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(8)
    held = []

    def _accept() -> None:
        while True:
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            held.append(conn)  # accept and never answer

    threading.Thread(target=_accept, daemon=True).start()
    for name in list(os.environ):
        if name.startswith("DATABRICKS_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("DATABRICKS_HOST", f"http://127.0.0.1:{listener.getsockname()[1]}")
    monkeypatch.setenv("DATABRICKS_TOKEN", TOKEN)
    monkeypatch.setattr(pf, "_LIVE_TIMEOUT_S", 2)
    started = time.monotonic()
    try:
        row = pf.run_live_checks(["databricks"], {}, None)[0]
    finally:
        listener.close()
        for conn in held:
            conn.close()
    assert row["status"] == "failed"
    assert time.monotonic() - started < 30


def test_the_identity_capability_offers_the_live_check() -> None:
    assert "databricks" in pf._LIVE_IDENTITY


def test_doctor_live_on_a_databricks_contract(workspace: str, tmp_path: Path) -> None:
    env: Dict[str, str] = {**os.environ, "NO_COLOR": "1"}
    result = subprocess.run(
        [sys.executable, "-m", "fluid_build.cli", "doctor", "--contract", str(CONTRACT)]
        + ["--operation", "apply", "--live", "--json"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    out = result.stdout + result.stderr
    assert TOKEN not in out
    report = json.loads(result.stdout)
    rows = [r for r in report["live_checks"] if r["check"] == "databricks-identity"]
    assert rows == [
        {"check": "databricks-identity", "status": "ok", "detail": "current_user.me answered"}
    ]
    identity = [
        c for c in report["capabilities"] if c["area"] == "identity" and c["target"] == "databricks"
    ]
    assert [c["class"] for c in identity] == [pf.EXACT]
