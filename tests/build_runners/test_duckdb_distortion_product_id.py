# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A distortion draws its parameters from the product ``id``: a contract without a usable one
is refused before anything is read or written, and the refusal names the field, never a value."""

from __future__ import annotations

import pytest
import yaml

duckdb = pytest.importorskip("duckdb")

from fluid_build.cli import main  # noqa: E402
from fluid_build.distortion import _apply, _keys  # noqa: E402
from tests.build_runners import test_duckdb_distortion_at_landing as landing  # noqa: E402
from tests.distortion import _world  # noqa: E402

pytestmark = pytest.mark.unit

MISSING = object()
BAD_IDS = [MISSING, "", "   ", 7, None, ["library.loans"]]
IDS = ["missing", "empty", "blank", "integer", "null", "list"]


@pytest.fixture(autouse=True)
def _secret(monkeypatch):
    monkeypatch.setenv(_keys.DEFAULT_SECRET_ENV, landing.SECRET)


def _with_id(doc, value):
    if value is MISSING:
        doc.pop("id", None)
    else:
        doc["id"] = value
    return doc


@pytest.mark.parametrize("bad", BAD_IDS, ids=IDS)
def test_the_plan_refuses_a_contract_without_a_usable_id(bad):
    doc = _with_id(_world.contract(), bad)
    with pytest.raises(_apply.DistortionRefused) as caught:
        _apply.DistortionPlan.build(doc, environ={_keys.DEFAULT_SECRET_ENV: _world.SECRET})
    assert "`id`" in str(caught.value)


@pytest.mark.parametrize("bad", BAD_IDS, ids=IDS)
def test_a_landing_refuses_and_writes_nothing(tmp_path, caplog, bad):
    doc = _with_id(landing._contract(tmp_path, landing.RULES), bad)
    caplog.set_level("ERROR")
    try:
        rc = landing.execute_duckdb_build(doc["builds"][0], doc, tmp_path)
    except TypeError:
        # A non-string id also cannot name the run-record folder: that is the state store's own
        # limit, reached only after the refusal below was logged and nothing had landed.
        rc = 1
    assert rc != 0
    assert not (tmp_path / "out" / "loans.parquet").exists()
    refusal = [r.getMessage() for r in caplog.records if "masking:" in r.getMessage()]
    assert refusal and "`id`" in refusal[0]
    assert landing.PRODUCT not in refusal[0]


@pytest.mark.parametrize("bad", BAD_IDS, ids=IDS)
def test_fluid_mask_refuses_and_writes_nothing(tmp_path, monkeypatch, capsys, bad):
    monkeypatch.chdir(tmp_path)
    doc = _with_id(_world.contract(), bad)
    (tmp_path / "contract.fluid.yaml").write_text(yaml.safe_dump(doc), "utf-8")
    (tmp_path / "records").mkdir()
    con = duckdb.connect()
    _world.load(con)
    for expose in ("club", "account", "dues"):
        con.execute(
            f"COPY {expose} TO '{tmp_path / 'records' / (expose + '.parquet')}' (FORMAT parquet)"
        )
    con.close()
    rc = main(["mask", "contract.fluid.yaml", "--in", "records", "--out", "masked"])
    shown = capsys.readouterr().out
    assert rc != 0
    assert "`id`" in shown
    assert not list((tmp_path / "masked").glob("*.parquet"))
    assert "library.loans" not in shown
