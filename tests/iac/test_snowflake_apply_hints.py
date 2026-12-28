# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The chain of hints a failed Snowflake ``tofu apply`` gets.

Each entry reads one diagnostic and answers only its own resource types and errors, naming the
object. Each diagnostic gets at most one hint, from the first entry that matches it; the hints
follow the diagnostics' order and an exact duplicate is given once. A diagnostic no entry knows
gets none. What the failure shows stays the first diagnostic in full, the others counted.
"""

from __future__ import annotations

import itertools
from typing import Any, Dict, List, Optional

import pytest

from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.iac import get_iac_plugin, runner
from fluid_build.iac.providers import snowflake as snowflake_module
from fluid_build.iac.providers import (
    snowflake_apply_hints,
    snowflake_lifecycle,
    snowflake_public,
    snowflake_quality,
    snowflake_retention,
)

pytestmark = [pytest.mark.unit, pytest.mark.provider]

#: An object of a type forge does not adopt that already exists, as the provider reports it.
BROWNFIELD = {
    "address": "snowflake_stream_on_table.library_loans_stream",
    "summary": "002002 (42710): SQL compilation error:\nObject 'LIBRARY_DB.CIRC.LOANS_STREAM' "
    "already exists.",
    "detail": "",
}
#: A Time Travel retention Snowflake refused on a transient table.
RETENTION = {
    "address": "snowflake_table.library_loans",
    "summary": "001008 (22023): SQL compilation error:\ninvalid value [7] for parameter "
    "'DATA_RETENTION_TIME_IN_DAYS'",
    "detail": "",
}
#: A table of the name exists and the applying role cannot see it.
UNSEEN = {
    "address": "snowflake_table.library_loans",
    "summary": "003041 (42710): SQL compilation error: Table 'LOANS' already exists, but current "
    "role has no privileges on it.",
    "detail": "",
}
#: A data metric function another association put on the same columns first, as Snowflake
#: reports it for the module's step that attaches it.
QUALITY = {
    "address": "snowflake_execute.library_loans_dmf_null_count_0123456789ab",
    "summary": "510151 (55000): SQL compilation error: Table LOANS already has the data metric "
    "function NULL_COUNT on the same column(s). To add properties please use the ALTER "
    "[TABLE|VIEW] ... MODIFY DATA METRIC FUNCTION ... command.",
    "detail": "",
}
#: The applying role does not own the table a data metric function step alters: the step that
#: attaches one, and the step that sets the table's schedule.
NOT_OWNER = (
    "003001 (42501): SQL access control error: Insufficient privileges to operate on TABLE "
    "'LIBRARY_DB.CIRC.LOANS'. Your primary role LIBRARIAN must have OWNERSHIP granted on TABLE "
    "LIBRARY_DB.CIRC.LOANS."
)
NOT_OWNER_SCHEDULE = (
    "Uncaught exception of type 'STATEMENT_ERROR' on line 1 at position 6 : SQL access control "
    "error: Insufficient privileges to operate on table 'LOANS'."
)
#: A policy a table still uses, which the provider cannot drop to replace it: the drop's
#: diagnostic carries no address, and the message sits in the summary.
ATTACHED = {
    "address": "",
    "summary": "003531 (23001): SQL compilation error: Policy BRANCH_ONLY cannot be "
    "dropped/replaced as it is associated with one or more entities.",
    "detail": "",
}
#: A second storage lifecycle policy on a table that has one, as Snowflake reports it (measured).
LIFECYCLE = {
    "address": "snowflake_table_storage_lifecycle_policy_attachment.library_loans_expiry",
    "summary": "003549 (23505): Object LOANS already has a STORAGE_LIFECYCLE_POLICY. Only one "
    "STORAGE_LIFECYCLE_POLICY is allowed at a time.",
    "detail": "",
}
#: A table created in a database whose ``PUBLIC`` was dropped.
NO_PUBLIC = {
    "address": "snowflake_table.library_loans",
    "summary": "002003 (02000): SQL compilation error:\nSchema 'LIBRARY_DB.PUBLIC' does not exist "
    "or not authorized.",
    "detail": "",
}
#: An error no entry knows.
OTHER = {
    "address": "snowflake_table.library_loans",
    "summary": "Error creating table",
    "detail": "003001 (42501): Insufficient privileges to operate on schema 'CIRC'",
}

ENTRIES = {
    "brownfield": snowflake_apply_hints.brownfield_hint,
    "retention": snowflake_retention.failure_hint,
    "ownership": snowflake_retention.ownership_hint,
    "quality": snowflake_quality.apply_failure_hint,
    "lifecycle": snowflake_lifecycle.failure_hint,
    "public": snowflake_public.missing_public_hint,
}
OWN = {
    "brownfield": BROWNFIELD,
    "retention": RETENTION,
    "ownership": UNSEEN,
    "quality": QUALITY,
    "lifecycle": LIFECYCLE,
    "public": NO_PUBLIC,
}
#: What each entry's hint names its object by.
NAMED = {
    "brownfield": "LIBRARY_DB.CIRC.LOANS_STREAM",
    "retention": "snowflake_table.library_loans",
    "ownership": "The table LOANS",
    "quality": QUALITY["address"],
    "lifecycle": "ALTER TABLE LOANS DROP STORAGE LIFECYCLE POLICY",
    "public": "LIBRARY_DB",
}


def _hints(*diagnostics: Dict[str, str]) -> List[str]:
    return get_iac_plugin("snowflake").apply_failure_hints(
        diagnostics[0]["address"], diagnostics[0]["detail"], diagnostics=list(diagnostics)
    )


def _result(*diagnostics: Dict[str, str]) -> Any:
    events = [{"diagnostic": {"severity": "error", **d}} for d in diagnostics]
    return runner.TofuResult("apply", 1, "", "", events)


def _added(result: Any) -> List[str]:
    """The suggestions the Snowflake plugin adds to the failure, after checking that it changes
    nothing else in it and that they come before the engine's own state hint."""
    plain = engine._apply_failure(result, "/work")
    hinted = engine._apply_failure(result, "/work", get_iac_plugin("snowflake"))
    assert hinted.context == plain.context
    added = [x for x in hinted.suggestions if x not in plain.suggestions]
    assert [x for x in hinted.suggestions if x not in added] == list(plain.suggestions)
    state = next(x for x in hinted.suggestions if "tofu state list" in x)
    assert all(hinted.suggestions.index(x) < hinted.suggestions.index(state) for x in added)
    return added


