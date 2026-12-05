# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""One way to build a databricks-sdk client, with timeouts and printable SDK logs.

``databricks_auth.workspace_client`` builds every ``WorkspaceClient`` forge-cli uses:
``fluid verify`` reads with the live check's 10 s on each HTTP attempt, and the apply-time
helpers (``databricks_enforce.default_client``) with the provider's 60 s. The SDK's own
log records then have their non-printable characters replaced, so a workspace's text in
a warning cannot drive the terminal. A tiny local server stands in for a hostile host.
"""

from __future__ import annotations

import http.server
import io
import json
import logging
import os
import sys
import threading
from typing import Iterator

import pytest

from fluid_build.iac.base import UnsupportedBindingError

pytestmark = [pytest.mark.unit, pytest.mark.databricks]

# Built at runtime so no credential-shaped literal is committed.
TOKEN = "".join(["fake", "-", "garden", "-", "token"])

#: An OSC that retitles the terminal window, a CSI that clears the screen, and a bell.
HOSTILE = "\x1b]0;garden\x07 \x1b[2J sprinkler \x9b31m"


class _Hostile(http.server.BaseHTTPRequestHandler):
    """Answers the SDK's host metadata probe with an error that carries escapes."""

    def do_GET(self) -> None:  # noqa: N802 - the http.server hook name
        if self.path.startswith("/.well-known/databricks-config"):
            status, body = 400, {"error_code": "BAD_REQUEST", "message": HOSTILE}
        else:
            status, body = 404, {"error_code": "NOT_FOUND", "message": "no such path"}
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def host(monkeypatch, tmp_path) -> Iterator[str]:
    pytest.importorskip("databricks.sdk")
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Hostile)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    for name in list(os.environ):
        if name.startswith(("DATABRICKS_", "ARM_", "GOOGLE_")):
            monkeypatch.delenv(name)
    endpoint = f"http://127.0.0.1:{server.server_address[1]}"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("DATABRICKS_HOST", endpoint)
    monkeypatch.setenv("DATABRICKS_TOKEN", TOKEN)
    try:
        yield endpoint
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def stream() -> Iterator[io.StringIO]:
    """What a handler on the root logger writes, as the CLI's console handler would."""
    out = io.StringIO()
    handler = logging.StreamHandler(out)
    handler.setLevel(logging.WARNING)
    root = logging.getLogger()
    root.addHandler(handler)
    try:
        yield out
    finally:
        root.removeHandler(handler)


def _printable(text: str) -> bool:
    return all(ch.isprintable() or ch == "\n" for ch in text)


def test_a_hostile_host_s_text_reaches_the_log_without_control_characters(
    host: str, stream: io.StringIO
) -> None:
    from fluid_build.iac.providers.databricks_auth import workspace_client

    workspace_client(os.environ, timeout_s=5)

    out = stream.getvalue()
    # The SDK's host metadata warning keeps its first part and loses the server's text.
    assert "Failed to automatically resolve config from host metadata; " in out
    assert "sprinkler" not in out
    assert _printable(out), repr(out)
    assert TOKEN not in out


def test_a_child_logger_s_record_loses_its_control_characters_too(
    host: str, stream: io.StringIO
) -> None:
    from fluid_build.iac.providers.databricks_auth import workspace_client

    workspace_client(os.environ, timeout_s=5)
    stream.seek(0)
    stream.truncate()
    for name in ("databricks.sdk.retries", "databricks.sdk.oauth"):
        logging.getLogger(name).warning("retrying: %s", HOSTILE)

    out = stream.getvalue()
    assert out.count("retrying:") == 2
    assert _printable(out), repr(out)


def test_each_sdk_logger_gets_the_filter_once(host: str) -> None:
    from fluid_build.iac.providers import databricks_auth

    databricks_auth.workspace_client(os.environ, timeout_s=5)
    databricks_auth.workspace_client(os.environ, timeout_s=5)

    names = [
        name
        for name, logger in logging.Logger.manager.loggerDict.items()
        if isinstance(logger, logging.Logger) and name.startswith("databricks.sdk")
    ]
    assert {"databricks.sdk", "databricks.sdk.retries", "databricks.sdk.oauth"} <= set(names)
    for name in names:
        filters = logging.getLogger(name).filters
        assert sum(isinstance(f, databricks_auth._PrintableSdkLog) for f in filters) == 1, name


def test_a_record_that_cannot_be_formatted_is_left_to_the_handler() -> None:
    from fluid_build.iac.providers.databricks_auth import _PrintableSdkLog

    record = logging.LogRecord(
        "databricks.sdk", logging.WARNING, __file__, 1, "%s %s", ("a",), None
    )

    assert _PrintableSdkLog().filter(record) is True
    assert record.msg == "%s %s"


def test_verify_reads_with_the_live_check_timeout(host: str) -> None:
    from fluid_build.cli import _verify_databricks as vdb

    config = vdb._default_client().config

    assert (config.http_timeout_seconds, config.retry_timeout_seconds) == (10, 10)


def test_apply_time_clients_bound_each_attempt_and_keep_the_sdk_s_retry_window(
    host: str,
) -> None:
    from fluid_build.iac.providers import databricks_enforce

    config = databricks_enforce.default_client().config

    assert (config.http_timeout_seconds, config.retry_timeout_seconds) == (60, 300)


