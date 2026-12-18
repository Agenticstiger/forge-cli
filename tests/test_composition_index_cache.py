# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The composition rule's workspace index, kept between calls.

``fluid validate`` checks one contract per call, and the composition rule reads every
``*.fluid.yaml`` under the workspace for its ``id`` and productType. A job that validated each of
N contracts parsed N files N times: 85 seconds a call at 2,000 contracts. A later scan now parses
only the files whose bytes changed since a scan kept them.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from pathlib import Path
from typing import List

import pytest
import yaml

from fluid_build import loader
from fluid_build.forge.product_types import (
    _build_product_type_index,
    validate_composition_for_contract,
)


def _write(path: Path, product_id: str, product_type: str = "SDP", **extra) -> Path:
    contract = {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": product_id,
        "name": product_id,
        "metadata": {"productType": product_type},
    }
    contract.update(extra)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    return path


def _library(root: Path, count: int) -> List[Path]:
    """``count`` source-aligned products, one folder each, as a repository of many keeps them."""
    return [_write(root / f"p{i}" / "contract.fluid.yaml", f"lib.p{i}") for i in range(count)]


@pytest.fixture
def parsed(monkeypatch) -> List[str]:
    """The folder of each contract the index parsed, in order."""
    seen: List[str] = []
    real = loader.load_contract_fields

    def counting(path, *fields):
        seen.append(Path(path).parent.name)
        return real(path, *fields)

    monkeypatch.setattr(loader, "load_contract_fields", counting)
    return seen


@pytest.fixture(autouse=True)
def _workspace(tmp_path) -> None:
    """Each test's folder is a workspace (a ``.git`` marker): only a workspace keeps a cache."""
    (tmp_path / ".git").mkdir()


def _cache_file(root: Path) -> Path:
    from fluid_build.forge import _composition_cache

    return _composition_cache.cache_file(root)


# ---------------------------------------------------------------------------
# What a later scan parses
# ---------------------------------------------------------------------------


def test_a_second_scan_parses_only_the_file_that_changed(tmp_path, parsed):
    _library(tmp_path, 20)
    first = _build_product_type_index([tmp_path], None)
    assert first == {f"lib.p{i}": "SDP" for i in range(20)}
    assert len(parsed) == 20

    parsed.clear()
    _write(tmp_path / "p3" / "contract.fluid.yaml", "lib.p3", "ADP")
    second = _build_product_type_index([tmp_path], None)
    assert second["lib.p3"] == "ADP"
    assert parsed == ["p3"]

    parsed.clear()
    assert _build_product_type_index([tmp_path], None) == second
    assert parsed == []


