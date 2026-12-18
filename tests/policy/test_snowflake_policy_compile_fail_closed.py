# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid policy compile`` on Snowflake: verbs map to the privileges Snowflake needs or are
refused, every dropped grant is explained, and an empty grant scope reads as written."""

from __future__ import annotations

import argparse
import logging
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

from fluid_build.cli import policy_compile
from fluid_build.cli._common import CLIError
from fluid_build.policy.compiler import (
    SnowflakePermissionError,
    compile_policy,
    snowflake_table_privileges,
)

pytestmark = pytest.mark.unit


def _expose(expose_id: str, binding: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "exposeId": expose_id,
        "kind": "table",
        "binding": binding,
        "contract": {"schema": [{"name": "book_id", "type": "integer", "required": True}]},
    }


def _loans() -> Dict[str, Any]:
    return _expose(
        "loans",
        {
            "platform": "snowflake",
            "format": "snowflake_table",
            "location": {"database": "SHELF_DB", "schema": "LENDING", "table": "LOANS"},
        },
    )


def _contract(grants: List[Dict[str, Any]], *exposes: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.lending.loans_v1",
        "name": "Library Loans",
        "metadata": {"owner": {"team": "library-platform"}},
        "accessPolicy": {"grants": grants},
        "exposes": list(exposes) or [_loans()],
    }


class TestTheVerbMap:
    @pytest.mark.parametrize(
        ("permissions", "privileges"),
        [
            (["read"], ["SELECT"]),
            (["select", "query"], ["SELECT"]),
            (["insert"], ["INSERT"]),
            (["update"], ["UPDATE", "SELECT"]),
            (["delete"], ["DELETE", "SELECT"]),
            (["write"], ["INSERT", "UPDATE", "DELETE", "SELECT"]),
            (["read", "insert", "update"], ["INSERT", "UPDATE", "SELECT"]),
        ],
    )
    def test_each_verb_gives_what_snowflake_needs(self, permissions, privileges) -> None:
        assert snowflake_table_privileges(permissions) == privileges

    @pytest.mark.parametrize(
        "permissions", [["bogus"], ["read", "admin"], ["manage"], ["create"], [], None]
    )
    def test_a_verb_with_no_table_privilege_is_refused(self, permissions) -> None:
        with pytest.raises(SnowflakePermissionError):
            snowflake_table_privileges(permissions)

    def test_compile_names_the_grant_and_the_verb(self) -> None:
        contract = _contract([{"principal": "role:LIBRARIAN", "permissions": ["read", "bogus"]}])
        with pytest.raises(SnowflakePermissionError) as caught:
            compile_policy(contract)
        message = str(caught.value)
        assert "accessPolicy.grants[0]" in message
        assert "'bogus'" in message
        assert "loans" in message

    def test_a_grant_with_no_permissions_is_refused_not_read(self) -> None:
        with pytest.raises(SnowflakePermissionError, match="names no permission"):
            compile_policy(_contract([{"principal": "role:LIBRARIAN"}]))

    def test_other_clouds_are_unchanged(self) -> None:
        gcs = _expose(
            "shelf",
            {"platform": "gcp", "format": "gcs_file", "location": {"bucket": "library-shelf"}},
        )
        bindings, _ = compile_policy(
            _contract([{"principal": "group:readers@library.test", "permissions": ["read"]}], gcs)
        )
        assert [b["provider"] for b in bindings] == ["gcp"]


class TestTheCommand:
    def test_policy_compile_exits_non_zero_and_writes_nothing(self, tmp_path: Path) -> None:
        path = tmp_path / "contract.fluid.yaml"
        doc = _contract([{"principal": "role:LIBRARIAN", "permissions": ["bogus"]}])
        path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
        out = tmp_path / "o" / "bindings.json"
        args = argparse.Namespace(contract=str(path), out=str(out))
        with pytest.raises(CLIError) as caught:
            policy_compile.run(args, logging.getLogger("test.snowflake.verbs"))
        assert caught.value.exit_code == 1
        assert "'bogus'" in str(caught.value.context)
        assert not out.exists()


class TestDroppedGrantsAreExplained:
    def test_a_table_with_no_database_beside_one_that_compiles(self) -> None:
        members = _expose(
            "members",
            {
                "platform": "snowflake",
                "format": "snowflake_table",
                "location": {"schema": "LENDING", "table": "MEMBERS"},
            },
        )
        bindings, warnings = compile_policy(
            _contract([{"principal": "role:LIBRARIAN", "permissions": ["read"]}], _loans(), members)
        )
        assert [b["table"] for b in bindings] == ["LOANS"]
        (warning,) = [w for w in warnings if "members" in w]
        assert "location.database" in warning
        assert "role:LIBRARIAN" in warning

    def test_a_snowflake_managed_iceberg_table_bound_to_aws_says_no_bucket_grant(self) -> None:
        shelf = _expose(
            "shelf",
            {
                "platform": "aws",
                "format": "iceberg",
                "location": {
                    "catalog": "snowflake",
                    "database": "shelf_db",
                    "table": "shelf",
                    "bucket": "library-shelf",
                },
            },
        )
        bindings, warnings = compile_policy(
            _contract([{"principal": "role:LIBRARIAN", "permissions": ["read"]}], shelf)
        )
        assert bindings == []
        (warning,) = [w for w in warnings if "shelf" in w and "Snowflake" in w]
        assert "bucket" in warning


class TestAnEmptyScope:
    """``resources: []`` names no expose; the text ``"[]"`` is a resource nobody can read.
    Both cover nothing, but they are reported as what they are. The grant-scope reading
    itself stays as it is: other tools compare theirs with it."""

    def _grant(self, resources: List[str]):
        from fluid_build.iac.access import normalize_access_grants

        contract = _contract(
            [{"principal": "role:LIBRARIAN", "permissions": ["read"], "resources": resources}]
        )
        (grant,) = normalize_access_grants(contract)
        return grant

    def test_the_scope_reading_is_unchanged(self) -> None:
        from fluid_build.providers._access_grants import grant_resources, parse_grant_scope

        assert grant_resources([]) == ("[]",)
        assert parse_grant_scope(grant_resources([])).unevaluable == ("[]",)

    def test_impact_shows_an_empty_list_as_one(self) -> None:
        from fluid_build.api.impact import _grant_dict

        assert _grant_dict(self._grant([]), 2)["resources"] == []
        assert _grant_dict(self._grant(["[]"]), 2)["resources"] == ["[]"]

    def test_lakekeeper_says_empty_only_for_an_empty_list(self) -> None:
        from fluid_build.policy.lakekeeper import _unevaluable_scope_warning

        assert "empty resources list" in _unevaluable_scope_warning("role:X", self._grant([]))
        literal = _unevaluable_scope_warning("role:X", self._grant(["[]"]))
        assert "empty resources list" not in literal
        assert "'[]'" in literal


class TestWhatARefusalShows:
    def test_a_value_that_is_no_permission_word_is_described_not_shown(self) -> None:
        dsn = "postgres://shelver:s3cret@db.library.test/loans"  # pragma: allowlist secret
        with pytest.raises(SnowflakePermissionError) as caught:
            snowflake_table_privileges(["read", dsn, {"dsn": dsn}])
        assert "s3cret" not in str(caught.value)
        assert "not a permission word" in str(caught.value)

    def test_policy_compile_reports_the_refusal_before_a_type_error_elsewhere(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "contract.fluid.yaml"
        doc = _contract([{"principal": "role:LIBRARIAN", "permissions": ["admin"]}])
        doc["accessPolicy"]["grants"].append("role:VISITOR")
        path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
        args = argparse.Namespace(contract=str(path), out=str(tmp_path / "bindings.json"))
        with pytest.raises(CLIError) as caught:
            policy_compile.run(args, logging.getLogger("test.snowflake.verbs"))
        error = str(caught.value.context["error"])
        assert "'admin'" in error
        assert "not of type" not in error


class TestAnExposeWithNoDatabase:
    """A Snowflake expose with no ``location.database`` compiles no grant and says so; a
    permission no privilege expresses is refused there as everywhere, and the warning shows
    the privileges, never the values as written."""

    def _contract(self, *permissions: Any) -> Dict[str, Any]:
        loans = _loans()
        loans["binding"]["location"].pop("database")
        return _contract([{"principal": "role:LIBRARIAN", "permissions": list(permissions)}], loans)

    def test_the_warning_names_the_privileges(self) -> None:
        _bindings, warnings = compile_policy(self._contract("read", "update"))
        (warning,) = [w for w in warnings if "names no binding.location.database" in w]
        assert "(UPDATE, SELECT)" in warning

    def test_a_permission_with_no_privilege_is_refused_not_warned(self) -> None:
        with pytest.raises(SnowflakePermissionError):
            compile_policy(self._contract("admin"))

    def test_a_value_as_written_never_reaches_the_warning(self) -> None:
        dsn = "postgres://shelf:" + "HUSH" + "@db.library.test/loans"
        with pytest.raises(SnowflakePermissionError) as caught:
            compile_policy(self._contract(dsn))
        assert "HUSH" not in str(caught.value)
