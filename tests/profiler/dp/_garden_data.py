# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A garden's plots, their leases and a plant catalogue, for a private release of a tracked key.

``plot`` is the privacy unit. A ``lease`` is one version of a plot's lease (the natural entity
``lease_no``, the window ``valid_from`` to ``valid_to``, a ``bed`` and the ``plant_id`` grown),
and a lease belongs to one plot. ``plant`` is the catalogue the leases name: its contract marks it
public, and the unit never reaches it, so its rows are the same for every plot.
"""

from __future__ import annotations

import copy
import json
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

import yaml

from fluid_build.profiler import sources
from fluid_build.profiler.dp import follow_release as fr
from fluid_build.profiler.dp import release
from fluid_build.profiler.dp.follows import parse_follow
from tests.profiler._fake_backend import FakeBackend

SEED = bytes(range(21, 53))
PRODUCER = "https://example.test/producer"
REQUEST_URL_1_3_0 = (
    "https://agenticstiger.github.io/flux/engine/spec/profile-request/1-3-0/FluxProfileRequest.json"
)
LEASE = "lease"
FOLLOW = f"plot.plot_id={LEASE}.plot_id:4"

PLOT_COLUMNS = ("plot_id", "zone")
LEASE_COLUMNS = ("lease_no", "plot_id", "bed", "plant_id", "valid_from", "valid_to")
PLANT_COLUMNS = ("plant_id", "common_name")

TEXT_KEYS = ("fern", "ivy", "moss", "sage")
WHOLE_KEYS = ("11", "12", "13", "14")


def contract(
    *,
    key_type: str = "STRING",
    plant_policy: Optional[Mapping[str, Any]] = None,
    plot_policy: Optional[Mapping[str, Any]] = None,
    plant_schema: Optional[Sequence[Mapping[str, Any]]] = None,
) -> Dict[str, Any]:
    """The garden contract; the catalogue is marked public unless *plant_policy* says otherwise."""
    plant: Dict[str, Any] = {
        "exposeId": "plant",
        "kind": "table",
        "binding": {"platform": "local", "format": "parquet", "location": {"path": "./plant"}},
        "policy": {"classification": "Public"} if plant_policy is None else dict(plant_policy),
        "contract": {
            "schema": (
                copy.deepcopy(list(plant_schema))
                if plant_schema is not None
                else [
                    {"name": "plant_id", "type": key_type, "required": True},
                    {"name": "common_name", "type": "STRING", "required": True},
                ]
            )
        },
    }
    if not plant["policy"]:
        del plant["policy"]
    plot: Dict[str, Any] = {
        "exposeId": "plot",
        "kind": "table",
        "binding": {"platform": "local", "format": "parquet", "location": {"path": "./plot"}},
        "contract": {
            "schema": [
                {"name": "plot_id", "type": "INT", "required": True},
                {"name": "zone", "type": "enum('north','south')", "required": True},
            ]
        },
        "semantics": {"entities": [{"name": "plot", "type": "primary", "expr": "plot_id"}]},
    }
    if plot_policy is not None:
        plot["policy"] = dict(plot_policy)
    lease = yaml.safe_load(f"""
exposeId: lease
kind: table
binding: {{ platform: local, format: parquet, location: {{ path: ./lease }} }}
contract:
  schema:
    - {{ name: lease_no, type: INT, required: true }}
    - {{ name: plot_id, type: INT, required: true }}
    - {{ name: bed, type: "enum('shade','sun')", required: true }}
    - {{ name: plant_id, type: {key_type}, required: true }}
    - {{ name: valid_from, type: DATE, required: true }}
    - {{ name: valid_to, type: DATE }}
semantics:
  entities:
    - {{ name: lease, type: natural, expr: lease_no }}
  dimensions:
    - name: valid_from
      type: time
      typeParams: {{ validityParams: {{ isStart: true }} }}
    - name: valid_to
      type: time
      typeParams: {{ validityParams: {{ isEnd: true, chain: nextStart }} }}
  relationships:
    - name: held_on
      to: plot
      fromColumns: [plot_id]
      toColumns: [plot_id]
      cardinality: many_to_one
    - name: grows
      to: plant
      fromColumns: [plant_id]
      toColumns: [plant_id]
      cardinality: many_to_one