def test_a_rewrite_that_keeps_the_size_and_the_modification_time_is_parsed_again(tmp_path, parsed):
    """``cp -p``, ``rsync -t`` and ``tar`` restore a file's modification time, and ``SDP`` and
    ``ADP`` are the same size: only the bytes tell the two contracts apart."""
    contract = _library(tmp_path, 3)[1]
    before = contract.stat()
    _build_product_type_index([tmp_path], None)

    parsed.clear()
    contract.write_text(contract.read_text(encoding="utf-8").replace("SDP", "ADP"), "utf-8")
    os.utime(contract, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert contract.stat().st_size == before.st_size

    assert _build_product_type_index([tmp_path], None)["lib.p1"] == "ADP"
    assert parsed == ["p1"]


def test_two_contracts_of_one_workspace_share_what_the_scan_kept(tmp_path, parsed):
    """The reported shape: a product at the workspace root and one in a folder of its own, each
    consuming another. Their scans start in different folders and cover the same files."""
    _library(tmp_path, 10)
    gold = _write(
        tmp_path / "gold.fluid.yaml",
        "lib.gold",
        "CDP",
        consumes=[{"productId": "lib.p1", "exposeId": "p1"}],
    )
    silver = _write(
        tmp_path / "silver" / "contract.fluid.yaml",
        "lib.silver",
        "ADP",
        consumes=[{"productId": "lib.p2", "exposeId": "p2"}],
    )

    for path in (gold, silver):
        contract = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert validate_composition_for_contract(contract, contract_path=path) == []
    # The first call parsed the library and the silver product, the second only the gold one,
    # which the first call skipped as the contract it validated.
    assert sorted(parsed) == sorted([f"p{i}" for i in range(10)] + ["silver", tmp_path.name])

    parsed.clear()
    for path in (gold, silver):
        contract = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert validate_composition_for_contract(contract, contract_path=path) == []
    assert parsed == []


def test_a_contract_whose_values_come_from_a_fragment_is_parsed_on_every_scan(tmp_path, parsed):
    """Its own bytes do not settle its productType, so nothing of it is kept: a change to the
    fragment alone is seen."""
    _library(tmp_path, 2)
    split = tmp_path / "split" / "contract.fluid.yaml"
    split.parent.mkdir()
    split.write_text("id: lib.split\nmetadata: {$ref: ./meta.yaml}\n", encoding="utf-8")
    meta = split.parent / "meta.yaml"
    meta.write_text("productType: SDP\n", encoding="utf-8")
    assert _build_product_type_index([tmp_path], None)["lib.split"] == "SDP"

    parsed.clear()
    meta.write_text("productType: ADP\n", encoding="utf-8")
    assert _build_product_type_index([tmp_path], None)["lib.split"] == "ADP"
    assert parsed == ["split"]


def test_a_contract_that_names_no_id_is_kept_as_one(tmp_path, parsed):
    _library(tmp_path, 1)
    (tmp_path / "draft").mkdir()
    (tmp_path / "draft" / "contract.fluid.yaml").write_text("name: draft\n", encoding="utf-8")
    assert _build_product_type_index([tmp_path], None) == {"lib.p0": "SDP"}

    parsed.clear()
    assert _build_product_type_index([tmp_path], None) == {"lib.p0": "SDP"}
    assert parsed == []


def test_a_file_that_cannot_be_read_is_parsed_and_counted_on_every_scan(tmp_path, parsed):
    _library(tmp_path, 2)
    broken = tmp_path / "broken" / "contract.fluid.yaml"
    broken.parent.mkdir()
    broken.write_text("id: lib.broken\nid: lib.twice\n", encoding="utf-8")

    for _ in range(2):
        parsed.clear()
        index = _build_product_type_index([tmp_path], None)
        assert index == {"lib.p0": "SDP", "lib.p1": "SDP"}
        assert index.unreadable == 1
    assert parsed == ["broken"]


def test_a_removed_contract_leaves_the_index_and_the_cache(tmp_path):
    contracts = _library(tmp_path, 3)
    _build_product_type_index([tmp_path], None)
    kept = json.loads(_cache_file(tmp_path).read_text(encoding="utf-8"))["entries"]
    assert len(kept) == 3

    contracts[0].unlink()
    assert _build_product_type_index([tmp_path], None) == {"lib.p1": "SDP", "lib.p2": "SDP"}
    kept = json.loads(_cache_file(tmp_path).read_text(encoding="utf-8"))["entries"]
    assert sorted(entry[0] for entry in kept.values()) == ["lib.p1", "lib.p2"]


def test_the_first_file_found_still_wins_when_the_index_comes_from_the_cache(tmp_path, parsed):
    _write(tmp_path / "a" / "contract.fluid.yaml", "lib.same", "SDP")
    _write(tmp_path / "b" / "contract.fluid.yaml", "lib.same", "CDP")
    first = _build_product_type_index([tmp_path], None)

    parsed.clear()
    assert _build_product_type_index([tmp_path], None) == first
    assert parsed == []


def test_the_contract_being_validated_is_not_parsed_and_keeps_its_entry(tmp_path, parsed):
    contracts = _library(tmp_path, 3)
    me = contracts[0].resolve()
    _build_product_type_index([tmp_path], None)

    parsed.clear()
    assert "lib.p0" not in _build_product_type_index([tmp_path], me)
    assert parsed == []
    assert _build_product_type_index([tmp_path], None)["lib.p0"] == "SDP"
    assert parsed == []


def test_an_entry_is_kept_only_when_the_file_held_still_while_it_was_parsed(tmp_path, monkeypatch):
    """The file is rewritten after the scan took its digest and before the parse read it: the
    parse read the other version. Kept under the first digest, that productType would answer
    for the first bytes once they are back; nothing is kept, so they are parsed again."""
    contract = _library(tmp_path, 1)[0]
    first = contract.read_bytes()
    real = loader.load_contract_fields
    rewrites = {"left": 1}

    def rewritten_before_the_read(path, *fields):
        if rewrites["left"]:
            rewrites["left"] -= 1
            _write(contract, "lib.p0", "ADP")
        return real(path, *fields)

    monkeypatch.setattr(loader, "load_contract_fields", rewritten_before_the_read)
    assert _build_product_type_index([tmp_path], None) == {"lib.p0": "ADP"}
    contract.write_bytes(first)
    assert _build_product_type_index([tmp_path], None) == {"lib.p0": "SDP"}


# ---------------------------------------------------------------------------
# A cache that cannot help is no cache, never an error or a wrong answer
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "damage",
    [
        b"not json",
        b"\xff\xfe",
        b"[]",
        b'{"format": 99, "entries": {}}',
        b'{"format": 1, "forge": "0.0.0-another", "entries": {}}',
        b'{"format": 1, "forge": null, "entries": []}',
    ],
)
def test_a_damaged_cache_is_no_cache(tmp_path, parsed, damage):
    _library(tmp_path, 3)
    cache = _cache_file(tmp_path)
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_bytes(damage)

    assert _build_product_type_index([tmp_path], None) == {f"lib.p{i}": "SDP" for i in range(3)}
    assert len(parsed) == 3
    parsed.clear()
    _build_product_type_index([tmp_path], None)
    assert parsed == []


