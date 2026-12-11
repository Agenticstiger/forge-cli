# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid verify`` reads an ``s3://`` output of a local-platform contract as an object.

A local-platform expose whose ``location.path`` is ``s3://bucket/key.parquet`` lands through
DuckDB into an S3-compatible store. ``verify`` wrapped that location in ``Path``, which folds
``s3://`` into ``s3:/``, and then looked for it on disk: "Output file not found:
s3:/bucket/key.parquet". It now reads the object through the object-store set-up the landing
uses, and runs the same checks on it. No network: the connection is a stand-in that reads a
local file where the object would be.
"""

from __future__ import annotations

import importlib
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, List

import pytest

from fluid_build.cli import verify as verify_cmd

# Imported before any patch: it binds the sandbox's connect function by name when first loaded.
importlib.import_module("fluid_build.build_runners.duckdb.runner")
importlib.import_module("fluid_build.providers.local.local")

pytestmark = pytest.mark.usefixtures("no_ambient_aws_identity")


duckdb = pytest.importorskip("duckdb")

# A glob in an S3 location is refused on DuckDB 1.5.x (it reads it literally there).
_NEEDS_S3_GLOBS = pytest.mark.skipif(
    int(duckdb.__version__.split(".")[0]) < 2, reason="S3 globs need DuckDB 2.x"
)

URI = "s3://library-shelves/catalog/books.parquet"


@dataclass
class _Standin:
    """A DuckDB connection that answers for the object from a local file."""

    local: Path
    uri: str
    seen: List[str] = field(default_factory=list)
    _real: Any = field(default_factory=duckdb.connect)

    def _swap(self, sql: str) -> str:
        self.seen.append(sql)
        return sql.replace(self.uri, self.local.as_posix())

    def sql(self, sql: str) -> Any:
        return self._real.sql(self._swap(sql))

    def execute(self, sql: str, *args: Any) -> Any:
        return self._real.execute(self._swap(sql), *args)

    def close(self) -> None:
        self._real.close()


@pytest.fixture
def object_store(monkeypatch, tmp_path):
    """Patch the DuckDB sandbox and the landing's object-store helper; record their use."""
    local = tmp_path / "books.parquet"
    duckdb.connect().execute(
        f"COPY (SELECT 1 AS id, 'Dune' AS title UNION ALL SELECT 2, 'Emma') "
        f"TO '{local.as_posix()}' (FORMAT parquet)"
    )
    calls: dict = {"allow": [], "attach": [], "connections": []}

    def connect(database=":memory:", *, allow, before_lock=None, **_kwargs):
        calls["allow"].append(allow)
        if before_lock is not None:
            before_lock(object())
        con = _Standin(local, URI)
        calls["connections"].append(con)
        return con

    def attach(con, uri, **options):
        calls["attach"].append({"uri": uri, **options})

    monkeypatch.setattr("fluid_build.providers._duckdb_sandbox.secure_duckdb_connect", connect)
    monkeypatch.setattr("fluid_build.build_runners.duckdb.runner.attach_object_store", attach)
    return calls


def _expose(path: str, *, columns=("id", "title"), extra=None) -> dict:
    expose = {
        "exposeId": "books",
        "binding": {
            "platform": "local",
            "format": "parquet",
            "location": {"path": path, "region": "eu-north-1"},
        },
        "contract": {"schema": [{"name": name, "type": "string"} for name in columns]},
    }
    expose.update(extra or {})
    return expose


def _verify(expose: dict) -> dict:
    return verify_cmd._verify_local_file(
        "books", expose, "parquet", anchor_dir=Path("/does/not/exist")
    )


def test_an_s3_location_is_read_as_an_object_with_its_uri_unchanged(object_store):
    result = _verify(_expose(URI))
    assert result["status"] == "match", result
    assert result["path"] == URI
    assert result["row_count"] == 2
    assert result["actual_columns"] == ["id", "title"]
    assert result["dimensions"]["schema_structure"]["status"] == "match"
    assert any(f"read_parquet('{URI}')" in sql for sql in object_store["connections"][0].seen)


def test_an_upper_case_scheme_is_read_in_lower_case(object_store):
    declared = "S3://library-shelves/catalog/books.parquet"
    result = _verify(_expose(declared))
    assert result["status"] == "match", result
    assert object_store["attach"][0]["uri"] == URI
    assert any(f"read_parquet('{URI}')" in sql for sql in object_store["connections"][0].seen)


def test_the_object_is_read_through_the_landings_object_store_setup(object_store):
    _verify(_expose(URI))
    assert object_store["attach"] == [
        {"uri": URI, "region": "eu-north-1", "scope": "s3://library-shelves/catalog"}
    ]
    (allow,) = object_store["allow"]
    assert allow.remote_prefixes == ("s3://library-shelves/catalog/",)
    assert not allow.paths and not allow.dirs


def test_a_bucket_the_operator_did_not_list_is_refused_before_any_attach(object_store, monkeypatch):
    monkeypatch.setenv("FLUID_OBJECT_STORE_ALLOWLIST", "s3://garden-lake")
    result = _verify(_expose(URI))
    assert result["status"] == "error"
    assert "FLUID_OBJECT_STORE_ALLOWLIST" in result["error"]
    assert "library-shelves" in result["error"]
    assert object_store["attach"] == [] and object_store["connections"] == []


def test_a_listed_bucket_is_attached_as_before(object_store, monkeypatch):
    monkeypatch.setenv("FLUID_OBJECT_STORE_ALLOWLIST", "s3://library-shelves")
    assert _verify(_expose(URI))["status"] == "match"
    assert len(object_store["attach"]) == 1


