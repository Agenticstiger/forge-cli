# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A plan's digest covers its text as written.

``planDigest`` is taken over canonical JSON, which brings text to Unicode NFC. A plan whose text is
not all in NFC therefore also records ``textDigest``, over the same JSON with its text as written,
and ``checked_plan_digest`` compares both. It is the one check every command makes; the places that
make it are in ``tests/cli/test_plan_text_digest_places.py``.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Callable, Dict, List

import pytest

from fluid_build.forge.core.plan_digest import (
    TEXT_DIGEST_FIELD,
    CollidingKeysError,
    PlanBindingError,
    checked_plan_digest,
    coerce_keys_to_str,
    compute_contract_digest,
    compute_plan_digest,
    inject_digests,
    verify_plan_binding,
)

COMPOSED, DECOMPOSED = "caf\u00e9", "cafe\u0301"
#: Text NFC writes in another way, with what it writes: a letter and its mark, and two marks in the
#: other order.
SPELLINGS = [(DECOMPOSED, COMPOSED), ("a\u0301\u0323", "\u1ea1\u0301")]


def _plan(title: Any = "Loans", **contract: Any) -> Dict[str, Any]:
    body = {"id": "example.library_loans", "title": title, "exposes": [{"exposeId": "loans"}]}
    return {
        "format_version": "0.7.5",
        "generated_at": 1700000000,
        "contract": {**body, **contract},
        "actions": [{"step": 1, "params": {"table": "loans"}}],
    }


def _bound(plan: Dict[str, Any]) -> Dict[str, Any]:
    """The plan as ``fluid plan`` writes it and a reader reads it back."""
    return json.loads(json.dumps(coerce_keys_to_str(inject_digests(plan)), sort_keys=True))


def _rehash(plan: Dict[str, Any]) -> Dict[str, Any]:
    return {**plan, "planDigest": compute_plan_digest(plan)}


def _refused(plan: Dict[str, Any]) -> PlanBindingError:
    for check in (checked_plan_digest, verify_plan_binding):
        with pytest.raises(PlanBindingError) as err:
            check(plan)
    return err.value


# ── a plan in NFC is as before ─────────────────────────────────────────────


def test_a_plan_in_nfc_gets_no_new_field_and_keeps_its_digest() -> None:
    plan = _bound(_plan(COMPOSED))
    assert TEXT_DIGEST_FIELD not in plan
    # Recorded with fluid 0.53.0: the digest of the same plan does not change.
    assert plan["planDigest"] == _RECORDED
    assert checked_plan_digest(plan) == _RECORDED


_RECORDED = "sha256:b8a6c4b2db892dd4d4e3bd226f10055fc1f98a1a8012d53463ae6514e6d72e0d"


def test_a_digest_bound_again_drops_a_text_digest_that_is_no_longer_needed() -> None:
    plan = inject_digests(_plan(DECOMPOSED))
    plan["contract"]["title"] = COMPOSED
    assert TEXT_DIGEST_FIELD not in inject_digests(plan, force=True)


# ── a plan whose text is not in NFC ────────────────────────────────────────


@pytest.mark.parametrize("written", [w for w, _ in SPELLINGS], ids=ascii)
@pytest.mark.parametrize("where", ["value", "key"])
def test_a_plan_not_in_nfc_records_the_digest_of_its_text_and_is_accepted(
    written: str, where: str
) -> None:
    plan = _bound(_plan(written) if where == "value" else _plan(labels={written: "x"}))
    assert plan[TEXT_DIGEST_FIELD].startswith("sha256:")
    assert checked_plan_digest(plan) == plan["planDigest"]
    verify_plan_binding(plan)


def test_the_text_of_a_tuple_and_of_a_key_that_is_no_text_is_read_as_json_writes_it() -> None:
    plan = _bound(_plan((DECOMPOSED, {False: "x"}), labels={True: "a", 1.5: DECOMPOSED}))
    assert checked_plan_digest(plan) == plan["planDigest"]


# ── text that changed after the plan was made ──────────────────────────────


def _value(contract: Dict[str, Any], written: str, normal: str) -> None:
    contract["title"] = written


def _renamed_key(contract: Dict[str, Any], written: str, normal: str) -> None:
    contract["labels"][written] = contract["labels"].pop(normal)


def _second_key(contract: Dict[str, Any], written: str, normal: str) -> None:
    contract["labels"] = {normal: "other", written: contract["labels"][normal]}


@pytest.mark.parametrize("edit", [_value, _renamed_key, _second_key])
@pytest.mark.parametrize(("written", "normal"), SPELLINGS, ids=ascii)
def test_text_that_changed_is_refused_where_the_plan_digest_alone_stays(
    written: str, normal: str, edit: Callable[..., None]
) -> None:
    plan = _bound(_plan(normal, labels={normal: "x"}))
    edit(plan["contract"], written, normal)
    err = _refused(plan)
    assert err.kind == "plan-text-unbound"
    assert "contract" in str(err) and "``fluid plan``" in str(err)
    assert written not in str(err) and ascii(written)[1:-1] not in str(err)


