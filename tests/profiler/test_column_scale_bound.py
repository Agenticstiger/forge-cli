# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A column type whose scale no database holds is refused before a record is read."""

from __future__ import annotations

import json
import tracemalloc

import pytest

from fluid_build.cli import main
from fluid_build.profiler import runner, sources
from tests.profiler._fake_backend import FakeBackend

pytestmark = pytest.mark.unit


def _contract(type_name: str) -> dict:
    return {
        "exposes": [
            {
                "exposeId": "shop",
                "contract": {
                    "schema": [
                        {"name": "price", "type": type_name},
                        {"name": "label", "type": "string"},
                    ]
                },
            }
        ]
    }


def test_every_expose_is_checked_before_the_first_one_is_read():
    contract = _contract("decimal(10, 2)")
    contract["exposes"].append(
        {
            "exposeId": "stock",
            "contract": {"schema": [{"name": "weight", "type": "decimal(10, 12)"}]},
        }
    )
    exposes = [type("Exposed", (), {"expose_id": name}) for name in ("shop", "stock")]
    with pytest.raises(runner.ProfileError) as info:
        runner._check_scales(contract, exposes)
    assert "stock" in str(info.value) and "above its precision" in str(info.value)


@pytest.mark.parametrize(
    "type_name",
    [
        "decimal(10, 999)",
        "decimal(5, 50)",
        "numeric(38, 39)",
        "decimal(1000, 77)",
        "decimal(38,50000000)",
    ],
)
def test_a_scale_above_the_precision_or_any_database_is_refused_naming_the_column(type_name):
    with pytest.raises(runner.ProfileError) as info:
        runner.column_scales(_contract(type_name), "shop")
    assert info.value.event == "profile_column_scale_refused"
    assert "'price'" in str(info.value)
    assert info.value.context["read"] == "nothing: no record was read"


@pytest.mark.parametrize(
    ("type_name", "scale"),
    [
        ("decimal(38,38)", 38),
        ("decimal(10,2)", 2),
        ("numeric(1000,38)", 38),
        ("decimal(76,76)", 76),
        ("decimal(10)", 0),
        ("decimal(5,5)", 5),
        ("integer", 0),
    ],
)
def test_a_scale_a_database_holds_reads_as_before(type_name, scale):
    assert runner.column_scales(_contract(type_name), "shop") == {"price": scale}


def test_a_refusal_never_prints_a_long_type_whole():
    with pytest.raises(runner.ProfileError) as info:
        runner.column_scales(_contract("decimal(10," + "9" * 5000 + ")"), "shop")
    assert len(str(info.value)) < 400


def test_fluid_profile_refuses_before_reading_a_record(tmp_path, monkeypatch, capsys):
    import yaml

    monkeypatch.chdir(tmp_path)
    document = {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "shop.orders",
        "name": "Orders",
        "exposes": [
            {
                "exposeId": "orders",
                "kind": "table",
                "binding": {"platform": "local", "format": "csv", "location": {"path": "o.csv"}},
                "contract": {"schema": [{"name": "a", "type": "decimal(10,999)"}]},
            }
        ],
    }
    (tmp_path / "contract.fluid.yaml").write_text(yaml.safe_dump(document), encoding="utf-8")
    (tmp_path / "o.ndjson").write_text(json.dumps({"a": 5}) + "\n", encoding="utf-8")
    monkeypatch.setattr(
        "fluid_build.profiler._stats.load_backend", lambda: FakeBackend(), raising=True
    )

    def forbidden(*args, **kwargs):
        raise AssertionError("a record was read")

    monkeypatch.setattr(sources, "_read_ndjson", forbidden)
    rc = main(["profile", "--allow-non-dp-release", "contract.fluid.yaml", "--source", "o.ndjson"])
    out = " ".join(capsys.readouterr().out.split())
    assert rc == 1
    assert "profile_column_scale_refused" in out and "'a'" in out
    assert sorted(p.name for p in tmp_path.iterdir()) == ["contract.fluid.yaml", "o.ndjson"]


def test_a_json_lines_value_at_the_largest_scale_stays_small(tmp_path):
    path = tmp_path / "a.ndjson"
    path.write_text("".join('{"a": 5}\n' for _ in range(20_000)), encoding="utf-8")
    tracemalloc.start()
    sources._read_ndjson(path, ["a"], {"a": 76})
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert peak < 6_000_000
