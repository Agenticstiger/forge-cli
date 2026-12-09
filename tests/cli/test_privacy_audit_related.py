# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid privacy-audit --related``: the exact match counts entities, not rows.

A gym keeps its ``members`` (the privacy unit) and their ``visits``, a child expose that names
``members`` in a relationship. One entity is one member with every visit that reaches it. The
exact match is then the share of synthetic entities equal to a training entity, on the
member's own columns and on the sorted visits.
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from fluid_build.cli import main
from fluid_build.profiler.audit import checks

pytest.importorskip("duckdb")
pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _few_synthetic_rows_are_enough(monkeypatch):
    monkeypatch.setattr(checks, "MIN_SYNTHETIC_ROWS", 1)


GYM = """\
fluidVersion: "0.7.7"
kind: DataProduct
id: gym.members
name: Gym
{privacy}
exposes:
  - exposeId: members
    kind: table
    binding: {{platform: local, format: csv, location: {{path: out/members.csv}}}}
    contract:
      schema:
        - {{name: id, type: integer}}
        - {{name: plan, type: string}}
  - exposeId: visits
    kind: table
    binding: {{platform: local, format: csv, location: {{path: out/visits.csv}}}}
    relationships:
      - name: visits_to_members
        to: members
        fromColumns: [member_id]
        toColumns: [id]
        cardinality: many_to_one
    contract:
      schema:
        - {{name: member_id, type: integer}}
        - {{name: activity, type: string}}
  - exposeId: lockers
    kind: table
    binding: {{platform: local, format: csv, location: {{path: out/lockers.csv}}}}
    contract:
      schema:
        - {{name: number, type: integer}}
  - exposeId: scans
    kind: table
    binding: {{platform: local, format: csv, location: {{path: out/scans.csv}}}}
    relationships:
      - name: scans_to_visits
        to: visits
        fromColumns: [visit_id]
        toColumns: [vid]
        cardinality: many_to_one
    contract:
      schema:
        - {{name: visit_id, type: integer}}
        - {{name: gate, type: string}}
"""

UNIT = "privacy:\n  unit: {expose: members}\n"
KEYED = "privacy:\n  unit: {expose: members, key: household}\n"
DOCUMENT = "members.privacy-audit.json"


def contract(privacy=UNIT):
    text = GYM.format(privacy=privacy)
    if "key:" in privacy:  # the unit's key is a column of the unit expose
        text = text.replace(
            "        - {name: id, type: integer}\n",
            "        - {name: id, type: integer}\n        - {name: household, type: string}\n",
        )
    return text


def write(path, header, rows):
    path.write_text(
        header + "\n" + "".join(",".join(map(str, row)) + "\n" for row in rows), encoding="utf-8"
    )


