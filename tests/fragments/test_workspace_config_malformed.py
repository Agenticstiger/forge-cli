# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A ``fluid.workspace.yaml`` that is not what it should be.

``load_workspace_config`` is what ``fluid validate`` with no argument reads to
find the products of a workspace. A malformed file is "no setting", never a
crash: a list for a root used to end the command with ``cli_unhandled_exception``
(``'list' object has no attribute 'get'``) while the explicit form of the same
directory validated.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest
import yaml

from fluid_build.cli.workspace_config import (
    WorkspaceDefaults,
    discover_workspace_products,
    load_workspace_config,
)

_ALIAS_BOMB = "a: &a [x, x, x, x, x, x, x, x, x]\n" + "".join(
    f"{chr(98 + i)}: &{chr(98 + i)} [{', '.join([f'*{chr(97 + i)}'] * 9)}]\n" for i in range(9)
)
_MALFORMED = {
    "list-root": "- not: a mapping\n",
    "scalar-root": "just some text\n",
    "invalid-yaml": "name: [unclosed\n",
    "alias-bomb": _ALIAS_BOMB + "name: bomb\n",
    "over-5-mib": "# " + "x" * (5 * 1024 * 1024 + 64) + "\nname: too-big\n",
}


def _workspace(root: Path, text: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "fluid.workspace.yaml").write_text(text, encoding="utf-8")
    return root


@pytest.mark.parametrize("kind", sorted(_MALFORMED))
def test_a_malformed_workspace_file_sets_nothing_and_is_not_a_crash(
    tmp_path: Path, kind: str
) -> None:
    root = _workspace(tmp_path, _MALFORMED[kind])
    started = time.monotonic()

    # Compared first: a failing assert would write the value out, and an expanded one has no end.
    sets_nothing = load_workspace_config(root) == WorkspaceDefaults()

    assert sets_nothing
    assert time.monotonic() - started < 30, "the malformed file held the command up"


def test_a_workspace_block_or_owner_that_is_not_a_mapping_is_ignored(tmp_path: Path) -> None:
    root = _workspace(tmp_path, "name: top\nworkspace: [one, two]\nowner: [a, b]\n")

    defaults = load_workspace_config(root)

    assert defaults.name == "top"  # the top-level keys are read, the list block is not
    assert defaults.owner_team == "" and defaults.owner_email == ""


@pytest.mark.parametrize(
    ("text", "team", "email"),
    [
        ("workspace: {name: n, owner: {team: t, email: t@example.com}}\n", "t", "t@example.com"),
        ("name: n\nowner: just-a-team\n", "just-a-team", ""),
        ("workspace: {name: n}\nowner: {team: outside}\n", "", ""),  # the block wins when set
    ],
    ids=["workspace-block", "owner-as-text", "block-wins"],
)
def test_a_well_formed_workspace_file_reads_as_it_did(
    tmp_path: Path, text: str, team: str, email: str
) -> None:
    defaults = load_workspace_config(_workspace(tmp_path, text))

    assert (defaults.name, defaults.owner_team, defaults.owner_email) == ("n", team, email)


@pytest.mark.parametrize("kind", ["list-root", "invalid-yaml", "alias-bomb"])
def test_validate_with_no_argument_still_validates_the_products_of_the_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture, kind: str
) -> None:
    from fluid_build.cli import main

    root = _workspace(tmp_path / "ws", _MALFORMED[kind])
    product = {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "ws.orders",
        "name": "Orders",
        "domain": "ops",
        "metadata": {"layer": "Silver", "owner": {"team": "t", "email": "t@example.com"}},
        "exposes": [
            {
                "exposeId": "out",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "csv",
                    "location": {"path": "o/out.csv"},
                },
                "contract": {"schema": [{"name": "id", "type": "integer"}]},
            }
        ],
    }
    path = root / "products" / "orders" / "contract.fluid.yaml"
    path.parent.mkdir(parents=True)
    path.write_text(yaml.safe_dump(product, sort_keys=False), encoding="utf-8")
    monkeypatch.chdir(root)

    rc = main(["validate", "--cache-dir", str(tmp_path / "cache")])

    seen = capsys.readouterr()
    assert rc == 0, seen.out + seen.err
    assert "cli_unhandled_exception" not in seen.out + seen.err
    assert "Validating 1 product" in seen.out and "valid (0.7.6)" in seen.out


@pytest.mark.parametrize("products_dir", ["[a, b]", "misspelt"])
def test_a_products_dir_that_is_no_folder_finds_no_product(
    tmp_path: Path, products_dir: str, caplog: pytest.LogCaptureFixture
) -> None:
    root = _workspace(tmp_path, f"name: library\nproducts_dir: {products_dir}\n")

    assert discover_workspace_products(root) == []

    assert "is no folder of the workspace" in caplog.text
