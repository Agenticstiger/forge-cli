# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A hook that fails over the landed sample leaves a trace: a warning and a line in the run record.

The DuckDB runner runs the hook chain over a sample of each landed stream, to classify PII
columns. A hook that raised there was logged at debug level and the stream skipped, so a run
without its scan looked like a run that found nothing. The scan stays a check after landing
(the rows are there, and a read that fails or a hook that fails already did not fail the
run), so the failure is shown, not raised: a warning that names the hook and the class of the
error, and ``facets.pii_scan_failures`` in the run record for ``fluid verify`` and the report.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

duckdb = pytest.importorskip("duckdb")

pytestmark = pytest.mark.unit

_CONTRACT = """\
fluidVersion: "0.7.5"
kind: DataProduct
id: library.members
name: Members
builds:
  - id: ingest
    pattern: acquisition
    engine: duckdb
    properties:
      preLand: {pre_land}
      source:
        kind: filesystem
        mode: full_refresh
        connection: {{uri: {source}}}
        reader: {{format: csv, options: {{all_varchar: true}}}}
        streams: [members]
      sink: {{format: parquet}}
    outputs: [members]
exposes:
  - exposeId: members
    kind: table
    binding:
      platform: local
      format: parquet
      location: {{path: ./out/members.parquet}}
    contract:
      schema:
        - {{name: id, type: VARCHAR}}
        - {{name: email, type: VARCHAR}}
"""


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("FLUID_PII_TOKENIZATION_KEY", "a-key-of-some-length-for-the-hook")
    monkeypatch.chdir(tmp_path)


_ROWS = "id,email\n1,reader@example.com\n2,borrower@example.org\n"


def _run(tmp_path: Path, pre_land: List[str], rows: str = _ROWS) -> int:
    from fluid_build.build_runners.duckdb.runner import execute_duckdb_build

    source = tmp_path / "members.csv"
    source.write_text(rows, encoding="utf-8")
    doc = yaml.safe_load(_CONTRACT.format(pre_land=json.dumps(pre_land), source=source.as_posix()))
    return execute_duckdb_build(doc["builds"][0], doc, tmp_path)


def _facets(tmp_path: Path) -> Dict[str, Any]:
    (record,) = (tmp_path / ".fluid" / "runs").rglob("*.json")
    return dict(json.loads(record.read_text(encoding="utf-8"))["facets"])


def _landed(tmp_path: Path) -> bool:
    return (tmp_path / "out" / "members.parquet").exists()


def test_a_scan_that_runs_leaves_no_failure(tmp_path: Path) -> None:
    assert _run(tmp_path, ["dlp_scan"]) == 0

    facets = _facets(tmp_path)
    assert facets["pii_findings"] == {"members": ["email"]}
    assert "pii_scan_failures" not in facets
    assert facets["pii_scanned_streams"] == ["members"]


def test_a_hook_that_raises_over_the_sample_is_named_in_a_warning_and_the_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from fluid_build.build_runners.hooks import dlp_scan

    def broken(self: Any, records: Any, ctx: Any) -> Any:
        raise RuntimeError("private text that must not be shown")

    monkeypatch.setattr(dlp_scan.DlpScanHook, "apply", broken)

    with caplog.at_level(logging.WARNING):
        assert _run(tmp_path, ["dlp_scan"]) == 0  # the rows are landed: a check does not fail it

    assert _landed(tmp_path)
    assert "hook_chain_run_failed stream=members hook=dlp_scan err=RuntimeError" in caplog.text
    assert "private text" not in caplog.text
    facets = _facets(tmp_path)
    assert facets["pii_scan_failures"] == {"members": {"hook": "dlp_scan", "error": "RuntimeError"}}
    assert "pii_findings" not in facets


