# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The extensions of privacy, placeholders, data profiles and outside producers: their schemas,
the entry in ``requiredExtensions``, and what is refused at a wrong place or under a wrong name."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

from fluid_build import _forge_extensions as ext
from fluid_build._tool_parts import message, tool_parts
from fluid_build.schema_manager import FluidSchemaManager, schema_validator

pytestmark = pytest.mark.unit

ROOT = Path(ext.__file__).parent
FIXTURES = Path(__file__).parent / "fixtures" / "extensions"
TOPICS = {
    "privacy": ext.PRIVACY,
    "placeholders": ext.PLACEHOLDERS,
    "profiles": ext.PROFILES,
    "producers": ext.PRODUCERS,
}
PREVIEW = "0.8.0-preview.1"
CASES: List[Tuple[str, Dict[str, Any]]] = [
    (topic, case)
    for topic in TOPICS
    for case in json.loads((FIXTURES / f"{topic}-cases.json").read_text(encoding="utf-8"))["cases"]
]
IDS = [f"{topic}: {case['description']}" for topic, case in CASES]


def schema_of(name: str) -> Dict[str, Any]:
    path = ROOT / "schemas" / f"fluid-extension-{name}.json"
    return json.loads(path.read_text(encoding="utf-8"))


def errors_of(contract: Dict[str, Any]) -> List[Any]:
    """What the schemas of the extensions say about ``contract``, each of one that it uses."""
    found: List[Any] = []
    for name in sorted(ext.used(contract) & set(TOPICS.values())):
        found.extend(schema_validator(schema_of(name)).iter_errors(contract))
    return found


def pointer(error: Any) -> str:
    return "".join(f"/{step}" for step in error.absolute_path)


@pytest.mark.parametrize("name", TOPICS.values(), ids=list(TOPICS))
def test_a_schema_says_nothing_of_a_prototype(name: str) -> None:
    schema = schema_of(name)
    text = json.dumps(schema)

    assert "prototype" not in text and "NEW in" not in text
    assert schema["title"] == f"{name}, edition 1"
    assert schema["$schema"].endswith("2020-12/schema")
    schema_validator(schema).check_schema(schema)


@pytest.mark.parametrize("topic, case", CASES, ids=IDS)
def test_each_case_comes_out_as_its_schema_says(topic: str, case: Dict[str, Any]) -> None:
    errors = errors_of(case["contract"])

    assert (errors == []) is case["valid"], [(pointer(e), e.message) for e in errors]
    for wanted in case.get("errors", []):
        found = [
            e
            for e in errors
            if pointer(e) == wanted["pointer"] and e.validator == wanted["keyword"]
        ]
        assert found, [(pointer(e), e.validator, e.message) for e in errors]
        if "detail" in wanted:
            assert any(wanted["detail"] in e.message for e in found)


@pytest.mark.parametrize("topic, case", CASES, ids=IDS)
def test_validate_contract_says_the_same(topic: str, case: Dict[str, Any]) -> None:
    result = FluidSchemaManager().validate_contract(
        copy.deepcopy(case["contract"]), offline_only=True
    )

    assert result.is_valid is case["valid"], result.errors
    said = "\n".join(result.errors)
    assert "'requiredExtensions' is a required property" not in said
    for wanted in case.get("errors", []):
        if wanted.get("detail") == "requiredExtensions":
            assert f"add {TOPICS[topic]} to requiredExtensions" in said
        else:
            assert wanted["pointer"] in said, result.errors


@pytest.mark.parametrize("topic, case", CASES, ids=IDS)
def test_the_engines_get_no_contract_that_the_schema_refuses_for_its_places(
    topic: str, case: Dict[str, Any]
) -> None:
    """A library reads no schema: what could be passed over is refused without one too."""
    passed_over = {"requiredExtensions", "dependentRequired", "const", "not", "minProperties"}
    wrong = [e for e in case.get("errors", []) if {e["keyword"], e.get("detail")} & passed_over]
    inside = any(e["pointer"].endswith("/params") for e in wrong)
    elsewhere = any(e["pointer"].startswith("/environments") for e in wrong)
    if not wrong or inside or elsewhere:
        if case["valid"]:
            read = ext.for_engines(case["contract"])
            assert ext.as_written(read) == case["contract"]
        return

    if topic in ("placeholders", "producers") and "minProperties" in {e["keyword"] for e in wrong}:
        return  # an empty one takes nothing away from a check

    with pytest.raises(ext.ExtensionNotRead):
        ext.for_engines(case["contract"])