@pytest.fixture
def gym(tmp_path, monkeypatch):
    """Training: three members, m1 with two yoga visits. Synthetic: four members."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "contract.fluid.yaml").write_text(contract(), encoding="utf-8")
    head = "id,household,plan"
    write(tmp_path / "members.csv", head, [(1, "a", "gold"), (2, "b", "gold"), (3, "c", "basic")])
    write(
        tmp_path / "visits.csv",
        "member_id,activity",
        [(1, "yoga"), (1, "yoga"), (2, "spin")] + [(3, "yoga")],
    )
    write(
        tmp_path / "s_members.csv",
        head,
        [(1, "p", "gold"), (2, "q", "gold"), (3, "r", "basic"), (4, "s", "basic")],
    )
    write(
        tmp_path / "s_visits.csv",
        "member_id,activity",
        [(1, "yoga"), (1, "yoga"), (2, "yoga"), (3, "yoga"), (4, "spin")],
    )
    return tmp_path


def run(*extra, expose="members"):
    base = ["privacy-audit", "contract.fluid.yaml", "--source", "members.csv"]
    base += ["--synthetic", "s_members.csv", "--without-holdout"]
    if expose:
        base += ["--expose", expose]
    return main([*base, *extra])


RELATED = ["--related", "source:visits=visits.csv", "--related", "synthetic:visits=s_visits.csv"]


def entries(root, name=DOCUMENT):
    return {each["name"]: each for each in json.loads((root / name).read_text("utf-8"))}


def said(capsys):
    seen = capsys.readouterr()
    return " ".join((seen.out + seen.err).split())


# ---- the figure -----------------------------------------------------------------------------


def test_the_joined_figure_counts_entities_and_differs_from_the_unjoined_run(gym, capsys):
    # Unjoined, the unit table alone, row by row on id and plan: synthetic members 1, 2 and 3
    # equal training members 1, 2 and 3; member 4 is no training row. Three of four.
    assert run() == 2
    unjoined = entries(gym)["exact-match"]
    assert unjoined["value"] == "0.75"
    # Joined, an entity is a member with the sorted visits that reach it, and the join column
    # id is no part of it. Training entities: (gold, [yoga, yoga]), (gold, [spin]),
    # (basic, [yoga]). Synthetic entities: 1 is (gold, [yoga, yoga]) and 3 is (basic, [yoga]),
    # both training entities; 2 is (gold, [yoga]) and 4 is (basic, [spin]), which no training
    # member is. Two of four: the member rows alone said three of four.
    assert run(*RELATED) == 2
    joined = entries(gym)["exact-match"]
    assert joined["value"] == "0.5"
    assert joined["value"] != unjoined["value"]
    assert set(joined) == set(unjoined)  # every existing key stays
    assert joined["interval"]["method"] == "clopper-pearson"
    assert joined["verdict"] == "failed"
    out = said(capsys)
    assert "related tables are not part of the distance checks" in out
    assert "Related tables: visits" in out


def test_with_related_the_audited_expose_defaults_to_the_unit(gym):
    assert run(*RELATED, expose="") == 2
    assert entries(gym)["exact-match"]["value"] == "0.5"


def test_a_member_with_no_visit_is_an_entity_with_an_empty_set(gym):
    write(gym / "s_visits.csv", "member_id,activity", [(1, "yoga"), (1, "yoga")])
    run(*RELATED)
    # 1 matches (gold, [yoga, yoga]); 2, 3 and 4 have no visit and no training member has none
    assert entries(gym)["exact-match"]["value"] == "0.25"


def test_the_order_of_visits_does_not_matter(gym):
    write(
        gym / "visits.csv",
        "member_id,activity",
        [(2, "spin"), (3, "yoga"), (1, "yoga"), (1, "yoga")],
    )
    run(*RELATED)
    assert entries(gym)["exact-match"]["value"] == "0.5"


def test_without_related_and_without_a_key_the_run_is_what_it_was(gym, capsys):
    (gym / "contract.fluid.yaml").write_text(contract(""), encoding="utf-8")
    assert run() == 2
    plain = (gym / DOCUMENT).read_bytes()
    plain_out = said(capsys)
    (gym / "contract.fluid.yaml").write_text(contract(UNIT), encoding="utf-8")
    assert run() == 2
    assert (gym / DOCUMENT).read_bytes() == plain
    assert said(capsys) == plain_out
    assert "entities" not in plain_out


def test_a_unit_key_groups_the_unit_table_into_entities_without_related(gym, capsys):
    text = contract(KEYED).replace("        - {name: id, type: integer}\n", "")
    (gym / "contract.fluid.yaml").write_text(text, encoding="utf-8")
    write(
        gym / "members.csv",
        "id,household,plan",
        [(1, "h1", "gold"), (2, "h1", "gold"), (3, "h2", "basic")],
    )
    write(
        gym / "s_members.csv",
        "id,household,plan",
        [
            (9, "A", "gold"),
            (8, "B", "basic"),
            (7, "C", "gold"),
            (6, "C", "gold"),
            (5, "D", "basic"),
        ],
    )
    # row by row every one of the five synthetic rows is a training row; as entities
    # A (gold) is no training household (h1 holds two gold members), B, C and D match: 3 of 4
    assert run() == 2
    assert entries(gym)["exact-match"]["value"] == "0.75"
    assert "related tables are not part of the distance checks" in said(capsys)


def test_a_chain_of_relationships_reaches_the_unit(gym):
    write(
        gym / "visits.csv",
        "visit_id,member_id,activity".replace("visit_id,", "vid,"),
        [(100, 1, "yoga"), (101, 1, "yoga"), (102, 2, "spin"), (103, 3, "yoga")],
    )
    # visits now carries its own key vid; scans point at it
    text = contract().replace(
        "- {name: member_id, type: integer}\n        - {name: activity, type: string}",
        "- {name: vid, type: integer}\n        - {name: member_id, type: integer}\n"
        "        - {name: activity, type: string}",
    )
    (gym / "contract.fluid.yaml").write_text(text, encoding="utf-8")
    write(
        gym / "s_visits.csv",
        "vid,member_id,activity",
        [
            (200, 1, "yoga"),
            (201, 1, "yoga"),
            (202, 2, "yoga"),
            (203, 3, "yoga"),
            (204, 4, "spin"),
        ],
    )
    write(gym / "scans.csv", "visit_id,gate", [(100, "north"), (103, "south")])
    write(gym / "s_scans.csv", "visit_id,gate", [(200, "north"), (203, "south"), (204, "north")])
    run(*RELATED, "--related", "source:scans=scans.csv", "--related", "synthetic:scans=s_scans.csv")
    # 1: gold, yoga x2, one north scan -> training 1 has the same; 3: basic, yoga, south -> 3;
    # 2 (no scan) and 4 (a north scan on spin) match nobody
    assert entries(gym)["exact-match"]["value"] == "0.5"


# ---- refusals before any record is read ------------------------------------------------------


def refused(gym, capsys, event, *args, expose="members"):
    assert run(*args, expose=expose) == 1
    out = said(capsys)
    assert event in out
    assert not (gym / DOCUMENT).exists()
    return out


def test_related_without_a_unit_in_the_contract_is_refused(gym, capsys):
    (gym / "contract.fluid.yaml").write_text(contract(""), encoding="utf-8")
    out = refused(gym, capsys, "privacy_audit_related_no_unit", *RELATED)
    assert "nothing: no record was read" in out


def test_an_expose_not_related_to_the_unit_is_refused(gym, capsys):
    out = refused(
        gym,
        capsys,
        "privacy_audit_related_not_related",
        *RELATED,
        "--related",
        "source:lockers=lockers.csv",
        "--related",
        "synthetic:lockers=lockers.csv",
    )
    assert "lockers" in out and "nothing: no record was read" in out


def test_a_chain_missing_its_middle_expose_is_refused(gym, capsys):
    refused(
        gym,
        capsys,
        "privacy_audit_related_chain_incomplete",
        "--related",
        "source:scans=scans.csv",
        "--related",
        "synthetic:scans=s_scans.csv",
    )


def test_a_role_without_a_location_for_the_unit_is_refused(gym, capsys):
    # the audited expose is visits, so the unit's tables must come through --related
    out = refused(
        gym,
        capsys,
        "privacy_audit_related_unit_location_missing",
        "--related",
        "source:members=members.csv",
        expose="visits",
    )
    assert "synthetic" in out


def test_a_related_table_for_the_holdout_is_refused_whether_or_not_one_is_given(gym, capsys):
    out = refused(
        gym, capsys, "privacy_audit_related_role_unused", "--related", "holdout:visits=v.csv"
    )
    assert "holdout" in out


def test_a_holdout_is_read_by_row_and_asks_for_no_related_table(gym, capsys):
    write(gym / "h_members.csv", "id,household,plan", [(7, "x", "basic"), (8, "y", "gold")])
    argv = ["privacy-audit", "contract.fluid.yaml", "--source", "members.csv"]
    argv += ["--synthetic", "s_members.csv", "--holdout", "h_members.csv"]
    argv += ["--expose", "members", *RELATED]
    assert main(argv) == 2, said(capsys)  # the same entities as without a holdout: 2 of 4
    assert entries(gym)["exact-match"]["value"] == "0.5"


def test_the_same_role_and_expose_twice_is_refused(gym, capsys):
    refused(
        gym,
        capsys,
        "privacy_audit_related_repeated",
        *RELATED,
        "--related",
        "source:visits=visits.csv",
    )


def test_a_related_expose_missing_for_a_role_is_refused(gym, capsys):
    refused(
        gym,
        capsys,
        "privacy_audit_related_incomplete",
        "--related",
        "source:visits=visits.csv",
    )


def test_a_malformed_related_is_refused(gym, capsys):
    refused(gym, capsys, "privacy_audit_related_invalid", "--related", "visits=visits.csv")


def test_a_key_column_absent_from_a_table_is_refused_by_name_and_role(gym, capsys):
    write(gym / "s_visits.csv", "who,activity", [(1, "yoga")])
    out = refused(gym, capsys, "privacy_audit_related_key_column_absent", *RELATED)
    assert "'member_id'" in out and "synthetic" in out
    assert "yoga" not in out


def test_a_key_column_the_contract_does_not_declare_is_refused_before_reading(gym, capsys):
    (gym / "visits.csv").unlink()
    text = contract().replace("fromColumns: [member_id]", "fromColumns: [guest_id]")
    (gym / "contract.fluid.yaml").write_text(text, encoding="utf-8")
    out = refused(gym, capsys, "privacy_audit_related_key_column_absent", *RELATED)
    assert "guest_id" in out and "nothing: no record was read" in out


# ---- tables in a database ----------------------------------------------------------------------


def database(path, name, header, rows):
    con = sqlite3.connect(path)
    con.execute(f"CREATE TABLE {name} ({', '.join(f'{c} TEXT' for c in header)})")
    con.executemany(f"INSERT INTO {name} VALUES ({', '.join('?' * len(header))})", rows)
    con.commit()
    con.close()


def test_a_related_table_in_a_database_is_named_by_role_and_expose(gym):
    database(
        gym / "v.db",
        "v",
        ["member_id", "activity"],
        [(1, "yoga"), (1, "yoga"), (2, "spin"), (3, "yoga")],
    )
    database(
        gym / "s.db",
        "sv",
        ["member_id", "activity"],
        [(1, "yoga"), (1, "yoga"), (2, "yoga"), (3, "yoga"), (4, "spin")],
    )
    assert (
        run(
            "--related",
            f"source:visits=sqlite:///{gym}/v.db",
            "--related",
            f"synthetic:visits=sqlite:///{gym}/s.db",
            "--table",
            "source:visits=v",
            "--table",
            "synthetic:visits=sv",
        )
        == 2
    )
    assert entries(gym)["exact-match"]["value"] == "0.5"


def test_a_related_database_table_with_no_table_is_refused(gym, capsys):
    database(gym / "v.db", "v", ["member_id", "activity"], [(1, "yoga")])
    out = refused(
        gym,
        capsys,
        "privacy_audit_table_missing",
        "--related",
        f"source:visits=sqlite:///{gym}/v.db",
        "--related",
        "synthetic:visits=s_visits.csv",
    )
    assert "source:visits" in out


def test_a_table_for_a_related_file_is_refused(gym, capsys):
    refused(gym, capsys, "privacy_audit_table_unused", *RELATED, "--table", "source:visits=v")


def test_the_help_names_related():
    from fluid_build.cli import build_parser

    parser = build_parser()
    action = next(
        each
        for each in parser._actions
        if isinstance(getattr(each, "choices", None), dict) and "privacy-audit" in each.choices
    )
    text = " ".join(action.choices["privacy-audit"].format_help().split())
    assert "--related ROLE:EXPOSE=LOCATION" in text
    assert "ROLE:EXPOSE=NAME" in text
    assert "related tables are not part of the distance checks" in text


def test_a_unit_key_does_not_stop_the_audit_of_another_expose(gym, capsys):
    # the key groups the unit expose's rows; the visits table has none to group, so it is
    # audited by row as it always was
    (gym / "contract.fluid.yaml").write_text(contract(KEYED), encoding="utf-8")
    argv = ["privacy-audit", "contract.fluid.yaml", "--source", "visits.csv"]
    argv += ["--synthetic", "s_visits.csv", "--without-holdout", "--expose", "visits"]
    assert main(argv) in (0, 2, 3), said(capsys)
    assert "exact-match" in entries(gym, "visits.privacy-audit.json")
