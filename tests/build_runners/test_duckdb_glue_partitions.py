# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A duckdb build registers the partitions of a Glue table Athena does not project.

Athena reads only registered partitions of such a table, so ``<key>=<value>/`` folders
alone give no rows. The build lists the table's folders and creates what is missing. A
refusal by AWS never fails the build and never shows AWS's own message text.

Nothing here reaches AWS: moto on loopback, or fake clients.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

duckdb = pytest.importorskip("duckdb")

from fluid_build.build_runners.duckdb.runner import execute_duckdb_build  # noqa: E402

from . import _duckdb_moto  # noqa: E402

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("no_ambient_aws_identity")]

PRODUCT = "library.loans"
BUILD = "land"
BUCKET = "library-loans-lake"
PREFIX = "silver/loans/"
LOCATION = f"s3://{BUCKET}/{PREFIX}"
PRIVATE_TEXT = "account 123456789012 user arn:aws:iam::123456789012:user/librarian"


def _contract(
    tmp_path: Path,
    *,
    location: Optional[Dict[str, Any]] = None,
    rows: Optional[List[str]] = None,
    required: bool = False,
    platform: str = "aws",
) -> Dict[str, Any]:
    source = tmp_path / "loans.csv"
    lines = ["id,branch,shelf"] + (rows or ["l1,north,a", "l2,south,a", "l3,north,b"])
    source.write_text("\n".join(lines) + "\n", encoding="utf-8")
    branch: Dict[str, Any] = {"name": "branch", "type": "string"}
    shelf: Dict[str, Any] = {"name": "shelf", "type": "string"}
    if required:
        for column in (branch, shelf):
            column["required"] = True
            column["validationRules"] = [{"type": "enum", "constraint": "north | south | a | b"}]
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": PRODUCT,
        "name": "Loans",
        "builds": [
            {
                "id": BUILD,
                "pattern": "acquisition",
                "engine": "duckdb",
                "properties": {
                    "source": {
                        "kind": "filesystem",
                        "mode": "full_refresh",
                        "connection": {"uri": str(source)},
                        "reader": {"format": "csv"},
                        "streams": ["loans"],
                    },
                    "sink": {"format": "parquet"},
                },
                "outputs": ["loans"],
            }
        ],
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {
                    "platform": platform,
                    "format": "parquet",
                    "location": location
                    or {
                        "bucket": BUCKET,
                        "path": PREFIX,
                        "database": "library",
                        "table": "loans",
                        "region": "us-east-1",
                        "partitionBy": ["branch", "shelf"],
                    },
                },
                "contract": {"schema": [{"name": "id", "type": "string"}, branch, shelf]},
            }
        ],
    }


def _run(tmp_path: Path, contract: Dict[str, Any]):
    runs = tmp_path / ".fluid" / "runs" / PRODUCT / BUILD / "runs"
    before = set(runs.glob("*.json")) if runs.is_dir() else set()
    rc = execute_duckdb_build(contract["builds"][0], contract, tmp_path)
    (written,) = set(runs.glob("*.json")) - before
    return rc, json.loads(written.read_text(encoding="utf-8"))


def _registration(record: Dict[str, Any]) -> Dict[str, Any]:
    return record["facets"]["partition_registration"]


# ── moto: S3 and Glue ───────────────────────────────────────────────────


@pytest.fixture
def aws(monkeypatch):
    boto3 = pytest.importorskip("boto3")

    for endpoint, s3 in _duckdb_moto.moto_s3(monkeypatch, BUCKET):
        monkeypatch.setenv("AWS_ENDPOINT_URL", f"http://{endpoint}")
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
        glue = boto3.client("glue", region_name="us-east-1")
        glue.create_database(DatabaseInput={"Name": "library"})
        try:
            yield s3, glue
        finally:
            for page in s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET):
                for obj in page.get("Contents", []):
                    s3.delete_object(Bucket=BUCKET, Key=obj["Key"])
            glue.delete_database(Name="library")


