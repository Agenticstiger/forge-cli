# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A live BigQuery table after the OpenTofu state was lost, with the real ``tofu``.

The table is found and imported, and the ``terraform_data`` that record its partitioning and
its decimals are new, which replaces the table. Against ``_fake_bigquery.FakeBigQuery`` these
make the plan again as ``fluid apply`` does (``cli/_apply_table_layout``) and read what becomes
of the table. What the module decides from one plan: ``test_iac_gcp_layout_trigger.py``.

Skipped unless ``tofu`` is on PATH; ``tofu init`` needs the registry or a mirror.
"""

from __future__ import annotations

import copy
import json
import logging
import random
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import pytest

from fluid_build._contract_loader import CLIError
from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.cli import _apply_table_layout as table_layout
from fluid_build.forge.core.plan_digest import TOFU_PLAN_FIELD
from fluid_build.iac import get_iac_plugin, runner

from .test_iac_aws_apply_engine_moto import _apply_args
from .test_iac_aws_table_adoption_moto import _saved_plan
from .test_iac_gcp_decimal_parameters_plan import TABLE, _contract
from .test_iac_gcp_dropped_columns import (  # noqa: F401 - only_the_stand_in is a fixture
    CLOSED_ROUTES,
    fluid_apply,
    only_the_stand_in,
)
from .test_iac_gcp_governance_plan import (  # noqa: F401 - fake and tofu_env are fixtures
    PROJECT,
    _actions,
    _apply,
    _live,
    _plan,
    _write,
    fake,
    tofu_env,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.gcp,
    pytest.mark.provider,
    pytest.mark.skipif(runner.tofu_path() is None, reason="needs `tofu` on PATH"),
]


@pytest.fixture
def closed_env(tofu_env):  # noqa: F811
    return {**tofu_env, **CLOSED_ROUTES}


KEY = f"projects/{PROJECT}/locations/europe-west1/keyRings/r/cryptoKeys/k"
Change = Callable[[Dict[str, Any]], Any]


def _declared(*kinds: str) -> Dict[str, Any]:
    """The orders table, ``partitioned`` by a day, by ``ingestion``, with ``decimals``."""
    contract = _contract(
        [
            {"name": "id", "type": "string", "required": True},
            {"name": "day", "type": "date"},
            {"name": "due", "type": "date"},
            {"name": "amount", "type": "decimal(18,4)" if "decimals" in kinds else "string"},
        ]
    )
    expose = contract["exposes"][0]
    if "partitioned" in kinds:
        expose["binding"]["location"]["partitionBy"] = ["day"]
    if "ingestion" in kinds:
        expose["lifecycle"] = {"retention": "P30D", "expire": True}
    return contract


def _stored(fake: Any) -> Dict[str, Any]:  # noqa: F811
    return fake.tables[(PROJECT, "sales", "orders")]


def _after_lost_state(
    tmp_path: Any,
    fake: Any,  # noqa: F811
    env: Any,
    live: Dict[str, Any],
    declared: Optional[Dict[str, Any]] = None,
    stored: Optional[Change] = None,
) -> Dict[str, Any]:
    """The first plan after ``live`` was applied and its state lost, for ``declared``."""
    declared = declared or live
    _live(live, tmp_path, fake, env)
    if stored:
        stored(fake.tables.get((PROJECT, "sales", "orders")))
    workdir = str(tmp_path)
    gone = runner.tofu_state_rm(workdir, runner.tofu_state_list(workdir, env=env), env=env)
    assert gone.ok, gone.stderr
    for block in get_iac_plugin("gcp").discover_imports(live):
        done = runner.tofu_import(workdir, block.to, block.id, env=env)
        assert done.ok, done.stderr or done.stdout
    _write(declared, tmp_path, fake.endpoint)
    return _plan(tmp_path, env)


def _shown(tmp_path: Any, env: Any) -> Dict[str, Any]:
    shown = runner.tofu_show_plan(str(tmp_path), plan_file="tfplan", env=env)
    assert isinstance(shown, dict)
    return shown


@pytest.mark.parametrize(
    "kinds",
    [("partitioned",), ("ingestion",), ("decimals",), ("partitioned", "decimals")],
    ids=lambda kinds: " and ".join(kinds),
)
def test_a_table_that_is_as_declared_is_kept_with_its_rows(
    kinds, tmp_path, fake, closed_env
):  # noqa: F811
    contract, plugin = _declared(*kinds), get_iac_plugin("gcp")
    first = _after_lost_state(tmp_path, fake, closed_env, contract)
    assert _actions(first, TABLE) == ["delete", "create"], "what the state's loss does"
    _stored(fake)["creationTime"] = "1"  # a table made again has another

    known = table_layout.known(plugin, contract, _shown(tmp_path, closed_env))
    assert set(known) == {TABLE}
    assert table_layout.follow(tmp_path / "main.tf.json", known)
    again = _plan(tmp_path, closed_env)
    assert again["summary"]["remove"] == 0
    assert _actions(again, TABLE) in (["update"], ["no-op"])
    table_layout.check(plugin, _shown(tmp_path, closed_env), known)
    _apply(tmp_path, closed_env)
    assert _stored(fake)["creationTime"] == "1", "the same table"

    # The next run names the triggers again, and finds them in the state.
    _write(contract, tmp_path, fake.endpoint)
    assert _plan(tmp_path, closed_env)["summary"] == {"add": 0, "change": 0, "remove": 0}


def _retention(expose: Dict[str, Any]) -> None:
    expose["lifecycle"] = {"retention": "P400D", "expire": True}


def test_a_longer_expiry_is_an_update(tmp_path, fake, closed_env):  # noqa: F811
    live = _declared("ingestion")
    declared = copy.deepcopy(live)
    _retention(declared["exposes"][0])
    _after_lost_state(tmp_path, fake, closed_env, live, declared)
    known = table_layout.known(get_iac_plugin("gcp"), declared, _shown(tmp_path, closed_env))
    assert table_layout.follow(tmp_path / "main.tf.json", known)
    assert _actions(_plan(tmp_path, closed_env), TABLE) == ["update"]


def _tagged(contract: Dict[str, Any]) -> Dict[str, Any]:
    """``contract`` with a column that a policy tag closes, which the lost state held: the plan
    creates the tag and cannot show the columns that name it."""
    contract = copy.deepcopy(contract)
    expose = contract["exposes"][0]
    ours, theirs = "group:a@company.example", "group:b@company.example"
    restriction = {"principal": theirs, "columns": ["due"], "access": "deny"}
    expose["policy"] = {"authz": {"readers": [ours], "columnRestrictions": [restriction]}}
    expose["binding"]["principals"] = {
        ours: "group:a@fluid-fake.test-corp.com",
        theirs: "group:b@fluid-fake.test-corp.com",
    }
    contract["accessPolicy"] = {"grants": [{"principal": ours, "permissions": ["read"]}]}
    return contract


@pytest.mark.parametrize("wrong", [False, True], ids=["as declared", "a required column"])
def test_a_table_whose_columns_the_plan_does_not_show(
    wrong, tmp_path, fake, closed_env
):  # noqa: F811
    live, plugin = _declared("partitioned", "decimals"), get_iac_plugin("gcp")
    declared = _tagged(live)
    first = _after_lost_state(
        tmp_path, fake, closed_env, live, declared, _optional if wrong else None
    )
    assert first["changes"][TABLE]["change"]["after"].get("schema") is None
    assert not first["changes"][TABLE]["change"].get("replace_paths"), "no word of the column"
    known = table_layout.known(plugin, declared, _shown(tmp_path, closed_env))
    assert bool(known) is not wrong
    if known:
        assert table_layout.follow(tmp_path / "main.tf.json", known)
        assert _actions(_plan(tmp_path, closed_env), TABLE) == ["update"]
        table_layout.check(plugin, _shown(tmp_path, closed_env), known)


def _optional(table: Dict[str, Any]) -> None:
    table["schema"]["fields"][0]["mode"] = "NULLABLE"


def _bare(table: Dict[str, Any]) -> None:
    for key in ("precision", "scale"):
        table["schema"]["fields"][3].pop(key, None)


def _of(product: str) -> Change:
    return lambda table: table["labels"].update(
        fluid_product_id=product, fluid_product_hash="0" * 12
    )


@pytest.mark.parametrize(
    "stored, change, says",
    [
        (_optional, None, "column id is NULLABLE, and the contract declares it REQUIRED"),
        (_bare, None, "column amount is NUMERIC, and the contract declares NUMERIC(18, 4)"),
        (lambda t: t.pop("timePartitioning"), None, "it is not partitioned"),
        (
            None,
            lambda e: e["binding"]["location"].update(partitionBy=["due"]),
            "partitioned by DAY on day, and the contract declares it partitioned by DAY on due",
        ),
        (
            None,
            lambda e: e["binding"].update(encryption={"kms": KEY}),
            "cannot give a table that exists the encryption the contract declares",
        ),
        (
            None,
            lambda e: e["contract"]["schema"][3].update(type="decimal(40,20)"),
            "column amount is NUMERIC(18, 4), and the contract declares BIGNUMERIC(40, 20)",
        ),
        (lambda t: t.pop("labels"), None, "its labels name no product"),
        (_of("another"), None, "its labels name another product"),
    ],
    ids=[
        "a required column that is optional",
        "a decimal without precision",
        "not partitioned",
        "another column",
        "a key",
        "another type",
        "no labels",
        "another product",
    ],
)
def test_a_table_with_another_cause_stays_replaced_and_the_cause_is_named(
    stored, change, says, tmp_path, fake, closed_env  # noqa: F811
):
    """With both triggers new beside it, which alone would be taken out."""
    live = _declared("partitioned", "decimals")
    declared = copy.deepcopy(live)
    if change:
        change(declared["exposes"][0])
    plan = _after_lost_state(tmp_path, fake, closed_env, live, declared, stored)
    assert _actions(plan, TABLE) == ["delete", "create"]
    plugin, shown = get_iac_plugin("gcp"), _shown(tmp_path, closed_env)
    assert table_layout.known(plugin, declared, shown) == {}
    (entry,) = table_layout.replaced(plugin, shown)
    assert says in entry.why and "with its rows" in entry.why
    assert bool(entry.record) is ("no product" in says), "only then a record in the state is enough"
    assert bool(entry.keep) is ("no product" not in says)


# ── many tables, each changed another way ────────────────────────────────

#: ``name: (keeps the table, what is done to the live one, to the declared one)``. Nothing in a
#: table that is kept would change; whatever else is done to it as well, it is not kept then.
Way = Tuple[bool, Optional[Change], Optional[Change]]


def _field(index: int, **over: Any) -> Change:
    return lambda table: table["schema"]["fields"][index].update(over)


def _labels(**over: Any) -> Change:
    return lambda table: table["labels"].update(over)


def _three_labels(table: Dict[str, Any]) -> None:
    keep = ("managed_by", "fluid_product_id", "fluid_product_hash")
    table["labels"] = {key: table["labels"][key] for key in keep}


def _column(**column: Any) -> Change:
    return lambda expose: expose["contract"]["schema"].append(column)


def _live_column(table: Dict[str, Any]) -> None:
    table["schema"]["fields"].append({"name": "note", "type": "STRING", "mode": "NULLABLE"})


WAYS: Dict[str, Way] = {
    "nothing": (True, None, None),
    "other labels": (True, _labels(team="sales", fluid_env="dev"), None),
    "the labels a dbt build leaves": (True, _three_labels, None),
    "a description": (True, _field(1, description="by hand"), None),
    "clustered by hand": (True, lambda t: t.update(clustering={"fields": ["id"]}), None),
    "an expiry less": (True, lambda t: t["timePartitioning"].update(expirationMs="86400000"), None),
    "an expiry more": (False, None, _retention),
    "no labels": (False, lambda t: t.pop("labels", None), None),
    "another product": (False, _of("another"), None),
    "made by hand": (False, _labels(managed_by="hand"), None),
    "flat": (False, lambda t: t.pop("timePartitioning", None), None),
    "by month": (
        False,
        lambda t: t.update(timePartitioning={"type": "MONTH", "field": "day"}),
        None,
    ),
    "ingestion time": (False, lambda t: t.update(timePartitioning={"type": "DAY"}), None),
    "another partition column": (
        False,
        None,
        lambda e: e["binding"]["location"].update(partitionBy=["due"]),
    ),
    "optional": (False, _field(0, mode="NULLABLE"), None),
    "required": (False, _field(2, mode="REQUIRED"), None),
    "repeated": (False, _field(2, mode="REPEATED"), None),
    "another type": (False, _field(2, type="TIMESTAMP"), None),
    "no precision": (False, _bare, None),
    "a wider decimal": (False, _field(3, precision="20"), None),
    "a live column more": (False, _live_column, None),
    "a declared column more": (False, None, _column(name="extra", type="string")),
    "a required column more": (False, None, _column(name="must", type="string", required=True)),
    "renamed": (False, _field(2, name="due_on"), None),
}


def _many(dice: random.Random, count: int) -> Tuple[Dict[str, Any], List[List[str]]]:
    """A contract with one table for each way, and more with two or three ways at once."""
    ways = [[way] for way in WAYS]
    while len(ways) < count:
        ways.append(dice.sample(list(WAYS), dice.choice([2, 2, 3])))
    contract = _declared("partitioned", "decimals")
    (expose,) = contract["exposes"]
    contract["exposes"] = []
    for number, _ways in enumerate(ways):
        one = copy.deepcopy(expose)
        one["exposeId"] = one["binding"]["location"]["table"] = f"table{number}"
        contract["exposes"].append(one)
    return contract, ways


def test_of_many_tables_only_those_are_kept_in_which_nothing_changes(
    tmp_path, fake, closed_env  # noqa: F811
):
    """The provider is the judge: the plan made again must keep each table that is known, and
    once it is applied the table is the same one with the same columns and partitions."""
    live, ways = _many(random.Random(20261225), 60)
    declared = copy.deepcopy(live)
    for way, expose in zip(ways, declared["exposes"], strict=True):
        for change in (WAYS[name][2] for name in way):
            if change:
                change(expose)

    def changed(_table: Any) -> None:
        for number, way in enumerate(ways):
            table = fake.tables[(PROJECT, "sales", f"table{number}")]
            table["creationTime"] = "1"
            for change in (WAYS[name][1] for name in way):
                if change:
                    change(table)

    fake.tables.clear()
    _after_lost_state(tmp_path, fake, closed_env, live, declared, changed)
    plugin, shown = get_iac_plugin("gcp"), _shown(tmp_path, closed_env)
    known = table_layout.known(plugin, declared, shown)
    stays = {f"sales.table{n}" for n, way in enumerate(ways) if all(WAYS[name][0] for name in way)}
    assert {entry.table.split(".", 1)[1] for entry in known.values()} == stays
    assert len(stays) > 6
    replaced = table_layout.replaced(plugin, shown, declared)
    assert len(replaced) == len(ways), "each of them, by its triggers"
    for entry in replaced:
        if entry.address not in known:
            assert entry.why.partition("makes it again: ")[2], entry

    assert table_layout.follow(tmp_path / "main.tf.json", known)
    again = _plan(tmp_path, closed_env)
    table_layout.check(plugin, _shown(tmp_path, closed_env), known)
    assert again["summary"]["remove"] == len(ways) - len(stays)

    # The provider refuses to destroy a table it has just imported: apply the kept ones alone.
    workdir = str(tmp_path)
    left = [entry.address for entry in replaced if entry.address not in known]
    assert runner.tofu_state_rm(workdir, left, env=closed_env).ok
    alone = copy.deepcopy(declared)
    alone["exposes"] = [
        expose for expose in declared["exposes"] if f"sales.{expose['exposeId']}" in stays
    ]
    _write(alone, tmp_path, fake.endpoint)
    assert table_layout.follow(tmp_path / "main.tf.json", known)
    assert _plan(tmp_path, closed_env)["summary"]["remove"] == 0
    before = copy.deepcopy(fake.tables)
    _apply(tmp_path, closed_env)
    for number, way in enumerate(ways):
        key = (PROJECT, "sales", f"table{number}")
        assert fake.tables[key]["creationTime"] == "1", way
        assert _shape(fake.tables[key]) == _shape(before[key]), way
    assert fake.queries == [], "no column was dropped in place"


def _shape(table: Dict[str, Any]) -> Any:
    """The columns and the partitioning of a stored table, without what may change."""
    keys = ("name", "type", "mode", "precision", "scale")
    columns = [[field.get(key) for key in keys] for field in table["schema"]["fields"]]
    partitions = table.get("timePartitioning") or {}
    return columns, partitions.get("type"), partitions.get("field")


# ── the whole ``fluid apply`` ────────────────────────────────────────────


def _lose_the_state(tmp_path: Path) -> None:
    lost = [path for path in tmp_path.rglob("terraform.tfstate*") if path.is_file()]
    assert lost
    for path in lost:
        path.unlink()


def test_fluid_apply_takes_the_table_back(tmp_path, only_the_stand_in, capfd):  # noqa: F811
    fake, contract = only_the_stand_in, _declared("partitioned", "decimals")  # noqa: F811
    assert fluid_apply(tmp_path, contract) == 0
    _stored(fake)["creationTime"] = "1"
    _lose_the_state(tmp_path)

    assert fluid_apply(tmp_path, contract) == 0
    out = " ".join(capfd.readouterr().out.split())
    assert "orders is kept, not replaced: its partitioning and decimal precision are" in out
    assert _stored(fake)["creationTime"] == "1"

    assert fluid_apply(tmp_path, contract) == 0
    assert "+0 ~0 -0" in capfd.readouterr().out
    assert _stored(fake)["creationTime"] == "1"


def test_fluid_apply_stops_for_another_cause_and_deletes_nothing(
    tmp_path, only_the_stand_in
):  # noqa: F811
    fake, contract = only_the_stand_in, _declared("partitioned", "decimals")  # noqa: F811
    assert fluid_apply(tmp_path, contract) == 0
    _stored(fake)["creationTime"] = "1"
    _optional(_stored(fake))
    _lose_the_state(tmp_path)

    with pytest.raises(CLIError) as raised:
        fluid_apply(tmp_path, contract)
    assert raised.value.event == "opentofu_data_loss_gate"
    said = str(raised.value.context)
    assert "column id is NULLABLE, and the contract declares it REQUIRED" in said
    assert "declare id without required: true" in said
    assert _stored(fake)["creationTime"] == "1"
    assert "--allow-data-loss does not do it" in said
    with pytest.raises(CLIError) as raised:
        fluid_apply(tmp_path, contract, allow_data_loss=True)
    assert "deletion_protection" in str(raised.value.context), "why the message says so"
    assert _stored(fake)["creationTime"] == "1"

    # The way it names instead.
    del fake.tables[(PROJECT, "sales", "orders")]
    assert fluid_apply(tmp_path, contract) == 0
    assert _stored(fake)["schema"]["fields"][0]["mode"] == "REQUIRED"


def test_fluid_apply_keeps_a_table_whose_binding_names_no_project(
    tmp_path, only_the_stand_in
):  # noqa: F811
    """The provider's own project is not in the plan of a replacement."""
    fake, contract = only_the_stand_in, _declared("partitioned", "decimals")  # noqa: F811
    del contract["exposes"][0]["binding"]["location"]["project"]
    assert fluid_apply(tmp_path, contract) == 0
    _stored(fake)["creationTime"] = "1"
    _lose_the_state(tmp_path)
    assert fluid_apply(tmp_path, contract) == 0
    assert _stored(fake)["creationTime"] == "1"


