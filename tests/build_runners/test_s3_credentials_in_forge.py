# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""forge resolves S3 credentials itself and holds them in a DuckDB secret.

A connection that runs contract SQL loads ``httpfs`` and never DuckDB's ``aws`` extension: the
credentials are read in Python (botocore's chain when it is installed, the ``AWS_*`` variables
otherwise) and written into a ``TYPE s3`` secret before the configuration is locked. These tests
hold that on every supported DuckDB: the resolver's sources and order, the secret it builds, the
extension list, the sandbox refusing an ``aws`` extension on a connection, and real reads against
an S3 API from a connection that has no ``load_aws_credentials``.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import Any, List

import pytest

pytest.importorskip("duckdb")

from fluid_build.providers._s3_credentials import resolve_s3_credentials  # noqa: E402

from . import _duckdb_moto  # noqa: E402

pytestmark = pytest.mark.unit

BUCKET = "held-credentials"
_KEY = "AKIAFORGETESTKEY0001"  # pragma: allowlist secret
_STRAY_KEY = "AKIASTRAYHALF"  # pragma: allowlist secret
_ENV_KEY = "AKIAENVKEY0000000001"  # pragma: allowlist secret
_PROFILE_KEY = "AKIAPROFILEKEY00001"  # pragma: allowlist secret
_SECRET = "forge-test-secret-value-0001"  # pragma: allowlist secret
_TOKEN = "forge-test-session-token-0001"  # pragma: allowlist secret