def _create_table(glue, *, keys=("branch", "shelf"), parameters=None, location=LOCATION):
    glue.create_table(
        DatabaseName="library",
        TableInput={
            "Name": "loans",
            "TableType": "EXTERNAL_TABLE",
            "Parameters": parameters or {},
            "PartitionKeys": [{"Name": k, "Type": "string"} for k in keys],
            "StorageDescriptor": {
                "Columns": [{"Name": "id", "Type": "string"}],
                "Location": location,
                "InputFormat": "org.apache.hadoop.mapred.TextInputFormat",
            },
        },
    )


def _partitions(glue) -> Dict[tuple, str]:
    found = glue.get_partitions(DatabaseName="library", TableName="loans")["Partitions"]
    return {tuple(p["Values"]): p["StorageDescriptor"]["Location"] for p in found}


@pytest.mark.emulated
def test_the_build_registers_the_partitions_it_and_earlier_runs_wrote(tmp_path, aws):
    s3, glue = aws
    _create_table(glue)
    s3.put_object(Bucket=BUCKET, Key=f"{PREFIX}branch=east/shelf=z/loans_0.parquet", Body=b"x")
    s3.put_object(Bucket=BUCKET, Key=f"{PREFIX}_temporary/note.txt", Body=b"x")
    s3.put_object(Bucket=BUCKET, Key=f"{PREFIX}branch=east/other=1/note.txt", Body=b"x")
    contract = _contract(tmp_path)

    rc, record = _run(tmp_path, contract)

    assert rc == 0, record
    assert _partitions(glue) == {
        ("north", "a"): f"{LOCATION}branch=north/shelf=a/",
        ("south", "a"): f"{LOCATION}branch=south/shelf=a/",
        ("north", "b"): f"{LOCATION}branch=north/shelf=b/",
        ("east", "z"): f"{LOCATION}branch=east/shelf=z/",
    }
    assert _registration(record) == {
        "status": "registered",
        "new": 4,
        "existing": 0,
        "ignored_folders": 2,
        "skipped_folders": 0,
        "error_code": None,
    }
    rc, record = _run(tmp_path, contract)
    assert rc == 0, record
    assert (_registration(record)["new"], _registration(record)["existing"]) == (0, 4)


@pytest.mark.emulated
def test_a_value_hive_escapes_is_registered_unescaped_at_the_folder_as_it_is(tmp_path, aws):
    s3, glue = aws
    _create_table(glue)
    s3.put_object(
        Bucket=BUCKET,
        Key=f"{PREFIX}branch=__HIVE_DEFAULT_PARTITION__/shelf=a%3Ab/loans_0.parquet",
        Body=b"x",
    )
    rc, record = _run(tmp_path, _contract(tmp_path, rows=["l1,north,a"]))

    assert rc == 0, record
    found = _partitions(glue)
    assert found[("__HIVE_DEFAULT_PARTITION__", "a:b")] == (
        f"{LOCATION}branch=__HIVE_DEFAULT_PARTITION__/shelf=a%3Ab/"
    )


@pytest.mark.emulated
@pytest.mark.parametrize(
    "table, status, code",
    [
        ({"parameters": {"projection.enabled": "true"}}, "not_needed", None),
        ({"keys": ("shelf", "branch")}, "failed", "PartitionKeysMismatch"),
        ({"location": f"s3://{BUCKET}/elsewhere/"}, "failed", "TableLocationMismatch"),
        (None, "failed", "EntityNotFoundException"),
    ],
)
def test_a_table_that_cannot_take_them_gets_none(tmp_path, aws, caplog, table, status, code):
    _, glue = aws
    if table is not None:
        _create_table(glue, **table)
    with caplog.at_level(logging.WARNING):
        rc, record = _run(tmp_path, _contract(tmp_path))

    assert rc == 0, record
    assert (_registration(record)["status"], _registration(record)["error_code"]) == (status, code)
    if table is not None:
        assert _partitions(glue) == {}
    (warning,) = [r for r in caplog.records if "partition" in r.getMessage()]
    assert "library.loans" in warning.getMessage()


