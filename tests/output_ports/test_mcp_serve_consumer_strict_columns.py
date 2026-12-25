# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""`fluid mcp output-port serve --consumer`: a column's sensitivity counts, and an entry is strict.

An MCP client reads rows at full fidelity, so a consumer is compared at the full tier with the
higher of the table's class and the level of its most sensitive column. A consumer entry that is
not stated well is refused by name before the transport starts.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.output_ports._serve_harness import serve_runner
from tests.policy import _consumers
from tests.policy._consumers import COLUMN_CELLS
from tests.policy.test_clearance_strict_entry import BAD_BLOCKS, BAD_ENTRIES

pytestmark = pytest.mark.unit


def _bind(tmp_path: Path, built: Any) -> Path:
    for expose in built["exposes"]:
        path = tmp_path / f"{expose['exposeId']}.csv"
        path.write_text("a\n1\n", encoding="utf-8")
        expose["binding"] = {
            "platform": "local",
            "format": "csv",
            "location": {"path": str(path), "table": expose["exposeId"]},
        }
    contract = tmp_path / "contract.fluid.yaml"
    contract.write_text(yaml.safe_dump(built), encoding="utf-8")
    return contract


@pytest.fixture
def serve(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    contract = _bind(tmp_path, _consumers.with_column_sensitivity())
    return serve_runner(tmp_path, monkeypatch, capsys, contract, expose_id="dues")


_FULL = [(reader, table) for (reader, table, tier) in COLUMN_CELLS if tier == "full"]


@pytest.mark.parametrize(("reader", "table"), _FULL)
def test_a_consumer_is_served_what_the_higher_of_class_and_column_allows(serve, reader, table):
    rc, err, started = serve(consumer=reader, expose_id=table)
    if COLUMN_CELLS[(reader, table, "full")]:
        assert rc == 0 and "consumer_" not in err
        assert len(started) == 1
    else:
        assert rc == 1
        assert _consumers.expected_event(reader, table) in err and reader in err and table in err
        assert started == []


def test_an_external_consumer_cleared_enough_is_still_refused_a_sensitive_column(serve):
    rc, err, started = serve(consumer="auditor", expose_id="lessons")
    assert rc == 1 and "consumer_external_sensitive_full" in err
    assert started == []


@pytest.mark.parametrize(("entry", "named"), BAD_ENTRIES)
def test_an_entry_not_stated_well_is_refused_before_the_transport_starts(
    serve, tmp_path, entry, named
):
    _bind(tmp_path, _consumers.with_listed([entry]) | {"exposes": _exposes(tmp_path)})
    rc, err, started = serve(consumer="c", expose_id="dues", checked=False)
    assert rc == 1
    assert "consumer_declaration_invalid" in err and "'c'" in err and named in err
    assert "consumer_unknown" not in err
    assert started == []


@pytest.mark.parametrize("block", BAD_BLOCKS)
def test_a_malformed_block_is_refused_as_malformed(serve, tmp_path, block):
    _bind(tmp_path, _consumers.with_listed(block) | {"exposes": _exposes(tmp_path)})
    rc, err, started = serve(consumer="c", expose_id="dues", checked=False)
    assert rc == 1
    assert "consumer_declaration_invalid" in err and "malformed" in err
    assert "consumer_unknown" not in err
    assert started == []


def test_the_misspelt_clearance_no_longer_serves_a_confidential_table(serve, tmp_path):
    entries = [{"name": "c", "type": "application", "clearence": "public"}]
    _bind(tmp_path, _consumers.with_listed(entries) | {"exposes": _exposes(tmp_path)})
    rc, err, started = serve(consumer="c", expose_id="dues", checked=False)
    assert rc == 1 and "clearence" in err
    assert started == []


def test_a_consumer_that_states_neither_field_is_still_served(serve, tmp_path):
    entries = [{"name": "c", "type": "application"}]
    _bind(tmp_path, _consumers.with_listed(entries) | {"exposes": _exposes(tmp_path)})
    rc, err, started = serve(consumer="c", expose_id="dues")
    assert rc == 0 and "consumer_" not in err
    assert len(started) == 1


def _exposes(tmp_path: Path) -> Any:
    return _consumers.with_column_sensitivity()["exposes"]


def test_a_summary_with_no_label_is_refused_to_a_reader_below_what_it_sums(
    tmp_path, monkeypatch, capsys
):
    contract = _bind(tmp_path, _consumers.with_unlabelled_summary())
    run = serve_runner(tmp_path, monkeypatch, capsys, contract, expose_id="club")
    rc, err, started = run(consumer="desk", expose_id="club")
    assert rc == 1 and "consumer_above_clearance" in err and "dues_total" in err
    assert started == []
    rc, err, started = run(consumer="steward", expose_id="club")
    assert rc == 0 and len(started) == 1