# ---------------------------------------------------------------------------- the entries


@pytest.mark.parametrize("entry", sorted(ENTRIES))
@pytest.mark.parametrize("error", sorted(OWN))
def test_each_entry_answers_only_its_own_error(entry: str, error: str) -> None:
    hint = ENTRIES[entry](OWN[error])
    if entry == error:
        assert hint
    else:
        assert hint is None


@pytest.mark.parametrize("entry", sorted(ENTRIES))
def test_no_entry_answers_another_error(entry: str) -> None:
    assert ENTRIES[entry](OTHER) is None
    assert ENTRIES[entry]({"address": "", "summary": "", "detail": ""}) is None
    assert ENTRIES[entry]({}) is None


@pytest.mark.parametrize("entry", sorted(ENTRIES))
def test_every_hint_names_its_object(entry: str) -> None:
    hint = ENTRIES[entry](OWN[entry])
    assert hint is not None and NAMED[entry] in hint


@pytest.mark.parametrize("address", ["", "data.snowflake_tables.loans_kind"])
def test_the_ownership_hint_needs_a_resource_the_module_manages(address: str) -> None:
    assert snowflake_retention.ownership_hint(dict(UNSEEN, address=address)) is None


def test_the_ownership_hint_names_the_address_when_snowflake_names_nothing() -> None:
    bare = dict(
        UNSEEN, summary="003041 (42710): already exists, but current role has no privileges on it."
    )
    hint = snowflake_retention.ownership_hint(bare)
    assert hint is not None and "The object snowflake_table.library_loans" in hint
    assert "SHOW TABLES" not in hint


@pytest.mark.parametrize("days", ["0", "1"])
def test_a_refused_day_or_less_is_not_called_an_edition_or_transient_limit(days: str) -> None:
    refused = dict(RETENTION, summary=RETENTION["summary"].replace("[7]", f"[{days}]"))
    assert snowflake_retention.failure_hint(refused) is None


def test_an_iceberg_table_is_told_only_the_edition() -> None:
    iceberg = dict(RETENTION, address="snowflake_iceberg_table.library_shelf")
    hint = snowflake_retention.failure_hint(iceberg)
    assert hint is not None and "Enterprise Edition" in hint
    assert "snowflake_iceberg_table.library_shelf" in hint
    assert "transient" not in hint


def test_the_plugin_chain_holds_the_six_entries() -> None:
    assert snowflake_module._APPLY_FAILURE_HINTS == (
        snowflake_apply_hints.brownfield_hint,
        snowflake_retention.failure_hint,
        snowflake_retention.ownership_hint,
        snowflake_quality.apply_failure_hint,
        snowflake_lifecycle.failure_hint,
        snowflake_public.missing_public_hint,
    )


@pytest.mark.parametrize("error", sorted(OWN))
def test_the_order_of_the_entries_does_not_change_the_answer(error: str) -> None:
    mixed = [OWN[error], OTHER, *OWN.values()]
    answers = {
        tuple(snowflake_apply_hints.chain_hints(order, mixed))
        for order in itertools.permutations(ENTRIES.values())
    }
    assert len(answers) == 1 and answers.pop()


