# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The GCP module holds nothing for an expose on another platform.

``binding.format`` was read before ``binding.platform``. A local Iceberg table with
``location.bucket: lake`` beside a BigQuery table got a ``google_storage_bucket`` "lake", in the
US and with ``force_destroy``, from ``fluid generate iac --provider gcp`` and from the apply.
"""

from __future__ import annotations

import copy
import json
from typing import Any, Dict

import pytest
import yaml

from fluid_build.iac.providers.gcp import GcpIacPlugin, resolve_gcp_target

pytestmark = pytest.mark.unit

BINDINGS: Dict[str, Dict[str, Any]] = {
    "bigquery_table": {"project": "library-1", "dataset": "library", "table": "lines"},
    "bigquery_view": {
        "project": "library-1",
        "dataset": "library",
        "view": "v",
        "query": "SELECT 1",
    },
    "gcs_bucket": {"bucket": "lake"},
    "pubsub_topic": {"topic": "lines"},
    "iceberg": {"bucket": "lake", "database": "commerce", "table": "lines"},
}
OTHER_PLATFORMS = ["local", "aws", "snowflake", "databricks", "confluent", "azure", "kubernetes"]


def _expose(name: str, binding: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "exposeId": name,
        "kind": "table",
        "binding": binding,
        "contract": {"schema": [{"name": "id", "type": "integer"}]},
    }


LOANS = _expose(
    "loans",
    {
        "platform": "gcp",
        "format": "bigquery_table",
        "location": {
            "project": "library-1",
            "dataset": "library",
            "table": "loans",
            "region": "europe-west1",
        },
    },
)


def _module(*exposes: Dict[str, Any]) -> Dict[str, Any]:
    contract = {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.loans_v1",
        "name": "Loans",
        "exposes": copy.deepcopy(list(exposes)),
    }
    return GcpIacPlugin().emit(contract)


@pytest.mark.parametrize("platform", OTHER_PLATFORMS)
@pytest.mark.parametrize("fmt", sorted(BINDINGS))
def test_an_expose_on_another_platform_adds_nothing(platform, fmt):
    binding = {"platform": platform, "format": fmt, "location": BINDINGS[fmt]}
    assert resolve_gcp_target(binding) is None
    assert _module(LOANS, _expose("lines", binding)) == _module(LOANS)


@pytest.mark.parametrize("platform", [None, "", "gcp", "GCP", "bigquery", "{{ env.PLATFORM }}"])
@pytest.mark.parametrize("fmt", sorted(BINDINGS))
def test_the_format_decides_on_gcp_and_where_no_platform_is_named(platform, fmt):
    binding: Dict[str, Any] = {"format": fmt, "location": BINDINGS[fmt]}
    if platform is not None:
        binding["platform"] = platform
    assert resolve_gcp_target(binding) is not None


def _generated(folder, monkeypatch, contract: Dict[str, Any], overlay: Dict[str, Any]) -> Dict:
    """The resources ``fluid generate iac --provider gcp`` writes, the planner's included."""
    from fluid_build.cli import main

    monkeypatch.chdir(folder)
    (folder / "overlays").mkdir()
    (folder / "overlays" / "dev.yaml").write_text(yaml.safe_dump(overlay), encoding="utf-8")
    (folder / "c.fluid.yaml").write_text(yaml.safe_dump(contract), encoding="utf-8")
    argv = ["generate", "iac", "c.fluid.yaml", "--env", "dev", "--provider", "gcp", "--out", "tf"]
    assert main(argv) == 0
    return json.loads((folder / "tf" / "main.tf.json").read_text(encoding="utf-8"))["resource"]


def _contract(*exposes: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.loans_v1",
        "name": "Loans",
        "metadata": {"layer": "Gold", "owner": {"team": "desk", "email": "desk@example.com"}},
        "exposes": list(exposes),
    }


