# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Two objects of one contract that would share an OpenTofu address are refused.

``LENDING.RAW_LOANS`` and ``LENDING_RAW.LOANS`` were one ``snowflake_table``: the module held the
last one, so a second expose replaced the live table of the first, or renamed it.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from typing import Any, Dict, List

import pytest
import yaml

from fluid_build.cli import main
from fluid_build.iac import build_module, get_iac_plugin
from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.iac.governance_validation import validate_governance

pytestmark = [pytest.mark.unit]


@pytest.fixture(autouse=True)
def _nothing_asks_aws(no_ambient_aws_identity: None, monkeypatch: pytest.MonkeyPatch):
    """No test here reaches AWS, whoever is signed in: no identity of this machine, and a call that
    is tried all the same fails, and fails the test when the command swallows the error."""
    asked: List[str] = []

    def refuse(*args: Any, **_kwargs: Any) -> Any:
        asked.append(str(getattr(args[-1], "url", args[-1]) if args else "a client"))
        raise AssertionError("AWS was asked")

    monkeypatch.setattr("fluid_build.cli._default_bucket._aws", refuse)
    if importlib.util.find_spec("botocore") is not None:
        monkeypatch.setattr("botocore.httpsession.URLLib3Session.send", refuse)
    yield
    assert asked == []


def _expose(name: str, platform: str, form: str, **location: Any) -> Dict[str, Any]:
    return {
        "exposeId": name,
        "kind": "table",
        "binding": {"platform": platform, "format": form, "location": location},
        "contract": {"schema": [{"name": "ID", "type": "integer"}]},
    }


def _sf(name: str, database: str, schema: str, table: str, form: str = "snowflake_table"):
    return _expose(name, "snowflake", form, database=database, schema=schema, table=table)


def _aws(name: str, **location: Any):
    return _expose(name, "aws", "parquet", **location)


def _contract(*exposes: Dict[str, Any], **more: Any) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.loans",
        "name": "Loans",
        "metadata": {"layer": "Bronze", "owner": {"team": "desk"}},
        "exposes": list(exposes),
        **more,
    }


def _module(contract: Dict[str, Any]) -> Dict[str, Any]:
    cloud = contract["exposes"][0]["binding"]["platform"]
    return json.loads(build_module(get_iac_plugin(cloud), contract))["resource"]


SHARED = {"mode": "shared", "pool": "library"}
EXTERNAL = {"glue_database": "lending", "iam_role_arn": "arn:aws:iam::123456789012:role/desk"}

#: Two exposes, the type they meet at, and the names the refusal gives.
MEET = {
    "two schemas of Snowflake": (
        _sf("a", "SHELF", "LENDING", "RAW_LOANS"),
        _sf("b", "SHELF", "LENDING_RAW", "LOANS"),
        "snowflake_table",
        "tables SHELF.LENDING.RAW_LOANS and SHELF.LENDING_RAW.LOANS",
    ),
    "one schema, two signs": (
        _sf("a", "SHELF", "LENDING", "RAW_LOANS"),
        _sf("b", "SHELF", "LENDING", "RAW-LOANS"),
        "snowflake_table",
        "tables SHELF.LENDING.RAW_LOANS and SHELF.LENDING.RAW-LOANS",
    ),
    "a schema and a database": (
        _sf("a", "SHELF", "LENDING_RAW", "LOANS"),
        _sf("b", "SHELF_LENDING", "RAW", "FINES"),
        "snowflake_schema",
        "schemas SHELF.LENDING_RAW and SHELF_LENDING.RAW",
    ),
    "two Glue databases": (
        _aws("a", database="lending", table="raw_loans"),
        _aws("b", database="lending_raw", table="loans"),
        "aws_glue_catalog_table",
        "Glue tables lending.raw_loans and lending_raw.loans",
    ),
    "two buckets": (
        _aws("a", bucket="library-loans", path="a/"),
        _aws("b", bucket="library.loans", path="b/"),
        "aws_s3_bucket",
        "buckets library-loans and library.loans",
    ),
    "two streams": (
        _expose("a", "aws", "json", stream="loans-raw"),
        _expose("b", "aws", "json", stream="loans.raw"),
        "aws_kinesis_stream",
        "streams loans-raw and loans.raw",
    ),
    "two buckets of Google Cloud": (
        _expose("a", "gcp", "gcs_bucket", bucket="library-loans"),
        _expose("b", "gcp", "gcs_bucket", bucket="library.loans"),
        "google_storage_bucket",
        "buckets library-loans and library.loans",
    ),
    "two topics": (
        _expose("a", "gcp", "pubsub_topic", topic="loans-raw"),
        _expose("b", "gcp", "pubsub_topic", topic="loans.raw"),
        "google_pubsub_topic",
        "topics loans-raw and loans.raw",
    ),
    "a bucket and the one of an expose that names none": (
        _expose("a", "gcp", "gcs_bucket", bucket="library_loans.bucket"),
        _expose("b", "gcp", "gcs_bucket", region="EU"),
        "google_storage_bucket",
        "buckets library_loans.bucket and library_loans-bucket",
    ),
    "two external schemas of Redshift": (
        _expose(
            "a",
            "aws",
            "redshift_external_schema",
            workgroup="desk",
            **EXTERNAL,
            external_schema="a_b",
        ),
        _expose(
            "b",
            "aws",
            "redshift_external_schema",
            workgroup="desk-a",
            **EXTERNAL,
            external_schema="b",
        ),
        "null_resource",
        "Redshift external schemas desk.a_b and desk-a.b",
    ),
    "two subscriptions": (
        _expose("a", "gcp", "pubsub_topic", topic="loans", subscription="desk-a"),
        _expose("b", "gcp", "pubsub_topic", topic="fines", subscription="desk.a"),
        "google_pubsub_subscription",
        "subscriptions desk-a and desk.a",
    ),
}


