# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The names forge-cli gives what it creates in a Databricks workspace (``databricks_names.py``).

One product deployed twice into one workspace, once per schema, must get two of everything: the
alert's name is a workspace object's name (unique in its folder), a job's name is how ``fluid
verify`` finds it, and an upload folder is overwritten by whoever uploads to it next. Every site
that names an object goes through the one module; a fence fails on a name built anywhere else.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict

import pytest
from hypothesis import given
from hypothesis import strategies as st

from fluid_build.iac.naming import digest_ident
from fluid_build.iac.providers import databricks as dbx
from fluid_build.iac.providers import databricks_names as names
from fluid_build.iac.providers.databricks_names import Target
from fluid_build.iac.source import contract_source
from fluid_build.observability.secret_redactor import redact_secret_text

from . import test_iac_databricks_jobs as dbt_jobs
from . import test_iac_databricks_lakeflow as lakeflow

pytestmark = [pytest.mark.unit, pytest.mark.databricks]

REPO = Path(__file__).resolve().parents[2]
#: A folder segment: ``safe_ident`` of the id (letters, digits and ``_``; Unicode ones count, as
#: they do in a workspace path) and the digest of the id.
SEGMENT = re.compile(r"\w+_[0-9a-f]{32}")


# ── The formats ─────────────────────────────────────────────────────────────
def test_an_alert_is_named_after_the_table_it_watches():
    assert names.alert_name(Target("main", "sales", "orders")) == (
        "fluid main.sales.orders data quality"
    )


def test_a_build_is_named_after_its_product_its_id_and_where_it_runs():
    assert names.build_name("sales.orders", "transform", Target("main", "sales")) == (
        "fluid sales.orders transform (main.sales)"
    )
    # A pipeline owns one table, so it is named after that table.
    assert names.build_name("sales.orders", "pipe", Target("main", "sales", "orders")) == (
        "fluid sales.orders pipe (main.sales.orders)"
    )
    # No table found: the build alone. No apply provisions such a build (the emitters refuse it).
    assert names.build_name("sales.orders", "transform", None) == "fluid sales.orders transform"


def test_the_results_alert_is_named_after_the_product_and_its_results_table():
    target = Target("main", "dq", "results")
    assert names.results_alert_name("library.loans", target) == (
        "fluid library.loans: failed checks (main.dq.results)"
    )
    # Two results tables, or two products, never share one name in a folder.
    other = Target("main", "dq", "results_b")
    assert names.results_alert_name("library.loans", target) != names.results_alert_name(
        "library.loans", other
    )


def test_the_name_an_earlier_release_gave_the_results_alert_is_the_product_alone():
    # Kept only so that `fluid test --results-alert` can adopt such an alert in place. It is the
    # released name character for character, so it is not cut even for a long product id.
    assert names.earlier_results_alert_name("library.loans") == "fluid library.loans: failed checks"
    long_id = "library." + "loans" * 60
    assert names.earlier_results_alert_name(long_id) == f"fluid {long_id}: failed checks"


def test_two_spellings_of_one_table_give_one_name():
    # Unity Catalog keeps identifiers in lower case: Main.Sales.Orders is main.sales.orders.
    mixed = Target(" Main", "Sales", "ORDERS ")
    plain = Target("main", "sales", "orders")
    assert names.alert_name(mixed) == names.alert_name(plain)
    assert names.results_alert_name("p", mixed) == names.results_alert_name("p", plain)
    assert names.build_name("p", "b", mixed) == names.build_name("p", "b", plain)
    assert names.upload_root("p", "b", mixed, "files") == names.upload_root(
        "p", "b", plain, "files"
    )


@pytest.mark.parametrize(
    "first, second",
    [
        (Target("main", "team_a", "orders"), Target("main", "team_b", "orders")),
        (Target("dev", "sales", "orders"), Target("prod", "sales", "orders")),
        (Target("main", "sales", "orders"), Target("main", "sales", "orders_b")),
    ],
    ids=["two schemas", "two catalogs", "two tables"],
)
def test_one_product_in_two_places_gets_two_names_and_two_folders(first, second):
    assert names.alert_name(first) != names.alert_name(second)
    assert names.build_name("p", "b", first) != names.build_name("p", "b", second)
    assert names.upload_root("p", "b", first, "files") != names.upload_root(
        "p", "b", second, "files"
    )


def test_the_folder_is_product_target_build_and_leaf_each_with_its_digest():
    root = names.upload_root("sales.orders", "transform", Target("main", "sales"), "pipeline")
    assert root == (
        f"/.fluid/{digest_ident('sales.orders')}/{digest_ident('main.sales')}"
        f"/{digest_ident('transform')}/pipeline"
    )


@given(st.text(min_size=1), st.text(min_size=1), st.text(min_size=1), st.text(min_size=1))
def test_a_hostile_id_or_target_cannot_leave_its_folder_segment(product, build, catalog, schema):
    # Ids are contract text, and a runner reads a target from a contract that was not refused:
    # a separator, a dot-dot or a control character stays inside its segment, and the path is
    # always /.fluid/<product>/<target>/<build>/<leaf>.
    root = names.upload_root(product, build, Target(catalog, schema), "files")
    prefix, *segments = root.split("/")[1:]
    assert prefix == ".fluid" and len(segments) == 4 and segments[3] == "files"
    for segment in segments[:3]:
        assert SEGMENT.fullmatch(segment) and "." not in segment, segment


# ── Bounds ──────────────────────────────────────────────────────────────────
def test_a_long_name_is_cut_with_a_digest_and_two_long_names_stay_apart():
    target = Target("main", "sales", "orders")
    first = names.build_name("p" * 300 + "a", "b", target)
    second = names.build_name("p" * 300 + "b", "b", target)
    assert len(first) == len(second) == names.MAX_NAME
    assert first != second and first.startswith("fluid " + "p" * 100)


