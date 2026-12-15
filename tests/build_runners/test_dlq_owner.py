# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A dead-letter folder says which product wrote it, so the sweep keeps it for that product's period.

``dlq/<run-id>/`` is keyed by run. The sweep used to find the product through the run record
(``runs/<product>/<build>/runs/<run-id>.json``), but run records age out at ``runState`` (30 days
by default) and dead letters at ``dlq`` (180), so for most of a dead letter's life its record was
gone and its owner unknown. An unknown owner is held to the longest dead-letter period any
declaration names: never early, but a product that declared ``dlq: P7D`` kept its dead letters for
months. The writer now leaves ``dlq/<run-id>/.owner`` beside them.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Dict, Optional

import pytest

from fluid_build.build_runners._dlq import OWNER_FILE, DLQConfig, DLQWriter
from fluid_build.build_runners._retention import read_owner, read_owner_marker
from fluid_build.cli.ops.retention import sweep_with_summary

pytestmark = pytest.mark.unit

DAY = 24 * 3600


def _aged(path: Path, days: float, body: str = "{}\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    then = time.time() - days * DAY
    os.utime(path, (then, then))
    return path


def _policy(state: Path, product: str, body: Dict[str, Any]) -> None:
    folder = state / "policies" / product
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "retention.json").write_text(json.dumps(body), encoding="utf-8")


def _marker(state: Path, run_id: str, product: Any, *, days: float = 1, **extra: Any) -> Path:
    body: Dict[str, Any] = {"run_id": run_id, "product_id": product, **extra}
    return _aged(state / "dlq" / run_id / OWNER_FILE, days, json.dumps(body))


def _dead_letters(state: Path, run_id: str, days: float, stream: str = "orders") -> Path:
    return _aged(state / "dlq" / run_id / f"{stream}.ndjson", days)


# ── The writer ──────────────────────────────────────────────────────────


def test_the_writer_names_the_product_and_build_that_wrote_the_dead_letters(
    tmp_path: Path,
) -> None:
    with DLQWriter(
        DLQConfig(), "run-1", tmp_path, product_id="bronze.orders", build_id="ingest"
    ) as writer:
        writer.append("orders", {"id": 1}, "quality gate failed")

    marker = tmp_path / "dlq" / "run-1" / OWNER_FILE
    assert json.loads(marker.read_text(encoding="utf-8")) == {
        "build_id": "ingest",
        "product_id": "bronze.orders",
        "run_id": "run-1",
    }
    assert (tmp_path / "dlq" / "run-1" / "orders.ndjson").is_file()


def test_a_writer_that_is_not_told_its_owner_writes_no_marker(tmp_path: Path) -> None:
    with DLQWriter(DLQConfig(), "run-1", tmp_path) as writer:
        writer.append("orders", {"id": 1}, "x")

    assert not (tmp_path / "dlq" / "run-1" / OWNER_FILE).exists()


def test_the_same_product_writing_the_run_twice_keeps_its_claim(tmp_path: Path) -> None:
    DLQWriter(DLQConfig(), "run-1", tmp_path, product_id="bronze.a", build_id="one").close()
    DLQWriter(DLQConfig(), "run-1", tmp_path, product_id="bronze.a", build_id="two").close()

    folder = tmp_path / "dlq" / "run-1"
    assert read_owner_marker(folder) == ("owner", "bronze.a")


def test_two_products_that_share_a_run_id_leave_no_owner(tmp_path: Path) -> None:
    """A run id one product made is not another's, but a library user or a run id taken from the
    environment can give two products one. The first claim is then not the whole truth, and the
    folder must not be swept at the period of whichever wrote first."""
    DLQWriter(DLQConfig(), "run-1", tmp_path, product_id="bronze.a").close()
    DLQWriter(DLQConfig(), "run-1", tmp_path, product_id="bronze.b").close()
    DLQWriter(DLQConfig(), "run-1", tmp_path, product_id="bronze.a").close()  # a third visit

    folder = tmp_path / "dlq" / "run-1"
    assert read_owner_marker(folder) == ("shared", None)
    assert read_owner(folder) is None