# ---------------------------------------------------------------------------- the chain


@pytest.mark.parametrize("error", sorted(OWN))
def test_a_failure_of_one_kind_gets_its_hint(error: str) -> None:
    assert _hints(OWN[error]) == [ENTRIES[error](OWN[error])]


def test_each_diagnostic_gets_the_hint_of_the_entry_that_matches_it_in_order() -> None:
    """A brownfield error, a refused retention and an error no entry knows: two hints, in the
    order of the diagnostics, each naming its object."""
    hints = _hints(BROWNFIELD, RETENTION, OTHER)
    assert hints == [
        snowflake_apply_hints.brownfield_hint(BROWNFIELD),
        snowflake_retention.failure_hint(RETENTION),
    ]
    assert NAMED["brownfield"] in hints[0] and NAMED["retention"] in hints[1]
    assert _hints(RETENTION, OTHER, BROWNFIELD) == list(reversed(hints))


def test_an_error_no_entry_knows_takes_nothing_from_the_others() -> None:
    assert _hints(BROWNFIELD, OTHER) == [snowflake_apply_hints.brownfield_hint(BROWNFIELD)]
    assert _hints(OTHER, RETENTION) == [snowflake_retention.failure_hint(RETENTION)]
    assert _hints(OTHER) == []


def test_an_object_the_role_cannot_see_gets_the_ownership_hint_and_no_brownfield_hint() -> None:
    unseen_stream = dict(UNSEEN, address=BROWNFIELD["address"])
    hints = _hints(unseen_stream)
    assert hints == [snowflake_retention.ownership_hint(unseen_stream)]
    assert not [x for x in hints if "forge does not adopt" in x]


def test_two_tables_the_role_cannot_see_get_a_hint_each() -> None:
    returns = dict(
        UNSEEN,
        address="snowflake_table.library_returns",
        summary=UNSEEN["summary"].replace("'LOANS'", "'RETURNS'"),
    )
    loans_hint, returns_hint = _hints(UNSEEN, returns)
    assert "The table LOANS" in loans_hint and "The table RETURNS" in returns_hint


@pytest.mark.parametrize(
    ("address", "text"),
    [
        (QUALITY["address"], NOT_OWNER),
        ("snowflake_execute.library_loans_dmf_schedule", NOT_OWNER_SCHEDULE),
    ],
    ids=["association", "schedule"],
)
def test_a_data_metric_function_step_the_role_does_not_own_gets_its_hint(
    address: str, text: str
) -> None:
    failed = {"address": address, "summary": "", "detail": text}
    (hint,) = _hints(failed)
    assert hint == snowflake_quality.apply_failure_hint(failed)
    assert hint.startswith(f"{address}: ") and "OWNERSHIP" in hint


def test_the_same_error_on_the_table_gets_no_hint() -> None:
    """The non-owner error is the data metric function hint's on its own steps only: on the
    table the module creates, no entry answers it."""
    on_table = {"address": "snowflake_table.library_loans", "summary": "", "detail": NOT_OWNER}
    assert _hints(on_table) == []


def test_a_policy_in_use_with_no_address_gets_its_hint_through_the_chain() -> None:
    """A diagnostic with no address still reaches every entry: the ones scoped by address
    answer nothing, and the brownfield entry names the policy from the text."""
    hint = snowflake_apply_hints.brownfield_hint(ATTACHED)
    assert hint is not None and "The policy BRANCH_ONLY cannot be dropped" in hint
    assert all(ENTRIES[name](ATTACHED) is None for name in ENTRIES if name != "brownfield")
    assert _hints(ATTACHED) == [hint]
    assert _hints(ATTACHED, RETENTION) == [hint, snowflake_retention.failure_hint(RETENTION)]


def test_an_exact_duplicate_is_given_once() -> None:
    assert len(_hints(RETENTION, RETENTION)) == 1
    second = dict(RETENTION, address="snowflake_table.library_returns")
    assert len(_hints(RETENTION, second)) == 2


def test_each_diagnostic_of_one_entry_gets_its_own_hint() -> None:
    second = dict(RETENTION, summary=RETENTION["summary"].replace("[7]", "[30]"))
    first_hint, second_hint = _hints(RETENTION, second)
    assert "7 days" in first_hint and "30 days" in second_hint


def test_without_the_diagnostics_the_address_and_detail_are_the_one() -> None:
    plugin = get_iac_plugin("snowflake")
    hints = plugin.apply_failure_hints(RETENTION["address"], RETENTION["summary"])
    assert hints == [snowflake_retention.failure_hint(RETENTION)]
    assert plugin.apply_failure_hints("", "") == []


