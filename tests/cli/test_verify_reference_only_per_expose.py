# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid verify`` decides for each expose whether forge-cli writes its table.

A table no build of the contract writes, or that reference builds alone write, belongs to a
pipeline outside forge-cli: it may not be there yet, which is an INFO line. One reference build
used to say that for every expose, and a contract with no build was held to tables it never
said it writes. A check that could not look is an error for either.
"""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest
import yaml

from fluid_build.cli import build_parser
from fluid_build.cli import verify as verify_mod

FORGE = {"id": "load", "pattern": "embedded-logic", "engine": "sql"}
OUTSIDE = {"id": "nightly", "pattern": "hybrid-reference", "engine": "python"}


@pytest.fixture(autouse=True)
def _workdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)


def _contract(
    root: Path, builds: Optional[List[Dict[str, Any]]], names: tuple = ("loans", "books")
) -> Path:
    contract: Dict[str, Any] = {
        "fluidVersion": "0.7.5",
        "kind": "DataProduct",
        "id": "library.shelf",
        "name": "Shelf",
        "domain": "library",
        "metadata": {"layer": "Bronze", "owner": {"team": "t", "email": "t@example.com"}},
        "exposes": [
            {
                "exposeId": name,
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "csv",
                    "location": {"path": f"{name}.csv"},
                },
                "contract": {"schema": [{"name": "id", "type": "string"}]},
            }
            for name in names
        ],
    }
    if builds is not None:
        contract["builds"] = builds
    path = root / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    return path


def _verify(contract: Path, *flags: str) -> int:
    args = build_parser().parse_args(["verify", str(contract), *flags])
    return verify_mod.run(args, logging.getLogger("test"))


def _printed(capsys: pytest.CaptureFixture[str]) -> str:
    out = capsys.readouterr()
    return " ".join((out.out + out.err).split())


@pytest.mark.parametrize("builds", [None, []], ids=["no key", "empty"])
def test_a_missing_table_no_build_writes_is_info(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], builds: Optional[list]
) -> None:
    contract = _contract(tmp_path, builds)

    assert _verify(contract) == 0

    text = _printed(capsys)
    assert "Not built yet (reference-only): 2" in text
    assert "reference-only: every expose" in text


def test_strict_still_fails_when_nothing_was_verified(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    contract = _contract(tmp_path, None)

    assert _verify(contract, "--strict") == 1
    assert "nothing was verified: all 2 expose(s) were skipped" in _printed(capsys)
    assert _verify(contract, "--strict", "--warn-only") == 0


def test_a_mixed_contract_fails_for_the_table_its_own_build_writes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    builds = [{**FORGE, "outputs": ["loans"]}, {**OUTSIDE, "outputs": ["books"]}]
    contract = _contract(tmp_path, builds)

    assert _verify(contract) == 1

    text = _printed(capsys)
    assert "Error: Output file not found" in text
    # A path longer than the terminal is wide is printed over two lines, cut anywhere.
    assert "loans.csv" in text.replace(" ", "")
    assert "Error: 1" in text
    assert "Not built yet (reference-only): 1" in text
    assert "(reference-only: books;" in text


def test_an_expose_no_build_names_is_outside_beside_one_that_is_named(tmp_path: Path) -> None:
    contract = _contract(tmp_path, [{**FORGE, "outputs": ["loans"]}])
    (tmp_path / "loans.csv").write_text("id\nl1\n", encoding="utf-8")

    assert _verify(contract, "--strict") == 0
    assert _verify(contract, "--strict", "--require-every-port") == 1


def _table(platform: str = "local", format_type: str = "csv") -> Dict[str, Any]:
    return {"exposeId": "loans", "binding": {"platform": platform, "format": format_type}}


@pytest.mark.parametrize(
    "builds, expected",
    [
        (None, True),
        ([OUTSIDE], True),
        ([FORGE], False),
        # A build that names no outputs may write every expose, so the forge build decides.
        ([FORGE, OUTSIDE], False),
        ([{**FORGE, "outputs": ["loans"]}, {**OUTSIDE, "outputs": ["loans"]}], False),
        ([{**FORGE, "outputs": ["books"]}, {**OUTSIDE, "outputs": ["loans"]}], True),
        ([{**FORGE, "outputs": ["books"]}], True),
        # A forge build that does not say what it writes may write this expose.
        ([{**FORGE, "outputs": []}], False),
        ([{**FORGE, "outputs": ["laons"]}], False),
        ([{**OUTSIDE, "outputs": ["laons"]}], True),
        # Also beside a reference build that names nothing, but not once one names the expose.
        ([{**FORGE, "outputs": ["laons"]}, OUTSIDE], False),
        ([{**FORGE, "outputs": []}, OUTSIDE], False),
        ([{**FORGE, "outputs": ["laons"]}, {**OUTSIDE, "outputs": ["loans"]}], True),
        # Builds that cannot be read say nothing of who writes the expose.
        ({"load": FORGE}, False),
        (["load"], False),
        ([OUTSIDE, "load"], False),
    ],
)
def test_who_writes_the_expose_decides(builds: Any, expected: bool) -> None:
    contract = {"exposes": [_table(), {"exposeId": "books"}], "builds": builds}

    assert verify_mod._is_reference_only(contract, "loans", _table()) is expected


def test_a_topic_no_build_writes_is_still_expected() -> None:
    topic = _table("kafka", "kafka_topic")

    assert verify_mod._is_kafka_topic(topic["binding"])
    assert verify_mod._is_reference_only({"exposes": [topic]}, "loans", topic) is False
    assert verify_mod._is_reference_only({"builds": [OUTSIDE]}, "loans", topic) is True


# -- a check that could not look is an error, whoever writes the table -----------------------


def _bigquery(monkeypatch: pytest.MonkeyPatch, raised: Exception) -> Dict[str, Any]:
    from fluid_build.build_runners import _bigquery_load

    def get_table(_: str) -> Any:
        raise raised

    client = SimpleNamespace(get_table=get_table, project="garden")
    monkeypatch.setattr(_bigquery_load, "_bigquery_module", lambda: SimpleNamespace())
    monkeypatch.setattr(verify_mod, "_bigquery_verify_client", lambda *_: (client, "garden"))
    return verify_mod.verify_bigquery_table("garden", "beds", "herbs", [])


def test_bigquery_says_not_found_only_for_a_table_that_is_not_there(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class NotFound(Exception):
        code = 404

    missing = _bigquery(monkeypatch, NotFound("Not found: Table garden:beds.herbs"))
    assert missing["exists"] is False
    assert missing["error"] == "Table not found: garden.beds.herbs"

    denied = _bigquery(monkeypatch, PermissionError("403 Access Denied"))
    assert denied["status"] == "error" and denied["exists"] is None
    assert "could not be read: 403 Access Denied" in denied["error"]


def test_a_snowflake_login_that_fails_is_not_a_missing_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fluid_build.providers.snowflake import connection

    def refused(**_: Any) -> Any:
        raise RuntimeError("Incorrect username or password was specified")

    monkeypatch.setattr(connection, "SnowflakeConnection", refused)

    result = verify_mod.verify_snowflake_table(
        account="a", warehouse="w", database="D", schema="S", table="T", expected_schema=[]
    )

    assert result["status"] == "error" and result["exists"] is None


@pytest.mark.parametrize(
    "state, exists", [("no_record", False), ("failed", None), ("untrusted", None)]
)
def test_an_iceberg_publish_that_failed_is_not_one_that_has_not_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str, exists: Optional[bool]
) -> None:
    from fluid_build.providers.local import iceberg_publish

    (tmp_path / "loans.parquet").write_bytes(b"landed")
    monkeypatch.setattr(iceberg_publish, "landing_file", lambda _: str(tmp_path / "loans.parquet"))
    monkeypatch.setattr(iceberg_publish, "publish_state", lambda *_: (state, "why"))
    expose = {
        "exposeId": "loans",
        "binding": {
            "platform": "local",
            "format": "iceberg",
            "location": {"database": "library", "table": "loans"},
        },
    }

    result = verify_mod._unpublished_table(expose, tmp_path)

    assert result is not None and result["status"] == "error"
    assert result["exists"] is exists


def test_an_unset_variable_is_an_error_for_a_table_no_build_writes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SHELF_FOLDER", raising=False)
    contract = _contract(tmp_path, None, ("loans",))
    text = contract.read_text(encoding="utf-8")
    contract.write_text(text.replace("loans.csv", "'{{ env.SHELF_FOLDER }}/loans.csv'"))

    assert _verify(contract) == 1
    assert "SHELF_FOLDER" in _printed(capsys)
