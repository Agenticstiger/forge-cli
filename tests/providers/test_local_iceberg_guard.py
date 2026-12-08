# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What the local Iceberg writer takes from a catalogue server: storage settings only.

The contract names the catalogue, so the server's replies never configure what this
process loads, signs or sends. Every test talks to a small server on 127.0.0.1.
"""

from __future__ import annotations

import json
import os
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

import pytest

pytest.importorskip("pyiceberg")
pytest.importorskip("pyarrow")

from fluid_build.providers.local import _iceberg_pyiceberg as writer_mod  # noqa: E402
from fluid_build.providers.local.iceberg_publish import (  # noqa: E402
    IcebergColumn,
    IcebergPublishError,
    PublishTarget,
)

pytestmark = pytest.mark.unit

NEEDS_CREDENTIALS = "this catalogue needs credentials, and the local writer sends none yet"
TABLE_PATH = "/v1/namespaces/iceberg/tables/loans"


class Catalogue:
    """A catalogue server that answers what each test tells it to."""

    def __init__(self) -> None:
        self.config: Dict[str, Any] = {"defaults": {}, "overrides": {}}
        self.replies: Dict[str, Tuple[int, Any, Dict[str, str]]] = {}
        self.requests: List[Tuple[str, str, Dict[str, str]]] = []
        self.delay = 0.0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def _answer(self) -> None:
                path = self.path.split("?")[0]
                outer.requests.append((self.command, path, dict(self.headers)))
                length = int(self.headers.get("Content-Length") or 0)
                sent = self.rfile.read(length) if length else b""
                if outer.delay:
                    time.sleep(outer.delay)
                status, body, headers = outer.replies.get(
                    path,
                    (
                        (200, outer.config, {})
                        if path == "/v1/config"
                        else (404, {"error": {"message": "none", "type": "X", "code": 404}}, {})
                    ),
                )
                made = outer.reply(self.command, path, sent)
                if made is not None:
                    status, body, headers = made[0], made[1], {}
                data = (body if isinstance(body, str) else json.dumps(body)).encode()
                try:
                    self.send_response(status)
                    for key, value in headers.items():
                        self.send_header(key, value)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    if self.command != "HEAD":
                        self.wfile.write(data)
                except OSError:
                    pass  # the client gave up

            do_GET = do_POST = do_HEAD = do_DELETE = _answer

            def log_message(self, *args: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def reply(self, method: str, path: str, body: bytes) -> Optional[Tuple[int, Any]]:
        """A reply computed from what was asked, or ``None`` for the prepared one."""
        return None

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def server() -> Iterator[Catalogue]:
    fake = Catalogue()
    yield fake
    fake.close()


@pytest.fixture(autouse=True)
def _own_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in ("NETRC", "NO_PROXY", "no_proxy", "HTTP_PROXY", "http_proxy", "HTTPS_PROXY"):
        monkeypatch.delenv(name, raising=False)


def _target(url: str, kind: str = "rest", warehouse: str = "library") -> PublishTarget:
    return PublishTarget(
        expose_id="loans",
        kind=kind,
        uri=url,
        warehouse=warehouse,
        namespace="iceberg",
        table="loans",
        columns=(IcebergColumn("loan_id", "int", False),),
    )


def _connect(server: Catalogue):
    return writer_mod.guarded_rest_catalog(_target(server.url))


def _table_reply(
    properties: Optional[Dict[str, str]] = None,
    *,
    location: str = "s3://shelf/iceberg/loans",
    metadata_location: Optional[str] = "s3://shelf/iceberg/loans/metadata/v1.json",
    config: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    from pyiceberg.partitioning import UNPARTITIONED_PARTITION_SPEC
    from pyiceberg.schema import Schema
    from pyiceberg.table.metadata import new_table_metadata
    from pyiceberg.table.sorting import UNSORTED_SORT_ORDER
    from pyiceberg.types import IntegerType, NestedField

    metadata = new_table_metadata(
        schema=Schema(NestedField(1, "loan_id", IntegerType(), required=False)),
        partition_spec=UNPARTITIONED_PARTITION_SPEC,
        sort_order=UNSORTED_SORT_ORDER,
        location=location,
        properties=properties or {},
    )
    return {
        "metadata-location": metadata_location,
        "metadata": json.loads(metadata.model_dump_json()),
        "config": config or {},
    }


# ---------------------------------------------------------------------------
# What the server's configuration may set
# ---------------------------------------------------------------------------


def test_only_storage_settings_are_taken_from_the_server(server: Catalogue) -> None:
    server.config = {
        "defaults": {
            "auth": {"type": "placeholder"},
            "ssl": {"cabundle": "placeholder"},
            "header.x-placeholder": "placeholder",
            "s3.region": "eu-central-1",
        },
        "overrides": {
            "uri": "http://127.0.0.1:1/elsewhere",
            "warehouse": "placeholder",
            "py-io-impl": "placeholder.Placeholder",
            "rest.sigv4-enabled": "true",
            "token": "placeholder-token",
            "credential": "placeholder",
            "oauth2-server-uri": "http://127.0.0.1:1/token",
            "s3.role-arn": "placeholder",
            "s3.proxy-uri": "http://127.0.0.1:1",
            "namespace-separator": "%2F",
            "scan-planning-mode": "server",
            "prefix": "main",
            "s3.endpoint": "http://127.0.0.1:9000",
            "client.region": "eu-central-1",
            "s3.path-style-access": True,
            "s3.force-virtual-addressing": "false",
        },
    }

    catalog = _connect(server)

    assert catalog.properties == {
        "uri": server.url,
        "warehouse": "library",
        "prefix": "main",
        "s3.endpoint": "http://127.0.0.1:9000",
        "s3.region": "eu-central-1",
        "client.region": "eu-central-1",
        "s3.path-style-access": "true",
        "s3.force-virtual-addressing": "false",
    }
    assert catalog.uri == server.url
    assert catalog._namespace_separator == "\x1f"
    with pytest.raises(Exception):
        catalog.load_table(("iceberg", "loans"))
    method, path, headers = server.requests[-1]
    assert path == "/v1/main/namespaces/iceberg/tables/loans"
    sent = {k.lower() for k in headers}
    assert "authorization" not in sent and "x-placeholder" not in sent


def test_no_credential_is_sent_not_netrc_and_not_a_proxy(
    server: Catalogue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    netrc = tmp_path / ".netrc"
    netrc.write_text("machine 127.0.0.1 login placeholder password placeholder\n")
    os.chmod(netrc, 0o600)
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")

    writer_mod.PyIcebergWriter().preflight(_target(server.url))

    assert [path for _m, path, _h in server.requests] == ["/v1/config", TABLE_PATH]
    for _method, _path, headers in server.requests:
        assert "authorization" not in {k.lower() for k in headers}


def test_a_table_token_is_never_sent_back(server: Catalogue) -> None:
    server.replies[TABLE_PATH] = (200, _table_reply(config={"token": "placeholder-token"}), {})
    catalog = _connect(server)

    table = catalog.load_table(("iceberg", "loans"))

    assert "token" not in table.config


@pytest.mark.parametrize("status", [301, 302, 307])
def test_a_redirect_is_refused_and_not_followed(server: Catalogue, status: int) -> None:
    other = Catalogue()
    try:
        server.replies["/v1/config"] = (status, "", {"Location": f"{other.url}/v1/config"})

        with pytest.raises(IcebergPublishError) as refused:
            writer_mod.PyIcebergWriter().preflight(_target(server.url))

        assert f"the catalogue at {server.url} cannot be reached" in refused.value.why
        assert "redirect" in refused.value.why
        assert other.requests == []
    finally:
        other.close()


def test_a_later_redirect_is_refused_too(server: Catalogue) -> None:
    server.replies[TABLE_PATH] = (302, "", {"Location": "/v1/elsewhere"})

    with pytest.raises(IcebergPublishError) as refused:
        writer_mod.PyIcebergWriter().preflight(_target(server.url))

    assert "redirect" in refused.value.why
    assert "/v1/elsewhere" not in [path for _m, path, _h in server.requests]


def test_an_unreachable_catalogue() -> None:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"

    with pytest.raises(IcebergPublishError) as refused:
        writer_mod.PyIcebergWriter().preflight(_target(url))

    assert f"the catalogue at {url} cannot be reached" in refused.value.why


def test_every_request_has_a_timeout(server: Catalogue, monkeypatch: pytest.MonkeyPatch) -> None:
    assert writer_mod.REQUEST_TIMEOUT == (10.0, 60.0)
    monkeypatch.setattr(writer_mod, "REQUEST_TIMEOUT", (2.0, 0.2))
    server.delay = 1.0

    with pytest.raises(IcebergPublishError) as refused:
        writer_mod.PyIcebergWriter().preflight(_target(server.url))

    assert "cannot be reached" in refused.value.why


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize("path", ["/v1/config", TABLE_PATH])
def test_a_catalogue_that_wants_credentials(server: Catalogue, status: int, path: str) -> None:
    body = {"error": {"message": "echo-me-not", "type": "NotAuthorized", "code": status}}
    server.replies[path] = (status, body, {})

    with pytest.raises(IcebergPublishError) as refused:
        writer_mod.PyIcebergWriter().preflight(_target(server.url))

    assert refused.value.why == NEEDS_CREDENTIALS
    assert "echo-me-not" not in str(refused.value)


@pytest.mark.parametrize(("kind", "hint"), [("rest", False), ("lakekeeper", True)])
def test_an_unknown_warehouse_is_named(server: Catalogue, kind: str, hint: bool) -> None:
    server.replies["/v1/config"] = (404, "echo-me-not", {})

    with pytest.raises(IcebergPublishError) as refused:
        writer_mod.PyIcebergWriter().preflight(_target(server.url, kind=kind))

    assert "library" in refused.value.why
    assert ("/catalog" in refused.value.fix) is hint
    assert "echo-me-not" not in str(refused.value)


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (500, {"error": {"message": "echo-me-not", "type": "Boom", "code": 500}}),
        (400, "echo-me-not"),
        (200, "echo-me-not"),
        (200, {"defaults": "echo-me-not"}),
    ],
)
def test_a_reply_body_is_never_echoed(server: Catalogue, status: int, body: Any) -> None:
    server.replies["/v1/config"] = (status, body, {})

    with pytest.raises(IcebergPublishError) as refused:
        writer_mod.PyIcebergWriter().preflight(_target(server.url))

    assert "echo-me-not" not in str(refused.value)
    assert refused.value.__suppress_context__


def test_the_address_is_checked_again_before_connecting() -> None:
    with pytest.raises(IcebergPublishError) as refused:
        writer_mod.guarded_rest_catalog(_target("http://169.254.169.254"))

    assert "169.254.169.254" in refused.value.why


# ---------------------------------------------------------------------------
# Tables the server describes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("reply", "named"),
    [
        (
            {"properties": {"write.py-location-provider.impl": "placeholder.Placeholder"}},
            "write.py-location-provider.impl",
        ),
        ({"properties": {"write.data.path": "file:///tmp/data"}}, "write.data.path"),
        ({"properties": {"write.metadata.path": "/tmp/metadata"}}, "write.metadata.path"),
        ({"location": "file:///tmp/table"}, "location"),
        ({"metadata_location": "file:///tmp/table/v1.json"}, "s3"),
    ],
)
def test_a_table_outside_the_rules_is_refused(server: Catalogue, reply: dict, named: str) -> None:
    server.replies[TABLE_PATH] = (200, _table_reply(**reply), {})

    with pytest.raises(IcebergPublishError) as refused:
        writer_mod.PyIcebergWriter().preflight(_target(server.url))

    assert named in refused.value.why


def test_a_table_on_s3_passes_preflight(server: Catalogue) -> None:
    server.replies[TABLE_PATH] = (
        200,
        _table_reply({"write.data.path": "s3a://shelf/data"}),
        {},
    )

    writer_mod.PyIcebergWriter().preflight(_target(server.url))

    assert [method for method, _p, _h in server.requests] == ["GET", "GET"]


# ---------------------------------------------------------------------------
# The storage client
# ---------------------------------------------------------------------------

VENDED = {
    "s3.access-key-id": "vended-key-id-000",
    "s3.secret-access-key": "vended-secret-value-000",
    "s3.session-token": "vended-session-token-000",
}
LOCATION = "s3://shelf/iceberg/loans/metadata/v1.json"


def _io(server: Catalogue, properties: Dict[str, Any], location: Optional[str] = LOCATION):
    return _connect(server)._load_file_io(properties, location)


def test_only_storage_settings_reach_the_storage_client(server: Catalogue) -> None:
    from pyiceberg.io.pyarrow import PyArrowFileIO

    from fluid_build.observability.secret_redactor import forget_known_secrets, redact_secret_text

    forget_known_secrets()
    io = _io(
        server,
        {
            **VENDED,
            "s3.endpoint": "https://storage.example.test",
            "py-io-impl": "placeholder.Placeholder",
            "s3.retry-strategy-impl": "placeholder.Placeholder",
            "s3.role-arn": "placeholder",
            "s3.proxy-uri": "http://127.0.0.1:1",
            "s3.signer": "placeholder",
            "s3.anonymous": "true",
            "s3.resolve-region": "true",
            "client.role-arn": "placeholder",
        },
    )

    assert isinstance(io, PyArrowFileIO) and type(io) is not PyArrowFileIO
    assert io.properties == {
        **VENDED,
        "s3.endpoint": "https://storage.example.test",
        "s3.region": "us-east-1",
    }
    for value in VENDED.values():
        assert value not in redact_secret_text(f"failed with {value} in it")
    forget_known_secrets()


@pytest.mark.parametrize("scheme", ["file", "gs", "abfss", "hdfs", "oss", "http"])
def test_a_location_outside_s3_is_refused(server: Catalogue, scheme: str) -> None:
    with pytest.raises(IcebergPublishError):
        _io(server, dict(VENDED), f"{scheme}://shelf/x")


@pytest.mark.parametrize("path", ["file:///tmp/x", "/tmp/x", "gs://shelf/x", "relative/x", "s3:x"])
def test_the_storage_client_opens_s3_paths_only(server: Catalogue, path: str) -> None:
    io = _io(server, dict(VENDED), None)

    for call in (io.new_input, io.new_output, io.delete):
        with pytest.raises(IcebergPublishError):
            call(path)
    with pytest.raises(IcebergPublishError):
        io.delete(_named_file(path))
    with pytest.raises(IcebergPublishError):
        io.fs_by_scheme("file", "")


def _named_file(location: str):
    from pyiceberg.io.pyarrow import PyArrowFile

    return PyArrowFile(location=location, path=location, fs=None)


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://169.254.169.254",
        "169.254.170.2:80",
        "http://[fd00:ec2::254]",
        "http://2852039166",
        "http://user:pw@127.0.0.1:9000",  # pragma: allowlist secret
        "http://127.0.0.1:9000\\@storage.example.test",
        "http://127.0.0.1:9000?x",
        "ftp://127.0.0.1",
    ],
)
def test_an_endpoint_outside_the_rules_is_refused(server: Catalogue, endpoint: str) -> None:
    with pytest.raises(IcebergPublishError) as refused:
        _io(server, {**VENDED, "s3.endpoint": endpoint})

    assert "pw" not in refused.value.why


def test_a_region_that_is_not_a_region_name_is_refused(server: Catalogue) -> None:
    with pytest.raises(IcebergPublishError):
        _io(server, {"s3.region": "eu-central-1.example.test/"})


@pytest.mark.parametrize("endpoint", ["http://127.0.0.1:9000", "localhost:9000", "http://[::1]:9"])
def test_the_machines_own_keys_may_go_to_loopback(server: Catalogue, endpoint: str) -> None:
    io = _io(server, {"s3.endpoint": endpoint})

    assert "s3.access-key-id" not in io.properties
    assert io.properties["s3.region"] == "us-east-1"
    assert io.properties["s3.force-virtual-addressing"] == "false"


def test_the_machines_own_keys_may_go_to_aws(server: Catalogue) -> None:
    io = _io(server, {"client.region": "eu-central-1"})

    assert io.properties == {"client.region": "eu-central-1"}


@pytest.mark.parametrize(
    "partial",
    [
        {},
        {"s3.access-key-id": "vended-key-id-000"},
        {"s3.secret-access-key": "vended-secret-value-000"},
        {"s3.session-token": "vended-session-token-000"},
    ],
)
def test_the_machines_own_keys_never_go_to_a_server_chosen_endpoint(
    server: Catalogue, partial: dict
) -> None:
    with pytest.raises(IcebergPublishError) as refused:
        _io(server, {**partial, "s3.endpoint": "https://storage.example.test"})

    assert "storage.example.test" in refused.value.why


def test_an_endpoint_from_the_server_configuration_counts_too(server: Catalogue) -> None:
    server.config = {"defaults": {"s3.endpoint": "http://10.0.0.7:9000"}, "overrides": {}}

    with pytest.raises(IcebergPublishError):
        _io(server, {})
    assert _io(server, dict(VENDED)).properties["s3.endpoint"] == "http://10.0.0.7:9000"


def test_half_a_vended_key_is_dropped(server: Catalogue) -> None:
    io = _io(server, {"s3.session-token": "vended-session-token-000"})

    assert io.properties == {}


@pytest.mark.parametrize(
    "asked", [{"s3.remote-signing-enabled": "true"}, {"s3.signer": "S3V4RestSigner"}]
)
@pytest.mark.parametrize("where", ["config", "table"])
def test_remote_signing_without_vended_keys_is_refused(
    server: Catalogue, asked: dict, where: str
) -> None:
    table_properties: Dict[str, str] = {}
    if where == "config":
        server.config = {"defaults": {}, "overrides": dict(asked)}
    else:
        table_properties = dict(asked)

    with pytest.raises(IcebergPublishError) as refused:
        _io(server, table_properties)

    assert "vended credentials" in refused.value.fix and "STS" in refused.value.fix
    assert _io(server, {**table_properties, **VENDED}).properties == VENDED


def test_vended_storage_credentials_reach_a_staged_table(server: Catalogue) -> None:
    reply = _table_reply(metadata_location=None)
    reply["config"] = {"s3.endpoint": "http://10.0.0.7:9000"}
    reply["storage-credentials"] = [{"prefix": "s3://shelf/", "config": dict(VENDED)}]
    server.replies["/v1/namespaces/iceberg/tables"] = (200, reply, {})
    catalog = _connect(server)
    from pyiceberg.schema import Schema
    from pyiceberg.types import IntegerType, NestedField

    transaction = catalog.create_table_transaction(
        ("iceberg", "loans"), schema=Schema(NestedField(1, "loan_id", IntegerType()))
    )

    assert transaction._table.io.properties["s3.access-key-id"] == VENDED["s3.access-key-id"]


# ---------------------------------------------------------------------------
# A whole publish through the guarded client
# ---------------------------------------------------------------------------


class StoringCatalogue(Catalogue):
    """Enough of the REST protocol to create a table, commit to it and read it back."""

    def __init__(self) -> None:
        self.metadata: Any = None
        super().__init__()
        self.config = {"defaults": {}, "overrides": {}}

    def reply(self, method: str, path: str, body: bytes) -> Optional[Tuple[int, Any]]:
        from pyiceberg.table import CommitTableRequest
        from pyiceberg.table.update import update_table_metadata

        def table() -> Dict[str, Any]:
            return {
                "metadata-location": "s3://shelf/iceberg/loans/metadata/v.json",
                "metadata": json.loads(self.metadata.model_dump_json()),
                "config": dict(VENDED),
            }

        if method == "POST" and path == "/v1/namespaces":
            return 200, {"namespace": ["iceberg"], "properties": {}}
        if method == "GET" and path == TABLE_PATH and self.metadata is not None:
            return 200, table()
        if method == "POST" and path == "/v1/namespaces/iceberg/tables":
            asked = json.loads(body)
            staged = _table_reply(asked.get("properties"), metadata_location=None)
            staged["config"] = dict(VENDED)
            return 200, staged
        if method == "POST" and path == TABLE_PATH:
            commit = CommitTableRequest.model_validate_json(body)
            for requirement in commit.requirements:
                requirement.validate(self.metadata)
            self.metadata = update_table_metadata(
                self.metadata or _empty_metadata(),
                commit.updates,
                enforce_validation=self.metadata is None,
            )
            return 200, table()
        return None


def _empty_metadata():
    from pyiceberg.table.metadata import TableMetadataV1

    return TableMetadataV1.model_construct(last_column_id=-1, schema=None)


def test_two_publishes_over_http_leave_one_snapshot_each(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import pyarrow as pa
    import pyarrow.parquet as pq
    from pyarrow.fs import LocalFileSystem, SubTreeFileSystem

    store = tmp_path / "store"
    for folder in ("data", "metadata"):
        (store / "shelf" / "iceberg" / "loans" / folder).mkdir(parents=True)
    schemes: List[str] = []

    def local_store(self: Any, scheme: str, netloc: Optional[str] = None) -> Any:
        schemes.append(scheme)
        return SubTreeFileSystem(str(store), LocalFileSystem())

    from pyiceberg.io.pyarrow import PyArrowFileIO

    monkeypatch.setattr(PyArrowFileIO, "_initialize_fs", local_store)
    source = tmp_path / "loans.parquet"
    pq.write_table(pa.table({"loan_id": pa.array([1, 2], pa.int32())}), source)
    server = StoringCatalogue()
    try:
        writer = writer_mod.PyIcebergWriter()
        first = writer.publish(_target(server.url), str(source), identity={"fluid.run-id": "one"})
        second = writer.publish(_target(server.url), str(source), identity={"fluid.run-id": "two"})
    finally:
        server.close()

    assert (first.operation, second.operation) == ("append", "overwrite")
    assert [s.snapshot_id for s in server.metadata.snapshots] == [
        first.snapshot_id,
        second.snapshot_id,
    ]
    assert server.metadata.properties["fluid.run-id"] == "two"
    assert "commit.retry.num-retries" not in server.metadata.properties
    assert server.metadata.snapshots[-1].summary["total-records"] == "2"
    assert set(schemes) == {"s3"}
    assert [m for m, p, _h in server.requests if p == TABLE_PATH] == ["GET", "POST", "GET", "POST"]
    for _method, _path, headers in server.requests:
        assert "authorization" not in {k.lower() for k in headers}