def test_an_s3_location_never_takes_the_local_file_branch(object_store, monkeypatch):
    looked_up: List[str] = []

    def recording(real):
        def look(self, *args, **kwargs):
            looked_up.append(str(self))
            return real(self, *args, **kwargs)

        return look

    with monkeypatch.context() as patched:
        patched.setattr(Path, "exists", recording(Path.exists))
        patched.setattr(Path, "is_file", recording(Path.is_file))
        result = _verify(_expose(URI))
    assert result["status"] == "match"
    assert not [path for path in looked_up if "s3" in path or "library-shelves" in path], looked_up


def test_the_same_checks_run_on_the_object(object_store):
    result = _verify(_expose(URI, columns=("id", "title", "isbn")))
    assert result["status"] == "mismatch"
    assert result["dimensions"]["schema_structure"]["missing_fields"] == ["isbn"]
    assert str(result["severity"]).upper().count("CRITICAL")


def test_the_masking_checks_run_on_the_object(object_store):
    expose = _expose(
        URI,
        extra={
            "policy": {
                "privacy": {"masking": [{"column": "title", "strategy": "hash"}]},
            }
        },
    )
    result = _verify(expose)
    assert "masking" in result["dimensions"], result["dimensions"]


def test_a_failed_object_read_names_the_uri_and_no_endpoint(object_store, monkeypatch):
    monkeypatch.setenv("AWS_ENDPOINT_URL_S3", "http://127.0.0.1:9999")

    def broken(*_a, **_k):
        raise OSError(
            "HTTP GET error on http://127.0.0.1:9999/library-shelves/catalog/books.parquet"
        )

    monkeypatch.setattr("fluid_build.providers._duckdb_sandbox.secure_duckdb_connect", broken)
    result = _verify(_expose(URI))
    assert result["status"] == "error"
    assert URI in result["error"]
    assert "127.0.0.1" not in result["error"]


@pytest.mark.parametrize(
    "uri",
    [
        "s3://library-shelves/books.parquet",
        "s3://library-shelves/catalog/2026/books.parquet",
        pytest.param("s3://library-shelves/catalog/2026/*.parquet", marks=_NEEDS_S3_GLOBS),
        "s3://library-shelves/catalog/books.csv.gz",
    ],
    ids=["file", "nested-key", "glob", "csv-gz"],
)
def test_the_grant_is_the_one_the_landing_gives_for_the_same_uri(uri, monkeypatch):
    from fluid_build.providers._duckdb_sandbox import DuckDBAllowlist

    granted: List[Any] = []

    def connect(database=":memory:", *, allow, before_lock=None, **_kwargs):
        granted.append(allow)
        raise OSError("stop here")

    monkeypatch.setattr("fluid_build.providers._duckdb_sandbox.secure_duckdb_connect", connect)
    result = _verify(_expose(uri))
    assert result["status"] == "error"
    # build_runners/duckdb/runner.py grants a remote destination with ``with_locations``.
    assert granted == [DuckDBAllowlist.none().with_locations(uri)]
    (allow,) = granted
    assert allow.remote_prefixes and not allow.paths and not allow.dirs


def _httpfs_loadable() -> bool:
    """Whether the extension loads as installed: nothing is downloaded."""
    with closing(duckdb.connect()) as con:
        try:
            con.execute("LOAD httpfs")
        except duckdb.Error:
            return False
    return True


@pytest.mark.parametrize(
    "uri",
    [
        "s3://library-shelves/catalog/books.parquet",
        pytest.param("s3://library-shelves/catalog/*.parquet", marks=_NEEDS_S3_GLOBS),
    ],
    ids=["file-under-a-directory", "glob"],
)
def test_the_real_sandbox_lets_the_read_reach_the_store(uri, monkeypatch):
    """No stand-in: the read passes the permission check and fails on the connection."""
    if not _httpfs_loadable():
        pytest.skip("the httpfs extension cannot be loaded offline")
    monkeypatch.setenv("AWS_ENDPOINT_URL", "http://127.0.0.1:1")
    monkeypatch.delenv("AWS_ENDPOINT_URL_S3", raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIA" + "FAKEFAKEFAKE0000")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "fake-secret-for-the-offline-test")
    monkeypatch.setenv("AWS_REGION", "eu-north-1")
    monkeypatch.delenv("AWS_SESSION_TOKEN", raising=False)
    result = _verify(_expose(uri))
    assert result["status"] == "error", result
    assert "PermissionException" not in result["error"], result["error"]
    assert "Output file not found" not in result["error"]
    assert uri in result["error"]


def test_a_failed_object_read_does_not_blank_words_for_a_short_registered_value(
    object_store, monkeypatch
):
    from fluid_build.observability import secret_redactor

    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")
    secret_redactor.register_secret("test", credential_key=True)

    def broken(*_a, **_k):
        raise OSError("no test data under catalog/test/books.parquet")

    monkeypatch.setattr("fluid_build.providers._duckdb_sandbox.secure_duckdb_connect", broken)
    result = _verify(_expose(URI))
    assert "no test data under catalog/test/books.parquet" in result["error"]


def test_a_failed_object_read_does_not_claim_the_object_is_missing(object_store, monkeypatch):
    def broken(*_a, **_k):
        raise OSError("connection refused")

    monkeypatch.setattr("fluid_build.providers._duckdb_sandbox.secure_duckdb_connect", broken)
    result = _verify(_expose(URI))
    assert result["status"] == "error"
    assert result["exists"] is None
    assert result["path"] == URI


def test_the_console_says_what_is_checked_on_an_object(object_store, capsys):
    result = _verify(_expose(URI))
    verify_cmd._render_local_file_result(result, False)
    out = " ".join(capsys.readouterr().out.split())
    assert "Data types, constraints: not checked (column names, row count and" in out
    assert "masked-value shapes of the object read through the store only)" in out
    assert "not checked for local files" not in out