def test_no_diagnostic_gets_no_hint() -> None:
    assert get_iac_plugin("snowflake").apply_failure_hints("", "", diagnostics=[]) == []
    assert snowflake_apply_hints.chain_hints(tuple(ENTRIES.values()), []) == []


def test_what_is_no_diagnostic_is_left_out() -> None:
    assert snowflake_apply_hints.diagnostics_of("a", "d", [RETENTION, "text", None]) == [RETENTION]


@pytest.mark.parametrize(
    ("address", "kind"),
    [
        ("snowflake_table.loans", "snowflake_table"),
        ('module.shelf.snowflake_table.loans["x"]', "snowflake_table"),
        ("data.snowflake_tables.loans_kind", ""),
        ("module.shelf.data.snowflake_tables.loans_kind", ""),
        ("", ""),
    ],
)
def test_the_managed_type_of_an_address(address: str, kind: str) -> None:
    assert snowflake_apply_hints.managed_type(address) == kind


# ---------------------------------------------------------------------------- the engine


class _Recording:
    """A plugin whose hook takes every diagnostic, and records what it was given."""

    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []

    def apply_failure_hints(
        self, address: str, detail: str = "", *, diagnostics: Optional[List[Any]] = None
    ) -> List[str]:
        self.calls.append({"address": address, "detail": detail, "diagnostics": diagnostics})
        return ["recorded"]


class _OldStyle:
    """A plugin whose hook predates the keyword (as the Databricks one does)."""

    def __init__(self) -> None:
        self.calls: List[Any] = []

    def apply_failure_hints(self, address: str, detail: str = "") -> List[str]:
        self.calls.append((address, detail))
        return ["old"]


def test_the_engine_gives_the_plugin_every_diagnostic_redacted() -> None:
    secret = dict(OTHER, detail="could not reach https://svc:Lib4ary-Pass-77@localhost/shelf")
    plugin = _Recording()
    err = engine._apply_failure(_result(RETENTION, secret, UNSEEN), "/work", plugin)
    (call,) = plugin.calls
    assert [d["address"] for d in call["diagnostics"]] == [
        RETENTION["address"],
        secret["address"],
        UNSEEN["address"],
    ]
    assert all(set(d) == {"address", "summary", "detail"} for d in call["diagnostics"])
    assert "Lib4ary-Pass-77" not in str(call["diagnostics"])
    assert call["diagnostics"][1]["summary"] == "Error creating table"
    assert "recorded" in err.suggestions


def test_the_engine_calls_a_hook_without_the_keyword_as_before() -> None:
    plugin = _OldStyle()
    err = engine._apply_failure(_result(OTHER, RETENTION), "/work", plugin)
    assert plugin.calls == [(OTHER["address"], f"{OTHER['summary']}\n{OTHER['detail']}")]
    assert "old" in err.suggestions


def test_a_failure_of_several_kinds_shows_as_before_with_a_hint_per_object() -> None:
    assert _added(_result(BROWNFIELD, RETENTION, OTHER)) == [
        snowflake_apply_hints.brownfield_hint(BROWNFIELD),
        snowflake_retention.failure_hint(RETENTION),
    ]


def test_a_failed_data_metric_function_step_shows_as_before_with_its_hint() -> None:
    assert _added(_result(QUALITY, RETENTION, OTHER)) == [
        snowflake_quality.apply_failure_hint(QUALITY),
        snowflake_retention.failure_hint(RETENTION),
    ]


def test_a_policy_in_use_with_no_address_shows_as_before_with_its_hint() -> None:
    assert _added(_result(ATTACHED)) == [snowflake_apply_hints.brownfield_hint(ATTACHED)]


def test_a_hook_without_the_keyword_gets_a_diagnostic_with_no_address_by_its_text() -> None:
    plugin = _OldStyle()
    err = engine._apply_failure(_result(ATTACHED), "/work", plugin)
    assert plugin.calls == [("", ATTACHED["summary"])]
    assert "old" in err.suggestions


def test_a_failure_no_entry_knows_shows_as_before_with_no_hint() -> None:
    assert _added(_result(OTHER)) == []


@pytest.mark.parametrize(
    ("method", "takes"),
    [
        (lambda address, detail="", *, diagnostics=None: None, True),
        (lambda address, detail="", diagnostics=None: None, True),
        (lambda address, detail="", **kwargs: None, True),
        (lambda address, detail="": None, False),
        (lambda address, *diagnostics: None, False),
        (len, False),
    ],
    ids=[
        "keyword-only",
        "positional-or-keyword",
        "catch-all",
        "absent",
        "var-positional",
        "builtin",
    ],
)
def test_the_engine_passes_the_keyword_only_to_a_hook_that_takes_it(
    method: Any, takes: bool
) -> None:
    assert engine._takes_keyword(method, "diagnostics") is takes
