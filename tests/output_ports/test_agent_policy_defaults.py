# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What an ``agentPolicy`` block leaves out counts as FLUID says.

The schema declares ``canStore`` and ``canReason`` with ``"default": false`` and
``retentionPolicy.requireDeletion`` with ``"default": true``. A block that leaves a word out, or
writes no boolean for it, gets the careful answer: may not store, may not reason in several
steps, has to delete. An expose with no block has nothing to default. Forge enforces none of the
three: they are hints, start-up texts, instructions of a Genie space, findings of ``fluid
validate`` and the change report.
"""

from __future__ import annotations

from typing import Any, Dict

import pytest

from fluid_build.policy.agent_policy import (
    agent_policy_block,
    agent_policy_hints,
    default_said,
    may_reason,
    may_store,
    must_delete,
    validate_agent_policy,
)

pytestmark = pytest.mark.unit

_ABSENT = object()

#: (what the block says for the word, what a boolean word then answers, whether somebody wrote it)
_PERMISSION = [
    (_ABSENT, False, False),
    (None, False, False),
    (True, True, True),
    (False, False, True),
    ("true", False, False),
    (1, False, False),
]


def _block(word: str, value: Any) -> Dict[str, Any]:
    return {} if value is _ABSENT else {word: value}


@pytest.mark.parametrize(("value", "allowed", "written"), _PERMISSION)
@pytest.mark.parametrize(("word", "may"), [("canStore", may_store), ("canReason", may_reason)])
def test_a_permission_is_given_only_by_true(
    word: str, may: Any, value: Any, allowed: bool, written: bool
) -> None:
    block = _block(word, value)

    assert may(block) is allowed
    assert (default_said(block, word) is None) is written


@pytest.mark.parametrize(
    ("block", "deletes", "written"),
    [
        ({}, True, False),
        ({"retentionPolicy": None}, True, False),
        ({"retentionPolicy": "forever"}, True, False),
        ({"retentionPolicy": {}}, True, False),
        ({"retentionPolicy": {"requireDeletion": None}}, True, False),
        ({"retentionPolicy": {"requireDeletion": True}}, True, True),
        ({"retentionPolicy": {"requireDeletion": False}}, False, True),
        ({"retentionPolicy": {"requireDeletion": "false"}}, True, False),
        ({"retentionPolicy": {"requireDeletion": 0}}, True, False),
    ],
)
def test_only_false_keeps_the_data(block: Dict[str, Any], deletes: bool, written: bool) -> None:
    assert must_delete(block) is deletes
    assert (default_said(block, "retentionPolicy.requireDeletion") is None) is written


@pytest.mark.parametrize(
    ("expose", "block"),
    [
        ({}, None),
        ({"policy": None}, None),
        ({"policy": {}}, None),
        ({"policy": {"agentPolicy": None}}, None),
        ({"policy": {"agentPolicy": {}}}, {}),
        ({"policy": {"agentPolicy": "open"}}, {}),
        ({"policy": {"agentPolicy": {"canStore": True}}}, {"canStore": True}),
    ],
)
def test_the_block_of_an_expose(expose: Dict[str, Any], block: Any) -> None:
    assert agent_policy_block(expose) == block


def test_the_text_says_that_nobody_wrote_the_word() -> None:
    assert default_said({}, "canStore") == (
        "agentPolicy does not say canStore, so FLUID's default counts: no"
    )
    assert default_said({}, "retentionPolicy.requireDeletion") == (
        "agentPolicy does not say retentionPolicy.requireDeletion, so FLUID's default counts: yes"
    )
    assert default_said({"canReason": "yes"}, "canReason") == (
        "agentPolicy.canReason is not true or false, so FLUID's default counts: no"
    )


def test_the_hints_mark_what_counts_by_default() -> None:
    assert agent_policy_hints({"canReason": True}) == {
        "canStore": {"value": False, "source": "FLUID default"},
        "canReason": {"value": True, "source": "contract"},
        "requireDeletion": {"value": True, "source": "FLUID default"},
    }


def _findings(block: Any) -> str:
    expose: Dict[str, Any] = {"exposeId": "loans"}
    if block is not _ABSENT:
        expose["policy"] = {"agentPolicy": block}
    return "\n".join(validate_agent_policy({"exposes": [expose]})[1])


_DAYS = {"retentionPolicy": {"maxRetentionDays": 30}}
_REASONING = {"allowedUseCases": ["reasoning"]}


class TestValidate:
    def test_days_without_the_word_contradict_the_default(self) -> None:
        found = _findings(_DAYS)

        assert (
            "⚠️ [loans] retentionPolicy allows data storage, but agentPolicy does not say "
            "canStore, so FLUID's default counts: no" in found
        ), found
        assert "Write canStore: true where storing is allowed, or take the days away" in found
        assert "canStore=false" not in found

    def test_days_with_a_written_false_read_as_before(self) -> None:
        found = _findings({"canStore": False, **_DAYS})

        assert "canStore=false but retentionPolicy allows data storage" in found
        assert "Set maxRetentionDays=0 for ephemeral processing when canStore=false" in found

    def test_reasoning_without_the_word_contradicts_the_default(self) -> None:
        found = _findings(_REASONING)

        assert (
            "⚠️ [loans] 'reasoning' is in allowedUseCases, but agentPolicy does not say "
            "canReason, so FLUID's default counts: no" in found
        ), found
        assert "Write canReason: true, or remove 'reasoning' from allowedUseCases" in found
        assert "canReason=false" not in found

    def test_reasoning_with_a_written_false_reads_as_before(self) -> None:
        found = _findings({"canReason": False, **_REASONING})

        assert "canReason=false but 'reasoning' is in allowedUseCases" in found

    @pytest.mark.parametrize(
        "block",
        [
            _ABSENT,
            {},
            {"allowedUseCases": ["qa"]},
            {"canStore": True, **_DAYS},
            {"canReason": True, **_REASONING},
        ],
    )
    def test_nothing_is_said_of_a_block_without_a_contradiction(self, block: Any) -> None:
        assert _findings(block) == ""

    @pytest.mark.parametrize("retention", [{}, {"maxRetentionDays": 0}, None])
    def test_immediate_deletion_is_said_only_of_a_written_word(self, retention: Any) -> None:
        assert "immediate deletion" not in _findings({"retentionPolicy": retention})
        written = {"requireDeletion": True, **(retention or {})}
        assert "immediate deletion" in _findings({"retentionPolicy": written})


class TestStartTexts:
    @pytest.fixture(autouse=True)
    def _audit_elsewhere(self, monkeypatch: pytest.MonkeyPatch) -> None:
        pytest.importorskip("mcp")

    def _said(self, block: Any) -> str:
        from fluid_build.cli.mcp_output_port import _policy_notices

        expose: Dict[str, Any] = {"exposeId": "loans"}
        if block is not _ABSENT:
            expose["policy"] = {"agentPolicy": block}
        return "".join(_policy_notices(expose))

    def test_an_expose_without_a_block_is_said_nothing_of(self) -> None:
        assert self._said(_ABSENT) == ""

    def test_an_empty_block_says_that_nobody_wrote_the_words(self) -> None:
        said = self._said({})

        assert "agentPolicy does not say canStore, so FLUID's default counts: no" in said
        assert (
            "agentPolicy does not say retentionPolicy.requireDeletion, so FLUID's default "
            "counts: yes" in said
        )
        assert "canStore=false" not in said and "requireDeletion=true" not in said
        assert "agentPolicyHints.canStore" in said

    def test_written_words_are_named_as_written(self) -> None:
        said = self._said({"canStore": False, "retentionPolicy": {"requireDeletion": True}})

        assert "agentPolicy.canStore=false is advisory" in said
        assert "agentPolicy.retentionPolicy.requireDeletion=true" in said
        assert "FLUID's default" not in said

    def test_words_that_allow_are_said_nothing_of(self) -> None:
        assert self._said({"canStore": True, "retentionPolicy": {"requireDeletion": False}}) == ""


class TestDescribe:
    def _described(self, policy: Any) -> Dict[str, Any]:
        from types import SimpleNamespace

        pytest.importorskip("mcp")
        from fluid_build.output_ports.mcp._handlers import tool_describe

        descriptor = SimpleNamespace(
            platform="local",
            format="csv",
            table_reference="loans",
            dialect="duckdb",
            capabilities={},
        )
        expose: Dict[str, Any] = {"exposeId": "loans"}
        if policy is not _ABSENT:
            expose["policy"] = {"agentPolicy": policy}
        state = SimpleNamespace(
            expose=expose, get_driver=lambda: SimpleNamespace(descriptor=lambda: descriptor)
        )
        return tool_describe(state)

    def test_the_block_stays_as_written_and_the_hints_stand_beside_it(self) -> None:
        described = self._described({"canStore": False})

        assert described["agentPolicy"] == {"canStore": False}
        assert described["agentPolicyHints"] == {
            "canStore": {"value": False, "source": "contract"},
            "canReason": {"value": False, "source": "FLUID default"},
            "requireDeletion": {"value": True, "source": "FLUID default"},
        }

    def test_an_empty_block_gets_the_three_defaults(self) -> None:
        described = self._described({})

        assert [hint["source"] for hint in described["agentPolicyHints"].values()] == [
            "FLUID default"
        ] * 3

    def test_an_expose_without_a_block_gets_no_hints(self) -> None:
        described = self._described(_ABSENT)

        assert "agentPolicyHints" not in described and described["agentPolicy"] == {}
