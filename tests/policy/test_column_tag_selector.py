# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A column restriction may select its columns by tag: ``tag: pii`` instead of ``columns``.

The selector covers every column of the expose's schema whose ``tags`` hold the word, in schema
order. It is expanded once, so each cloud's emitter, ``fluid verify`` and every other reader of
``columnRestrictions`` (the MCP output port, the profiler, the profile lint, the schema policy
engine) protects exactly the columns a written-out ``columns`` list would. A reader that saw no
``columns`` and restricted nothing would leave the tagged columns readable.
"""

from __future__ import annotations

import copy
import re
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.iac.column_access import restrictions_for
from fluid_build.policy.column_selection import (
    ColumnSelectionError,
    restriction_selections,
    selected_columns,
    tagged_columns,
)

pytestmark = pytest.mark.unit

LIBRARY_PROFILE = (
    Path(__file__).resolve().parents[1]
    / "fixtures"
    / "contracts"
    / "data_profile"
    / "library_loans_077.yaml"
)


def _expose(*restrictions: Dict[str, Any]) -> Dict[str, Any]:
    """A garden centre's orders, two columns tagged ``pii`` and one ``contact``."""
    return {
        "exposeId": "orders",
        "binding": {
            "platform": "snowflake",
            "format": "snowflake_table",
            "location": {"database": "GARDEN_DB", "schema": "SHOP", "table": "ORDERS"},
            "principals": {"group:seasonal": "SEASONAL", "group:staff": "STAFF"},
        },
        "contract": {
            "schema": [
                {"name": "ORDER_ID", "type": "integer"},
                {"name": "BUYER_EMAIL", "type": "string", "tags": ["pii", "contact"]},
                {"name": "PLANT", "type": "string"},
                {"name": "BUYER_PHONE", "type": "string", "tags": ["contact"]},
                {"name": "BUYER_NAME", "type": "string", "tags": ["pii"]},
            ]
        },
        "policy": {"authz": {"columnRestrictions": copy.deepcopy(list(restrictions))}},
    }


def _contract(expose: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": "garden.orders",
        "accessPolicy": {
            "grants": [
                {"principal": "group:staff", "permissions": ["read"]},
                {"principal": "group:seasonal", "permissions": ["read"]},
            ]
        },
        "exposes": [expose],
    }


TAGGED = {"principal": "group:seasonal", "tag": "pii", "access": "mask", "mask": "nullify"}
LISTED = {
    "principal": "group:seasonal",
    "columns": ["BUYER_EMAIL", "BUYER_NAME"],
    "access": "mask",
    "mask": "nullify",
}


# -- the selector ---------------------------------------------------------------------------


def _tagged(contract: Dict[str, Any]) -> Dict[str, Any]:
    """``contract`` with each restriction's ``columns`` replaced by a tag only those columns
    carry: the same restriction, written as a tag selector."""
    contract = copy.deepcopy(contract)
    for expose in contract["exposes"]:
        authz = (expose.get("policy") or {}).get("authz") or {}
        schema = {c["name"]: c for c in expose["contract"]["schema"]}
        for index, restriction in enumerate(authz.get("columnRestrictions") or []):
            word = f"selected-{index}"
            for name in restriction.pop("columns"):
                schema[name].setdefault("tags", []).append(word)
            restriction["tag"] = word
    return contract


