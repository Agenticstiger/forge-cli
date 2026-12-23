# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""ADP auto-replay on upstream reprocess (Phase-3 #13).

Pin every layer of the loud-drift detection:

* Cursor-rewind detection across numeric / string-timestamp shapes.
* Downstream walk that finds products by ``consumes[].productId``.
* Marker write / read / clear lifecycle.

Without these tests, a refactor that silently flipped the
comparison operator (``<`` → ``<=``) would go unnoticed until a
production cursor gets stuck on its boundary — exactly the failure
mode the loud-drift design is supposed to prevent.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Optional

import pytest
import yaml

from fluid_build import contract_refs, loader
from fluid_build.build_runners._replay import (
    REPLAY_MARKER_FILENAME,
    clear_dirty_marker,
    detect_cursor_rewind,
    find_downstream_products,
    list_dirty_products,
    mark_downstream_dirty,
)


class TestDetectCursorRewind:
    def test_numeric_rewind(self):
        assert detect_cursor_rewind(old_cursor_value=100, new_cursor_value=80)

    def test_numeric_advance(self):
        assert not detect_cursor_rewind(old_cursor_value=80, new_cursor_value=100)

    def test_numeric_unchanged(self):
        assert not detect_cursor_rewind(old_cursor_value=100, new_cursor_value=100)

    def test_iso_timestamp_rewind(self):
        assert detect_cursor_rewind(
            old_cursor_value="2026-04-30T00:00:00Z",
            new_cursor_value="2026-04-15T00:00:00Z",
        )

    def test_iso_timestamp_advance(self):
        assert not detect_cursor_rewind(
            old_cursor_value="2026-04-15T00:00:00Z",
            new_cursor_value="2026-04-30T00:00:00Z",
        )

    def test_none_old_no_rewind(self):
        """First-ever cursor write — there's no ``old`` to compare to."""
        assert not detect_cursor_rewind(old_cursor_value=None, new_cursor_value=100)

    def test_mixed_types_dont_crash(self):
        """Defensive — a malformed cursor pair shouldn't raise."""
        assert not detect_cursor_rewind(old_cursor_value=100, new_cursor_value="abc")


def _make_contract(
    workspace: Path, product_id: str, consumes: list, *, folder: Optional[str] = None
) -> Path:
    """Helper: write a minimal v0.7.3 contract to the workspace, in ``folder`` when given."""
    contract = {
        "fluidVersion": "0.7.3",
        "kind": "DataProduct",
        "id": product_id,
        "name": product_id.replace(".", "_"),
        "domain": "test",
        "metadata": {"layer": "Silver", "productType": "ADP"},
        "consumes": consumes,
        "builds": [],
        "exposes": [],
    }
    path = workspace / (folder or f"{product_id.replace('.', '_')}") / "contract.fluid.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(contract))
    return path


