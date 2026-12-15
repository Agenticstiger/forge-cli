# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Which dbt models a run rebuilt, and whether each keeps its required columns REQUIRED.

``fluid apply`` reads the ``target/manifest.json`` and ``target/run_results.json`` the run's
dbt wrote. Only files written during the run count: ones left by an earlier run describe other
code, and a link (the ``target`` folder included), a pipe or an oversized file is not followed
or read. A model counts only when the run results record it as built.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Callable, Dict, List

import pytest

from fluid_build.build_runners.dbt import artifacts
from fluid_build.build_runners.dbt.artifacts import built_models, contract_gaps, replaces_table

pytestmark = pytest.mark.unit

#: A model node as dbt-bigquery writes it into the manifest, less what these tests ignore.
NODE: Dict[str, Any] = {
    "resource_type": "model",
    "database": "garden-demo-001",
    "schema": "sales",
    "config": {"materialized": "table"},
    "columns": {},
}


def _node(name: str, **extra: Any) -> Dict[str, Any]:
    return {**NODE, "name": name, "alias": name, "original_file_path": f"{name}.sql", **extra}


def _write(project: Path, nodes: List[Dict[str, Any]], status: str = "success") -> None:
    """The manifest dbt writes for ``nodes``, and run results recording each with ``status``."""
    target = project / "target"
    target.mkdir(parents=True, exist_ok=True)
    ids = {f"model.garden.{n['name']}": n for n in nodes}
    manifest = {"nodes": {**ids, "test.garden.x": {"resource_type": "test", "name": "x"}}}
    results = {"results": [{"unique_id": uid, "status": status} for uid in ids]}
    (target / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (target / "run_results.json").write_text(json.dumps(results), encoding="utf-8")


def test_the_models_this_run_built_are_read(tmp_path: Path) -> None:
    started = time.time() - 5
    _write(tmp_path, [_node("orders")])
    assert [m["name"] for m in built_models(tmp_path, written_since=started)] == ["orders"]


@pytest.mark.parametrize(
    ("seconds_before", "read"),
    [(1, True), (3, False)],
    ids=["one-second-before", "three-seconds-before"],
)
def test_a_file_written_up_to_two_seconds_before_the_run_counts_as_its_own(
    tmp_path: Path, seconds_before: int, read: bool
) -> None:
    """A file's time can trail the clock by a tick, so files written up to two seconds before
    the run started are still the run's; files three seconds older are not."""
    started = time.time()
    _write(tmp_path, [_node("orders")])
    for name in ("manifest.json", "run_results.json"):
        written = started - seconds_before
        os.utime(tmp_path / "target" / name, (written, written))
    assert (built_models(tmp_path, written_since=started) is not None) == read


def _older(project: Path, _monkeypatch: pytest.MonkeyPatch) -> None:
    earlier = time.time() - 3600
    os.utime(project / "target" / "manifest.json", (earlier, earlier))


def _oversized(_project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(artifacts, "MANIFEST_READ_LIMIT", 16)


def _no_results(project: Path, _monkeypatch: pytest.MonkeyPatch) -> None:
    (project / "target" / "run_results.json").unlink()


def _not_a_manifest(project: Path, _monkeypatch: pytest.MonkeyPatch) -> None:
    (project / "target" / "manifest.json").write_text('{"nodes": []}', encoding="utf-8")


def _pipe(project: Path, _monkeypatch: pytest.MonkeyPatch) -> None:
    (project / "target" / "manifest.json").unlink()
    os.mkfifo(project / "target" / "manifest.json")


def _directory(project: Path, _monkeypatch: pytest.MonkeyPatch) -> None:
    (project / "target" / "manifest.json").unlink()
    (project / "target" / "manifest.json").mkdir()


def _deep(project: Path, _monkeypatch: pytest.MonkeyPatch) -> None:
    # Deeper than any supported Python's json parser recurses (3.14 stops at a million).
    depth = 1_000_001
    (project / "target" / "manifest.json").write_text("[" * depth + "]" * depth, encoding="utf-8")


def _status(status: str) -> Callable[..., None]:
    def spoil(project: Path, _monkeypatch: pytest.MonkeyPatch) -> None:
        _write(project, [_node("orders")], status=status)

    spoil.__name__ = f"_{status}"
    return spoil


def _unselected(project: Path, _monkeypatch: pytest.MonkeyPatch) -> None:
    (project / "target" / "run_results.json").write_text('{"results": []}', encoding="utf-8")


@pytest.mark.parametrize(
    ("spoil", "read"),
    [(_status("error"), []), (_status("skipped"), []), (_unselected, [])]
    + [
        (spoil, None)
        for spoil in (_older, _oversized, _no_results, _not_a_manifest, _directory, _deep)
    ]
    + ([(_pipe, None)] if hasattr(os, "mkfifo") else []),
    ids=lambda value: value.__name__.strip("_") if callable(value) else None,
)
def test_what_the_run_did_not_build_or_write_is_not_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spoil: Callable[..., None], read: Any
) -> None:
    """A model the run did not build (failed, skipped, not selected) is left out; files the run
    did not write, or that are not what dbt writes, are not read at all."""
    _write(tmp_path, [_node("orders")])
    spoil(tmp_path, monkeypatch)
    assert built_models(tmp_path, written_since=time.time() - 60) == read


@pytest.mark.skipif(not os.path.isdir("/dev/fd"), reason="counts open files in /dev/fd")
def test_a_file_that_is_not_read_is_closed(tmp_path: Path) -> None:
    _write(tmp_path, [_node("orders")])
    _directory(tmp_path, pytest.MonkeyPatch())
    before = len(os.listdir("/dev/fd"))
    for _ in range(5):
        assert built_models(tmp_path, written_since=time.time() - 60) is None
    assert len(os.listdir("/dev/fd")) == before


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="needs symlinks")
@pytest.mark.parametrize("linked", ["manifest", "target folder"])
def test_a_link_is_not_followed(tmp_path: Path, linked: str) -> None:
    _write(tmp_path / "elsewhere", [_node("orders")])
    project = tmp_path / "project"
    if linked == "manifest":
        _write(project, [_node("orders")])
        (project / "target" / "manifest.json").unlink()
        (project / "target" / "manifest.json").symlink_to(
            tmp_path / "elsewhere" / "target" / "manifest.json"
        )
    else:
        project.mkdir()
        (project / "target").symlink_to(tmp_path / "elsewhere" / "target")
    assert built_models(project, written_since=time.time() - 60) is None


