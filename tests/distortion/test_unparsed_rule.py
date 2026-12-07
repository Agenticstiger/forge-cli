# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A rule over a moved column that the contract SQL cannot parse is refused, never skipped.

A derived column whose expression does not parse would otherwise be released unmoved beside
the scaled column it is derived from. The plan, a landing and ``fluid mask`` each refuse, naming
the expose and the rule, before any output file exists."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
import yaml

duckdb = pytest.importorskip("duckdb")

from fluid_build.cli import main  # noqa: E402
from fluid_build.distortion import _apply, _keys  # noqa: E402
from tests.build_runners import test_duckdb_distortion_fix_round as T  # noqa: E402
from tests.distortion import _gym, _world  # noqa: E402

pytestmark = pytest.mark.unit

ENV = {_keys.DEFAULT_SECRET_ENV: _world.SECRET}
RULE = "total_from_amount"


@pytest.fixture(autouse=True)
def _secret(monkeypatch):
    monkeypatch.setenv(_keys.DEFAULT_SECRET_ENV, _world.SECRET)
    monkeypatch.setenv("FLUID_PII_HASH_SECRET", "member-hash-salt-0123456789abcdef")


def _unparsed(field: str = "expr", text: str = "ABS(amount)"):
    doc = _world.contract()
    for inv in _gym.expose(doc, "dues")["contract"]["invariants"]:
        if inv["id"] == RULE:
            inv[field] = text
    return doc


def _message(raised) -> str:
    return str(raised.value)


@pytest.mark.parametrize("landed", [None, "dues"])
def test_a_derive_that_does_not_parse_is_refused_by_the_plan(landed):
    with pytest.raises(_apply.DistortionRefused) as raised:
        _apply.DistortionPlan.build(_unparsed(), environ=ENV, landed=landed)
    text = _message(raised)
    assert "dues" in text and RULE in text


def test_a_derive_that_parses_still_plans():
    assert _apply.DistortionPlan.build(_world.contract(), environ=ENV) is not None


def test_a_check_that_does_not_parse_beside_a_moved_column_is_refused():
    doc = _world.contract()
    _gym.expose(doc, "dues")["contract"]["invariants"].append(
        {"id": "amount_is_sane", "check": "total = ABS(amount) + 0"}
    )
    with pytest.raises(_apply.DistortionRefused, match="amount_is_sane"):
        _apply.DistortionPlan.build(doc, environ=ENV)


def test_a_rule_that_does_not_parse_in_an_expose_no_rule_touches_is_not_read():
    doc = _world.contract()
    doc["exposes"].append(
        {
            "exposeId": "notes",
            "kind": "table",
            "binding": {
                "platform": "local",
                "format": "parquet",
                "location": {"path": "./out/notes.parquet"},
            },
            "contract": {
                "schema": [{"name": "note_id", "type": "INTEGER"}],
                "invariants": [{"id": "notes_odd", "check": "ABS(note_id) >= 0"}],
            },
        }
    )
    assert _apply.DistortionPlan.build(doc, environ=ENV) is not None


def test_a_landing_refuses_before_any_file_exists(tmp_path):
    source = T._table(
        tmp_path,
        "dues_id INTEGER, amount DECIMAL(10,2), total DECIMAL(12,2)",
        [(1, Decimal("30.00"), Decimal("30.00"))],
        "dues",
    )
    schema = [
        {"name": "dues_id", "type": "INTEGER"},
        {"name": "amount", "type": "DECIMAL(10,2)"},
        {"name": "total", "type": "DECIMAL(12,2)"},
    ]
    dues = T._expose(
        "dues",
        schema,
        [{"column": "amount", "strategy": "scale"}],
        [{"id": RULE, "derive": "total", "expr": "ABS(amount)"}],
    )
    contract = T._contract(source, [dues], stream="dues", output="dues")
    rc, record = T._run(tmp_path, contract)
    assert rc != 0
    assert RULE in T._run_text(record)
    assert T._landed(tmp_path, "dues") == []
    assert not list((tmp_path / "out").rglob("*.parquet"))


def test_fluid_mask_refuses_before_any_file_exists(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "contract.fluid.yaml").write_text(yaml.safe_dump(_unparsed()), "utf-8")
    records = tmp_path / "records"
    records.mkdir()
    con = duckdb.connect()
    _world.load(con)
    for expose in ("club", "account", "dues"):
        con.execute(f"COPY {expose} TO '{records / (expose + '.parquet')}' (FORMAT parquet)")
    con.close()
    rc = main(["mask", "contract.fluid.yaml", "--in", "records", "--out", "masked"])
    assert rc != 0
    out = capsys.readouterr()
    assert RULE in out.out + out.err
    out_dir = Path(tmp_path / "masked")
    assert not out_dir.exists() or not any(out_dir.iterdir())


class TestReadsOfARuleThatDoesNotParse:
    """An unparsable ``expr``, ``when`` or summary ``filter`` cannot be told apart from one
    that reads a moved column, so the plan refuses it; an unparsable ``check`` sets nothing and
    stays a rule the data check reports as not measured."""

    def test_an_unparsable_when_is_refused_by_id_without_its_text(self):
        from types import SimpleNamespace

        from fluid_build.distortion import _apply

        decl = {"id": "late_dues", "when": "amount >>> 1", "check": "amount > 0"}
        with pytest.raises(_apply.DistortionRefused) as err:
            _apply._fields(SimpleNamespace(exposes={}), "dues", decl)
        assert "late_dues" in str(err.value) and ">>>" not in str(err.value)

    def test_an_unparsable_summary_filter_is_refused(self):
        from types import SimpleNamespace

        from fluid_build.distortion import _apply

        decl = {"id": "club_total", "aggregate": {"from": "dues", "filter": "amount >>> 1"}}
        with pytest.raises(_apply.DistortionRefused):
            _apply._fields(SimpleNamespace(exposes={"dues": object()}), "clubs", decl)

    def test_an_unparsable_check_is_left_out(self):
        from types import SimpleNamespace

        from fluid_build.distortion import _apply

        assert _apply._fields(SimpleNamespace(exposes={}), "dues", {"check": "amount >>> 1"}) == []
