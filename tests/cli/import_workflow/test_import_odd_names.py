# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A connector's name can be anything: ``fluid import`` writes a contract that is valid."""

from __future__ import annotations

import itertools
import json
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

from fluid_build.cli.import_workflow import get_importer
from fluid_build.cli.import_workflow._settings import as_id
from fluid_build.schema_manager import FluidSchemaManager

pytestmark = pytest.mark.unit

#: Names no schema knows: words, what an id does not take, and what is no text at all.
_TEXTS = ["zzz-unknown", "Garden Shop", "a/b", "büro", "shelf (old)", "tail.", "", "..", "x_"]
_NOT_TEXT: List[Any] = [None, 7, True, ["a"], {"a": 1}]


def _valid(contract: Dict[str, Any]) -> None:
    for version in ("0.7.6", "0.7.7"):
        result = FluidSchemaManager().validate_contract(
            {**contract, "fluidVersion": version}, version, offline_only=True
        )
        assert result.is_valid, result.errors


def _import(tool: str, source: str, **options: Any) -> Dict[str, Any]:
    contract, _report = get_importer(tool).import_to_contract(source, options=options)
    _valid(contract)
    return contract


@pytest.mark.parametrize("name", _TEXTS + _NOT_TEXT, ids=repr)
def test_meltano(name: Any, tmp_path: Path) -> None:
    project = {
        "default_environment": name,
        "plugins": {"extractors": [{"name": name, "select": [name]}]},
    }
    (tmp_path / "meltano.yml").write_text(yaml.safe_dump(project), encoding="utf-8")
    _import("meltano", str(tmp_path))


@pytest.mark.parametrize("name", [t for t in _TEXTS if "/" not in t], ids=repr)
def test_singer(name: str, tmp_path: Path) -> None:
    tap = tmp_path / f"tap-{name}.json"
    tap.write_text("{}", encoding="utf-8")
    _import("singer", str(tap))


@pytest.mark.parametrize("name", _TEXTS + _NOT_TEXT, ids=repr)
def test_dlt(name: Any, tmp_path: Path) -> None:
    pipeline = tmp_path / "Büro pipeline"
    pipeline.mkdir()
    for key in ("source_name", "schemas"):
        (pipeline / "state.json").write_text(json.dumps({key: name}), encoding="utf-8")
        _import("dlt", str(pipeline))


@pytest.mark.parametrize("name", _TEXTS + _NOT_TEXT, ids=repr)
def test_airbyte(name: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from fluid_build.build_runners.airbyte import runner

    class Client:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None: ...

        def list_sources(self, **_kwargs: Any) -> List[Dict[str, Any]]:
            return [{"sourceName": name}]

        def close(self) -> None: ...

    monkeypatch.setattr(runner, "AirbyteRestClient", Client)
    _import("airbyte", "Garden Shop", server_url="http://localhost:8000")


def test_an_id_the_schema_takes_stays_as_it_is() -> None:
    letters = "aZ9_.-"
    for length in (1, 2, 3, 4):
        for name in map("".join, itertools.product(letters, repeat=length)):
            written = f"bronze.singer_{name}"
            if written[-1] not in ".-":
                assert as_id(written) == written
    assert as_id("bronze.singer_Garden Shop") == "bronze.singer_Garden_Shop"
    assert as_id("bronze.dlt_büro") == "bronze.dlt_b_ro"