@pytest.mark.parametrize("name", TOPICS.values(), ids=list(TOPICS))
def test_the_schema_and_the_table_have_the_same_members(name: str) -> None:
    defs = schema_of(name)["$defs"]
    levels = {
        "contract": "ofContract",
        "consumers/*": "ofConsumer",
        "exposes/*": "ofOutput",
        "column": "ofColumn",
    }
    found: Dict[str, set] = {}
    for row in ext._entries()[name]["moves"]:
        members = {row["new"], row["positions"]} if "positions" in row else {row["new"]}
        found.setdefault(levels[row["at"]], set()).update(members)
    assert found == {
        level: set(held["properties"]) for level, held in defs.items() if level in levels.values()
    }


def test_the_masks_of_the_extension_are_those_that_distort() -> None:
    from fluid_build.build_runners._masking import (
        _ALLOWED_PARAMS,
        DISTORTION_STRATEGIES,
        SCHEMA_STRATEGIES,
    )

    (row,) = (r for r in ext._entries()[ext.PRIVACY]["moves"] if "where" in r)
    mask = schema_of(ext.PRIVACY)["$defs"]["ofOutput"]["properties"]["masking"]["items"]
    core = json.loads((ROOT / "schemas" / f"fluid-schema-{PREVIEW}.json").read_text("utf-8"))
    kept = core["$defs"]["exposePolicy"]["properties"]["privacy"]["properties"]["masking"]

    distorting = set(DISTORTION_STRATEGIES)
    assert set(row["where"]["strategy"]) == distorting
    assert set(mask["properties"]["strategy"]["enum"]) == distorting
    left = set(kept["items"]["properties"]["strategy"]["enum"])
    assert left | distorting == set(SCHEMA_STRATEGIES) and not left & distorting
    settings = {param for each in distorting for param in _ALLOWED_PARAMS[each]}
    assert set(mask["properties"]["params"]["properties"]) == settings


def test_only_what_hides_or_limits_protects() -> None:
    assert ext.protecting() == {ext.PRIVACY, ext.PROFILES}
    assert {e.name for e in ext.forge_extensions() if e.required == "always"} == set(
        TOPICS.values()
    )


def _with_params(**params: str) -> Dict[str, Any]:
    case = next(c for t, c in CASES if t == "privacy" and c["description"] == "a distorting mask")
    contract = copy.deepcopy(case["contract"])
    held = contract["exposes"][0]["extensions"][ext.PRIVACY]
    held["masking"] = [{"column": "started_at", "strategy": "shift", "params": params}]
    return contract


def test_a_mask_names_one_place_of_its_secret_and_no_other_variable() -> None:
    env, ring = "FLUID_DISTORTION_BIKES", "distortion.bikes"
    at = f"/exposes/0/extensions/{ext.PRIVACY}/masking/0/params"

    assert errors_of(_with_params(secretEnv=env)) == []
    assert errors_of(_with_params(secretKeyring=ring)) == []
    (both,) = errors_of(_with_params(secretEnv=env, secretKeyring=ring))
    assert (pointer(both), both.validator) == (at, "not")
    (other,) = errors_of(_with_params(secretEnv="EXAMPLE_VARIABLE"))
    assert (pointer(other), other.validator) == (f"{at}/secretEnv", "pattern")


# ── a part at its old place ───────────────────────────────────────────────────