class TestFindDownstreamProducts:
    def test_finds_one_consumer(self, tmp_path: Path):
        _make_contract(
            tmp_path,
            "silver.crm.customer_360",
            [{"productId": "bronze.crm.customers", "exposeId": "customers"}],
        )
        matches = find_downstream_products(tmp_path, "bronze.crm.customers")
        assert len(matches) == 1
        assert matches[0]["product_id"] == "silver.crm.customer_360"

    def test_finds_multiple_consumers(self, tmp_path: Path):
        _make_contract(
            tmp_path,
            "silver.crm.customer_360",
            [{"productId": "bronze.crm.customers", "exposeId": "customers"}],
        )
        _make_contract(
            tmp_path,
            "silver.fin.churn_score",
            [{"productId": "bronze.crm.customers", "exposeId": "customers"}],
        )
        matches = find_downstream_products(tmp_path, "bronze.crm.customers")
        ids = sorted(m["product_id"] for m in matches)
        assert ids == ["silver.crm.customer_360", "silver.fin.churn_score"]

    def test_skips_unrelated_products(self, tmp_path: Path):
        _make_contract(
            tmp_path,
            "silver.unrelated",
            [{"productId": "bronze.other.source", "exposeId": "x"}],
        )
        matches = find_downstream_products(tmp_path, "bronze.crm.customers")
        assert matches == []

    def test_handles_broken_yaml_gracefully(self, tmp_path: Path):
        """One broken contract shouldn't abort the walk."""
        _make_contract(
            tmp_path,
            "silver.good",
            [{"productId": "bronze.crm.customers", "exposeId": "x"}],
        )
        broken = tmp_path / "broken" / "contract.fluid.yaml"
        broken.parent.mkdir()
        broken.write_text("this: is: not: valid: yaml: [\n")
        matches = find_downstream_products(tmp_path, "bronze.crm.customers")
        assert len(matches) == 1

    def test_the_ref_warnings_of_a_contract_it_reads_are_debug_lines(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ):
        """The walk composes every workspace contract whose ``id`` or ``consumes[]`` is a
        ``$ref``, other products' too. Their ref warnings are their own authors': a WARNING
        in this build named another product's file and took the warn-once entry, so
        composing that contract afterwards said nothing. A DEBUG line here; the contract
        itself still warns."""
        monkeypatch.delenv("FLUID_REF_ROOT", raising=False)
        monkeypatch.setenv("FLUID_IGNORE_WORKSPACE_REF_ROOT", "1")
        contract_refs._NOTED_REF_WARNINGS.clear()
        other = tmp_path / "other" / "contract.fluid.yaml"
        other.parent.mkdir()
        other.write_text("id: silver.other\nconsumes: {$ref: ./consumes.conf}\n")
        (other.parent / "consumes.conf").write_text('[{"productId": "bronze.crm.customers"}]')

        with caplog.at_level(logging.DEBUG, logger="fluid.loader"):
            matches = find_downstream_products(tmp_path, "bronze.crm.customers")
        walked = [
            r for r in caplog.records if getattr(r, "event", "") == "ref_target_suffix_unknown"
        ]
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="fluid.loader"):
            loader.load_contract(other)
            loader.load_contract(other)
        composed = [
            r for r in caplog.records if getattr(r, "event", "") == "ref_target_suffix_unknown"
        ]
        contract_refs._NOTED_REF_WARNINGS.clear()

        assert [m["product_id"] for m in matches] == ["silver.other"]
        assert [r.levelno for r in walked] == [logging.DEBUG]
        assert (
            walked[0]
            .getMessage()
            .endswith(
                "A DEBUG line, not a WARNING: the replay walk read this contract only for its id "
                "and consumes[]."
            )
        )
        assert [r.levelno for r in composed] == [logging.WARNING]


class TestMarkerLifecycle:
    def test_write_read_clear(self, tmp_path: Path):
        # 1. Two consumers exist.
        _make_contract(
            tmp_path,
            "silver.crm.customer_360",
            [{"productId": "bronze.crm.customers", "exposeId": "customers"}],
        )
        _make_contract(
            tmp_path,
            "silver.fin.churn_score",
            [{"productId": "bronze.crm.customers", "exposeId": "customers"}],
        )

        # 2. Cursor rewinds — mark dirty.
        marked = mark_downstream_dirty(
            workspace_root=tmp_path,
            upstream_product_id="bronze.crm.customers",
            upstream_build_id="main_build",
            upstream_stream="default",
            old_cursor_value="2026-04-30T00:00:00Z",
            new_cursor_value="2026-04-15T00:00:00Z",
        )
        assert sorted(marked) == [
            "silver.crm.customer_360",
            "silver.fin.churn_score",
        ]

        # 3. status reads the markers.
        dirty = list_dirty_products(tmp_path)
        assert len(dirty) == 2
        marker = next(d["marker"] for d in dirty if d["product_id"] == "silver.crm.customer_360")
        assert marker["upstream_product_id"] == "bronze.crm.customers"
        assert marker["old_cursor_value"] == "2026-04-30T00:00:00Z"
        assert marker["new_cursor_value"] == "2026-04-15T00:00:00Z"
        assert "detected_at" in marker

        # 4. ``apply --replay`` clears the marker.
        cleared = clear_dirty_marker(tmp_path, "silver.crm.customer_360")
        assert cleared is True
        dirty_after = list_dirty_products(tmp_path)
        assert len(dirty_after) == 1
        assert dirty_after[0]["product_id"] == "silver.fin.churn_score"

    def test_clear_idempotent(self, tmp_path: Path):
        """Clearing a non-existent marker returns False, doesn't raise."""
        assert clear_dirty_marker(tmp_path, "nonexistent.product") is False

    def test_no_workspace_dir_returns_empty(self, tmp_path: Path):
        """``list_dirty_products`` on a fresh workspace returns []
        (no ``.fluid/`` dir yet)."""
        assert list_dirty_products(tmp_path) == []


