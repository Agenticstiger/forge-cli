# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""One small product, applied as FLUID 0.7.6, 0.7.7 and 0.8.0-preview.1 on every platform.

The product is a library's loans: 20 rows the test writes, one build that brings them in, one
uniqueness rule, and one label or grant where the platform has a free one. Between the three
runs of a platform only ``fluidVersion`` differs, so the plans have to be equal apart from the
version and the digests that carry it, and a product applied as 0.7.6 has to plan nothing when
it is planned as a later version. Databricks and Snowflake show the version on the table: there
the plan updates that value, on Snowflake it also attaches the quality metrics again, as after
any change of the table, and after its apply nothing is left to do.

Every step is the real ``fluid`` entry point: validate, plan, apply of that plan, build, test,
verify, a second plan, then ``tofu destroy`` in the workdir ``fluid apply`` wrote (there is no
``fluid destroy``) and a look that nothing of the product is left.

Where it runs:

* **DuckDB**, on this machine: always.
* **Emulators inside Python**, with real ``tofu`` and the real providers: moto for AWS, and the
  in-process stand-ins ``_fake_bigquery`` and ``_fake_databricks``. No account, no credential,
  no Docker. Skipped without ``tofu``; ``iac-tests.yml`` Stage 1 runs them.
* **Real accounts**, only when switched on: ``FLUID_IAC_LIVE_AWS=1``, ``FLUID_IAC_LIVE_GCP=1``,
  ``FLUID_IAC_LIVE_SNOWFLAKE=1`` and ``FLUID_IAC_LIVE_DATABRICKS=1``. The sign-in, the project,
  the catalog, the warehouse and the region come from the environment. Every object is made
  by the run, named by ``_live_names`` and destroyed in a ``finally``; a sweep of each cloud
  then drops what carries the run's prefix, and what a killed run left once it is stale.

A version that this forge-cli does not bundle is skipped, with that reason.

What an emulator cannot show is not run there, and the ``Place`` says why.

``FLUID_LIVE_KEEP_DIR`` names a folder that keeps a record of each product of
``test_the_product_from_validate_to_destroy``, under ``<place>/<version>/``: the contract,
``plan.json``, ``main.tf.json``, ``terraform.tfstate`` as it is before the destroy, what
``fluid test`` and ``fluid verify`` printed, and ``compare-later.txt``, which says how to
compare a later forge-cli with the record without an account. The folder has to be outside every repository
and closed to others (mode 700): a state holds account names.
"""

from __future__ import annotations

import contextlib
import copy
import csv
import datetime
import json
import os
import re
import shutil
import uuid
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

import pytest
import yaml

from fluid_build._schema_versions import BUNDLED_VERSIONS
from fluid_build.iac import get_iac_plugin, runner
from fluid_build.iac.credentials import build_tofu_env
from fluid_build.iac.naming import safe_ident
from fluid_build.testing.cli import run_fluid
from fluid_build.testing.env import isolated_environ
from tests._infrastructure.emulator_fixtures import requires_moto

from ._live_names import sweep_after
from ._live_sweep import sweep_aws, sweep_gcp

pytestmark = [pytest.mark.integration]

pytest.importorskip("duckdb", reason="the [local] extra")

#: The first is the one a product is applied as before its version changes.
VERSIONS = ("0.7.6", "0.7.7", "0.8.0-preview.1")

#: (name, type, required).
COLUMNS: Tuple[Tuple[str, str, bool], ...] = (
    ("loan_id", "bigint", True),
    ("member_code", "string", True),
    ("book_title", "string", True),
    ("loaned_on", "date", True),
    ("days_out", "bigint", False),
)

ROWS: Tuple[Tuple[int, str, str, str, int], ...] = tuple(
    (
        n,
        f"M{n % 7:02d}",
        f"Book {n}",
        (datetime.date(2026, 1, 1) + datetime.timedelta(days=n)).isoformat(),
        n % 14 + 1,
    )
    for n in range(1, 21)
)

#: Keys of ``plan.json`` that are a digest of its content, or the time it was written.
_PLAN_STAMPS = ("planDigest", "contentDigest", "bundleDigest", "textDigest", "generated_at")

_NEEDS_TOFU = pytest.mark.skipif(
    runner.tofu_path() is None, reason="the `tofu` (OpenTofu) binary is not on PATH"
)


def _needs(version: str) -> None:
    if version not in BUNDLED_VERSIONS:
        pytest.skip(f"FLUID {version} is not bundled in this forge-cli")


# ---------------------------------------------------------------------------
# The record of a product, kept when asked for
# ---------------------------------------------------------------------------

_KEEP_ENV = "FLUID_LIVE_KEEP_DIR"
_COMPARE_LATER = """How to compare this product with a later forge-cli, without an account.

In this folder, with that forge-cli installed:

    fluid generate iac contract.fluid.yaml --out later

For a Databricks product, set DATABRICKS_WAREHOUSE_ID to the warehouse_id in main.tf.json first.

The "resource" and "data" parts of later/main.tf.json equal those of main.tf.json when the
later forge-cli would change nothing. For every record at once:

    FLUID_LIVE_KEEP_DIR=<the folder> pytest tests/iac/test_one_product_fluid_versions.py \\
        -k later_forge
"""
#: Read once, with the person's own HOME and folder: a test gets others.
_KEEP_NAMED = os.environ.get(_KEEP_ENV, "").strip()
_KEEP_ROOT = Path(os.path.abspath(os.path.expanduser(_KEEP_NAMED))) if _KEEP_NAMED else None


def _record_folder(where: str, version: str) -> Optional[Path]:
    """A new folder for one product's record, ``None`` when nothing is to be kept."""
    if _KEEP_ROOT is None:
        return None
    root = _KEEP_ROOT.resolve()
    if any((folder / ".git").exists() for folder in (root, *root.parents)):
        pytest.fail(f"{_KEEP_ENV} is inside a repository: name a folder outside of every one")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name != "nt" and root.stat().st_mode & 0o077:
        pytest.fail(f"{_KEEP_ENV} is open to others: chmod 700 it, a state holds account names")
    folder = root / where / version / uuid.uuid4().hex[:10]
    folder.mkdir(mode=0o700, parents=True)
    return folder