@pytest.mark.parametrize("edit", [_value, _renamed_key])
def test_text_that_changed_back_to_nfc_is_refused_with_its_text_digest_left_in(
    edit: Callable[..., None],
) -> None:
    plan = _bound(_plan(DECOMPOSED, labels={DECOMPOSED: "x"}))
    edit(plan["contract"], COMPOSED, DECOMPOSED)
    assert compute_plan_digest(plan) == plan["planDigest"]
    assert _refused(plan).kind == "plan-text-unbound"


def test_other_text_beside_text_that_is_not_in_nfc_is_covered_too() -> None:
    plan = _bound(_plan(DECOMPOSED, name=COMPOSED))
    plan["contract"]["name"] = DECOMPOSED
    assert _refused(plan).kind == "plan-text-unbound"


# ── the field itself ───────────────────────────────────────────────────────


@pytest.mark.parametrize("rehash", [False, True], ids=["as-is", "plan-digest-made-again"])
@pytest.mark.parametrize("value", ["removed", "", None, 7, "sha256:" + "0" * 64, "other-plan"])
def test_a_text_digest_that_was_changed_is_refused(value: Any, rehash: bool) -> None:
    plan = _bound(_plan(DECOMPOSED))
    if value == "removed":
        del plan[TEXT_DIGEST_FIELD]
    elif value == "other-plan":
        plan[TEXT_DIGEST_FIELD] = _bound(_plan(DECOMPOSED + "s"))[TEXT_DIGEST_FIELD]
    else:
        plan[TEXT_DIGEST_FIELD] = value
    err = _refused(_rehash(plan) if rehash else plan)
    assert err.kind == ("plan-text-unbound" if rehash else "plan-tamper")


def test_a_text_digest_added_to_a_plan_in_nfc_is_refused() -> None:
    plan = _bound(_plan("Loans"))
    plan["contract"]["title"] = DECOMPOSED
    plan[TEXT_DIGEST_FIELD] = _bound(_plan(DECOMPOSED))[TEXT_DIGEST_FIELD]
    assert _refused(plan).kind == "plan-tamper"


# ── the message ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("contract", "place"),
    [
        ({"title": DECOMPOSED}, "contract.title"),
        (
            {"exposes": [{"exposeId": "a"}, {"tags": ["x", DECOMPOSED]}]},
            "contract.exposes[1].tags[1]",
        ),
        ({"labels": {"team name": DECOMPOSED}}, 'contract.labels["team name"]'),
        ({"labels": {"a\nb": DECOMPOSED}}, 'contract.labels["a\\nb"]'),
        ({"labels": {DECOMPOSED: "x"}}, "a key of contract.labels"),
    ],
)
def test_the_refusal_names_the_first_place_and_not_the_text(
    contract: Dict[str, Any], place: str
) -> None:
    plan = _rehash({**_plan(**contract), "bindingMode": "raw", "bundleDigest": ""})
    text = str(_refused(plan))
    assert f"{place} " in text
    assert "cafe" not in text and "\u0301" not in text
    assert "Run ``fluid plan`` again" in text


# ── two keys that are one in canonical JSON ────────────────────────────────


@pytest.mark.parametrize(
    "keys",
    [[COMPOSED, DECOMPOSED], [1, "1"], [True, "True"], [None, "None"]],
    ids=["nfc", "number", "boolean", "null"],
)
def test_a_document_with_two_such_keys_has_no_digest(keys: List[Any]) -> None:
    labels = {key: str(n) for n, key in enumerate(keys)}
    for digest in (compute_plan_digest, compute_contract_digest, inject_digests):
        with pytest.raises(CollidingKeysError) as err:
            digest(_plan(labels=labels))
        assert "contract.labels" in str(err.value)
        assert "cafe" not in str(err.value)
    assert issubclass(CollidingKeysError, ValueError)


def test_the_digest_of_a_contract_reads_equivalent_text_as_one() -> None:
    """The form of a contract digest is shared with its peers and does not change here."""
    assert compute_contract_digest({"title": DECOMPOSED}) == compute_contract_digest(
        {"title": COMPOSED}
    )


def test_binding_and_checking_leave_the_plan_as_it_was() -> None:
    plan = _plan(DECOMPOSED)
    before = copy.deepcopy(plan)
    bound = inject_digests(plan)
    kept = copy.deepcopy(bound)
    checked_plan_digest(bound)
    assert plan == before and bound == kept


def test_the_json_fixtures_in_nfc_hash_as_plain_canonical_json() -> None:
    """The form of every digest is the one it was for a document that is in NFC."""
    import hashlib

    from fluid_build.forge.core.plan_digest import _first_place_not_in_nfc

    seen = 0
    for path in sorted(Path(__file__).parents[1].rglob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            continue
        if not isinstance(data, dict) or _first_place_not_in_nfc(data) is not None:
            continue
        plain = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        assert compute_contract_digest(data) == (
            "sha256:" + hashlib.sha256(plain.encode("utf-8")).hexdigest()
        ), path
        seen += 1
    assert seen > 20
