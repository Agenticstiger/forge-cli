# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A partitioned Glue table after its OpenTofu state was lost, through the real ``tofu``, the
apply engine and moto.

The table's layout trigger (``terraform_data``) is then new to the state, and OpenTofu
replaces a table whose trigger is created. Shown here: the table forge made is taken back
with its version, its registered partitions, a parameter set by hand and its Lake Formation
grants, no call deletes it or revokes a grant, and the run after that plans no change; other
partition keys stop at the data-loss gate, which names both lists; a projection value the
contract dropped meanwhile still stops there, and so does a table replaced for another reason
too, or a second table with other keys, for both; ``fluid plan --tofu`` plans the same, and its
saved plan applies; a run that stops, or an apply that ended half way, is taken up by the next.

moto deletes no grant with a table, so what is shown of the grants is that nothing revokes
them or deletes the table. A table forge did not make: ``test_iac_aws_table_adoption_moto.py``.

Skipped unless ``tofu`` is on PATH and moto's ``server`` extra is installed.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Dict, List, Sequence

import pytest

from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.cli._common import CLIError
from fluid_build.forge.core.plan_digest import TOFU_PLAN_FIELD
from tests.iac.test_iac_aws_apply_engine_moto import (  # noqa: F401 - moto_endpoint is a fixture
    _LOG,
    _SKIP,
    _SKIP_REASON,
    _apply_args,
    _boto,
    _write_plan,
    moto_endpoint,
)
from tests.iac.test_iac_aws_table_adoption_moto import (  # noqa: F401 - _account is a fixture
    ANALYST,
    DATABASE,
    TABLE,
    _account,
    _contract,
    _saved_plan,
    _shown,
    _sidecar,
    _summary,
    _table_address,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.provider,
    pytest.mark.aws,
    pytest.mark.skipif(_SKIP, reason=_SKIP_REASON),
]


def _partitioned(
    cid: str,
    *,
    partition_by: Sequence[str] = ("day", "region"),
    regions: str = "eu | us",
) -> Dict[str, Any]:
    schema = [
        {"name": "id", "type": "bigint", "required": True},
        {"name": "day", "type": "date", "required": True},
        {
            "name": "region",
            "type": "string",
            "required": True,
            "validationRules": [{"type": "enum", "constraint": regions}],
        },
    ]
    return _contract(
        f"{cid.replace('.', '-')}-lake",
        cid,
        format_="parquet",
        path="silver/events/",
        schema=schema,
        grants=[{"principal": ANALYST, "permissions": ["SELECT", "DESCRIBE"]}],
        partition_by=list(partition_by),
    )


def _trigger(cid: str) -> str:
    return f"terraform_data.{_table_address(cid).partition('.')[2]}_partitioning"


def _apply(tmp_path: Path, contract: Dict[str, Any], **over: Any) -> int:
    plan = _write_plan(tmp_path / "contract.json", contract)
    return engine.apply_via_opentofu(_apply_args(plan, tmp_path, **over), _LOG)


def _live(endpoint: str, name: str = TABLE) -> Dict[str, Any]:
    """What a replacement of the table takes away."""
    glue = _boto("glue", endpoint)
    table = glue.get_table(DatabaseName=DATABASE, Name=name)["Table"]
    partitions = glue.get_partitions(DatabaseName=DATABASE, TableName=name)["Partitions"]
    return {
        "created": table["CreateTime"],
        "version": table["VersionId"],
        "keys": [(key["Name"], key["Type"]) for key in table["PartitionKeys"]],
        "location": table["StorageDescriptor"]["Location"],
        "parameters": table["Parameters"],
        "partitions": [partition["Values"] for partition in partitions],
        "grants": sorted(
            json.dumps([entry["Resource"], sorted(entry["Permissions"])], sort_keys=True)
            for entry in _boto("lakeformation", endpoint).list_permissions()[
                "PrincipalResourcePermissions"
            ]
        ),
    }