#: Downstream ids that are not valid identifiers.
_NOT_AN_IDENTIFIER = [
    "../../other/named",
    "a/b",
    "..",
    "has space",
    "a" * 129,
]


#: An upstream cursor that moved back, as the arguments of ``mark_downstream_dirty``.
_REWOUND = {
    "upstream_product_id": "bronze.crm.customers",
    "upstream_build_id": "main_build",
    "upstream_stream": "default",
    "old_cursor_value": 5,
    "new_cursor_value": 1,
}


def _consumer(workspace: Path, product_id: str, *, folder: str) -> None:
    _make_contract(
        workspace,
        product_id,
        [{"productId": "bronze.crm.customers", "exposeId": "customers"}],
        folder=folder,
    )


class TestMarkerIds:
    """A marker is named by the downstream product's id, so only a valid identifier names one."""

    @pytest.mark.parametrize("product_id", _NOT_AN_IDENTIFIER)
    def test_a_downstream_product_whose_id_is_not_a_valid_identifier_gets_no_marker(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, product_id: str
    ):
        ws = tmp_path / "ws"
        _consumer(ws, product_id, folder="bad")
        with caplog.at_level(logging.WARNING, logger="fluid.build_runners.replay"):
            assert mark_downstream_dirty(workspace_root=ws, **_REWOUND) == []
        assert not list(tmp_path.rglob(REPLAY_MARKER_FILENAME))
        assert not (tmp_path / "other").exists()
        assert not (ws / ".fluid").exists()
        assert [r.levelno for r in caplog.records] == [logging.WARNING]
        assert "not a valid identifier" in caplog.records[0].getMessage()

    def test_an_absolute_id_gets_no_marker(self, tmp_path: Path):
        ws = tmp_path / "ws"
        target = tmp_path / "other" / "named"
        _consumer(ws, str(target), folder="bad")
        assert mark_downstream_dirty(workspace_root=ws, **_REWOUND) == []
        assert not target.exists()

    def test_a_valid_product_beside_an_invalid_one_is_marked(self, tmp_path: Path):
        ws = tmp_path / "ws"
        _consumer(ws, "../../other/named", folder="bad")
        _consumer(ws, "silver.crm.customer_360", folder="good")
        assert mark_downstream_dirty(workspace_root=ws, **_REWOUND) == ["silver.crm.customer_360"]
        assert [d["product_id"] for d in list_dirty_products(ws)] == ["silver.crm.customer_360"]
        assert not (tmp_path / "other").exists()

    def test_a_product_whose_marker_folder_cannot_be_made_does_not_stop_the_others(
        self, tmp_path: Path
    ):
        ws = tmp_path / "ws"
        _consumer(ws, "aaa.first", folder="first")
        _consumer(ws, "zzz.second", folder="second")
        (ws / ".fluid").mkdir()
        (ws / ".fluid" / "aaa.first").write_text("a file, not a folder")
        assert mark_downstream_dirty(workspace_root=ws, **_REWOUND) == ["zzz.second"]

    def test_a_state_folder_that_is_a_link_to_the_workspace_parent_gets_no_marker(
        self, tmp_path: Path
    ):
        ws = tmp_path / "repo"
        _consumer(ws, "repo", folder="good")
        kept = tmp_path / "outside" / "kept.txt"
        kept.parent.mkdir()
        kept.write_text("kept")
        (ws / "runtime").mkdir()
        (ws / "runtime" / REPLAY_MARKER_FILENAME).symlink_to(
            Path("..", "..", "outside", "kept.txt")
        )
        (ws / ".fluid").symlink_to("..", target_is_directory=True)
        assert mark_downstream_dirty(workspace_root=ws, **_REWOUND) == []
        assert kept.read_text() == "kept"

    def test_a_marker_that_is_a_link_is_replaced_and_not_written_through(self, tmp_path: Path):
        ws = tmp_path / "ws"
        _consumer(ws, "silver.crm.customer_360", folder="good")
        kept = ws / ".fluid" / "kept.json"
        kept.parent.mkdir(parents=True)
        kept.write_text("kept")
        marker = ws / ".fluid" / "silver.crm.customer_360" / "runtime" / REPLAY_MARKER_FILENAME
        marker.parent.mkdir(parents=True)
        marker.symlink_to(Path("..", "..", "kept.json"))
        assert mark_downstream_dirty(workspace_root=ws, **_REWOUND) == ["silver.crm.customer_360"]
        assert kept.read_text() == "kept"
        assert not marker.is_symlink()
        assert json.loads(marker.read_text())["new_cursor_value"] == 1

    def test_a_marker_is_left_beside_no_temporary_file(self, tmp_path: Path):
        ws = tmp_path / "ws"
        _consumer(ws, "silver.crm.customer_360", folder="good")
        assert mark_downstream_dirty(workspace_root=ws, **_REWOUND) == ["silver.crm.customer_360"]
        folder = ws / ".fluid" / "silver.crm.customer_360" / "runtime"
        assert [p.name for p in folder.iterdir()] == [REPLAY_MARKER_FILENAME]

    def test_clearing_the_marker_of_an_invalid_id_removes_nothing(self, tmp_path: Path):
        ws = tmp_path / "ws"
        (ws / ".fluid").mkdir(parents=True)
        kept = tmp_path / "other" / "named" / "runtime" / REPLAY_MARKER_FILENAME
        kept.parent.mkdir(parents=True)
        kept.write_text("{}")
        assert clear_dirty_marker(ws, "../../other/named") is False
        assert kept.is_file()

    def test_a_marker_folder_that_is_a_link_out_of_the_state_folder_gets_no_marker(
        self, tmp_path: Path
    ):
        ws = tmp_path / "ws"
        _consumer(ws, "silver.crm.customer_360", folder="good")
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        (ws / ".fluid").mkdir()
        (ws / ".fluid" / "silver.crm.customer_360").symlink_to(elsewhere, target_is_directory=True)
        assert mark_downstream_dirty(workspace_root=ws, **_REWOUND) == []
        assert list(elsewhere.iterdir()) == []

    def test_clearing_through_a_link_out_of_the_state_folder_removes_nothing(self, tmp_path: Path):
        ws = tmp_path / "ws"
        elsewhere = tmp_path / "elsewhere"
        kept = elsewhere / "runtime" / REPLAY_MARKER_FILENAME
        kept.parent.mkdir(parents=True)
        kept.write_text("{}")
        (ws / ".fluid").mkdir(parents=True)
        (ws / ".fluid" / "silver.crm.customer_360").symlink_to(elsewhere, target_is_directory=True)
        assert clear_dirty_marker(ws, "silver.crm.customer_360") is False
        assert kept.is_file()

    def test_the_state_folder_itself_may_be_a_link(self, tmp_path: Path):
        ws = tmp_path / "ws"
        _consumer(ws, "silver.crm.customer_360", folder="good")
        state = tmp_path / "state"
        state.mkdir()
        (ws / ".fluid").symlink_to(state, target_is_directory=True)
        assert mark_downstream_dirty(workspace_root=ws, **_REWOUND) == ["silver.crm.customer_360"]
        assert (state / "silver.crm.customer_360" / "runtime" / REPLAY_MARKER_FILENAME).is_file()
        assert clear_dirty_marker(ws, "silver.crm.customer_360") is True


class TestAContractWithNoConsumesList:
    def test_the_walk_passes_over_it(self, tmp_path: Path):
        """A workspace root of its own, so the walk reads these contracts and no others."""
        ws = tmp_path / "ws"
        _make_contract(
            ws,
            "silver.crm.customer_360",
            [{"productId": "bronze.crm.customers", "exposeId": "customers"}],
        )
        _make_contract(ws, "silver.a_string", "bronze.crm.customers", folder="a_string")
        _make_contract(ws, "silver.nothing", None, folder="nothing")

        matches = find_downstream_products(ws, "bronze.crm.customers")

        assert [match["product_id"] for match in matches] == ["silver.crm.customer_360"]