@pytest.mark.parametrize(
    "args",
    [
        ("password\t=%s next \x1b[2J", "hunter2x"),
        ("auth Bearer\xa0%s x \x07", "zzqqAAAA111122223333"),
        ("token=%s ctx=%s", "two words-secret", "\x1b[2J"),
        ("%(api_token)s|%(x)s", {"api_token": "plainvalue99", "x": "\x1b"}),
    ],
)
def test_a_rewritten_sdk_record_is_redacted_before_its_separators_become_question_marks(
    host: str, args: tuple
) -> None:
    """The handlers' redactor needs the tab, the no-break space and the record's own
    arguments to find these values, so the filter redacts before it replaces them."""
    from fluid_build.iac.providers.databricks_auth import workspace_client
    from fluid_build.observability.secret_redactor import SecretRedactingFilter

    workspace_client(os.environ, timeout_s=5)
    out = io.StringIO()
    handler = logging.StreamHandler(out)
    handler.addFilter(SecretRedactingFilter())
    logger = logging.getLogger("databricks.sdk")
    logger.addHandler(handler)
    try:
        logger.warning(*args)
    finally:
        logger.removeHandler(handler)

    text = out.getvalue()
    assert "REDACTED" in text and _printable(text), repr(text)
    for secret in ("hunter2x", "zzqqAAAA111122223333", "words-secret", "plainvalue99"):
        assert secret not in text


@pytest.mark.parametrize("factory", ["verify", "enforce"])
def test_a_credential_problem_is_refused_before_the_sdk_is_imported(
    factory: str, monkeypatch
) -> None:
    from fluid_build.cli import _verify_databricks as vdb
    from fluid_build.iac.providers import databricks_enforce

    for name in list(os.environ):
        if name.startswith("DATABRICKS_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("DATABRICKS_TOKEN", TOKEN)
    monkeypatch.setitem(sys.modules, "databricks.sdk", None)
    build = vdb._default_client if factory == "verify" else databricks_enforce.default_client

    with pytest.raises(UnsupportedBindingError) as caught:
        build()

    assert caught.value.kind == "databricks-host-unset"
    assert TOKEN not in str(caught.value)


def test_scrubbed_sdk_error_text_is_one_printable_line_without_the_token(monkeypatch) -> None:
    from fluid_build.cli import _verify_databricks as vdb
    from fluid_build.iac.providers import databricks_enforce

    monkeypatch.setenv("DATABRICKS_TOKEN", TOKEN)
    text = f"denied for {TOKEN}: {HOSTILE}\r\nnext\x00line ‮gnirts"

    for scrub in (databricks_enforce.scrub, vdb._scrub):
        out = scrub(text)
        assert all(ch.isprintable() for ch in out), (scrub, repr(out))
        assert TOKEN not in out
        assert "sprinkler" in out and "next?line" in out


#: What a workspace's error can carry: the identity the call ran as.
IDENTITY = "gardener@example.test"


class _Forbidding(http.server.BaseHTTPRequestHandler):
    """Answers every path, the host metadata probe included, 403 with the caller's name."""

    def do_GET(self) -> None:  # noqa: N802 - the http.server hook name
        body = {"error_code": "PERMISSION_DENIED", "message": f"{IDENTITY} may not read this"}
        data = json.dumps(body).encode()
        self.send_response(403)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def forbidding_host(monkeypatch, tmp_path) -> Iterator[str]:
    pytest.importorskip("databricks.sdk")
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Forbidding)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    for name in list(os.environ):
        if name.startswith(("DATABRICKS_", "ARM_", "GOOGLE_")):
            monkeypatch.delenv(name)
    endpoint = f"http://127.0.0.1:{server.server_address[1]}"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("DATABRICKS_HOST", endpoint)
    monkeypatch.setenv("DATABRICKS_TOKEN", TOKEN)
    try:
        yield endpoint
    finally:
        server.shutdown()
        server.server_close()


def test_the_host_metadata_warning_never_carries_the_server_s_message(
    forbidding_host: str, stream: io.StringIO
) -> None:
    from fluid_build.iac.providers.databricks_auth import workspace_client

    workspace_client(os.environ, timeout_s=5)

    out = stream.getvalue()
    assert "Failed to automatically resolve config from host metadata; " in out
    assert IDENTITY not in out
    assert "PERMISSION_DENIED" not in out


def test_doctor_live_names_no_identity_when_every_path_answers_403(
    forbidding_host: str, tmp_path
) -> None:
    """The real ``fluid doctor --live``: the identity row and every log line stay free of
    the identity a 403 names, the host metadata warning included."""
    import subprocess
    from pathlib import Path

    contract = (
        Path(__file__).resolve().parents[1]
        / "fixtures"
        / "preflight"
        / "databricks_table.fluid.yaml"
    )
    env = dict(os.environ, DATABRICKS_WAREHOUSE_ID="garden-warehouse", NO_COLOR="1")
    result = subprocess.run(
        [sys.executable, "-m", "fluid_build.cli", "doctor", "--contract", str(contract)]
        + ["--operation", "apply", "--live", "--json"],
        capture_output=True,
        text=True,
        env=env,
        cwd=tmp_path,
        timeout=120,
    )
    out = result.stdout + result.stderr
    assert IDENTITY not in out, out
    assert TOKEN not in out, out
    rows = [r for r in json.loads(result.stdout)["live_checks"] if "databricks" in r["check"]]
    assert [r["status"] for r in rows] == ["failed"], rows


def test_the_host_metadata_warning_drops_a_traceback_that_would_repeat_the_reason(
    stream: io.StringIO,
) -> None:
    pytest.importorskip("databricks.sdk")
    from fluid_build.iac.providers.databricks_auth import _printable_sdk_log

    _printable_sdk_log()
    try:
        raise PermissionError(f"{IDENTITY} may not read this")
    except PermissionError:
        logging.getLogger("databricks.sdk").warning(
            "Failed to automatically resolve config from host metadata: %s", IDENTITY, exc_info=True
        )

    out = stream.getvalue()
    assert "Failed to automatically resolve config from host metadata; " in out
    assert IDENTITY not in out
    assert "Traceback" not in out
