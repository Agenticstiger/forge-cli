# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid contract upgrade``: a contract of 0.7.7 becomes one of the newest preview, with each
part that an extension of Forge holds moved there, and nothing else of the text changed."""

from __future__ import annotations

import copy
import json
import os
import re
from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

from fluid_build import _forge_extensions as ext
from fluid_build._schema_versions import BUNDLED_VERSIONS
from fluid_build.cli import main
from fluid_build.cli.contract_upgrade import UpgradeRefused, plan_upgrade
from fluid_build.loader import compose_contract
from tests.build_runners.spark.test_local import batch_contract
from tests.build_runners.test_sink_changes import _contract as sink_contract
from tests.spark.conftest import CONTRACT as STREAM

pytestmark = [pytest.mark.unit, pytest.mark.own_version]

NEWEST = BUNDLED_VERSIONS[-1]
RULES = "io.github.agenticstiger.forge.data-rules"

CONTRACT = """\
# The loans of a library.
fluidVersion: "0.7.7"  # the version
kind: DataProduct
id: library.loans
name: Library loans
metadata:
  owner: {team: library}

exposes:
  - exposeId: loans   # one row per loan
    kind: table
    binding:
      platform: local
      format: csv
      location: {path: out/loans.csv}
    contract:
      schema:
        - name: loan_id
          type: integer
        - name: card
          type: string
          # how a card number looks
          identifierFormat:
            - prefixes: [LIB-]
              mask: "9999"
          description: the card
      # no loan ends before it starts
      invariants:
        - id: ends_after_start   # checked per row
          check: loan_id > 0
      dq:
        rules:
          - id: unique_loan
            type: uniqueness
            selector: loan_id
            severity: error
          # a loan id is positive
          - id: positive
            type: condition
            check: loan_id > 0
            severity: warn
"""

EXPECTED = f"""\
# The loans of a library.
fluidVersion: "{NEWEST}"  # the version
kind: DataProduct
id: library.loans
name: Library loans
metadata:
  owner: {{team: library}}

exposes:
  - exposeId: loans   # one row per loan
    kind: table
    binding:
      platform: local
      format: csv
      location: {{path: out/loans.csv}}
    contract:
      schema:
        - name: loan_id
          type: integer
        - name: card
          type: string
          description: the card
          extensions:
            {RULES}:
              # how a card number looks
              identifierFormat:
                - prefixes: [LIB-]
                  mask: "9999"
      dq:
        rules:
          - id: unique_loan
            type: uniqueness
            selector: loan_id
            severity: error
    extensions:
      {RULES}:
        # no loan ends before it starts
        invariants:
          - id: ends_after_start   # checked per row
            check: loan_id > 0
        conditions:
          # a loan id is positive
          - id: positive
            type: condition
            check: loan_id > 0
            severity: warn
"""


def _put(folder: Path, name: str, text: str) -> Path:
    path = folder / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    return path


def _run(*argv: str) -> int:
    return main(["contract", "upgrade", *argv])


@pytest.fixture
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _tree(folder: Path) -> Dict[str, bytes]:
    return {
        p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob("*") if p.is_file()
    }


# ── what the command does ─────────────────────────────────────────────────────


def test_without_write_it_shows_the_change_and_writes_nothing(
    folder: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _put(folder, "contract.fluid.yaml", CONTRACT)
    before = _tree(folder)

    assert _run("contract.fluid.yaml") == 0

    out, err = capsys.readouterr()
    assert _tree(folder) == before
    assert "--- contract.fluid.yaml" in out and f'+fluidVersion: "{NEWEST}"' in out
    here = f"/exposes/0/extensions/{RULES}"
    for moved in (
        f"/exposes/0/contract/invariants -> {here}/invariants",
        f"/exposes/0/contract/dq/rules/1 -> {here}/conditions/0",
        f"/exposes/0/contract/schema/1/identifierFormat -> "
        f"/exposes/0/contract/schema/1/extensions/{RULES}/identifierFormat",
    ):
        assert moved in err
    assert "--write" in err


def test_write_moves_each_part_and_keeps_every_other_byte(folder: Path) -> None:
    path = _put(folder, "contract.fluid.yaml", CONTRACT)
    os.chmod(path, 0o640)

    assert _run("contract.fluid.yaml", "--write") == 0

    assert path.read_text(encoding="utf-8") == EXPECTED
    assert path.stat().st_mode & 0o777 == 0o640
    assert sorted(_tree(folder)) == ["contract.fluid.yaml"], "no temporary file is left"


def test_a_second_run_changes_nothing(folder: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = _put(folder, "contract.fluid.yaml", CONTRACT)
    assert _run("contract.fluid.yaml", "--write") == 0
    first = path.read_bytes()
    capsys.readouterr()

    assert _run("contract.fluid.yaml", "--write") == 0

    assert path.read_bytes() == first
    assert f"already on fluidVersion {NEWEST}" in capsys.readouterr().err


def test_out_writes_that_file_alone(folder: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = _put(folder, "contract.fluid.yaml", CONTRACT)

    assert _run("contract.fluid.yaml", "--out", "new.fluid.yaml") == 0

    assert path.read_text(encoding="utf-8") == CONTRACT
    assert (folder / "new.fluid.yaml").read_text(encoding="utf-8") == EXPECTED
    assert sorted(_tree(folder)) == ["contract.fluid.yaml", "new.fluid.yaml"]
    # A file that is there is never written over.
    assert _run("contract.fluid.yaml", "--out", "new.fluid.yaml") == 1
    assert "already exists" in capsys.readouterr().err
    # The new file beside it does not stop the change of the contract itself.
    assert _run("contract.fluid.yaml", "--write") == 0


def test_the_version_is_the_newest_the_package_bundles() -> None:
    assert NEWEST.startswith("0.8.0"), "the table of extensions is written for 0.8.0"


@pytest.mark.parametrize("version", ["0.7.6", "0.7.4", "0.5.7"])
def test_an_older_contract_is_told_to_move_to_0_7_7_first(
    folder: Path, capsys: pytest.CaptureFixture[str], version: str
) -> None:
    _put(folder, "c.fluid.yaml", CONTRACT.replace('"0.7.7"', f'"{version}"'))
    before = _tree(folder)

    assert _run("c.fluid.yaml", "--write") == 1

    err = capsys.readouterr().err
    assert "fluidVersion: 0.7.7" in err and "fluid validate" in err
    assert _tree(folder) == before


@pytest.mark.parametrize(
    "line, said",
    [
        ('fluidVersion: "9.9.9"', "does not know"),
        ('fluidVersion: "0.8.0-preview.0"', "preview"),
        ("fluidversion: 0.7.7", "names no fluidVersion"),
    ],
)
def test_a_version_it_cannot_move_from_is_refused(
    folder: Path, capsys: pytest.CaptureFixture[str], line: str, said: str
) -> None:
    _put(folder, "c.fluid.yaml", CONTRACT.replace('fluidVersion: "0.7.7"', line))
    before = _tree(folder)

    assert _run("c.fluid.yaml", "--write") == 1

    assert said in capsys.readouterr().err
    assert _tree(folder) == before


def test_a_part_that_no_extension_can_take_is_named_and_nothing_is_written(
    folder: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A task runner of the contract, which no version reads, and the life cycles of two
    entities with one name."""
    runner = "orchestration: {engine: airflow, airflow: {taskRunner: {kind: bash}}}\n"
    twice = "{name: loan, type: natural, lifecycle: {activation: loan_id}}"
    text = CONTRACT.replace("kind: DataProduct\n", f"kind: DataProduct\n{runner}")
    text += f"    semantics:\n      entities: [{twice}, {twice}]\n"
    _put(folder, "c.fluid.yaml", text)
    before = _tree(folder)

    assert _run("c.fluid.yaml", "--write") == 1

    err = capsys.readouterr().err
    assert "/orchestration/airflow/taskRunner: a task runner is not read at the contract" in err
    assert "/exposes/0/semantics/entities/0/lifecycle" in err
    assert "/exposes/0/semantics/entities/1/lifecycle" in err
    assert "stays on fluidVersion 0.7.7" in err
    assert _tree(folder) == before


@pytest.mark.parametrize(
    "inside, said",
    [
        (
            "invariants: [{id: late, check: loan_id > 1}]",
            "/environments/prod/exposes/0/contract/invariants",
        ),
        (
            "dq: {rules: [{id: only, type: uniqueness, selector: loan_id, severity: error}]}",
            "/environments/prod/exposes/0/contract/dq/rules",
        ),
    ],
    ids=["a-part", "a-list-a-part-leaves"],
)
def test_the_environments_block_of_the_contract_keeps_it_on_0_7_7(
    folder: Path, capsys: pytest.CaptureFixture[str], inside: str, said: str
) -> None:
    block = f"environments:\n  prod:\n    exposes:\n      - exposeId: loans\n        contract:\n          {inside}\n"
    _put(folder, "c.fluid.yaml", CONTRACT + block)
    before = _tree(folder)

    assert _run("c.fluid.yaml", "--write") == 1

    assert said in capsys.readouterr().err
    assert _tree(folder) == before