@pytest.mark.parametrize("swapped", [False, True], ids=["as written", "swapped"])
@pytest.mark.parametrize("case", MEET)
class TestTwoObjectsAtOneAddress:
    def test_the_module_is_refused_and_validate_says_the_same(self, case, swapped):
        first, second, rtype, names = MEET[case]
        exposes = [second, first] if swapped else [first, second]
        contract = _contract(*exposes)
        with pytest.raises(UnsupportedBindingError) as caught:
            _module(contract)
        said = str(caught.value)
        if not swapped:
            assert names in said
        assert f"both resolve to the OpenTofu address {rtype}.library_loans_" in said
        assert caught.value.kind.endswith("-name-collision")
        errors, _ = validate_governance(contract)
        assert [e for e in errors if said in e]


class TestTheWayOutNeverCostsATable:
    def test_it_names_the_new_one_and_says_to_look_first(self):
        first, second, _, _ = MEET["two schemas of Snowflake"]
        with pytest.raises(UnsupportedBindingError) as caught:
            _module(_contract(first, second))
        way_out = " ".join(caught.value.remediation)
        assert "Rename the one that is new" in way_out
        assert "look which of the two exists and rename the one that does not" in way_out
        assert "When both exist, keep the name the OpenTofu state holds" in way_out

    @pytest.mark.parametrize("cloud", ["snowflake", "aws"])
    def test_a_container_keeps_the_tables_of_both(self, cloud):
        """The tables of both exposes are in the one that was created: another name for the
        second container would replace the tables of its expose."""
        if cloud == "snowflake":
            what = "schema"
            pair = _sf("a", "SHELF", "RAW-IN", "LOANS"), _sf("b", "SHELF", "RAW_IN", "FINES")
        else:
            what = "Glue database"
            pair = _aws("a", database="raw-in", table="loans"), _aws(
                "b", database="raw_in", table="fines"
            )
        with pytest.raises(UnsupportedBindingError) as caught:
            _module(_contract(*pair))
        way_out = " ".join(caught.value.remediation)
        assert "holds the tables of both" in way_out
        assert f"Look which {what} exists, or which name the OpenTofu state holds" in way_out
        assert "write that name in both exposes" in way_out

    @pytest.mark.parametrize(
        "case", ["two schemas of Snowflake", "one schema, two signs", "two Glue databases"]
    )
    @pytest.mark.parametrize("command", ["validate", "plan", "apply", "generate iac"])
    def test_every_command_stops_before_a_plan(self, command, case, tmp_path, monkeypatch, capsys):
        """The plan of the first replaced the live table, the one of the second renamed it."""
        first, second, _, _ = MEET[case]
        monkeypatch.chdir(tmp_path)
        # The only tofu on the path notes a plan or an apply: none may follow the refusal.
        tofu = tmp_path / "tofu"
        tofu.write_text('#!/bin/sh\necho "$*" >> "$0.calls"\nexit 1\n', encoding="utf-8")
        tofu.chmod(0o755)
        monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
        contract = _contract(first, second)
        (tmp_path / "contract.fluid.yaml").write_text(yaml.safe_dump(contract), encoding="utf-8")
        extra = ["--yes"] if command == "apply" else []
        try:
            code = main(["--no-color", *command.split(), "contract.fluid.yaml", *extra])
        except SystemExit as stop:
            code = stop.code
        out = capsys.readouterr()
        assert code not in (0, None)
        assert "OpenTofu address" in " ".join((out.out + out.err).split())
        calls = tmp_path / "tofu.calls"
        ran = calls.read_text(encoding="utf-8").split() if calls.exists() else []
        assert "plan" not in ran and "apply" not in ran