def _made(tmp_path: Path, endpoint: str, contract: Dict[str, Any]) -> Dict[str, Any]:
    """Apply the contract, then use the table: a parameter set by hand and a registered
    partition."""
    assert _apply(tmp_path, contract) == 0
    glue = _boto("glue", endpoint)
    table = glue.get_table(DatabaseName=DATABASE, Name=TABLE)["Table"]
    taken = ("Name", "Description", "PartitionKeys", "StorageDescriptor", "TableType")
    body = {key: table[key] for key in taken if key in table}
    body["Parameters"] = {**table["Parameters"], "owner_team": "library"}
    glue.update_table(DatabaseName=DATABASE, TableInput=body)
    glue.create_partition(
        DatabaseName=DATABASE,
        TableName=TABLE,
        PartitionInput={
            "Values": ["2026-01-05", "eu"],
            "StorageDescriptor": table["StorageDescriptor"],
        },
    )
    live = _live(endpoint)
    assert live["partitions"] and live["grants"]
    return live


def _lose_the_state(workdir: Path) -> None:
    for state in workdir.glob("terraform.tfstate*"):
        state.unlink()


def _held(workdir: Path) -> List[str]:
    """The managed objects the state holds. ``tofu import`` also writes an entry without one
    for a resource the module declares with a ``count`` of 0."""
    state = workdir / "terraform.tfstate"
    document = json.loads(state.read_text(encoding="utf-8")) if state.exists() else {}
    return sorted(
        f"{resource['type']}.{resource['name']}"
        for resource in document.get("resources", [])
        if resource.get("mode") == "managed" and resource.get("instances")
    )


def _forget(workdir: Path, address: str) -> None:
    """Take one object out of the state, as an apply that ended before it leaves it."""
    state = workdir / "terraform.tfstate"
    document = json.loads(state.read_text(encoding="utf-8"))
    kind, name = address.split(".")
    left = [r for r in document["resources"] if (r["type"], r["name"]) != (kind, name)]
    assert len(left) == len(document["resources"]) - 1
    document.update(resources=left, serial=document["serial"] + 1)
    state.write_text(json.dumps(document), encoding="utf-8")


@pytest.fixture
def removed(monkeypatch: pytest.MonkeyPatch) -> List[str]:
    """The calls that take the table or a grant away, as moto's backends receive them."""
    from moto.glue.models import GlueBackend
    from moto.lakeformation.models import LakeFormationBackend

    calls: List[str] = []

    def recorded(backend: Any, name: str) -> None:
        original = getattr(backend, name)

        def call(self: Any, *args: Any, **kwargs: Any) -> Any:
            calls.append(name)
            return original(self, *args, **kwargs)

        monkeypatch.setattr(backend, name, call)

    recorded(GlueBackend, "delete_table")
    recorded(LakeFormationBackend, "revoke_permissions")
    return calls


def _assert_the_next_run_plans_nothing(tmp_path: Path, contract: Dict[str, Any], capfd) -> None:
    """The trigger stands in the state, and the module names it again."""
    cid = contract["id"]
    capfd.readouterr()
    assert _apply(tmp_path, contract, dry_run=True) == 0
    out = capfd.readouterr().out
    assert _summary(out) == ("0", "0", "0"), out
    assert "partitioned tables the state had no record of" not in out
    module = json.loads(next((tmp_path / ".fluid").rglob("main.tf.json")).read_text())
    kind, name = _table_address(cid).split(".")
    lifecycle = module["resource"][kind][name]["lifecycle"]
    assert lifecycle["replace_triggered_by"] == [_trigger(cid)]


def test_the_table_is_taken_back_and_the_next_run_plans_nothing(
    moto_endpoint: str, tmp_path: Path, capfd, removed  # noqa: F811
) -> None:
    cid = "layout.lost"
    contract = _partitioned(cid)
    workdir = _sidecar(tmp_path, cid, moto_endpoint)
    made = _made(tmp_path, moto_endpoint, contract)
    _lose_the_state(workdir)

    assert _apply(tmp_path, contract) == 0

    assert _live(moto_endpoint) == made
    assert removed == []
    assert {_table_address(cid), _trigger(cid)} <= set(_held(workdir))
    out = " ".join(capfd.readouterr().out.split())
    assert f"{DATABASE}.{TABLE} is kept, not replaced" in out
    _assert_the_next_run_plans_nothing(tmp_path, contract, capfd)