def test_an_entry_of_the_wrong_shape_is_no_entry(tmp_path, parsed):
    _library(tmp_path, 2)
    _build_product_type_index([tmp_path], None)
    cache = _cache_file(tmp_path)
    document = json.loads(cache.read_text(encoding="utf-8"))
    for digest in document["entries"]:
        document["entries"][digest] = ["lib.p0", "SDP", "extra"]
    cache.write_text(json.dumps(document), encoding="utf-8")

    parsed.clear()
    assert _build_product_type_index([tmp_path], None) == {"lib.p0": "SDP", "lib.p1": "SDP"}
    assert sorted(parsed) == ["p0", "p1"]


def test_a_cache_over_its_size_cap_is_not_read(tmp_path, parsed, monkeypatch):
    from fluid_build.forge import _composition_cache

    _library(tmp_path, 2)
    _build_product_type_index([tmp_path], None)
    monkeypatch.setattr(_composition_cache, "MAX_CACHE_BYTES", 16)

    parsed.clear()
    _build_product_type_index([tmp_path], None)
    assert sorted(parsed) == ["p0", "p1"]


def test_a_cache_folder_that_cannot_be_made_costs_the_cache_only(tmp_path, parsed, monkeypatch):
    from fluid_build.forge import _composition_cache

    blocker = tmp_path / "blocker"
    blocker.write_text("a file where the cache folder would be\n", encoding="utf-8")
    monkeypatch.setattr(_composition_cache, "default_cache_dir", lambda: blocker / "cache")
    workspace = tmp_path / "ws"
    (workspace / ".git").mkdir(parents=True)
    _library(workspace, 2)

    for _ in range(2):
        parsed.clear()
        assert _build_product_type_index([workspace], None) == {
            "lib.p0": "SDP",
            "lib.p1": "SDP",
        }
        assert sorted(parsed) == ["p0", "p1"]


def test_roots_that_do_not_nest_keep_no_cache(tmp_path, parsed):
    _library(tmp_path / "left", 1)
    _write(tmp_path / "right" / "q" / "contract.fluid.yaml", "lib.q")

    for _ in range(2):
        parsed.clear()
        index = _build_product_type_index([tmp_path / "left", tmp_path / "right"], None)
        assert index == {"lib.p0": "SDP", "lib.q": "SDP"}
        assert sorted(parsed) == ["p0", "q"]
    assert not _cache_file(tmp_path / "left").exists()
    assert not _cache_file(tmp_path / "right").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
