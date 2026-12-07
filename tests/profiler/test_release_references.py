# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A private release that follows a foreign key into a public table: the keys, the table, the grade.

The garden is the one of ``tests/profiler/dp/_garden_data``: a lease names the plant it grows, and
the plant catalogue is public. A tracked key is counted over the keys the catalogue publishes, the
catalogue is written whole in the ``references`` section as the exact profile writes it, and the
release says that such a section is never graded P3. The engine's own reader is the oracle.
"""

from __future__ import annotations

import copy
import csv
import json
import logging
import re
from fractions import Fraction
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

import pytest
import yaml

from fluid_build.cli import main
from fluid_build.profiler import _stats, document
from fluid_build.profiler.dp import follow_references, release
from fluid_build.profiler.dp import follow_release as fr
from tests.profiler._fake_backend import FakeBackend
from tests.profiler.dp import _garden_data as garden
from tests.profiler.dp._garden_data import LEASE

pytestmark = pytest.mark.unit

pytest.importorskip("flux_stats.noise")

F = Fraction
#: The digests of the garden's releases before a release could publish a table whole.
PLAIN_DIGEST = "sha256:94cfe1a219203d2d58ce15bde020ea09ec2f0c668ca59109f9848092ffc7a28d"
PLAIN_WHOLE_DIGEST = "sha256:881cc55b3f0a461abcb541177d9b92dea85ef0487642fcf649e15f512a2f3180"
CATALOGUE = ("fern", "ivy", "moss", "sage", "thyme", "yarrow", "zinnia")
WHOLE_CATALOGUE = ("11", "12", "13", "14", "15", "16", "17")


def _held(keys: Sequence[str] = CATALOGUE) -> Dict[str, Sequence[Mapping[str, Optional[str]]]]:
    return garden.tables(keys[:4], garden.plants(keys))


def _plan(keys: Sequence[str] = CATALOGUE, **asks: Any) -> fr.FollowReleasePlan:
    return garden.follow_plan(garden.request(history={}), held=_held(keys), **asks)


def _loaded(drawn: fr.FollowRelease) -> Any:
    from flux_stats.profile import load_profile_text

    loaded, _ = load_profile_text(drawn.canonical.decode("utf-8"))
    return loaded


def _say(plan: fr.FollowReleasePlan, name: str = "plant_id") -> str:
    return dict(plan.not_released).get(f"history of {LEASE}.{name}", "")


# ---- the tracked key ----------------------------------------------------------------------------


def test_a_tracked_key_has_the_catalogues_keys_as_its_levels_with_noisy_cells():
    drawn, _ = garden.draw(_plan(), _held())
    tracked = garden.history_of(drawn)["columns"]["plant_id"]
    levels = sorted(CATALOGUE)
    assert tracked["initial"]["levels"] == levels
    assert tracked["transitions"]["levels"] == levels
    assert tracked["transitions"]["groupBy"] == "plant_id"
    assert [group["group"] for group in tracked["transitions"]["groups"]] == levels
    assert all(
        len(group["noisyCounts"]) == len(levels) for group in tracked["transitions"]["groups"]
    )
    for member in (tracked["initial"], tracked["transitions"]):
        assert (
            member["disclosure"] == "noisy" and member["noise"]["mechanism"] == "discreteGaussian"
        )
        assert all(group["status"] == "F" for group in member["groups"])
    assert set(garden.history_of(drawn)["columns"]) == {"bed", "plant_id"}
    assert garden.history_of(drawn)["reasons"]["levels"] == ["bed", "plant_id", "several"]


def test_the_key_adds_its_parts_and_the_shares_still_add_to_the_budget():
    plain = garden.follow_plan(garden.request(history={}), read_reference=None)
    plan = _plan()
    base, _ = garden.draw(plain, _held())
    drawn, _ = garden.draw(plan, _held())
    # its initial and its transitions, and the reasons a second tracked column brings
    assert len(drawn.tables) == len(base.tables) + 3
    assert drawn.share == release.split_budget(plan.rho, plan.selects, len(drawn.tables))[1]
    assert sum((F(each.share) for each in drawn.tables), F(0)) <= plan.rho
    assert len({each.label for each in drawn.tables}) == len(drawn.tables)
    assert len({each.share for each in drawn.tables}) == 1


def test_the_key_is_matched_to_its_level_as_the_exact_profile_spells_it():
    keys = WHOLE_CATALOGUE
    contract = garden.contract(key_type="INT")
    asked = garden.request(history={}, key_domain="number")
    held = garden.tables(garden.WHOLE_KEYS, garden.plants(keys))
    plan = garden.follow_plan(asked, contract_=contract, held=held)
    drawn, _ = garden.draw(plan, held)
    tracked = garden.history_of(drawn)["columns"]["plant_id"]
    assert tracked["initial"]["levels"] == sorted(keys)
    assert drawn.document["references"]["plant"]["rows"][0][0] == "11"
    assert _loaded(drawn).references["plant"] is not None


def test_a_value_that_is_no_published_key_refuses_naming_a_column_and_a_row_only():
    held = _held()
    rows = [dict(row) for row in held[LEASE]]
    rows[3]["plant_id"] = "nettle"
    held = {**held, LEASE: rows}
    plan = garden.follow_plan(garden.request(history={}), held=held)
    with pytest.raises(release.ReleaseRefused) as refused:
        garden.draw(plan, held)
    text = str(refused.value)
    assert "plant_id" in text and "row" in text and "nettle" not in text


def test_a_whole_number_that_is_no_published_key_refuses_without_naming_it():
    contract = garden.contract(key_type="INT")
    held = garden.tables(garden.WHOLE_KEYS, garden.plants(WHOLE_CATALOGUE))
    rows = [dict(row) for row in held[LEASE]]
    rows[0]["plant_id"] = "9876"
    held = {**held, LEASE: rows}
    plan = garden.follow_plan(
        garden.request(history={}, key_domain="number"), contract_=contract, held=held
    )
    with pytest.raises(release.ReleaseRefused) as refused:
        garden.draw(plan, held)
    assert "plant_id" in str(refused.value) and "9876" not in str(refused.value)


# ---- the catalogue ------------------------------------------------------------------------------


def _exact(
    tmp_path: Path, contract: Mapping[str, Any], held: Mapping[str, Any], ints: Sequence[str]
):
    from fluid_build.profiler.runner import ExposeSource, profile_exposes
    from tests.profiler import _library as library

    def typed(rows: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
        return [
            {
                name: (int(value) if name in ints and value is not None else value)
                for name, value in row.items()
            }
            for row in rows
        ]

    return profile_exposes(
        dict(contract),
        [
            ExposeSource(table, library.write(tmp_path / f"{table}.ndjson", typed(held[table])))
            for table in ("plot", LEASE, "plant")
        ],
        backend=_stats.load_backend(),
    )


def test_the_references_hold_the_catalogue_exactly_as_the_exact_profile_writes_it(tmp_path):
    exact = _exact(tmp_path, garden.CONTRACT, _held(), ("lease_no", "plot_id"))
    drawn, _ = garden.draw(_plan(), _held())
    assert drawn.document["references"] == exact.document["references"]
    assert list(drawn.document["references"]) == ["plant"]
    assert drawn.document["disclosureRules"]["public"] == {}
    assert drawn.document["disclosureRules"]["noisy"] == {}
    rows = drawn.document["references"]["plant"]["rows"]
    assert [row[0] for row in rows] == sorted(CATALOGUE)
    loaded = _loaded(drawn)
    assert set(loaded.references) == {"plant"}
    FakeBackend().check_document(drawn.canonical.decode("utf-8"))


def test_whole_number_keys_are_written_as_the_exact_profile_writes_them(tmp_path):
    contract = garden.contract(key_type="INT")
    held = garden.tables(garden.WHOLE_KEYS, garden.plants(WHOLE_CATALOGUE))
    exact = _exact(tmp_path, contract, held, ("lease_no", "plot_id", "plant_id"))
    plan = garden.follow_plan(
        garden.request(history={}, key_domain="number"), contract_=contract, held=held
    )
    drawn, _ = garden.draw(plan, held)
    assert drawn.document["references"] == exact.document["references"]


def test_the_document_names_a_format_that_holds_references():
    drawn, _ = garden.draw(_plan(), _held())
    assert drawn.document["_schemaURL"] in (
        document.SCHEMA_URL_1_3_0,
        document.SCHEMA_URL_1_4_0,
        document.SCHEMA_URL_1_5_0,
    )
    assert fr._format_of({}, [], references=True) == document.SCHEMA_URL_1_4_0


def test_the_catalogue_is_read_only_for_the_table_a_tracked_key_may_follow():
    asked: List[str] = []
    garden.follow_plan(
        garden.request(history={"columns": ["bed"]}),
        read_reference=garden.reader(_held(), asked=asked),
    )
    assert asked == []
    garden.follow_plan(
        garden.request(history={}), read_reference=garden.reader(_held(), asked=asked)
    )
    assert asked == ["plant"]


# ---- the release it was -------------------------------------------------------------------------


def test_a_world_with_no_public_table_writes_the_bytes_it_wrote():
    plan = garden.follow_plan(
        garden.request(history={}, grows=False),
        contract_=garden.contract(plant_policy={}),
        held=_held(),
    )
    drawn, _ = garden.draw(plan, _held())
    assert drawn.digest == PLAIN_DIGEST
    assert "references" not in drawn.document and "public" not in drawn.document["disclosureRules"]


def test_a_public_table_no_tracked_key_follows_writes_the_bytes_it_wrote():
    plan = garden.follow_plan(
        garden.request(history={"columns": ["bed"]}, grows=False), held=_held()
    )
    drawn, _ = garden.draw(plan, _held())
    assert drawn.digest == PLAIN_DIGEST
    assert "references" not in drawn.document


def test_whole_number_keys_of_a_table_that_is_not_public_write_the_bytes_they_wrote():
    held = garden.tables(garden.WHOLE_KEYS, garden.plants(WHOLE_CATALOGUE))
    plan = garden.follow_plan(
        garden.request(history={}, key_domain="number", grows=False),
        contract_=garden.contract(key_type="INT", plant_policy={}),
        held=held,
    )
    drawn, _ = garden.draw(plan, held)
    assert drawn.digest == PLAIN_WHOLE_DIGEST


# ---- what is left out, by name ------------------------------------------------------------------


def test_a_key_into_a_public_table_the_unit_reaches_is_left_out_with_a_note_naming_both():
    contract = garden.contract(plant_policy={}, plot_policy={"classification": "Public"})
    asked = garden.request(history={})
    asked["relationships"].append(
        {
            "parent": {"table": "plot", "columns": ["plot_id"]},
            "child": {"table": LEASE, "columns": ["plot_id"]},
            "statistics": ["marginalHistogram/1"],
        }
    )
    plan = garden.follow_plan(asked, contract_=contract, held=_held())
    said = _say(plan, "plot_id")
    assert "plot" in said and "reaches" in said and "fixed" in said
    assert not any(ch.isdigit() for ch in said)
    drawn, _ = garden.draw(plan, _held())
    assert "references" not in drawn.document
    assert "plot_id" not in garden.history_of(drawn)["columns"]


def test_a_key_into_a_table_the_exact_profile_leaves_out_gets_the_reason_it_gives(tmp_path):
    big = [{"plant_id": f"p{n:03d}", "common_name": f"plant {n}"} for n in range(70)]
    held = {**_held(), "plant": big}
    exact = _exact(tmp_path, garden.CONTRACT, held, ("lease_no", "plot_id"))
    reason = dict(exact.not_measured)[f"history of {LEASE}.plant_id"]
    plan = garden.follow_plan(garden.request(history={}), held=held)
    assert _say(plan) == reason
    assert "more rows" in reason
    drawn, _ = garden.draw(plan, _held())
    assert "references" not in drawn.document
    assert "plant_id" not in garden.history_of(drawn)["columns"]


def test_a_table_whose_rows_are_not_read_is_named_and_the_key_is_left_out():
    plan = garden.follow_plan(
        garden.request(history={}), read_reference=garden.reader(_held(), only=())
    )
    said = _say(plan)
    assert "plant" in said and "--source" in said
    drawn, _ = garden.draw(plan, _held())
    assert "references" not in drawn.document


def test_a_catalogue_with_two_keys_is_published_and_its_key_left_out_with_the_exact_reason():
    keys = CATALOGUE[:2]
    held = {**_held(), "plant": garden.plants(keys)}
    plan = garden.follow_plan(garden.request(history={}), held=held)
    assert "fewer than three" in _say(plan)


# ---- the grade ----------------------------------------------------------------------------------


def test_the_record_states_the_tables_and_the_grade_and_a_changed_statement_is_refused():
    plan = _plan()
    drawn, _ = garden.draw(plan, _held())
    record = fr.build_follow_record(
        plan, drawn, garden.SEED, request_bytes=b"r", contract_digest=None
    )
    assert record.options["referenceTables"] == "plant"
    assert "below P3" in str(record.options["grade"])
    assert str(record.options["referenceRows"]).startswith("sha256:")
    assert "fern" not in json.dumps(dict(record.options))
    assert fr.check_follow_record(plan, record) == {}
    for key, value in (
        ("grade", "graded P3"),
        ("referenceTables", "plant,plot"),
        ("referenceRows", "sha256:" + "0" * 64),
    ):
        changed = dict(record.options, **{key: value})
        with pytest.raises(release.ReleaseRefused) as refused:
            fr.check_follow_record(plan, replace_options(record, changed))
        assert refused.value.event == "profile_release_record_mismatch"
    left = {k: v for k, v in record.options.items() if not k.startswith(("reference", "grade"))}
    with pytest.raises(release.ReleaseRefused):
        fr.check_follow_record(plan, replace_options(record, left))


def replace_options(record: Any, options: Mapping[str, Any]) -> Any:
    from dataclasses import replace

    return replace(record, options=options)


def test_a_release_with_no_references_states_none_of_it():
    plan = garden.follow_plan(garden.request(history={"columns": ["bed"]}), held=_held())
    drawn, _ = garden.draw(plan, _held())
    record = fr.build_follow_record(
        plan, drawn, garden.SEED, request_bytes=b"r", contract_digest=None
    )
    assert dict(record.options) == {}


def test_the_rederivation_of_the_plan_draws_the_same_bytes_again():
    plan = _plan()
    drawn, rows = garden.draw(plan, _held())
    again = fr.draw_follow(
        plan, rows, garden.SEED, FakeBackend(), cliques={}, producer=garden.PRODUCER
    )
    assert again.canonical == drawn.canonical and again.digest == drawn.digest


# ---- the command line ---------------------------------------------------------------------------


def _write_csv(
    path: Path, names: Sequence[str], rows: Sequence[Mapping[str, Optional[str]]]
) -> None:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(names)
        for row in rows:
            writer.writerow(["" if row[name] is None else row[name] for name in names])


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "garden.fluid.yaml").write_text(
        yaml.safe_dump(garden.CONTRACT, sort_keys=False), encoding="utf-8"
    )
    (tmp_path / "garden.profile-request.yml").write_text(
        yaml.safe_dump(garden.request(history={}), sort_keys=False), encoding="utf-8"
    )
    held = _held()
    _write_csv(tmp_path / "plot.csv", garden.PLOT_COLUMNS, held["plot"])
    _write_csv(tmp_path / "lease.csv", garden.LEASE_COLUMNS, held[LEASE])
    _write_csv(tmp_path / "plant.csv", garden.PLANT_COLUMNS, held["plant"])
    backend = FakeBackend()
    monkeypatch.setattr(_stats, "load_backend", lambda: backend)
    return tmp_path


def _argv(*more: str, plant: bool = True) -> List[str]:
    return [
        "profile",
        "garden.fluid.yaml",
        "--request",
        "garden.profile-request.yml",
        "--source",
        "plot=plot.csv",
        "--source",
        "lease=lease.csv",
        *(["--source", "plant=plant.csv"] if plant else []),
        "--privacy-unit",
        "plot",
        "--follow",
        garden.FOLLOW,
        "--rho",
        "1",
        "--release-record",
        "rec.json",
        *more,
    ]


def test_the_report_names_the_tables_and_the_grade_and_prints_no_count_or_row(
    workspace, capsys, caplog
):
    caplog.set_level(logging.DEBUG)
    assert main(_argv()) == 0
    seen = capsys.readouterr()
    text = seen.out + seen.err + caplog.text
    flat = " ".join(text.split())
    assert "references" in flat and "below P3" in flat
    assert "tables published whole: plant" in flat
    assert "rows are written whole in the references section" in flat
    for place in {str(workspace), str(workspace.resolve())}:
        text = text.replace(place, "<workspace>")
    shown = set(re.findall(r"(?<![\w.])\d+(?![\w.])", text))
    assert not shown & {"7", "8"}  # the catalogue's keys and the leases' versions
    for key in CATALOGUE + ("plant 0", "plant 6"):
        assert key not in text
    written = json.loads((workspace / "plot.profile.json").read_text(encoding="utf-8"))
    assert [row[0] for row in written["references"]["plant"]["rows"]] == sorted(CATALOGUE)
    record_text = (workspace / "rec.json").read_text(encoding="utf-8")
    record = json.loads(record_text)
    assert record["options"]["referenceTables"] == "plant"
    assert "below P3" in record["options"]["grade"]
    for key in CATALOGUE:
        assert key not in record_text


def test_help_no_longer_says_every_release_is_graded_p3():
    from fluid_build.cli import _profile_release

    flat = " ".join(_profile_release.HELP.split())
    assert "references section" in flat and "below P3" in flat
    assert "which flux-engine grades P3." not in flat


def test_rederive_draws_the_same_profile_with_the_catalogue_and_refuses_a_changed_statement(
    workspace, capsys
):
    assert main(_argv()) == 0
    capsys.readouterr()
    first = (workspace / "plot.profile.json").read_bytes()
    (workspace / "plot.profile.json").unlink()
    again = [
        "profile",
        "garden.fluid.yaml",
        "--request",
        "garden.profile-request.yml",
        "--source",
        "plot=plot.csv",
        "--source",
        "lease=lease.csv",
        "--source",
        "plant=plant.csv",
        "--release-record",
        "rec.json",
        "--rederive",
    ]
    assert main(again) == 0
    assert (workspace / "plot.profile.json").read_bytes() == first
    capsys.readouterr()
    record = json.loads((workspace / "rec.json").read_text(encoding="utf-8"))
    record["options"]["grade"] = "graded P3"
    (workspace / "rec.json").write_text(json.dumps(record), encoding="utf-8")
    (workspace / "plot.profile.json").unlink()
    assert main(again) != 0
    assert not (workspace / "plot.profile.json").exists()
    seen = capsys.readouterr()
    assert "profile_release_record_mismatch" in seen.out + seen.err


def test_a_release_without_the_catalogue_source_is_refused_naming_it_before_any_read(
    workspace, capsys, monkeypatch
):
    # the request counts the leases per plant, so the catalogue is a table the release reads
    reads = _spy_reads(monkeypatch)
    assert main(_argv(plant=False)) == 1
    seen = capsys.readouterr()
    flat = " ".join((seen.out + seen.err).split())
    assert "profile_source_missing" in flat and "--source plant=" in flat
    assert reads == []
    assert not (workspace / "plot.profile.json").exists()


def _spy_reads(monkeypatch) -> List[str]:
    from fluid_build.profiler import sources

    seen: List[str] = []
    real = sources.read_columns

    def spy(source: str, columns: Sequence[str], **more: Any) -> Any:
        seen.append(source)
        return real(source, columns, **more)

    monkeypatch.setattr(sources, "read_columns", spy)
    return seen


def test_an_out_equal_to_the_catalogue_source_is_refused_before_anything_is_read(
    workspace, capsys, monkeypatch
):
    before = (workspace / "plant.csv").read_bytes()
    seen = _spy_reads(monkeypatch)
    assert main(_argv("--out", "plant.csv")) != 0
    assert seen == []
    assert (workspace / "plant.csv").read_bytes() == before
    assert not (workspace / "rec.json").exists()


def test_a_release_that_is_refused_before_the_read_reads_no_catalogue(
    workspace, capsys, monkeypatch
):
    seen = _spy_reads(monkeypatch)
    (workspace / "rec.json").write_text("{}", encoding="utf-8")  # a record must not exist
    assert main(_argv()) != 0
    assert seen == []


# ---- a table that holds the unit's keys, the request's asks and the cap ------------------------


def _with_tables(*more: Mapping[str, Any], plant_relationships: Sequence[Any] = ()) -> Dict:
    """The garden contract with *more* exposes, and the catalogue declaring *plant_relationships*."""
    built = copy.deepcopy(garden.CONTRACT)
    plant = next(each for each in built["exposes"] if each["exposeId"] == "plant")
    if plant_relationships:
        plant["contract"]["schema"].append({"name": "owner_plot", "type": "INT"})
        plant["semantics"] = {"relationships": list(plant_relationships)}
    built["exposes"].extend(copy.deepcopy(list(more)))
    return built


def _to(name: str, table: str, column: str, key: str) -> Dict[str, Any]:
    return {
        "name": name,
        "to": table,
        "fromColumns": [column],
        "toColumns": [key],
        "cardinality": "many_to_one",
    }


def _owned(keys: Sequence[str] = CATALOGUE) -> List[Dict[str, Optional[str]]]:
    return [dict(row, owner_plot="1") for row in garden.plants(keys)]


def test_a_public_table_that_declares_a_relationship_into_the_unit_is_not_published():
    contract = _with_tables(plant_relationships=[_to("kept_on", "plot", "owner_plot", "plot_id")])
    held = {**_held(), "plant": _owned()}
    asked: List[str] = []
    plan = garden.follow_plan(
        garden.request(history={}),
        contract_=contract,
        read_reference=garden.reader(held, asked=asked),
    )
    said = _say(plan)
    assert "plant" in said and "plot" in said and "reaches" in said
    assert asked == []  # the catalogue's rows, which hold the unit's keys, are never read for it
    drawn, _ = garden.draw(plan, held)
    assert "references" not in drawn.document
    assert "plant_id" not in garden.history_of(drawn)["columns"]


def test_a_public_table_that_leads_into_the_unit_through_another_is_not_published():
    shed = {
        "exposeId": "shed",
        "kind": "table",
        "binding": {"platform": "local", "format": "parquet", "location": {"path": "./shed"}},
        "policy": {"classification": "Public"},
        "contract": {
            "schema": [
                {"name": "shed_id", "type": "INT", "required": True},
                {"name": "plot_id", "type": "INT", "required": True},
            ]
        },
        "semantics": {"relationships": [_to("stands_on", "plot", "plot_id", "plot_id")]},
    }
    contract = _with_tables(
        shed, plant_relationships=[_to("kept_in", "shed", "owner_plot", "shed_id")]
    )
    held = {**_held(), "plant": _owned(), "shed": [{"shed_id": "1", "plot_id": "1"}]}
    asked: List[str] = []
    plan = garden.follow_plan(
        garden.request(history={}),
        contract_=contract,
        read_reference=garden.reader(held, asked=asked),
    )
    said = _say(plan)
    assert "plant" in said and "plot" in said
    assert asked == []
    drawn, _ = garden.draw(plan, held)
    assert "references" not in drawn.document


def test_a_relationship_the_request_does_not_count_is_not_followed():
    asked: List[str] = []
    plan = garden.follow_plan(
        garden.request(history={}, grows=False),
        read_reference=garden.reader(_held(), asked=asked),
    )
    assert asked == []
    assert plan.reference_candidates == ()
    drawn, _ = garden.draw(plan, _held())
    assert "references" not in drawn.document
    assert drawn.digest == PLAIN_DIGEST


def test_a_key_that_keys_two_relationships_is_left_out_as_the_exact_profile_leaves_it(tmp_path):
    plant2 = {
        "exposeId": "plant2",
        "kind": "table",
        "binding": {"platform": "local", "format": "parquet", "location": {"path": "./plant2"}},
        "contract": {"schema": [{"name": "plant_id", "type": "STRING", "required": True}]},
    }
    contract = _with_tables(plant2)
    lease = next(each for each in contract["exposes"] if each["exposeId"] == LEASE)
    lease["semantics"]["relationships"].append(_to("grows_too", "plant2", "plant_id", "plant_id"))
    request = garden.request(history={})
    request["tables"]["plant2"] = {"columns": {"plant_id": {"domain": "category"}}}
    request["relationships"].append(
        {
            "parent": {"table": "plant2", "columns": ["plant_id"]},
            "child": {"table": LEASE, "columns": ["plant_id"]},
            "statistics": ["marginalHistogram/1"],
        }
    )
    held = {**_held(), "plant2": [{"plant_id": key} for key in CATALOGUE]}
    plan = garden.follow_plan(request, contract_=contract, held=held)
    assert _say(plan) == "it is the key of more than one relationship"
    drawn, _ = garden.draw(plan, held)
    assert "references" not in drawn.document
    assert "plant_id" not in garden.history_of(drawn)["columns"]


def _enum_keyed() -> Dict[str, Any]:
    """The garden whose key is typed by its enum levels, in the lease and in the catalogue."""
    levels = "enum(" + ",".join(f"'{key}'" for key in garden.TEXT_KEYS) + ")"
    return garden.contract(
        key_type=f'"{levels}"',  # quoted: the lease's YAML takes the type as written
        plant_schema=[
            {"name": "plant_id", "type": levels, "required": True},
            {"name": "common_name", "type": "STRING", "required": True},
        ],
    )


def test_an_enum_key_whose_relationship_is_not_counted_keeps_its_levels_and_every_byte():
    contract = _enum_keyed()
    asked = garden.request(history={}, grows=False)
    plain = garden.follow_plan(asked, contract_=contract, read_reference=None)
    reads: List[str] = []
    plan = garden.follow_plan(
        asked, contract_=contract, read_reference=garden.reader(_held(), asked=reads)
    )
    assert reads == [] and _say(plan) == ""
    base, _ = garden.draw(plain, _held())
    drawn, _ = garden.draw(plan, _held())
    assert drawn.digest == base.digest
    tracked = garden.history_of(drawn)["columns"]["plant_id"]
    assert tracked["initial"]["levels"] == sorted(garden.TEXT_KEYS)


def test_an_enum_key_into_a_catalogue_that_is_not_read_moves_no_share():
    contract = _enum_keyed()
    plain = garden.follow_plan(garden.request(history={}), contract_=contract, read_reference=None)
    plan = garden.follow_plan(
        garden.request(history={}),
        contract_=contract,
        read_reference=garden.reader(_held(), only=()),
    )
    assert "--source" in _say(plan)
    base, _ = garden.draw(plain, _held())
    drawn, _ = garden.draw(plan, _held())
    assert [each.share for each in drawn.tables] == [each.share for each in base.tables]
    assert drawn.digest == base.digest


def _capped(monkeypatch, cells: int) -> None:
    from fluid_build.profiler.dp import selection

    monkeypatch.setattr(selection, "MOST_RELEASE_CELLS", cells)


#: The cells of the garden's release with every part but the key's own and the reasons: the core
#: of the history, its ``bed`` and the fixed parts.
_WITHOUT_THE_KEY = 249


def test_a_key_the_cap_leaves_out_publishes_no_table_and_states_no_grade(monkeypatch):
    _capped(monkeypatch, _WITHOUT_THE_KEY)
    contract = garden.contract(key_type="INT")
    held = garden.tables(garden.WHOLE_KEYS, garden.plants(WHOLE_CATALOGUE))
    plan = garden.follow_plan(
        garden.request(history={}, key_domain="number"), contract_=contract, held=held
    )
    assert plan.references  # the plan follows the key until the cap leaves it out
    drawn, _ = garden.draw(plan, held)
    assert any(label.endswith("initial/plant_id") for label, _ in drawn.left_out)
    assert "references" not in drawn.document
    assert "public" not in drawn.document["disclosureRules"]
    assert drawn.document["tables"][LEASE]["columns"]["plant_id"]["domain"] == "number"
    record = fr.build_follow_record(
        plan, drawn, garden.SEED, request_bytes=b"r", contract_digest=None
    )
    assert dict(record.options) == {}
    assert fr.check_follow_record(plan, record) == {}
    assert follow_references.report_lines(drawn.plan.references) == []


def test_strict_refuses_a_part_the_cap_leaves_out_of_the_plan_the_catalogue_makes(
    workspace, capsys, monkeypatch
):
    _capped(monkeypatch, _WITHOUT_THE_KEY)
    assert main(_argv("--strict")) == 1
    seen = capsys.readouterr()
    flat = " ".join((seen.out + seen.err).split())
    assert "plant_id" in flat
    assert not (workspace / "plot.profile.json").exists()
    assert not (workspace / "rec.json").exists()


def test_a_rederivation_not_given_the_catalogue_names_it_and_its_source():
    plan = _plan()
    drawn, _ = garden.draw(plan, _held())
    record = fr.build_follow_record(
        plan, drawn, garden.SEED, request_bytes=b"r", contract_digest=None
    )
    again = garden.follow_plan(
        garden.request(history={}), read_reference=garden.reader(_held(), only=())
    )
    with pytest.raises(release.ReleaseRefused) as refused:
        fr.check_follow_record(again, record)
    assert refused.value.event == "profile_release_record_mismatch"
    assert "plant" in str(refused.value) and "--source" in refused.value.context["next"]


def test_a_value_that_is_no_published_key_says_to_fix_the_records_or_the_catalogue():
    held = _held()
    rows = [dict(row) for row in held[LEASE]]
    rows[3]["plant_id"] = "nettle"
    held = {**held, LEASE: rows}
    plan = garden.follow_plan(garden.request(history={}), held=held)
    with pytest.raises(release.ReleaseRefused) as refused:
        garden.draw(plan, held)
    hint = refused.value.context["next"]
    assert "plant" in hint and "keys" in hint and "enum levels" not in hint


def test_a_catalogue_a_composite_key_references_is_left_out_with_the_exact_reason(tmp_path):
    contract = copy.deepcopy(garden.CONTRACT)
    lease = next(each for each in contract["exposes"] if each["exposeId"] == LEASE)
    lease["semantics"]["relationships"].append(
        {
            "name": "sown_as",
            "to": "plant",
            "fromColumns": ["plant_id", "bed"],
            "toColumns": ["plant_id", "common_name"],
            "cardinality": "many_to_one",
        }
    )
    asked = garden.request(history={})
    asked["tables"]["plant"]["columns"]["common_name"] = {"domain": "category"}
    asked["relationships"].append(
        {
            "parent": {"table": "plant", "columns": ["plant_id", "common_name"]},
            "child": {"table": LEASE, "columns": ["plant_id", "bed"]},
            "statistics": ["marginalHistogram/1"],
        }
    )
    exact = _exact(tmp_path, contract, _held(), ("lease_no", "plot_id"))
    assert "references" not in exact.document
    plan = garden.follow_plan(asked, contract_=contract, held=_held())
    assert plan.references == {}
    assert "more than one column" in _say(plan)


def _catalogue_of(contract: Mapping[str, Any]) -> Dict[str, Any]:
    found: Dict[str, Any] = next(
        each for each in contract["exposes"] if each["exposeId"] == "plant"
    )
    return found


def test_a_versioned_catalogue_reached_off_its_entity_is_not_followed_as_the_exact_profile(
    tmp_path,
):
    contract = copy.deepcopy(garden.CONTRACT)
    plant = _catalogue_of(contract)
    plant["contract"]["schema"] += [
        {"name": "plant_no", "type": "INT", "required": True},
        {"name": "valid_from", "type": "DATE", "required": True},
        {"name": "valid_to", "type": "DATE"},
    ]
    plant["semantics"] = {
        "entities": [{"name": "plant", "type": "natural", "expr": "plant_no"}],
        "dimensions": [
            {
                "name": "valid_from",
                "type": "time",
                "typeParams": {"validityParams": {"isStart": True}},
            },
            {
                "name": "valid_to",
                "type": "time",
                "typeParams": {"validityParams": {"isEnd": True, "chain": "nextStart"}},
            },
        ],
    }
    rows = [
        dict(row, plant_no=str(n + 1), valid_from="2020-01-01", valid_to=None)
        for n, row in enumerate(garden.plants(CATALOGUE))
    ]
    held = {**_held(), "plant": rows}
    exact = _exact(tmp_path, contract, held, ("lease_no", "plot_id", "plant_no"))
    assert "references" not in exact.document
    plan = garden.follow_plan(garden.request(history={}), contract_=contract, held=held)
    assert plan.references == {}
    assert plan.reference_candidates == ()


def test_a_key_read_in_another_domain_than_the_catalogues_is_not_followed(tmp_path):
    contract = copy.deepcopy(garden.CONTRACT)
    _catalogue_of(contract)["contract"]["schema"][0]["type"] = "INT"
    held = garden.tables(garden.WHOLE_KEYS, garden.plants(WHOLE_CATALOGUE))
    exact = _exact(tmp_path, contract, held, ("lease_no", "plot_id", "plant_id"))
    assert "references" not in exact.document
    asked = garden.request(history={})
    asked["tables"]["plant"]["columns"]["plant_id"]["domain"] = "number"
    plan = garden.follow_plan(asked, contract_=contract, held=held)
    assert plan.references == {}
    assert plan.reference_candidates == ()


def test_a_catalogue_that_declares_a_summary_of_the_units_rows_is_not_published():
    contract = copy.deepcopy(garden.CONTRACT)
    plant = _catalogue_of(contract)
    plant["contract"]["schema"].append({"name": "leases_grown", "type": "INT", "required": True})
    plant["contract"]["invariants"] = [
        {
            "id": "leases_grown_from_leases",
            "derive": "leases_grown",
            "aggregate": {"function": "count", "from": LEASE, "via": "grows"},
        }
    ]
    held = {**_held(), "plant": [dict(row, leases_grown="1") for row in garden.plants(CATALOGUE)]}
    asked: List[str] = []
    plan = garden.follow_plan(
        garden.request(history={}),
        contract_=contract,
        read_reference=garden.reader(held, asked=asked),
    )
    said = _say(plan)
    assert "plant" in said and LEASE in said and "reaches" in said
    assert asked == []
    drawn, _ = garden.draw(plan, held)
    assert "references" not in drawn.document


def test_a_contract_that_repeats_an_expose_id_is_refused_before_any_read():
    contract = copy.deepcopy(garden.CONTRACT)
    contract["exposes"].append(copy.deepcopy(_catalogue_of(contract)))
    asked: List[str] = []
    with pytest.raises(release.ReleaseRefused) as refused:
        garden.follow_plan(
            garden.request(history={}),
            contract_=contract,
            read_reference=garden.reader(_held(), asked=asked),
        )
    assert "plant" in str(refused.value) and asked == []


def test_a_catalogue_source_at_the_location_of_a_table_the_unit_reaches_is_refused(
    workspace, capsys, monkeypatch
):
    reads = _spy_reads(monkeypatch)
    argv = ["plant=lease.csv" if value == "plant=plant.csv" else value for value in _argv()]
    assert main(argv) == 1
    seen = capsys.readouterr()
    flat = " ".join((seen.out + seen.err).split())
    assert "profile_release_reference_source_shared" in flat and "plant" in flat
    assert reads == []
    assert not (workspace / "plot.profile.json").exists()


# ---- a ruled-out move beside a published catalogue ---------------------------------------------


def _sun_then_shade() -> Dict[str, Any]:
    """The garden contract, with a lifecycle that lets a bed go from sun to shade and no other way."""
    found = garden.contract()
    (lease,) = found["exposes"][1]["semantics"]["entities"]
    lease["lifecycle"] = {"transitions": [{"column": "bed", "from": "sun", "to": "shade"}]}
    return found


def test_a_catalogue_the_unit_does_not_reach_is_fixed_and_the_release_covers_what_it_published():
    plan = garden.follow_plan(garden.request(history={}), contract_=_sun_then_shade(), held=_held())
    drawn, _ = garden.draw(plan, _held())
    assert drawn.document["_schemaURL"] == document.SCHEMA_URL_1_6_0
    assert set(drawn.document["references"]) == {"plant"}
    privacy = drawn.document["privacy"]
    assert privacy["covers"] == "full" and "leavesOut" not in privacy
    entry = garden.history_of(drawn)["columns"]["bed"]
    assert entry["structural"] == [{"from": "shade", "to": "sun"}]
    assert "structural" not in garden.history_of(drawn)["columns"]["plant_id"]
    assert _loaded(drawn) is not None
    FakeBackend().check_document(drawn.canonical.decode("utf-8"))


def test_the_record_states_no_grade_below_p3_for_a_catalogue_the_cover_calls_fixed():
    plan = garden.follow_plan(garden.request(history={}), contract_=_sun_then_shade(), held=_held())
    drawn, _ = garden.draw(plan, _held())
    record = fr.build_follow_record(
        plan, drawn, garden.SEED, request_bytes=b"r", contract_digest=None
    )
    assert record.options["referenceTables"] == "plant"
    assert "grade" not in record.options
    assert fr.check_follow_record(plan, record) == {}
    with pytest.raises(release.ReleaseRefused):
        fr.check_follow_record(
            plan, replace_options(record, {**record.options, "grade": follow_references.BELOW_P3})
        )


def test_the_report_says_a_fixed_catalogue_keeps_nothing_from_p3_only_where_it_is_fixed():
    kept = follow_references.report_lines({"plant": {}}, below=False)
    assert kept and "below P3" not in " ".join(kept) and "fixed" in " ".join(kept)
    assert "below P3" in " ".join(follow_references.report_lines({"plant": {}}))


def test_a_release_the_cover_scan_cannot_classify_is_graded_below_p3_in_record_and_report(
    monkeypatch,
):
    from fluid_build.profiler.dp import cover

    monkeypatch.setattr(cover, "leaves_out", lambda found, reach: None)
    plan = garden.follow_plan(garden.request(history={}), contract_=_sun_then_shade(), held=_held())
    drawn, _ = garden.draw(plan, _held())
    assert drawn.document["_schemaURL"] != document.SCHEMA_URL_1_6_0
    assert fr.references_below_p3(plan) is False
    assert fr.references_below_p3(plan, drawn.document) is True
    record = fr.build_follow_record(
        plan, drawn, garden.SEED, request_bytes=b"r", contract_digest=None
    )
    assert record.options["grade"] == follow_references.BELOW_P3
    assert fr.check_follow_record(plan, record) == {}
    said = " ".join(
        follow_references.report_lines(
            plan.references, below=fr.references_below_p3(plan, drawn.document)
        )
    )
    assert "below P3" in said