class TestWhatStillRuns:
    def test_two_exposes_on_the_same_table(self):
        one = _sf("a", "SHELF", "LENDING", "LOANS")
        two = _sf("b", "SHELF", "LENDING", "LOANS")
        assert len(_module(_contract(one, two))["snowflake_table"]) == 1

    def test_two_prefixes_of_one_bucket(self):
        one = _aws("a", bucket="library-loans", path="a/", database="lending", table="loans")
        two = _aws("b", bucket="library-loans", path="b/", database="lending", table="fines")
        module = _module(_contract(one, two))
        assert len(module["aws_s3_bucket"]) == 1
        assert len(module["aws_glue_catalog_table"]) == 2

    def test_a_schema_the_module_only_refers_to(self):
        """A shared schema has no address of its own in the module: only its tables do."""
        one = _sf("a", "SHELF", "LENDING_RAW", "LOANS")
        two = _sf("b", "SHELF_LENDING", "RAW", "FINES")
        assert "snowflake_schema" not in _module(_contract(one, two, packaging=SHARED))

    def test_a_table_and_a_view_are_two_resources(self):
        table = _sf("a", "SHELF", "LENDING", "RAW_LOANS")
        view = _sf("b", "SHELF", "LENDING_RAW", "LOANS", form="snowflake_view")
        view["binding"]["location"]["query"] = "SELECT 1 AS ID"
        module = _module(_contract(table, view, packaging=SHARED))
        assert len(module["snowflake_table"]) == len(module["snowflake_view"]) == 1

    def test_an_iceberg_table_of_another_catalog(self):
        """The build writes it: the module holds no table for it."""
        table = _sf("a", "SHELF", "LENDING", "RAW_LOANS")
        other = _sf("b", "SHELF", "LENDING", "RAW-LOANS", form="iceberg")
        role = "arn:aws:iam::123456789012:role/desk"
        other["binding"]["location"].update(
            catalog="glue", account="123456789012", iam_role_arn=role
        )
        assert len(_module(_contract(table, other))["snowflake_table"]) == 1

    def test_a_view_its_build_makes(self):
        """The module writes nothing for a view without a body."""
        table = _sf("a", "SHELF", "LENDING", "RAW_LOANS")
        view = _sf("b", "SHELF", "LENDING_RAW", "LOANS", form="snowflake_view")
        assert len(_module(_contract(table, view))["snowflake_table"]) == 1


class TestContainersThatDependOnThePackaging:
    def test_two_warehouses_of_the_product(self):
        one, two = _sf("a", "SHELF", "LENDING", "LOANS"), _sf("b", "SHELF", "LENDING", "FINES")
        one["binding"]["location"]["warehouse"] = "DESK-WH"
        two["binding"]["location"]["warehouse"] = "DESK_WH"
        _module(_contract(one, two))  # the module creates neither
        with pytest.raises(UnsupportedBindingError) as caught:
            _module(_contract(one, two, packaging={"mode": "isolated"}))
        assert "warehouses DESK-WH and DESK_WH both resolve" in str(caught.value)


#: Runs the check of ``fluid plan`` in a fresh process and prints the emitters it loaded.
_LOADED = """
import json, sys
from fluid_build.cli.plan import _refuse_shared_addresses
_refuse_shared_addresses(json.loads(sys.argv[1]))
clouds = ("aws", "gcp", "snowflake")
print(json.dumps([c for c in clouds if f"fluid_build.iac.providers.{c}" in sys.modules]))
"""


class TestPlanLoadsNoEmitterItDoesNotNeed:
    """``fluid plan`` asks for every cloud, and an emitter takes longer to load than the check."""

    @pytest.mark.parametrize(
        "exposes, loaded",
        [
            ([_expose(n, "local", "parquet", path=f"out/{n}.parquet") for n in ("a", "b")], []),
            ([_aws("a", bucket="shelf"), _sf("b", "LIBRARY", "DESK", "LOANS")], []),
            ([_aws("a", bucket="shelf"), _aws("b", bucket="desk")], ["aws"]),
        ],
        ids=["local only", "one expose per cloud", "two on AWS"],
    )
    def test_an_emitter_is_loaded_only_for_two_exposes_of_its_cloud(self, exposes, loaded):
        done = subprocess.run(
            [sys.executable, "-c", _LOADED, json.dumps(_contract(*exposes))],
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert done.returncode == 0, done.stderr
        assert json.loads(done.stdout.splitlines()[-1]) == loaded