def test_the_cache_is_readable_by_its_owner_only(tmp_path):
    _library(tmp_path, 1)
    _build_product_type_index([tmp_path], None)
    cache = _cache_file(tmp_path)
    assert cache.stat().st_mode & 0o077 == 0
    assert cache.parent.stat().st_mode & 0o077 == 0


def test_the_cache_names_no_file_and_keeps_only_ids_and_types(tmp_path):
    """The cache holds what the index holds, keyed by each file's digest: no path, so a moved or
    copied workspace finds its entries, and the file says nothing of where contracts live."""
    _library(tmp_path, 2)
    _build_product_type_index([tmp_path], None)
    text = _cache_file(tmp_path).read_text(encoding="utf-8")
    assert str(tmp_path) not in text
    assert sorted(json.loads(text)["entries"].values()) == [["lib.p0", "SDP"], ["lib.p1", "SDP"]]


def test_the_scan_reports_what_it_reused_and_parsed_at_debug_naming_no_file(tmp_path, caplog):
    _library(tmp_path, 4)
    _build_product_type_index([tmp_path], None)
    _write(tmp_path / "p0" / "contract.fluid.yaml", "lib.p0", "ADP")

    with caplog.at_level(logging.DEBUG, logger="fluid.forge.product_types"):
        _build_product_type_index([tmp_path], None)
    records = [r for r in caplog.records if getattr(r, "event", None) == "composition_index_cache"]
    assert len(records) == 1
    assert (records[0].reused, records[0].parsed) == (3, 1)
    assert str(tmp_path) not in records[0].getMessage()


def test_a_root_that_holds_no_workspace_marker_keeps_no_cache(tmp_path, parsed):
    """A scan the depth cap stopped, in a folder no marker names, has no workspace to keep a
    cache for: a test's temporary folder must not leave one per run in the home."""
    plain = tmp_path / "plain"
    _library(plain, 2)

    for _ in range(2):
        parsed.clear()
        assert _build_product_type_index([plain], None) == {"lib.p0": "SDP", "lib.p1": "SDP"}
        assert sorted(parsed) == ["p0", "p1"]
    assert not _cache_file(plain).exists()


def test_the_folder_keeps_the_most_recently_written_cache_files_and_nothing_else(
    tmp_path, monkeypatch
):
    from fluid_build.forge import _composition_cache

    monkeypatch.setattr(_composition_cache, "MAX_CACHE_FILES", 2)
    folder = _composition_cache.default_cache_dir()
    folder.mkdir(parents=True)
    foreign = [folder / "notes.txt", folder / "abc.json", folder / ("0" * 64 + ".json")]
    for path in foreign:
        path.write_text("not the cache's\n", encoding="utf-8")

    written = []
    for name in ("a", "b", "c"):
        workspace = tmp_path / name
        (workspace / ".git").mkdir(parents=True)
        _library(workspace, 1)
        _build_product_type_index([workspace], None)
        cache = _cache_file(workspace)
        os.utime(cache, ns=(len(written) * 10**9, len(written) * 10**9))
        written.append(cache)

    assert [path.exists() for path in written] == [False, True, True]
    assert all(path.exists() for path in foreign)


def test_a_home_that_cannot_be_found_costs_the_cache_never_the_rule(tmp_path, monkeypatch, parsed):
    """In a container whose user has no home, finding the cache folder raises. The composition
    rule must still run: ``fluid validate`` skips the rule when the scan raises."""
    from fluid_build.forge import _composition_cache

    def no_home():
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr(_composition_cache, "default_cache_dir", no_home)
    _library(tmp_path, 2)
    for _ in range(2):
        parsed.clear()
        assert _build_product_type_index([tmp_path], None) == {"lib.p0": "SDP", "lib.p1": "SDP"}
        assert sorted(parsed) == ["p0", "p1"]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX owner and mode bits")
