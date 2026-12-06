# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid mask``: masking rules applied to records, the contract's rules held."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

duckdb = pytest.importorskip("duckdb")

from fluid_build.cli import main  # noqa: E402
from fluid_build.distortion import _keys  # noqa: E402
from tests.distortion import _gym, _world  # noqa: E402

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _secret(monkeypatch):
    monkeypatch.setenv(_keys.DEFAULT_SECRET_ENV, _world.SECRET)
    monkeypatch.setenv("FLUID_PII_HASH_SECRET", "member-hash-salt-0123456789abcdef")


def _records(directory: Path, doc, extra=None) -> None:
    directory.mkdir(exist_ok=True)
    con = duckdb.connect()
    _world.load(con)
    for statement in extra or []:
        con.execute(statement)
    for expose in ("club", "account", "dues"):
        con.execute(f"COPY {expose} TO '{directory / (expose + '.parquet')}' (FORMAT parquet)")
    con.close()


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "contract.fluid.yaml").write_text(yaml.safe_dump(_world.contract()), "utf-8")
    _records(tmp_path / "records", None)
    return tmp_path


def _mask(*extra):
    return main(["mask", "contract.fluid.yaml", "--in", "records", "--out", "masked", *extra])


def _read(path: Path, sql: str = "SELECT * FROM t"):
    con = duckdb.connect()
    rows = con.execute(f"WITH t AS (SELECT * FROM read_parquet('{path}')) {sql}").fetchall()
    types = [r[1] for r in con.execute(f"DESCRIBE SELECT * FROM read_parquet('{path}')").fetchall()]
    con.close()
    return rows, types


def test_masked_records_keep_types_and_the_contracts_rules(workspace, capsys):
    assert _mask() == 0
    out = workspace / "masked"
    assert {p.name for p in out.iterdir()} == {
        "club.parquet",
        "account.parquet",
        "dues.parquet",
        "masking.json",
    }
    dues, types = _read(out / "dues.parquet")
    assert types[5] == "DECIMAL(10,2)" and types[7] == "DECIMAL(12,2)"
    assert all(r[7] == r[5] * r[6] for r in dues)
    clubs, _ = _read(out / "club.parquet")
    assert all(c[3] == sum(r[5] for r in dues if r[2] == c[0]) for c in clubs)
    assert all(r[4] >= r[3] for r in dues)
    assert [r[5] for r in dues] != [d[5] for d in _world.DUES]


def test_the_record_holds_columns_kinds_families_and_counts_only(workspace, capsys):
    assert _mask() == 0
    document = json.loads((workspace / "masked" / "masking.json").read_text("utf-8"))
    assert document["exposes"]["dues"]["rows"] == len(_world.DUES)
    columns = {c["column"]: c for c in document["exposes"]["dues"]["columns"]}
    assert columns["dues.amount"]["kind"] == "scale"
    assert columns["dues.amount"]["family"] == "dues.amount"
    assert isinstance(columns["dues.amount"]["unchanged"], int)
    assert set(columns["dues.amount"]) == {"column", "kind", "family", "unchanged"}
    assert columns["dues.total"]["kind"] == "derived"
    assert document["rules"]["alreadyFailing"] == []


def test_no_file_or_output_holds_a_parameter_or_the_secret(workspace, capsys):
    assert _mask("--json") == 0
    shown = capsys.readouterr().out
    key = _keys.read_key(_keys.SecretSource())
    from fluid_build.distortion import _apply, _draws

    plan = _apply.DistortionPlan.build(_world.contract())
    factor = str(_draws.scale_factor(key, plan.targets[("dues", "amount")].family.key))
    blobs = [shown.encode()] + [p.read_bytes() for p in (workspace / "masked").iterdir()]
    for blob in blobs:
        assert _world.SECRET.encode() not in blob
        assert factor.encode() not in blob


def test_a_missing_record_file_is_refused_by_name_and_nothing_is_written(workspace, capsys):
    (workspace / "records" / "club.parquet").unlink()
    assert _mask() == 1
    assert "club" in capsys.readouterr().out
    assert not list((workspace / "masked").glob("*")) if (workspace / "masked").exists() else True