class TestSelection:
    def test_selects_the_tagged_columns_in_schema_order(self) -> None:
        assert tagged_columns(_expose(), "pii") == ("BUYER_EMAIL", "BUYER_NAME")
        assert tagged_columns(_expose(), "contact") == ("BUYER_EMAIL", "BUYER_PHONE")

    def test_matches_the_whole_word_only(self) -> None:
        assert tagged_columns(_expose(), "pi") == ()
        assert tagged_columns(_expose(), "PII") == ()

    def test_a_restriction_reads_its_tag_or_its_list(self) -> None:
        assert selected_columns(_expose(), TAGGED) == ("BUYER_EMAIL", "BUYER_NAME")
        assert selected_columns(_expose(), LISTED) == ("BUYER_EMAIL", "BUYER_NAME")

    def test_a_restriction_with_both_covers_both(self) -> None:
        # The schema and apply refuse it; a reader that meets it anyway restricts more.
        both = dict(TAGGED, columns=["PLANT"])
        assert selected_columns(_expose(), both) == ("PLANT", "BUYER_EMAIL", "BUYER_NAME")

    @pytest.mark.parametrize(
        "entry",
        [
            pytest.param("x", id="not-a-mapping"),
            pytest.param(None, id="none"),
            pytest.param({"access": "deny"}, id="neither"),
            pytest.param({"columns": "PLANT"}, id="columns-not-a-list"),
            pytest.param({"columns": []}, id="no-columns"),
            pytest.param({"columns": ["PLANT", 3]}, id="a-column-not-a-name"),
            pytest.param({"tag": 3}, id="tag-not-text"),
            pytest.param({"tag": "PII"}, id="tag-upper-case"),
            pytest.param({"tag": ""}, id="tag-empty"),
            pytest.param({"tag": "health"}, id="tag-no-column-carries"),
            pytest.param({"tag": "pii", "columns": "PLANT"}, id="both-one-malformed"),
        ],
    )
    def test_an_entry_whose_columns_cannot_be_told_is_refused(self, entry: Any) -> None:
        with pytest.raises(ColumnSelectionError):
            selected_columns(_expose(), entry)

    @pytest.mark.parametrize(
        "tags",
        [
            pytest.param("pii", id="text"),
            pytest.param(["PII"], id="upper"),
            pytest.param([1], id="number"),
        ],
    )
    def test_a_column_whose_tags_cannot_be_read_refuses_a_tag_selector(self, tags: Any) -> None:
        # The column may be one the author meant to tag: whether the tag selects it is unknown.
        expose = _expose()
        expose["contract"]["schema"][2]["tags"] = tags
        with pytest.raises(ColumnSelectionError, match="PLANT"):
            selected_columns(expose, TAGGED)
        assert selected_columns(expose, LISTED) == ("BUYER_EMAIL", "BUYER_NAME")

    def test_restrictions_that_are_not_a_list_are_refused(self) -> None:
        expose = _expose()
        expose["policy"]["authz"]["columnRestrictions"] = TAGGED
        with pytest.raises(ColumnSelectionError, match="not a list"):
            restriction_selections(expose)

    @pytest.mark.parametrize("empty", [None, [], {}, ""])
    def test_no_restriction_reads_as_none_in_every_reader(self, empty: Any) -> None:
        expose = _expose()
        expose["policy"]["authz"]["columnRestrictions"] = empty
        assert restriction_selections(expose) == []
        assert restrictions_for(expose) == ()

    def test_the_failing_restriction_is_named(self) -> None:
        expose = _expose(LISTED, dict(TAGGED, tag="health"))
        with pytest.raises(ColumnSelectionError, match=r"^columnRestrictions\[1\] "):
            restriction_selections(expose)


class TestRestrictionsFor:
    def test_the_tag_expands_to_the_columns(self) -> None:
        assert restrictions_for(_expose(TAGGED)) == restrictions_for(_expose(LISTED))
        (restriction,) = restrictions_for(_expose(TAGGED))
        assert restriction.columns == ("BUYER_EMAIL", "BUYER_NAME")

    def test_columns_and_tag_together_are_refused(self) -> None:
        with pytest.raises(UnsupportedBindingError, match="either columns or tag"):
            restrictions_for(_expose(dict(TAGGED, columns=["PLANT"])))

    def test_neither_is_refused(self) -> None:
        entry = {"principal": "group:seasonal", "access": "deny"}
        with pytest.raises(UnsupportedBindingError, match="names no columns and no tag"):
            restrictions_for(_expose(entry))

    @pytest.mark.parametrize("tag", ["", "  ", 7, ["pii"], "PII", "has space", "-pii"])
    def test_a_tag_that_is_not_a_tag_word_is_refused(self, tag: Any) -> None:
        with pytest.raises(UnsupportedBindingError, match="not a column tag"):
            restrictions_for(_expose(dict(TAGGED, tag=tag)))

    def test_a_tag_no_column_carries_is_refused(self) -> None:
        with pytest.raises(UnsupportedBindingError, match="no column of the expose") as caught:
            restrictions_for(_expose(dict(TAGGED, tag="health")))
        assert "health" in str(caught.value)
        assert caught.value.remediation


# -- every cloud enforces the same columns --------------------------------------------------