@pytest.mark.emulated
def test_a_projected_table_on_s3_makes_no_glue_client(tmp_path, aws, monkeypatch):
    from fluid_build.build_runners.duckdb import _glue_partitions

    fake = _Aws(("branch", "shelf"), [])
    monkeypatch.setattr(_glue_partitions, "aws_clients", lambda credentials=None: fake.factory)
    rc, record = _run(tmp_path, _contract(tmp_path, required=True))

    assert rc == 0, record
    assert fake.clients == []
    assert _registration(record)["status"] == "not_needed"


@pytest.mark.emulated
def test_botocore_logs_no_aws_answer_while_registering(tmp_path, aws, caplog):
    """No table: AWS answers with a message, which botocore logs at debug level."""
    with caplog.at_level(logging.DEBUG):
        rc, record = _run(tmp_path, _contract(tmp_path))

    assert rc == 0, record
    assert _registration(record)["error_code"] == "EntityNotFoundException"
    assert "Table loans not found" not in caplog.text
    assert not [
        r for r in caplog.records if r.name.startswith("botocore.parsers") and r.levelno < 30
    ]


# ── Fake clients ────────────────────────────────────────────────────────


class _Refusal(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(f"An error occurred ({code}): {PRIVATE_TEXT}")
        self.response = {"Error": {"Code": code, "Message": PRIVATE_TEXT}}


class _Aws:
    """A counting Glue and S3: ``folders`` are the tuples of values under the location."""

    def __init__(
        self, keys, folders, *, refuse=None, entry_error=None, types=None, endpoints=None
    ) -> None:
        self.keys = list(keys)
        self.types = list(types or ["string"] * len(self.keys))
        self.endpoints = dict(endpoints or {})
        self.regions: List[Optional[str]] = []
        self.location = LOCATION
        self.folders = list(folders)
        self.refuse = dict(refuse or {})
        self.entry_error = entry_error
        self.registered: Dict[tuple, str] = {}
        self.calls: Dict[str, int] = {}
        self.clients: List[str] = []

    def factory(self, service: str, region: Optional[str]) -> Any:
        self.clients.append(service)
        self.regions.append(region)
        endpoint = self.endpoints.get(service, f"https://{service}.us-east-1.amazonaws.com")
        return _Client(self, endpoint)

    def _call(self, name: str) -> None:
        self.calls[name] = self.calls.get(name, 0) + 1
        if name in self.refuse:
            raise _Refusal(self.refuse[name])

    def get_table(self, **_kw):
        self._call("GetTable")
        return {
            "Table": {
                "PartitionKeys": [
                    {"Name": k, "Type": t} for k, t in zip(self.keys, self.types, strict=True)
                ],
                "StorageDescriptor": {"Location": self.location},
                "Parameters": {},
            }
        }

    def list_objects_v2(self, *, Prefix, Delimiter, ContinuationToken="0", **_kw):
        self._call("ListObjectsV2")
        assert Delimiter == "/"
        depth = Prefix[len(PREFIX) :].count("/")
        if not hasattr(self, "_tree"):
            self._tree: Dict[str, Dict[str, None]] = {}
            for values in self.folders:
                at = PREFIX
                for key, value in zip(self.keys, values, strict=True):
                    child = f"{at}{key}={value}/"
                    self._tree.setdefault(at, {})[child] = None
                    at = child
        assert depth < len(self.keys)
        children = list(self._tree.get(Prefix, {}))
        start = int(ContinuationToken)
        page = {"CommonPrefixes": [{"Prefix": c} for c in children[start : start + 1000]]}
        page["IsTruncated"] = start + 1000 < len(children)
        if page["IsTruncated"]:
            page["NextContinuationToken"] = str(start + 1000)
        return page

    def get_partitions(self, *, ExcludeColumnSchema, NextToken="0", **_kw):
        self._call("GetPartitions")
        assert ExcludeColumnSchema is True
        values = list(self.registered)
        start = int(NextToken)
        page = {
            "Partitions": [
                {"Values": list(v), "StorageDescriptor": {"Location": self.registered[v]}}
                for v in values[start : start + 1000]
            ]
        }
        if start + 1000 < len(values):
            page["NextToken"] = str(start + 1000)
        return page

    def batch_create_partition(self, *, PartitionInputList, **_kw):
        self._call("BatchCreatePartition")
        assert 0 < len(PartitionInputList) <= 100
        errors = []
        for item in PartitionInputList:
            values = tuple(item["Values"])
            if self.entry_error:
                errors.append(
                    {
                        "PartitionValues": list(values),
                        "ErrorDetail": {
                            "ErrorCode": self.entry_error,
                            "ErrorMessage": PRIVATE_TEXT,
                        },
                    }
                )
            else:
                self.registered[values] = item["StorageDescriptor"]["Location"]
        return {"Errors": errors}


class _Client:
    def __init__(self, fake: "_Aws", endpoint: str) -> None:
        self.meta = SimpleNamespace(endpoint_url=endpoint)
        self._fake = fake

    def __getattr__(self, name: str) -> Any:
        return getattr(self._fake, name)


def _register(fake, keys, **kwargs):
    from fluid_build.build_runners.duckdb import _glue_partitions

    return _glue_partitions.register_partitions(
        database="library",
        table="loans",
        keys=list(zip(keys, fake.types, strict=True)),
        destination=LOCATION,
        region="us-east-1",
        clients=fake.factory,
        **kwargs,
    )


def _after(fake, monkeypatch, *, connection=None, region="us-east-1", **kwargs):
    from fluid_build.build_runners.duckdb import _glue_partitions

    monkeypatch.setattr(_glue_partitions, "aws_clients", lambda credentials=None: fake.factory)
    return _glue_partitions.after_landing(
        database="library",
        table="loans",
        keys=list(zip(fake.keys, fake.types, strict=True)),
        destination=LOCATION,
        region=region,
        connection=connection or {},
        **kwargs,
    )


@pytest.mark.parametrize(
    "keys, folders, list_calls",
    [
        (("branch",), [(f"b{i}",) for i in range(10_000)], 10),
        (("branch", "shelf"), [(f"b{i}", f"s{j}") for i in range(100) for j in range(100)], 101),
    ],
    ids=["one-key", "two-keys"],
)
def test_the_calls_for_ten_thousand_partitions(keys, folders, list_calls):
    fake = _Aws(keys, folders)

    first = _register(fake, keys)
    first_calls, fake.calls = fake.calls, {}
    second = _register(fake, keys)

    print(f"{len(keys)} key(s): first build {first_calls}, second build {fake.calls}")
    assert (first["new"], first["existing"]) == (10_000, 0)
    assert (second["new"], second["existing"]) == (0, 10_000)
    assert first_calls["GetTable"] == 1 and fake.calls["GetTable"] == 1
    assert first_calls["ListObjectsV2"] <= list_calls
    assert first_calls["BatchCreatePartition"] <= 100
    assert first_calls["GetPartitions"] <= 1
    assert fake.calls["ListObjectsV2"] <= list_calls
    assert fake.calls["GetPartitions"] <= 10
    assert "BatchCreatePartition" not in fake.calls


@pytest.mark.parametrize(
    "fault, status, code",
    [
        ({"refuse": {"GetTable": "AccessDeniedException"}}, "refused", "AccessDeniedException"),
        ({"refuse": {"ListObjectsV2": "AccessDenied"}}, "refused", "AccessDenied"),
        ({"refuse": {"BatchCreatePartition": "ThrottlingException"}}, "failed", None),
        ({"entry_error": "InternalServiceException"}, "failed", "InternalServiceException"),
        ({"entry_error": "AccessDeniedException"}, "refused", "AccessDeniedException"),
    ],
)
def test_an_aws_refusal_leaves_the_build_green_with_one_warning_and_no_message_text(
    tmp_path, monkeypatch, caplog, capsys, fault, status, code
):
    from fluid_build.build_runners.duckdb import _glue_partitions

    fake = _Aws(("branch", "shelf"), [("north", "a")], **fault)
    monkeypatch.setattr(_glue_partitions, "aws_clients", lambda credentials=None: fake.factory)
    monkeypatch.setattr(_glue_partitions, "_destination_of", lambda uri: LOCATION)
    contract = _contract(tmp_path)
    contract["exposes"][0]["binding"]["location"] = {
        "path": "./lake/loans",
        "database": "library",
        "table": "loans",
        "partitionBy": ["branch", "shelf"],
    }

    with caplog.at_level(logging.DEBUG):
        rc, record = _run(tmp_path, contract)

    assert rc == 0, record
    found = _registration(record)
    assert (found["status"], found["error_code"]) == (status, code or "ThrottlingException")
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    (warning,) = [r for r in warnings if "partition" in r.getMessage()]
    text = warning.getMessage()
    rights = ("glue:GetTable", "glue:GetPartitions", "glue:BatchCreatePartition", "s3:ListBucket")
    for needed in ("library.loans", found["error_code"], "MSCK REPAIR TABLE library.loans"):
        assert needed in text
    for right in rights:
        assert (right in text) == (status == "refused")
    everything = caplog.text + capsys.readouterr().out + json.dumps(record)
    assert "123456789012" not in everything


def test_without_boto3_the_build_succeeds_and_says_refused(tmp_path, monkeypatch):
    from fluid_build.build_runners.duckdb import _glue_partitions
    from fluid_build.util.s3 import S3Unavailable

    def _missing(service, region):
        raise S3Unavailable("boto3 is not installed")

    monkeypatch.setattr(_glue_partitions, "aws_clients", lambda credentials=None: _missing)
    monkeypatch.setattr(_glue_partitions, "_destination_of", lambda uri: LOCATION)
    location = {
        "path": "./lake/loans",
        "database": "library",
        "table": "loans",
        "partitionBy": ["branch"],
    }
    rc, record = _run(tmp_path, _contract(tmp_path, location=location))

    assert rc == 0, record
    assert (_registration(record)["status"], _registration(record)["error_code"]) == (
        "refused",
        "Boto3Missing",
    )


@pytest.mark.parametrize(
    "shape, recorded",
    [
        (
            {
                "location": {
                    "path": "./lake/loans",
                    "database": "library",
                    "table": "loans",
                    "partitionBy": ["branch"],
                }
            },
            "not_needed",
        ),
        ({"platform": "local", "location": {"path": "./lake/loans.parquet"}}, None),
        (
            {"location": {"path": "./lake/loans.parquet", "database": "library", "table": "loans"}},
            None,
        ),
        (
            {
                "location": {
                    "path": "./lake/loans",
                    "database": "library",
                    "table": "loans",
                    "partitionBy": ["branch"],
                },
                "required": True,
            },
            "not_needed",
        ),
    ],
    ids=["local-path", "local-binding", "single-file", "projected"],
)
def test_no_aws_client_is_made_where_nothing_is_to_register(tmp_path, monkeypatch, shape, recorded):
    from fluid_build.build_runners.duckdb import _glue_partitions

    made: List[str] = []

    def _clients(credentials=None):
        def _factory(service, region):
            made.append(service)
            raise AssertionError("an AWS client was made")

        return _factory

    monkeypatch.setattr(_glue_partitions, "aws_clients", _clients)
    rc, record = _run(tmp_path, _contract(tmp_path, **shape))

    assert rc == 0, record
    assert made == []
    found = record["facets"].get("partition_registration")
    assert (found or {}).get("status") == recorded


def test_a_store_that_is_not_aws_is_not_looked_up_in_glue(tmp_path, monkeypatch):
    from fluid_build.build_runners.duckdb import _glue_partitions

    fake = _Aws(("branch",), [])
    monkeypatch.setattr(_glue_partitions, "aws_clients", lambda credentials=None: fake.factory)
    monkeypatch.setenv("AWS_ENDPOINT_URL", "http://127.0.0.1:1")
    found = _glue_partitions.after_landing(
        database="library",
        table="loans",
        keys=[("branch", "string")],
        destination=LOCATION,
        region="us-east-1",
        connection={"s3": {"endpoint": "minio.garden.test:9000"}},
    )

    assert (found["status"], found["error_code"]) == ("not_needed", "NonAwsEndpoint")
    assert fake.clients == []


# ── The same store, identity and region as the write ────────────────────

EMULATOR = "http://127.0.0.1:5000"


class TestSameStore:
    @pytest.mark.parametrize(
        "host, s3",
        [
            ("s3.amazonaws.com", True),
            ("s3.eu-north-1.amazonaws.com", True),
            ("s3-fips.us-east-1.amazonaws.com", True),
            ("s3.dualstack.eu-north-1.amazonaws.com", True),
            ("garden.s3.eu-north-1.amazonaws.com", True),
            ("bucket.vpce-1a2b.s3.eu-north-1.vpce.amazonaws.com", True),
            ("s3.cn-north-1.amazonaws.com.cn", True),
            ("minio.eu-north-1.elb.amazonaws.com", False),
            ("s3.garden.test", False),
            ("127.0.0.1", False),
        ],
    )
    def test_what_counts_as_aws_s3(self, host, s3):
        from fluid_build.build_runners.duckdb import _glue_partitions

        assert _glue_partitions.is_aws_host(f"https://{host}", "s3") is s3

    @pytest.mark.parametrize(
        "endpoints",
        [{"s3": EMULATOR}, {"glue": EMULATOR}],
        ids=["s3-elsewhere", "glue-elsewhere"],
    )
    def test_one_service_pointed_elsewhere_registers_nothing(self, monkeypatch, endpoints):
        if "s3" in endpoints:
            monkeypatch.setenv("AWS_ENDPOINT_URL_S3", EMULATOR)
        fake = _Aws(("branch",), [("north",)], endpoints=endpoints)
        found = _after(fake, monkeypatch)

        assert (found["status"], found["error_code"]) == ("not_needed", "NonAwsEndpoint")
        assert fake.calls == {}

    def test_an_s3_override_the_write_did_not_read_registers_nothing(self, monkeypatch):
        """An endpoint of the config file moves boto3 and not DuckDB."""
        fake = _Aws(("branch",), [("north",)], endpoints={"s3": EMULATOR, "glue": EMULATOR})
        found = _after(fake, monkeypatch)

        assert found["error_code"] == "NonAwsEndpoint"
        assert fake.calls == {}

    def test_endpoint_variables_the_sdks_ignore_do_not_count(self, monkeypatch):
        monkeypatch.setenv("AWS_ENDPOINT_URL", EMULATOR)
        monkeypatch.setenv("AWS_IGNORE_CONFIGURED_ENDPOINT_URLS", "true")
        fake = _Aws(("branch",), [("north",)])

        assert _after(fake, monkeypatch)["status"] == "registered"

    def test_an_emulator_of_both_goes_on(self, monkeypatch):
        monkeypatch.setenv("AWS_ENDPOINT_URL", EMULATOR)
        fake = _Aws(("branch",), [("north",)], endpoints={"s3": EMULATOR, "glue": EMULATOR})

        assert _after(fake, monkeypatch)["status"] == "registered"


class TestIdentityAndRegion:
    def test_the_binding_region_beside_the_location_is_asked(self, tmp_path, monkeypatch):
        from fluid_build.build_runners.duckdb import _glue_partitions

        fake = _Aws(("branch",), [("north",)])
        monkeypatch.setattr(_glue_partitions, "aws_clients", lambda credentials=None: fake.factory)
        monkeypatch.setattr(_glue_partitions, "_destination_of", lambda uri: LOCATION)
        location = {
            "path": "./lake/loans",
            "database": "library",
            "table": "loans",
            "partitionBy": ["branch"],
        }
        contract = _contract(tmp_path, location=location)
        contract["exposes"][0]["binding"]["region"] = "eu-west-1"
        rc, record = _run(tmp_path, contract)

        assert rc == 0, record
        assert set(fake.regions) == {"eu-west-1"}

    def test_a_block_without_a_key_pair_is_refused(self, monkeypatch, caplog):
        fake = _Aws(("branch",), [("north",)])
        with caplog.at_level(logging.WARNING):
            found = _after(fake, monkeypatch, connection={"s3": {"region": "us-east-1"}})

        assert (found["status"], found["error_code"]) == ("refused", "NoCredentialsInContract")
        assert fake.clients == []
        assert "connection.s3" in caplog.text

    def test_the_region_comes_from_the_environment(self, monkeypatch):
        monkeypatch.setenv("AWS_REGION", "eu-north-1")
        fake = _Aws(("branch",), [("north",)])

        assert _after(fake, monkeypatch, region=None)["status"] == "registered"
        assert set(fake.regions) == {"eu-north-1"}

    def test_the_profile_of_the_write_signs_not_a_stale_default_one(self, tmp_path, monkeypatch):
        pytest.importorskip("boto3")
        from fluid_build.build_runners.duckdb import _glue_partitions

        credentials = tmp_path / "credentials"
        credentials.write_text(
            "".join(
                f"[{name}]\naws_access_key_id = {name}key\naws_secret_access_key = test\n"
                for name in ("garden", "stale")
            )
        )
        monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(credentials))
        monkeypatch.setenv("AWS_PROFILE", "garden")
        monkeypatch.setenv("AWS_DEFAULT_PROFILE", "stale")

        client = _glue_partitions.aws_clients(None)("glue", "us-east-1")

        assert client._request_signer._credentials.access_key == "gardenkey"
        assert client.meta.config.connect_timeout == 5
        assert client.meta.config.retries["total_max_attempts"] == 3

    def test_no_credentials_is_refused_without_a_rights_advice(self, monkeypatch, caplog):
        pytest.importorskip("boto3")
        from fluid_build.build_runners.duckdb import _glue_partitions

        with caplog.at_level(logging.WARNING):
            found = _glue_partitions.register_partitions(
                database="library",
                table="loans",
                keys=[("branch", "string")],
                destination=LOCATION,
                region="us-east-1",
                clients=_glue_partitions.aws_clients(None),
            )

        assert (found["status"], found["error_code"]) == ("refused", "NoCredentialsError")
        assert "no AWS credentials" in caplog.text and "glue:GetTable" not in caplog.text