def test_an_overlay_that_only_rebinds_the_platform_leaves_no_table(tmp_path, monkeypatch):
    second = copy.deepcopy(LOANS)
    second["exposeId"] = "returns"
    second["binding"]["location"]["table"] = "returns"
    overlay = {"exposes": [{"exposeId": "returns", "binding": {"platform": "local"}}]}
    resources = _generated(tmp_path, monkeypatch, _contract(LOANS, second), overlay)
    assert [t["table_id"] for t in resources["google_bigquery_table"].values()] == ["loans"]


@pytest.mark.parametrize("platform, topics", [("gcp", ["lines"]), ("local", [])])
def test_the_planner_asks_for_no_topic_either(tmp_path, monkeypatch, platform, topics):
    """The topic came twice: from the expose, and from the ``ps.ensure_topic`` the planner
    plans for it."""
    location = {"topic": "lines"}
    binding = {"platform": platform, "format": "pubsub_topic", "location": location}
    contract = _contract(LOANS, _expose("lines", binding))
    resources = _generated(tmp_path, monkeypatch, contract, {})
    assert [t["name"] for t in resources.get("google_pubsub_topic", {}).values()] == topics


def test_the_planner_grants_on_no_table_of_another_platform():
    import logging

    from fluid_build.providers.gcp.plan.planner import _plan_iam_policies

    policies = {"column_access": [{"principal": "group:desk@example.com", "columns": ["id"]}]}
    contract = _contract(LOANS)
    contract["metadata"]["policies"] = policies
    log = logging.getLogger("test")
    assert _plan_iam_policies(contract, "library-1", log)
    contract["exposes"][0] = copy.deepcopy(LOANS)
    contract["exposes"][0]["binding"]["platform"] = "local"
    assert _plan_iam_policies(contract, "library-1", log) == []


# ── A member this module writes, and an expose on another platform beside it ──

DESK = "group:desk@example.com"
POOL = {"packaging": {"mode": "shared", "pool": "shelf"}}
COLUMNS = {"columnRestrictions": [{"principal": DESK, "columns": ["ssn"], "access": "deny"}]}
ROWS = {"rowFilters": [{"principal": DESK, "where": "branch = CURRENT_REGION()"}]}


def _bucket_expose(path: str = "t1/", **binding: Any) -> Dict[str, Any]:
    location = {"bucket": "lake", "path": path, "region": "EU"}
    return _expose(
        "loans", {"platform": "gcp", "format": "gcs_file", "location": location, **binding}
    )


def _elsewhere(platform: str, location: Dict[str, Any], limits=None, fmt="iceberg"):
    expose = _expose("lines", {"platform": platform, "format": fmt, "location": location})
    if limits:
        expose["policy"] = {"authz": limits}
    return expose


def _granted(*exposes: Dict[str, Any], to=(), permissions=("read",), **extra: Any):
    grant: Dict[str, Any] = {"principal": DESK, "permissions": list(permissions)}
    if to:
        grant["resources"] = [f"$.exposes[?(@.exposeId=='{name}')]" for name in to]
    return {**_contract(*copy.deepcopy(exposes)), "accessPolicy": {"grants": [grant]}, **extra}


def _refusals(contract: Dict[str, Any]) -> "tuple[str, list]":
    """The kind the emitter refuses with (``""`` for none), and what ``fluid validate`` says."""
    from fluid_build.iac.base import UnsupportedBindingError
    from fluid_build.iac.governance_validation import _grant_placement_errors

    said = _grant_placement_errors(copy.deepcopy(contract))
    try:
        GcpIacPlugin().emit(copy.deepcopy(contract))
    except UnsupportedBindingError as exc:
        assert any(str(exc)[:60] in text for text in said), said
        return exc.kind, said
    return "", said


SNOWFLAKE = {"database": "D", "schema": "S", "table": "LINES"}