@pytest.fixture
def clean_aws(no_ambient_aws_identity, monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    """No ambient AWS identity (the shared fixture), and no endpoint override either."""
    monkeypatch.delenv("AWS_ENDPOINT_URL", raising=False)
    monkeypatch.delenv("AWS_ENDPOINT_URL_S3", raising=False)
    return monkeypatch


# ── The resolver ─────────────────────────────────────────────────────────


def test_environment_keys_are_read_with_their_token_and_region(clean_aws) -> None:
    clean_aws.setenv("AWS_ACCESS_KEY_ID", _KEY)
    clean_aws.setenv("AWS_SECRET_ACCESS_KEY", _SECRET)
    clean_aws.setenv("AWS_SESSION_TOKEN", _TOKEN)
    clean_aws.setenv("AWS_REGION", "eu-north-1")
    got = resolve_s3_credentials()
    assert (got.key_id, got.secret, got.session_token, got.region) == (
        _KEY,
        _SECRET,
        _TOKEN,
        "eu-north-1",
    )


def test_nothing_found_is_remembered_for_a_moment_and_not_across_environments(clean_aws) -> None:
    botocore_session = pytest.importorskip("botocore.session")
    calls = []
    real = botocore_session.Session.get_credentials

    def counting(self: Any) -> Any:
        calls.append(1)
        return real(self)

    clean_aws.setattr(botocore_session.Session, "get_credentials", counting)
    from fluid_build.providers import _s3_credentials

    _s3_credentials._nothing_found.clear()
    resolve_s3_credentials()
    resolve_s3_credentials()
    assert len(calls) == 1
    clean_aws.setenv("AWS_MAX_ATTEMPTS", "2")
    resolve_s3_credentials()
    assert len(calls) == 2


def test_nothing_in_the_environment_resolves_to_nothing(clean_aws) -> None:
    got = resolve_s3_credentials()
    assert got.key_id is None and got.secret is None and got.session_token is None


def test_a_half_a_pair_is_not_a_credential(clean_aws) -> None:
    clean_aws.setenv("AWS_ACCESS_KEY_ID", _KEY)
    got = resolve_s3_credentials()
    assert got.key_id is None and got.secret is None


def test_the_default_region_is_read_when_aws_region_is_not_set(clean_aws) -> None:
    clean_aws.setenv("AWS_DEFAULT_REGION", "ap-south-1")
    assert resolve_s3_credentials().region == "ap-south-1"


def test_a_shared_credentials_profile_is_read(clean_aws, tmp_path: Path) -> None:
    pytest.importorskip("botocore")
    credentials = tmp_path / "credentials"
    credentials.write_text(
        f"[forge]\naws_access_key_id = {_KEY}\naws_secret_access_key = {_SECRET}\n"
        f"aws_session_token = {_TOKEN}\n"
    )
    config = tmp_path / "config"
    config.write_text("[profile forge]\nregion = eu-west-3\n")
    clean_aws.setenv("AWS_SHARED_CREDENTIALS_FILE", str(credentials))
    clean_aws.setenv("AWS_CONFIG_FILE", str(config))
    clean_aws.setenv("AWS_PROFILE", "forge")
    got = resolve_s3_credentials()
    assert (got.key_id, got.secret, got.session_token, got.region) == (
        _KEY,
        _SECRET,
        _TOKEN,
        "eu-west-3",
    )


def test_a_credential_process_profile_is_run_by_forge(clean_aws, tmp_path: Path) -> None:
    pytest.importorskip("botocore")
    script = tmp_path / "issue.py"
    script.write_text(
        "import json\n"
        "print(json.dumps({'Version': 1, 'AccessKeyId': %r, 'SecretAccessKey': %r, "
        "'SessionToken': %r}))\n" % (_KEY, _SECRET, _TOKEN)
    )
    config = tmp_path / "config"
    config.write_text(f'[profile proc]\ncredential_process = "{sys.executable}" "{script}"\n')
    clean_aws.setenv("AWS_CONFIG_FILE", str(config))
    clean_aws.setenv("AWS_PROFILE", "proc")
    got = resolve_s3_credentials()
    assert (got.key_id, got.secret, got.session_token) == (_KEY, _SECRET, _TOKEN)


def test_environment_keys_win_over_a_profile(clean_aws, tmp_path: Path) -> None:
    pytest.importorskip("botocore")
    credentials = tmp_path / "credentials"
    credentials.write_text(
        "[forge]\naws_access_key_id = FILEKEY\naws_secret_access_key = FILESEC\n"
    )
    clean_aws.setenv("AWS_SHARED_CREDENTIALS_FILE", str(credentials))
    clean_aws.setenv("AWS_PROFILE", "forge")
    clean_aws.setenv("AWS_ACCESS_KEY_ID", _KEY)
    clean_aws.setenv("AWS_SECRET_ACCESS_KEY", _SECRET)
    assert resolve_s3_credentials().key_id == _KEY


def test_without_botocore_the_environment_still_resolves(clean_aws) -> None:
    clean_aws.setitem(sys.modules, "botocore", None)
    clean_aws.setitem(sys.modules, "botocore.session", None)
    clean_aws.setenv("AWS_ACCESS_KEY_ID", _KEY)
    clean_aws.setenv("AWS_SECRET_ACCESS_KEY", _SECRET)
    assert resolve_s3_credentials().secret == _SECRET


def test_without_botocore_a_profile_is_named_in_a_warning(clean_aws, caplog) -> None:
    clean_aws.setitem(sys.modules, "botocore", None)
    clean_aws.setitem(sys.modules, "botocore.session", None)
    clean_aws.setenv("AWS_PROFILE", "forge")
    with caplog.at_level(logging.WARNING):
        got = resolve_s3_credentials()
    assert got.key_id is None
    assert "data-product-forge[local]" in caplog.text


def test_without_botocore_a_credentials_file_is_named_in_a_warning(
    clean_aws, caplog, tmp_path: Path
) -> None:
    clean_aws.setitem(sys.modules, "botocore", None)
    clean_aws.setitem(sys.modules, "botocore.session", None)
    credentials = tmp_path / "credentials"
    credentials.write_text("[default]\naws_access_key_id = x\naws_secret_access_key = y\n")
    clean_aws.setenv("AWS_SHARED_CREDENTIALS_FILE", str(credentials))
    with caplog.at_level(logging.WARNING):
        got = resolve_s3_credentials()
    assert got.key_id is None
    assert "data-product-forge[local]" in caplog.text


def test_without_botocore_and_without_a_profile_nothing_is_said(clean_aws, caplog) -> None:
    clean_aws.setitem(sys.modules, "botocore", None)
    clean_aws.setitem(sys.modules, "botocore.session", None)
    with caplog.at_level(logging.WARNING):
        resolve_s3_credentials()
    assert "botocore" not in caplog.text


def test_a_profile_that_does_not_exist_resolves_to_nothing_and_logs_the_class(
    clean_aws, caplog
) -> None:
    pytest.importorskip("botocore")
    clean_aws.setenv("AWS_PROFILE", "no-such-profile")
    with caplog.at_level(logging.WARNING):
        got = resolve_s3_credentials()
    assert got.key_id is None and got.secret is None
    assert "ProfileNotFound" in caplog.text


def test_a_half_a_pair_in_the_environment_still_reads_the_profile(clean_aws, tmp_path) -> None:
    pytest.importorskip("botocore")
    credentials = tmp_path / "credentials"
    credentials.write_text(
        f"[forge]\naws_access_key_id = {_KEY}\naws_secret_access_key = {_SECRET}\n"
    )
    config = tmp_path / "config"
    config.write_text("[profile forge]\nregion = eu-west-3\n")
    clean_aws.setenv("AWS_SHARED_CREDENTIALS_FILE", str(credentials))
    clean_aws.setenv("AWS_CONFIG_FILE", str(config))
    clean_aws.setenv("AWS_PROFILE", "forge")
    clean_aws.setenv("AWS_ACCESS_KEY_ID", _STRAY_KEY)
    got = resolve_s3_credentials()
    assert (got.key_id, got.secret, got.region) == (_KEY, _SECRET, "eu-west-3")


def test_aws_profile_wins_over_a_stale_default_profile(clean_aws, tmp_path) -> None:
    pytest.importorskip("botocore")
    credentials = tmp_path / "credentials"
    credentials.write_text(
        "[prod]\naws_access_key_id = PRODKEY\naws_secret_access_key = PRODSEC\n"
        "[dev]\naws_access_key_id = DEVKEY\naws_secret_access_key = DEVSEC\n"
    )
    clean_aws.setenv("AWS_SHARED_CREDENTIALS_FILE", str(credentials))
    clean_aws.setenv("AWS_PROFILE", "prod")
    clean_aws.setenv("AWS_DEFAULT_PROFILE", "dev")
    assert resolve_s3_credentials().key_id == "PRODKEY"
    clean_aws.delenv("AWS_PROFILE")
    assert resolve_s3_credentials().key_id == "DEVKEY"


def test_the_lookup_key_changes_when_an_sso_token_file_is_rewritten(clean_aws, tmp_path) -> None:
    import os
    import time

    from fluid_build.providers import _s3_credentials

    directory = tmp_path / "sso-cache"
    directory.mkdir()
    token = directory / "token.json"
    token.write_text('{"a": 1}')
    clean_aws.setattr(_s3_credentials, "_WATCHED_DIRECTORIES", (str(directory),))
    before = _s3_credentials._environment_key()
    time.sleep(0.01)
    token.write_text('{"a": 22}')
    os.utime(token, ns=(time.time_ns(), time.time_ns()))
    assert _s3_credentials._environment_key() != before


def test_a_token_file_rewritten_in_place_is_seen_at_the_next_lookup(clean_aws, tmp_path) -> None:
    from fluid_build.providers._s3_credentials import _file_stamp

    directory = tmp_path / "sso-cache"
    directory.mkdir()
    token = directory / "token.json"
    token.write_text('{"a": 1}')
    first = _file_stamp(str(directory))
    import os
    import time

    time.sleep(0.01)
    token.write_text('{"a": 22}')
    os.utime(token, ns=(time.time_ns(), time.time_ns()))
    assert _file_stamp(str(directory)) != first


def _token_folder(tmp_path, count: int):
    directory = tmp_path / "sso-cache"
    directory.mkdir()
    for number in range(count):
        (directory / f"{number:03}.json").write_text("{}")
    return directory


def test_every_entry_of_a_token_folder_counts(tmp_path) -> None:
    from fluid_build.providers._s3_credentials import _file_stamp

    directory = _token_folder(tmp_path, 65)
    first = _file_stamp(str(directory))
    (directory / "064.json").write_text('{"a": 22}')
    assert _file_stamp(str(directory)) != first


@pytest.mark.skipif(sys.platform == "win32", reason="a listing there carries each entry's stat")
def test_an_entry_gone_since_the_listing_hides_no_other(tmp_path, monkeypatch) -> None:
    """The tools of AWS replace a token file: it can be gone between the listing and its stat."""
    import os

    from fluid_build.providers import _s3_credentials

    directory = _token_folder(tmp_path, 3)
    real = os.scandir

    class Listing:
        def __init__(self, path: str) -> None:
            with real(path) as found:
                self.entries = list(found)

        def __enter__(self):
            (directory / "001.json").unlink(missing_ok=True)
            return iter(self.entries)

        def __exit__(self, *_: Any) -> None:
            pass

    with monkeypatch.context() as patched:
        patched.setattr(_s3_credentials.os, "scandir", Listing)
        gone = _s3_credentials._file_stamp(str(directory))
    names = [part.split(":")[0] for part in gone.split(";")]
    assert names == ["000.json", "001.json", "002.json"]
    assert gone.split(";")[1] == "001.json:" and gone.split(";")[2].count(":") == 2
    assert _s3_credentials._file_stamp(str(directory)) != gone  # the next lookup sees it is gone


def test_a_folder_gone_or_not_readable_stamps_as_nothing(tmp_path, monkeypatch) -> None:
    from fluid_build.providers import _s3_credentials

    directory = _token_folder(tmp_path, 1)
    for error in (FileNotFoundError, PermissionError):

        def scandir(path: str, error: Any = error) -> Any:
            raise error(path)

        with monkeypatch.context() as patched:
            patched.setattr(_s3_credentials.os, "scandir", scandir)
            assert _s3_credentials._file_stamp(str(directory)) == ""
    assert _s3_credentials._file_stamp(str(tmp_path / "never")) == ""


def test_the_lookup_key_changes_with_the_web_identity_token(clean_aws, tmp_path) -> None:
    from fluid_build.providers import _s3_credentials

    token = tmp_path / "token"
    token.write_text("one")
    clean_aws.setenv("AWS_WEB_IDENTITY_TOKEN_FILE", str(token))
    before = _s3_credentials._environment_key()
    token.write_text("another")
    assert _s3_credentials._environment_key() != before


def test_botocore_debug_lines_are_held_back_while_it_resolves(clean_aws, caplog) -> None:
    """Its debug lines carry the body of an STS or SSO answer: none of them is logged."""
    botocore_session = pytest.importorskip("botocore.session")
    from botocore.credentials import Credentials

    def get_credentials(self: Any) -> Any:
        logging.getLogger("botocore.parsers").debug("Response body: <SecretAccessKey>%s", _SECRET)
        return Credentials(_KEY, _SECRET, _TOKEN)

    clean_aws.setattr(botocore_session.Session, "get_credentials", get_credentials)
    logging.getLogger("botocore").setLevel(logging.DEBUG)
    try:
        with caplog.at_level(logging.DEBUG):
            got = resolve_s3_credentials()
    finally:
        logging.getLogger("botocore").setLevel(logging.NOTSET)
    assert got.secret == _SECRET
    assert _SECRET not in caplog.text


def test_a_resolved_secret_is_masked_in_a_later_log_line(clean_aws) -> None:
    from fluid_build.observability.secret_redactor import forget_known_secrets, redact_secret_text

    clean_aws.setenv("AWS_ACCESS_KEY_ID", _KEY)
    clean_aws.setenv("AWS_SECRET_ACCESS_KEY", _SECRET)
    clean_aws.setenv("AWS_SESSION_TOKEN", _TOKEN)
    forget_known_secrets()
    resolve_s3_credentials()
    shown = redact_secret_text(f"response: {_SECRET} and {_TOKEN}")
    assert _SECRET not in shown and _TOKEN not in shown


def test_a_resolved_credential_is_never_in_a_repr_or_a_log(clean_aws, caplog) -> None:
    clean_aws.setenv("AWS_ACCESS_KEY_ID", _KEY)
    clean_aws.setenv("AWS_SECRET_ACCESS_KEY", _SECRET)
    clean_aws.setenv("AWS_SESSION_TOKEN", _TOKEN)
    with caplog.at_level(logging.DEBUG):
        got = resolve_s3_credentials()
    shown = repr(got) + str(got) + caplog.text
    assert _SECRET not in shown and _TOKEN not in shown


def test_a_credentials_file_written_after_a_lookup_is_seen_at_the_next_one(clean_aws, tmp_path):
    pytest.importorskip("botocore")
    from fluid_build.providers import _s3_credentials

    _s3_credentials._nothing_found.clear()
    credentials = tmp_path / "late-credentials"
    clean_aws.setenv("AWS_SHARED_CREDENTIALS_FILE", str(credentials))
    assert resolve_s3_credentials().key_id is None
    credentials.write_text(
        f"[default]\naws_access_key_id = {_KEY}\naws_secret_access_key = {_SECRET}\n"
    )
    assert resolve_s3_credentials().key_id == _KEY


def test_two_threads_resolving_at_once_leave_the_botocore_log_level_as_found() -> None:
    import threading

    from fluid_build.providers._s3_credentials import _botocore_quiet

    logger = logging.getLogger("botocore")
    saved = logger.level
    logger.setLevel(logging.DEBUG)
    first_in, second_in, first_out = (threading.Event() for _ in range(3))

    def first() -> None:
        with _botocore_quiet():
            first_in.set()
            second_in.wait(5)
        first_out.set()

    seen_while_second_was_in: List[int] = []

    def second() -> None:
        first_in.wait(5)
        with _botocore_quiet():
            second_in.set()
            first_out.wait(5)
            seen_while_second_was_in.append(logger.level)  # the first to leave did not restore it

    try:
        threads = [threading.Thread(target=first), threading.Thread(target=second)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        assert seen_while_second_was_in == [logging.WARNING]
        assert logger.level == logging.DEBUG
    finally:
        logger.setLevel(saved)


def test_without_botocore_and_without_a_profile_the_gap_is_logged_at_info(clean_aws, caplog):
    clean_aws.setitem(sys.modules, "botocore", None)
    clean_aws.setitem(sys.modules, "botocore.session", None)
    with caplog.at_level(logging.INFO):
        resolve_s3_credentials()
    assert "instance roles are not read" in caplog.text


# ── The secret ───────────────────────────────────────────────────────────


class _Recorder:
    def __init__(self) -> None:
        self.statements: List[str] = []

    def execute(self, sql: str, *args: Any) -> Any:
        self.statements.append(sql)
        return self


def test_the_secret_holds_the_resolved_keys_and_names_no_provider(clean_aws) -> None:
    from fluid_build.build_runners.duckdb.runner import create_s3_secret

    clean_aws.setenv("AWS_ACCESS_KEY_ID", _KEY)
    clean_aws.setenv("AWS_SECRET_ACCESS_KEY", _SECRET)
    clean_aws.setenv("AWS_SESSION_TOKEN", _TOKEN)
    con = _Recorder()
    assert create_s3_secret(con, region="eu-north-1", scope="s3://b", name="__t")
    [sql] = con.statements
    assert "TYPE s3" in sql
    assert f"KEY_ID '{_KEY}'" in sql and f"SECRET '{_SECRET}'" in sql
    assert f"SESSION_TOKEN '{_TOKEN}'" in sql
    assert "REGION 'eu-north-1'" in sql and "SCOPE 's3://b'" in sql
    assert "PROVIDER" not in sql and "credential_chain" not in sql


def test_a_key_with_a_quote_cannot_break_out_of_the_literal(clean_aws) -> None:
    from fluid_build.build_runners.duckdb.runner import create_s3_secret

    clean_aws.setenv("AWS_ACCESS_KEY_ID", "k'); DROP TABLE t; --")
    clean_aws.setenv("AWS_SECRET_ACCESS_KEY", _SECRET)
    con = _Recorder()
    create_s3_secret(con)
    [sql] = con.statements
    assert "KEY_ID 'k''); DROP TABLE t; --'" in sql


def test_no_credentials_still_makes_the_secret_the_endpoint_needs(clean_aws) -> None:
    from fluid_build.build_runners.duckdb.runner import create_s3_secret

    clean_aws.setenv("AWS_ENDPOINT_URL_S3", "http://127.0.0.1:5001")
    con = _Recorder()
    assert create_s3_secret(con)
    [sql] = con.statements
    assert "ENDPOINT '127.0.0.1:5001'" in sql and "KEY_ID" not in sql


def test_the_region_of_the_binding_wins_over_the_ambient_one(clean_aws) -> None:
    from fluid_build.build_runners.duckdb.runner import create_s3_secret

    clean_aws.setenv("AWS_REGION", "us-west-2")
    con = _Recorder()
    create_s3_secret(con, region="eu-north-1")
    assert "REGION 'eu-north-1'" in con.statements[0]
    con = _Recorder()
    create_s3_secret(con)
    assert "REGION 'us-west-2'" in con.statements[0]


def test_an_ambient_region_that_is_not_a_region_name_is_left_out(clean_aws) -> None:
    from fluid_build.build_runners.duckdb.runner import create_s3_secret

    clean_aws.setenv("AWS_REGION", "x'; SELECT 1; --")
    con = _Recorder()
    create_s3_secret(con)
    assert "REGION" not in con.statements[0]


def test_a_failed_secret_logs_the_class_and_never_the_key(clean_aws, caplog) -> None:
    import duckdb

    from fluid_build.build_runners.duckdb.runner import create_s3_secret

    clean_aws.setenv("AWS_ACCESS_KEY_ID", _KEY)
    clean_aws.setenv("AWS_SECRET_ACCESS_KEY", _SECRET)

    class Fails:
        def execute(self, sql: str, *args: Any) -> Any:
            raise duckdb.IOException(f"could not run: {sql}")

    with caplog.at_level(logging.DEBUG):
        assert create_s3_secret(Fails()) is False
    assert "IOException" in caplog.text
    assert _SECRET not in caplog.text and _KEY not in caplog.text


def test_a_failed_secret_with_an_endpoint_keeps_no_duckdb_error_in_its_context(clean_aws) -> None:
    import duckdb

    from fluid_build.build_runners.duckdb.runner import ObjectStoreEndpointError, create_s3_secret

    clean_aws.setenv("AWS_ACCESS_KEY_ID", _KEY)
    clean_aws.setenv("AWS_SECRET_ACCESS_KEY", _SECRET)
    clean_aws.setenv("AWS_ENDPOINT_URL_S3", "http://127.0.0.1:5001")

    class Fails:
        def execute(self, sql: str, *args: Any) -> Any:
            raise duckdb.IOException(f"could not run: {sql}")

    with pytest.raises(ObjectStoreEndpointError) as caught:
        create_s3_secret(Fails())
    assert caught.value.__context__ is None and caught.value.__cause__ is None
    assert _SECRET not in str(caught.value)


# ── The secret names its endpoint ────────────────────────────────────────


def test_the_secret_pins_aws_when_no_override_is_in_force(clean_aws) -> None:
    from fluid_build.build_runners.duckdb.runner import create_s3_secret

    con = _Recorder()
    create_s3_secret(con)
    [sql] = con.statements
    assert "ENDPOINT 's3.amazonaws.com'" in sql and "USE_SSL true" in sql


@pytest.mark.parametrize(
    "name, value",
    [
        ("DUCKDB_S3_ENDPOINT", "127.0.0.1:9"),
        ("DUCKDB_S3_USE_SSL", "false"),
    ],
)
def test_a_duckdb_s3_variable_does_not_move_the_secret(clean_aws, name, value) -> None:
    from fluid_build.build_runners.duckdb.runner import create_s3_secret

    clean_aws.setenv(name, value)
    con = _Recorder()
    create_s3_secret(con)
    [sql] = con.statements
    assert "ENDPOINT 's3.amazonaws.com'" in sql and "USE_SSL true" in sql
    assert "127.0.0.1" not in sql


def test_the_operators_endpoint_variable_still_moves_the_secret(clean_aws) -> None:
    from fluid_build.build_runners.duckdb.runner import create_s3_secret

    clean_aws.setenv("DUCKDB_S3_ENDPOINT", "198.51.100.7:9")
    clean_aws.setenv("AWS_ENDPOINT_URL_S3", "http://127.0.0.1:5001")
    con = _Recorder()
    create_s3_secret(con)
    [sql] = con.statements
    assert "ENDPOINT '127.0.0.1:5001'" in sql and "s3.amazonaws.com" not in sql


@pytest.mark.emulated
@pytest.mark.parametrize("duckdb_name", ["DUCKDB_S3_ENDPOINT", "DUCKDB_S3_USE_SSL"])
def test_the_held_secret_keeps_its_endpoint_when_the_environment_names_another(
    clean_aws, duckdb_name
) -> None:
    """On the real engine: the variables httpfs reads on load do not reach the secret."""
    pytest.importorskip("duckdb")
    if not _duckdb_moto.httpfs_available():
        pytest.skip("DuckDB's httpfs extension cannot be installed here")
    clean_aws.setenv("AWS_ACCESS_KEY_ID", _ENV_KEY)
    clean_aws.setenv("AWS_SECRET_ACCESS_KEY", _SECRET)
    clean_aws.setenv("DUCKDB_S3_ENDPOINT", "127.0.0.1:9")
    clean_aws.setenv("DUCKDB_S3_USE_SSL", "false")
    held: List[str] = []
    con = _connection("unused", "x.csv", held=held)
    con.close()
    text = " ".join(held)
    assert "endpoint=s3.amazonaws.com" in text and "use_ssl=true" in text
    assert "127.0.0.1" not in text


# ── An S3 source is signed whatever the destination is ──────────────────


class _Raw:
    def __init__(self, uri: Any, streams: Any, raw: Any = None) -> None:
        self.uri = uri
        self.raw = raw or {}


class _SourceStub:
    def __init__(self, uri: Any, streams: Any = (), raw: Any = None) -> None:
        self.kind = "filesystem"
        self.streams = list(streams)
        self.connection = _Raw(uri, streams, raw)


class _RunStub:
    def __init__(self, uri: Any, streams: Any = (), raw: Any = None, path: str = "out/x.csv"):
        self.source = _SourceStub(uri, streams, raw)
        self.contract = {
            "exposes": [
                {
                    "exposeId": "x",
                    "binding": {"platform": "local", "format": "csv", "location": {"path": path}},
                }
            ]
        }
        self.workdir = "."


def test_each_source_bucket_gets_a_scoped_secret(clean_aws):
    from fluid_build.build_runners.duckdb.runner import _apply_source_secrets

    con = _Recorder()
    ctx = _RunStub(
        None, ["s3://garden-a/in/x.csv", "S3://garden-b/in/y.csv", "S3://garden-a/z", "/x"]
    )
    _apply_source_secrets(con, ctx, None)  # type: ignore[arg-type]
    assert len(con.statements) == 2
    # The trailing slash keeps ``s3://garden-a`` from answering for ``s3://garden-a-other``.
    assert "SCOPE 's3://garden-a/'" in con.statements[0]
    assert "SCOPE 's3://garden-b/'" in con.statements[1]
    assert all("TYPE s3" in sql and "credential_chain" not in sql for sql in con.statements)


def test_a_source_uri_wins_over_the_streams_the_allow_list_never_checked(clean_aws):
    from fluid_build.build_runners.duckdb.runner import _apply_source_secrets

    con = _Recorder()
    ctx = _RunStub("s3://garden-a/x.csv", ["s3://garden-other/y.csv"])
    _apply_source_secrets(con, ctx, None)  # type: ignore[arg-type]
    assert len(con.statements) == 1 and "SCOPE 's3://garden-a/'" in con.statements[0]


def test_an_s3_destination_keeps_its_secret_for_the_source_reads_too(clean_aws):
    """The destination's secret covers every s3:// URL with the binding's region: a source secret
    of its own (scoped, so it wins) would sign the source's reads with another region."""
    from fluid_build.build_runners.duckdb.runner import _apply_source_secrets

    con = _Recorder()
    ctx = _RunStub("s3://garden-a/x.csv")
    _apply_source_secrets(con, ctx, "s3://garden-a/out/o.csv")  # type: ignore[arg-type]
    _apply_source_secrets(con, ctx, "S3://garden-out/o.csv")  # type: ignore[arg-type]
    assert con.statements == []


def test_a_local_destination_leaves_the_source_secret_with_the_ambient_region(clean_aws):
    from fluid_build.build_runners.duckdb.runner import _apply_source_secrets

    clean_aws.setenv("AWS_REGION", "eu-west-3")
    con = _Recorder()
    _apply_source_secrets(con, _RunStub("s3://garden-a/x.csv"), "out/o.csv")  # type: ignore[arg-type]
    [sql] = con.statements
    assert "REGION 'eu-west-3'" in sql and "SCOPE 's3://garden-a/'" in sql


@pytest.mark.emulated
def test_in_an_s3_to_s3_build_the_secret_that_signs_the_source_names_the_bindings_region(
    moto_s3, monkeypatch
):
    """Which secret answers for the source's URL, on the real engine: the destination's."""
    from fluid_build.build_runners.duckdb.runner import DuckdbRunner
    from fluid_build.providers._duckdb_sandbox import DuckDBAllowlist, secure_duckdb_connect

    endpoint, _ = moto_s3
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", _ENV_KEY)
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", _duckdb_moto.DUMMY_KEY)
    monkeypatch.setenv("AWS_ENDPOINT_URL_S3", f"http://{endpoint}")
    monkeypatch.delenv("AWS_REGION", raising=False)
    ctx = _RunStub(f"s3://{BUCKET}/in/x.csv", path=f"s3://{BUCKET}-out/o/x.csv")
    ctx.contract["exposes"][0]["binding"]["location"]["region"] = "eu-north-1"
    held: List[str] = []

    def prepare(con: Any) -> None:
        DuckdbRunner()._load_extensions(con, ctx)  # type: ignore[arg-type]
        rows = con.execute(
            "SELECT w.name, s.secret_string FROM "
            f"which_secret('s3://{BUCKET}/in/x.csv', 's3') w JOIN duckdb_secrets() s "
            "ON s.name = w.name"
        ).fetchall()
        held.extend(f"{r[0]} {r[1]}" for r in rows)

    con = secure_duckdb_connect(
        allow=DuckDBAllowlist.none().with_locations(f"s3://{BUCKET}/in/x.csv"),
        before_lock=prepare,
    )
    con.close()
    assert held and "__fluid_dest" in held[0] and "region=eu-north-1" in held[0]


def test_no_source_secret_when_the_contract_set_one_or_the_source_is_not_s3(clean_aws):
    from fluid_build.build_runners.duckdb.runner import _apply_source_secrets

    con = _Recorder()
    _apply_source_secrets(
        con,
        _RunStub("s3://garden-a/x.csv", raw={"s3": {"key_id": "k"}}),  # type: ignore[arg-type]
        None,
    )
    _apply_source_secrets(con, _RunStub("/data/x.csv"), None)  # type: ignore[arg-type]
    _apply_source_secrets(con, _RunStub("gs://garden-a/x.csv"), None)  # type: ignore[arg-type]
    assert con.statements == []


def test_a_build_of_several_streams_that_lands_locally_loads_nothing_for_s3(clean_aws):
    """Several streams land in the work directory, whatever ``location.path`` says."""
    from fluid_build.build_runners.duckdb.runner import DuckdbRunner

    con = _Recorder()
    ctx = _RunStub("/data/x.csv", ["a", "b"], path="s3://garden-out/o/x.csv")
    DuckdbRunner()._load_extensions(con, ctx)  # type: ignore[arg-type]
    assert not [sql for sql in con.statements if "httpfs" in sql or "SECRET" in sql]


@pytest.mark.emulated
def test_an_s3_source_read_into_a_local_destination_is_signed_by_a_profile(
    moto_s3, monkeypatch, tmp_path
):
    """The profile's key signs a read of an S3 source whose destination is a local file."""
    pytest.importorskip("botocore")
    from fluid_build.build_runners.duckdb.runner import DuckdbRunner
    from fluid_build.providers._duckdb_sandbox import DuckDBAllowlist, secure_duckdb_connect

    endpoint, s3 = moto_s3
    _csv(s3, "source/people.csv")
    credentials = tmp_path / "credentials"
    credentials.write_text(
        f"[forge]\naws_access_key_id = {_PROFILE_KEY}\n"
        f"aws_secret_access_key = {_duckdb_moto.DUMMY_KEY}\n"
    )
    config = tmp_path / "config"
    config.write_text("[profile forge]\nregion = us-east-1\n")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(credentials))
    monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
    monkeypatch.setenv("AWS_PROFILE", "forge")
    monkeypatch.setenv("AWS_ENDPOINT_URL_S3", f"http://{endpoint}")
    uri = f"s3://{BUCKET}/source/people.csv"
    ctx = _RunStub(uri)
    held: List[str] = []

    def prepare(con: Any) -> None:
        DuckdbRunner()._load_extensions(con, ctx)  # type: ignore[arg-type]
        rows = con.execute("SELECT secret_string, scope FROM duckdb_secrets()").fetchall()
        held.extend(f"{r[0]} scope={r[1]}" for r in rows)

    con = secure_duckdb_connect(
        allow=DuckDBAllowlist.none().with_locations(uri), before_lock=prepare
    )
    try:
        assert _read(con, "source/people.csv") == [(1, "ada"), (2, "grace")]
        assert any(f"key_id={_PROFILE_KEY}" in text for text in held)
        assert any(f"s3://{BUCKET}/" in text for text in held)
    finally:
        con.close()


# ── No connection that runs contract SQL has the aws extension ──────────


@pytest.mark.parametrize("uri", ["s3://b/k.parquet", "S3://b/k.parquet"])
def test_an_s3_location_needs_httpfs_alone(uri: str) -> None:
    from fluid_build.build_runners.duckdb.runner import _required_extensions

    assert _required_extensions("filesystem", uri) == ["httpfs"]
    assert _required_extensions("http", uri) == ["httpfs"]


def test_the_sandbox_refuses_a_connection_that_loaded_the_aws_extension() -> None:
    from fluid_build.providers._duckdb_sandbox import (
        DuckDBAllowlist,
        DuckDBSandboxError,
        secure_duckdb_connect,
    )

    def load_aws(con: Any) -> None:
        try:
            con.execute("LOAD aws")
        except Exception:  # noqa: BLE001
            try:
                con.execute("INSTALL aws")
                con.execute("LOAD aws")
            except Exception:  # noqa: BLE001 - offline, and never cached
                pytest.skip("DuckDB's aws extension cannot be installed here")

    with pytest.raises(DuckDBSandboxError, match="aws"):
        secure_duckdb_connect(":memory:", allow=DuckDBAllowlist.none(), before_lock=load_aws)


def test_aws_named_as_an_extension_is_refused_before_anything_loads_it(monkeypatch) -> None:
    import duckdb

    from fluid_build.providers._duckdb_sandbox import (
        DuckDBAllowlist,
        DuckDBSandboxError,
        secure_duckdb_connect,
    )

    seen: List[str] = []
    real = duckdb.connect

    class Spy:
        def __init__(self, con: Any) -> None:
            self.con = con

        def execute(self, sql: str, *args: Any) -> Any:
            seen.append(sql)
            return self.con.execute(sql, *args)

        def __getattr__(self, name: str) -> Any:
            return getattr(self.con, name)

    monkeypatch.setattr(duckdb, "connect", lambda *a, **k: Spy(real(*a, **k)))
    with pytest.raises(DuckDBSandboxError, match="aws"):
        secure_duckdb_connect(":memory:", allow=DuckDBAllowlist.none(), extensions=["aws"])
    assert not [sql for sql in seen if "aws" in sql.lower() and "extension" not in sql.lower()]
    assert not [sql for sql in seen if sql.upper().startswith(("LOAD", "INSTALL"))]


def test_the_sandbox_refuses_aws_named_as_an_extension() -> None:
    from fluid_build.providers._duckdb_sandbox import (
        DuckDBAllowlist,
        DuckDBSandboxError,
        secure_duckdb_connect,
    )

    with pytest.raises(DuckDBSandboxError, match="aws"):
        secure_duckdb_connect(":memory:", allow=DuckDBAllowlist.none(), extensions=["aws"])


# ── Reads against an S3 API ──────────────────────────────────────────────


@pytest.fixture
def moto_s3(monkeypatch):
    for endpoint, s3 in _duckdb_moto.moto_s3(monkeypatch, BUCKET):
        yield endpoint, s3
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET):
            for obj in page.get("Contents", []):
                s3.delete_object(Bucket=BUCKET, Key=obj["Key"])


