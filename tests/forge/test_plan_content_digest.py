# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``contentDigest``: what a plan holds, whichever folder it was made in.

``planDigest`` covers the absolute paths a plan records, so it differs between two checkouts of one
contract. ``contentDigest`` leaves those paths out, and nothing else.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Dict, List

import pytest

from fluid_build.forge.core.plan_digest import (
    CONTENT_DIGEST_FIELD,
    TEXT_DIGEST_FIELD,
    PlanBindingError,
    checked_plan_digest,
    compute_content_digest,
    compute_plan_digest,
    inject_digests,
    verify_plan_binding,
)


def _plan(folder: str = "/work/one", **metadata: Any) -> Dict[str, Any]:
    return {
        "generated_at": 1700000000,
        "contract": {"id": "library.loans", "source_path": "shelf/loans.csv"},
        "contract_metadata": {
            "id": "library.loans",
            "source_path": f"{folder}/contract.fluid.yaml",
            **metadata,
        },
        "actions": [{"step": 1, "params": {"table": "loans"}}],
    }


def _bound(plan: Dict[str, Any]) -> Dict[str, Any]:
    return json.loads(json.dumps(inject_digests(plan)))


def test_two_checkouts_have_one_content_digest() -> None:
    one = _bound(_plan("/work/one", source_contract="/work/one/c.yaml"))
    two = _bound(_plan("/srv/runner 7", source_contract="/srv/runner 7/c.yaml"))
    assert one["planDigest"] != two["planDigest"]
    assert one[CONTENT_DIGEST_FIELD] == two[CONTENT_DIGEST_FIELD]
    assert one[CONTENT_DIGEST_FIELD].startswith("sha256:")


def test_a_folder_with_an_accent_is_still_only_a_folder() -> None:
    """Text not in NFC adds ``textDigest``, which covers the paths, so it is left out too."""
    plain, accented = _bound(_plan("/work/cafe")), _bound(_plan("/work/cafe\u0301"))
    assert TEXT_DIGEST_FIELD in accented and TEXT_DIGEST_FIELD not in plain
    assert plain[CONTENT_DIGEST_FIELD] == accented[CONTENT_DIGEST_FIELD]
    assert checked_plan_digest(accented) == accented["planDigest"]


@pytest.mark.parametrize(
    "path, value",
    [
        (["contract", "id"], "library.members"),
        (["contract", "source_path"], "shelf/other.csv"),  # the contract's own key, not a place
        (["contract_metadata", "id"], "library.members"),
        (["contract_metadata", "env"], "prod"),
        (["actions", 0, "params", "table"], "members"),
        (["dbtProjects"], {"b": {"digest": "sha256:0"}}),
        (["source_path"], "/work/one"),
    ],
    ids=lambda value: ".".join(map(str, value)) if isinstance(value, list) else "",
)
def test_everything_else_is_content(path: List[Any], value: Any) -> None:
    plan = _plan()
    changed = copy.deepcopy(plan)
    at: Any = changed
    for step in path[:-1]:
        at = at[step]
    at[path[-1]] = value
    before = inject_digests(plan)[CONTENT_DIGEST_FIELD]
    after = inject_digests(changed)[CONTENT_DIGEST_FIELD]
    assert before != after


def test_two_file_names_that_only_look_the_same_are_two() -> None:
    """They are two files on Linux. ``textDigest`` tells them apart and is left out."""
    one, two = _plan(), _plan()
    one["contract"]["location"], two["contract"]["location"] = "caf\u00e9.csv", "cafe\u0301.csv"
    assert compute_plan_digest(one) == compute_plan_digest(two)
    assert compute_content_digest(one) != compute_content_digest(two)


def test_an_edit_of_the_spelling_alone_is_named_as_one() -> None:
    plan = _plan()
    plan["contract"]["location"] = "caf\u00e9.csv"
    plan = _bound(plan)
    plan["contract"]["location"] = "cafe\u0301.csv"
    with pytest.raises(PlanBindingError) as refused:
        checked_plan_digest(plan)
    assert refused.value.kind == "plan-text-unbound"