def test_a_name_at_the_limit_is_left_as_it_is():
    name = names.build_name("p" * (names.MAX_NAME - len("fluid  b")), "b", None)
    assert len(name) == names.MAX_NAME and "p" * 50 in name and name.endswith(" b")


# ── Reading a target from the contract, as the runners do ───────────────────
def _written_by(contract: Dict[str, Any], build_index: int = 0) -> Dict[str, Any]:
    return contract["builds"][build_index]


def test_a_runner_reads_the_schema_a_dbt_build_runs_in_as_the_emitter_resolves_it():
    contract = dbt_jobs._contract()  # its catalog is written ``Main``
    assert names.build_target(contract, _written_by(contract)) == Target("main", "sales")
    assert names.build_target(contract, _written_by(contract), table=True) == Target(
        "main", "sales", "orders"
    )


def test_a_build_that_writes_no_databricks_expose_has_no_target():
    contract = dbt_jobs._contract()
    contract["exposes"][0]["binding"] = {"platform": "aws", "format": "parquet", "location": {}}
    assert names.build_target(contract, _written_by(contract)) is None
    contract = dbt_jobs._contract()
    del contract["exposes"][0]["binding"]["location"]["table"]
    assert names.build_target(contract, _written_by(contract), table=True) is None
    assert names.build_target(contract, _written_by(contract)) == Target("main", "sales")


def test_a_runner_names_the_job_the_emitter_gave_it(tmp_path):
    contract = dbt_jobs._contract()
    contract["exposes"][0]["binding"]["location"]["schema"] = "Team_A"
    compiled = dbt_jobs._compile(contract, tmp_path)
    (job,) = compiled.jobs
    build = _written_by(contract)
    assert job.name == names.build_name(
        "sales.orders", "transform", names.build_target(contract, build)
    )
    assert job.name == "fluid sales.orders transform (main.team_a)"


def test_a_runner_names_the_pipeline_the_emitter_gave_it(tmp_path):
    contract = lakeflow._contract()
    compiled = lakeflow._compile(contract, tmp_path)
    (pipeline,) = compiled.pipelines
    build = _written_by(contract)
    assert pipeline.name == names.build_name(
        contract["id"], build["id"], names.build_target(contract, build, table=True)
    )
    assert pipeline.name.endswith(f"({pipeline.table})")


def test_the_pipeline_s_source_folder_carries_its_table_too(tmp_path):
    # Two deployments of one lakeflow product must not upload their sources into one folder.
    paths = set()
    for schema in ("team_a", "team_b"):
        contract = lakeflow._contract()
        contract["exposes"][0]["binding"]["location"]["schema"] = schema
        (tmp_path / schema).mkdir()
        compiled = lakeflow._compile(contract, tmp_path / schema)
        files = compiled.resources["databricks_workspace_file"].values()
        (path,) = [body["path"] for body in files]
        paths.add(str(path))
    assert len(paths) == 2


def test_the_emitter_refuses_a_build_it_can_name_no_schema_for(tmp_path):
    contract = dbt_jobs._contract()
    contract["builds"][0]["outputs"] = []
    with contract_source(tmp_path / "contract.fluid.yaml"):
        compiled = dbx._compile(contract, {dbx.WAREHOUSE_ENV: dbt_jobs.WAREHOUSE}, validating=False)
    assert "databricks-job-no-target" in [r.kind for r in compiled.refusals]
    assert "databricks_job" not in compiled.resources


# ── What the redactor does with them ────────────────────────────────────────
@pytest.mark.parametrize(
    "name",
    [
        names.alert_name(Target("main", "sales", "orders")),
        names.build_name("sales.orders", "transform", Target("main", "sales")),
        names.upload_root("sales.orders", "transform", Target("main", "sales"), "files"),
    ],
)
def test_the_logging_redactor_leaves_a_dotted_name_alone(name):
    # catalog.schema.table has the shape of a compact JWT (three dot-separated segments), which
    # the redactor masks only when the first one starts ``eyJ``: Unity Catalog names are
    # lower-case, so a name never does, and a message that quotes one stays readable.
    assert redact_secret_text(f"no alert named {name!r}") == f"no alert named {name!r}"


# ── The fence: one module names, everyone else calls it ─────────────────────
NAMING_SITES = [
    "fluid_build/iac/providers/databricks_alerts.py",
    "fluid_build/iac/providers/databricks_jobs.py",
    "fluid_build/iac/providers/databricks_lakeflow.py",
    "fluid_build/build_runners/base.py",
    "fluid_build/build_runners/_databricks_job_run.py",
    "fluid_build/build_runners/_databricks_pipeline_run.py",
    "fluid_build/cli/_test_alert_databricks.py",
]
#: A name built by hand starts ``fluid {`` inside a string, and a folder is a ``/.fluid/``
#: literal; a message that merely begins ``fluid apply`` is neither.
HAND_BUILT = re.compile(r"""["']fluid \{|["']/\.fluid/""")


@pytest.mark.parametrize("site", NAMING_SITES)
def test_a_site_builds_no_name_of_its_own(site):
    source = (REPO / site).read_text(encoding="utf-8")
    assert "databricks_names" in source, f"{site} does not use the naming module"
    assert not HAND_BUILT.findall(source), f"{site} builds a workspace name by hand"


def test_verify_reads_the_names_the_emitters_compiled_and_builds_none():
    source = (REPO / "fluid_build/cli/_verify_databricks.py").read_text(encoding="utf-8")
    assert not HAND_BUILT.findall(source)
    assert "alert.display_name" in source and "job.name" in source