class TestSnowflake:
    COLUMNS = [
        ("ORDER_ID", "NUMBER(38,0)"),
        ("BUYER_EMAIL", "VARCHAR"),
        ("PLANT", "VARCHAR"),
        ("BUYER_PHONE", "VARCHAR"),
        ("BUYER_NAME", "VARCHAR"),
    ]

    def _compile(self, expose: Dict[str, Any]):
        from fluid_build.iac.providers import snowflake_governance as sg

        return sg.compile_governance(
            _contract(expose), expose, 0, columns=self.COLUMNS, table="ORDERS"
        )

    def test_a_tag_masks_what_the_listed_columns_mask(self) -> None:
        tagged = self._compile(_expose(TAGGED))
        assert [m.column for m in tagged.masks] == ["BUYER_EMAIL", "BUYER_NAME"]
        assert tagged == self._compile(_expose(LISTED))

    def test_the_module_is_the_same(self) -> None:
        from fluid_build.iac.providers.snowflake import SnowflakeIacPlugin

        def emit(expose: Dict[str, Any]) -> Any:
            module = SnowflakeIacPlugin().emit(_contract(expose))
            # The table's comment holds the contract as written, so it differs by the selector.
            for table in module["snowflake_table"].values():
                table.pop("comment")
            return module

        tagged, listed = emit(_expose(TAGGED)), emit(_expose(LISTED))
        assert len(tagged["snowflake_masking_policy"]) == 2
        assert tagged == listed

    def test_a_row_filter_on_a_tag_masked_column_is_refused(self) -> None:
        expose = _expose(TAGGED)
        expose["policy"]["authz"]["rowFilters"] = [
            {"principal": "group:seasonal", "where": "BUYER_NAME = 'Ivy'"}
        ]
        with pytest.raises(UnsupportedBindingError, match="BUYER_NAME"):
            self._compile(expose)


#: What a module holds that differs by how a restriction is written and is no access control:
#: the contract's own text (a Snowflake table's comment, a Glue table's ``fluid_contract``),
#: and a column's tags, written as metadata (Glue ``forge.pii.<column>`` parameters, Snowflake
#: tags on the column).
_CONTRACT_TEXT = ("comment", "fluid_contract")
_COLUMN_TAG_RESOURCES = ("snowflake_tag", "snowflake_tag_association")


def _scrubbed(node: Any) -> Any:
    if isinstance(node, dict):
        return {
            key: _scrubbed(value)
            for key, value in node.items()
            if key not in _CONTRACT_TEXT
            and key not in _COLUMN_TAG_RESOURCES
            and not str(key).startswith("forge.pii.")
        }
    if isinstance(node, list):
        return [_scrubbed(value) for value in node]
    return node


def _module(cloud: str, contract: Dict[str, Any]) -> Any:
    """The module the cloud's emitter writes for ``contract``, less what :func:`_scrubbed`
    leaves out."""
    import json

    from fluid_build.iac import build_module, get_iac_plugin

    return _scrubbed(json.loads(build_module(get_iac_plugin(cloud), contract)))


def _gcp() -> Dict[str, Any]:
    from tests.iac.test_iac_gcp_governance import ANALYSTS, MAPPING
    from tests.iac.test_iac_gcp_governance import _contract as gcp

    return gcp(
        principals=MAPPING,
        restrictions=[
            {"principal": ANALYSTS, "columns": ["customer_id", "msisdn"], "access": "deny"},
            {"principal": ANALYSTS, "columns": ["status"], "access": "mask", "mask": "nullify"},
        ],
    )


def _aws() -> Dict[str, Any]:
    from tests.iac.test_iac_aws_column_restrictions import DENY, MAPPED
    from tests.iac.test_iac_aws_column_restrictions import _contract as aws

    return aws(restrictions=DENY, principals=MAPPED)


def _databricks() -> Dict[str, Any]:
    from tests.iac._databricks_governed import contract as databricks

    return databricks()


def _snowflake() -> Dict[str, Any]:
    return _contract(
        _expose(LISTED, {"principal": "group:staff", "columns": ["PLANT"], "access": "deny"})
    )


def _snowflake_lower_case() -> Dict[str, Any]:
    """:func:`_snowflake` with plain lower-case column names. The module writes them in upper
    case, so it also forgets the addresses an earlier release gave each mask's attachment."""
    contract = _snowflake()
    expose = contract["exposes"][0]
    for column in expose["contract"]["schema"]:
        column["name"] = column["name"].lower()
    for restriction in expose["policy"]["authz"]["columnRestrictions"]:
        restriction["columns"] = [name.lower() for name in restriction["columns"]]
    return contract


