# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The digest of a contract covers its text as written, wherever a contract digest is made.

A contract whose text is all in Unicode NFC keeps the digest it always had: the values below were
computed with 0.53.0.
"""

from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
from typing import Any, Dict
from unittest.mock import patch

import pytest
import yaml

from fluid_build.forge import federation
from fluid_build.forge.core.plan_digest import (
    CollidingKeysError,
    compute_contract_digest,
    compute_contract_file_digest,
    compute_plan_digest,
)

pytestmark = pytest.mark.unit

COMPOSED, DECOMPOSED = "caf\u00e9", "cafe\u0301"
#: Texts and what NFC writes for them: a letter and its mark, two marks in the other order, and a
#: character that NFC replaces.
FORMS = [
    (DECOMPOSED, COMPOSED),
    ("a\u0301\u0323", "\u1ea1\u0301"),
    ("\u212a", "K"),
]


def _contract(title: str = "Loans", **more: Any) -> Dict[str, Any]:
    body = {"id": "example.library_loans", "title": title, "exposes": [{"exposeId": "loans"}]}
    return {**body, **more}


def _as_written(contract: Dict[str, Any]) -> str:
    text = json.dumps(contract, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


@pytest.mark.parametrize(("written", "nfc"), FORMS, ids=["accent", "marks", "sign"])
def test_a_value_and_a_key_count_as_written(written: str, nfc: str) -> None:
    for one, other in (
        (_contract(written), _contract(nfc)),
        (_contract(labels={written: "x"}), _contract(labels={nfc: "x"})),
        (_contract(tags=[["a", written]]), _contract(tags=[["a", nfc]])),
    ):
        assert compute_contract_digest(one) != compute_contract_digest(other)
        assert compute_contract_digest(one) == _as_written(one)
        # A plan keeps the NFC form in planDigest and says the rest in textDigest.
        assert compute_plan_digest(one) == compute_plan_digest(other)


def test_the_digest_of_a_contract_in_nfc_is_the_one_it_was() -> None:
    numbers = {"limits": {1: 0.5, "flags": {True: [None, 1e-7, 10**20]}, "z": "\U0001f4da"}}
    for contract, digest in (
        (_contract(), "sha256:38f986ada41c938793accb3174f0e1fd6a662b6971692a17248b86df88c33832"),
        (
            _contract(COMPOSED),
            "sha256:6b868e6414ea8e44ce37a6d937c62f90a84ef1bc02cfe69d501c77039e9eb61b",
        ),
        (
            _contract(**numbers),
            "sha256:a242ede06f2227a06aa651245d68b33c48f7c471863c1d8cfce3ca4aa0e29fca",
        ),
    ):
        assert compute_contract_digest(contract) == digest


def test_two_keys_that_are_two_texts_are_two_keys() -> None:
    both = _contract(labels={COMPOSED: "x", DECOMPOSED: "y"})
    assert compute_contract_digest(both) == _as_written(both)
    swapped = _contract(labels={COMPOSED: "y", DECOMPOSED: "x"})
    assert compute_contract_digest(both) != compute_contract_digest(swapped)


@pytest.mark.parametrize("keys", [(1, "1"), (True, "True"), (None, "None")])
def test_two_keys_that_become_one_text_have_no_digest(keys: Any) -> None:
    contract = _contract(labels={key: str(n) for n, key in enumerate(keys)})
    with pytest.raises(CollidingKeysError, match="labels"):
        compute_contract_digest(contract)


# ── an upstream in another workspace ─────────────────────────────────────────


def _workspace(kind: str) -> federation.FederatedWorkspace:
    return federation.FederatedWorkspace(
        id="library", kind=kind, endpoint="https://library.example/registry"
    )


def _upstream(folder: Path, title: str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(_contract(title), allow_unicode=True), encoding="utf-8")
    return path


def test_the_command_prints_what_the_check_of_a_clone_computes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from fluid_build.cli import build_parser

    seen = {}
    for name, title in (("composed", COMPOSED), ("decomposed", DECOMPOSED)):
        path = _upstream(tmp_path / name, title)
        found = federation._ClonedContract(path, path.parent)
        with patch.object(federation, "_git_contract_file", return_value=found):
            live = federation._fetch_digest_via_git(
                _workspace("git_registry"), "example.library_loans", "1"
            )
        args = build_parser().parse_args(["contract", "digest", str(path)])
        assert args.func(args, logging.getLogger("test")) == 0
        assert capsys.readouterr().out.strip() == live == compute_contract_file_digest(path)
        seen[name] = live
    assert seen["composed"] != seen["decomposed"]


@pytest.mark.parametrize("kind", ["http_registry", "catalog"])
def test_an_upstream_that_serves_its_digest_is_compared_with_the_pin(
    tmp_path: Path, kind: str
) -> None:
    pinned = compute_contract_file_digest(_upstream(tmp_path / "pinned", COMPOSED))
    served = compute_contract_file_digest(_upstream(tmp_path / "served", DECOMPOSED))
    manifest = tmp_path / federation.FEDERATION_MANIFEST_FILENAME
    manifest.parent.mkdir(parents=True, exist_ok=True)
    endpoint = "https://library.example/registry"
    entry = {"id": "library", "kind": kind, "endpoint": endpoint}
    manifest.write_text(yaml.safe_dump({"workspaces": [entry]}), encoding="utf-8")
    consumes = {
        "productId": "example.library_loans",
        "exposeId": "loans",
        "upstreamWorkspace": "library",
        "upstreamDigest": pinned,
    }
    fetcher = {"http_registry": "_fetch_digest_via_http", "catalog": "_fetch_digest_via_catalog"}[
        kind
    ]
    for answer, kinds in ((served, ["drift"]), (pinned, [])):
        folder = tmp_path / ".fluid" / federation.FEDERATION_CACHE_DIRNAME
        for cached in folder.glob("*.json") if folder.is_dir() else ():
            cached.unlink()
        with patch.object(federation, fetcher, return_value=answer):
            found = federation.validate_federated_consumes(
                {"consumes": [consumes]}, workspace_root=tmp_path
            )
        assert [violation.kind for violation in found] == kinds


@pytest.mark.parametrize("older", [None, "composed-contract"])
def test_a_digest_an_older_version_cached_is_not_served(tmp_path: Path, older: Any) -> None:
    federation.store_cached_digest(tmp_path, "library", "loans", "1", "sha256:new")
    path = federation._cache_path(tmp_path, "library")
    cache = json.loads(path.read_text(encoding="utf-8"))
    cache["loans@1"] = "sha256:old"
    cache.pop(federation._CACHE_FORMAT_KEY)
    if older is not None:
        cache[federation._CACHE_FORMAT_KEY] = older
    path.write_text(json.dumps(cache), encoding="utf-8")

    assert federation.get_cached_digest(tmp_path, "library", "loans", "1") is None
    federation.store_cached_digest(tmp_path, "library", "loans", "2", "sha256:new")
    assert federation.get_cached_digest(tmp_path, "library", "loans", "1") is None
    assert federation.get_cached_digest(tmp_path, "library", "loans", "2") == "sha256:new"


# ── the labels made from it ──────────────────────────────────────────────────


def test_a_loaded_contract_and_the_labels_of_a_run_take_the_text_as_written() -> None:
    from fluid_build.api import load_contract_from_text
    from fluid_build.build_runners.spark import _desired
    from fluid_build.providers.local.iceberg_publish import run_identity

    digests = set()
    labels = set()
    for title in (COMPOSED, DECOMPOSED):
        text = yaml.safe_dump(_contract(title), allow_unicode=True)
        loaded = load_contract_from_text(text)
        assert loaded.contract["title"] == title
        assert loaded.digest == compute_contract_digest(loaded.contract)
        digests.add(loaded.digest)
        identity = run_identity(loaded.contract, {"id": "loans"}, with_run_id=False)
        assert loaded.digest in identity.values()
        assert _desired.run_stamps(loaded.contract)["contract_digest"] == loaded.digest
        labels.add(tuple(sorted(identity.items())))
    assert len(digests) == len(labels) == 2