def test_fluid_apply_names_another_products_table_and_no_way_to_delete_it(
    tmp_path, only_the_stand_in  # noqa: F811
):
    fake, contract = only_the_stand_in, _declared("partitioned")  # noqa: F811
    for name in ("theirs", "ours"):
        (tmp_path / name).mkdir()
    assert fluid_apply(tmp_path / "theirs", contract) == 0
    before = copy.deepcopy(_stored(fake))
    with pytest.raises(CLIError) as raised:
        fluid_apply(tmp_path / "ours", {**contract, "id": "garden.other"})
    said = str(raised.value.context)
    assert "its labels name another product" in said and "name another table" in said
    assert "bq rm" not in said and "re-run with" not in said
    assert _stored(fake) == before


def test_a_saved_plan_keeps_the_table_too(tmp_path, only_the_stand_in, capfd):  # noqa: F811
    fake, contract = only_the_stand_in, _declared("partitioned", "decimals")  # noqa: F811
    assert fluid_apply(tmp_path, contract) == 0
    _stored(fake)["creationTime"] = "1"
    _lose_the_state(tmp_path)

    plan = _saved_plan(tmp_path, contract)
    assert "is kept, not replaced" in " ".join(capfd.readouterr().out.split())
    (kept,) = json.loads(plan.read_text(encoding="utf-8"))[TOFU_PLAN_FIELD]["keptLayouts"]
    assert kept["partitionKeys"] == [["day", "DAY"]]
    assert kept["sizes"] == [["amount", "NUMERIC(18, 4)"]] and len(kept["shared"]) == 1

    saved = _apply_args(plan, tmp_path, provider="gcp", no_verify_plan_binding=False)
    assert engine.apply_via_opentofu(saved, logging.getLogger("test")) == 0
    assert _stored(fake)["creationTime"] == "1"
    capfd.readouterr()
    assert fluid_apply(tmp_path, contract) == 0
    assert "+0 ~0 -0" in capfd.readouterr().out