@pytest.mark.parametrize(
    ("cloud", "contract"),
    [
        ("gcp", _gcp),
        ("aws", _aws),
        ("databricks", _databricks),
        ("snowflake", _snowflake),
        ("snowflake", _snowflake_lower_case),
    ],
)
def test_each_cloud_writes_the_same_module_for_a_tag_as_for_the_list(
    cloud: str, contract, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATABRICKS_WAREHOUSE_ID", "0123456789abcdef")
    listed = copy.deepcopy(contract())
    tagged = _tagged(listed)
    assert tagged != listed
    assert "columns" not in str(tagged["exposes"][0]["policy"]["authz"]["columnRestrictions"])
    assert _module(cloud, tagged) == _module(cloud, listed)


def test_a_tag_forgets_the_same_old_mask_addresses_as_the_list() -> None:
    """A tag selector lists the old addresses of its columns' mask attachments, as the list
    does, so the module forgets them. Missing one, the module would destroy that attachment
    and create it again under its new address, in no set order."""
    from fluid_build.iac import get_iac_plugin

    plugin = get_iac_plugin("snowflake")
    listed = _snowflake_lower_case()
    removed = plugin.emit_removed(copy.deepcopy(listed), [])
    assert any(address.endswith("_mask_buyer_email") for address in removed)
    assert plugin.emit_removed(_tagged(listed), []) == removed


@pytest.mark.parametrize("cloud", ["gcp", "aws", "databricks", "snowflake"])
def test_each_cloud_refuses_a_tag_no_column_carries(
    cloud: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATABRICKS_WAREHOUSE_ID", "0123456789abcdef")
    contract = copy.deepcopy(
        {"gcp": _gcp, "aws": _aws, "databricks": _databricks, "snowflake": _snowflake}[cloud]()
    )
    restriction = contract["exposes"][0]["policy"]["authz"]["columnRestrictions"][0]
    restriction.pop("columns")
    restriction["tag"] = "health"
    with pytest.raises(UnsupportedBindingError, match="no column of the expose"):
        _module(cloud, contract)


def test_databricks_masks_the_tagged_columns() -> None:
    from fluid_build.iac.providers.databricks_access import compile_enforcement

    def masked(expose: Dict[str, Any]) -> List[str]:
        expose = copy.deepcopy(expose)
        expose["binding"] = {
            "platform": "databricks",
            "principals": {"group:seasonal": "seasonal-staff"},
        }
        enforcement = compile_enforcement(
            where="exposes[orders]",
            index=0,
            exposure=expose,
            binding=expose["binding"],
            catalog="garden",
            schema="shop",
            table="orders",
            columns=[{"name": c["name"], "type": "STRING"} for c in expose["contract"]["schema"]],
        )
        assert enforcement is not None
        return [m.column for m in enforcement.masks]

    assert masked(_expose(TAGGED)) == ["BUYER_EMAIL", "BUYER_NAME"] == masked(_expose(LISTED))


def test_gcp_and_aws_readers_and_masks_follow_the_tag() -> None:
    from fluid_build.iac.column_access import column_masks, column_readers

    readers = frozenset({"seasonal", "staff"})

    def answer(expose: Dict[str, Any]) -> Any:
        restrictions = restrictions_for(expose)
        resolve = lambda p: ("seasonal",) if p == "group:seasonal" else ("staff",)  # noqa: E731
        return (
            column_readers(expose, restrictions, resolve, readers, where="x"),
            column_masks(expose, restrictions, resolve, readers, where="x"),
        )

    readers_of, masks = answer(_expose(TAGGED))
    assert sorted(readers_of) == ["BUYER_EMAIL", "BUYER_NAME"]
    assert (readers_of, masks) == answer(_expose(LISTED))


# -- the readers that are no emitter: the same columns, and refused when unknown -------------

DENIED_BY_TAG = {"principal": "group:seasonal", "tag": "pii", "access": "deny"}
DENIED_BY_LIST = {
    "principal": "group:seasonal",
    "columns": ["BUYER_EMAIL", "BUYER_NAME"],
    "access": "deny",
}
UNKNOWN_TAG = dict(DENIED_BY_TAG, tag="health")


class TestMcpPort:
    def test_drops_what_the_list_drops(self) -> None:
        from fluid_build.output_ports.mcp.drivers.base import EngineDriver

        dropped = EngineDriver._compute_restricted_columns(_expose(DENIED_BY_TAG))
        assert dropped == {"BUYER_EMAIL", "BUYER_NAME"}
        assert dropped == EngineDriver._compute_restricted_columns(_expose(DENIED_BY_LIST))

    @pytest.mark.parametrize(
        "entry",
        [
            pytest.param(UNKNOWN_TAG, id="tag-no-column-carries"),
            pytest.param(dict(DENIED_BY_TAG, tag="PII"), id="tag-not-a-word"),
            pytest.param(dict(TAGGED, tag="health"), id="a-mask-too"),
            pytest.param({"principal": "group:seasonal", "access": "deny"}, id="neither"),
            pytest.param("BUYER_EMAIL", id="not-a-mapping"),
        ],
    )
    def test_refuses_to_serve_an_expose_whose_restriction_cannot_be_read(self, entry: Any) -> None:
        from fluid_build.output_ports.mcp.drivers.base import EngineDriver

        with pytest.raises(ColumnSelectionError, match="not served"):
            EngineDriver._compute_restricted_columns(_expose(entry))


class TestProfiler:
    def test_labels_what_the_list_labels(self) -> None:
        from fluid_build.profiler.references import _labelled

        assert _labelled(_expose(DENIED_BY_TAG)) == _labelled(_expose(DENIED_BY_LIST))
        assert {"BUYER_EMAIL", "BUYER_NAME"} <= _labelled(_expose(DENIED_BY_TAG))

    def test_withholds_a_table_whose_restriction_cannot_be_read(self) -> None:
        from types import SimpleNamespace

        from fluid_build.profiler.references import _refusal

        plan = SimpleNamespace(skipped=[], columns=[SimpleNamespace(name="PLANT")])
        reaching = [SimpleNamespace(entity=False)]
        why, found = _refusal(_expose(UNKNOWN_TAG), plan, None, reaching, None)
        assert found is None
        assert why is not None and "columnRestrictions[0]" in why and "health" in why


class TestSchemaPolicyEngine:
    def _engine(self, *restrictions: Dict[str, Any]):
        from fluid_build.policy.schema_engine import SchemaBasedPolicyEngine

        contract = {
            "fluidVersion": "0.7.7",
            "kind": "DataProduct",
            "exposes": [_expose(*restrictions)],
        }
        engine = SchemaBasedPolicyEngine(contract)
        engine._enforce_access_control_policies()
        return engine.result

    def test_checks_what_the_list_checks(self) -> None:
        tagged, listed = self._engine(DENIED_BY_TAG), self._engine(DENIED_BY_LIST)
        assert (tagged.checks_passed, tagged.violations) == (
            listed.checks_passed,
            listed.violations,
        )
        assert tagged.checks_passed >= 2

    @pytest.mark.parametrize(
        "entry", [UNKNOWN_TAG, {"principal": "group:seasonal", "access": "deny"}, "BUYER_EMAIL"]
    )
    def test_a_restriction_that_cannot_be_read_is_an_error(self, entry: Any) -> None:
        from fluid_build.policy.schema_engine import PolicySeverity

        (violation,) = self._engine(DENIED_BY_LIST, entry).violations
        assert violation.severity == PolicySeverity.ERROR
        assert "columnRestrictions[1]" in violation.message


def _library() -> Dict[str, Any]:
    doc = yaml.safe_load(LIBRARY_PROFILE.read_text(encoding="utf-8"))
    for column in doc["exposes"][0]["contract"]["schema"]:
        if column["name"] in ("branch", "membership"):
            column["tags"] = ["location" if column["name"] == "branch" else "tier"]
    return doc


class TestProfileLint:
    def _errors(self, *restrictions: Any) -> List[Any]:
        from fluid_build.data_profile import lint_contract

        doc = _library()
        doc["exposes"][0]["policy"] = {
            "authz": {
                "readers": ["group:circulation-staff", "group:collection-planners"],
                "columnRestrictions": list(restrictions),
            }
        }
        return [f for f in lint_contract(doc) if f.severity == "error"]

    def test_refuses_what_the_list_refuses(self) -> None:
        planner = "group:collection-planners"
        tagged = self._errors({"principal": planner, "tag": "location", "access": "deny"})
        listed = self._errors({"principal": planner, "columns": ["branch"], "access": "deny"})
        assert [(f.pointer, f.message) for f in tagged] == [(f.pointer, f.message) for f in listed]
        assert "/exposes/1/profile/columns/2/name" in [f.pointer for f in tagged]

    @pytest.mark.parametrize(
        "entry",
        [
            {"principal": "group:collection-planners", "tag": "health", "access": "deny"},
            {"principal": "group:collection-planners", "access": "deny"},
            "branch",
        ],
    )
    def test_a_source_restriction_that_cannot_be_read_is_refused(self, entry: Any) -> None:
        (error,) = self._errors(entry)
        assert error.pointer == "/exposes/1/profile/source"
        assert "columnRestrictions[0]" in error.message


class TestSnowflakeVerify:
    def test_expects_what_the_list_expects(self) -> None:
        from fluid_build.cli._verify_snowflake_governance import (
            _restricted_columns,
            covered_entries,
        )

        assert _restricted_columns(_expose(TAGGED)) == _restricted_columns(_expose(LISTED))
        assert covered_entries(_expose(TAGGED)) == covered_entries(_expose(LISTED))
        (entry,) = covered_entries(_expose(TAGGED))
        assert entry == ("columnRestrictions", "columns BUYER_EMAIL, BUYER_NAME", ("SEASONAL",))

    def test_a_restriction_that_cannot_be_read_fails_the_masking_row(self) -> None:
        from fluid_build.cli._verify_snowflake_governance import covered_entries
        from tests.cli.test_verify_snowflake_governance import CONTRACT, FakeSnowflake, _dims

        contract = copy.deepcopy(CONTRACT)
        restriction = contract["exposes"][0]["policy"]["authz"]["columnRestrictions"][0]
        restriction.pop("columns")
        restriction["tag"] = "health"
        masking = _dims(FakeSnowflake(), contract)["masking_policies"]
        assert masking["status"] == "fail"
        assert "columnRestrictions[0]" in masking["message"] and masking["fix"]
        # The roles it covers are still named for the covered-role notice.
        first, _second = [
            e for e in covered_entries(contract["exposes"][0]) if e[0] != "rowFilters"
        ]
        assert first[1] == "policy.authz.columnRestrictions[0]"

    def test_a_tag_selector_passes_where_the_list_passes(self) -> None:
        from tests.cli.test_verify_snowflake_governance import CONTRACT, FakeSnowflake, _dims

        tagged = _tagged(CONTRACT)
        listed_dims, tagged_dims = _dims(FakeSnowflake(), CONTRACT), _dims(FakeSnowflake(), tagged)
        for row in ("masking_policies", "covered_roles", "grants", "row_access_policy"):
            assert tagged_dims.get(row) == listed_dims.get(row), row
        assert tagged_dims["masking_policies"]["status"] == "pass"


# -- the schema ------------------------------------------------------------------------------


class TestSchema:
    @pytest.fixture(scope="class")
    def manager(self):
        from fluid_build.schema_manager import FluidSchemaManager

        return FluidSchemaManager()

    def _errors(self, manager: Any, restriction: Dict[str, Any]) -> List[str]:
        doc = _library()
        doc["exposes"][0]["policy"] = {
            "authz": {"readers": ["group:circulation-staff"], "columnRestrictions": [restriction]}
        }
        return list(manager.validate_contract(doc, offline_only=True).errors)

    def test_a_tag_selector_is_valid(self, manager: Any) -> None:
        entry = {"principal": "group:planners", "tag": "location", "access": "deny"}
        assert self._errors(manager, entry) == []

    def test_columns_stay_valid(self, manager: Any) -> None:
        entry = {"principal": "group:planners", "columns": ["branch"], "access": "deny"}
        assert self._errors(manager, entry) == []

    @pytest.mark.parametrize(
        "entry",
        [
            {"principal": "group:planners", "tag": "location", "columns": ["branch"]},
            {"principal": "group:planners", "access": "deny"},
            {"principal": "group:planners", "tag": "Location", "access": "deny"},
            {"principal": "group:planners", "tag": "", "access": "deny"},
        ],
    )
    def test_both_neither_or_a_bad_word_is_invalid(self, manager: Any, entry: Any) -> None:
        assert self._errors(manager, copy.deepcopy(entry)) != []


class TestBindingsArtifact:
    """``bindings.json`` holds no schema: a tag selector is written with the columns it selects,
    so a reader of its ``columns`` (catalog publish, policy apply) sees what it covers."""

    def _restrictions(self, *entries: Any) -> List[Any]:
        from fluid_build.forge.core.artifact_fanout import _expose_level_policies

        (entry,) = _expose_level_policies(_contract(_expose(*entries)))
        return entry["authz"]["columnRestrictions"]

    def test_a_tag_is_written_with_the_columns_it_selects(self) -> None:
        (written,) = self._restrictions(TAGGED)
        assert written["tag"] == "pii"
        assert written["columns"] == ["BUYER_EMAIL", "BUYER_NAME"]
        assert {k: v for k, v in written.items() if k != "tag"} == {
            **{k: v for k, v in TAGGED.items() if k != "tag"},
            "columns": ["BUYER_EMAIL", "BUYER_NAME"],
        }

    def test_a_listed_restriction_is_written_as_it_is(self) -> None:
        assert self._restrictions(LISTED) == [LISTED]

    @pytest.mark.parametrize("entry", [UNKNOWN_TAG, {"principal": "group:seasonal"}, "PLANT"])
    def test_a_restriction_that_cannot_be_read_stops_the_step(self, entry: Any) -> None:
        from fluid_build.forge.core.artifact_fanout import FanoutError

        with pytest.raises(
            FanoutError, match=r"exposes\[orders\]\.policy\.authz\.columnRestrictions\[1\]"
        ) as caught:
            self._restrictions(LISTED, entry)
        assert caught.value.key == "policies"


class TestNestedFields:
    """A restriction covers whole top-level columns: a tag that a nested field carries while its
    top-level column does not is refused, never read as covering only the tagged siblings."""

    def _expose(self, *nested: Dict[str, Any]) -> Dict[str, Any]:
        expose = _expose(TAGGED)
        expose["contract"]["schema"].extend(nested)
        return expose

    STRUCT = {
        "name": "BUYER",
        "type": "struct",
        "fields": [{"name": "postcode", "type": "string", "tags": ["pii"]}],
    }
    ARRAY = {
        "name": "DELIVERIES",
        "type": "array",
        "element": {
            "type": "struct",
            "fields": [{"name": "address", "type": "string", "tags": ["pii"]}],
        },
    }
    MAP = {
        "name": "NOTES",
        "type": "map",
        "key": {"type": "string"},
        "value": {
            "type": "struct",
            "fields": [{"name": "phone", "type": "string", "tags": ["pii"]}],
        },
    }

    @pytest.mark.parametrize(
        ("nested", "path"),
        [
            pytest.param(STRUCT, "BUYER.postcode", id="struct"),
            pytest.param(ARRAY, "DELIVERIES[element].address", id="array"),
            pytest.param(MAP, "NOTES[value].phone", id="map"),
        ],
    )
    def test_a_tag_only_a_nested_field_carries_is_refused(
        self, nested: Dict[str, Any], path: str
    ) -> None:
        expose = self._expose(copy.deepcopy(nested))
        with pytest.raises(ColumnSelectionError, match=re.escape(repr(path))):
            selected_columns(expose, TAGGED)
        with pytest.raises(UnsupportedBindingError, match=re.escape(repr(path))):
            restrictions_for(expose)

    def test_a_nested_field_whose_top_level_column_is_tagged_is_covered(self) -> None:
        struct = copy.deepcopy(self.STRUCT)
        struct["tags"] = ["pii"]
        expose = self._expose(struct)
        assert selected_columns(expose, TAGGED) == ("BUYER_EMAIL", "BUYER_NAME", "BUYER")

    def test_nested_tags_that_cannot_be_read_are_refused(self) -> None:
        struct = copy.deepcopy(self.STRUCT)
        struct["fields"][0]["tags"] = "pii"
        with pytest.raises(ColumnSelectionError, match="BUYER.postcode"):
            selected_columns(self._expose(struct), TAGGED)

    def test_the_mcp_port_does_not_serve_it(self) -> None:
        from fluid_build.output_ports.mcp.drivers.base import EngineDriver

        expose = _expose(DENIED_BY_TAG)
        expose["contract"]["schema"].append(copy.deepcopy(self.STRUCT))
        with pytest.raises(ColumnSelectionError, match="not served"):
            EngineDriver._compute_restricted_columns(expose)

    def test_a_deep_schema_is_walked_without_recursion(self) -> None:
        deepest: Dict[str, Any] = {"name": "leaf", "type": "string", "tags": ["pii"]}
        for depth in range(3000):
            deepest = {"name": f"n{depth}", "type": "struct", "fields": [deepest]}
        with pytest.raises(ColumnSelectionError, match="nested field"):
            selected_columns(self._expose(deepest), TAGGED)