MASK = {"column": "a", "strategy": "shift"}
OLD_PLACES = [
    (("privacy",), {}, ext.PRIVACY, (), "privacy"),
    (("consumers", 0, "audience"), "external", ext.PRIVACY, ("consumers", 0), "audience"),
    (("consumers", 0, "clearance"), "public", ext.PRIVACY, ("consumers", 0), "clearance"),
    (
        ("exposes", 0, "policy", "privacy", "contributorKey"),
        ["a"],
        ext.PRIVACY,
        ("exposes", 0),
        "contributorKey",
    ),
    (
        ("exposes", 0, "policy", "privacy", "sensitiveSums"),
        "perturb",
        ext.PRIVACY,
        ("exposes", 0),
        "sensitiveSums",
    ),
    (
        ("exposes", 0, "policy", "privacy", "perturbation"),
        {},
        ext.PRIVACY,
        ("exposes", 0),
        "perturbation",
    ),
    (
        ("exposes", 0, "contract", "schema", 0, "placeholders"),
        {},
        ext.PLACEHOLDERS,
        ("exposes", 0, "contract", "schema", 0),
        "placeholders",
    ),
    (("exposes", 0, "profile"), {}, ext.PROFILES, ("exposes", 0), "profile"),
    (("exposes", 0, "producer"), {}, ext.PRODUCERS, ("exposes", 0), "producer"),
]


def _plain() -> Dict[str, Any]:
    return {
        "fluidVersion": PREVIEW,
        "consumers": [{"name": "r"}],
        "exposes": [
            {
                "kind": "table",
                "policy": {"privacy": {"masking": [{"column": "b", "strategy": "hash"}]}},
                "contract": {"schema": [{"name": "a"}]},
            }
        ],
    }


@pytest.mark.parametrize(
    "path, value, name, owner, member", OLD_PLACES, ids=[each[-1] for each in OLD_PLACES]
)
def test_a_part_at_its_old_place_is_told_its_new_one(
    path: Any, value: Any, name: str, owner: Any, member: str
) -> None:
    contract = _plain()
    node: Any = contract
    for step in path[:-1]:
        node = node[step]
    node[path[-1]] = value

    ((found, what),) = tool_parts(contract)

    assert found == path
    said = message(contract, found, what)
    new = ext.pointer((*owner, "extensions", name, member))
    assert said.startswith(f"{ext.pointer(path)}: ")
    assert said.endswith(f"stands in the extension {name}, at {new}.")


def test_a_distorting_mask_at_its_old_place_is_told_its_new_one() -> None:
    contract = _plain()
    contract["exposes"][0]["policy"]["privacy"]["masking"].append(dict(MASK))

    ((path, what),) = tool_parts(contract)

    assert path == ("exposes", 0, "policy", "privacy", "masking", 1, "strategy")
    new = f"/exposes/0/extensions/{ext.PRIVACY}/masking/0/strategy"
    assert f"stands in the extension {ext.PRIVACY}, at {new}." in message(contract, path, what)


def test_a_data_profile_at_its_old_place_is_told_what_the_core_says() -> None:
    contract = _plain()
    contract["exposes"][0]["kind"] = "data_profile"

    ((path, what),) = tool_parts(contract)

    said = message(contract, path, what)
    assert f"at /exposes/0/extensions/{ext.PROFILES}/kind, and the contract says 'other' here." in (
        said
    )


# ── a part in both places, and one that says nothing alone ─────────────────────


def _refused(contract: Dict[str, Any]) -> str:
    with pytest.raises(ext.ExtensionNotRead) as caught:
        ext.for_engines(contract)
    return str(caught.value)


def _with_extension(name: str, held: Dict[str, Any], **expose: Any) -> Dict[str, Any]:
    output = {"exposeId": "a", "kind": "table", "extensions": {name: held}, **expose}
    return {"fluidVersion": PREVIEW, "requiredExtensions": [name], "exposes": [output]}


@pytest.mark.parametrize("kind", ["table", "data_profile", None])
def test_an_output_with_a_profile_says_other(kind: Any) -> None:
    held = {"kind": "data_profile", "profile": {"source": "b"}}

    said = _refused(_with_extension(ext.PROFILES, held, kind=kind))

    assert "beside this extension the contract says kind: other" in said


