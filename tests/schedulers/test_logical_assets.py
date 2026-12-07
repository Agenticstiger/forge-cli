# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A product's DAGs can trigger on another product's expose, whatever its binding.

``trigger.datasets`` takes ``{productId, exposeId}``, and the storage asset of an expose
(``_assets.expose_asset_uri``) needs a binding written in the contract: a binding filled in per
environment (``{{ env.X }}``) has none, so the consumer's DAG could not name what the producer's
DAG never declared, and products chained by clock offsets. Every expose now also has a logical
asset, ``x-fluid://<productId>/<exposeId>``, which needs no binding:

* each task declares the logical asset of every expose its build writes, next to the storage one;
* a ``{productId, exposeId}`` dataset of any product resolves to it, this contract's included;
* DAGs generated with ``--env`` carry the env as the last segment, the way ``dag_id_for`` puts it in
  the DAG id, so the DAGs of several envs of one product can share an Airflow and never start each
  other: a producer and its consumers are generated with the same ``--env``;
* every part must match the schema's identifier grammar, which keeps every URI delimiter out of the
  asset and every contract value out of the generated Python as anything but a string literal.

The storage outlets stay what the table pool and the check for DAGs that start each other read.
"""

from __future__ import annotations

import ast
import copy
import re
from collections import Counter
from typing import Any, Dict, List
from urllib.parse import urlsplit

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from fluid_build.providers.common.codegen_utils import py_str_literal
from fluid_build.schedulers.airflow import fluid_apply
from fluid_build.schedulers.airflow._assets import (
    MAX_URI,
    NotAddressable,
    logical_asset_uri,
    normalize_dataset_uri,
)
from tests.schedulers import logical_asset_fixtures as fx

pytestmark = pytest.mark.unit


def _render(contract: Dict[str, Any], env: Any = None) -> Dict[str, str]:
    return fluid_apply.render_fluid_apply_dags(
        contract, env=env, contract_path="contract.fluid.yaml"
    )


def _refusal(contract: Dict[str, Any]) -> str:
    with pytest.raises(fluid_apply.ScheduleRenderError) as caught:
        _render(contract)
    return str(caught.value)


def _constant(source: str, name: str) -> Any:
    """The value a DAG file gives the module-level ``name``, read without running the file."""
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign) and [t.id for t in node.targets] == [name]:  # type: ignore[attr-defined]
            return ast.literal_eval(node.value)
    raise AssertionError(f"{name} is not set")


def _outlet_uris(source: str) -> List[str]:
    """The URIs of the ``Asset(...)`` calls under ``outlets=`` in a DAG file."""
    found: List[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.keyword) and node.arg == "outlets":
            found += [ast.literal_eval(call.args[0]) for call in node.value.elts]  # type: ignore[attr-defined]
    return found


# ── the issue's two products ────────────────────────────────────────────────


def test_a_product_chains_on_another_products_expose_whatever_its_binding():
    producer = _render(fx.producer())
    assert _outlet_uris(producer["ingest_sites_dag.py"]) == [
        fx.SITES
    ], "no storage asset, a logical one"
    consumer = _render(fx.consumer([{"productId": "garden.sites_v1", "exposeId": "sites"}]))
    source = consumer["build_inventory_dag.py"]
    assert _constant(source, "DATASETS") == [fx.SITES]
    assert "schedule=[Asset(uri) for uri in DATASETS]" in source
    assert _outlet_uris(source) == ["x-fluid://garden.inventory_v1/inventory"]


def test_each_environment_has_its_own_logical_asset():
    """``dag_id_for`` puts the env in the DAG id, so DAGs of several envs of one product are in one
    Airflow; the asset ends with the same env, and has no segment where the DAG id has none."""
    uris = {
        env: _outlet_uris(_render(fx.producer(), env=env)["ingest_sites_dag.py"])
        for env in (None, "prod", "dev")
    }
    assert uris == {
        None: [fx.SITES],
        "prod": [f"{fx.SITES}/prod"],
        "dev": [f"{fx.SITES}/dev"],
    }


_SITES_DATASET = [{"productId": "garden.sites_v1", "exposeId": "sites"}]
_ENVS = (None, "dev", "prod")


def _produced(env: Any) -> List[str]:
    return _outlet_uris(_render(fx.producer(), env=env)["ingest_sites_dag.py"])


def _waited_for(env: Any) -> List[str]:
    source = _render(fx.consumer(_SITES_DATASET), env=env)["build_inventory_dag.py"]
    return _constant(source, "DATASETS")


@pytest.mark.parametrize("producer_env", _ENVS)
@pytest.mark.parametrize("consumer_env", _ENVS)
def test_a_consumer_is_started_by_the_producer_of_its_own_environment_only(
    producer_env, consumer_env
):
    """Airflow starts a DAG when a task that declares one of its assets succeeds. A dev producer
    must not start the prod consumer; the same env must."""
    produced, waited = set(_produced(producer_env)), set(_waited_for(consumer_env))
    assert waited, "the consumer waits for something"
    if producer_env == consumer_env:
        assert waited <= produced
    else:
        assert waited.isdisjoint(produced)


def test_a_trigger_on_this_products_own_expose_carries_the_environment_too():
    """A build of the product whose trigger names the product's own id waits for the asset its
    sibling task declares, in every env."""
    contract = fx.producer()
    contract["builds"].append(
        {
            "id": "report",
            "engine": "sql",
            "outputs": [],
            "execution": {
                "trigger": {"type": "dataset", "datasets": _SITES_DATASET},
            },
        }
    )
    for env in _ENVS:
        files = _render(contract, env=env)
        assert _constant(files["report_dag.py"], "DATASETS") == _outlet_uris(
            files["ingest_sites_dag.py"]
        )


def test_a_storage_asset_is_declared_next_to_the_logical_one_where_the_binding_names_it():
    contract = fx.producer()
    contract["exposes"][0]["binding"] = {
        "platform": "aws",
        "format": "parquet",
        "location": {"bucket": "garden-store", "path": "sites/sites"},
    }
    uris = _outlet_uris(_render(contract)["ingest_sites_dag.py"])
    assert uris == [fx.SITES, "s3://garden-store/sites/sites"]


def test_a_dataset_of_this_product_resolves_to_the_logical_asset_too():
    """It used to resolve to the storage URI, which a templated binding does not have."""
    contract = fx.producer()
    contract["builds"].append(
        {
            "id": "report",
            "engine": "sql",
            "outputs": [],
            "execution": {
                "trigger": {
                    "type": "dataset",
                    "datasets": [{"productId": "garden.sites_v1", "exposeId": "sites"}],
                }
            },
        }
    )
    reports = _render(contract)["report_dag.py"]
    assert _constant(reports, "DATASETS") == [fx.SITES]


def test_every_dag_file_is_python():
    for contract in (
        fx.producer(),
        fx.consumer([{"productId": "garden.sites_v1", "exposeId": "sites"}]),
    ):
        for source in _render(contract).values():
            ast.parse(source)


# ── what the checks still see ───────────────────────────────────────────────


def test_a_dag_that_triggers_on_its_own_expose_is_refused_naming_the_logical_asset():
    contract = fx.producer()
    contract["builds"][0]["execution"]["trigger"] = {
        "type": "schedule_and_dataset",
        "schedule": "@daily",
        "datasets": [{"productId": "garden.sites_v1", "exposeId": "sites"}],
    }
    message = _refusal(contract)
    assert (
        f"the DAG of build 'ingest_sites' writes {fx.SITES}, which is also one of its own"
        in message
    )


def test_dags_that_trigger_each_other_through_their_exposes_are_refused():
    def build(name: str, writes: str, waits: str) -> Dict[str, Any]:
        return {
            "id": name,
            "engine": "sql",
            "outputs": [writes],
            "execution": {
                "trigger": {
                    "type": "dataset",
                    "datasets": [{"productId": "garden.loop_v1", "exposeId": waits}],
                }
            },
        }

    contract = {
        "id": "garden.loop_v1",
        "builds": [build("first", "a", "b"), build("second", "b", "a")],
        "exposes": [
            {"exposeId": "a", "binding": copy.deepcopy(fx.TEMPLATED)},
            {"exposeId": "b", "binding": copy.deepcopy(fx.TEMPLATED)},
        ],
    }
    assert "start each other in a loop through the assets they write" in _refusal(contract)


def test_an_expose_no_task_updates_still_refuses_the_trigger_that_waits_for_it():
    contract = fx.producer()
    contract["builds"][0]["execution"]["trigger"] = {"type": "manual"}
    contract["builds"].append(
        {
            "id": "report",
            "engine": "sql",
            "outputs": [],
            "execution": {
                "trigger": {
                    "type": "dataset",
                    "datasets": [{"productId": "garden.sites_v1", "exposeId": "sites"}],
                }
            },
        }
    )
    assert "so no task ever updates its asset" in _refusal(contract)


def test_the_table_pool_counts_storage_assets_only():
    """``poolPerOutputTable`` gives a task one pool, named from its storage asset, and refuses a
    build that writes several tables. The logical assets are not tables: a build that writes two
    exposes, one bound per environment, has one table, so one pool, and is not refused."""
    contract = fx.producer()
    contract["orchestration"] = {"airflow": {"poolPerOutputTable": True}}
    contract["builds"][0]["outputs"] = ["sites", "beds"]
    contract["exposes"].append(
        {
            "exposeId": "beds",
            "binding": {
                "platform": "aws",
                "format": "parquet",
                "location": {"bucket": "garden-store", "path": "beds/beds"},
            },
        }
    )
    source = _render(contract)["ingest_sites_dag.py"]
    assert _outlet_uris(source) == [
        fx.SITES,
        "x-fluid://garden.sites_v1/beds",
        "s3://garden-store/beds/beds",
    ]
    pools = _constant(source, "FLUID_TABLE_POOLS")
    assert len(pools) == 1 and "pool=" in source


# ── ids outside the grammar ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    "product, expose",
    [
        ("garden sites", "sites"),
        ("garden.sites_v1", "si/tes"),
        ("garden.sites_v1", ".sites"),
        ("garden.sites_v1", "sites-"),
        ("garden.sites_v1", "sites\n"),
        ("garden.sites_v1", "s@tes"),
        ("garden.sites_v1", "sites?x=1"),
        ("garden:sites", "sites"),
        ("garden.sites_v1", "sités"),
    ],
)
def test_a_dataset_whose_ids_are_outside_the_identifier_grammar_is_refused(product, expose):
    message = _refusal(fx.consumer([{"productId": product, "exposeId": expose}]))
    assert "trigger.datasets[0]" in message
    assert "is not a valid identifier" in message
    assert "start and end with a letter, digit or underscore" in message


def test_an_expose_written_by_a_task_with_an_id_outside_the_grammar_is_refused():
    contract = fx.producer()
    contract["exposes"][0]["exposeId"] = "bad id"
    contract["builds"][0]["outputs"] = ["bad id"]
    message = _refusal(contract)
    assert "build 'ingest_sites', expose 'bad id'" in message
    assert "is not a valid identifier" in message


def test_the_ids_of_a_dataset_must_be_strings():
    message = _refusal(fx.consumer([{"productId": "garden.sites_v1", "exposeId": 7}]))
    assert "needs both productId and exposeId" in message


# ── the builder ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "product, expose",
    [
        ("garden.sites_v1", "sites"),
        ("a", "b"),
        ("Garden-Sites_V1", "Beds.2026"),
        ("1garden", "9"),
        ("_x", "_y_"),
    ],
)
def test_the_logical_asset_names_the_product_and_the_expose(product, expose):
    assert logical_asset_uri(product, expose) == f"x-fluid://{product}/{expose}"


@pytest.mark.parametrize("env", ["prod", "dev-2", "aws_eu.1", "9", "Prod"])
def test_the_environment_is_the_last_segment(env):
    assert (
        logical_asset_uri("garden.sites_v1", "sites", env)
        == f"x-fluid://garden.sites_v1/sites/{env}"
    )


@pytest.mark.parametrize("env", [None, ""])
def test_no_environment_adds_no_segment(env):
    """The same test ``dag_id_for`` makes: no env, no ``__<env>__`` in the DAG id and no segment."""
    assert logical_asset_uri("garden.sites_v1", "sites", env) == fx.SITES


def test_a_logical_asset_past_airflows_length_cap_is_refused():
    assert len(logical_asset_uri("p" * 700, "e" * 700)) <= MAX_URI
    with pytest.raises(NotAddressable, match="longer than Airflow's 1500 characters"):
        logical_asset_uri("p" * 800, "e" * 800)


def test_the_environment_counts_towards_the_length_cap():
    assert len(logical_asset_uri("p" * 700, "e" * 700, "v" * 80)) <= MAX_URI
    with pytest.raises(NotAddressable, match="shorten the product, expose or env id"):
        logical_asset_uri("p" * 700, "e" * 700, "v" * 90)


def test_a_string_dataset_in_the_x_fluid_scheme_is_read_as_written():
    assert normalize_dataset_uri(fx.SITES) == fx.SITES


#: The schema's ``$defs.identifier``, written out here so the test does not read the grammar from
#: the code it checks.
_IDENTIFIER = re.compile(r"[A-Za-z0-9_](?:[A-Za-z0-9_.\-]*[A-Za-z0-9_])?")


@settings(max_examples=300, deadline=None)
@given(
    product=st.text(max_size=40),
    expose=st.text(max_size=40),
    env=st.one_of(st.none(), st.text(max_size=20)),
)
@example(product="garden.sites_v1", expose="sites", env="a/b")
@example(product="garden.sites_v1", expose="sites", env="-x")
@example(product="garden.sites_v1", expose="sites", env="x-")
@example(product="garden.sites_v1", expose="sites", env="a b")
@example(product="garden.sites_v1", expose="sites", env="a\n")
@example(product="garden.sites_v1", expose="sites", env="a?b")
@example(product="garden.sites_v1", expose="sites", env="a#b")
@example(product="garden.sites_v1", expose="sites", env="a@b")
@example(product="garden.sites_v1", expose="sites", env="\u00e9")
def test_whatever_the_ids_the_asset_is_one_uri_or_a_refusal(product, expose, env):
    """Hostile ids and env: either a refusal that names the field, or a URI whose every part is an
    identifier of the schema's grammar and that reads back as exactly this scheme, host and path
    (the env its last segment), with nothing a parser could take for a query, a fragment, a port,
    user information or another path, and that the generated Python carries as one string."""
    try:
        uri = logical_asset_uri(product, expose, env)
    except NotAddressable as exc:
        assert "is not a valid identifier" in str(exc)
        return
    assert all(_IDENTIFIER.fullmatch(part) for part in (product, expose, env or "a"))
    parts = urlsplit(uri)
    path = "/" + expose + (f"/{env}" if env else "")
    assert (parts.scheme, parts.netloc, parts.path) == ("x-fluid", product, path)
    assert not (parts.query or parts.fragment or parts.username or parts.port)
    assert ast.literal_eval(py_str_literal(uri)) == uri


#: The characters that matter at the edge of the grammar: valid ones, and every one a URI, a
#: Python string, a shell or a template would take for syntax.
_EDGE = st.text(alphabet=list("abcXYZ019_.-/@:?# \n\"'\\{}$%"), min_size=1, max_size=12)


def _shape(source: str) -> Counter:
    """The kinds of node in a DAG file, with every value left out."""
    return Counter(type(node).__name__ for node in ast.walk(ast.parse(source)))


@settings(max_examples=200, deadline=None)
@given(product=_EDGE, expose=_EDGE)
def test_a_hostile_dataset_never_reaches_the_generated_python_except_as_a_string(product, expose):
    """An id the grammar accepts changes one string of the file and nothing else: the file has
    the shape of the one for plain ids, so no contract value became code."""
    try:
        source = _render(fx.consumer([{"productId": product, "exposeId": expose}]))[
            "build_inventory_dag.py"
        ]
    except fluid_apply.ScheduleRenderError:
        return
    assert _constant(source, "DATASETS") == [f"x-fluid://{product}/{expose}"]
    plain = _render(fx.consumer([{"productId": "a", "exposeId": "b"}]))["build_inventory_dag.py"]
    assert _shape(source) == _shape(plain)