""")
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "garden.leases",
        "name": "Garden leases",
        "metadata": {"owner": {"team": "garden-team"}},
        "exposes": [plot, lease, plant],
    }


CONTRACT = contract()


def plots() -> List[Dict[str, Optional[str]]]:
    return [{"plot_id": str(n), "zone": ("north", "south")[n % 2]} for n in range(1, 7)]


def leases(keys: Sequence[str] = TEXT_KEYS) -> List[Dict[str, Optional[str]]]:
    """Eight versions of five leases: lease 101 changes plant twice, lease 103 once."""
    a, b, c, d = keys
    rows = (
        ("101", "1", "sun", a, "2026-01-01", "2026-02-01"),
        ("101", "1", "sun", b, "2026-02-01", "2026-03-01"),
        ("101", "1", "shade", c, "2026-03-01", None),
        ("102", "2", "shade", a, "2026-01-05", None),
        ("103", "3", "sun", d, "2026-01-01", "2026-01-20"),
        ("103", "3", "sun", a, "2026-01-20", None),
        ("104", "4", "shade", b, "2026-02-01", None),
        ("105", "5", "sun", c, "2026-02-10", None),
    )
    return [dict(zip(LEASE_COLUMNS, row, strict=True)) for row in rows]


def plants(keys: Sequence[str] = TEXT_KEYS) -> List[Dict[str, Optional[str]]]:
    return [{"plant_id": key, "common_name": f"plant {n}"} for n, key in enumerate(keys)]


def tables(
    keys: Sequence[str] = TEXT_KEYS,
    catalogue: Optional[Sequence[Mapping[str, Optional[str]]]] = None,
) -> Dict[str, Sequence[Mapping[str, Optional[str]]]]:
    return {
        "plot": plots(),
        LEASE: leases(keys),
        "plant": plants(keys) if catalogue is None else catalogue,
    }


def request(
    *,
    history: Optional[Mapping[str, Any]] = None,
    key_domain: str = "category",
    grows: bool = True,
) -> Dict:
    """A request of format 1-3-0; *history* is the ask of ``lease`` (``{}``: the defaults).

    With *grows* it counts the leases per plant (``marginalHistogram/1``), which is what lets a
    history follow ``plant_id`` into the catalogue, as the exact profile follows only the
    relationships it counts.
    """
    lease: Dict[str, Any] = {
        "columns": {
            "lease_no": {"domain": "number"},
            "plot_id": {"domain": "number"},
            "bed": {"domain": "category", "statistics": ["levelHistogram/1"]},
            "plant_id": {"domain": key_domain},
            "valid_from": {"domain": "timestamp"},
            "valid_to": {"domain": "timestamp"},
        }
    }
    if history is not None:
        lease["history"] = dict(history)
    return {
        "_schemaURL": REQUEST_URL_1_3_0,
        "encoding": {"fractionalBits": 16, "rounding": "floor"},
        "tables": {
            "plot": {
                "columns": {
                    "plot_id": {"domain": "number"},
                    "zone": {"domain": "category", "statistics": ["levelHistogram/1"]},
                }
            },
            LEASE: lease,
            **({"plant": {"columns": {"plant_id": {"domain": key_domain}}}} if grows else {}),
        },
        **(
            {
                "relationships": [
                    {
                        "parent": {"table": "plant", "columns": ["plant_id"]},
                        "child": {"table": LEASE, "columns": ["plant_id"]},
                        "statistics": ["marginalHistogram/1"],
                    }
                ]
            }
            if grows
            else {}
        ),
    }


def reader(
    held: Optional[Mapping[str, Sequence[Mapping[str, Optional[str]]]]] = None,
    *,
    only: Optional[Sequence[str]] = None,
    asked: Optional[List[str]] = None,
) -> Callable[[str, Sequence[str]], Optional[sources.SourceColumns]]:
    """The reader of a table the unit does not reach: the rows of *held*, for the tables *only*."""
    values = tables() if held is None else held

    def read(expose_id: str, names: Sequence[str]) -> Optional[sources.SourceColumns]:
        if asked is not None:
            asked.append(expose_id)
        if only is not None and expose_id not in only:
            return None
        rows = values[expose_id]
        return sources.SourceColumns(
            description="rows",
            row_count=len(rows),
            values={name: [row[name] for row in rows] for name in names},
        )

    return read


def follow_plan(
    asked: Optional[Mapping[str, Any]] = None,
    *,
    contract_: Optional[Mapping[str, Any]] = None,
    follows: Sequence[str] = (FOLLOW,),
    held: Optional[Mapping[str, Sequence[Mapping[str, Optional[str]]]]] = None,
    read_reference: Any = "default",
    rho: str = "1",
) -> fr.FollowReleasePlan:
    backend = FakeBackend()
    built = backend.read_request(
        json.dumps(request(history={}) if asked is None else asked),
        name="garden.profile-request.yml",
    )
    extra: Dict[str, Any] = {}
    if read_reference == "default":
        extra["read_reference"] = reader(held)
    elif read_reference is not None:
        extra["read_reference"] = read_reference
    return fr.plan_follow_release(
        CONTRACT if contract_ is None else contract_,
        built,
        backend,
        unit="plot",
        rho=release.parse_rho(rho),
        follows=tuple(parse_follow(text) for text in follows),
        **extra,
    )


def read_of(
    plan: fr.FollowReleasePlan,
    held: Optional[Mapping[str, Sequence[Mapping[str, Optional[str]]]]] = None,
) -> Dict[str, sources.SourceColumns]:
    values = tables() if held is None else held
    return {
        table: sources.SourceColumns(
            description="rows",
            row_count=len(values[table]),
            values={
                name: [row[name] for row in values[table]]
                for name in dict.fromkeys(column.name for column in columns)
            },
        )
        for table, columns in plan.reads
    }


def draw(
    plan: fr.FollowReleasePlan,
    held: Optional[Mapping[str, Sequence[Mapping[str, Optional[str]]]]] = None,
    seed: bytes = SEED,
) -> Tuple[fr.FollowRelease, fr.FollowRows]:
    backend = FakeBackend()
    rows = fr.encode_follow_rows(plan, read_of(plan, held), backend)
    drawn = fr.draw_follow(plan, rows, seed, backend, cliques={}, producer=PRODUCER)
    return drawn, rows


def history_of(drawn: fr.FollowRelease) -> Dict[str, Any]:
    found: Dict[str, Any] = drawn.document["tables"][LEASE]["history"]
    return found