def test_a_folder_two_products_wrote_is_held_for_the_longest_period_declared(
    tmp_path: Path,
) -> None:
    _policy(tmp_path, "bronze.a", {"dlq": "P7D"})
    _policy(tmp_path, "bronze.b", {"dlq": "P365D"})
    for product in ("bronze.a", "bronze.b"):
        with DLQWriter(DLQConfig(), "run-1", tmp_path, product_id=product) as writer:
            writer.append(f"{product}-stream", {"id": 1}, "quality gate failed")
    for entry in (tmp_path / "dlq" / "run-1").iterdir():
        then = time.time() - 30 * DAY
        os.utime(entry, (then, then))

    sweep_with_summary(tmp_path)

    assert sorted(p.name for p in (tmp_path / "dlq" / "run-1").glob("*.ndjson")) == [
        "bronze.a-stream.ndjson",
        "bronze.b-stream.ndjson",
    ], "bronze.b asked for a year, and bronze.a's folder is not told apart from it"


def test_a_shared_folder_is_not_given_to_the_one_product_whose_run_record_is_left(
    tmp_path: Path,
) -> None:
    """Two products wrote under one run id and one of the two run records has aged out. The
    record that is left names one of them, not the folder: a shared folder is held for the
    longest period declared, whatever the run records say."""
    _policy(tmp_path, "bronze.a", {"dlq": "P7D", "runState": "P365D"})
    _policy(tmp_path, "bronze.b", {"dlq": "P365D"})
    for product in ("bronze.a", "bronze.b"):
        with DLQWriter(DLQConfig(), "run-1", tmp_path, product_id=product) as writer:
            writer.append(f"{product}-stream", {"id": 1}, "quality gate failed")
    _aged(tmp_path / "runs" / "bronze.a" / "ingest" / "runs" / "run-1.json", days=2)
    for entry in (tmp_path / "dlq" / "run-1").iterdir():
        then = time.time() - 30 * DAY
        os.utime(entry, (then, then))

    sweep_with_summary(tmp_path)

    assert sorted(p.name for p in (tmp_path / "dlq" / "run-1").glob("*.ndjson")) == [
        "bronze.a-stream.ndjson",
        "bronze.b-stream.ndjson",
    ]


def test_a_marker_owner_that_differs_from_a_declared_product_only_in_case_is_held_longest(
    tmp_path: Path,
) -> None:
    """``Foo`` and ``foo`` are one folder on some file systems and two products on others, and a
    deletion is never taken on a guess: it is swept at no product's period but the longest."""
    _policy(tmp_path, "foo", {"dlq": "P365D"})
    _marker(tmp_path, "run-1", "Foo")
    letters = _dead_letters(tmp_path, "run-1", days=200)

    sweep_with_summary(tmp_path)

    assert letters.exists(), "not swept at the default 180 days of a product that declared nothing"