def test_an_extension_of_forge_that_is_there_already_is_refused(
    folder: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """0.7.7 gives it no meaning, the new version does: nothing is done with it unasked."""
    text = CONTRACT.replace(
        "    kind: table\n",
        f"    kind: table\n    extensions:\n      {RULES}:\n        invariants: []\n",
    )
    _put(folder, "c.fluid.yaml", text)
    before = _tree(folder)

    assert _run("c.fluid.yaml", "--write") == 1

    assert f"/exposes/0/extensions/{RULES}" in capsys.readouterr().err
    assert _tree(folder) == before


def test_what_the_new_schema_refuses_is_not_written(
    folder: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _put(folder, "c.fluid.yaml", CONTRACT.replace("    kind: table\n", "    kind: nonsense\n"))
    before = _tree(folder)

    assert _run("c.fluid.yaml", "--write") == 1

    err = capsys.readouterr().err
    assert "kind" in err and "nonsense" in err
    assert _tree(folder) == before


# ── texts that cannot be spliced as they are ─────────────────────────────────


def test_a_flow_part_is_written_anew_without_a_false_word_about_comments(
    folder: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    text = CONTRACT.replace(
        "        - name: loan_id\n          type: integer\n",
        "        - {name: loan_id, type: integer, sharedAttribute: branch}  # the key\n",
    )
    path = _put(folder, "c.fluid.yaml", text)

    assert _run("c.fluid.yaml", "--write") == 0

    new = path.read_text(encoding="utf-8")
    err = capsys.readouterr().err
    assert "written anew" in err and "/exposes/0/contract/schema/0" in err
    assert "comments were not kept" not in err
    assert "# the key" in new and "# no loan ends before it starts" in new
    column = yaml.safe_load(new)["exposes"][0]["contract"]["schema"][0]
    assert column["extensions"][RULES] == {"sharedAttribute": "branch"}


def test_a_comment_that_a_part_written_anew_loses_is_named(
    folder: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    text = CONTRACT.replace(
        "        - name: loan_id\n          type: integer\n",
        "        - {name: loan_id,  # inside the braces\n"
        "           type: integer, sharedAttribute: branch}\n",
    )
    _put(folder, "c.fluid.yaml", text)

    assert _run("c.fluid.yaml", "--write") == 0

    err = capsys.readouterr().err
    assert "comments were not kept" in err and "# inside the braces" in err


def test_an_alias_of_a_part_keeps_its_meaning(folder: Path) -> None:
    text = CONTRACT.replace("          identifierFormat:\n", "          identifierFormat: &card\n")
    text = text.replace(
        "          description: the card\n",
        "          description: the card\n"
        "        - name: other_card\n"
        "          type: string\n"
        "          identifierFormat: *card\n",
    )
    path = _put(folder, "c.fluid.yaml", text)

    assert _run("c.fluid.yaml", "--write") == 0

    columns = yaml.safe_load(path.read_text(encoding="utf-8"))["exposes"][0]["contract"]["schema"]
    wanted = {"identifierFormat": [{"prefixes": ["LIB-"], "mask": "9999"}]}
    assert [c["extensions"][RULES] for c in columns[1:]] == [wanted, wanted]


@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
@pytest.mark.parametrize("bom", ["", "\ufeff"], ids=["plain", "bom"])
def test_line_ends_and_the_mark_of_the_file_stay(folder: Path, newline: str, bom: str) -> None:
    text = bom + CONTRACT.rstrip("\n").replace("\n", newline)
    path = _put(folder, "c.fluid.yaml", text)

    assert _run("c.fluid.yaml", "--write") == 0

    assert path.read_bytes() == (bom + EXPECTED.rstrip("\n").replace("\n", newline)).encode("utf-8")


def test_a_rule_list_that_empties_takes_its_header_and_keeps_its_comment(folder: Path) -> None:
    head = CONTRACT[: CONTRACT.index("      dq:\n")]
    text = head + (
        "      # about quality\n"
        "      dq:  # all of it\n"
        "        rules:\n"
        "          - id: positive\n"
        "            type: condition\n"
        "            check: loan_id > 0\n"
        "            severity: warn\n"
    )
    path = _put(folder, "c.fluid.yaml", text)

    assert _run("c.fluid.yaml", "--write") == 0

    new = path.read_text(encoding="utf-8")
    assert "# about quality" in new and "# all of it" in new
    assert "      dq:" not in new and "        rules:" not in new
    assert yaml.safe_load(new)["exposes"][0]["contract"].keys() == {"schema"}


def test_a_promise_of_rules_alone_is_refused_by_the_new_schema(
    folder: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without its rules nothing is left of ``contract``, which 0.8.0 does not take."""
    head = CONTRACT[: CONTRACT.index("    contract:\n")]
    text = head + "    contract:\n      invariants:\n        - {id: ends, check: loan_id > 0}\n"
    _put(folder, "c.fluid.yaml", text)
    before = _tree(folder)

    assert _run("c.fluid.yaml", "--write") == 1

    assert "schema or an openapiRef" in capsys.readouterr().err
    assert _tree(folder) == before


def test_life_cycle_and_fewest_children_move_by_the_name_of_their_entry(folder: Path) -> None:
    text = CONTRACT + (
        "    semantics:\n"
        "      entities:\n"
        "        - lifecycle:  # from when\n"
        "            activation: opened\n"
        "          name: loan\n"
        "          type: natural\n"
        "      relationships:\n"
        "        - name: branch\n"
        "          to: branches\n"
        "          fromColumns: [card]\n"
        "          toColumns: [card]\n"
        "          cardinality: many_to_one\n"
        "          minChildren: 1  # at least one\n"
    )
    path = _put(folder, "c.fluid.yaml", text)

    assert _run("c.fluid.yaml", "--write") == 0

    new = path.read_text(encoding="utf-8")
    assert "          name: loan\n          type: natural\n" in new
    assert "loan:  # from when\n" in new and "branch: 1  # at least one\n" in new
    held = yaml.safe_load(new)["exposes"][0]["extensions"][RULES]
    assert held["lifecycle"] == {"loan": {"activation": "opened"}}
    assert held["minChildren"] == {"branch": 1}


# ── other files of the contract ──────────────────────────────────────────────


def test_a_part_in_an_overlay_moves_there(folder: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _put(folder, "c.fluid.yaml", CONTRACT)
    overlay = _put(
        folder,
        "overlays/prod.yaml",
        "# production\n"
        "exposes:\n"
        "  - exposeId: loans\n"
        "    contract:\n"
        "      invariants:  # stricter\n"
        "        - id: ends_after_start\n"
        "          check: loan_id > 10\n",
    )

    assert _run("c.fluid.yaml", "--write") == 0

    assert "overlays/prod.yaml" in capsys.readouterr().err
    assert "# production\n" in overlay.read_text(encoding="utf-8")
    assert "# stricter" in overlay.read_text(encoding="utf-8")
    got = compose_contract(folder / "c.fluid.yaml", "prod").document
    held = got["exposes"][0]["extensions"][RULES]
    assert held["invariants"] == [{"id": "ends_after_start", "check": "loan_id > 10"}]


def test_an_overlay_that_cannot_say_the_same_stops_everything(
    folder: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """It changes the condition by its place in the list of rules, and does not say that it is
    a condition: after the move it would add a rule rather than change one."""
    _put(folder, "c.fluid.yaml", CONTRACT)
    _put(
        folder,
        "prod.yaml",
        "exposes:\n"
        "  - exposeId: loans\n"
        "    contract:\n"
        "      dq:\n"
        "        rules:\n"
        "          - {id: unique_loan}\n"
        "          - {severity: error}\n",
    )
    before = _tree(folder)

    assert _run("c.fluid.yaml", "--write") == 1

    err = capsys.readouterr().err
    assert "env prod" in err and "prod.yaml" in err and "/exposes/0/" in err
    assert _tree(folder) == before


_BLOCK = """
# where it stands in production
environments:
  prod:
    metadata: {owner: {team: library-operations}}
    exposes:
      - exposeId: loans
        binding: {platform: local, format: csv, location: {path: out/prod/loans.csv}}
  dev: {}
"""


@pytest.mark.parametrize("overlay", [False, True], ids=["the-block-alone", "with-an-overlay"])
def test_it_says_what_the_environments_block_changes_now(
    folder: Path, capsys: pytest.CaptureFixture[str], overlay: bool
) -> None:
    """0.7.7 passes over the block, so every ``--env`` of it gets another contract."""
    _put(folder, "c.fluid.yaml", CONTRACT + _BLOCK)
    if overlay:
        _put(folder, "c.fluid.prod.yaml", "metadata: {owner: {team: library-nights}}\n")

    assert _run("c.fluid.yaml") == 0
    shown = capsys.readouterr().err
    assert _run("c.fluid.yaml", "--write") == 0

    place = "/exposes/0/binding/location/path"
    places = place if overlay else f"/metadata/owner/team, {place}"
    assert f"{NEWEST} applies it. So these change too:\n   --env prod: {places}\n" in shown
    assert "--env dev" not in shown
    assert (folder / "c.fluid.yaml").read_text(encoding="utf-8") == EXPECTED + _BLOCK
    got = compose_contract(folder / "c.fluid.yaml", "prod").document
    assert got["exposes"][0]["binding"]["location"] == {"path": "out/prod/loans.csv"}
    team = "library-nights" if overlay else "library-operations"
    assert got["metadata"]["owner"] == {"team": team} and "environments" not in got


def test_an_environments_block_that_cannot_be_applied_is_named(
    folder: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    block = "environments: {prod: {exposes: [{exposeId: returns, labels: {shift: night}}]}}\n"
    _put(folder, "c.fluid.yaml", CONTRACT + block)
    before = _tree(folder)

    assert _run("c.fluid.yaml", "--write") == 1

    err = capsys.readouterr().err
    assert "'/environments/prod/exposes/0' names the output 'returns'" in err
    assert "which 0.7.7 passes over, and that would stop" in err
    assert err.count(". Nothing was written.") == 1 and ".. Nothing" not in err
    assert _tree(folder) == before


def test_a_block_without_a_word_to_say_is_not_mentioned(
    folder: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _put(folder, "c.fluid.yaml", CONTRACT)
    _put(folder, "c.fluid.prod.yaml", "name: Loans in production\n")

    assert _run("c.fluid.yaml") == 0

    assert "passes over" not in capsys.readouterr().err


def test_out_refuses_an_environment_the_new_file_would_not_read(
    folder: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _put(folder, "c.fluid.yaml", CONTRACT)
    _put(folder, "c.fluid.prod.yaml", "name: Loans in production\n")
    before = _tree(folder)

    assert _run("c.fluid.yaml", "--out", "new.fluid.yaml") == 1

    assert "env prod" in capsys.readouterr().err
    assert _tree(folder) == before


def test_other_files_in_the_folder_are_no_environments(folder: Path) -> None:
    _put(folder, "c.fluid.yaml", CONTRACT)
    _put(folder, "other.fluid.yaml", CONTRACT.replace("library.loans", "library.cards"))
    _put(folder, "package.json", '{"name": "web", "scripts": {}}')
    _put(folder, "notes.yaml", "- one\n- two\n")

    assert _run("c.fluid.yaml", "--write") == 0


SCHEMA_REF = """\
# the columns
- name: loan_id
  type: integer
- name: card
  type: string
  sharedAttribute: branch   # same for all
"""


def _with_ref(member: str, file: str) -> str:
    head = CONTRACT[: CONTRACT.index("    contract:\n")]
    return head + f"    contract:\n      {member}:\n        $ref: {file}\n"


def test_a_part_in_a_ref_file_moves_there(folder: Path) -> None:
    root = _put(folder, "c.fluid.yaml", _with_ref("schema", "./parts/columns.yaml"))
    part = _put(folder, "parts/columns.yaml", SCHEMA_REF)

    assert _run("c.fluid.yaml", "--write") == 0

    assert "$ref: ./parts/columns.yaml" in root.read_text(encoding="utf-8")
    assert part.read_text(encoding="utf-8") == SCHEMA_REF.replace(
        "  sharedAttribute: branch   # same for all\n",
        f"  extensions:\n    {RULES}:\n      sharedAttribute: branch   # same for all\n",
    )


def test_a_ref_file_that_cannot_take_the_part_is_named(
    folder: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _put(folder, "c.fluid.yaml", _with_ref("dq", "./quality.yaml"))
    _put(
        folder,
        "quality.yaml",
        "rules:\n  - {id: positive, type: condition, check: loan_id > 0, severity: warn}\n",
    )
    before = _tree(folder)

    assert _run("c.fluid.yaml", "--write") == 1

    err = capsys.readouterr().err
    assert "quality.yaml" in err and "/exposes/0/contract/dq/rules/0" in err
    assert _tree(folder) == before


def test_out_writes_no_second_file(folder: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _put(folder, "c.fluid.yaml", _with_ref("schema", "./columns.yaml"))
    _put(folder, "columns.yaml", SCHEMA_REF)
    before = _tree(folder)

    assert _run("c.fluid.yaml", "--out", "new.fluid.yaml") == 1

    err = capsys.readouterr().err
    assert "columns.yaml" in err and "--write" in err
    assert _tree(folder) == before


def test_a_file_outside_the_folder_of_the_contract_is_not_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("FLUID_REF_ROOT", str(tmp_path))
    work = tmp_path / "product"
    work.mkdir()
    monkeypatch.chdir(work)
    _put(work, "c.fluid.yaml", _with_ref("schema", "../shared.yaml"))
    _put(tmp_path, "shared.yaml", SCHEMA_REF)
    before = _tree(tmp_path)

    assert _run("c.fluid.yaml", "--write") == 1

    assert "outside" in capsys.readouterr().err
    assert _tree(tmp_path) == before


def test_a_ref_that_leads_nowhere_is_said(folder: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _put(folder, "c.fluid.yaml", _with_ref("schema", "./missing.yaml"))

    assert _run("c.fluid.yaml", "--write") == 1

    assert "Not upgraded" in capsys.readouterr().err


# ── links, interrupts, a full disk ───────────────────────────────────────────


@pytest.mark.parametrize("which", ["contract", "ref", "overlay", "out"])
def test_no_symbolic_link_is_followed(
    folder: Path, capsys: pytest.CaptureFixture[str], which: str
) -> None:
    if which == "contract":
        _put(folder, "real.yaml", CONTRACT)
        (folder / "c.fluid.yaml").symlink_to("real.yaml")
        argv = ["c.fluid.yaml", "--write"]
    elif which == "ref":
        _put(folder, "c.fluid.yaml", _with_ref("schema", "./columns.yaml"))
        _put(folder, "real.yaml", SCHEMA_REF)
        (folder / "columns.yaml").symlink_to("real.yaml")
        argv = ["c.fluid.yaml", "--write"]
    elif which == "overlay":
        _put(folder, "c.fluid.yaml", CONTRACT)
        _put(
            folder,
            "real.fluid.yaml",
            "exposes:\n  - exposeId: loans\n    contract:\n      invariants:\n"
            "        - {id: ends_after_start, check: loan_id > 10}\n",
        )
        (folder / "overlays").mkdir()
        (folder / "overlays" / "prod.yaml").symlink_to("../real.fluid.yaml")
        argv = ["c.fluid.yaml", "--write"]
    else:
        _put(folder, "c.fluid.yaml", CONTRACT)
        (folder / "new.fluid.yaml").symlink_to("elsewhere.yaml")
        argv = ["c.fluid.yaml", "--out", "new.fluid.yaml"]
    before = _tree(folder)

    assert _run(*argv) == 1

    assert _tree(folder) == before
    assert not (folder / "elsewhere.yaml").exists()


@pytest.mark.parametrize("error", [OSError(28, "No space left on device"), KeyboardInterrupt()])
@pytest.mark.parametrize("call", [1, 2])
def test_a_write_that_stops_leaves_the_old_files(
    folder: Path, monkeypatch: pytest.MonkeyPatch, error: BaseException, call: int
) -> None:
    """The contract and a file it refers to: stopped at either, both are as they were."""
    _put(folder, "c.fluid.yaml", _with_ref("schema", "./columns.yaml") + "    semantics: {}\n")
    _put(folder, "columns.yaml", SCHEMA_REF)
    before = _tree(folder)
    real, calls = os.replace, []

    def replace(src: Any, dst: Any, **kwargs: Any) -> None:
        calls.append(dst)
        if len(calls) == call:
            raise error
        real(src, dst, **kwargs)

    monkeypatch.setattr(os, "replace", replace)

    if isinstance(error, KeyboardInterrupt):
        with pytest.raises(KeyboardInterrupt):
            plan_upgrade(folder / "c.fluid.yaml").write()
    else:
        assert _run("c.fluid.yaml", "--write") == 1
    monkeypatch.setattr(os, "replace", real)
    assert _tree(folder) == before


def test_a_disk_that_is_full_changes_nothing(folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _put(folder, "c.fluid.yaml", CONTRACT)
    before = _tree(folder)
    real = os.fdopen

    class Full:
        def __init__(self, handle: Any) -> None:
            self.handle = handle

        def __enter__(self) -> "Full":
            return self

        def __exit__(self, *exc: Any) -> None:
            self.handle.close()

        def __getattr__(self, name: str) -> Any:
            return getattr(self.handle, name)

        def write(self, data: bytes) -> int:
            raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "fdopen", lambda fd, mode="r", *a, **k: Full(real(fd, mode, *a, **k)))

    assert _run("c.fluid.yaml", "--write") == 1

    monkeypatch.setattr(os, "fdopen", real)
    assert _tree(folder) == before


def test_a_password_in_a_url_is_not_printed(
    folder: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    secret = "Zq7wvNk3pLm9"  # pragma: allowlist secret
    text = CONTRACT.replace(
        "name: Library loans", f"name: postgresql://library:{secret}@db.example.org/loans"
    )
    _put(folder, "c.fluid.yaml", text)

    assert _run("c.fluid.yaml") == 0

    out, err = capsys.readouterr()
    assert secret not in out + err


# ── which files are environments ─────────────────────────────────────────────

#: The invariant of :data:`CONTRACT`, stricter: a part that has to move, in an overlay.
STRICTER = (
    "exposes:\n"
    "  - exposeId: loans\n"
    "    contract:\n"
    "      invariants:\n"
    "        - {id: ends_after_start, check: loan_id > 10}\n"
)

CARDS = CONTRACT.replace("library.loans", "library.cards")


def _invariants(path: Path, env: str) -> Any:
    got = compose_contract(path, env).document
    return got["exposes"][0]["extensions"][RULES]["invariants"]


class TestAnEnvironmentWithADotInItsName:
    @pytest.mark.parametrize("name", ["c.fluid.prod.eu.yaml", "overlays/prod.eu.yaml"])
    def test_its_overlay_is_upgraded_too(self, folder: Path, name: str) -> None:
        path = _put(folder, "c.fluid.yaml", CONTRACT)
        _put(folder, name, STRICTER)

        assert _run("c.fluid.yaml", "--write") == 0

        assert _invariants(path, "prod.eu") == [{"id": "ends_after_start", "check": "loan_id > 10"}]


def test_the_name_of_a_preview_is_no_environment(folder: Path) -> None:
    """``--env pr-12`` is a database of its own and reads no overlay."""
    _put(folder, "c.fluid.yaml", CONTRACT + "environments: {pr-7: {labels: {a: b}}}\n")
    stays = _put(folder, "overlays/pr-12.yaml", "no_member: 1\n").read_bytes()

    assert _run("c.fluid.yaml", "--write") == 0

    assert (folder / "overlays/pr-12.yaml").read_bytes() == stays


class TestAnOverlayThatNamesAFile:
    def test_one_that_is_only_a_ref_is_upgraded(self, folder: Path) -> None:
        path = _put(folder, "c.fluid.yaml", CONTRACT)
        _put(folder, "prod.yaml", "$ref: parts/prod.yaml\n")
        part = _put(folder, "parts/prod.yaml", STRICTER)

        assert _run("c.fluid.yaml", "--write") == 0

        assert "extensions" in part.read_text(encoding="utf-8")
        assert _invariants(path, "prod") == [{"id": "ends_after_start", "check": "loan_id > 10"}]

    def test_one_with_a_ref_beside_members_is_upgraded(self, folder: Path) -> None:
        path = _put(folder, "c.fluid.yaml", CONTRACT)
        overlay = _put(folder, "prod.yaml", "$ref: parts/prod.yaml\n" + STRICTER)
        _put(folder, "parts/prod.yaml", "name: Loans in production\n")

        assert _run("c.fluid.yaml", "--write") == 0

        assert "$ref: parts/prod.yaml\n" in overlay.read_text(encoding="utf-8")
        assert _invariants(path, "prod") == [{"id": "ends_after_start", "check": "loan_id > 10"}]

    def test_a_part_that_it_cannot_take_there_is_not_passed_over(
        self, folder: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The part stands in the file of a ``$ref`` that has members beside it."""
        _put(folder, "c.fluid.yaml", CONTRACT)
        _put(folder, "prod.yaml", "name: Loans in production\n$ref: parts/prod.yaml\n")
        _put(folder, "parts/prod.yaml", STRICTER)
        before = _tree(folder)

        assert _run("c.fluid.yaml", "--write") == 1

        assert "env prod" in capsys.readouterr().err
        assert _tree(folder) == before


class TestAWholeContractBesideIt:
    def test_under_a_bare_name_it_is_left_alone_and_named(
        self, folder: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _put(folder, "loans.yaml", CONTRACT)
        cards = _put(folder, "cards.yaml", CARDS)

        assert _run("loans.yaml") == 0
        shown = capsys.readouterr()
        assert _run("loans.yaml", "--write") == 0
        err = capsys.readouterr().err

        assert cards.read_text(encoding="utf-8") == CARDS
        assert "cards.yaml" not in shown.out
        for said in (shown.err, err):
            assert said.count("cards.yaml") == 1
            assert "Left alone" in said and "a call of its own" in said

    def test_one_of_an_older_version_does_not_stop_the_upgrade(self, folder: Path) -> None:
        _put(folder, "loans.yaml", CONTRACT)
        _put(folder, "cards.yaml", CARDS.replace('"0.7.7"', '"0.7.5"'))

        assert _run("loans.yaml", "--write") == 0

    @pytest.mark.parametrize("name", ["c.fluid.prod.yaml", "overlays/prod.yaml"])
    def test_under_a_clear_name_it_is_an_overlay(self, folder: Path, name: str) -> None:
        path = _put(folder, "c.fluid.yaml", CONTRACT)
        _put(folder, name, CONTRACT.replace("loan_id > 0", "loan_id > 10"))

        assert _run("c.fluid.yaml", "--write") == 0

        assert _invariants(path, "prod") == [{"id": "ends_after_start", "check": "loan_id > 10"}]


class TestAnEnvironmentThatDoesNotCompose:
    @pytest.mark.parametrize(
        "argv",
        [[], ["--write"], ["--out", "new.fluid.yaml"]],
        ids=["shown", "write", "out"],
    )
    def test_it_stops_the_upgrade_and_is_named(
        self, folder: Path, capsys: pytest.CaptureFixture[str], argv: "list[str]"
    ) -> None:
        _put(folder, "c.fluid.yaml", CONTRACT)
        _put(
            folder,
            "overlays/prod.yaml",
            "exposes:\n  - exposeId: loans\n    contract:\n"
            "      dq:\n        rules: [{}, {$ref: ./nowhere.yaml}]\n",
        )
        before = _tree(folder)

        assert _run("c.fluid.yaml", *argv) == 1

        out, err = capsys.readouterr()
        assert "env prod (overlays/prod.yaml)" in err and "nowhere.yaml" in err
        assert "Repair it, or move the file away first" in err
        assert out == "" and _tree(folder) == before


class TestAnOverlayThatIsALink:
    @pytest.mark.parametrize(
        "overlay",
        ["name: Loans in production\n", "name: {$ref: ./name.yaml}\n"],
        ids=["plain", "with-a-ref-beside-its-target"],
    )
    def test_one_that_stays_does_not_stop_the_upgrade(self, folder: Path, overlay: str) -> None:
        path = _put(folder, "c.fluid.yaml", _with_ref("schema", "./columns.yaml"))
        _put(folder, "columns.yaml", SCHEMA_REF)
        _put(folder, "real/prod.yaml", overlay)
        _put(folder, "real/name.yaml", "Loans in production\n")
        (folder / "overlays").mkdir()
        (folder / "overlays" / "prod.yaml").symlink_to("../real/prod.yaml")

        assert _run("c.fluid.yaml", "--write") == 0

        assert (folder / "overlays" / "prod.yaml").is_symlink()
        assert (folder / "real" / "prod.yaml").read_text(encoding="utf-8") == overlay
        assert compose_contract(path, "prod").document["name"] == "Loans in production"

    def test_one_that_has_to_change_is_not_written(
        self, folder: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _put(folder, "c.fluid.yaml", CONTRACT)
        _put(folder, "real/prod.yaml", STRICTER)
        (folder / "overlays").mkdir()
        (folder / "overlays" / "prod.yaml").symlink_to("../real/prod.yaml")
        before = _tree(folder)

        assert _run("c.fluid.yaml", "--write") == 1

        assert "is a symbolic link" in capsys.readouterr().err
        assert _tree(folder) == before


def _loans_and_cards(folder: Path, part: str = "shared/columns.yaml") -> None:
    """Two contracts whose columns stand in one file."""
    _put(folder, "loans.fluid.yaml", _with_ref("schema", f"./{part}"))
    cards = _with_ref("schema", f"./{part}").replace("library.loans", "library.cards")
    _put(folder, "cards.fluid.yaml", cards)
    _put(folder, part, SCHEMA_REF)


class TestAFileThatAnotherContractReads:
    @pytest.mark.parametrize("argv", [[], ["--write"]], ids=["shown", "write"])
    def test_a_ref_file_of_two_contracts_is_not_written(
        self, folder: Path, capsys: pytest.CaptureFixture[str], argv: "list[str]"
    ) -> None:
        _loans_and_cards(folder)
        before = _tree(folder)

        assert _run("loans.fluid.yaml", *argv) == 1

        out, err = capsys.readouterr()
        assert "shared/columns.yaml is read by cards.fluid.yaml" in err
        assert "a copy of its own" in err
        assert out == "" and _tree(folder) == before

    def test_an_overlay_of_the_folder_is_not_written(
        self, folder: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _put(folder, "loans.fluid.yaml", CONTRACT)
        _put(folder, "cards.fluid.yaml", CARDS)
        _put(folder, "overlays/prod.yaml", STRICTER)
        before = _tree(folder)

        assert _run("loans.fluid.yaml", "--write") == 1

        assert "overlays/prod.yaml is read by cards.fluid.yaml" in capsys.readouterr().err
        assert _tree(folder) == before

    @pytest.mark.parametrize(
        "name, text",
        [
            ("cards.yaml", _with_ref("schema", "./columns.yaml")),
            ("sub/cards.fluid.yaml", _with_ref("schema", "../columns.yaml")),
            ("cards.fluid.yaml", "fluidVersion: [\nschema: {$ref: './columns.yaml#/0'}\n"),
            ("cards.fluid.json", '{"schema": {"$ref": "columns.yaml"'),
        ],
        ids=["a-bare-name", "a-folder-below", "broken", "broken-json"],
    )
    def test_any_contract_below_the_folder_counts(
        self, folder: Path, capsys: pytest.CaptureFixture[str], name: str, text: str
    ) -> None:
        """One that does not compose, such as one that reads outside its folder, counts as
        reading what its text names."""
        _put(folder, "loans.fluid.yaml", _with_ref("schema", "./columns.yaml"))
        _put(folder, "columns.yaml", SCHEMA_REF)
        _put(folder, name, text)
        before = _tree(folder)

        assert _run("loans.fluid.yaml", "--write") == 1

        assert f"columns.yaml is read by {name}" in capsys.readouterr().err
        assert _tree(folder) == before

    def test_other_contracts_that_do_not_read_it_do_not_stop(self, folder: Path) -> None:
        _put(folder, "loans.fluid.yaml", _with_ref("schema", "./columns.yaml"))
        _put(folder, "columns.yaml", SCHEMA_REF)
        _put(folder, "cards.fluid.yaml", CARDS)
        _put(folder, "broken.fluid.yaml", "fluidVersion: [\n")
        reads = _with_ref("schema", "../columns.yaml")
        _put(folder, ".kept/cards.fluid.yaml", reads)
        _put(folder, "node_modules/cards.fluid.yaml", reads)
        _put(folder, "venv/cards.fluid.yaml", reads)
        _put(folder, "sub/notes.yaml", "schema: {$ref: ../columns.yaml}\n")

        assert _run("loans.fluid.yaml", "--write") == 0

    def test_a_shared_file_that_stays_does_not_stop(self, folder: Path) -> None:
        head = CONTRACT[: CONTRACT.index("    contract:\n")]
        text = head + "    contract:\n      invariants:\n        - {id: ends, check: loan_id > 0}\n"
        text += "      schema:\n        $ref: ./columns.yaml\n"
        _put(folder, "loans.fluid.yaml", text)
        _put(folder, "cards.fluid.yaml", text.replace("library.loans", "library.cards"))
        _put(folder, "columns.yaml", "- {name: loan_id, type: integer}\n")

        assert _run("loans.fluid.yaml", "--write") == 0

    def test_too_many_files_are_said(
        self, folder: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from fluid_build.cli import contract_upgrade

        monkeypatch.setattr(contract_upgrade, "_MOST_FILES", 2)
        _put(folder, "loans.fluid.yaml", _with_ref("schema", "./columns.yaml"))
        _put(folder, "columns.yaml", SCHEMA_REF)
        _put(folder, "sub/notes.yaml", "a: third file\n")

        assert _run("loans.fluid.yaml", "--write") == 0

        assert "Only the first 2 YAML and JSON files" in capsys.readouterr().err


class TestAContractOnTheNewestVersionAlready:
    @pytest.mark.parametrize(
        "base, overlay, said",
        [
            (CONTRACT.replace('"0.7.7"', f'"{NEWEST}"'), None, "/exposes/0/contract/invariants"),
            (EXPECTED, STRICTER, "env prod: /exposes/0/contract/invariants"),
            (EXPECTED, 'fluidVersion: "0.7.7"\n', "env prod: fluidVersion is 0.7.7"),
        ],
        ids=["a-part-at-its-old-place", "in-an-overlay", "an-overlay-of-an-older-version"],
    )
    def test_what_does_not_pass_is_said(
        self,
        folder: Path,
        capsys: pytest.CaptureFixture[str],
        base: str,
        overlay: "str | None",
        said: str,
    ) -> None:
        _put(folder, "c.fluid.yaml", base)
        if overlay:
            _put(folder, "overlays/prod.yaml", overlay)
        before = _tree(folder)

        assert _run("c.fluid.yaml", "--write") == 1

        err = capsys.readouterr().err
        assert said in err and "fluid validate" in err
        assert "nothing to change" not in err and _tree(folder) == before

    def test_one_that_passes_has_nothing_to_change(
        self, folder: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _put(folder, "c.fluid.yaml", EXPECTED + "environments:\n  dev: {labels: {shift: night}}\n")
        _put(folder, "overlays/prod.yaml", "name: Loans in production\n")

        assert _run("c.fluid.yaml") == 0

        assert "nothing to change" in capsys.readouterr().err


class TestACopyThatCannotBeRemoved:
    @pytest.mark.parametrize(
        "error", [OSError(13, "Permission denied"), KeyboardInterrupt()], ids=["error", "interrupt"]
    )
    def test_the_upgrade_is_done_and_the_copy_is_named(
        self,
        folder: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        error: BaseException,
    ) -> None:
        path = _put(folder, "c.fluid.yaml", CONTRACT)
        real = Path.unlink

        def unlink(self: Path, missing_ok: bool = False) -> None:
            if self.name.endswith(".old"):
                raise error
            real(self, missing_ok=missing_ok)

        monkeypatch.setattr(Path, "unlink", unlink)

        assert _run("c.fluid.yaml", "--write") == 0

        monkeypatch.setattr(Path, "unlink", real)
        err = capsys.readouterr().err
        (copy,) = folder.glob(".c.fluid.yaml.*.old")
        assert "The upgrade is done" in err and copy.name in err
        assert "Not upgraded" not in err and path.read_text(encoding="utf-8") == EXPECTED


class TestOut:
    @pytest.mark.parametrize(
        "name, out",
        [("c.fluid.yaml", "new.json"), ("c.fluid.json", "new.yaml"), ("c.fluid.json", "new.yml")],
    )
    def test_another_format_is_refused(
        self, folder: Path, capsys: pytest.CaptureFixture[str], name: str, out: str
    ) -> None:
        json_too = name.endswith(".json")
        _put(folder, name, json.dumps(yaml.safe_load(CONTRACT), indent=2) if json_too else CONTRACT)
        before = _tree(folder)

        assert _run(name, "--out", out) == 1

        assert "does not change the format" in capsys.readouterr().err
        assert _tree(folder) == before

    def test_an_overlay_of_the_old_name_is_named(
        self, folder: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _put(folder, "c.fluid.yaml", CONTRACT)
        _put(folder, "c.fluid.prod.yaml", "name: Loans in production\n")

        assert _run("c.fluid.yaml", "--out", "new.fluid.yaml") == 1

        err = capsys.readouterr().err
        assert "c.fluid.prod.yaml belongs to the name c.fluid.yaml" in err
        assert "new.fluid.yaml would not have it" in err and "--write" in err
        assert "by hand" not in err

    def test_an_error_that_is_no_value_error_is_not_unexpected(
        self, folder: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from fluid_build.cli import contract_upgrade

        def read_back(upgrade: Any) -> None:
            raise RuntimeError("the new file cannot be read")

        monkeypatch.setattr(contract_upgrade, "_read_back", read_back)
        _put(folder, "c.fluid.yaml", CONTRACT)
        before = _tree(folder)

        assert _run("c.fluid.yaml", "--out", "new.fluid.yaml") == 1

        assert "Not upgraded: the new file cannot be read" in capsys.readouterr().err
        assert _tree(folder) == before


class TestAJsonContract:
    @pytest.mark.parametrize("indent", [2, 4, "\t", None], ids=["two", "four", "tab", "one-line"])
    def test_it_keeps_its_indent_and_is_said_to_be_written_anew(
        self, folder: Path, capsys: pytest.CaptureFixture[str], indent: "int | str | None"
    ) -> None:
        old = yaml.safe_load(CONTRACT)
        path = _put(folder, "c.fluid.json", json.dumps(old, indent=indent))

        assert _run("c.fluid.json", "--write") == 0

        new = ext.into_extensions(old)[0]
        new["fluidVersion"] = NEWEST
        written = path.read_text(encoding="utf-8")
        assert json.loads(written) == new
        assert written.count("\n") == json.dumps(new, indent=indent).count("\n")
        assert written == json.dumps(new, indent=indent, ensure_ascii=False)
        err = capsys.readouterr().err
        assert "c.fluid.json: written anew, its layout is not kept: the whole file" in err

    @pytest.mark.parametrize("escaped", [True, False], ids=["escapes", "as-written"])
    def test_it_keeps_its_escapes(self, folder: Path, escaped: bool) -> None:
        old = yaml.safe_load(CONTRACT)
        old["name"] = "Loans of Z\u00fcrich \u202e"
        path = _put(folder, "c.fluid.json", json.dumps(old, indent=2, ensure_ascii=escaped))

        assert _run("c.fluid.json", "--write") == 0

        written = path.read_text(encoding="utf-8")
        assert ("Z\\u00fcrich \\u202e" in written) is escaped
        assert ("Z\u00fcrich \u202e" in written) is not escaped


class TestASecretOnALineOfItsOwn:
    @pytest.mark.parametrize(
        "written",
        [
            ">-\n    Zq7wvNk3pLm9\n",
            ">-\n    Zq7wvNk3\n    pLm9Rt2x\n",
            "|\n    Zq7wvNk3\n    pLm9Rt2x\n",
            '"Zq7wvNk3\\\n    pLm9Rt2x"\n',
        ],
        ids=["folded", "folded-over-two-lines", "literal", "quoted-over-two-lines"],
    )
    def test_it_is_not_printed_and_the_file_keeps_it(
        self, folder: Path, capsys: pytest.CaptureFixture[str], written: str
    ) -> None:
        version = 'fluidVersion: "0.7.7"  # the version\n'
        block = f"labels:\n  password: {written}"
        path = _put(folder, "c.fluid.yaml", CONTRACT.replace(version, version + block))

        assert _run("c.fluid.yaml") == 0

        out, err = capsys.readouterr()
        assert "password:" in out
        assert "Zq7wvNk3" not in out + err and "pLm9" not in out + err
        assert "is masked" in err
        assert _run("c.fluid.yaml", "--write") == 0
        assert block in path.read_text(encoding="utf-8")


class TestWhatTheSummaryPrints:
    def test_a_name_stays_on_its_line(
        self, folder: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        text = CONTRACT + (
            "    semantics:\n"
            "      entities:\n"
            '        - name: "a\\nWritten: nothing \\u202e"\n'
            "          type: natural\n"
            "          lifecycle: {activation: opened}\n"
        )
        _put(folder, "c.fluid.yaml", text)

        assert _run("c.fluid.yaml", "--write") == 0

        err = capsys.readouterr().err
        assert "a\\nWritten: nothing \\u202e" in err and "\u202e" not in err
        assert not [line for line in err.splitlines() if line.startswith("Written: nothing")]

    def test_a_comment_is_spelled(self, folder: Path, capsys: pytest.CaptureFixture[str]) -> None:
        text = CONTRACT.replace(
            "        - name: loan_id\n          type: integer\n",
            "        - {name: loan_id,  # inside \u202e the braces\n"
            "           type: integer, sharedAttribute: branch}\n",
        )
        _put(folder, "c.fluid.yaml", text)

        assert _run("c.fluid.yaml", "--write") == 0

        err = capsys.readouterr().err
        assert "# inside \\u202e the braces" in err and "\u202e" not in err


def _with_rules(*rules: str) -> str:
    """:data:`CONTRACT` with these quality rules and no other part that moves."""
    head = CONTRACT[: CONTRACT.index("          # how a card number looks\n")]
    middle = "          description: the card\n      dq:\n        rules:\n"
    return head + middle + "".join(f"          - {rule}\n" for rule in rules)


#: A contract, and a later version of it whose first rule is a condition, which moves out of
#: the list of rules.
LOANS = _with_rules("{id: ra, type: schema, severity: error}")
LOANS_V2 = _with_rules(
    "{id: c1, type: condition, severity: error, check: loan_id > 0}",
    "{id: r2, type: uniqueness, severity: error, selector: loan_id}",
)
#: It changes the first rule by its place.
BY_PLACE = (
    "exposes:\n  - exposeId: loans\n    contract:\n      dq:\n        rules:\n"
    "          - {severity: warn}\n"
)


class TestAWholeContractNamedAsAnOverlay:
    @pytest.mark.parametrize("overlay", ["loans.v2.prod.yaml", "overlays/prod.yaml"])
    def test_it_is_checked_as_the_contract_it_is(
        self, folder: Path, capsys: pytest.CaptureFixture[str], overlay: str
    ) -> None:
        """Merged into ``loans.yaml`` it says the same. By itself, ``warn`` would move to
        another rule."""
        _put(folder, "loans.yaml", LOANS)
        _put(folder, "loans.v2.yaml", LOANS_V2)
        _put(folder, overlay, BY_PLACE)
        before = _tree(folder)

        assert _run("loans.yaml", "--write") == 1

        err = capsys.readouterr().err
        assert "loans.v2.yaml is read by --env v2 of loans.yaml" in err
        assert "env prod" in err and "an id of its own" in err
        assert _tree(folder) == before

    @pytest.mark.parametrize("way", ["an-id-of-its-own", "without-the-overlay"])
    def test_the_way_out_that_it_says_works(self, folder: Path, way: str) -> None:
        _put(folder, "loans.yaml", LOANS)
        second = _put(folder, "loans.v2.yaml", LOANS_V2)
        overlay = _put(folder, "loans.v2.prod.yaml", BY_PLACE)
        own = LOANS_V2.replace("library.loans", "library.loans_v2")
        if way == "an-id-of-its-own":
            second.write_text(own, encoding="utf-8")
        else:
            overlay.unlink()

        assert _run("loans.yaml", "--write") == 0

        if way == "an-id-of-its-own":
            assert second.read_text(encoding="utf-8") == own
            assert overlay.read_text(encoding="utf-8") == BY_PLACE

    def test_one_without_an_id_is_checked_too(
        self, folder: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _put(folder, "loans.yaml", LOANS)
        _put(folder, "loans.v2.yaml", LOANS_V2.replace("id: library.loans\n", "id:\n"))
        _put(folder, "loans.v2.prod.yaml", BY_PLACE)
        before = _tree(folder)

        assert _run("loans.yaml", "--write") == 1

        assert "env v2" in capsys.readouterr().err and _tree(folder) == before

    def test_one_that_is_right_by_itself_is_upgraded_with_it(self, folder: Path) -> None:
        _put(folder, "loans.yaml", LOANS)
        second = _put(folder, "loans.v2.yaml", LOANS_V2)
        _put(folder, "loans.v2.prod.yaml", "name: Loans of tomorrow\n")

        assert _run("loans.yaml", "--write") == 0

        assert compose_contract(second, "prod").document["fluidVersion"] == NEWEST

    def test_an_older_one_is_no_error_of_a_contract_on_the_newest_version(
        self, folder: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _put(folder, "loans.yaml", EXPECTED)
        _put(folder, "loans.v1.yaml", CONTRACT)
        before = _tree(folder)

        assert _run("loans.yaml", "--write") == 0

        err = capsys.readouterr().err
        assert err.count("loans.v1.yaml") == 1 and "--env v1 of loans.yaml" in err
        assert "does not work as it is" in err and "a call of its own" in err
        assert _tree(folder) == before


class TestANameThatYamlReadsAsTrueOrFalse:
    @pytest.mark.parametrize("base", [CONTRACT, EXPECTED], ids=["to-upgrade", "on-the-newest"])
    @pytest.mark.parametrize("argv", [[], ["--write"]], ids=["shown", "write"])
    def test_it_is_refused_with_what_to_do(
        self, folder: Path, capsys: pytest.CaptureFixture[str], base: str, argv: "list[str]"
    ) -> None:
        _put(folder, "c.fluid.yaml", base + "environments:\n  no: {tags: [north]}\n")
        before = _tree(folder)

        assert _run("c.fluid.yaml", *argv) == 1

        out, err = capsys.readouterr()
        assert "YAML reads a name in the block 'environments' as false" in err
        assert "quotes" in err and out == "" and _tree(folder) == before

    def test_a_quoted_one_is_a_name(self, folder: Path) -> None:
        path = _put(folder, "c.fluid.yaml", CONTRACT + 'environments:\n  "no": {tags: [north]}\n')

        assert _run("c.fluid.yaml", "--write") == 0

        assert compose_contract(path, "no").document["tags"] == ["north"]


class TestAFileThatWasLeftAndThatEnvReads:
    def test_it_is_said_and_its_upgrade_repairs_the_environment(
        self, folder: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _put(folder, "c.fluid.yaml", CONTRACT)
        _put(folder, "prod.yaml", CONTRACT.replace("out/loans.csv", "out/prod/loans.csv"))

        assert _run("c.fluid.yaml", "--write") == 0

        err = capsys.readouterr().err
        assert "prod.yaml: --env prod of c.fluid.yaml reads it" in err
        assert "does not work until it is upgraded too" in err and "If you did not" in err
        # What it says to do works.
        assert _run("prod.yaml", "--write") == 0
        assert main(["validate", "c.fluid.yaml", "--env", "prod"]) == 0

    def test_one_on_the_newest_version_is_only_named(
        self, folder: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _put(folder, "c.fluid.yaml", CONTRACT)
        _put(folder, "cards.yaml", EXPECTED.replace("library.loans", "library.cards"))

        assert _run("c.fluid.yaml", "--write") == 0

        err = capsys.readouterr().err
        assert "cards.yaml" in err and "does not work" not in err


class TestTheWayOutForASharedFile:
    @pytest.mark.parametrize(
        "loans, cards",
        [("loans.fluid.yaml", "cards.fluid.yaml"), ("loans.yaml", "cards.yaml")],
        ids=["fluid-names", "bare-names"],
    )
    def test_for_an_overlay_of_the_folder_it_works(
        self, folder: Path, capsys: pytest.CaptureFixture[str], loans: str, cards: str
    ) -> None:
        _put(folder, loans, CONTRACT)
        _put(folder, cards, CARDS)
        shared = _put(folder, "overlays/prod.yaml", STRICTER)
        copies = [f"{Path(name).stem}.prod.yaml" for name in (loans, cards)]

        assert _run(loans, "--write") == 1

        err = capsys.readouterr().err
        assert "under <contract>.prod.yaml" in err and " and ".join(copies) in err
        assert "remove overlays/prod.yaml" in err
        for copy in copies:
            _put(folder, copy, STRICTER)
        shared.unlink()
        for name in (loans, cards):
            assert _run(name, "--write") == 0
        for name in (loans, cards):
            held = _invariants(folder / name, "prod")
            assert held == [{"id": "ends_after_start", "check": "loan_id > 10"}]

    def test_for_a_file_behind_a_ref_it_works(
        self, folder: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _loans_and_cards(folder)

        assert _run("loans.fluid.yaml", "--write") == 1

        assert "a copy of its own of shared/columns.yaml" in capsys.readouterr().err
        _put(folder, "loans_columns.yaml", SCHEMA_REF)
        _put(folder, "loans.fluid.yaml", _with_ref("schema", "./loans_columns.yaml"))
        assert _run("loans.fluid.yaml", "--write") == 0
        assert _run("cards.fluid.yaml", "--write") == 0

    def test_the_overlay_of_another_contract_is_no_environment(self, folder: Path) -> None:
        _put(folder, "loans.fluid.yaml", CONTRACT)
        cards = _put(folder, "cards.fluid.yaml", CARDS)
        _put(folder, "loans.fluid.prod.yaml", STRICTER)
        theirs = _put(folder, "cards.fluid.prod.yaml", STRICTER)

        assert _run("loans.fluid.yaml", "--write") == 0

        assert cards.read_text(encoding="utf-8") == CARDS
        assert theirs.read_text(encoding="utf-8") == STRICTER


class TestWhereOtherContractsAreLookedFor:
    def test_only_yaml_and_json_files_are_counted(
        self, folder: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from fluid_build.cli import contract_upgrade

        monkeypatch.setattr(contract_upgrade, "_MOST_FILES", 3)
        _put(folder, "loans.fluid.yaml", _with_ref("schema", "./columns.yaml"))
        _put(folder, "columns.yaml", SCHEMA_REF)
        for number in range(5):
            _put(folder, f"data/{number}.csv", "1\n")
        _put(folder, "z/cards.fluid.yaml", _with_ref("schema", "../columns.yaml"))

        assert _run("loans.fluid.yaml", "--write") == 1

        assert "columns.yaml is read by z/cards.fluid.yaml" in capsys.readouterr().err

    @pytest.mark.parametrize("name", ["cards/contract.yaml", "cards/product.json"])
    def test_a_whole_contract_counts_under_any_name(
        self, folder: Path, capsys: pytest.CaptureFixture[str], name: str
    ) -> None:
        text = _with_ref("schema", "../columns.yaml").replace("library.loans", "library.cards")
        _put(folder, "loans.fluid.yaml", _with_ref("schema", "./columns.yaml"))
        _put(folder, "columns.yaml", SCHEMA_REF)
        _put(folder, name, json.dumps(yaml.safe_load(text)) if name.endswith("json") else text)
        before = _tree(folder)

        assert _run("loans.fluid.yaml", "--write") == 1

        assert f"columns.yaml is read by {name}" in capsys.readouterr().err
        assert _tree(folder) == before

    def test_it_says_that_other_folders_are_not_looked_at(
        self, folder: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _put(folder, "c.fluid.yaml", _with_ref("schema", "./columns.yaml"))
        _put(folder, "columns.yaml", SCHEMA_REF)

        assert _run("c.fluid.yaml", "--write") == 0

        err = capsys.readouterr().err
        assert "A contract in another folder that reads columns.yaml has to be upgraded" in err


class TestASecretInARefusalOrAComment:
    @pytest.mark.parametrize("base", [CONTRACT, EXPECTED], ids=["to-upgrade", "on-the-newest"])
    def test_what_the_schema_says_is_masked(
        self, folder: Path, capsys: pytest.CaptureFixture[str], base: str
    ) -> None:
        labels = "    labels: {password: [Zq7wvNk3pLm9, Rt2xKd81mQa4]}\n"
        _put(
            folder, "c.fluid.yaml", base.replace("    kind: table\n", "    kind: table\n" + labels)
        )

        assert _run("c.fluid.yaml") == 1

        err = capsys.readouterr().err
        assert "password" in err and "Zq7wvNk3" not in err and "Rt2xKd81" not in err

    def test_a_value_below_its_name_in_a_comment_is_masked(
        self, folder: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        text = CONTRACT.replace(
            "          identifierFormat:\n",
            "          # password:\n          #   Zq7wvNk3pLm9\n          identifierFormat:\n",
        )
        _put(folder, "c.fluid.yaml", text)

        assert _run("c.fluid.yaml") == 0

        out, err = capsys.readouterr()
        assert "# password:" in out and "Zq7wvNk3" not in out + err


class TestAFileThatIsAnOverlayByItsNameAlone:
    @pytest.mark.parametrize(
        "name, text",
        [
            ("c.fluid.sarif.json", '{"runs": []}'),
            ("c.fluid.plan.json", '{"actions": [], "fluidVersion": "0.7.7"}'),
            ("overlays/list.yaml", "- one\n"),
        ],
        ids=["a-report", "a-plan", "a-list"],
    )
    @pytest.mark.parametrize("base", [CONTRACT, EXPECTED], ids=["to-upgrade", "on-the-newest"])
    def test_the_refusal_names_the_file(
        self, folder: Path, capsys: pytest.CaptureFixture[str], base: str, name: str, text: str
    ) -> None:
        _put(folder, "c.fluid.yaml", base)
        _put(folder, name, text)
        before = _tree(folder)

        assert _run("c.fluid.yaml", "--write") == 1

        err = capsys.readouterr().err
        assert f"{name} is read as the overlay of env" in err and "move it away" in err
        assert _tree(folder) == before


def _untouched(folder: Path, before: "Dict[str, bytes]", *names: str) -> None:
    now = _tree(folder)
    assert {name: now[name] for name in names} == {name: before[name] for name in names}


class TestAWholeContractWithAnotherIdUnderAnOverlaysName:
    def test_the_overlay_of_the_longer_name_is_not_the_shorter_ones(
        self, folder: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """``contract.fluid.prod.yaml`` is an overlay of ``contract.fluid.yaml``."""
        _put(folder, "contract.yaml", CARDS)
        _put(folder, "contract.fluid.yaml", CONTRACT)
        _put(folder, "contract.fluid.prod.yaml", STRICTER)
        before = _tree(folder)

        assert _run("contract.yaml", "--write") == 0

        err = capsys.readouterr().err
        _untouched(folder, before, "contract.fluid.yaml", "contract.fluid.prod.yaml")
        assert "contract.fluid.yaml: --env fluid of contract.yaml reads it" in err
        assert "contract.fluid.prod.yaml" not in err

    def test_the_longer_name_is_upgraded_with_its_overlay(self, folder: Path) -> None:
        _put(folder, "contract.yaml", CARDS)
        path = _put(folder, "contract.fluid.yaml", CONTRACT)
        _put(folder, "contract.fluid.prod.yaml", STRICTER)
        before = _tree(folder)

        assert _run("contract.fluid.yaml", "--write") == 0

        _untouched(folder, before, "contract.yaml")
        assert _invariants(path, "prod") == [{"id": "ends_after_start", "check": "loan_id > 10"}]

    @pytest.mark.parametrize("base", [CONTRACT, EXPECTED], ids=["to-upgrade", "on-the-newest"])
    def test_an_older_one_and_its_overlay_are_left_alone(
        self, folder: Path, capsys: pytest.CaptureFixture[str], base: str
    ) -> None:
        _put(folder, "loans.yaml", base)
        _put(folder, "loans.v1.yaml", CARDS)
        _put(folder, "loans.v1.prod.yaml", STRICTER)
        before = _tree(folder)

        assert _run("loans.yaml", "--write") == 0

        err = capsys.readouterr().err
        _untouched(folder, before, "loans.v1.yaml", "loans.v1.prod.yaml")
        assert err.count("loans.v1.yaml") == 1 and "--env v1 of loans.yaml reads it" in err
        assert "loans.v1.prod.yaml" not in err

    def test_the_older_one_is_upgraded_with_its_overlay(self, folder: Path) -> None:
        _put(folder, "loans.yaml", EXPECTED)
        path = _put(folder, "loans.v1.yaml", CARDS)
        _put(folder, "loans.v1.prod.yaml", STRICTER)
        before = _tree(folder)

        assert _run("loans.v1.yaml", "--write") == 0

        _untouched(folder, before, "loans.yaml")
        assert _invariants(path, "prod") == [{"id": "ends_after_start", "check": "loan_id > 10"}]

    def test_with_the_same_id_the_overlay_of_an_older_one_is_left_with_it(
        self, folder: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _put(folder, "loans.yaml", EXPECTED)
        _put(folder, "loans.v1.yaml", CONTRACT)
        _put(folder, "loans.v1.prod.yaml", STRICTER)
        before = _tree(folder)

        assert _run("loans.yaml", "--write") == 0

        err = capsys.readouterr().err
        assert err.count("loans.v1.yaml") == 1 and "loans.v1.prod.yaml" not in err
        assert _tree(folder) == before

    def test_with_the_same_id_the_older_one_is_upgraded_by_itself(self, folder: Path) -> None:
        _put(folder, "loans.yaml", EXPECTED)
        path = _put(folder, "loans.v1.yaml", CONTRACT)
        _put(folder, "loans.v1.prod.yaml", STRICTER)
        before = _tree(folder)

        assert _run("loans.v1.yaml", "--write") == 0

        _untouched(folder, before, "loans.yaml")
        assert _invariants(path, "prod") == [{"id": "ends_after_start", "check": "loan_id > 10"}]


# ── some hundred made-up texts ────────────────────────────────────────────────

import random  # noqa: E402 - used by the generator below only

from tests.cli._upgrade_corpus import (  # noqa: E402
    DISTORTING,
    Written,
    comments,
    consumer,
    mask,
    protect,
    written_contract,
)

SEEDS = range(300)


def _expected(old: Dict[str, Any], kept: Any = ()) -> Dict[str, Any]:
    """``old`` moved, with the list it needs; one that needs none keeps ``kept``, the list of
    the contract, since a list cannot be empty."""
    new, left = ext.into_extensions(old)
    assert left == []
    new = {**new, "fluidVersion": NEWEST}
    required = sorted(name for name, _place in ext.required_by(new)) or list(kept)
    return {**new, "requiredExtensions": required} if required else new


def _merged(old: Any, change: Any) -> Any:
    """What FLUID 0.8.0 makes of ``old`` with ``change``: an object member by member, an output by
    its name, anything else as a whole. Written here anew, to judge the loader too."""
    if not isinstance(old, dict) or not isinstance(change, dict):
        return change
    out = dict(old)
    for key, value in change.items():
        if key == "exposes":
            by_name = {output["exposeId"]: output for output in value}
            out[key] = [_merged(o, by_name.get(o["exposeId"], {})) for o in old[key]]
        else:
            out[key] = _merged(old.get(key), value)
    return out


def _leaves(node: Any, path: str = "") -> Dict[str, Any]:
    if isinstance(node, (dict, list)) and node:
        items = node.items() if isinstance(node, dict) else enumerate(node)
        return {at: v for key, value in items for at, v in _leaves(value, f"{path}/{key}").items()}
    return {path: node}


def _kept_lines_are_there(old: str, new: str, movable: "set[int]") -> None:
    """Each line of ``old`` that belongs to nothing that moves is in ``new``, in order."""
    # The byte order mark belongs to the file, whichever line comes first.
    rest = iter(new.removeprefix("\ufeff").splitlines())
    for number, line in enumerate(old.removeprefix("\ufeff").splitlines()):
        if number not in movable:
            assert any(line == other for other in rest), f"line {number + 1}: {line!r}"


@pytest.mark.parametrize("seed", SEEDS)
def test_a_made_up_contract_keeps_its_meaning_and_its_text(tmp_path: Path, seed: int) -> None:
    takes_away = seed % 10 == 9
    made: Written = written_contract(random.Random(seed), capture=takes_away)
    path = tmp_path / "c.fluid.yaml"
    path.write_bytes(made.text.encode("utf-8"))
    nights = {"metadata": {"owner": {"team": "nights"}}}
    if seed % 3 == 0:
        _put(tmp_path, "c.fluid.prod.yaml", yaml.safe_dump(nights))
    old = compose_contract(path).document
    # Every fifth has an overlay with a part that moves: under a dotted name, or as a $ref.
    strict = {"id": old["exposes"][0]["contract"]["invariants"][0]["id"], "check": "loan_id > 9"}
    stricter = yaml.safe_dump(
        {"exposes": [{"exposeId": "out_0", "contract": {"invariants": [strict]}}]}
    )
    env = {1: "live.eu", 2: "night"}.get(seed % 5)
    if env == "live.eu":
        _put(tmp_path, "c.fluid.live.eu.yaml", stricter)
    elif env == "night":
        _put(tmp_path, "night.yaml", "$ref: parts/night.yaml\n")
        _put(tmp_path, "parts/night.yaml", stricter)
    chosen_before = compose_contract(path, env).document if env else None
    # One of ten: only the overlay has a part that asks for a list, on an output by its name.
    # One of ten: the overlay takes it away, where the build applies changes no more.
    asks = "desk" if seed % 10 == 0 else "quiet" if takes_away else None
    if asks == "desk":
        reader = {"name": "night_desk", "type": "application", "audience": "internal"}
        change = {"consumers": [reader]}
        _put(tmp_path, "c.fluid.desk.yaml", "# the desk\n" + yaml.safe_dump(change))
    elif asks == "quiet":
        change = {"builds": [{"id": "capture", "properties": {"sink": {"changes": "append"}}}]}
        _put(tmp_path, "overlays/quiet.yaml", yaml.safe_dump(change))
    asked_before = compose_contract(path, asks).document if asks else None
    # Every tenth has a second whole contract under a name of an overlay, with its own
    # overlay: one of ten with the same id, one of ten with another.
    second = tmp_path / "c.fluid.v2.yaml" if seed % 10 in (4, 8) else None
    another = seed % 10 == 8
    if second:
        second_text = made.text.replace("library.loans", "library.cards") if another else made.text
        _put(tmp_path, second.name, second_text)
        _put(tmp_path, "c.fluid.v2.night.yaml", stricter)
        second_before = [compose_contract(second, of).document for of in (None, "night")]

    upgrade = plan_upgrade(path)

    assert upgrade is not None
    change = next(iter(upgrade.changes), None)
    assert change is not None
    new_text = change.new.decode("utf-8")
    upgrade.write()
    assert compose_contract(path).document == _expected(old)
    if second and another:  # left alone, and upgraded by a call of its own
        assert second.read_bytes() == second_text.encode("utf-8")
        assert (tmp_path / "c.fluid.v2.night.yaml").read_bytes() == stricter.encode("utf-8")
        assert second in [path for path, _env in upgrade.left]
        of_its_own = plan_upgrade(second)
        assert of_its_own is not None
        of_its_own.write()
        assert compose_contract(path).document == _expected(old)
    if second:  # judged as the contract it is
        assert compose_contract(second).document == _expected(second_before[0])
        night = {k: v for k, v in second_before[1].items() if k != "environments"}
        assert compose_contract(second, "night").document == _expected(night)
    listed = compose_contract(path).document.get("requiredExtensions", [])
    if env:
        chosen_before = {k: v for k, v in chosen_before.items() if k != "environments"}
        assert compose_contract(path, env).document == _expected(chosen_before, listed)
    if asks == "desk":
        assert (tmp_path / "c.fluid.desk.yaml").read_text().startswith("# the desk\n")
    if asks:
        asked_before = {k: v for k, v in asked_before.items() if k != "environments"}
        assert compose_contract(path, asks).document == _expected(asked_before, listed)
    for env, entry in old.get("environments", {}).items():
        base = {key: value for key, value in old.items() if key != "environments"}
        overlay = nights if seed % 3 == 0 and env == "prod" else {}
        chosen = _merged(_merged(base, entry), overlay)
        assert compose_contract(path, str(env)).document == _expected(chosen, listed)
        before, after = _leaves(_merged(base, overlay)), _leaves(chosen)
        said = upgrade.in_force[str(env)]
        changed = {at for at in {**before, **after} if before.get(at, at) != after.get(at, at)}
        assert all(any(f"{at}/".startswith(f"{place}/") for place in said) for at in changed)
        assert bool(said) == bool(changed)
    lost = comments(made.text) - comments(new_text)
    assert sorted(lost.elements()) == sorted(change.lost)
    assert new_text.startswith("\ufeff") == made.text.startswith("\ufeff")
    assert new_text.endswith("\n") == made.text.endswith("\n")
    assert ("\r\n" in new_text) == ("\r\n" in made.text)
    if "\r\n" in made.text:
        assert "\n" not in new_text.replace("\r\n", "")
    if not change.anew:
        assert not change.lost
        _kept_lines_are_there(made.text, new_text, made.movable)
    assert plan_upgrade(path) is None, "a second run changes nothing"


APPENDS = lambda: sink_contract(changes="append", primary_key=())  # noqa: E731
APPLY = "builds:\n  - id: ingest\n    properties: {sink: {changes: apply}}\n"
APPEND = "builds:\n  - id: ingest\n    properties: {sink: {changes: append}}\n"
AUDIENCE = "consumers:\n  - {name: night_desk, type: application, audience: internal}\n"


def _contract_with(folder: Path, made: Dict[str, Any], **overlays: str) -> Path:
    for name, text in overlays.items():
        _put(folder, f"overlays/{name}.yaml", text)
    return _put(folder, "c.fluid.yaml", yaml.safe_dump(made, sort_keys=False))


def _needs(path: Path, env: "str | None" = None) -> Any:
    return compose_contract(path, env).document.get("requiredExtensions")


class TestEachEnvironmentListsWhatItNeeds:
    def test_a_stream_that_only_an_overlay_adds(self, folder: Path) -> None:
        build = yaml.safe_load(yaml.safe_dump(STREAM["builds"][0]))
        made = batch_contract()
        outputs = [expose["exposeId"] for expose in made["exposes"]]
        build.update(id="orders", outputs=outputs[:1])
        overlay = "# live orders\n" + yaml.safe_dump({"builds": [build]}, sort_keys=False)
        path = _contract_with(folder, made, prod=overlay)

        assert _run("c.fluid.yaml", "--write") == 0

        assert _listed(path) == [] and _needs(path) is None
        assert _needs(path, "prod") == [ext.STREAMS]
        assert "# live orders\n" in (folder / "overlays" / "prod.yaml").read_text()

    def test_one_that_an_overlay_takes_away(self, folder: Path) -> None:
        made = {**sink_contract(changes="apply"), "privacy": {"minimumCell": 20}}
        path = _contract_with(folder, made, prod=APPEND)

        assert _run("c.fluid.yaml", "--write") == 0

        assert _needs(path) == [ext.PRIVACY, ext.STREAMS]
        assert _needs(path, "prod") == [ext.PRIVACY]
        assert _listed(folder / "overlays" / "prod.yaml") == [ext.PRIVACY]

    def test_one_that_needs_none_keeps_the_list_of_the_contract(self, folder: Path) -> None:
        """A list cannot be empty, so no overlay can take the whole list away."""
        path = _contract_with(folder, sink_contract(changes="apply"), prod=APPEND)

        assert _run("c.fluid.yaml", "--write") == 0

        assert _needs(path, "prod") == [ext.STREAMS]
        assert "requiredExtensions" not in (folder / "overlays" / "prod.yaml").read_text()

    def test_two_environments_that_need_different_lists(self, folder: Path) -> None:
        path = _contract_with(folder, APPENDS(), prod=APPLY, dev=AUDIENCE)

        assert _run("c.fluid.yaml", "--write") == 0

        assert _listed(path) == []
        assert _needs(path, "prod") == [ext.STREAMS]
        assert _needs(path, "dev") == [ext.PRIVACY]

    def test_the_list_stands_in_the_file_of_a_ref(self, folder: Path) -> None:
        part = _put(folder, "parts/prod.yaml", APPLY)
        path = _contract_with(folder, APPENDS(), prod="$ref: ../parts/prod.yaml\n")

        assert _run("c.fluid.yaml", "--write") == 0

        assert _listed(part) == [ext.STREAMS] and _needs(path, "prod") == [ext.STREAMS]

    def test_beside_a_ref_it_is_not_clear_where(
        self, folder: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _put(folder, "parts/name.yaml", "name: Loans in production\n")
        _contract_with(folder, APPENDS(), prod="$ref: ../parts/name.yaml\n" + APPLY)
        before = _tree(folder)

        assert _run("c.fluid.yaml", "--write") == 1

        err = capsys.readouterr().err
        assert "overlays/prod.yaml: this overlay needs another requiredExtensions list" in err
        assert _tree(folder) == before

    def test_the_environments_block_cannot_hold_a_list(self, folder: Path) -> None:
        """No contract gets here today: a part in that block is refused before. The list is
        refused all the same, should one ever."""
        from fluid_build.cli.contract_upgrade import _environment_lists

        path = folder / "c.fluid.yaml"
        said = {None: APPENDS(), "prod": sink_contract(changes="apply")}

        with pytest.raises(UpgradeRefused) as refused:
            _environment_lists(path, NEWEST, said, {}, {path: APPENDS()})

        assert f"--env prod needs requiredExtensions ['{ext.STREAMS}']" in str(refused.value)
        assert "overlays/prod.yaml or c.fluid.prod.yaml" in str(refused.value)

    def test_a_list_that_the_author_wrote_gets_the_rest_at_its_end(self, folder: Path) -> None:
        made = {**sink_contract(changes="apply"), "privacy": {"minimumCell": 20}}
        made["requiredExtensions"] = ["com.example.costs"]
        made["extensions"] = {"com.example.costs": {"centre": "library"}}
        path = _contract_with(folder, made)
        assert path.read_text().count("- com.example.costs\n") == 1

        assert _run("c.fluid.yaml", "--write") == 0

        text = path.read_text()
        assert _listed(path) == ["com.example.costs", ext.PRIVACY, ext.STREAMS]
        assert f"- com.example.costs\n- {ext.PRIVACY}\n" in text

    @pytest.mark.parametrize(
        "base, overlay",
        [
            ({"airflow": {}}, {"airflow": {"poolPerOutputTable": True}}),
            ({"airflow": {"poolPerOutputTable": True}}, {"airflow": {}}),
        ],
        ids=["the-base-wrote-it", "the-overlay-wrote-it"],
    )
    def test_an_empty_object_that_the_author_wrote_stays(
        self, folder: Path, base: Dict[str, Any], overlay: Dict[str, Any]
    ) -> None:
        made = {**APPENDS(), "orchestration": {"engine": "airflow", **base}}
        text = yaml.safe_dump({"orchestration": overlay})
        path = _contract_with(folder, made, prod=text)

        assert _run("c.fluid.yaml", "--write") == 0

        assert compose_contract(path, "prod").document["orchestration"]["airflow"] == {}


class TestAnEmptyObjectInsideAPartThatMoves:
    @pytest.mark.parametrize("env", [None, "prod"], ids=["the-contract", "with-an-overlay"])
    def test_it_goes_with_the_part(self, folder: Path, env: "str | None") -> None:
        """Nothing of it stays where the part was, and the upgrade is not refused for that."""
        upkeep = {"backend": "glue", "compaction": {}}
        made = APPENDS()
        made["exposes"][0]["iceberg"] = {"maintenance": upkeep}
        path = _contract_with(folder, made, **({"prod": "name: Loans\n"} if env else {}))

        assert _run("c.fluid.yaml", "--write") == 0

        expose = compose_contract(path, env).document["exposes"][0]
        assert "iceberg" not in expose
        held = expose["extensions"]["io.github.agenticstiger.forge.operations"]
        assert held["icebergMaintenance"] == upkeep


#: What stands beside contracts in repositories, and is none of their environments.
BESIDE = {
    "docker-compose.yaml": "version: '3.9'\nservices:\n  db: {image: postgres:16}\n",
    "dbt_project.yml": "name: shop\nversion: '1.0'\nprofile: shop\nmodel-paths: [models]\n",
    "schema.yml": "version: 2\nmodels:\n  - {name: loans, columns: [{name: loan_id}]}\n",
    "package.json": '{"name": "web", "version": "1.0.0", "scripts": {}}\n',
    "values.yaml": "replicaCount: 1\nimage: {tag: '1.2'}\n",
    "mkdocs.yml": "site_name: Loans\nnav:\n  - index.md\n",
    "ci.yml": "name: CI\non: [push]\njobs:\n  test: {runs-on: ubuntu-latest}\n",
    "empty.yaml": "",
}


class TestFilesThatStandBesideContracts:
    @pytest.mark.parametrize("suffix", [".yaml", ".yml"])
    def test_forges_own_files_are_no_environment(
        self, folder: Path, capsys: pytest.CaptureFixture[str], suffix: str
    ) -> None:
        _put(folder, "c.fluid.yaml", CONTRACT)
        own = {
            f"fluid.workspace{suffix}": "version: 1\n",
            f"fluid.compute{suffix}": "fluidComputePolicy: 1\nversion: 1\n",
            f"fluid.config{suffix}": "version: 1\n",
            f".fluidrc{suffix}": "version: 1\n",
            f"overlays/fluid.workspace{suffix}": "version: 1\n",
        }
        for name, text in own.items():
            _put(folder, name, text)
        before = _tree(folder)

        assert _run("c.fluid.yaml", "--write") == 0

        err = capsys.readouterr().err
        _untouched(folder, before, *own)
        assert not [name for name in own if name in err]

    @pytest.mark.parametrize("base", [CONTRACT, EXPECTED], ids=["to-upgrade", "on-the-newest"])
    def test_a_bare_file_that_gives_no_valid_contract_is_left_alone_and_named(
        self, folder: Path, capsys: pytest.CaptureFixture[str], base: str
    ) -> None:
        _put(folder, "c.fluid.yaml", base)
        _put(folder, "notes.yml", "version: 2\n")
        before = _tree(folder)

        assert _run("c.fluid.yaml", "--write") == 0

        err = capsys.readouterr().err
        _untouched(folder, before, "notes.yml")
        (said,) = [line for line in err.splitlines() if "notes.yml" in line]
        assert "--env notes" in said and "is not of type 'string'" in said

    def test_the_usual_files_do_not_stop_the_upgrade(self, folder: Path) -> None:
        path = _put(folder, "c.fluid.yaml", CONTRACT)
        for name, text in BESIDE.items():
            _put(folder, name, text)
        before = _tree(folder)

        assert _run("c.fluid.yaml", "--write") == 0

        _untouched(folder, before, *BESIDE)
        assert path.read_text(encoding="utf-8") == EXPECTED

    @pytest.mark.parametrize("name", ["overlays/notes.yaml", "c.fluid.notes.yaml"])
    def test_one_by_its_place_or_name_stays_an_environment(
        self, folder: Path, capsys: pytest.CaptureFixture[str], name: str
    ) -> None:
        _put(folder, "c.fluid.yaml", CONTRACT)
        _put(folder, name, "version: 2\n")
        before = _tree(folder)

        assert _run("c.fluid.yaml", "--write") == 1

        assert "env notes" in capsys.readouterr().err and _tree(folder) == before


_HEAD = CONTRACT[: CONTRACT.index("    contract:\n")]
_SHAPE = "    contract:\n      schema:\n        - {name: loan_id, type: integer}  # the key\n"
_UPKEEP = (
    "      maintenance:  # the upkeep\n"
    "        backend: glue\n"
    "        roleArn: arn:aws:iam::000000000000:role/upkeep\n"
    "        expireSnapshots: {olderThan: P7D, retainLast: 5}  # a week\n"
)
_BUILD = (
    "builds:\n"
    "  - id: load\n"
    "    pattern: embedded-logic\n"
    "    engine: {engine}\n"
    "    properties:\n"
    "      sql: SELECT 1 AS loan_id\n"
    "      parameters:\n"
)


class TestAPartThatGetsAnotherName:
    """``maintenance`` is ``icebergMaintenance`` in its extension, ``spark`` is ``parameters``:
    the lines move, and the key alone is renamed."""

    @pytest.mark.parametrize(
        "text, said",
        [
            (
                _HEAD + "    iceberg:\n" + _UPKEEP + _SHAPE,
                [
                    "icebergMaintenance:  # the upkeep\n",
                    "{olderThan: P7D, retainLast: 5}  # a week",
                ],
            ),
            (
                CONTRACT.replace(
                    "  - exposeId: loans   # one row per loan\n    kind: table\n",
                    "  - iceberg:\n" + _UPKEEP + "    exposeId: loans\n    kind: table\n",
                ),
                ["icebergMaintenance:  # the upkeep\n", "\n  -\n    exposeId: loans\n"],
            ),
            (
                _HEAD
                + _SHAPE
                + _BUILD.format(engine="spark")
                + "        spark:  # where Spark runs\n          runtime: local  # on a desk\n",
                ["parameters:  # where Spark runs\n", "runtime: local  # on a desk\n"],
            ),
        ],
        ids=["maintenance", "after-a-dash", "spark"],
    )
    def test_its_lines_move_and_are_not_written_anew(
        self, folder: Path, capsys: pytest.CaptureFixture[str], text: str, said: "list[str]"
    ) -> None:
        path = _put(folder, "c.fluid.yaml", text)

        assert _run("c.fluid.yaml", "--write") == 0

        err = capsys.readouterr().err
        written = path.read_text(encoding="utf-8")
        assert "written anew" not in err and "not kept" not in err
        assert not [line for line in said if line not in written]

    def test_the_management_of_a_flink_job_moves_as_lines(
        self, folder: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The repository's own example, as a contract of 0.7.7."""
        example = Path(__file__).parents[2] / "examples/flink-iceberg/contract.fluid.yaml"
        text = re.sub(r"fluidVersion: .*", 'fluidVersion: "0.7.7"', example.read_text("utf-8"))
        path = _put(folder, "c.fluid.yaml", text)

        assert _run("c.fluid.yaml", "--write") == 0

        assert "written anew" not in capsys.readouterr().err
        assert "flinkManagement: operator\n" in path.read_text(encoding="utf-8")


# ── what protects data ────────────────────────────────────────────────────────


def _protection(contract: Dict[str, Any]) -> Dict[str, Any]:
    """Who may read what of a composed contract, in either version: each mask in its order, each
    consumer, the owner's rules and each data profile. Read here anew, without the package."""

    def held(node: Dict[str, Any], topic: str) -> Dict[str, Any]:
        return (node.get("extensions") or {}).get(f"io.github.agenticstiger.forge.{topic}", {})

    outputs = {}
    for expose in contract["exposes"]:
        ours, profile = held(expose, "privacy"), held(expose, "profiles")
        core = (expose.get("policy") or {}).get("privacy") or {}
        masks = list(core.get("masking", []))
        extra = ours.get("masking", [])
        total = len(masks) + len(extra)
        at = ours.get("maskingPositions", range(len(masks), total))
        placed = dict(zip(at, extra, strict=True))
        rest = iter(masks)
        outputs[expose["exposeId"]] = {
            "masks": [placed[i] if i in placed else next(rest) for i in range(total)],
            "key": ours.get("contributorKey", core.get("contributorKey")),
            "sums": ours.get("sensitiveSums", core.get("sensitiveSums")),
            "kind": profile.get("kind", expose["kind"]),
            "profile": profile.get("profile", expose.get("profile")),
        }
    consumers = {
        each["name"]: [
            held(each, "privacy").get(label, each.get(label)) for label in ("audience", "clearance")
        ]
        for each in contract.get("consumers", [])
    }
    rules = held(contract, "privacy").get("privacy", contract.get("privacy"))
    return {"outputs": outputs, "consumers": consumers, "rules": rules}


PROTECTED = """\
fluidVersion: 0.7.7
kind: DataProduct
id: library.loans
name: Library loans
metadata: {owner: {team: library}}
consumers:
  - name: city
    type: dashboard
    # never more than this
    clearance: public
    audience: external
  - name: desk
    type: application
exposes:
  - exposeId: loans
    kind: table
    binding: {platform: local, format: csv, location: {path: out/loans.csv}}
    contract:
      schema:
        - {name: loan_id, type: integer}
        - {name: card, type: string}
        - {name: day, type: date}
        - {name: shelf, type: string}
    policy:
      privacy:
        masking:
          - column: day   # the day tells who it was
            strategy: shift
            params: {maxDays: 90}
          - column: card
            strategy: hash
          - column: loan_id
            strategy: scale
  - exposeId: loans_profile
    version: 1.0.0
    # only numbers
    kind: data_profile  # never a row
    binding: {platform: local, format: json, location: {path: out/profile}}
    profile:
      source: loans
      window: {mode: snapshot}
      columns: [{name: shelf, domain: category}]
      families: [histogram]
      disclosure: {minCellSize: 10, differencing: accepted}
"""


class TestWhatProtectsData:
    """Masks, clearances, rules for releases and data profiles: an upgrade moves each of them, or
    it writes nothing."""

    def test_each_moves_and_the_rest_of_the_text_stays(self, folder: Path) -> None:
        path = _put(folder, "c.fluid.yaml", PROTECTED)
        before = _protection(compose_contract(path).document)

        assert _run("c.fluid.yaml", "--write") == 0

        text = path.read_text(encoding="utf-8")
        new = compose_contract(path).document
        assert _protection(new) == before
        assert _listed(path) == [ext.PRIVACY, ext.PROFILES]
        held = new["exposes"][0]["extensions"][ext.PRIVACY]
        assert held["maskingPositions"] == [0, 2]
        for comment in ("# never more than this", "# the day tells who", "# only numbers"):
            assert comment in text
        assert "    version: 1.0.0\n    kind: other\n    binding: {platform" in text
        assert "kind: data_profile  # never a row\n" in text
        assert main(["validate", "c.fluid.yaml"]) == 0

    def test_a_profile_whose_kind_follows_the_dash(self, folder: Path) -> None:
        text = PROTECTED.replace("  - exposeId: loans_profile\n", "").replace(
            "    version: 1.0.0\n    # only numbers\n    kind: data_profile  # never a row\n",
            "  - kind: data_profile  # never a row\n"
            "    exposeId: loans_profile\n    version: 1.0.0\n",
        )
        path = _put(folder, "c.fluid.yaml", text)

        assert _run("c.fluid.yaml", "--write") == 0

        assert "  - kind: other\n    exposeId: loans_profile\n" in path.read_text("utf-8")

    def test_an_overlay_that_changes_a_clearance_and_a_mask(self, folder: Path) -> None:
        path = _put(folder, "c.fluid.yaml", PROTECTED)
        _put(
            folder,
            "overlays/prod.yaml",
            "consumers:\n"
            "  - {name: city, clearance: internal}\n"
            "exposes:\n"
            "  - exposeId: loans\n"
            "    policy: {privacy: {masking: [{strategy: shift, params: {maxDays: 400}}]}}\n",
        )
        before = {env: _protection(compose_contract(path, env).document) for env in (None, "prod")}
        assert before["prod"]["consumers"]["city"] == ["external", "internal"]
        assert before["prod"]["outputs"]["loans"]["masks"][0]["params"] == {"maxDays": 400}

        assert _run("c.fluid.yaml", "--write") == 0

        for env, wanted in before.items():
            assert _protection(compose_contract(path, env).document) == wanted

    @pytest.mark.parametrize(
        "masking",
        [
            "[{}, {}, {params: {family: one}}]",
            "[{column: day, strategy: hash, params: {maxDays: null}}]",
            "[{}, {strategy: shift}]",
            "[{}, {}, {}, {column: loan_id, strategy: shift}]",
        ],
        ids=["no-strategy", "another-strategy", "a-core-mask-distorts", "one-more"],
    )
    def test_an_overlay_that_would_lose_a_mask_is_refused_or_says_the_same(
        self, folder: Path, capsys: pytest.CaptureFixture[str], masking: str
    ) -> None:
        path = _put(folder, "c.fluid.yaml", PROTECTED)
        overlay = f"exposes: [{{exposeId: loans, policy: {{privacy: {{masking: {masking}}}}}}}]\n"
        _put(folder, "overlays/prod.yaml", overlay)
        files = _tree(folder)
        before = {env: _protection(compose_contract(path, env).document) for env in (None, "prod")}

        if _run("c.fluid.yaml", "--write") != 0:
            assert _tree(folder) == files
            assert "prod" in capsys.readouterr().err
            return
        for env, wanted in before.items():
            assert _protection(compose_contract(path, env).document) == wanted

    def test_a_ref_file_that_holds_an_output_takes_its_masks(self, folder: Path) -> None:
        head, output = PROTECTED.split("  - exposeId: loans\n")
        output, profile = output.split("  - exposeId: loans_profile\n")
        lines = ["exposeId: loans", *(line[4:] for line in output.splitlines())]
        part = _put(folder, "parts/loans.yaml", "\n".join(lines) + "\n")
        root = head + "  - $ref: ./parts/loans.yaml\n  - exposeId: loans_profile\n" + profile
        path = _put(folder, "c.fluid.yaml", root)
        before = _protection(compose_contract(path).document)

        assert _run("c.fluid.yaml", "--write") == 0

        assert _protection(compose_contract(path).document) == before
        assert f"{ext.PRIVACY}:" in part.read_text(encoding="utf-8")
        assert "- $ref: ./parts/loans.yaml" in path.read_text(encoding="utf-8")

    @pytest.mark.parametrize("member", ["policy", "consumers"])
    def test_a_ref_file_with_the_masks_or_the_consumers_alone(
        self, folder: Path, capsys: pytest.CaptureFixture[str], member: str
    ) -> None:
        document = yaml.safe_load(PROTECTED)
        owner = document["exposes"][0] if member == "policy" else document
        _put(folder, "part.yaml", yaml.safe_dump(owner[member], sort_keys=False))
        owner[member] = {"$ref": "./part.yaml"}
        path = _put(folder, "c.fluid.yaml", yaml.safe_dump(document, sort_keys=False))
        files, before = _tree(folder), _protection(compose_contract(path).document)

        code = _run("c.fluid.yaml", "--write")

        if member == "policy":  # the extension belongs to the output, in the other file
            assert code == 1 and _tree(folder) == files
            assert "part.yaml" in capsys.readouterr().err
        else:
            assert code == 0 and _protection(compose_contract(path).document) == before

    def test_a_whole_contract_as_an_overlay_keeps_its_own(self, folder: Path) -> None:
        path = _put(folder, "c.fluid.yaml", PROTECTED)
        stricter = PROTECTED.replace("clearance: public", "clearance: internal").replace(
            "{maxDays: 90}", "{maxDays: 365}"
        )
        overlay = _put(folder, "c.fluid.prod.yaml", stricter)
        before = [
            _protection(compose_contract(*each).document)
            for each in ((path,), (path, "prod"), (overlay,))
        ]
        assert before[0] != before[1] == before[2]

        assert _run("c.fluid.yaml", "--write") == 0

        after = [
            _protection(compose_contract(*each).document)
            for each in ((path,), (path, "prod"), (overlay,))
        ]
        assert after == before
        assert _listed(overlay) == [ext.PRIVACY, ext.PROFILES]

    @pytest.mark.parametrize(
        "entry",
        [
            "consumers: [{name: city, clearance: restricted}]",
            "privacy: {minimumCell: 10}",
            "exposes: [{exposeId: loans, policy: {privacy: {masking: []}}}]",
            "exposes: [{exposeId: loans_profile, kind: table}]",
        ],
        ids=["clearance", "rules", "masks", "kind"],
    )
    def test_the_block_of_the_contract_changes_no_protection(
        self, folder: Path, entry: str
    ) -> None:
        _put(folder, "c.fluid.yaml", f"{PROTECTED}environments:\n  prod:\n    {entry}\n")
        files = _tree(folder)

        assert _run("c.fluid.yaml", "--write") == 1
        assert _tree(folder) == files

    @pytest.mark.parametrize(
        "old, new",
        [
            ("kind: data_profile  # never a row", "kind: table"),
            ("    profile:\n      source: loans\n", "    docs:\n      source: loans\n"),
        ],
        ids=["a-table-with-a-profile", "a-profile-without-its-rules"],
    )
    def test_half_a_profile_is_refused(self, folder: Path, old: str, new: str) -> None:
        assert old in PROTECTED
        _put(folder, "c.fluid.yaml", PROTECTED.replace(old, new))
        files = _tree(folder)

        assert _run("c.fluid.yaml", "--write") == 1
        assert _tree(folder) == files

    @pytest.mark.parametrize("seed", range(150))
    def test_no_environment_loses_a_mask_or_a_clearance(self, tmp_path: Path, seed: int) -> None:
        """Made-up overlays change masks by their place in the list, with and without the words
        that say what a mask is, and consumers by name. Either every environment reads as
        before, or nothing is written."""
        rng = random.Random(f"protect {seed}")
        made = yaml.safe_load(PROTECTED)
        del made["exposes"][1]
        protect(rng, made)
        path = _put(tmp_path, "c.fluid.yaml", yaml.safe_dump(made, sort_keys=False))
        for env in ("prod", "eu"):
            _put(tmp_path, f"overlays/{env}.yaml", yaml.safe_dump(_change(rng, made)))
        envs = (None, "prod", "eu")
        before = {env: _protection(compose_contract(path, env).document) for env in envs}
        files = _tree(tmp_path)

        try:
            upgrade = plan_upgrade(path)
        except UpgradeRefused:
            assert _tree(tmp_path) == files
            return
        assert upgrade is not None
        upgrade.write()
        for env, wanted in before.items():
            assert _protection(compose_contract(path, env).document) == wanted, env

    def test_the_made_up_overlays_are_written_and_refused(self, tmp_path: Path) -> None:
        """Both happen, so that the test above judges something."""
        counts = {"written": 0, "refused": 0, "distorting": 0}
        for seed in range(60):
            rng = random.Random(f"protect {seed}")
            made = yaml.safe_load(PROTECTED)
            del made["exposes"][1]
            protect(rng, made)
            folder = tmp_path / str(seed)
            path = _put(folder, "c.fluid.yaml", yaml.safe_dump(made, sort_keys=False))
            for env in ("prod", "eu"):
                change = _change(rng, made)
                masks = change["exposes"][0]["policy"]["privacy"]["masking"]
                counts["distorting"] += any(m.get("strategy") in DISTORTING for m in masks)
                _put(folder, f"overlays/{env}.yaml", yaml.safe_dump(change))
            try:
                plan_upgrade(path)
                counts["written"] += 1
            except UpgradeRefused:
                counts["refused"] += 1
        assert min(counts.values()) > 5, counts


def _change(rng: random.Random, made: Dict[str, Any]) -> Dict[str, Any]:
    """An overlay of ``made``: some masks by their place, and some consumers."""
    privacy = (made["exposes"][0].get("policy") or {}).get("privacy") or {}
    there = privacy.get("masking", [])
    masks: list = []
    for old in there[: rng.randint(1, 3)]:
        change: Dict[str, Any] = {}
        if rng.random() < 0.7:
            change["strategy"] = old["strategy"]
        if old["strategy"] == "shift" and rng.random() < 0.6:
            change["params"] = {"maxDays": rng.randint(60, 400)}
        if rng.random() < 0.15:
            change = mask(rng, old["column"])
        masks.append(change)
    if len(masks) == len(there) and rng.random() < 0.3:
        masks.append(mask(rng, "day"))
    out: Dict[str, Any] = {
        "exposes": [{"exposeId": "loans", "policy": {"privacy": {"masking": masks}}}]
    }
    if rng.random() < 0.6:
        names = [each["name"] for each in made["consumers"]]
        out["consumers"] = [{**consumer(rng, 0), "name": name} for name in names[:1]]
    return out


# ── what the moved contract has to list ───────────────────────────────────────


def _listed(path: Path) -> Any:
    return yaml.safe_load(path.read_text(encoding="utf-8")).get("requiredExtensions", [])


class TestWhatTheMovedContractLists:
    """``requiredExtensions`` names an extension only for a part that a tool which does not
    know it would build something else without."""

    @pytest.mark.parametrize(
        "made, listed",
        [
            (lambda: copy.deepcopy(STREAM), [ext.STREAMS]),
            (lambda: sink_contract(changes="apply"), [ext.STREAMS]),
            (lambda: sink_contract(changes="append", primary_key=()), []),
            (batch_contract, []),
        ],
        ids=["a stream", "changes: apply", "changes: append", "Spark settings alone"],
    )
    def test_it_lists_what_the_parts_ask_for(self, folder: Path, made: Any, listed: Any) -> None:
        path = _put(folder, "c.fluid.yaml", yaml.safe_dump(made(), sort_keys=False))

        assert _run("c.fluid.yaml", "--write") == 0

        assert compose_contract(path).document["fluidVersion"] == NEWEST
        assert _listed(path) == listed

    def test_a_whole_contract_under_an_overlays_name_has_a_list_of_its_own(
        self, folder: Path
    ) -> None:
        base = yaml.safe_dump(sink_contract(changes="append", primary_key=()), sort_keys=False)
        path = _put(folder, "c.fluid.yaml", base)
        applying = yaml.safe_dump(sink_contract(changes="apply"), sort_keys=False)
        overlay = _put(folder, "c.fluid.prod.yaml", applying)

        assert _run("c.fluid.yaml", "--write") == 0

        assert _listed(overlay) == [ext.STREAMS]
        assert _listed(path) == []
        assert compose_contract(path).document.get("requiredExtensions") is None
        assert compose_contract(path, "prod").document["requiredExtensions"] == [ext.STREAMS]
        assert compose_contract(overlay).document["requiredExtensions"] == [ext.STREAMS]