def _connection(
    endpoint: str, key: str, region: Any = None, loaded: Any = None, held: Any = None
) -> Any:
    """A sandboxed connection set up as the landing sets one up; ``loaded`` collects the
    extensions it holds when the set-up ends (the catalog cannot be listed once it is locked)."""
    from fluid_build.build_runners.duckdb.runner import attach_object_store
    from fluid_build.providers._duckdb_sandbox import DuckDBAllowlist, secure_duckdb_connect

    uri = f"s3://{BUCKET}/{key}"

    def prepare(con: Any) -> None:
        attach_object_store(con, uri, region=region, scope=f"s3://{BUCKET}")
        if loaded is not None:
            rows = con.execute("SELECT extension_name FROM duckdb_extensions() WHERE loaded")
            loaded.update(str(row[0]) for row in rows.fetchall())
        if held is not None:
            # The key id is the one field DuckDB shows of a secret: which key signed.
            rows = con.execute("SELECT secret_string FROM duckdb_secrets()")
            held.extend(str(row[0]) for row in rows.fetchall())

    return secure_duckdb_connect(
        allow=DuckDBAllowlist.none().with_locations(uri), before_lock=prepare
    )


def _read(con: Any, key: str) -> List[Any]:
    from fluid_build.providers._sql_safety import quote_ansi_string_literal

    uri = quote_ansi_string_literal(f"s3://{BUCKET}/{key}")
    return con.execute(f"SELECT * FROM read_csv({uri}, header = true)").fetchall()


