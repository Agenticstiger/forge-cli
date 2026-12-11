# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid mask`` with a string rule on more than one expose: each expose calls its own
function and secret, and a missing dependency is a refusal, not a traceback."""

from __future__ import annotations

import pytest
import yaml

duckdb = pytest.importorskip("duckdb")

from fluid_build.build_runners import _masking  # noqa: E402
from fluid_build.cli import main  # noqa: E402

pytestmark = pytest.mark.unit

SALT_A = "library-salt-a-0123456789abcdef"  # pragma: allowlist secret
SALT_B = "garden-salt-b-fedcba9876543210"  # pragma: allowlist secret


def _expose(expose_id, column, salt_env):
    return {
        "exposeId": expose_id,
        "kind": "table",
        "binding": {
            "platform": "local",
            "format": "parquet",
            "location": {"path": f"./out/{expose_id}.parquet"},
        },
        "policy": {
            "privacy": {
                "masking": [{"column": column, "strategy": "hash", "params": {"saltEnv": salt_env}}]
            }
        },
        "contract": {"schema": [{"name": column, "type": "VARCHAR"}]},
    }


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FLUID_PII_LIBRARY_SALT", SALT_A)
    monkeypatch.setenv("FLUID_PII_GARDEN_SALT", SALT_B)
    doc = {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.members",
        "name": "Members",
        "exposes": [
            _expose("members", "card", "FLUID_PII_LIBRARY_SALT"),
            _expose("beds", "label", "FLUID_PII_GARDEN_SALT"),
        ],
    }
    (tmp_path / "contract.fluid.yaml").write_text(yaml.safe_dump(doc), "utf-8")
    (tmp_path / "records").mkdir()
    con = duckdb.connect()
    for name, column, value in (("members", "card", "c-100"), ("beds", "label", "rose")):
        con.execute(f"CREATE OR REPLACE TABLE t AS SELECT '{value}' AS {column}")
        con.execute(
            f"COPY t TO '{(tmp_path / 'records' / (name + '.parquet')).as_posix()}' "
            "(FORMAT parquet)"
        )
    con.close()
    return tmp_path


def _value(path, column):
    con = duckdb.connect()
    try:
        return con.execute(f"SELECT {column} FROM read_parquet('{path.as_posix()}')").fetchone()[0]
    finally:
        con.close()


def test_each_expose_calls_its_own_function_and_secret(workspace, capsys):
    rc = main(["mask", "contract.fluid.yaml", "--in", "records", "--out", "masked"])
    assert rc == 0, capsys.readouterr().out
    members = _value(workspace / "masked" / "members.parquet", "card")
    beds = _value(workspace / "masked" / "beds.parquet", "label")
    assert members != "c-100" and beds != "rose"
    assert len(members) == 64 and len(beds) == 64
    assert members != beds


def test_a_missing_dependency_is_a_refusal_naming_it(workspace, monkeypatch, capsys):
    def missing():
        raise _masking.MaskingDependencyMissing("masking at landing needs numpy")

    monkeypatch.setattr(_masking, "require_udf_dependencies", missing)
    rc = main(["mask", "contract.fluid.yaml", "--in", "records", "--out", "masked"])
    out = capsys.readouterr().out
    assert rc != 0
    assert "mask_rule_refused" in out and "needs numpy" in out
    assert "Unexpected error" not in out
    assert not (workspace / "masked" / "members.parquet").exists()