def test_the_marker_appears_whole_and_leaves_nothing_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The file is written beside the marker and linked into place in one step, so no reader
    (and no second writer) sees it empty."""
    seen: Dict[str, Any] = {}
    real_link = os.link

    def spy(src: Any, dst: Any, *args: Any, **kwargs: Any) -> None:
        seen["content"] = Path(src).read_text(encoding="utf-8")
        seen["target_existed"] = Path(dst).exists()
        real_link(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "link", spy)

    DLQWriter(DLQConfig(), "run-1", tmp_path, product_id="bronze.a").close()

    folder = tmp_path / "dlq" / "run-1"
    assert json.loads(seen["content"])["product_id"] == "bronze.a"
    assert seen["target_existed"] is False
    assert [p.name for p in folder.iterdir()] == [OWNER_FILE]


def test_a_file_system_without_hard_links_still_gets_its_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import errno

    def no_links(*args: Any, **kwargs: Any) -> None:
        raise OSError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(os, "link", no_links)

    DLQWriter(DLQConfig(), "run-1", tmp_path, product_id="bronze.a").close()

    folder = tmp_path / "dlq" / "run-1"
    assert read_owner_marker(folder) == ("owner", "bronze.a")
    assert [p.name for p in folder.iterdir()] == [OWNER_FILE]


@pytest.mark.parametrize("body", ["", "{not json", "[]"], ids=["empty", "not-json", "not-object"])
def test_a_marker_that_does_not_parse_is_replaced_by_the_next_writer(
    tmp_path: Path, body: str
) -> None:
    """A crash between creating the file and writing it leaves one."""
    folder = tmp_path / "dlq" / "run-1"
    _aged(folder / OWNER_FILE, 1, body)
    assert read_owner_marker(folder) == ("invalid", None)

    DLQWriter(DLQConfig(), "run-1", tmp_path, product_id="bronze.a").close()

    assert read_owner_marker(folder) == ("owner", "bronze.a")


def test_the_states_of_a_marker_are_told_apart(tmp_path: Path) -> None:
    folder = tmp_path / "dlq" / "run-1"
    folder.mkdir(parents=True)
    assert read_owner_marker(folder) == ("absent", None)
    _marker(tmp_path, "run-1", "bronze.a")
    assert read_owner_marker(folder) == ("owner", "bronze.a")
    _aged(folder / OWNER_FILE, 1, json.dumps({"run_id": "run-1", "shared": True}))
    assert read_owner_marker(folder) == ("shared", None)
    _aged(folder / OWNER_FILE, 1, json.dumps({"run_id": "another-run", "shared": True}))
    assert read_owner_marker(folder) == ("invalid", None)


def test_a_marker_that_cannot_be_written_never_stops_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    real_open = os.open

    def refuse_marker(path: Any, *args: Any, **kwargs: Any) -> int:
        if Path(path).name.startswith(OWNER_FILE):  # the marker, or the file it is staged in
            raise PermissionError(13, "Permission denied")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", refuse_marker)

    with DLQWriter(DLQConfig(), "run-1", tmp_path, product_id="bronze.a") as writer:
        writer.append("orders", {"id": 1}, "x")

    assert writer.total() == 1
    assert (tmp_path / "dlq" / "run-1" / "orders.ndjson").is_file()
    assert not (tmp_path / "dlq" / "run-1" / OWNER_FILE).exists()
    assert "dlq.owner.write_failed" in caplog.text


def test_the_marker_is_not_a_dead_letter_file(tmp_path: Path) -> None:
    """``fluid logs`` reads ``*.ndjson`` of a run's folder: the marker must not be one."""
    with DLQWriter(DLQConfig(), "run-1", tmp_path, product_id="bronze.a") as writer:
        writer.append("orders", {"id": 1}, "x")

    names = sorted(p.name for p in (tmp_path / "dlq" / "run-1").glob("*.ndjson"))
    assert names == ["orders.ndjson"]