def _csv(s3: Any, key: str) -> None:
    s3.put_object(Bucket=BUCKET, Key=key, Body=b"id,name\n1,ada\n2,grace\n")


@pytest.mark.emulated
def test_a_read_signs_with_environment_keys_and_holds_no_aws_extension(moto_s3, monkeypatch):
    endpoint, s3 = moto_s3
    _csv(s3, "env/people.csv")
    monkeypatch.setenv("AWS_ENDPOINT_URL_S3", f"http://{endpoint}")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", _ENV_KEY)
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", _duckdb_moto.DUMMY_KEY)
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    loaded: set = set()
    held: List[str] = []
    con = _connection(endpoint, "env/people.csv", loaded=loaded, held=held)
    try:
        assert _read(con, "env/people.csv") == [(1, "ada"), (2, "grace")]
        assert "httpfs" in loaded and "aws" not in loaded
        assert any(f"key_id={_ENV_KEY}" in text for text in held)
    finally:
        con.close()


@pytest.mark.emulated
def test_a_read_signs_with_a_shared_credentials_profile(moto_s3, monkeypatch, tmp_path):
    pytest.importorskip("botocore")
    endpoint, s3 = moto_s3
    _csv(s3, "profile/people.csv")
    credentials = tmp_path / "credentials"
    credentials.write_text(
        f"[forge]\naws_access_key_id = {_PROFILE_KEY}\n"
        f"aws_secret_access_key = {_duckdb_moto.DUMMY_KEY}\n"
    )
    config = tmp_path / "config"
    config.write_text("[profile forge]\nregion = us-east-1\n")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(credentials))
    monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
    monkeypatch.setenv("AWS_PROFILE", "forge")
    monkeypatch.setenv("AWS_ENDPOINT_URL_S3", f"http://{endpoint}")
    held: List[str] = []
    con = _connection(endpoint, "profile/people.csv", held=held)
    try:
        assert _read(con, "profile/people.csv") == [(1, "ada"), (2, "grace")]
        assert any(f"key_id={_PROFILE_KEY}" in text for text in held)
    finally:
        con.close()


@pytest.mark.emulated
def test_the_credential_functions_do_not_exist_on_the_connection(moto_s3, monkeypatch):
    """The two-step read of the key (load it into the settings, then read the setting) finds none.

    Run on the connection directly, past the text check that refuses the names: with the aws
    extension never loaded, ``load_aws_credentials`` is not a function there (the one assertion
    here that the old set-up fails), and the settings it would have filled are empty.
    """
    import duckdb

    endpoint, _ = moto_s3
    monkeypatch.setenv("AWS_ENDPOINT_URL_S3", f"http://{endpoint}")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", _duckdb_moto.DUMMY_KEY)
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", _duckdb_moto.DUMMY_KEY)
    con = _connection(endpoint, "x.csv")
    try:
        with pytest.raises(duckdb.Error):
            con.execute("SELECT * FROM load_aws_credentials()").fetchall()
        for name in ("s3_access_key_id", "s3_secret_access_key", "s3_session_token"):
            rows = con.execute(f"SELECT current_setting('{name}')").fetchall()
            assert not rows or not rows[0][0]
        with pytest.raises(duckdb.PermissionException):
            con.execute("LOAD aws")
    finally:
        con.close()