@pytest.mark.parametrize(
    "partition_by, declared, keep",
    [
        (("region", "day"), "(region string, day date)", "[day, region]"),
        (("region",), "(region string)", "[day, region]"),
    ],
)
def test_other_keys_are_refused_with_both_lists_and_nothing_changes(
    moto_endpoint: str, tmp_path: Path, removed, partition_by, declared, keep  # noqa: F811
) -> None:
    cid = "layout.other"
    workdir = _sidecar(tmp_path, cid, moto_endpoint)
    made = _made(tmp_path, moto_endpoint, _partitioned(cid))
    _lose_the_state(workdir)

    with pytest.raises(CLIError) as raised:
        _apply(tmp_path, _partitioned(cid, partition_by=partition_by))

    assert raised.value.event == "opentofu_data_loss_gate"
    error, ways = raised.value.context["error"], raised.value.context["remediation"]
    assert f"are (day date, region string), and the contract declares {declared}" in error
    assert ways[0].endswith(f"to the keys it has, in their order: {keep}")
    assert "--allow-data-loss" in ways[-1] and "--allow-data-loss" not in error
    assert _live(moto_endpoint) == made
    assert removed == [] and _held(workdir) == []


@pytest.mark.parametrize(
    "location",
    [{"path": "silver/moved/"}, {"bucket": "another-environments-lake"}],
    ids=["path", "bucket"],
)
def test_another_location_stops_the_run_and_moves_nothing(
    moto_endpoint: str, tmp_path: Path, removed, location  # noqa: F811
) -> None:
    """As a second environment that names the same table meets it: the marker says the product,
    not the environment, and an update in place would send its readers to the other files."""
    cid = "layout.moved"
    workdir = _sidecar(tmp_path, cid, moto_endpoint)
    made = _made(tmp_path, moto_endpoint, _partitioned(cid))
    _lose_the_state(workdir)
    moved = _partitioned(cid)
    moved["exposes"][0]["binding"]["location"].update(location)

    with pytest.raises(CLIError) as raised:
        _apply(tmp_path, moved)

    assert raised.value.event == "opentofu_data_loss_gate"
    error, ways = raised.value.context["error"], raised.value.context["remediation"]
    assert "its files are at s3://layout-moved-lake/silver/events/" in error
    assert "set the bucket and path of its binding to s3://layout-moved-lake/" in ways[0]
    assert "-target=" not in " ".join(ways)
    assert _live(moto_endpoint) == made
    assert removed == [] and _held(workdir) == []


def test_the_flag_still_replaces_the_table_and_the_calls_are_seen(
    moto_endpoint: str, tmp_path: Path, removed  # noqa: F811
) -> None:
    """What the other tests rule out does show: ``removed`` and :func:`_live` see it."""
    cid = "layout.flag"
    workdir = _sidecar(tmp_path, cid, moto_endpoint)
    made = _made(tmp_path, moto_endpoint, _partitioned(cid))
    _lose_the_state(workdir)

    changed = _partitioned(cid, partition_by=("region", "day"))
    assert _apply(tmp_path, changed, allow_data_loss=True) == 0

    assert "delete_table" in removed
    live = _live(moto_endpoint)
    assert live["keys"] == [("region", "string"), ("day", "date")]
    assert live["partitions"] == [] and "owner_team" not in live["parameters"]
    assert live["created"] != made["created"]


def test_of_two_tables_the_one_with_other_keys_stops_the_run_for_both(
    moto_endpoint: str, tmp_path: Path, capfd, removed  # noqa: F811
) -> None:
    """The first is kept by the plan, the second is still replaced: nothing is applied."""
    cid = "layout.two"
    contract = _partitioned(cid)
    second = copy.deepcopy(contract["exposes"][0])
    second["exposeId"] = "visits"
    second["binding"]["location"].update(table="visits", path="silver/visits/")
    contract["exposes"].append(second)
    workdir = _sidecar(tmp_path, cid, moto_endpoint)
    _made(tmp_path, moto_endpoint, contract)
    made = [_live(moto_endpoint, name) for name in (TABLE, "visits")]
    _lose_the_state(workdir)
    changed = copy.deepcopy(contract)
    changed["exposes"][1]["binding"]["location"]["partitionBy"] = ["region", "day"]

    with pytest.raises(CLIError) as raised:
        _apply(tmp_path, changed)

    assert raised.value.event == "opentofu_data_loss_gate"
    error = raised.value.context["error"]
    assert error.startswith("plan destroys 1 resource(s)")
    assert f"Glue table {DATABASE}.visits is deleted and made again" in error
    assert f"{DATABASE}.{TABLE}" not in error
    assert f"{DATABASE}.{TABLE} is kept" in " ".join(capfd.readouterr().out.split())
    assert [_live(moto_endpoint, name) for name in (TABLE, "visits")] == made
    assert removed == [] and _held(workdir) == []