# ── Folders Athena cannot read ──────────────────────────────────────────


class TestValuesThatDoNotFitTheKey:
    KEYS = ("day", "floor", "open", "room")
    TYPES = ("date", "tinyint", "boolean", "string")

    def _fake(self):
        good = ("2024-01-05", "-128", "true", "pool 1")
        bad = [
            ("2024-01-05%2010%3A00%3A00", "1", "true", "a"),
            ("2024-02-30", "1", "true", "a"),
            ("2024-01-05", "128", "true", "a"),
            ("2024-01-05", "1.0", "true", "a"),
            ("2024-01-05", "1", "TRUE", "a"),
            ("2024-01-05", "1", "true", ""),
        ]
        null = ("__HIVE_DEFAULT_PARTITION__",) * 4
        return _Aws(self.KEYS, [good, null, *bad], types=self.TYPES)

    def test_only_those_that_fit_are_registered_and_one_warning_counts_the_rest(self, caplog):
        fake = self._fake()
        with caplog.at_level(logging.WARNING):
            found = _register(fake, self.KEYS)

        assert sorted(v[0] for v in fake.registered) == ["2024-01-05", "__HIVE_DEFAULT_PARTITION__"]
        assert (found["status"], found["new"], found["skipped_folders"]) == ("registered", 2, 6)
        (warning,) = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
        for needed in (
            "6 folder(s)",
            "key day (date)",
            "CAST(ts AS DATE)",
            "key floor (tinyint)",
            "'128'",
            "key open (boolean)",
            "key room",
            "empty",
        ):
            assert needed in warning, needed

    def test_a_masked_column_is_counted_and_not_shown(self, caplog):
        fake = _Aws(("floor",), [("secret",)], types=("int",))
        with caplog.at_level(logging.DEBUG):
            found = _register(fake, ("floor",), masked=frozenset({"floor"}))

        assert found["skipped_folders"] == 1
        assert "key floor (int)" in caplog.text and "secret" not in caplog.text

    def test_a_padded_number_of_another_writer_is_registered(self):
        fake = _Aws(("month",), [("07",), ("7x",)], types=("int",))
        found = _register(fake, ("month",))

        assert (found["new"], found["skipped_folders"]) == (1, 1)
        assert [v[0] for v in fake.registered] == ["07"]

    def test_a_folder_in_another_spelling_is_skipped(self, caplog):
        fake = _Aws(("branch",), [("north",)])
        fake._tree = {PREFIX: {f"{PREFIX}Branch=east/": None, f"{PREFIX}branch=north/": None}}
        with caplog.at_level(logging.WARNING):
            found = _register(fake, ("branch",))

        assert (found["new"], found["skipped_folders"], found["ignored_folders"]) == (1, 1, 0)
        assert "spelling" in caplog.text and "no partition of the table points" in caplog.text

    @pytest.mark.parametrize("masked", [frozenset(), frozenset({"branch"})])
    def test_a_partition_that_reads_another_folder_is_left_and_said(self, caplog, masked):
        """Registered by hand at the folder an earlier run wrote in another spelling."""
        fake = _Aws(("branch",), [("north",), ("south",)])
        old = LOCATION.rstrip("/") + "/Branch=north/"
        fake.registered[("north",)] = old
        with caplog.at_level(logging.WARNING):
            found = _register(fake, ("branch",), masked=masked)

        assert (found["status"], found["error_code"]) == ("failed", "PartitionLocationMismatch")
        assert (found["new"], found["existing"]) == (1, 1)
        assert fake.registered[("north",)] == old and ("south",) in fake.registered
        assert "SET LOCATION" in caplog.text
        assert ("branch=north" in caplog.text) is (not masked)

    def test_a_partition_registered_without_the_last_slash_is_the_same_folder(self):
        fake = _Aws(("branch",), [("north",)])
        fake.registered[("north",)] = LOCATION.rstrip("/") + "/branch=north"

        found = _register(fake, ("branch",))

        assert (found["status"], found["existing"]) == ("registered", 1)