class TestAPathInASharedPool:
    """The member's condition holds for every object below the path, whoever wrote it."""

    @pytest.mark.parametrize(
        ("platform", "location"),
        [
            ("other", {"bucket": "lake", "path": "t1/sub"}),
            ("snowflake", {"warehouse": "gs://lake", "path": "t1/sub", **SNOWFLAKE}),
            ("snowflake", {"warehouse": "gs://lake/t1/sub", **SNOWFLAKE}),
            ("snowflake", {"warehouse": "gs://lake", "path": "gs://lake/t1/sub", **SNOWFLAKE}),
        ],
    )
    def test_a_grant_that_reaches_another_engines_files_is_refused(self, platform, location):
        contract = _granted(_bucket_expose(), _elsewhere(platform, location), to=["loans"], **POOL)
        kind, said = _refusals(contract)
        assert kind == "gcp-grant-scope-shared-bucket"
        assert "'lines' (path 't1/sub')" in " ".join(said)

    def test_one_beside_it_is_not_reached(self):
        beside = _elsewhere("other", {"bucket": "lake", "path": "t2/"})
        contract = _granted(_bucket_expose(), beside, to=["loans"], **POOL)
        assert _refusals(contract) == ("", [])

    def test_a_pool_only_our_expose_declares_counts_too(self):
        ours = _bucket_expose(**POOL)
        below = _elsewhere("other", {"bucket": "lake", "path": "t1/sub"})
        assert _refusals(_granted(ours, below, to=["loans"]))[0] == "gcp-grant-scope-shared-bucket"

    def test_a_table_in_s3_is_not_reached(self):
        """A bucket of S3 can have the same name, and a table on Glue names no scheme."""
        glue = {"bucket": "lake", "path": "t1/sub", "database": "d", "table": "lines"}
        contract = _granted(_bucket_expose(), _elsewhere("aws", glue), to=["loans"], **POOL)
        assert _refusals(contract) == ("", [])
        glue["path"] = "gs://lake/t1/sub"
        contract = _granted(_bucket_expose(), _elsewhere("aws", glue), to=["loans"], **POOL)
        assert _refusals(contract)[0] == "gcp-grant-scope-shared-bucket"

    def test_a_grant_on_the_other_expose_alone_writes_nothing(self):
        below = _elsewhere("other", {"bucket": "lake", "path": "t1/sub"})
        assert _refusals(_granted(_bucket_expose(), below, to=["lines"], **POOL)) == ("", [])