def test_a_cache_folder_another_account_can_write_is_no_cache(tmp_path, parsed):
    from fluid_build.forge import _composition_cache

    folder = _composition_cache.default_cache_dir()
    folder.mkdir(parents=True)
    folder.chmod(0o777)
    _library(tmp_path, 2)
    for _ in range(2):
        parsed.clear()
        _build_product_type_index([tmp_path], None)
        assert sorted(parsed) == ["p0", "p1"]
    assert list(folder.iterdir()) == []


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX owner and mode bits")
@pytest.mark.parametrize("plant", ["group-writable", "symlink"])
def test_a_cache_file_another_account_could_have_written_is_not_read(tmp_path, plant):
    """A planted entry that calls a CDP upstream an SDP would hide a composition violation."""
    import hashlib

    up = _write(tmp_path / "up" / "contract.fluid.yaml", "lib.up", "CDP")
    poison = {
        "format": 1,
        "forge": __import__("fluid_build").__version__,
        "entries": {hashlib.sha256(up.read_bytes()).hexdigest(): ["lib.up", "SDP"]},
    }
    cache = _cache_file(tmp_path)
    cache.parent.mkdir(parents=True)
    cache.parent.chmod(0o700)  # the folder is this account's alone, whatever the umask
    if plant == "symlink":
        elsewhere = tmp_path / "elsewhere.json"
        elsewhere.write_text(json.dumps(poison), encoding="utf-8")
        cache.symlink_to(elsewhere)
    else:
        cache.write_text(json.dumps(poison), encoding="utf-8")
        cache.chmod(0o666)

    assert _build_product_type_index([tmp_path], None) == {"lib.up": "CDP"}


def test_the_cache_keeps_the_type_as_written_and_maps_it_on_each_scan(tmp_path, monkeypatch):
    """A layer is kept as written, so a change to how layers map takes effect at once."""
    from fluid_build.forge import product_types

    contract = tmp_path / "silver" / "contract.fluid.yaml"
    contract.parent.mkdir()
    contract.write_text("id: lib.silver\nmetadata: {layer: Silver}\n", encoding="utf-8")
    assert _build_product_type_index([tmp_path], None) == {"lib.silver": "ADP"}
    kept = json.loads(_cache_file(tmp_path).read_text(encoding="utf-8"))["entries"]
    assert list(kept.values()) == [["lib.silver", "Silver"]]

    real = product_types.get_product_type
    monkeypatch.setattr(
        product_types,
        "get_product_type",
        lambda name: real("CDP") if name == "Silver" else real(name),
    )
    assert _build_product_type_index([tmp_path], None) == {"lib.silver": "CDP"}


def test_without_a_cache_each_file_is_read_once(tmp_path, monkeypatch):
    """No digest is taken where no cache applies: the parse is the only read."""
    from fluid_build.util import safe_yaml

    plain = tmp_path / "plain"
    _library(plain, 3)
    reads = []
    real = safe_yaml.read_bounded_file

    def counting(path, *args, **kwargs):
        reads.append(Path(path).parent.name)
        return real(path, *args, **kwargs)

    monkeypatch.setattr(safe_yaml, "read_bounded_file", counting)
    _build_product_type_index([plain], None)
    assert sorted(reads) == ["p0", "p1", "p2"]


def test_a_scan_that_reuses_the_cache_marks_it_used(tmp_path):
    """The least recently used cache goes first, so a busy workspace keeps its cache."""
    _library(tmp_path, 1)
    _build_product_type_index([tmp_path], None)
    cache = _cache_file(tmp_path)
    os.utime(cache, ns=(10**9, 10**9))
    _build_product_type_index([tmp_path], None)
    assert cache.stat().st_mtime_ns > 10**9


def test_a_cache_over_its_size_cap_is_not_written(tmp_path, monkeypatch):
    """One this module would refuse to read is not written on every call."""
    from fluid_build.forge import _composition_cache

    monkeypatch.setattr(_composition_cache, "MAX_CACHE_BYTES", 16)
    _library(tmp_path, 2)
    _build_product_type_index([tmp_path], None)
    assert not _cache_file(tmp_path).exists()
