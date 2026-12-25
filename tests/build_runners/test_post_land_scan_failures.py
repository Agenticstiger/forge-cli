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


def _run(tmp_path: Path, pre_land: List[str]) -> int:
    from fluid_build.build_runners.duckdb.runner import execute_duckdb_build

    source = tmp_path / "members.csv"
    source.write_text("id,email\n1,reader@example.com\n2,borrower@example.org\n", encoding="utf-8")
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