# ---------------------------------------------------------------------------
# The product
# ---------------------------------------------------------------------------


def _schema() -> List[Dict[str, Any]]:
    return [
        {"name": name, "type": kind, **({"required": True} if required else {})}
        for name, kind, required in COLUMNS
    ]


def _ingest(folder: Path) -> Dict[str, Any]:
    """The build that brings the CSV the test wrote to where the output is bound."""
    return {
        "id": "load_loans",
        "pattern": "acquisition",
        "engine": "duckdb",
        "properties": {
            "source": {
                "kind": "filesystem",
                "mode": "full_refresh",
                "connection": {"uri": str(folder / "loans.csv")},
                "reader": {"format": "csv", "options": {"header": True}},
                "streams": ["loans"],
            },
            "sink": {"format": "parquet"},
        },
        "outputs": ["loans"],
    }


class Place:
    """One platform the product is applied to, real or stood in for.

    ``provider`` is the IaC plugin whose ``tofu`` module ``fluid apply`` writes, ``None``
    where nothing is provisioned. ``builds``, ``tests`` and ``verifies`` say which steps this
    place can run; where one is ``False``, the class says why.
    """

    platform = ""
    provider: Optional[str] = None
    builds = True
    tests = True
    verifies = True
    #: Where forge writes ``fluidVersion`` on the platform, as (resource type, attribute):
    #: what a new version updates in place.
    version_written: Tuple[Tuple[str, str], ...] = ()
    #: (resource type, part of its name) of what is taken off a table and put back after any
    #: change of the table, as it was.
    reattached: Tuple[Tuple[str, str], ...] = ()

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.folder.mkdir(parents=True, exist_ok=True)
        with (folder / "loans.csv").open("w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            writer.writerow([name for name, _, _ in COLUMNS])
            writer.writerows(ROWS)

    # -- the contract ----------------------------------------------------------

    def binding(self) -> Dict[str, Any]:
        raise NotImplementedError

    def build(self) -> Dict[str, Any]:
        return _ingest(self.folder)

    def readers(self) -> List[str]:
        """The one grant, where the platform has a free one."""
        return []

    def contract(self, version: str) -> Dict[str, Any]:
        expose: Dict[str, Any] = {
            "exposeId": "loans",
            "kind": "table",
            "binding": self.binding(),
            "contract": {
                "schema": _schema(),
                "dq": {
                    "rules": [
                        {
                            "id": "loan_id_is_unique",
                            "type": "uniqueness",
                            "selector": "loan_id",
                            "severity": "error",
                            "operator": ">=",
                            "threshold": 1.0,
                        }
                    ]
                },
            },
        }
        if self.readers():
            expose["policy"] = {"authz": {"readers": self.readers()}}
        return {
            "fluidVersion": version,
            "kind": "DataProduct",
            "id": "silver.library.loans",
            "name": "Library loans",
            "domain": "library",
            "metadata": {"layer": "Silver", "owner": {"team": "library"}},
            "labels": {"shelf": "lending"},
            "builds": [self.build()],
            "exposes": [expose],
        }

    def write(self, document: Dict[str, Any]) -> str:
        path = self.folder / "contract.fluid.yaml"
        path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
        return str(path)

    # -- what is there ---------------------------------------------------------

    def rows(self) -> Optional[int]:
        """How many rows the output holds, ``None`` where this place cannot count them."""
        return None

    def objects(self) -> List[str]:
        """What of the product exists on the platform."""
        return []

    def published(self) -> str:
        """Everything the platform holds about the product, as one text."""
        return ""

    # -- teardown --------------------------------------------------------------

    def _workdirs(self) -> List[Path]:
        if self.provider is None:
            return []
        return [p.parent for p in self.folder.glob(f".fluid/iac/{self.provider}/**/main.tf.json")]

    def keep(self, record: Path) -> None:
        """Copy the contract, the plan, the module and the state as they are now."""
        found = [self.folder / "contract.fluid.yaml", self.folder / "runtime" / "plan.json"]
        for workdir in self._workdirs():
            found += [workdir / "main.tf.json", workdir / "terraform.tfstate"]
        for path in found:
            if path.is_file():
                shutil.copyfile(path, record / path.name)
        if (record / "main.tf.json").is_file():
            (record / "compare-later.txt").write_text(_COMPARE_LATER, encoding="utf-8")

    def tofu_env(self) -> Dict[str, str]:
        """The environment ``fluid apply`` gives ``tofu`` for this place's provider."""
        plugin = get_iac_plugin(str(self.provider))
        env = build_tofu_env(plugin)
        env.update(plugin.credential_env(dict(os.environ)))
        return env

    def destroy(self) -> None:
        """``tofu destroy`` in each workdir ``fluid apply`` wrote; a failure fails the test."""
        for workdir in self._workdirs():
            env = self.tofu_env()
            ready = runner.tofu_init(str(workdir), env=env)
            assert ready.ok, ready.stderr or ready.stdout
            gone = runner.tofu_destroy(str(workdir), env=env)
            assert gone.ok, gone.stderr or gone.stdout


# ---------------------------------------------------------------------------
# The commands
# ---------------------------------------------------------------------------


def _fluid(capfd: Any, *argv: str, keep: Optional[Path] = None) -> str:
    """``fluid <argv>``, which has to succeed; its output with whitespace collapsed.

    ``keep`` is a file that gets the output as printed, also of a command that fails."""
    code, out, err = run_fluid(capfd, *argv)
    if keep is not None:
        keep.write_text(out + err, encoding="utf-8")
    said = " ".join((out + err).split())
    assert code == 0, f"fluid {' '.join(argv)} exited {code}: {said[-4000:]}"
    return said


def _stopped(capfd: Any, *argv: str) -> str:
    code, out, err = run_fluid(capfd, *argv)
    said = " ".join((out + err).split())
    assert code != 0, f"fluid {' '.join(argv)} went on: {said[-4000:]}"
    return said


def _plan(capfd: Any, path: str, version: str, out: str) -> str:
    """``fluid plan``: the plan without its stamps, with the version named by its role."""
    _fluid(capfd, "plan", path, "--out", out)
    plan = json.loads(Path(out).read_text(encoding="utf-8"))
    for stamp in _PLAN_STAMPS:
        plan.pop(stamp, None)
    return json.dumps(plan, sort_keys=True).replace(version, "<version>")


def _assert_nothing_to_do(capfd: Any, path: str) -> None:
    """What ``fluid apply`` would change now is nothing (``tofu``'s own count)."""
    said = _fluid(capfd, "apply", path, "--yes", "--mode", "dry-run")
    assert "tofu plan: +0 ~0 -0" in said, said[-4000:]


def _has_unknown(value: Any) -> bool:
    if isinstance(value, dict):
        return any(map(_has_unknown, value.values()))
    if isinstance(value, list):
        return any(map(_has_unknown, value))
    return value is True


def _planned_updates(place: Place) -> List[Tuple[str, str, Any, Any]]:
    """What the plan of the last dry run updates: (resource type, attribute, before, after).

    Anything created, destroyed or replaced fails, but for ``place.reattached``. An attribute the module does not write and
    the provider only reads again after the apply is no update."""
    [workdir] = place._workdirs()
    module = json.loads((workdir / "main.tf.json").read_text(encoding="utf-8"))
    shown = runner.tofu_show_plan(str(workdir), plan_file="tfplan", env=place.tofu_env())
    assert shown is not None, "no saved plan to read"
    updates = []
    for resource in shown["resource_changes"]:
        change = resource["change"]
        if change["actions"] in (["no-op"], ["read"]):
            continue
        if any(resource["type"] == t and part in resource["name"] for t, part in place.reattached):
            continue
        assert change["actions"] == ["update"], (resource["address"], change["actions"])
        written = module["resource"][resource["type"]][resource["name"]]
        before, after = change["before"], change["after"]
        unknown = change.get("after_unknown") or {}
        for attribute in sorted(set(before) | set(after) | set(unknown)):
            unread = _has_unknown(unknown.get(attribute))
            if unread and attribute not in written:
                continue
            if unread or before.get(attribute) != after.get(attribute):
                updates.append(
                    (resource["type"], attribute, before.get(attribute), after.get(attribute))
                )
    return updates


# ---------------------------------------------------------------------------
# DuckDB
# ---------------------------------------------------------------------------


class DuckDb(Place):
    """Nothing is provisioned, so there is nothing to destroy and no grant to make.

    The local provider keeps no state: ``fluid plan`` lists every action each time. "Nothing
    to do" is therefore shown as a second plan equal to the first.
    """

    platform = "duckdb"

    def binding(self) -> Dict[str, Any]:
        return {"platform": "local", "format": "parquet", "location": {"path": "out/loans.parquet"}}

    def rows(self) -> Optional[int]:
        import duckdb

        files = sorted((self.folder / "out").rglob("*.parquet"))
        if not files:
            return 0
        with contextlib.closing(duckdb.connect()) as con:
            return con.execute(
                "SELECT count(*) FROM read_parquet(?)", [[str(f) for f in files]]
            ).fetchone()[0]


def _isolate(monkeypatch: Any, root: Path, **variables: str) -> None:
    """A HOME of this test's own, no real credential, only the variables named here."""
    real_extensions = Path.home() / ".duckdb"
    env = isolated_environ(
        root,
        drop_prefixes=("AWS_", "GOOGLE_", "SNOWFLAKE_", "DATABRICKS_"),
        set_vars=variables,
    )
    # DuckDB keeps its installed extensions under HOME: a new HOME would download them again.
    if real_extensions.is_dir():
        with contextlib.suppress(OSError):
            (Path(env["HOME"]) / ".duckdb").symlink_to(real_extensions, target_is_directory=True)
    for name in set(os.environ) - set(env):
        monkeypatch.delenv(name)
    for name, value in env.items():
        if os.environ.get(name) != value:
            monkeypatch.setenv(name, value)


@pytest.fixture
def duckdb_place(monkeypatch: Any, tmp_path: Path) -> Iterator[Place]:
    _isolate(monkeypatch, tmp_path)
    place = DuckDb(tmp_path / "product")
    monkeypatch.chdir(place.folder)
    yield place


# ---------------------------------------------------------------------------
# AWS
# ---------------------------------------------------------------------------


class Aws(Place):
    """S3 and a Glue table by ``fluid apply``; the build writes Parquet under the table.

    The labels are the contract's. ``fluid test`` is not run: it runs no quality rule on
    AWS, so for a contract that declares one it exits 1.
    """

    platform = "aws"
    provider = "aws"
    tests = False

    def __init__(self, folder: Path, client: Any, region: str, stem: str) -> None:
        super().__init__(folder)
        self.client = client
        self.region = region
        self.bucket = stem
        self.database = stem.replace("-", "_")

    def binding(self) -> Dict[str, Any]:
        return {
            "platform": "aws",
            "format": "parquet",
            "location": {
                "region": self.region,
                "bucket": self.bucket,
                "path": "loans/",
                "database": self.database,
                "table": "loans",
            },
        }

    def _keys(self) -> List[str]:
        s3 = self.client("s3")
        if self.bucket not in [b["Name"] for b in s3.list_buckets()["Buckets"]]:
            return []
        listed = s3.list_objects_v2(Bucket=self.bucket)
        return [entry["Key"] for entry in listed.get("Contents", [])]

    def rows(self) -> Optional[int]:
        import io

        import pyarrow.parquet as pq

        s3 = self.client("s3")
        return sum(
            pq.read_table(
                io.BytesIO(s3.get_object(Bucket=self.bucket, Key=key)["Body"].read())
            ).num_rows
            for key in self._keys()
            if key.startswith("loans/") and key.endswith(".parquet")
        )

    def objects(self) -> List[str]:
        found = [
            f"bucket {b['Name']}"
            for b in self.client("s3").list_buckets()["Buckets"]
            if b["Name"].startswith(self.bucket)
        ]
        glue = self.client("glue")
        for database in glue.get_databases()["DatabaseList"]:
            if database["Name"] == self.database:
                found.append(f"database {self.database}")
                tables = glue.get_tables(DatabaseName=self.database)["TableList"]
                found.extend(f"table {t['Name']}" for t in tables)
        return found

    def published(self) -> str:
        glue = self.client("glue")
        return json.dumps(
            [
                glue.get_database(Name=self.database)["Database"],
                glue.get_tables(DatabaseName=self.database)["TableList"],
            ],
            default=str,
        )


class AwsStandIn(Aws):
    """moto keeps the objects and the catalog. Its Athena runs no query, so the row count
    ``fluid verify`` asks Athena for never comes back, and ``verify`` is not run here."""

    verifies = False


@pytest.fixture
def aws_emulator(monkeypatch: Any, tmp_path: Path) -> Iterator[Place]:
    """A moto server of this test's own. moto keeps its records per process, not per server,
    so they are reset first: without that one version sees the objects of the one before."""
    import boto3

    from ._tofu_moto import moto_endpoint

    server = moto_endpoint()
    endpoint = next(server)
    try:
        _isolate(
            monkeypatch,
            tmp_path,
            AWS_ENDPOINT_URL=endpoint,
            AWS_ACCESS_KEY_ID="testing",
            AWS_SECRET_ACCESS_KEY="testing",  # noqa: S106 (dummy)  # pragma: allowlist secret
            AWS_REGION="eu-west-1",
            AWS_DEFAULT_REGION="eu-west-1",
            AWS_CONFIG_FILE=os.devnull,
            AWS_SHARED_CREDENTIALS_FILE=os.devnull,
            AWS_EC2_METADATA_DISABLED="true",
        )

        def client(service: str) -> Any:
            return boto3.client(service, endpoint_url=endpoint, region_name="eu-west-1")

        place = AwsStandIn(
            tmp_path / "product", client, "eu-west-1", f"fluid-lib-{uuid.uuid4().hex[:10]}"
        )
        monkeypatch.chdir(place.folder)
        yield place
    finally:
        server.close()


def _switched_on(cloud: str) -> None:
    name = f"FLUID_IAC_LIVE_{cloud}"
    if os.environ.get(name, "").strip().lower() not in ("1", "true", "yes", "on"):
        pytest.skip(f"live tests are opt-in: set {name}=1")
    if runner.tofu_path() is None:
        pytest.skip("the `tofu` (OpenTofu) binary is not on PATH")


@pytest.fixture(scope="module")
def aws_live_sweep(request: Any) -> Iterator[None]:
    yield
    import boto3

    from .conftest import LIVE_NAMES, _print_sweep

    session = boto3.session.Session()
    _print_sweep(
        request.config,
        sweep_aws(session.client, session.resource, LIVE_NAMES, after=sweep_after()),
    )


@pytest.fixture
def aws_live(request: Any, monkeypatch: Any, tmp_path: Path) -> Iterator[Place]:
    """A sign-in and a region are all this needs: no role the other AWS tiers pass to services."""
    from .conftest import LIVE_NAMES

    _switched_on("AWS")
    boto3 = pytest.importorskip("boto3", reason="the [aws] extra")
    session = boto3.session.Session()
    if not session.region_name:
        pytest.skip("no AWS region: set AWS_REGION, or a region on the profile")
    if session.client("sts").get_caller_identity()["Arn"].endswith(":root"):
        pytest.skip("live AWS tests refuse to run with root credentials")
    monkeypatch.setenv("AWS_REGION", session.region_name)
    request.getfixturevalue("aws_live_sweep")
    place = Aws(tmp_path / "product", session.client, session.region_name, LIVE_NAMES.name("lib"))
    monkeypatch.chdir(place.folder)
    try:
        yield place
    finally:
        place.destroy()


# ---------------------------------------------------------------------------
# Google Cloud
# ---------------------------------------------------------------------------


class Gcp(Place):
    """A BigQuery dataset and table by ``fluid apply``; the build loads the rows with a load
    job. The labels are the contract's."""

    platform = "gcp"
    provider = "gcp"

    def __init__(self, folder: Path, project: str, dataset: str) -> None:
        super().__init__(folder)
        self.project = project
        self.dataset = dataset

    def binding(self) -> Dict[str, Any]:
        return {
            "platform": "gcp",
            "format": "bigquery_table",
            "location": {
                "project": self.project,
                "dataset": self.dataset,
                "table": "loans",
                "region": os.environ.get("FLUID_GCP_REGION", "europe-west1"),
            },
        }


class GcpStandIn(Gcp):
    """``_fake_bigquery`` stores datasets and tables: it runs no load job and no query, so the
    build and ``fluid test`` are not run here, nor ``fluid verify``, which asks for the record
    of that build."""

    builds = False
    tests = False
    verifies = False

    def __init__(self, folder: Path, fake: Any, dataset: str) -> None:
        super().__init__(folder, "forge-emulated", dataset)
        self.fake = fake

    def objects(self) -> List[str]:
        return [f"dataset {key}" for key in self.fake.datasets if key[1] == self.dataset] + [
            f"table {key}" for key in self.fake.tables if key[1] == self.dataset
        ]

    def published(self) -> str:
        return json.dumps(
            [list(self.fake.datasets.values()), list(self.fake.tables.values())], default=str
        )


class GcpReal(Gcp):
    """Looked at with the identity ``fluid`` itself uses (Application Default Credentials)."""

    def __init__(self, folder: Path, client: Any, project: str, dataset: str) -> None:
        super().__init__(folder, project, dataset)
        self.client = client

    def rows(self) -> Optional[int]:
        return self.client.get_table(f"{self.project}.{self.dataset}.loans").num_rows

    def _tables(self) -> List[Any]:
        if self.dataset not in [d.dataset_id for d in self.client.list_datasets()]:
            return []
        return [self.client.get_table(t.reference) for t in self.client.list_tables(self.dataset)]

    def objects(self) -> List[str]:
        found = [
            f"dataset {d.dataset_id}"
            for d in self.client.list_datasets()
            if d.dataset_id == self.dataset
        ]
        return found + [f"table {t.table_id}" for t in self._tables()]

    def published(self) -> str:
        dataset = self.client.get_dataset(f"{self.project}.{self.dataset}")
        return json.dumps(
            [dataset.to_api_repr(), [t.to_api_repr() for t in self._tables()]], default=str
        )


def _point_the_provider_at(folder: Path, endpoint: str) -> None:
    """The provider override the other BigQuery tests write, in the workdir ``fluid`` will use.

    A file and not a variable of the environment: the provider takes no other endpoint than the
    one written here, so nothing is sent to Google."""
    workdir = folder / ".fluid" / "iac" / "gcp" / safe_ident("silver.library.loans")
    workdir.mkdir(parents=True)
    provider = {
        "project": "forge-emulated",
        "access_token": "fake-token",  # pragma: allowlist secret (not a credential)
        "big_query_custom_endpoint": endpoint,
        "add_terraform_attribution_label": False,
    }
    (workdir / "provider.tf.json").write_text(
        json.dumps({"provider": {"google": provider}}), encoding="utf-8"
    )


@pytest.fixture
def gcp_emulator(monkeypatch: Any, tmp_path: Path) -> Iterator[Place]:
    from ._fake_bigquery import FakeBigQuery

    fake = FakeBigQuery().start()
    try:
        _isolate(monkeypatch, tmp_path, GOOGLE_CLOUD_PROJECT="forge-emulated")
        place = GcpStandIn(tmp_path / "product", fake, f"fluid_lib_{uuid.uuid4().hex[:10]}")
        _point_the_provider_at(place.folder, fake.endpoint)
        monkeypatch.chdir(place.folder)
        yield place
    finally:
        fake.stop()


@pytest.fixture(scope="module")
def gcp_live_sweep(request: Any) -> Iterator[None]:
    yield
    from google.cloud import bigquery

    from .conftest import LIVE_NAMES, _print_sweep

    project = _gcp_project()

    def client(service: str) -> Any:
        if service != "bigquery":  # the product makes nothing else
            raise LookupError(service)
        return bigquery.Client(project=project)

    _print_sweep(request.config, sweep_gcp(client, project, LIVE_NAMES, after=sweep_after()))


def _gcp_project() -> str:
    return os.environ.get("FLUID_GCP_PROJECT") or os.environ.get("GOOGLE_CLOUD_PROJECT") or ""


@pytest.fixture
def gcp_live(request: Any, monkeypatch: Any, tmp_path: Path) -> Iterator[Place]:
    """Application Default Credentials and a project are all this needs."""
    from .conftest import LIVE_NAMES

    _switched_on("GCP")
    project = _gcp_project()
    if not project:
        pytest.skip("no project: set FLUID_GCP_PROJECT or GOOGLE_CLOUD_PROJECT")
    bigquery = pytest.importorskip("google.cloud.bigquery", reason="the [gcp] extra")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", project)
    request.getfixturevalue("gcp_live_sweep")
    dataset = f"{LIVE_NAMES.underscored}_lib_{uuid.uuid4().hex[:10]}"
    client = bigquery.Client(project=project)
    place = GcpReal(tmp_path / "product", client, project, dataset)
    monkeypatch.chdir(place.folder)
    try:
        yield place
    finally:
        place.destroy()


# ---------------------------------------------------------------------------
# Snowflake (no emulator: the Terraform provider needs a real account)
# ---------------------------------------------------------------------------


class Snowflake(Place):
    """Database, schema and table by ``fluid apply``; inline SQL on Snowflake writes the rows,
    and the session's own role is granted SELECT."""

    platform = "snowflake"
    provider = "snowflake"
    version_written = (("snowflake_table", "comment"), ("snowflake_tag_association", "tag_value"))
    # The provider reads ``created_on`` again after a change of the table, so OpenTofu cannot
    # know beforehand that it is the same table, and attaches the quality metrics again.
    reattached = (("snowflake_execute", "_dmf_"), ("terraform_data", "_dmf_table"))

    def __init__(self, folder: Path, database: str, role: str, connection: Any) -> None:
        super().__init__(folder)
        self.database = database
        self.role = role
        self.connection = connection

    def binding(self) -> Dict[str, Any]:
        return {
            "platform": "snowflake",
            "format": "snowflake_table",
            "location": {"database": self.database, "schema": "LIBRARY", "table": "LOANS"},
        }

    def readers(self) -> List[str]:
        return [f"role:{self.role}"]

    def build(self) -> Dict[str, Any]:
        rows = " UNION ALL ".join(
            f"SELECT {n}, '{member}', '{title}', CAST('{day}' AS DATE), {days}"
            for n, member, title, day, days in ROWS
        )
        return {
            "id": "load_loans",
            "pattern": "embedded-logic",
            "engine": "sql",
            "properties": {
                "sql": f"INSERT OVERWRITE INTO {self.database}.LIBRARY.LOANS {rows}"  # nosec B608
            },
            "outputs": ["loans"],
            "execution": {"runtime": {"platform": "snowflake"}},
        }

    def _rows(self, statement: str) -> List[Any]:
        with contextlib.closing(self.connection.cursor()) as cur:
            cur.execute(statement)
            return cur.fetchall()

    def rows(self) -> Optional[int]:
        statement = f'SELECT COUNT(*) FROM "{self.database}"."LIBRARY"."LOANS"'  # nosec B608
        return self._rows(statement)[0][0]

    def objects(self) -> List[str]:
        return [
            f"database {row[1]}" for row in self._rows(f"SHOW DATABASES LIKE '{self.database}'")
        ]

    def published(self) -> str:
        return json.dumps(
            [
                self._rows(f"SHOW TABLES IN DATABASE {self.database}"),
                self._rows(f'DESC TABLE "{self.database}"."LIBRARY"."LOANS"'),
            ],
            default=str,
        )


@pytest.fixture
def snowflake_live(request: Any, monkeypatch: Any, tmp_path: Path) -> Iterator[Place]:
    from .conftest import LIVE_NAMES

    connection = request.getfixturevalue("sf_connection")  # skips when the tier is off
    role = os.environ.get("SNOWFLAKE_ROLE", "")
    if not role:
        with contextlib.closing(connection.cursor()) as cur:
            cur.execute("SELECT CURRENT_ROLE()")
            role = cur.fetchall()[0][0]
    place = Snowflake(tmp_path / "product", LIVE_NAMES.snowflake_database("LIB"), role, connection)
    monkeypatch.chdir(place.folder)
    try:
        yield place
    finally:
        try:
            place.destroy()
        finally:
            with contextlib.closing(connection.cursor()) as cur:
                cur.execute(f'DROP DATABASE IF EXISTS "{place.database}"')


# ---------------------------------------------------------------------------
# Databricks
# ---------------------------------------------------------------------------


class Databricks(Place):
    """Schema, Delta table and a SELECT grant to every user of the account by ``fluid apply``;
    the build stages Parquet in a volume and runs ``INSERT OVERWRITE`` on the warehouse."""

    platform = "databricks"
    provider = "databricks"
    version_written = (("databricks_entity_tag_assignment", "tag_value"),)

    def __init__(self, folder: Path, catalog: str, schema: str) -> None:
        super().__init__(folder)
        self.catalog = catalog
        self.schema = schema

    def binding(self) -> Dict[str, Any]:
        return {
            "platform": "databricks",
            "format": "delta_table",
            "location": {"database": self.catalog, "schema": self.schema, "table": "loans"},
        }

    def readers(self) -> List[str]:
        return ["group:account users"]


class DatabricksStandIn(Databricks):
    """``_fake_databricks`` runs the statements forge-cli sends to provision and load, and no
    other query, so ``fluid test`` is not run here."""

    tests = False

    def __init__(self, folder: Path, fake: Any, schema: str) -> None:
        super().__init__(folder, "main", schema)
        self.fake = fake

    def rows(self) -> Optional[int]:
        return len(self.fake.rows(f"main.{self.schema}.loans"))

    def objects(self) -> List[str]:
        return [f"table {name}" for name in self.fake.tables if f".{self.schema}." in name]

    def published(self) -> str:
        table = self.fake.tables[f"main.{self.schema}.loans"]
        return json.dumps(table, default=str)


class DatabricksReal(Databricks):
    def __init__(self, folder: Path, client: Any, catalog: str, schema: str) -> None:
        super().__init__(folder, catalog, schema)
        self.client = client

    def rows(self) -> Optional[int]:
        statement = f"SELECT COUNT(*) FROM `{self.catalog}`.`{self.schema}`.`loans`"  # nosec B608
        answer = self.client.statement_execution.execute_statement(
            statement=statement,
            warehouse_id=os.environ["DATABRICKS_WAREHOUSE_ID"],
            wait_timeout="50s",
        )
        return int(answer.result.data_array[0][0])

    def _schemas(self) -> List[str]:
        return [s.name for s in self.client.schemas.list(catalog_name=self.catalog)]

    def objects(self) -> List[str]:
        if self.schema not in self._schemas():
            return []
        tables = self.client.tables.list(catalog_name=self.catalog, schema_name=self.schema)
        return [f"schema {self.schema}"] + [f"table {t.name}" for t in tables]

    def published(self) -> str:
        table = self.client.tables.get(f"{self.catalog}.{self.schema}.loans")
        return json.dumps(table.as_dict(), default=str)


@pytest.fixture
def databricks_emulator(monkeypatch: Any, tmp_path: Path) -> Iterator[Place]:
    pytest.importorskip("databricks.sdk", reason="the [databricks] extra")
    from ._fake_databricks import FakeDatabricks

    fake = FakeDatabricks().start()
    fake.add_volume("main.staging.landing")
    # the catalog's owner does this once; forge-cli grants nothing on a catalog
    fake.grant_catalog("main", "account users", "USE_CATALOG")
    try:
        config = tmp_path / "databrickscfg"
        config.write_text("", encoding="utf-8")
        _isolate(
            monkeypatch,
            tmp_path,
            DATABRICKS_HOST=fake.endpoint,
            DATABRICKS_TOKEN="dapi-fake-token",  # pragma: allowlist secret
            DATABRICKS_CONFIG_FILE=str(config),
            DATABRICKS_WAREHOUSE_ID=fake.warehouse_id,
            DATABRICKS_STAGING_VOLUME="/Volumes/main/staging/landing",
        )
        place = DatabricksStandIn(tmp_path / "product", fake, f"fluid_lib_{uuid.uuid4().hex[:10]}")
        monkeypatch.chdir(place.folder)
        yield place
    finally:
        fake.stop()


#: What a live Databricks run needs besides a sign-in the SDK and the provider both read.
_DATABRICKS_SETTINGS = ("DATABRICKS_HOST", "DATABRICKS_WAREHOUSE_ID", "FLUID_DATABRICKS_CATALOG")


def _drop_databricks_schema(client: Any, catalog: str, schema: str) -> None:
    """The schema with what a run can have left in it: tables and volumes."""
    for table in client.tables.list(catalog_name=catalog, schema_name=schema):
        client.tables.delete(table.full_name)
    for volume in client.volumes.list(catalog_name=catalog, schema_name=schema):
        client.volumes.delete(volume.full_name)
    client.schemas.delete(f"{catalog}.{schema}")


@pytest.fixture(scope="module")
def databricks_live_sweep() -> Iterator[None]:
    yield
    import databricks.sdk

    from .conftest import LIVE_NAMES

    client = databricks.sdk.WorkspaceClient()
    catalog = os.environ["FLUID_DATABRICKS_CATALOG"]
    now = datetime.datetime.now(datetime.timezone.utc)
    for schema in client.schemas.list(catalog_name=catalog):
        made = None
        if schema.created_at:
            made = datetime.datetime.fromtimestamp(schema.created_at / 1000, datetime.timezone.utc)
        if LIVE_NAMES.sweepable(schema.name, made, now=now, after=sweep_after()):
            _drop_databricks_schema(client, catalog, schema.name)


@pytest.fixture
def databricks_live(request: Any, monkeypatch: Any, tmp_path: Path) -> Iterator[Place]:
    """The run makes its own schema for the product and its own one, with a volume, to stage
    the rows in: nothing shared is written. The catalog's owner grants ``USE CATALOG`` on it to
    ``account users`` once, or ``fluid verify`` reports that the readers cannot reach the table.
    """
    from .conftest import LIVE_NAMES

    _switched_on("DATABRICKS")
    missing = [name for name in _DATABRICKS_SETTINGS if not os.environ.get(name)]
    if missing:
        pytest.skip(f"missing Databricks settings: {', '.join(missing)}")
    sdk = pytest.importorskip("databricks.sdk", reason="the [databricks] extra")
    from databricks.sdk.service.catalog import VolumeType

    client = sdk.WorkspaceClient()
    catalog = os.environ["FLUID_DATABRICKS_CATALOG"]
    request.getfixturevalue("databricks_live_sweep")
    uid = uuid.uuid4().hex[:10]
    schema = f"{LIVE_NAMES.underscored}_lib_{uid}"
    staging = f"{LIVE_NAMES.underscored}_stage_{uid}"
    place = DatabricksReal(tmp_path / "product", client, catalog, schema)
    client.schemas.create(name=staging, catalog_name=catalog)
    try:
        client.volumes.create(
            catalog_name=catalog,
            schema_name=staging,
            name="landing",
            volume_type=VolumeType.MANAGED,
        )
        monkeypatch.setenv("DATABRICKS_STAGING_VOLUME", f"/Volumes/{catalog}/{staging}/landing")
        monkeypatch.chdir(place.folder)
        try:
            yield place
        finally:
            place.destroy()
    finally:
        _drop_databricks_schema(client, catalog, staging)


# ---------------------------------------------------------------------------
# The tests
# ---------------------------------------------------------------------------

_PLACES = [
    pytest.param("duckdb_place", id="duckdb"),
    pytest.param(
        "aws_emulator",
        id="aws-moto",
        marks=[pytest.mark.aws, pytest.mark.provider, _NEEDS_TOFU, requires_moto()],
    ),
    pytest.param(
        "gcp_emulator",
        id="gcp-stand-in",
        marks=[pytest.mark.gcp, pytest.mark.provider, _NEEDS_TOFU],
    ),
    pytest.param(
        "databricks_emulator",
        id="databricks-stand-in",
        marks=[pytest.mark.databricks, pytest.mark.provider, _NEEDS_TOFU],
    ),
    pytest.param(
        "aws_live", id="aws", marks=[pytest.mark.aws, pytest.mark.provider, pytest.mark.slow]
    ),
    pytest.param(
        "gcp_live", id="gcp", marks=[pytest.mark.gcp, pytest.mark.provider, pytest.mark.slow]
    ),
    pytest.param(
        "snowflake_live",
        id="snowflake",
        marks=[pytest.mark.snowflake, pytest.mark.provider, pytest.mark.slow],
    ),
    pytest.param(
        "databricks_live",
        id="databricks",
        marks=[pytest.mark.databricks, pytest.mark.provider, pytest.mark.slow],
    ),
]


def _apply_and_build(place: Place, capfd: Any, path: str) -> None:
    _fluid(capfd, "apply", path, "--yes")
    if place.builds:
        _fluid(capfd, "apply", path, "--yes", "--mode", "amend-and-build")
        assert place.rows() in (None, len(ROWS))


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("where", _PLACES)
def test_the_product_from_validate_to_destroy(
    where: str, version: str, request: Any, capfd: Any
) -> None:
    _needs(version)
    place: Place = request.getfixturevalue(where)
    # refused before anything is made
    record = _record_folder(where.removesuffix("_place"), version)
    path = place.write(place.contract(version))

    try:
        _fluid(capfd, "validate", path)
        first = _plan(capfd, path, version, "runtime/plan.json")
        _fluid(capfd, "apply", "runtime/plan.json", "--yes")
        if place.builds:
            _fluid(capfd, "apply", path, "--yes", "--mode", "amend-and-build")
            assert place.rows() in (None, len(ROWS))
        if place.tests:
            _fluid(capfd, "test", path, keep=record and record / "test.txt")
        if place.verifies:
            _fluid(capfd, "verify", path, "--strict", keep=record and record / "verify.txt")
        if place.provider is None:
            assert _plan(capfd, path, version, "runtime/plan-again.json") == first
        else:
            _assert_nothing_to_do(capfd, path)
    finally:
        if record is not None:
            place.keep(record)

    place.destroy()
    assert place.provider is None or place.objects() == []


@pytest.mark.parametrize("target", VERSIONS[1:])
@pytest.mark.parametrize("where", _PLACES)
def test_a_change_of_the_version_alone_changes_nothing_else(
    where: str, target: str, request: Any, capfd: Any
) -> None:
    """Applied as the first version, then planned as each later one up to ``target``. Where the
    platform shows the version, that value is updated, applied, and then nothing is left."""
    _needs(target)
    place: Place = request.getfixturevalue(where)
    path = place.write(place.contract(VERSIONS[0]))
    _apply_and_build(place, capfd, path)
    applied = _plan(capfd, path, VERSIONS[0], "runtime/plan.json")

    current = VERSIONS[0]
    for version in VERSIONS[1 : VERSIONS.index(target) + 1]:
        if version not in BUNDLED_VERSIONS:
            continue
        place.write(place.contract(version))
        assert _plan(capfd, path, version, "runtime/plan.json") == applied
        if place.provider is None:
            continue
        if not place.version_written:
            _assert_nothing_to_do(capfd, path)
            continue
        _fluid(capfd, "apply", path, "--yes", "--mode", "dry-run")
        updates = _planned_updates(place)
        assert sorted((kind, name) for kind, name, _, _ in updates) == sorted(
            place.version_written
        ), updates
        for _, _, before, after in updates:
            assert current in before and after == before.replace(current, version)
        rows = place.rows()
        _fluid(capfd, "apply", path, "--yes")
        _assert_nothing_to_do(capfd, path)
        assert place.rows() == rows
        current = version


@pytest.mark.parametrize("version", VERSIONS[1:])
def test_the_snowflake_plan_differs_only_in_the_version(
    version: str, monkeypatch: Any, tmp_path: Path, capfd: Any
) -> None:
    """The one platform with no stand-in: its plan and its module, written without an account."""
    _needs(version)
    _isolate(
        monkeypatch,
        tmp_path,
        SNOWFLAKE_ACCOUNT="forge-emulated",
        SNOWFLAKE_USER="nobody",
        SNOWFLAKE_PASSWORD="not-a-password",  # noqa: S106 (unused)  # pragma: allowlist secret
    )
    place = Snowflake(tmp_path / "product", "FLUID_LIBRARY", "SYSADMIN", None)
    monkeypatch.chdir(place.folder)
    made = []
    for each in (VERSIONS[0], version):
        path = place.write(place.contract(each))
        plan = _plan(capfd, path, each, "runtime/plan.json")
        _fluid(capfd, "generate", "iac", path, "--out", "iac")
        module = "".join(
            p.read_text(encoding="utf-8") for p in sorted(Path("iac").rglob("*.tf.json"))
        )
        assert each in module
        made.append((plan, module.replace(each, "<version>")))
    assert made[0] == made[1]


# ---------------------------------------------------------------------------
# A second product, 0.8.0 only: an open platform name, a workspace, an extension
# ---------------------------------------------------------------------------

_MARKER = "shelf-mark-7f3a"
_EXTENSIONS = {"com.example.costs": {"note": _MARKER}}


def _second_product(place: Place, version: str) -> Dict[str, Any]:
    """The product with an extension nobody requires in four places."""
    document = place.contract(version)
    document["extensions"] = copy.deepcopy(_EXTENSIONS)
    expose = document["exposes"][0]
    expose["extensions"] = copy.deepcopy(_EXTENSIONS)
    expose["binding"]["extensions"] = copy.deepcopy(_EXTENSIONS)
    expose["contract"]["schema"][0]["extensions"] = copy.deepcopy(_EXTENSIONS)
    return document


@pytest.mark.parametrize("where", _PLACES)
def test_an_extension_reaches_no_platform(where: str, request: Any, capfd: Any) -> None:
    version = VERSIONS[-1]
    _needs(version)
    place: Place = request.getfixturevalue(where)
    path = place.write(_second_product(place, version))

    _fluid(capfd, "validate", path)
    _apply_and_build(place, capfd, path)

    assert _MARKER not in place.published()
    for workdir in place._workdirs():
        assert _MARKER not in (workdir / "main.tf.json").read_text(encoding="utf-8")

    place.destroy()
    assert place.provider is None or place.objects() == []


@pytest.mark.parametrize("where", _PLACES)
def test_a_platform_name_nobody_knows_stops_and_creates_nothing(
    where: str, request: Any, capfd: Any
) -> None:
    """Beside the known output, one on ``acme``: reading goes on, acting stops and names it."""
    version = VERSIONS[-1]
    _needs(version)
    place: Place = request.getfixturevalue(where)
    document = _second_product(place, version)
    unknown = copy.deepcopy(document["exposes"][0])
    unknown["exposeId"] = "loans_elsewhere"
    unknown["binding"] = {
        "platform": "acme",
        "format": "table",
        "location": {"database": "library", "table": "loans"},
    }
    document["exposes"].append(unknown)
    path = place.write(document)

    _fluid(capfd, "validate", path, "--spec-only")
    for argv in (("plan", path, "--out", "runtime/plan.json"), ("apply", path, "--yes")):
        assert "acme" in _stopped(capfd, *argv)
    assert place.provider is None or place.objects() == []


@pytest.mark.parametrize("where", [p for p in _PLACES if str(p.values[0]).startswith("databricks")])
def test_a_workspace_in_the_binding_is_refused_on_databricks(
    where: str, request: Any, capfd: Any
) -> None:
    """0.8.0 lets a binding name its workspace. No emitter reads it, and Databricks, the
    platform here that has workspaces, refuses it rather than leave it out."""
    version = VERSIONS[-1]
    _needs(version)
    place: Place = request.getfixturevalue(where)
    document = place.contract(version)
    document["exposes"][0]["binding"]["location"]["workspace"] = "lending"
    path = place.write(document)

    for argv in (("validate", path), ("apply", path, "--yes")):
        said = _stopped(capfd, *argv)
        assert "sets binding.location.workspace, which the Databricks emitter does not map" in said
        assert "Remove location.workspace." in said
    assert place.objects() == []


# ---------------------------------------------------------------------------
# What was kept, compared without an account
# ---------------------------------------------------------------------------

_KEPT = sorted(p.parent for p in _KEEP_ROOT.glob("*/*/*/main.tf.json")) if _KEEP_ROOT else []


@pytest.mark.parametrize("record", _KEPT, ids=lambda r: "/".join(r.parts[-3:]))
def test_a_later_forge_writes_the_module_that_was_kept(
    record: Path, monkeypatch: Any, tmp_path: Path, capfd: Any
) -> None:
    """The module this forge-cli writes from a kept contract against the one that was applied.
    Nothing signs in: ``fluid generate iac`` needs no account."""
    contract = yaml.safe_load((record / "contract.fluid.yaml").read_text(encoding="utf-8"))
    _needs(contract["fluidVersion"])
    _isolate(
        monkeypatch,
        tmp_path,
        SNOWFLAKE_ACCOUNT="forge-emulated",
        SNOWFLAKE_USER="nobody",
        SNOWFLAKE_PASSWORD="not-a-password",  # noqa: S106 (unused)  # pragma: allowlist secret
    )
    if record.parts[-3] == "aws_emulator":
        # a module for an emulator names the catalog: it was written with an endpoint set
        monkeypatch.setenv("AWS_ENDPOINT_URL", "http://127.0.0.1:9")
    applied = (record / "main.tf.json").read_text(encoding="utf-8")
    # a Databricks module names the warehouse of the run, which the contract does not
    warehouse = re.search(r'"warehouse_id": "([^"$]+)"', applied)
    if warehouse:
        monkeypatch.setenv("DATABRICKS_WAREHOUSE_ID", warehouse.group(1))
    shutil.copyfile(record / "contract.fluid.yaml", tmp_path / "contract.fluid.yaml")
    monkeypatch.chdir(tmp_path)

    _fluid(capfd, "generate", "iac", "contract.fluid.yaml", "--out", "later")

    later = json.loads((tmp_path / "later" / "main.tf.json").read_text(encoding="utf-8"))
    kept = json.loads(applied)
    assert later.get("resource") == kept.get("resource")
    assert later.get("data") == kept.get("data")
