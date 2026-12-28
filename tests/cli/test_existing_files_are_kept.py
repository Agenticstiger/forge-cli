# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A command that makes a contract from something else never writes over a file that holds
something else, unless ``--force`` is given: every such command, through the command line."""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
from pathlib import Path
from typing import Callable, Dict, List, Tuple

import pytest

from fluid_build.cli import main as fluid

FIXTURES = Path(__file__).resolve().parents[1]
MINE = "somebody has worked on this\n"


def _put(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _singer(folder: Path) -> None:
    stream = {
        "tap_stream_id": "loans",
        "stream": "loans",
        "schema": {"properties": {"loan_id": {"type": "integer"}}},
        "metadata": [{"breadcrumb": [], "metadata": {"selected": True}}],
    }
    _put(folder / "catalog.json", json.dumps({"streams": [stream]}))


def _meltano(folder: Path) -> None:
    extractor = "  - name: tap-postgres\n    select: ['public.loans.*']\n"
    _put(folder / "meltano.yml", f"plugins:\n  extractors:\n{extractor}")


def _dlt(folder: Path) -> None:
    state = {"schemas": {"loans": {}}, "source_name": "library", "dataset_name": "lib"}
    _put(Path.home() / ".dlt" / "pipelines" / "library" / "state.json", json.dumps(state))


def _dbt(folder: Path) -> None:
    _put(folder / "shop" / "dbt_project.yml", "name: jaffle_shop\nversion: '1.0'\n")
    manifest = FIXTURES / "cli" / "fixtures" / "dbt_manifests" / "manifest_v12.json"
    (folder / "shop" / "target").mkdir()
    shutil.copy(manifest, folder / "shop" / "target" / "manifest.json")


def _pyspark(folder: Path) -> None:
    job = (
        "from pyspark.sql import SparkSession\n"
        "spark = SparkSession.builder.getOrCreate()\n"
        'df = spark.read.parquet("s3://library/raw/loans")\n'
        'df.write.mode("overwrite").parquet("s3://library/gold/loans")\n'
    )
    _put(folder / "jobs" / "loans.py", job)


def _sql(folder: Path) -> None:
    _put(folder / "plants.sql", "SELECT plant_id FROM raw.plants\n")


def _odcs(folder: Path) -> None:
    shutil.copy(FIXTURES / "fixtures" / "odcs" / "contract-minimal.yaml", folder / "in.yaml")


def _ddl(folder: Path) -> None:
    columns = "loan_id INTEGER PRIMARY KEY, title VARCHAR(20) NOT NULL"
    _put(folder / "loans.sql", f"CREATE TABLE loans ({columns});\n")


def _intent(folder: Path) -> None:
    from fluid_build.forge_datamodel.from_intent.intent_loader import render_intent_example

    _put(folder / "intent.yaml", render_intent_example("retail"))


def _database(folder: Path) -> None:
    connection = sqlite3.connect(folder / "library.db")
    connection.execute("create table loans(loan_id integer primary key, title text not null)")
    connection.execute("create table shelves(shelf_id integer primary key, room text)")
    connection.commit()
    connection.close()


def _nothing(folder: Path) -> None:
    pass


_MODEL = ["forge", "data-model"]
_OUT = ["-o", "mine.fluid.yaml", "--deterministic"]
_DDL = [*_MODEL, "from-ddl", "--ddl", "loans.sql", "--source-type", "postgres", *_OUT]
_BESIDE = ["--emit-ddl-dir", "ddl", "--emit-dimensional-variants", "variants"]
_SQLITE = ["--source", "sqlite", "--uri", "sqlite:///library.db"]

_BLUEPRINT = ["market", "--blueprint-id", "fluid.starter", "--instantiate"]
_BLUEPRINT += ["--params", '{"product_name": "loans", "domain": "library"}']

#: Every command, how its input is made, and how many files it writes (0: it varies).
COMMANDS: Dict[str, Tuple[Callable[[Path], None], List[str], int]] = {
    "singer": (_singer, ["import", "singer", "catalog.json"], 1),
    "meltano": (_meltano, ["import", "meltano", "."], 1),
    "dlt": (_dlt, ["import", "dlt", "library"], 1),
    "dbt": (_dbt, ["import", "dbt", "shop"], 1),
    "dbt-split": (
        _dbt,
        ["import", "dbt", "shop", "--split-by", "folder", "--out", "out"],
        4,
    ),
    "pyspark": (_pyspark, ["import", "pyspark", "jobs"], 1),
    "folder-scan": (_sql, ["import", "--yes"], 1),
    "folder-scan-dbt": (_dbt, ["import", "--yes", "--dir", "shop"], 1),
    "odcs": (_odcs, ["odcs", "import", "in.yaml", "-o", "mine.fluid.yaml"], 1),
    "odps": (_odcs, ["odps", "import", "in.yaml", "--lenient", "-o", "mine.fluid.yaml"], 1),
    "from-ddl": (
        _ddl,
        [*_DDL, "--technique", "dimensional", *_BESIDE],
        0,  # as many as the model has
    ),
    "from-intent": (
        _intent,
        [*_MODEL, "from-intent", "intent.yaml", *_OUT, "--allow-semantic-warnings"],
        4,
    ),
    "from-source": (_database, [*_MODEL, "from-source", *_SQLITE, *_OUT], 1),
    "discover": (_database, ["init", "--discover", "sqlite:///library.db", "--yes"], 2),
    "product-new": (_nothing, ["product-new", "--id", "gold.loans"], 1),
    "blueprint": (_nothing, [*_BLUEPRINT, "--output", "mine.fluid.json"], 1),
}
#: Commands whose flag names the file itself, where a directory or a link can be named.
NAMED = {
    "singer": ["import", "singer", "catalog.json", "--out", "mine.fluid.yaml"],
    "odcs": COMMANDS["odcs"][1],
    "odps": COMMANDS["odps"][1],
    "from-ddl": _DDL,
    "from-source": COMMANDS["from-source"][1],
}


@pytest.fixture
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    work = tmp_path / "work"
    home.mkdir()
    work.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(work)
    return work


def _run(argv: List[str]) -> int:
    try:
        return int(fluid(argv) or 0)
    except SystemExit as stopped:
        return int(stopped.code or 0)


def _squeezed(text: str) -> str:
    """``text`` without colours, the frame of a box and white space, in lower case: a box or a
    console breaks a long line anywhere, also inside a name."""
    text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", text)
    return re.sub(r"[\s│╭╮╰╯─]", "", text).lower()


class _Said:
    """What a command has printed since the last look: ``"a sentence" in said``."""

    def __init__(self, capsys: pytest.CaptureFixture) -> None:
        self.raw = "".join(capsys.readouterr())

    def __contains__(self, sentence: str) -> bool:
        return _squeezed(sentence) in _squeezed(self.raw)


def _files(folder: Path) -> Dict[str, bytes]:
    """The files in ``folder``, without the records of a run (``.fluid``)."""
    return {
        str(path.relative_to(folder)): path.read_bytes()
        for path in sorted(folder.rglob("*"))
        if path.is_file() and ".fluid" not in path.relative_to(folder).parts
    }


def _made(folder: Path, name: str) -> List[Path]:
    """The files ``name`` writes into ``folder``, after its first run."""
    make, argv, count = COMMANDS[name]
    make(folder)
    before = set(_files(folder))
    assert _run(argv) == 0
    made = [folder / path for path in _files(folder) if path not in before]
    assert made and len(made) == (count or len(made)), made
    return made


@pytest.mark.parametrize("name", COMMANDS)
def test_one_file_with_other_content_stops_the_whole_command(
    folder: Path, capsys: pytest.CaptureFixture, name: str
) -> None:
    made = _made(folder, name)
    for path in made[:-1]:
        path.unlink()  # so that a half import would show
    made[-1].write_text(MINE, encoding="utf-8")
    before = _files(folder)
    capsys.readouterr()

    assert _run(COMMANDS[name][1]) == 1

    assert _files(folder) == before
    said = _Said(capsys)
    assert "refusing to overwrite 1 existing file(s)" in said
    assert made[-1].name in said.raw and "--force" in said  # the name in one piece


@pytest.mark.parametrize("name", COMMANDS)
def test_the_same_import_again_is_no_reason_to_stop(folder: Path, name: str) -> None:
    _made(folder, name)
    before = _files(folder)

    assert _run(COMMANDS[name][1]) == 0

    assert _files(folder) == before  # the time of the run in a contract included


@pytest.mark.parametrize("name", COMMANDS)
def test_force_overwrites_and_says_what(
    folder: Path, capsys: pytest.CaptureFixture, name: str
) -> None:
    made = _made(folder, name)
    first = _files(folder)
    for path in made:
        path.write_text(MINE, encoding="utf-8")
    capsys.readouterr()

    assert _run([*COMMANDS[name][1], "--force"]) == 0

    after = _files(folder)
    assert set(after) == set(first) and MINE.encode() not in after.values()
    said = _Said(capsys)
    assert "replace" in said
    assert all(path.name in said for path in made)


@pytest.mark.parametrize("name", NAMED)
def test_a_link_is_refused_with_force_too_and_the_message_names_the_file(
    folder: Path, capsys: pytest.CaptureFixture, name: str
) -> None:
    COMMANDS[name][0](folder)
    real = folder / "real.yaml"
    real.write_text(MINE, encoding="utf-8")
    (folder / "mine.fluid.yaml").symlink_to(real)
    before = _files(folder)

    for extra in ([], ["--force"]):
        capsys.readouterr()
        assert _run([*NAMED[name], *extra]) == 1
        assert _files(folder) == before
        said = _Said(capsys)
        assert "is a link: name the file it leads to" in said and "real.yaml" in said


@pytest.mark.parametrize("name", [name for name in NAMED if name != "singer"])
def test_a_directory_as_the_output_is_refused_and_leaves_no_half(folder: Path, name: str) -> None:
    COMMANDS[name][0](folder)
    (folder / "mine.fluid.yaml").mkdir()
    before = _files(folder)

    assert _run(NAMED[name]) == 1

    assert _files(folder) == before


def test_one_contract_goes_into_the_directory_out_names(folder: Path) -> None:
    _singer(folder)
    (folder / "contracts").mkdir()

    assert _run(["import", "singer", "catalog.json", "--out", "contracts"]) == 0

    assert len(list((folder / "contracts").glob("contract.*.fluid.yaml"))) == 1


@pytest.mark.parametrize("name", ["from-ddl", "from-source", "discover", "singer"])
def test_a_dry_run_says_what_would_be_refused_and_writes_nothing(
    folder: Path, capsys: pytest.CaptureFixture, name: str
) -> None:
    made = _made(folder, name)
    made[0].write_text(MINE, encoding="utf-8")
    before = _files(folder)
    capsys.readouterr()

    assert _run([*COMMANDS[name][1], "--dry-run"]) == 0

    assert _files(folder) == before
    assert "refused without --force" in _Said(capsys)


@pytest.mark.parametrize(
    "command", [["from-ddl", "--ddl", "loans.sql", "--source-type", "postgres"], ["from-source"]]
)
def test_nothing_that_may_cost_something_is_asked_for_a_file_that_is_there(
    folder: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture, command: List[str]
) -> None:
    from fluid_build.cli import forge_data_model

    def asked(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("asked")

    monkeypatch.setattr(forge_data_model, "_build_session", asked)
    monkeypatch.setattr(forge_data_model, "_build_catalog_adapter", asked)
    _ddl(folder)
    (folder / "mine.fluid.yaml").write_text(MINE, encoding="utf-8")
    paid = ["--llm-provider", "openai"] if command[0] == "from-ddl" else ["--source", "glue"]
    argv = [*_MODEL, *command, *paid]

    assert _run([*argv, "-o", "mine.fluid.yaml"]) == 1
    assert "which may cost something, so nothing was asked" in _Said(capsys)

    # What --force would not replace either is not asked for.
    (folder / "link.yaml").symlink_to(folder / "mine.fluid.yaml")
    assert _run([*argv, "-o", "link.yaml", "--force"]) == 1
    assert "link.yaml is a link: name the file it leads to" in _Said(capsys)


@pytest.mark.parametrize(
    "argv",
    [["--template", "starter"], ["--offline"], ["--blank"]],
    ids=lambda argv: argv[0],
)
def test_a_scaffold_replaces_nothing(
    folder: Path, capsys: pytest.CaptureFixture, argv: List[str]
) -> None:
    contract = folder / "p" / "contract.fluid.yaml"
    _put(contract, MINE)
    before = _files(folder)

    assert _run(["forge", *argv, "--target-dir", "p", "--non-interactive", "--yes"]) == 1

    assert _files(folder) == before
    assert "contract.fluid.yaml already exists in p" in _Said(capsys)


def test_init_takes_force_for_discover_only(folder: Path, capsys: pytest.CaptureFixture) -> None:
    assert _run(["init", "p", "--blank", "--yes", "--force"]) == 1

    assert _files(folder) == {}
    assert "--force applies to `fluid init --discover`" in _Said(capsys)


def test_a_template_does_not_replace_a_readme(folder: Path, capsys: pytest.CaptureFixture) -> None:
    _put(folder / "p" / "README.md", MINE)
    before = _files(folder)
    argv = ["forge", "--template", "starter", "--target-dir", "p", "--non-interactive", "--yes"]

    assert _run([*argv, "--dry-run"]) == 0
    assert "README.md already exists in p" in _Said(capsys)
    assert _run(argv) == 1
    assert _files(folder) == before


def test_what_a_review_edits_replaces_the_runs_own_files_and_an_unreadable_edit_stays(
    folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    editor = folder.parent / "editor"
    sidecar = folder / "mine.fluid.yaml.model.json"
    _ddl(folder)

    def edits(line: str) -> None:
        editor.write_text(f"#!/bin/sh\n{line}\n", encoding="utf-8")
        editor.chmod(0o755)

    monkeypatch.setenv("EDITOR", str(editor))
    edits(":")
    assert _run([*_DDL, "--review"]) == 0
    edits('sed -i.bak "s/loans/lendings/g" "$1" && rm "$1.bak"')
    assert _run([*_DDL, "--review"]) == 0  # the files of the first run are its own
    assert "lendings" in (folder / "mine.fluid.yaml").read_text(encoding="utf-8")

    edits('echo "{ half an edit" > "$1"')
    assert _run([*_DDL, "--review", "--force"]) == 0
    assert sidecar.read_text(encoding="utf-8") == "{ half an edit\n"

    edits('rm "$1"')
    for _again in range(2):  # over the unreadable edit, then over the run's own file
        assert _run([*_DDL, "--review", "--force"]) == 0
        assert "hub_loans" in sidecar.read_text(encoding="utf-8")


def test_the_file_a_review_replaced_is_said_to_be_replaced(
    folder: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    monkeypatch.setenv("EDITOR", "true")
    _ddl(folder)
    (folder / "mine.fluid.yaml.model.json").write_text(MINE, encoding="utf-8")

    assert _run([*_DDL, "--review", "--force"]) == 0

    said = _Said(capsys)
    assert "Replaced logical sidecar mine.fluid.yaml.model.json" in said
    assert "Wrote contract mine.fluid.yaml" in said


def test_a_review_that_names_a_new_file_over_another_says_what_was_written(
    folder: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    editor = folder.parent / "editor"
    editor.write_text('#!/bin/sh\nsed -i.bak "s/loans/lendings/g" "$1" && rm "$1.bak"\n')
    editor.chmod(0o755)
    monkeypatch.setenv("EDITOR", str(editor))
    _ddl(folder)
    _put(folder / "ddl" / "hub_lendings.sql", MINE)

    assert _run([*_DDL, "--emit-ddl-dir", "ddl", "--review"]) == 1

    said = _Said(capsys)
    assert "hub_lendings.sql" in said and "Nothing was written" not in said
    assert "Only mine.fluid.yaml.model.json, which you have just edited, was written" in said
    assert (folder / "ddl" / "hub_lendings.sql").read_text(encoding="utf-8") == MINE
    assert not (folder / "mine.fluid.yaml").exists()


def test_what_lies_beside_the_contract_is_called_by_its_name(
    folder: Path, capsys: pytest.CaptureFixture
) -> None:
    _made(folder, "from-ddl")
    said = _Said(capsys)
    assert "Wrote dimensional variant variants/mine.star.model.json" in said
    assert "Wrote logical sidecar mine.fluid.yaml.model.json" in said
    assert "Wrote DDL file ddl/" in said


def test_a_link_among_the_ddl_files_is_refused_and_no_traceback(
    folder: Path, capsys: pytest.CaptureFixture
) -> None:
    ddl = next(path for path in _made(folder, "from-ddl") if path.suffix == ".sql")
    real = folder / "real.sql"
    real.write_text(MINE, encoding="utf-8")
    ddl.unlink()
    ddl.symlink_to(real)
    before = _files(folder)
    capsys.readouterr()

    assert _run([*COMMANDS["from-ddl"][1], "--force"]) == 1

    assert _files(folder) == before
    said = _Said(capsys)
    assert "not regular files" in said
    assert "name another place with --output or --emit-ddl-dir or" in said


def test_the_scan_names_a_way_on_that_works(folder: Path, capsys: pytest.CaptureFixture) -> None:
    (made,) = _made(folder, "folder-scan")
    made.write_text(MINE, encoding="utf-8")
    capsys.readouterr()

    assert _run(COMMANDS["folder-scan"][1]) == 1

    said = _Said(capsys)
    assert "Move it away, or pass --force" in said and "--dir" not in said


@pytest.mark.parametrize("state", ["different", "special", "inaccessible"])
def test_the_name_of_a_file_is_in_one_piece_however_long_its_folder_is(state: str) -> None:
    """The box of an error is 100 columns wide and breaks a longer path at any character."""
    from fluid_build.cli import _existing_files
    from fluid_build.cli._errors import FluidUserError

    name = "contract.main_shelves.fluid.yaml"
    for length in range(1, 140):
        path = Path("/" + "f" * length) / name
        with pytest.raises(FluidUserError) as refused:
            _existing_files.refuse([_existing_files.Planned(path, "", state)], force=False)
        assert name in refused.value.render(), length


def test_two_contracts_of_one_run_with_one_name_are_refused(folder: Path) -> None:
    from fluid_build.cli import _existing_files
    from fluid_build.cli._errors import FluidUserError

    with pytest.raises(FluidUserError, match="written twice"):  # by a dry run too
        _existing_files.look_at([(folder / "a.yaml", "1"), (folder / "a.yaml", "2")])


def test_the_standard_output_is_no_file_that_could_be_lost(folder: Path) -> None:
    from fluid_build.cli import _existing_files

    assert _existing_files.file_state(Path(os.devnull), b"x", devices=True) == "new"
    assert _existing_files.file_state(Path(os.devnull), b"x") == "special"


def test_only_forges_own_provenance_block_is_left_out_of_the_comparison(folder: Path) -> None:
    from fluid_build.cli import _existing_files

    def contract(at: str, owner: str = "library") -> str:
        block = (
            f"  provenance:\n    generated_at: '{at}'\n    generated_by:\n      tool: fluid-cli\n"
        )
        return f"id: loans\nmetadata:\n  owner: {owner}\n{block}generated_at: {owner}\n"

    path = folder / "c.yaml"
    path.write_text(contract("2026-01-01"), encoding="utf-8")
    state = _existing_files.file_state
    assert state(path, contract("2026-02-02").encode()) == "unchanged"
    assert state(path, contract("2026-01-01", "garden").encode()) == "different"
