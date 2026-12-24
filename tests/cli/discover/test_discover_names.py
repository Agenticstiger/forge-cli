# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A name that holds a placeholder is left out of the contracts, whatever source it is from."""

from __future__ import annotations

from pathlib import Path
from typing import List

import pytest
import yaml

from fluid_build.cli import main
from fluid_build.cli.discover import DISCOVERERS
from fluid_build.cli.discover.registry import DiscoveredColumn, DiscoveredStream

pytestmark = pytest.mark.unit

_ID = DiscoveredColumn("loan_id", "integer")
_STREAMS = [
    DiscoveredStream(
        "main.loans",
        [
            _ID,
            DiscoveredColumn("{{ shelf }}", "varchar"),
            DiscoveredColumn("book", 'struct("{{ shelf }}" varchar)'),
        ],
    ),
    DiscoveredStream("main.{{ shelf }}", [_ID]),
    DiscoveredStream("main.members", [DiscoveredColumn("{{shelf}}", "varchar")]),
]


@pytest.mark.parametrize(
    ("key", "uri"),
    [
        ("postgres", "postgresql://reader@db.library.example/loans"),
        ("mysql", "mysql://reader@db.library.example/loans"),
        ("sqlite", "sqlite:///library.db"),
        ("file", "file:///data/library"),
    ],
)
def test_it_is_left_out_and_named(
    key: str, uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd
) -> None:
    class Source:
        scheme = key

        def discover(self, uri: str) -> List[DiscoveredStream]:
            return list(_STREAMS)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COLUMNS", "1000")
    monkeypatch.setitem(DISCOVERERS, key, Source())

    assert main(["init", "--discover", uri, "--yes"]) == 0

    (written,) = tmp_path.glob("contract.*.fluid.yaml")
    text = written.read_text(encoding="utf-8")
    assert "{{" not in text
    (expose,) = yaml.safe_load(text)["exposes"]
    assert [column["name"] for column in expose["contract"]["schema"]] == ["loan_id"]
    said = capfd.readouterr().out
    assert "left out the table 'main.{{ shelf }}': its name, schema or database holds" in said
    assert "left out the column '{{ shelf }}' of 'main.loans': its name" in said
    assert "left out the column 'book' of 'main.loans': its type" in said
    assert "left out the table 'main.members'" in said
