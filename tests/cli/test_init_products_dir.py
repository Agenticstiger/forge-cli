# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid init`` puts a new product in the workspace's ``products_dir``.

The AI path always did. The quickstart, blank, template and blueprint paths wrote
``./<name>`` in the current folder and ignored the setting. The folder a product goes in
is read from workspace text, so a value that leaves the workspace is held to the workspace
root, as the AI path already did.
"""

from __future__ import annotations

import argparse
import logging
import os
from pathlib import Path

import pytest

from fluid_build.cli._market_bundled_blueprints import list_bundled_blueprints
from fluid_build.cli.init import blank_mode, blueprint_mode, demo_mode, template_mode
from fluid_build.cli.workspace_config import product_parent_dir

LOG = logging.getLogger("test")


def _args(**overrides) -> argparse.Namespace:
    values: dict = {
        "name": "garden",
        "template": None,
        "blank": False,
        "quickstart": False,
        "blueprint": None,
        "yes": True,
        "provider": "local",
        "use_case": None,
        "no_run": True,
        "no_dag": True,
        "dry_run": False,
        "target_dir": None,
        "scan": False,
        "list_templates": False,
    }
    values.update(overrides)
    return argparse.Namespace(**values)


def _workspace(root: Path, products_dir: str | None) -> Path:
    """A workspace file. ``products_dir`` is written as the YAML text given, or left out."""
    root.mkdir(parents=True, exist_ok=True)
    body = "workspace:\n  name: library\n"
    if products_dir is not None:
        body += f"  products_dir: {products_dir}\n"
    (root / "fluid.workspace.yaml").write_text(body, encoding="utf-8")
    return root


@pytest.fixture(autouse=True)
def _own_working_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FLUID_RUN_ID", raising=False)


def _first_blueprint() -> str:
    return str(list_bundled_blueprints()[0]["id"])


MODES = {
    "blank": (blank_mode, {"blank": True}),
    "template": (template_mode, {"template": "hello-world"}),
    "blueprint": (blueprint_mode, {"blueprint": "__first__"}),
    "quickstart": (demo_mode, {"quickstart": True}),
}


def _run(mode: str) -> int:
    fn, extra = MODES[mode]
    extra = {k: (_first_blueprint() if v == "__first__" else v) for k, v in extra.items()}
    return fn(_args(**extra), LOG)


@pytest.mark.parametrize("mode", sorted(MODES))
def test_a_product_goes_in_the_workspace_products_dir(
    mode: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _workspace(tmp_path, "prods")
    assert _run(mode) == 0
    assert (tmp_path / "prods" / "garden").is_dir()
    assert not (tmp_path / "garden").exists()


@pytest.mark.parametrize("mode", sorted(MODES))
def test_the_default_still_writes_next_to_the_workspace_file(mode: str, tmp_path: Path) -> None:
    _workspace(tmp_path, None)
    assert _run(mode) == 0
    assert (tmp_path / "garden").is_dir()


def test_run_from_a_subfolder_the_product_still_goes_to_products_dir(tmp_path: Path) -> None:
    ws = _workspace(tmp_path / "ws", "prods")
    sub = ws / "notes"
    sub.mkdir()
    os.chdir(sub)
    assert blank_mode(_args(blank=True), LOG) == 0
    assert (ws / "prods" / "garden" / "contract.fluid.yaml").is_file()
    assert not (sub / "garden").exists()


def test_the_next_step_names_the_folder_the_product_is_in(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _workspace(tmp_path, "prods")
    assert blank_mode(_args(blank=True), LOG) == 0
    out = capsys.readouterr().out
    assert "prods/garden" in out


def test_a_non_empty_target_in_products_dir_is_refused(tmp_path: Path) -> None:
    _workspace(tmp_path, "prods")
    (tmp_path / "prods" / "garden").mkdir(parents=True)
    (tmp_path / "prods" / "garden" / "keep.txt").write_text("x", encoding="utf-8")
    assert blank_mode(_args(blank=True), LOG) != 0
    assert (tmp_path / "prods" / "garden" / "keep.txt").read_text(encoding="utf-8") == "x"


@pytest.mark.parametrize(
    "value",
    ["../outside", "/tmp/fluid-outside-products", "prods/../../outside"],
)
def test_a_products_dir_that_leaves_the_workspace_is_held_to_the_workspace(
    value: str, tmp_path: Path
) -> None:
    ws = _workspace(tmp_path / "ws", f'"{value}"')
    os.chdir(ws)
    assert blank_mode(_args(blank=True), LOG) == 0
    assert (ws / "garden" / "contract.fluid.yaml").is_file()
    assert not (tmp_path / "outside").exists()
    assert not Path("/tmp/fluid-outside-products").exists()


def test_a_products_dir_that_is_a_link_out_of_the_workspace_is_held_to_it(
    tmp_path: Path,
) -> None:
    ws = _workspace(tmp_path / "ws", "prods")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (ws / "prods").symlink_to(elsewhere, target_is_directory=True)
    os.chdir(ws)
    assert blank_mode(_args(blank=True), LOG) == 0
    assert (ws / "garden").is_dir()
    assert list(elsewhere.iterdir()) == []


def test_a_products_dir_with_a_null_byte_does_not_crash_the_resolver(tmp_path: Path) -> None:
    ws = _workspace(tmp_path / "ws", '"a\\0b"')
    assert product_parent_dir(ws) == ws


def test_no_workspace_means_the_current_folder(tmp_path: Path) -> None:
    assert product_parent_dir(tmp_path) == tmp_path


def test_a_products_dir_with_brackets_is_printed_as_text(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _workspace(tmp_path, '"[red]shelf"')
    assert blank_mode(_args(blank=True), LOG) == 0
    assert (tmp_path / "[red]shelf" / "garden" / "contract.fluid.yaml").is_file()
    assert "[red]shelf/garden" in capsys.readouterr().out


def test_with_no_setting_a_subfolder_still_gets_the_product_in_that_subfolder(
    tmp_path: Path,
) -> None:
    ws = _workspace(tmp_path / "ws", None)
    sub = ws / "notes"
    sub.mkdir()
    os.chdir(sub)
    assert blank_mode(_args(blank=True), LOG) == 0
    assert (sub / "garden" / "contract.fluid.yaml").is_file()
    assert not (ws / "garden").exists()


def test_fluid_demo_writes_one_folder_and_names_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from fluid_build.cli import demo

    _workspace(tmp_path, "prods")
    rc = demo.run(argparse.Namespace(name=None, dry_run=False, no_run=True), LOG)
    out = capsys.readouterr().out
    assert rc == 0
    assert (tmp_path / "prods" / demo.DEFAULT_NAME / "contract.fluid.yaml").is_file()
    assert not (tmp_path / demo.DEFAULT_NAME).exists()
    assert f"prods/{demo.DEFAULT_NAME}" in out


def test_the_success_message_names_the_whole_folder(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _workspace(tmp_path, "prods")
    assert demo_mode(_args(quickstart=True), LOG) == 0
    assert "cd prods/garden" in capsys.readouterr().out


def test_a_template_names_the_folder_it_made(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _workspace(tmp_path, "prods")
    assert template_mode(_args(template="hello-world"), LOG) == 0
    assert "prods/garden/" in capsys.readouterr().out


def test_a_template_will_not_write_through_a_link(tmp_path: Path) -> None:
    ws = _workspace(tmp_path / "ws", "prods")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (ws / "prods").mkdir()
    (ws / "prods" / "garden").symlink_to(elsewhere, target_is_directory=True)
    os.chdir(ws)
    assert template_mode(_args(template="hello-world"), LOG) == 1
    assert list(elsewhere.iterdir()) == []


def test_the_cd_hint_is_quoted_for_a_shell(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _workspace(tmp_path, '"my products"')
    assert blank_mode(_args(blank=True), LOG) == 0
    assert "cd 'my products/garden'" in capsys.readouterr().out


@pytest.mark.parametrize(
    "setting",
    ['"a_file"', '"x' + "y" * 300 + '"'],
    ids=["a file", "a name too long"],
)
def test_a_products_dir_that_cannot_hold_a_product_is_held_to_the_workspace(
    setting: str, tmp_path: Path
) -> None:
    ws = _workspace(tmp_path / "ws", setting)
    (ws / "a_file").write_text("not a folder", encoding="utf-8")
    os.chdir(ws)
    assert blank_mode(_args(blank=True), LOG) == 0
    assert (ws / "garden" / "contract.fluid.yaml").is_file()
    assert product_parent_dir(ws) == ws


def test_a_products_dir_that_is_a_link_loop_is_held_to_the_workspace(tmp_path: Path) -> None:
    ws = _workspace(tmp_path / "ws", "loop")
    (ws / "loop").symlink_to(ws / "loop")
    assert product_parent_dir(ws) == ws


@pytest.mark.parametrize("body", ["workspace: oops\n", "- one\n- two\n"])
def test_a_workspace_file_of_the_wrong_shape_is_held_to_the_workspace(
    body: str, tmp_path: Path
) -> None:
    (tmp_path / "fluid.workspace.yaml").write_text(body, encoding="utf-8")
    assert product_parent_dir(tmp_path) == tmp_path


def test_a_clamped_products_dir_is_said_out_loud(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    ws = _workspace(tmp_path / "ws", '"../outside"')
    with caplog.at_level(logging.WARNING, logger="fluid.cli.workspace_config"):
        assert product_parent_dir(ws) == ws
    assert "using the workspace root" in caplog.text