def test_every_dead_letter_writer_in_the_package_is_told_its_owner() -> None:
    """A writer that is not told its product leaves a folder the sweep cannot attribute, and a
    new runner is where that would come back."""
    import ast

    import fluid_build

    root = Path(fluid_build.__file__).parent
    missing = []
    for path in sorted(root.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if "DLQWriter(" not in text:
            continue
        for node in ast.walk(ast.parse(text)):
            if (
                isinstance(node, ast.Call)
                and getattr(node.func, "id", getattr(node.func, "attr", "")) == "DLQWriter"
                and not any(keyword.arg == "product_id" for keyword in node.keywords)
            ):
                missing.append(f"{path.relative_to(root)}:{node.lineno}")
    assert missing == []


# ── The sweep reads the marker first ────────────────────────────────────


def test_a_product_that_declared_a_short_period_loses_its_dead_letters_when_its_records_are_gone(
    tmp_path: Path,
) -> None:
    """Its run record is long gone and another product declared a year: without a marker the
    folder would be held for the year."""
    _policy(tmp_path, "bronze.short", {"dlq": "P7D"})
    _policy(tmp_path, "bronze.long", {"dlq": "P365D"})
    _marker(tmp_path, "run-short", "bronze.short")
    short = _dead_letters(tmp_path, "run-short", days=10)
    _marker(tmp_path, "run-long", "bronze.long")
    long = _dead_letters(tmp_path, "run-long", days=10)

    summary = sweep_with_summary(tmp_path)

    assert not short.exists(), "bronze.short asked for 7 days"
    assert long.exists(), "bronze.long asked for a year"
    assert summary.by_category["dlq"] == 1


def test_a_folder_without_a_marker_keeps_the_longest_period_rule(tmp_path: Path) -> None:
    _policy(tmp_path, "bronze.short", {"dlq": "P7D"})
    _policy(tmp_path, "bronze.long", {"dlq": "P365D"})
    orphan = _dead_letters(tmp_path, "run-from-before-markers", days=100)

    sweep_with_summary(tmp_path)

    assert orphan.exists(), "its owner is unknown, so it is held for the longest period declared"


def test_an_owner_that_declared_nothing_is_held_to_the_default(tmp_path: Path) -> None:
    _policy(tmp_path, "bronze.long", {"dlq": "P365D"})
    _marker(tmp_path, "run-plain", "bronze.plain")
    young = _dead_letters(tmp_path, "run-plain", days=100, stream="young")
    old = _dead_letters(tmp_path, "run-plain", days=200, stream="old")

    sweep_with_summary(tmp_path)

    assert young.exists(), "the default is 180 days"
    assert not old.exists(), "not the 365 days another product declared"


def test_the_marker_wins_over_the_run_record(tmp_path: Path) -> None:
    _policy(tmp_path, "bronze.a", {"dlq": "P7D"})
    _policy(tmp_path, "bronze.b", {"dlq": "P365D"})
    record = tmp_path / "runs" / "bronze.b" / "ingest" / "runs" / "run-1.json"
    _aged(record, days=1)
    _marker(tmp_path, "run-1", "bronze.a")
    letters = _dead_letters(tmp_path, "run-1", days=10)

    sweep_with_summary(tmp_path)

    assert not letters.exists()


@pytest.mark.parametrize(
    "body",
    [
        "{not json",
        "[]",
        '{"run_id": "run-1"}',
        '{"run_id": "run-1", "product_id": 7}',
        '{"run_id": "run-1", "product_id": ""}',
        '{"run_id": "run-1", "product_id": "../bronze.short"}',
        '{"run_id": "run-1", "product_id": "bronze.short/x"}',
        '{"run_id": "another-run", "product_id": "bronze.short"}',
        '{"run_id": "run-1", "product_id": "bronze.short", "pad": "' + "x" * 8192 + '"}',
    ],
    ids=[
        "not-json",
        "not-an-object",
        "no-product",
        "product-not-text",
        "product-empty",
        "product-climbs",
        "product-has-separator",
        "names-another-run",
        "too-big",
    ],
)
def test_a_marker_the_sweep_cannot_trust_is_not_believed(tmp_path: Path, body: str) -> None:
    """A marker that does not hold up leaves the folder under the old rule, the longest period
    (365 days here): believed, it would name a product with no declaration, whose 180 days have
    passed after 200."""
    _policy(tmp_path, "bronze.short", {"dlq": "P1D"})
    _policy(tmp_path, "bronze.long", {"dlq": "P365D"})
    _aged(tmp_path / "dlq" / "run-1" / OWNER_FILE, 1, body)
    letters = _dead_letters(tmp_path, "run-1", days=200)

    sweep_with_summary(tmp_path)

    assert letters.exists()


def test_a_marker_that_is_a_link_is_not_believed(tmp_path: Path) -> None:
    _policy(tmp_path, "bronze.short", {"dlq": "P1D"})
    _policy(tmp_path, "bronze.long", {"dlq": "P365D"})
    elsewhere = _aged(
        tmp_path / "elsewhere.json",
        1,
        json.dumps({"run_id": "run-1", "product_id": "bronze.short"}),
    )
    folder = tmp_path / "dlq" / "run-1"
    folder.mkdir(parents=True)
    (folder / OWNER_FILE).symlink_to(elsewhere)
    letters = _dead_letters(tmp_path, "run-1", days=200)

    sweep_with_summary(tmp_path)

    assert letters.exists()
    assert elsewhere.exists()


def test_a_marker_that_is_a_folder_is_not_believed(tmp_path: Path) -> None:
    _policy(tmp_path, "bronze.long", {"dlq": "P365D"})
    (tmp_path / "dlq" / "run-1" / OWNER_FILE).mkdir(parents=True)
    letters = _dead_letters(tmp_path, "run-1", days=200)

    sweep_with_summary(tmp_path)

    assert letters.exists()


def test_the_dead_letters_of_an_owner_whose_policy_cannot_be_read_are_kept(
    tmp_path: Path,
) -> None:
    folder = tmp_path / "policies" / "bronze.broken"
    folder.mkdir(parents=True)
    (folder / "retention.json").write_text("{not json", encoding="utf-8")
    _marker(tmp_path, "run-1", "bronze.broken")
    letters = _dead_letters(tmp_path, "run-1", days=400)

    summary = sweep_with_summary(tmp_path)

    assert letters.exists(), "that policy may have asked for years"
    assert "bronze.broken" in summary.problems


# ── Folders written before the marker are attributed through their run records ──


def test_an_unmarked_folder_is_attributed_before_the_sweep_deletes_the_run_record_that_names_it(
    tmp_path: Path,
) -> None:
    """The run record outlives the dead letter's own period here (8 days against 10), but not the
    run state period of its product (5 days): the sweep that deletes the record must not be the
    reason its dead letters lose their owner."""
    _policy(tmp_path, "bronze.a", {"runState": "P5D", "dlq": "P10D"})
    _policy(tmp_path, "bronze.b", {"dlq": "P100D"})
    record = tmp_path / "runs" / "bronze.a" / "ingest" / "runs" / "run-1.json"
    _aged(record, days=8)
    letters = _dead_letters(tmp_path, "run-1", days=20)

    summary = sweep_with_summary(tmp_path)

    assert not record.exists(), "its product asked for 5 days of run state"
    assert (
        not letters.exists()
    ), "and 10 days of dead letters: not the 100 another product asked for"
    assert summary.by_category["dlq"] == 1


# ── The marker itself ───────────────────────────────────────────────────


def test_the_marker_outlives_the_dead_letters_that_are_still_young(tmp_path: Path) -> None:
    """The marker is as old as the folder. Aged like a file of its own it would go while a newer
    stream's file stayed, and that file would lose its owner."""
    _policy(tmp_path, "bronze.a", {"dlq": "P7D"})
    marker = _marker(tmp_path, "run-1", "bronze.a", days=40)
    old = _dead_letters(tmp_path, "run-1", days=40, stream="old")
    young = _dead_letters(tmp_path, "run-1", days=1, stream="young")

    sweep_with_summary(tmp_path)

    assert not old.exists()
    assert young.exists()
    assert marker.exists()


def test_the_marker_goes_with_the_last_dead_letter(tmp_path: Path) -> None:
    _policy(tmp_path, "bronze.a", {"dlq": "P7D"})
    marker = _marker(tmp_path, "run-1", "bronze.a", days=40)
    letters = _dead_letters(tmp_path, "run-1", days=40)

    summary = sweep_with_summary(tmp_path)

    assert not letters.exists() and not marker.exists()
    assert summary.by_category["dlq"] == 2


def test_a_marker_alone_that_is_younger_than_the_period_is_kept(tmp_path: Path) -> None:
    _policy(tmp_path, "bronze.a", {"dlq": "P7D"})
    marker = _marker(tmp_path, "run-1", "bronze.a", days=2)

    sweep_with_summary(tmp_path)

    assert marker.exists()


def test_a_dead_letter_the_real_writer_made_is_swept_at_its_owners_period(
    tmp_path: Path,
) -> None:
    state = tmp_path / ".fluid"
    _policy(state, "bronze.short", {"dlq": "P7D"})
    _policy(state, "bronze.long", {"dlq": "P365D"})
    with DLQWriter(DLQConfig(), "run-1", state, product_id="bronze.short", build_id="b") as w:
        w.append("orders", {"id": 1}, "quality gate failed")
    path: Optional[Path] = next((state / "dlq" / "run-1").glob("*.ndjson"))
    assert path is not None
    then = time.time() - 10 * DAY
    for entry in (state / "dlq" / "run-1").iterdir():
        os.utime(entry, (then, then))

    sweep_with_summary(state)

    assert not path.exists()