@pytest.mark.parametrize("member", ["kind", "profile"])
def test_half_a_profile_is_refused(member: str) -> None:
    held = {"kind": "data_profile", "profile": {"source": "b"}}
    del held[member]

    assert f"{member} has to stand beside it" in _refused(
        _with_extension(ext.PROFILES, held, kind="other")
    )


@pytest.mark.parametrize("name", [ext.PRIVACY, ext.PROFILES])
def test_an_empty_extension_that_protects_is_refused(name: str) -> None:
    said = _refused(_with_extension(name, {}, kind="other"))

    assert "this extension is empty, so it protects nothing" in said


def test_a_distorting_mask_in_both_places_is_refused() -> None:
    policy = {"privacy": {"masking": [dict(MASK)]}}

    said = _refused(_with_extension(ext.PRIVACY, {"masking": [dict(MASK)]}, policy=policy))

    assert "the contract has one at the old place too, policy.privacy.masking" in said


def test_the_order_of_the_masks_is_the_one_that_was_written() -> None:
    core = [{"column": "a", "strategy": "hash"}, {"column": "b", "strategy": "mask"}]
    ours = [{"column": "c", "strategy": "shift"}, {"column": "d", "strategy": "scale"}]
    policy = {"privacy": {"masking": core}}
    for positions, order in ((None, "abcd"), ([0, 2], "cadb"), ([3, 1], "adbc")):
        held: Dict[str, Any] = {"masking": ours}
        if positions is not None:
            held["maskingPositions"] = positions
        contract = _with_extension(ext.PRIVACY, held, policy=policy)

        read = ext.for_engines(contract)

        masks = read["exposes"][0]["policy"]["privacy"]["masking"]
        assert "".join(mask["column"] for mask in masks) == order
        assert ext.as_written(read) == contract


@pytest.mark.parametrize("positions", [[0], [0, 0], [0, 9], [True, 1], ["0", 1], None])
def test_positions_that_do_not_fit_are_refused(positions: Any) -> None:
    held = {"masking": [dict(MASK), {**MASK, "column": "b"}], "maskingPositions": positions}

    assert "/maskingPositions" in _refused(_with_extension(ext.PRIVACY, held))


# ── a name that is nearly right, and an extension that nobody read ─────────────


def test_validate_reports_a_name_that_is_nearly_one_that_protects() -> None:
    case = next(c for t, c in CASES if t == "privacy" and c["valid"])
    contract = copy.deepcopy(case["contract"])
    del contract["requiredExtensions"]
    wrong = "io.github.agenticstiger.forge.privcy"
    (owner,) = (o for o in contract["exposes"] if "extensions" in o)
    owner["extensions"][wrong] = owner["extensions"].pop(ext.PRIVACY)

    result = FluidSchemaManager().validate_contract(contract, offline_only=True)

    assert not result.is_valid
    (said,) = [e for e in result.errors if wrong in e]
    assert said.endswith(f"Write {ext.PRIVACY}.")
    assert not any(wrong in w for w in result.warnings), "said once"


@pytest.mark.parametrize("name", [ext.PRIVACY, ext.PROFILES])
def test_an_engine_takes_no_written_form_of_what_protects(name: str) -> None:
    node = {"extensions": {name: {"masking": [MASK]}}}

    with pytest.raises(ext.ExtensionNotRead) as caught:
        ext.refuse_unread(node)

    assert caught.value.path == ("extensions", name)


def test_an_engine_takes_everything_else() -> None:
    held = {"masking": [dict(MASK)]}
    read = ext.for_engines(_with_extension(ext.PRIVACY, held))

    ext.refuse_unread(read["exposes"][0])
    ext.refuse_unread(copy.deepcopy(read["exposes"][0]))
    for node in (None, [], {}, {"extensions": None}, {"extensions": {ext.PRODUCERS: {}}}):
        ext.refuse_unread(node)
    with pytest.raises(ext.ExtensionNotRead):
        ext.refuse_unread(json.loads(json.dumps(read["exposes"][0])))
