# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid profile`` checks the installed flux-stats against the floor before it reads a record."""

from __future__ import annotations

import importlib.metadata
import json

import pytest
from packaging.requirements import Requirement

from fluid_build.cli import main
from fluid_build.profiler import _stats, sources

pytestmark = pytest.mark.unit

CONTRACT = """\
fluidVersion: "0.7.6"
kind: DataProduct
id: shop.orders
name: Orders
exposes:
  - exposeId: orders
    kind: table
    binding: {platform: local, format: csv, location: {path: out/orders.csv}}
    contract:
      schema:
        - {name: amount, type: "decimal(10,2)"}
"""

_real_version = importlib.metadata.version


def _installed(monkeypatch, version):
    """Report *version* as the installed flux-stats; other distributions keep their own."""

    def fake(name):
        if name == "flux-stats":
            if version is None:
                raise importlib.metadata.PackageNotFoundError(name)
            return version
        return _real_version(name)

    monkeypatch.setattr(importlib.metadata, "version", fake)


def test_the_floor_is_read_from_the_requirement_constant():
    floor = _stats.flux_stats_floor()
    specifier = Requirement(_stats.FLUX_STATS_REQUIREMENT).specifier
    assert str(floor) == "0.16"
    assert specifier.contains("0.16.0") and not specifier.contains("0.15.9")


@pytest.mark.parametrize("version", ["0.15.0", "0.14.2", "0.13.0", "0.9.0"])
def test_an_older_flux_stats_is_refused_naming_both_versions_and_the_upgrade(monkeypatch, version):
    _installed(monkeypatch, version)
    with pytest.raises(_stats.StatisticsUnavailable) as info:
        _stats.load_backend()
    text = str(info.value)
    assert f"flux-stats {version} is installed" in text
    assert "needs >=0.16" in text
    assert _stats.FLUX_STATS_UPGRADE_COMMAND in text
    assert info.value.command == _stats.FLUX_STATS_UPGRADE_COMMAND
    assert _stats.FLUX_STATS_UPGRADE_COMMAND == "pip install -U 'data-product-forge[profile]'"


@pytest.mark.parametrize(
    "version", ["0.16.0", "0.16.3", "0.17.0", "0.99.0", "0.16.0.dev1", "0.16.0rc1"]
)
def test_a_release_at_or_above_the_floor_loads(monkeypatch, version):
    _installed(monkeypatch, version)
    assert _stats.load_backend() is not None


@pytest.mark.parametrize("version", [None, "not-a-version", "", "dev"])
def test_a_missing_or_unreadable_version_passes_through(monkeypatch, version):
    _installed(monkeypatch, version)
    assert _stats.load_backend() is not None


def test_an_older_flux_stats_stops_fluid_profile_before_any_read(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "contract.fluid.yaml").write_text(CONTRACT, encoding="utf-8")
    (tmp_path / "orders.ndjson").write_text(json.dumps({"amount": "1.00"}) + "\n", encoding="utf-8")
    _installed(monkeypatch, "0.15.0")

    def forbidden(*args, **kwargs):
        raise AssertionError("a record was read")

    monkeypatch.setattr(sources, "read_columns", forbidden)
    rc = main(
        [
            "profile",
            "--allow-non-dp-release",
            "contract.fluid.yaml",
            "--source",
            "orders.ndjson",
        ]
    )
    out = " ".join(capsys.readouterr().out.split())
    assert rc == 1
    assert "profile_statistics_unavailable" in out
    assert "flux-stats 0.15.0 is installed" in out
    assert "needs >=0.16" in out
    assert "next: pip install -U 'data-product-forge[profile]'" in out
    assert sorted(path.name for path in tmp_path.iterdir()) == [
        "contract.fluid.yaml",
        "orders.ndjson",
    ]
