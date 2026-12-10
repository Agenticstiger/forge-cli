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
        with pytest.raises(duckdb.Error):
            con.execute("LOAD aws")
    finally:
        con.close()