@pytest.mark.parametrize(
    ("config", "full_refresh", "replaced"),
    [
        ({"materialized": "table"}, False, True),
        ({"materialized": "incremental"}, False, False),
        ({"materialized": "incremental"}, True, True),
        ({"materialized": "incremental", "full_refresh": True}, False, True),
        ({"materialized": "incremental", "full_refresh": False}, True, False),
        ({"materialized": "view"}, True, False),
    ],
    ids=[
        "table",
        "incremental",
        "incremental-full-refresh",
        "incremental-own-config",
        "incremental-own-config-off",
        "view",
    ],
)
def test_which_builds_replace_the_table(
    config: Dict[str, Any], full_refresh: bool, replaced: bool
) -> None:
    assert replaces_table(_node("orders", config=config), full_refresh=full_refresh) is replaced


_NOT_NULL = [{"type": "not_null"}]


@pytest.mark.parametrize(
    ("model", "gaps"),
    [
        (_node("orders"), ["no enforced contract"]),
        (
            _node("orders", contract={"enforced": True}),
            ["no not_null constraint on order_id, consent"],
        ),
        (
            _node(
                "orders",
                config={"materialized": "table", "contract": {"enforced": True}},
                columns={
                    "ORDER_ID": {"constraints": _NOT_NULL},
                    "consent": {"constraints": _NOT_NULL},
                },
            ),
            [],
        ),
        (
            _node(
                "orders",
                contract={"enforced": True},
                constraints=[{"type": "not_null", "columns": ["order_id", "Consent"]}],
            ),
            [],
        ),
        (
            _node(
                "orders",
                contract={"enforced": True},
                columns={"order_id": {"constraints": _NOT_NULL}, "consent": None},
            ),
            ["no not_null constraint on consent"],
        ),
    ],
    ids=[
        "no-contract",
        "contract-without-constraints",
        "column-constraints",
        "model-constraint",
        "one-column-short",
    ],
)
def test_what_keeps_a_rebuild_from_keeping_required_columns(
    model: Dict[str, Any], gaps: List[str]
) -> None:
    assert contract_gaps(model, ["order_id", "consent"]) == gaps