class TestTheLimitsOfAnExposeElsewhere:
    """Nothing here holds them, so a member that reads its data is refused."""

    BUCKET = {"bucket": "lake", "path": "t2"}
    TABLE = {"project": "library-1", "dataset": "library", "table": "lines"}

    @pytest.mark.parametrize("limits", [COLUMNS, ROWS])
    @pytest.mark.parametrize(
        ("ours", "platform", "location", "fmt", "extra"),
        [
            (_bucket_expose(), "other", BUCKET, "iceberg", {}),
            (
                _bucket_expose(),
                "snowflake",
                {"warehouse": "gs://lake/t1/sub", **SNOWFLAKE},
                "iceberg",
                {},
            ),
            (_bucket_expose(), "other", {"bucket": "lake", "path": "t1/sub"}, "iceberg", POOL),
            (_bucket_expose(), "other", {"bucket": "lake"}, "iceberg", POOL),
            (
                _bucket_expose(),
                "other",
                {"bucket": "lake", "path": "gs://lake/t1/sub"},
                "iceberg",
                POOL,
            ),
            (_bucket_expose(), "aws", BUCKET, "gcs_bucket", {}),
            (LOANS, "other", {"warehouse": "gs://own/x", "dataset": "library"}, "iceberg", {}),
            (
                LOANS,
                "other",
                {"bucket": "own", "catalog": "bigquery", "database": "library", "table": "lines"},
                "iceberg",
                {},
            ),
            (LOANS, "kubernetes", {**TABLE, "project": "{{ env.P }}"}, "bigquery_table", {}),
            (LOANS, "kubernetes", TABLE, "bigquery_table", {}),
            (LOANS, "kubernetes", {**TABLE, "table": "loans"}, "bigquery_table", POOL),
        ],
        ids=[
            "bucket",
            "warehouse",
            "pool",
            "pool-no-path",
            "pool-uri-path",
            "aws-names-gcs",
            "iceberg-dataset",
            "iceberg-bigquery-catalog",
            "project-from-a-variable",
            "dataset",
            "pool-same-table",
        ],
    )
    def test_a_member_that_reads_past_them_is_refused(
        self, ours, platform, location, fmt, extra, limits
    ):
        contract = _granted(ours, _elsewhere(platform, location, limits, fmt), **extra)
        kind, said = _refusals(contract)
        assert kind == "gcp-grant-bypasses-limits"
        assert f"policy.authz.{next(iter(limits))}" in " ".join(said)

    @pytest.mark.parametrize(
        ("ours", "other", "options"),
        [
            (_bucket_expose(), _elsewhere("other", BUCKET), {}),
            (_bucket_expose(), _elsewhere("other", {"bucket": "own"}, COLUMNS), {}),
            (_bucket_expose(), _elsewhere("aws", BUCKET, COLUMNS), {}),
            (_bucket_expose(), _elsewhere("other", BUCKET, COLUMNS), POOL),
            (LOANS, _elsewhere("kubernetes", TABLE, COLUMNS, "bigquery_table"), POOL),
            (
                LOANS,
                _elsewhere("kubernetes", TABLE, COLUMNS, "bigquery_table"),
                {"to": ["loans"]},
            ),
            (
                LOANS,
                _elsewhere(
                    "kubernetes", {**TABLE, "project": "library-2"}, COLUMNS, "bigquery_table"
                ),
                {},
            ),
            (
                LOANS,
                _elsewhere("snowflake", {"bucket": "own", "database": "library"}, COLUMNS),
                {},
            ),
            (_bucket_expose(), _elsewhere("other", BUCKET, COLUMNS), {"to": ["lines"]}),
            (_bucket_expose(principals={DESK: []}), _elsewhere("other", BUCKET, COLUMNS), {}),
            (_bucket_expose(), _elsewhere("other", BUCKET, COLUMNS), {"permissions": ["execute"]}),
        ],
        ids=[
            "no-limits",
            "own-bucket",
            "s3",
            "pool-beside",
            "pool-own-table",
            "on-one-table",
            "other-project",
            "snowflake-database",
            "not-on-ours",
            "to-nobody",
            "no-storage-role",
        ],
    )
    def test_where_no_member_reads_it_nothing_is_refused(self, ours, other, options):
        assert _refusals(_granted(ours, other, **options)) == ("", [])

    def test_a_table_member_on_a_table_named_twice_is_refused(self):
        twice = _elsewhere("databricks", {**self.TABLE, "table": "loans"}, None, "bigquery_table")
        contract = _granted(LOANS, twice, to=["loans"])
        assert _refusals(contract)[0] == "gcp-grant-scope-shared-table"

    @pytest.mark.parametrize(
        "there",
        [{"table": "loans-x"}, {"table": "loans_x", "project": "library-2"}],
        ids=["name-that-folds-alike", "other-project"],
    )
    @pytest.mark.parametrize("limits", [None, COLUMNS])
    def test_a_member_on_a_table_reaches_no_other_table(self, there, limits):
        """``loans_x`` and ``loans-x`` have an address each, so a member on one is on it alone."""
        ours = copy.deepcopy(LOANS)
        ours["binding"]["location"]["table"] = "loans_x"
        other = _elsewhere("kubernetes", {**self.TABLE, **there}, limits, "bigquery_table")
        assert _refusals(_granted(ours, other, to=["loans"])) == ("", [])
        assert _refusals(_granted(ours, other, to=["loans"], **POOL)) == ("", [])
