# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The actor of a release receipt: who acted, as a claim the writer refuses to garble and the
reader never trusts. ``fluid runs status`` imports the module, so it stays standard library."""

from __future__ import annotations

import ast
import sys
from pathlib import Path
from typing import Any, Dict, Optional

import pytest

from fluid_build.util import receipt_record as rr

pytestmark = pytest.mark.unit

FULL = {"kind": "agent", "id": "release-bot", "sponsor": "data-team", "model": "model-x"}


def test_the_module_imports_only_the_standard_library_and_the_record_helpers() -> None:
    source = Path(rr.__file__).read_text(encoding="utf-8")
    roots = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            roots |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            roots.add(node.module)
    allowed = {"fluid_build.util.release_record"}  # itself standard library only
    stray = {m for m in roots if m.split(".")[0] not in sys.stdlib_module_names} - allowed
    assert not stray, stray


# ---------------------------------------------------------------------------
# build_actor: what a writer may record
# ---------------------------------------------------------------------------


def test_no_option_is_no_actor() -> None:
    assert rr.build_actor() is None


@pytest.mark.parametrize(
    "value",
    [
        "serviceAccount:ci@x.iam.gserviceaccount.com",  # a cloud IAM member reads as a credential
        "mailto:a@b",
        "gh:u@x.com",
    ],
)
def test_an_id_with_a_prefix_before_an_at_is_refused_with_the_way_out(value: str) -> None:
    with pytest.raises(ValueError) as raised:
        rr.build_actor("service", value)
    assert "drop a prefix such as serviceAccount:" in str(raised.value)
    assert rr.build_actor("service", value.split(":", 1)[1]) is not None  # without it, kept


@pytest.mark.parametrize(
    "given, want",
    [
        ({"kind": "person", "id": "alice"}, {"kind": "person", "id": "alice"}),
        (
            {"kind": "service", "id": "ci@example.com", "sponsor": "platform"},
            {"kind": "service", "id": "ci@example.com", "sponsor": "platform"},
        ),
        (
            {"kind": "service", "id": "dependabot[bot]"},
            {"kind": "service", "id": "dependabot[bot]"},
        ),
        (FULL, FULL),
        ({"kind": "person", "id": "x" * 128}, {"kind": "person", "id": "x" * 128}),
        ({"kind": "person", "id": "Jörg Müller"}, {"kind": "person", "id": "Jörg Müller"}),
    ],
)
def test_a_complete_actor_is_kept(given: Dict[str, Any], want: Dict[str, str]) -> None:
    assert rr.build_actor(**given) == want


@pytest.mark.parametrize(
    "given, problem",
    [
        ({"kind": "agent"}, "kind and an id together"),
        ({"id": "release-bot"}, "kind and an id together"),
        ({"sponsor": "data-team"}, "kind and an id together"),
        ({"model": "model-x"}, "kind and an id together"),
        ({"kind": "robot", "id": "x"}, "kind is not one of person, service, agent"),
        ({"kind": "person", "id": "alice", "model": "model-x"}, "model is for an agent"),
        ({"kind": "person", "id": ""}, "id is empty"),
        ({"kind": "person", "id": "x", "sponsor": ""}, "sponsor is empty"),
        ({"kind": "person", "id": "x" * 129}, "id has 129 characters"),
        ({"kind": "person", "id": " alice"}, "id starts or ends with a space"),
        ({"kind": "person", "id": "alice "}, "id starts or ends with a space"),
        ({"kind": "person", "id": "ali\nce"}, "id has a character that does not print"),
        ({"kind": "person", "id": "ali\x1b[31mce"}, "id has a character that does not print"),
        ({"kind": "person", "id": "ali‮ce"}, "id has a character that does not print"),
        ({"kind": "person", "id": "ali​ce"}, "id has a character that does not print"),
        ({"kind": "person", "id": "a\tb"}, "id has a character that does not print"),
        ({"kind": "person", "id": "alice", "sponsor": "x\x00"}, "sponsor has a character"),
        ({"kind": "agent", "id": "bot", "model": "m\r"}, "model has a character"),
        ({"kind": "person", "id": "alice:hunter2@host"}, "looks like user:password@host"),
        (
            {"kind": "person", "id": "https:" + "//alice:hunter2@git.example.com"},
            "user:password@host",
        ),
        ({"kind": "service", "id": "ci", "sponsor": "ops:pw@host"}, "sponsor looks like user"),
        ({"kind": 7, "id": "x"}, "kind is not one of person, service, agent"),
        ({"kind": "person", "id": 7}, "id is not text"),
    ],
)
def test_anything_else_is_refused_with_the_fix(given: Dict[str, Any], problem: str) -> None:
    with pytest.raises(ValueError) as raised:
        rr.build_actor(**given)
    message = str(raised.value)
    assert problem in message
    for part, value in given.items():  # a refusal names the field, never the value
        if part != "kind" and isinstance(value, str) and len(value) > 3:
            assert value not in message


# ---------------------------------------------------------------------------
# actor_from: options, then the environment
# ---------------------------------------------------------------------------

ENV = {
    "FLUID_ACTOR_KIND": "agent",
    "FLUID_ACTOR_ID": "env-bot",
    "FLUID_ACTOR_SPONSOR": "old-sponsor",
    "FLUID_ACTOR_MODEL": "model-env",
}
NO_OPTIONS: Dict[str, Optional[str]] = {"kind": None, "id": None, "sponsor": None, "model": None}


def test_the_environment_names_the_actor_when_no_option_does() -> None:
    assert rr.actor_from(NO_OPTIONS, ENV) == {
        "kind": "agent",
        "id": "env-bot",
        "sponsor": "old-sponsor",
        "model": "model-env",
    }


def test_any_option_means_the_environment_is_ignored_as_a_whole() -> None:
    options = {**NO_OPTIONS, "kind": "person", "id": "alice"}
    assert rr.actor_from(options, ENV) == {"kind": "person", "id": "alice"}


def test_an_empty_variable_is_unset() -> None:
    assert rr.actor_from(NO_OPTIONS, {"FLUID_ACTOR_KIND": "", "FLUID_ACTOR_ID": ""}) is None
    with pytest.raises(ValueError, match="kind and an id together"):
        rr.actor_from(NO_OPTIONS, {"FLUID_ACTOR_KIND": "person", "FLUID_ACTOR_ID": ""})


def test_an_empty_option_is_refused_whatever_the_environment_says() -> None:
    with pytest.raises(ValueError, match="--actor-id is empty"):
        rr.actor_from({**NO_OPTIONS, "kind": "person", "id": ""}, ENV)
    with pytest.raises(ValueError, match="--actor-sponsor is empty"):
        rr.actor_from({**NO_OPTIONS, "kind": "person", "id": "alice", "sponsor": " "}, ENV)


def test_a_problem_in_the_environment_names_the_variable() -> None:
    with pytest.raises(ValueError, match="FLUID_ACTOR_KIND"):
        rr.actor_from(NO_OPTIONS, {"FLUID_ACTOR_KIND": "robot", "FLUID_ACTOR_ID": "x"})
    with pytest.raises(ValueError, match="FLUID_ACTOR_ID"):
        rr.actor_from(NO_OPTIONS, {"FLUID_ACTOR_KIND": "person", "FLUID_ACTOR_ID": "a" * 200})


# ---------------------------------------------------------------------------
# actor_of: what a reader makes of someone else's receipt
# ---------------------------------------------------------------------------


def test_a_receipt_without_an_actor_has_none() -> None:
    assert rr.actor_of({}) == (None, None)


def test_a_clean_actor_is_returned_whole() -> None:
    assert rr.actor_of({"actor": dict(FULL)}) == (FULL, None)


def test_the_reader_cleans_cuts_and_drops_what_it_does_not_know() -> None:
    hostile = {
        "kind": "person",
        "id": "al\x1b[31mice" + "z" * 500,
        "sponsor": "a‮b\nc",
        "model": 7,
        "extra": "dropped",
        "__proto__": {"x": 1},
    }
    actor, note = rr.actor_of({"actor": hostile})
    assert note is None
    assert actor is not None and set(actor) == {"kind", "id", "sponsor"}
    assert "\x1b" not in actor["id"] and len(actor["id"]) == 128
    assert actor["sponsor"] == "a?b?c"


@pytest.mark.parametrize(
    "raw, why",
    [
        ("root", "not an object"),
        (["person", "alice"], "not an object"),
        ({"kind": "robot", "id": "x"}, "kind that is not person, service or agent"),
        ({"kind": ["person"], "id": "x"}, "kind that is not person, service or agent"),
        ({"id": "x"}, "kind that is not person, service or agent"),
        ({"kind": "person"}, "no id"),
        ({"kind": "person", "id": 7}, "no id"),
        ({"kind": "person", "id": "  "}, "no id"),
    ],
)
def test_a_malformed_actor_is_dropped_whole_with_a_note(raw: Any, why: str) -> None:
    actor, note = rr.actor_of({"actor": raw})
    assert actor is None and note is not None and why in note


def test_the_text_of_an_actor_for_a_terminal() -> None:
    assert rr.describe_actor(FULL) == "agent release-bot for data-team (model-x)"
    assert rr.describe_actor({"kind": "person", "id": "alice"}) == "person alice"