def test_the_time_of_the_plan_is_not_content() -> None:
    later = {**_plan(), "generated_at": 1800000000}
    assert compute_content_digest(_plan()) == compute_content_digest(later)


def test_binding_again_writes_it_anew() -> None:
    plan = inject_digests(_plan())
    plan["cost_estimate"] = {"monthly": 3}
    again = inject_digests(plan, force=True)
    assert again[CONTENT_DIGEST_FIELD] != plan[CONTENT_DIGEST_FIELD]
    assert again[CONTENT_DIGEST_FIELD] == compute_content_digest(again)
    assert checked_plan_digest(again) == again["planDigest"]


def test_it_is_under_the_plan_digest() -> None:
    """So a fluid that does not know the field refuses a plan where it was changed."""
    plan = _bound(_plan())
    plan[CONTENT_DIGEST_FIELD] = "sha256:" + "0" * 64
    assert compute_plan_digest(plan) != plan["planDigest"]


@pytest.mark.parametrize("value", ["sha256:" + "0" * 64, "", None])
def test_another_one_is_refused_even_with_a_new_plan_digest(value: Any) -> None:
    plan = _bound(_plan())
    plan[CONTENT_DIGEST_FIELD] = value
    plan["planDigest"] = compute_plan_digest(plan)
    for check in (checked_plan_digest, verify_plan_binding):
        with pytest.raises(PlanBindingError, match=CONTENT_DIGEST_FIELD) as refused:
            check(plan)
        assert refused.value.kind == "plan-tamper"


def test_a_plan_of_an_older_version_has_none_and_passes() -> None:
    plan = _bound(_plan())
    del plan[CONTENT_DIGEST_FIELD]
    plan["planDigest"] = compute_plan_digest(plan)
    assert checked_plan_digest(plan) == plan["planDigest"]


def test_what_it_covers_does_not_change() -> None:
    """Every version takes it again and refuses another value, so this one stays what it is."""
    plan = _bound(_plan(source_contract="/work/one/c.yaml"))
    recorded = "sha256:62e01a10296181f77134ebec53084cdc07a39ad53fe919d8fa97738f4fe6b6a3"  # pragma: allowlist secret
    assert plan[CONTENT_DIGEST_FIELD] == recorded


def test_a_plan_without_metadata_has_one() -> None:
    plan = _bound({"actions": []})
    assert plan[CONTENT_DIGEST_FIELD] == compute_content_digest(
        {"actions": [], "bindingMode": "raw"}
    )


# ── from the command ──────────────────────────────────────────────────────


_CONTRACT = """\
fluidVersion: 0.7.6
kind: DataProduct
id: library.loans
name: Loans
domain: library
metadata: {layer: Silver, owner: {team: library, email: library@library.example.org}}
exposes:
  - exposeId: loans
    kind: table
    version: 1.0.0
    binding: {platform: local, format: csv, location: {path: out/loans.csv}}
    contract: {schema: [{name: loan_id, type: integer}]}
"""


def _planned(folder: Path, monkeypatch: pytest.MonkeyPatch, title: str = "Loans") -> Dict[str, Any]:
    from fluid_build.cli import main

    folder.mkdir(parents=True)
    contract = folder / "contract.fluid.yaml"
    contract.write_text(_CONTRACT.replace("name: Loans", f"name: {title}"), encoding="utf-8")
    monkeypatch.chdir(folder)
    rc = main(["plan", contract.name, "--out", "plan.json"])
    assert rc == 0
    return json.loads((folder / "plan.json").read_text(encoding="utf-8"))


def test_fluid_plan_gives_two_checkouts_one_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    one = _planned(tmp_path / "one", monkeypatch)
    two = _planned(tmp_path / "two" / "deeper", monkeypatch)
    other = _planned(tmp_path / "three", monkeypatch, title="Members")
    assert one["planDigest"] != two["planDigest"]
    assert one[CONTENT_DIGEST_FIELD] == two[CONTENT_DIGEST_FIELD] != other[CONTENT_DIGEST_FIELD]
