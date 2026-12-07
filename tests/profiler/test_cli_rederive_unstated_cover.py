# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid profile --rederive`` of a release whose cover could not be stated.

A release that follows its child rows, writes a public catalogue whole and holds structural pairs
states the option ``cover: "unstated"`` in its record when the cover scan could not classify the
document, so the document was written in the earlier format. The owner's own record is read again
to the same bytes; any other value of the option, any other option and a release that does not
follow stay refused.
"""

from __future__ import annotations

import copy
import csv
import json

import pytest
import yaml

from fluid_build.cli import main
from fluid_build.profiler import _stats, document
from fluid_build.profiler.dp import cover
from fluid_build.profiler.dp.follow_references import BELOW_P3
from tests.profiler._fake_backend import FakeBackend
from tests.profiler.dp import _garden_data as garden
from tests.profiler.dp._garden_data import LEASE

pytestmark = pytest.mark.unit

pytest.importorskip("flux_stats.noise")

CONTRACT = "garden.fluid.yaml"
REQUEST = "garden.profile-request.yml"
RECORD = "rec.json"
MISMATCH = "profile_release_record_mismatch"


def _ruled_contract():
    """The garden, with a lifecycle that lets a bed go from sun to shade and no other way."""
    found = copy.deepcopy(garden.CONTRACT)
    (entity,) = (e for e in found["exposes"] if e["exposeId"] == LEASE)
    entity["semantics"]["entities"][0]["lifecycle"] = {
        "transitions": [{"column": "bed", "from": "sun", "to": "shade"}]
    }
    return found


def _write(path, rows):
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def _setup(tmp_path, monkeypatch, found, asked):
    monkeypatch.chdir(tmp_path)
    backend = FakeBackend()
    monkeypatch.setattr(_stats, "load_backend", lambda: backend)
    text = yaml.safe_dump(found, sort_keys=False)
    (tmp_path / CONTRACT).write_text(text, encoding="utf-8")
    asked["contract"] = {"digest": backend.contract_digest(text, name=CONTRACT)}
    (tmp_path / REQUEST).write_text(yaml.safe_dump(asked, sort_keys=False), encoding="utf-8")
    for name, rows in garden.tables().items():
        _write(tmp_path / f"{name}.csv", rows)
    return tmp_path


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    return _setup(tmp_path, monkeypatch, _ruled_contract(), garden.request(history={}))


def _sources():
    return [
        part for table in ("plot", LEASE, "plant") for part in ("--source", f"{table}={table}.csv")
    ]


def _release(*, follows=(garden.FOLLOW,)):
    flags = [flag for text in follows for flag in ("--follow", text)]
    return [
        "profile", CONTRACT, "--request", REQUEST, *_sources(), "--privacy-unit", "plot",
        *flags, "--rho", "1", "--release-record", RECORD,
    ]  # fmt: skip


def _again():
    return [
        "profile", CONTRACT, "--request", REQUEST, *_sources(),
        "--release-record", RECORD, "--rederive",
    ]  # fmt: skip


def _out(capsys):
    seen = capsys.readouterr()
    return " ".join((seen.out + seen.err).split())


def _edit_options(workspace, change):
    path = workspace / RECORD
    record = json.loads(path.read_text(encoding="utf-8"))
    change(record.setdefault("options", {}))
    path.write_text(json.dumps(record), encoding="utf-8")


def _unstated_release(workspace, monkeypatch, capsys):
    monkeypatch.setattr(cover, "leaves_out", lambda found, reach: None)
    assert main(_release()) == 0, _out(capsys)
    capsys.readouterr()
    record = json.loads((workspace / RECORD).read_text(encoding="utf-8"))
    assert record["options"]["cover"] == "unstated"
    written = json.loads((workspace / "plot.profile.json").read_text(encoding="utf-8"))
    assert written["_schemaURL"] == document.SCHEMA_URL_1_5_0
    assert "plant" in written["references"]
    return (workspace / "plot.profile.json").read_bytes()


def test_a_follow_release_whose_cover_could_not_be_stated_is_drawn_again_from_its_record(
    workspace, monkeypatch, capsys
):
    first = _unstated_release(workspace, monkeypatch, capsys)
    (workspace / "plot.profile.json").unlink()
    assert main(_again()) == 0, _out(capsys)
    assert (workspace / "plot.profile.json").read_bytes() == first


@pytest.mark.parametrize("value", ["stated", "", "Unstated", 1, "partial"])
def test_a_cover_option_of_any_other_value_is_refused(workspace, monkeypatch, capsys, value):
    _unstated_release(workspace, monkeypatch, capsys)
    _edit_options(workspace, lambda options: options.update(cover=value))
    (workspace / "plot.profile.json").unlink()
    assert main(_again()) == 1
    assert MISMATCH in _out(capsys)
    assert not (workspace / "plot.profile.json").exists()


def test_an_option_a_release_never_writes_is_refused(workspace, monkeypatch, capsys):
    _unstated_release(workspace, monkeypatch, capsys)
    _edit_options(workspace, lambda options: options.update(coverage="unstated"))
    (workspace / "plot.profile.json").unlink()
    assert main(_again()) == 1
    assert MISMATCH in _out(capsys)
    assert not (workspace / "plot.profile.json").exists()


def test_a_release_that_does_not_follow_refuses_a_record_that_states_an_unstated_cover(
    workspace, capsys
):
    rows = [dict(row) for row in garden.plots()]
    _write(workspace / "plot.csv", rows)
    argv = [
        "profile", CONTRACT, "--request", REQUEST, "--source", "plot=plot.csv",
        "--privacy-unit", "plot", "--unit-key", "plot_id", "--max-rows-per-unit", "1",
        "--rho", "1", "--release-record", RECORD,
    ]  # fmt: skip
    assert main(argv) == 0, _out(capsys)
    capsys.readouterr()
    _edit_options(workspace, lambda options: options.update(cover="unstated"))
    (workspace / "plot.profile.json").unlink()
    again = [
        "profile", CONTRACT, "--request", REQUEST, "--source", "plot=plot.csv",
        "--release-record", RECORD, "--rederive",
    ]  # fmt: skip
    assert main(again) == 1
    out = _out(capsys)
    assert MISMATCH in out
    # the release's own options check refuses it, not the reading of the record's options
    assert "its options differ" in out


def _refused(workspace, capsys, *, says):
    (workspace / "plot.profile.json").unlink()
    assert main(_again()) == 1
    out = _out(capsys)
    assert MISMATCH in out
    assert says in out
    assert not (workspace / "plot.profile.json").exists()


def _state_unstated(options):
    options["cover"] = "unstated"


def test_an_unstated_cover_without_the_grade_it_brings_is_refused(workspace, monkeypatch, capsys):
    _unstated_release(workspace, monkeypatch, capsys)
    stated = json.loads((workspace / RECORD).read_text(encoding="utf-8"))["options"]
    assert "grade" in stated
    _edit_options(workspace, lambda options: options.pop("grade"))
    _refused(workspace, capsys, says="its options differ")


def test_an_unstated_cover_without_structural_pairs_is_refused(tmp_path, monkeypatch, capsys):
    _setup(tmp_path, monkeypatch, garden.CONTRACT, garden.request(history={}))
    assert main(_release()) == 0, _out(capsys)
    capsys.readouterr()
    options = json.loads((tmp_path / RECORD).read_text(encoding="utf-8"))["options"]
    assert "referenceTables" in options
    assert "cover" not in options
    _edit_options(tmp_path, _state_unstated)
    _refused(tmp_path, capsys, says="its options differ")


def test_an_unstated_cover_without_references_is_refused(tmp_path, monkeypatch, capsys):
    _setup(tmp_path, monkeypatch, _ruled_contract(), garden.request(history={}, grows=False))
    assert main(_release()) == 0, _out(capsys)
    capsys.readouterr()
    options = json.loads((tmp_path / RECORD).read_text(encoding="utf-8")).get("options", {})
    assert "referenceTables" not in options
    _edit_options(tmp_path, _state_unstated)
    _refused(tmp_path, capsys, says="its options differ")


def test_a_release_the_cover_scan_classified_refuses_a_record_that_states_it_unstated(
    workspace, capsys
):
    assert main(_release()) == 0, _out(capsys)
    capsys.readouterr()
    written = json.loads((workspace / "plot.profile.json").read_text(encoding="utf-8"))
    assert written["_schemaURL"] == document.SCHEMA_URL_1_6_0
    options = json.loads((workspace / RECORD).read_text(encoding="utf-8"))["options"]
    assert "cover" not in options
    _edit_options(workspace, lambda found: found.update(cover="unstated", grade=BELOW_P3))
    _refused(workspace, capsys, says="not the ones this release writes")


def test_an_unstated_release_refuses_a_record_stripped_of_its_cover_and_grade(
    workspace, monkeypatch, capsys
):
    _unstated_release(workspace, monkeypatch, capsys)

    def strip(options):
        options.pop("cover")
        options.pop("grade")

    _edit_options(workspace, strip)
    _refused(workspace, capsys, says="not the ones this release writes")