class TestLimitsAndMessages:
    def test_more_list_calls_than_the_limit_registers_nothing(self, monkeypatch, caplog):
        from fluid_build.build_runners.duckdb import _glue_partitions

        monkeypatch.setattr(_glue_partitions, "MAX_LIST_CALLS", 3)
        keys = ("branch", "shelf")
        fake = _Aws(keys, [(f"b{i}", "a") for i in range(5)])
        with caplog.at_level(logging.WARNING):
            found = _register(fake, keys)

        assert (found["status"], found["error_code"]) == ("failed", "TooManyFolders")
        assert fake.calls["ListObjectsV2"] == 3 and fake.registered == {}
        assert "declare" in caplog.text and "by hand" in caplog.text

    def test_the_location_is_checked_first_and_no_other_keys_are_printed(self, caplog):
        fake = _Aws(("salary",), [])
        fake.location = "s3://elsewhere/x/"
        with caplog.at_level(logging.WARNING):
            found = _register_as(fake, [("branch", "string")])
        assert found["error_code"] == "TableLocationMismatch"

        fake.location = LOCATION
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            found = _register_as(fake, [("branch", "string")])
        assert found["error_code"] == "PartitionKeysMismatch"
        assert "branch string" in caplog.text and "salary" not in caplog.text

    @pytest.mark.parametrize(
        "code, says",
        [
            ("EntityNotFoundException", "Apply the contract"),
            ("NoRegionError", "no AWS region"),
            ("EndpointConnectionError", "could not reach AWS"),
        ],
    )
    def test_the_advice_fits_the_error(self, caplog, code, says):
        fake = _Aws(("branch",), [], refuse={"GetTable": code})
        with caplog.at_level(logging.WARNING):
            _register(fake, ("branch",))

        assert says in caplog.text and "glue:GetTable" not in caplog.text

    def test_urllib3_is_held_back_with_botocore(self):
        from fluid_build.providers._s3_credentials import _botocore_quiet

        logger = logging.getLogger("urllib3")
        saved = logger.level
        logger.setLevel(logging.DEBUG)
        try:
            with _botocore_quiet():
                assert logger.level == logging.WARNING
            assert logger.level == logging.DEBUG
        finally:
            logger.setLevel(saved)


def _register_as(fake, keys):
    from fluid_build.build_runners.duckdb import _glue_partitions

    return _glue_partitions.register_partitions(
        database="library",
        table="loans",
        keys=keys,
        destination=LOCATION,
        region="us-east-1",
        clients=fake.factory,
    )