def test_a_rule_that_held_and_would_break_refuses_the_write_naming_it(workspace, capsys):
    doc = _world.contract()
    dues = _gym.expose(doc, "dues")
    dues["contract"]["schema"].append({"name": "cap", "type": "DECIMAL(10,2)"})
    dues["contract"]["invariants"].append({"id": "cap_matches_amount", "check": "amount <= cap"})
    (workspace / "contract.fluid.yaml").write_text(yaml.safe_dump(doc), "utf-8")
    _records(
        workspace / "records",
        doc,
        ["ALTER TABLE dues ADD COLUMN cap DECIMAL(10,2)", "UPDATE dues SET cap = amount"],
    )
    assert _mask() == 1
    assert "cap_matches_amount" in capsys.readouterr().out
    assert not (workspace / "masked").exists() or not list((workspace / "masked").glob("*.parquet"))


def test_a_literal_bound_that_held_and_would_break_refuses_the_write_naming_it(workspace, capsys):
    doc = _world.contract()
    _gym.expose(doc, "dues")["contract"]["invariants"].append(
        {"id": "amount_in_the_price_list", "check": "amount BETWEEN 12.25 AND 80"}
    )
    (workspace / "contract.fluid.yaml").write_text(yaml.safe_dump(doc), "utf-8")
    assert _mask() == 1
    assert "amount_in_the_price_list" in capsys.readouterr().out
    assert not (workspace / "masked").exists() or not list((workspace / "masked").glob("*.parquet"))


def test_a_rule_that_already_failed_is_reported_and_does_not_block(workspace, capsys):
    doc = _world.contract()
    _gym.expose(doc, "dues")["contract"]["invariants"].append(
        {"id": "months_over_a_hundred", "check": "months > 100"}
    )
    (workspace / "contract.fluid.yaml").write_text(yaml.safe_dump(doc), "utf-8")
    assert _mask() == 0
    document = json.loads((workspace / "masked" / "masking.json").read_text("utf-8"))
    assert document["rules"]["alreadyFailing"] == ["months_over_a_hundred"]


def test_string_strategies_apply_through_the_same_command(workspace, capsys):
    doc = _world.contract()
    _gym.expose(doc, "account")["policy"]["privacy"]["masking"] = [
        {"column": "plan_tier", "strategy": "hash"},
        {"column": "joined_on", "strategy": "shift"},
    ]
    _gym.expose(doc, "account")["contract"]["schema"][3]["type"] = "string"
    (workspace / "contract.fluid.yaml").write_text(yaml.safe_dump(doc), "utf-8")
    assert _mask("--expose", "account") == 0
    rows, _ = _read(workspace / "masked" / "account.parquet")
    assert all(len(r[3]) == 64 for r in rows)


def test_csv_records_are_read(workspace, capsys):
    con = duckdb.connect()
    con.execute(
        f"COPY (SELECT * FROM read_parquet('{workspace / 'records' / 'account.parquet'}')) "
        f"TO '{workspace / 'records' / 'account.csv'}' (HEADER)"
    )
    (workspace / "records" / "account.parquet").unlink()
    assert _mask() == 0
    assert (workspace / "masked" / "account.parquet").is_file()


def test_the_secret_is_named_when_it_is_missing(workspace, monkeypatch, capsys):
    monkeypatch.delenv(_keys.DEFAULT_SECRET_ENV)
    assert _mask() == 1
    assert _keys.DEFAULT_SECRET_ENV in capsys.readouterr().out
    assert not (workspace / "masked").exists() or not list((workspace / "masked").glob("*.parquet"))


def test_help_lists_the_flags(capsys):
    assert main(["mask", "--help"]) == 0
    text = capsys.readouterr().out
    assert "--in" in text and "--out" in text and "--expose" in text


def test_two_runs_give_the_same_records(workspace):
    assert _mask() == 0
    first = _read(workspace / "masked" / "dues.parquet")[0]
    assert _mask() == 0
    assert _read(workspace / "masked" / "dues.parquet")[0] == first