def test_another_cause_of_the_replacement_stops_at_the_gate(
    moto_endpoint: str, tmp_path: Path, removed  # noqa: F811
) -> None:
    """The state holds the table and not its trigger, and the contract names another table of
    the same address: the provider replaces a renamed table whatever the trigger says."""
    cid = "layout.renamed"
    contract = _partitioned(cid)
    location = contract["exposes"][0]["binding"]["location"]
    location.update(database=DATABASE, table="daily_events")
    workdir = _sidecar(tmp_path, cid, moto_endpoint)
    assert _apply(tmp_path, contract) == 0
    made = _live(moto_endpoint, "daily_events")
    (trigger,) = [a for a in _held(workdir) if a.startswith("terraform_data.")]
    _forget(workdir, trigger)
    location.update(database=f"{DATABASE}_daily", table="events")

    with pytest.raises(CLIError) as raised:
        _apply(tmp_path, contract)

    assert raised.value.event == "opentofu_data_loss_gate"
    error = raised.value.context["error"]
    assert f"Glue table {DATABASE}.daily_events is deleted and made again" in error
    assert f"the contract names {DATABASE}_daily.events in its place" in error
    assert _live(moto_endpoint, "daily_events") == made
    assert removed == []


def test_a_dropped_projection_value_still_stops_at_the_gate(
    moto_endpoint: str, tmp_path: Path, removed  # noqa: F811
) -> None:
    cid = "layout.dropped"
    workdir = _sidecar(tmp_path, cid, moto_endpoint)
    made = _made(tmp_path, moto_endpoint, _partitioned(cid))
    _lose_the_state(workdir)

    with pytest.raises(CLIError) as raised:
        _apply(tmp_path, _partitioned(cid, regions="eu"))

    assert raised.value.event == "opentofu_data_loss_gate"
    error = raised.value.context["error"]
    assert "the projection of region drops us" in error
    assert "destroys" not in error
    assert _live(moto_endpoint) == made
    assert removed == [] and _held(workdir) == []


def test_the_saved_plan_shows_the_same_and_its_apply_keeps_the_table(
    moto_endpoint: str, tmp_path: Path, capfd, removed  # noqa: F811
) -> None:
    cid = "layout.saved"
    contract = _partitioned(cid)
    workdir = _sidecar(tmp_path, cid, moto_endpoint)
    made = _made(tmp_path, moto_endpoint, contract)
    _lose_the_state(workdir)
    capfd.readouterr()
    assert _apply(tmp_path, contract, dry_run=True) == 0
    dry = _summary(capfd.readouterr().out)
    assert _held(workdir) == [], "a dry run leaves no state"

    plan = _saved_plan(tmp_path, contract)

    assert _summary(capfd.readouterr().out) == dry
    (kept,) = json.loads(plan.read_text(encoding="utf-8"))[TOFU_PLAN_FIELD]["keptLayouts"]
    assert kept["partitionKeys"] == [["day", "date"], ["region", "string"]]
    changes = _shown(tmp_path, plan)
    assert changes[_table_address(cid)]["importing"] is not None
    assert changes[_table_address(cid)]["actions"] == ["no-op"]
    assert changes[_trigger(cid)]["actions"] == ["create"]
    assert _held(workdir) == [], "the plan wrote no state"

    saved = _apply_args(plan, tmp_path, no_verify_plan_binding=False)
    assert engine.apply_via_opentofu(saved, _LOG) == 0

    assert _live(moto_endpoint) == made
    assert removed == []
    _assert_the_next_run_plans_nothing(tmp_path, contract, capfd)


def test_an_apply_that_ended_half_way_is_taken_up_by_the_next(
    moto_endpoint: str, tmp_path: Path, capfd, removed  # noqa: F811
) -> None:
    """The state holds the table and its grants, and not the trigger."""
    cid = "layout.halfway"
    contract = _partitioned(cid)
    workdir = _sidecar(tmp_path, cid, moto_endpoint)
    made = _made(tmp_path, moto_endpoint, contract)
    _forget(workdir, _trigger(cid))
    assert _trigger(cid) not in _held(workdir)

    assert _apply(tmp_path, contract) == 0

    assert _live(moto_endpoint) == made
    assert removed == []
    _assert_the_next_run_plans_nothing(tmp_path, contract, capfd)
