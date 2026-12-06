# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A foreign key into a public table is counted by the keys that table publishes.

The records are a garden's plants, each naming its species, and a catalogue of species that the
contract marks public. The catalogue is published whole, so its keys are the levels of the plant's
``species_id``: a level histogram over them, declared from the plan, goes through the same output
check as any level histogram, so a small cell is withheld with its complements. The relationship
that key keys publishes no children per parent, and the plan decides that, never the counts.
The records whose key is none of those keys are counted as one more cell that is never written, so
the histogram is there whatever the records hold and no figure says whether any such record exists.
"""

from __future__ import annotations

import hashlib
import json
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import pytest

import fluid_build
from fluid_build.profiler import cell_suppression, disclosure
from fluid_build.profiler._stats import load_backend
from fluid_build.profiler.runner import ExposeSource, profile_exposes

pytestmark = pytest.mark.unit

pytest.importorskip("flux_stats.profile")
from flux_stats.profile import load_profile_text  # noqa: E402

RULE = disclosure.ACRO_DEFAULT
CATALOGUE = "catalogue"
PLANT = "plant"

#: The note of a relationship that no count is read for, as the profile words it.
KEYED_BY_TABLE = (
    "its key is a key of a table published whole, so its rows may be counted per key; "
    "it is withheld whatever the records hold"
)
FOLLOWED_BY_HISTORY = "its key is one a history may follow"
CHILDREN = "children per parent of plant(species_id) to catalogue"


def contract(
    *,
    key_type: str = "string",
    child_type: Optional[str] = None,
    classification: Optional[str] = "Public",
    versioned: bool = False,
) -> Dict[str, Any]:
    catalogue: Dict[str, Any] = {
        "exposeId": CATALOGUE,
        "kind": "table",
        "contract": {
            "schema": [
                {"name": "species_id", "type": key_type},
                {"name": "common_name", "type": "string"},
            ]
        },
    }
    if classification is not None:
        catalogue["policy"] = {"classification": classification}
    schema: List[Dict[str, Any]] = [
        {"name": "plant_id", "type": "integer"},
        {"name": "species_id", "type": child_type or key_type},
    ]
    semantics: Dict[str, Any] = {
        "relationships": [
            {
                "name": "of_species",
                "to": CATALOGUE,
                "fromColumns": ["species_id"],
                "toColumns": ["species_id"],
                "cardinality": "many_to_one",
            }
        ]
    }
    if versioned:
        schema.extend(
            [{"name": "valid_from", "type": "date"}, {"name": "valid_to", "type": "date"}]
        )
        semantics["entities"] = [{"name": "plant", "type": "natural", "expr": "plant_id"}]
        semantics["dimensions"] = [
            {
                "name": "valid_from",
                "type": "time",
                "typeParams": {"timeGranularity": "day", "validityParams": {"isStart": True}},
            },
            {
                "name": "valid_to",
                "type": "time",
                "typeParams": {
                    "timeGranularity": "day",
                    "validityParams": {"isEnd": True, "chain": "nextStart"},
                },
            },
        ]
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "garden",
        "exposes": [
            catalogue,
            {
                "exposeId": PLANT,
                "kind": "table",
                "semantics": semantics,
                "contract": {"schema": schema},
            },
        ],
    }


def species(count: int, *, whole: bool = False) -> List[Any]:
    """*count* species keys: text, or whole numbers."""
    return list(range(1, count + 1)) if whole else [f"s{n:02d}" for n in range(1, count + 1)]


def catalogue_rows(keys: Sequence[Any]) -> List[Dict[str, Any]]:
    return [{"species_id": key, "common_name": f"plant {n}"} for n, key in enumerate(keys)]


def plant_rows(
    keys: Sequence[Any], per_species: Sequence[int], *, versioned: bool = False
) -> List[Dict[str, Any]]:
    """``per_species[n]`` plants of species ``n``, one row each (two versions when *versioned*)."""
    rows: List[Dict[str, Any]] = []
    for key, count in zip(keys, per_species, strict=True):
        for _ in range(count):
            number = len({row["plant_id"] for row in rows})
            if not versioned:
                rows.append({"plant_id": number, "species_id": key})
                continue
            begins = date(2020, 1, 1) + timedelta(days=number % 90)
            for step in range(2):
                rows.append(
                    {
                        "plant_id": number,
                        "species_id": key,
                        "valid_from": (begins + timedelta(days=30 * step)).isoformat(),
                        "valid_to": None if step else (begins + timedelta(days=30)).isoformat(),
                    }
                )
    return rows


def write(path: Path, rows: Sequence[Dict[str, Any]]) -> str:
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return str(path)


def profile(
    tmp_path: Path,
    built: Dict[str, Any],
    catalogue: Sequence[Dict[str, Any]],
    plants: Sequence[Dict[str, Any]],
) -> Any:
    return profile_exposes(
        built,
        [
            ExposeSource(CATALOGUE, write(tmp_path / "catalogue.ndjson", catalogue)),
            ExposeSource(PLANT, write(tmp_path / "plant.ndjson", plants)),
        ],
        backend=load_backend(),
    )


def species_column(result: Any) -> Dict[str, Any]:
    column: Dict[str, Any] = result.document["tables"][PLANT]["columns"]["species_id"]
    return column


def histogram(result: Any) -> Optional[Dict[str, Any]]:
    for entry in species_column(result).get("statistics", ()):
        if entry["definition"] == "levelHistogram/1":
            found: Dict[str, Any] = entry
            return found
    return None


def said(result: Any, name: str) -> str:
    return dict(result.not_measured).get(name, "")


def published_keys(result: Any) -> List[str]:
    return [row[0] for row in result.document["references"][CATALOGUE]["rows"]]


# -- the levels ----------------------------------------------------------------------------------


def test_the_levels_are_the_published_keys_in_their_order_and_the_counts_are_rounded(tmp_path):
    keys = species(8)
    result = profile(
        tmp_path,
        contract(),
        catalogue_rows(list(reversed(keys))),
        plant_rows(keys, [23, 21, 22, 24, 26, 27, 28, 29]),
    )
    entry = histogram(result)
    assert entry is not None
    assert published_keys(result) == keys
    assert entry["levels"] == published_keys(result)
    (group,) = entry["groups"]
    assert group["status"] == "F"
    # the cell of the records outside the keys is never written, and is held beside the others as a
    # cell of none (zeros are disclosive): the last cell is withheld with it, as a reader would
    # otherwise work the held cell out from the total
    assert group["levelCounts"] == [25, 20, 20, 25, 25, 25, 30, None]
    assert group["cellStatus"] == ["F"] * 7 + ["C"]
    assert all(count % RULE.rounding_base == 0 for count in group["levelCounts"][:-1])
    assert said(result, "key histogram of plant.species_id") == ""
    load_profile_text(result.canonical.decode("utf-8"))  # the registry reads the document back


def test_a_level_no_record_holds_is_a_withheld_cell_and_never_changes_the_levels(tmp_path):
    keys = species(8)
    result = profile(
        tmp_path,
        contract(),
        catalogue_rows(keys),
        plant_rows(keys, [20, 20, 20, 0, 20, 20, 20, 20]),
    )
    entry = histogram(result)
    assert entry is not None and entry["levels"] == keys
    (group,) = entry["groups"]
    assert group["cellStatus"][3] == "C"
    assert group["levelCounts"][3] is None
    load_profile_text(result.canonical.decode("utf-8"))


# -- a small cell --------------------------------------------------------------------------------


def _audit(entry: Dict[str, Any]) -> Dict[str, Any]:
    """What a reader of the histogram knows of its cells, and what the cell-level audit finds.

    Each cell is a nonnegative variable; each published count tells the interval of counts that
    round to it, and the published column count tells the sum's.
    """
    cells = len(entry["levels"])
    (group,) = entry["groups"]
    base = RULE.rounding_base
    facts = []
    for at, count in enumerate(group["levelCounts"]):
        if count is not None:
            facts.append(
                cell_suppression.Fact(
                    cell_suppression.Sum((at,)), max(count - base // 2, 0), count + base // 2
                )
            )
    facts.append(
        cell_suppression.Fact(
            cell_suppression.Sum(tuple(range(cells))),
            group["k"] - base // 2,
            group["k"] + base // 2,
        )
    )
    model = cell_suppression.Model(cells, tuple(facts))
    withheld = [at for at, count in enumerate(group["levelCounts"]) if count is None]
    targets = [cell_suppression.Sum((at,)) for at in withheld]
    return {
        "withheld": withheld,
        "pinned": cell_suppression.pinned(model, targets, RULE),
        "watched": cell_suppression.watched(model, targets, frozenset(), RULE),
    }


def test_a_species_of_three_plants_is_withheld_with_its_complements_and_the_audit_passes(
    tmp_path,
):
    pytest.importorskip("highspy")
    keys = species(8)
    result = profile(
        tmp_path,
        contract(),
        catalogue_rows(keys),
        plant_rows(keys, [20, 20, 3, 25, 30, 20, 35, 40]),
    )
    entry = histogram(result)
    assert entry is not None
    (group,) = entry["groups"]
    assert group["status"] == "F"
    status = group["cellStatus"]
    assert status[2] == "C" and group["levelCounts"][2] is None
    assert status.count("C") >= 2  # a withheld cell is not given back by the others and the total
    assert status.count("F") >= 1 and status.count("F") + status.count("C") == len(keys)
    audited = _audit(entry)
    assert audited["pinned"] == frozenset()  # no withheld cell is pinned to a value below the floor
    assert audited["watched"] == tuple(range(len(audited["withheld"])))  # nor bounded below it
    assert audited["withheld"] == [at for at, code in enumerate(status) if code == "C"]


# -- the relationship ----------------------------------------------------------------------------


def _withheld_whole(result: Any) -> bool:
    (relationship,) = result.document["relationships"]
    groups = [group for each in relationship["statistics"] for group in each["groups"]]
    return all(group["status"] == "C" for group in groups) and all(
        "binCounts" not in group for group in groups
    )


def test_the_children_per_parent_are_withheld_whole_and_the_note_holds_no_value(tmp_path):
    keys = species(8)
    result = profile(
        tmp_path,
        contract(),
        catalogue_rows(keys),
        plant_rows(keys, [20, 20, 20, 3, 20, 20, 20, 20]),
    )
    assert _withheld_whole(result)
    assert said(result, CHILDREN) == KEYED_BY_TABLE
    assert "3" not in said(result, CHILDREN)


def test_two_record_sets_of_one_shape_withhold_the_relationship_alike(tmp_path):
    keys = species(8)
    (tmp_path / "other").mkdir()
    few = profile(tmp_path, contract(), catalogue_rows(keys), plant_rows(keys, [11] * 8))
    many = profile(
        tmp_path / "other", contract(), catalogue_rows(keys), plant_rows(keys, [60, 30] * 4)
    )
    assert few.document["relationships"] == many.document["relationships"]
    assert said(few, CHILDREN) == said(many, CHILDREN) == KEYED_BY_TABLE
    # the histogram still answers the records: only the plan decided the relationship
    assert histogram(few) is not None and histogram(many) is not None
    assert histogram(few)["groups"] != histogram(many)["groups"]  # type: ignore[index]


# -- a record whose key is no key ----------------------------------------------------------------


def _outside_audit(result: Any, entry: Dict[str, Any]) -> Dict[str, Any]:
    """What a reader of the histogram and the column's count knows of the cell of the outside rows.

    The cells are the levels and, last, the records outside them. Each published cell and the
    column's count tell the counts that round to them; the outside cell is the target.
    """
    cells = len(entry["levels"]) + 1
    (group,) = entry["groups"]
    base = RULE.rounding_base
    facts = [
        cell_suppression.Fact(
            cell_suppression.Sum((at,)), max(count - base // 2, 0), count + base // 2
        )
        for at, count in enumerate(group["levelCounts"])
        if count is not None
    ]
    counted = species_column(result)["metrics"]["count"]["value"]
    facts.append(
        cell_suppression.Fact(
            cell_suppression.Sum(tuple(range(cells))), counted - base // 2, counted + base // 2
        )
    )
    model = cell_suppression.Model(cells, tuple(facts))
    targets = [cell_suppression.Sum((cells - 1,))]
    return {
        "pinned": cell_suppression.pinned(model, targets, RULE),
        "watched": cell_suppression.watched(model, targets, frozenset(), RULE),
    }


def test_a_plant_whose_key_is_not_published_is_a_cell_never_written_and_refuses_nothing(
    tmp_path,
):
    pytest.importorskip("highspy")
    keys = species(8)
    rows = plant_rows(keys, [20] * 8) + [{"plant_id": 999, "species_id": "zz-missing"}]
    result = profile(tmp_path, contract(), catalogue_rows(keys), rows)
    entry = histogram(result)
    assert entry is not None and entry["levels"] == keys  # the plan alone decides the histogram
    (group,) = entry["groups"]
    assert group["status"] == "F"
    assert "zz-missing" not in json.dumps(result.document) + " ".join(
        text for _, text in result.not_measured
    )
    # the outside row is no cell of the levels: the cells are the ones the keys hold, and the
    # published ones do not let a reader work out the one row
    assert len(group["levelCounts"]) == len(keys)
    assert "key histogram of plant.species_id" not in dict(result.not_measured)
    audited = _outside_audit(result, entry)
    assert audited["pinned"] == frozenset()
    assert audited["watched"] == (0,)
    # the plan decided the relationship, so it stays withheld whole
    assert _withheld_whole(result)
    assert said(result, CHILDREN) == KEYED_BY_TABLE
    load_profile_text(result.canonical.decode("utf-8"))


@pytest.mark.parametrize("outside", [0, 1, 2])
def test_the_column_says_nothing_of_whether_a_few_rows_hold_no_published_key(tmp_path, outside):
    keys = species(8)
    extra = [{"plant_id": 900 + n, "species_id": "zz-missing"} for n in range(outside)]
    (tmp_path / "none").mkdir()
    base = profile(tmp_path / "none", contract(), catalogue_rows(keys), plant_rows(keys, [20] * 8))
    result = profile(tmp_path, contract(), catalogue_rows(keys), plant_rows(keys, [20] * 8) + extra)
    assert species_column(result)["statistics"] == species_column(base)["statistics"]
    assert not any("key histogram" in what for what, _ in result.not_measured)


def test_rows_outside_the_keys_that_are_many_leave_the_last_cell_published(tmp_path):
    keys = species(8)
    extra = [{"plant_id": 900 + n, "species_id": "zz-missing"} for n in range(40)]
    result = profile(tmp_path, contract(), catalogue_rows(keys), plant_rows(keys, [20] * 8) + extra)
    entry = histogram(result)
    assert entry is not None
    (group,) = entry["groups"]
    assert group["levelCounts"] == [20] * 8
    assert "cellStatus" not in group
    assert group["k"] == 200  # the column's count: the rows outside are in it, and never written


def test_a_whole_number_key_with_a_row_outside_the_keys_is_a_cell_never_written(tmp_path):
    keys = species(8, whole=True)
    rows = plant_rows(keys, [20] * 8) + [{"plant_id": 999, "species_id": 99}]
    result = profile(tmp_path, contract(key_type="integer"), catalogue_rows(keys), rows)
    entry = histogram(result)
    assert entry is not None and entry["levels"] == published_keys(result)
    assert "99" not in json.dumps(species_column(result))


# -- a whole-number key --------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["integer", "bigint", "decimal(10,0)"])
def test_a_whole_number_key_is_read_as_text_and_counted_by_the_keys_the_table_publishes(
    tmp_path, kind
):
    keys = species(12, whole=True)
    result = profile(
        tmp_path,
        contract(key_type=kind),
        catalogue_rows(list(reversed(keys))),
        plant_rows(keys, [20] * 12),
    )
    entry = histogram(result)
    assert entry is not None
    assert published_keys(result) == sorted(str(key) for key in keys)
    assert entry["levels"] == published_keys(result)
    assert species_column(result)["domain"] == "category"
    assert not {"sum", "min", "max", "quantiles"} & set(species_column(result)["metrics"])
    (group,) = entry["groups"]
    assert group["levelCounts"] == [20] * 11 + [None]
    assert _withheld_whole(result)
    load_profile_text(result.canonical.decode("utf-8"))


def test_a_whole_number_key_of_scaled_values_is_matched_by_its_spelling(tmp_path):
    keys = species(8, whole=True)
    rows = [{**row, "species_id": f"{row['species_id']}.00"} for row in plant_rows(keys, [20] * 8)]
    result = profile(
        tmp_path,
        contract(key_type="integer", child_type="decimal(10,2)"),
        catalogue_rows(keys),
        rows,
    )
    entry = histogram(result)
    assert entry is not None and entry["levels"] == published_keys(result)
    assert entry["groups"][0]["levelCounts"] == [20] * 7 + [None]


# -- no histogram --------------------------------------------------------------------------------


@pytest.fixture
def fixed_release(monkeypatch):
    monkeypatch.setattr(fluid_build, "__version__", "0.0.0")


def _digest(result: Any) -> str:
    return hashlib.sha256(result.canonical).hexdigest()


#: The documents below were recorded by running these profiles, with the release fixed as above,
#: on the commit before the key histograms and again on the change: both give these values.
NOT_PUBLIC_DIGEST = (
    "24a3c331bf4ebf0a913690d371e04a34b9c284bc3d2fd82011b7654c319664d1"  # pragma: allowlist secret
)
NOT_PUBLIC_WHOLE_DIGEST = (
    "556a394904cae17695f6381a021398b140bfff3cc7bba2f53b17a92e6abc5cee"  # pragma: allowlist secret
)


@pytest.mark.parametrize("classification", ["Internal", None])
def test_a_table_that_is_not_marked_public_gives_its_keys_no_histogram(
    tmp_path, classification, fixed_release
):
    keys = species(8)
    result = profile(
        tmp_path,
        contract(classification=classification),
        catalogue_rows(keys),
        plant_rows(keys, [20] * 8),
    )
    assert "references" not in result.document
    assert histogram(result) is None
    assert "statistics" not in species_column(result)
    assert said(result, CHILDREN) == ""
    if classification == "Internal":
        assert _digest(result) == NOT_PUBLIC_DIGEST


def test_a_whole_number_key_into_a_table_that_is_not_public_keeps_its_number_domain(
    tmp_path, fixed_release
):
    keys = species(8, whole=True)
    result = profile(
        tmp_path,
        contract(key_type="integer", classification="Internal"),
        catalogue_rows(keys),
        plant_rows(keys, [20] * 8),
    )
    assert species_column(result)["domain"] == "number"
    assert histogram(result) is None
    assert _digest(result) == NOT_PUBLIC_WHOLE_DIGEST


def test_a_table_with_fewer_than_three_keys_gives_its_keys_no_histogram(tmp_path):
    keys = species(2)
    result = profile(tmp_path, contract(), catalogue_rows(keys), plant_rows(keys, [40, 40]))
    assert histogram(result) is None
    assert said(result, CHILDREN) == ""


# -- a key a history follows ---------------------------------------------------------------------


def test_a_key_a_history_follows_keeps_its_history_and_gets_no_plain_histogram(tmp_path):
    pytest.importorskip("highspy")
    keys = species(4)
    members = [
        [first, second] for first in keys for second in keys for _ in range(10)
    ]  # two versions each, ten members for each ordered pair of species
    rows: List[Dict[str, Any]] = []
    for number, (first, second) in enumerate(members):
        begins = date(2020, 1, 1) + timedelta(days=number % 90)
        for step, key in enumerate((first, second)):
            rows.append(
                {
                    "plant_id": number,
                    "species_id": key,
                    "valid_from": (begins + timedelta(days=30 * step)).isoformat(),
                    "valid_to": None if step else (begins + timedelta(days=30)).isoformat(),
                }
            )
    result = profile(tmp_path, contract(versioned=True), catalogue_rows(keys), rows)
    followed = result.document["tables"][PLANT]["history"]["columns"]["species_id"]
    assert followed["initial"]["levels"] == published_keys(result)
    assert histogram(result) is None
    assert FOLLOWED_BY_HISTORY in said(result, CHILDREN)
    assert said(result, "key histogram of plant.species_id") == ""
    assert _withheld_whole(result)