def test_the_hook_that_failed_is_the_one_named_when_a_chain_holds_two(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from fluid_build.build_runners.hooks import tokenize_pii

    def broken(self: Any, records: Any, ctx: Any) -> Any:
        raise ValueError("also private")

    monkeypatch.setattr(tokenize_pii.TokenizePiiHook, "apply", broken)

    with caplog.at_level(logging.WARNING):
        assert _run(tmp_path, ["dlp_scan", "tokenize_pii"]) == 0

    assert "hook=tokenize_pii err=ValueError" in caplog.text and "also private" not in caplog.text
    assert _facets(tmp_path)["pii_scan_failures"] == {
        "members": {"hook": "tokenize_pii", "error": "ValueError"}
    }


def test_a_stream_that_cannot_be_read_back_is_recorded_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from fluid_build.build_runners.duckdb import runner

    def unreadable(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError("/private/path/members.parquet")

    monkeypatch.setattr(runner, "_landed_relation_of", unreadable)

    with caplog.at_level(logging.WARNING):
        assert _run(tmp_path, ["dlp_scan"]) == 0

    assert "post_land_hook_read_failed stream=members err=OSError" in caplog.text
    assert "private/path" not in caplog.text
    assert _facets(tmp_path)["pii_scan_failures"] == {"members": {"hook": None, "error": "OSError"}}


def test_a_scan_that_fails_as_a_whole_is_recorded_for_every_stream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from fluid_build.build_runners.duckdb import runner

    def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("private text")

    monkeypatch.setattr(runner, "_run_post_land_hooks", broken)

    with caplog.at_level(logging.WARNING):
        assert _run(tmp_path, ["dlp_scan"]) == 0

    assert "post_land_hook_failed: RuntimeError" in caplog.text
    assert _facets(tmp_path)["pii_scan_failures"] == {"*": {"hook": None, "error": "RuntimeError"}}


def test_a_build_that_names_no_hook_has_no_scan_and_no_failure(tmp_path: Path) -> None:
    assert _run(tmp_path, []) == 0

    facets = _facets(tmp_path)
    assert "pii_scan_failures" not in facets and "pii_findings" not in facets


# ── the chain says which hook raised ─────────────────────────────────────


def test_a_hook_whose_name_cannot_be_read_does_not_hide_its_own_error() -> None:
    from fluid_build.api.hooks import HookChain, HookResult

    class Odd:
        @property
        def name(self) -> str:
            raise RuntimeError("the name is not for reading")

        def apply(self, records: Any, ctx: Any) -> HookResult:
            raise KeyError("the real error")

    with pytest.raises(KeyError, match="the real error"):
        HookChain([Odd()]).run([{"a": 1}])


def test_a_chain_names_the_hook_that_raised_and_changes_nothing_else() -> None:
    from fluid_build.api.hooks import HookChain, HookResult

    class Fine:
        name = "fine"

        def apply(self, records: Any, ctx: Any) -> HookResult:
            return HookResult(records=records)

    class Broken:
        name = "broken_one"

        def apply(self, records: Any, ctx: Any) -> HookResult:
            raise KeyError("x")

    with pytest.raises(KeyError) as raised:
        HookChain([Fine(), Broken()]).run([{"a": 1}])

    assert raised.value.fluid_hook == "broken_one"  # type: ignore[attr-defined]
    assert type(raised.value) is KeyError and raised.value.args == ("x",)


def test_tokenize_pii_names_the_column_and_changes_no_value(tmp_path, monkeypatch) -> None:
    """Its name says more than it does: masking at landing is ``policy.privacy.masking``."""
    monkeypatch.setenv("FLUID_PII_TOKENIZATION_KEY", "k" * 32)
    assert _run(tmp_path, ["tokenize_pii"]) == 0
    (landed,) = tmp_path.rglob("*.parquet")
    values = duckdb.connect().execute(f"SELECT email FROM read_parquet('{landed}')").fetchall()
    assert values and all("@" in value for (value,) in values)


def test_emit_lineage_input_says_that_it_does_nothing(tmp_path, caplog) -> None:
    with caplog.at_level(logging.WARNING):
        assert _run(tmp_path, ["emit_lineage_input"]) == 0
    assert caplog.text.count("preLand_hook_does_nothing hook=emit_lineage_input") == 1


@pytest.mark.parametrize(
    ("value", "labels"),
    [
        ("reader@example.com", ["email"]),
        ("+44 20 7946 0958", ["phone"]),
        ("4111 1111 1111 1111", ["phone", "credit_card"]),
        ("card 4111-1111-1111-1111, paid", ["credit_card"]),
        ("2026-12-24", []),
        ("4111 1111 1111 1112", ["phone"]),
    ],
)
def test_what_the_built_in_patterns_name(value, labels) -> None:
    from fluid_build.build_runners.hooks.dlp_scan import _classify_value

    assert _classify_value(value) == labels


def test_a_hashed_or_tokenized_value_is_not_named_as_a_card_number() -> None:
    """The Luhn sum was taken over the digits of any text: it holds for one hash in ten."""
    import hashlib

    from fluid_build.build_runners.hooks.dlp_scan import _classify_value

    hashes = [hashlib.sha256(str(n).encode()).hexdigest() for n in range(500)]
    assert [h for h in hashes if _classify_value(h) or _classify_value(h[:32])] == []


# ── a build that names the tokenizer alone ─────────────────────────────────


@pytest.mark.parametrize(
    "pre_land",
    [
        ["tokenize_pii"],
        ["tokenize"],
        ["tokenize_pii", "dlp_scan"],
        ["dlp_scan", "tokenize_pii"],
        ["tokenize", "tokenize_pii"],
    ],
    ids=lambda names: "+".join(names),
)
def test_the_tokenizer_names_the_columns_as_the_scan_does(
    tmp_path: Path, pre_land: List[str]
) -> None:
    """``tokenize_pii`` works on what another hook recognised. Alone it had nothing to work on, and
    the run was recorded as a scan that found nothing."""
    assert _run(tmp_path, pre_land) == 0

    facets = _facets(tmp_path)
    assert facets["pii_findings"] == {"members": ["email"]}
    assert facets["pii_scanned_streams"] == ["members"]
    rows = duckdb.sql(f"SELECT email FROM '{tmp_path}/out/members.parquet' ORDER BY id").fetchall()
    assert rows == [("reader@example.com",), ("borrower@example.org",)]  # no value changes


@pytest.mark.parametrize("pre_land", [["tokenize_pii"], ["dlp_scan"]], ids=lambda names: names[0])
def test_clean_rows_are_scanned_and_nothing_is_found(tmp_path: Path, pre_land: List[str]) -> None:
    from fluid_build.cli._acquisition_stage_ext import _pii_scan_notes

    assert _run(tmp_path, pre_land, "id,email\n1,none\n2,none\n") == 0

    facets = _facets(tmp_path)
    assert "pii_findings" not in facets and facets["pii_scanned_streams"] == ["members"]
    assert _pii_scan_notes({"properties": {"preLand": pre_land}}, {"facets": facets}) == [
        "PII scan: nothing found in a sample of members"
    ]


@pytest.mark.parametrize("rows", ["id,email\n1,reader@example.com\n", "id,email\n"])
def test_a_chain_that_recognises_nothing_is_no_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rows: str
) -> None:
    """Whatever hook comes later: without one that recognises something, the record holds no scan."""
    from fluid_build.api.hooks import HookResult
    from fluid_build.build_runners.hooks import start
    from fluid_build.cli._acquisition_stage_ext import _pii_scan_notes

    class CountsRows:
        name = "counts_rows"

        def apply(self, records: Any, ctx: Any) -> HookResult:
            return HookResult(records=records, metadata={"rows": len(records)})

    monkeypatch.setattr(start, "start_pre_land_hooks", lambda ids, build_id=None: [CountsRows()])

    assert _run(tmp_path, ["tokenize_pii"], rows) == 0

    facets = _facets(tmp_path)
    assert "pii_scanned_streams" not in facets and "pii_findings" not in facets
    assert _pii_scan_notes({"properties": {"preLand": ["tokenize_pii"]}}, {"facets": facets}) == [
        "PII scan: the last run records no scan"
    ]


def test_a_hook_that_labels_a_column_has_scanned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hook of somebody else's that does not say what it is, but names a column."""
    from fluid_build.api.hooks import HookResult
    from fluid_build.build_runners.hooks import start

    class Labels:
        name = "labels"

        def apply(self, records: Any, ctx: Any) -> HookResult:
            return HookResult(records=records, classifications={"id": ["reader_number"]})

    monkeypatch.setattr(start, "start_pre_land_hooks", lambda ids, build_id=None: [Labels()])

    assert _run(tmp_path, ["tokenize_pii"]) == 0

    facets = _facets(tmp_path)
    assert facets["pii_findings"] == {"members": ["id"]}
    assert facets["pii_scanned_streams"] == ["members"]


def test_a_stream_that_cannot_be_read_is_not_scanned_for_the_tokenizer_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fluid_build.build_runners.duckdb import runner

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("private text that must not be shown")

    monkeypatch.setattr(runner, "_landed_relation_of", broken)

    assert _run(tmp_path, ["tokenize_pii"]) == 0

    facets = _facets(tmp_path)
    assert facets["pii_scan_failures"] == {"members": {"hook": None, "error": "RuntimeError"}}
    assert "pii_scanned_streams" not in facets


def test_a_scan_that_raises_under_the_tokenizer_alone_is_no_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fluid_build.build_runners.hooks import dlp_scan

    def broken(self: Any, records: Any, ctx: Any) -> Any:
        raise RuntimeError("private text that must not be shown")

    monkeypatch.setattr(dlp_scan.DlpScanHook, "apply", broken)

    assert _run(tmp_path, ["tokenize_pii"]) == 0

    facets = _facets(tmp_path)
    assert facets["pii_scan_failures"] == {"members": {"hook": "dlp_scan", "error": "RuntimeError"}}
    assert "pii_scanned_streams" not in facets
