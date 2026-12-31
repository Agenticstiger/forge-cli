# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""No access past a rule on rows or columns, on the two ways ``fluid apply`` does not cover.

``fluid policy compile`` refuses a Lakekeeper grant past a rule, because ``policy apply`` writes
it. A binding that nothing writes is left out from FLUID 0.8.0, with a warning. ``fluid mcp
output-port serve`` serves no expose with a ``rowLevelPolicy``, which it does not apply.
"""

from __future__ import annotations

import argparse
import json
import logging

import pytest

from fluid_build import _mcp_compat
from fluid_build.cli import mcp_output_port, policy_compile
from fluid_build.cli._common import CLIError
from fluid_build.forge.core import artifact_fanout
from fluid_build.forge.core.artifact_validators import validate_bindings_json
from fluid_build.policy import unkept_rules
from fluid_build.policy.compiler import compile_policy
from fluid_build.policy.unkept_rules import (
    UnkeptRuleError,
    declared_rules,
    served_beside_a_rule,
    served_refusal,
)

READER = "group:analysts@example.com"
ROLE = "arn:aws:iam::123456789012:role/analysts"
PREVIEW = "0.8.0-preview.1"
#: A grant on the expose ``open`` alone.
ON_OPEN = "$.exposes[?(@.exposeId=='open')]"

RULES = {
    "rowLevelPolicy": {"privacy": {"rowLevelPolicy": {"expression": "region = 'CH'"}}},
    "rowFilters": {"authz": {"rowFilters": [{"principal": READER, "where": "region = 'CH'"}]}},
    "columnRestrictions": {
        "authz": {
            "columnRestrictions": [{"principal": READER, "columns": ["email"], "access": "deny"}]
        }
    },
}

_S3 = {"database": "shop", "table": "orders", "bucket": "garden-shop-data", "region": "eu-west-1"}
_SF = {"database": "SHOP", "schema": "PUBLIC", "table": "ORDERS"}

LAKE_FORMATION = {
    "platform": "aws",
    "format": "parquet",
    "location": _S3,
    "principals": {READER: ROLE},
    "governance": {"lakeFormation": {"grants": [{"principal": ROLE, "permissions": ["SELECT"]}]}},
}
SNOWFLAKE_VIEW = {
    "platform": "snowflake",
    "format": "snowflake_view",
    "location": _SF,
    "principals": {READER: "ANALYSTS"},
}
LAKEKEEPER = {
    "platform": "aws",
    "format": "iceberg",
    "location": {
        **_S3,
        "catalog": "lakekeeper",
        "uri": "http://127.0.0.1:1/catalog",
        "warehouse": "shop",
    },
}
#: Bindings nothing writes, which would give access past each rule.
DESCRIPTIVE = {"aws with Lake Formation": LAKE_FORMATION, "snowflake view": SNOWFLAKE_VIEW}


def _expose(binding, rule, expose_id="orders"):
    return {
        "exposeId": expose_id,
        "kind": "table",
        "binding": binding,
        "policy": RULES[rule] if rule else {},
        "contract": {
            "schema": [
                {"name": "order_id", "type": "string"},
                {"name": "email", "type": "string"},
                {"name": "region", "type": "string"},
            ]
        },
    }


def _contract(*exposes, version=PREVIEW):
    return {
        "fluidVersion": version,
        "kind": "DataProduct",
        "id": "gold.garden_shop_orders",
        "name": "Garden shop orders",
        "exposes": list(exposes),
        "accessPolicy": {"grants": [{"principal": READER, "permissions": ["read"]}]},
    }


class TestABindingNothingWritesIsLeftOut:
    @pytest.mark.parametrize("rule", sorted(RULES))
    @pytest.mark.parametrize("target", sorted(DESCRIPTIVE))
    def test_one_warning_names_the_reader_the_expose_and_the_rule(self, target, rule):
        bindings, warnings = compile_policy(_contract(_expose(DESCRIPTIVE[target], rule)))
        assert bindings == []
        (warning,) = [w for w in warnings if w.startswith("No binding was written")]
        for said in (READER, "'orders'", rule, "fluid apply gives the access"):
            assert said in warning
        assert any(w.startswith("Every binding was left out") for w in warnings)

    def test_the_other_exposes_keep_theirs(self):
        other = _expose(
            {**LAKE_FORMATION, "location": {**_S3, "table": "stock"}}, None, expose_id="stock"
        )
        contract = _contract(_expose(LAKE_FORMATION, "rowFilters"), other)
        bindings, warnings = compile_policy(contract)
        assert {b["table"] for b in bindings if b["resource_type"] == "glue.table"} == {"stock"}
        assert not any(w.startswith("Every binding") for w in warnings)

    def test_a_rule_on_another_expose_of_the_table_counts(self):
        """The IAM statement for the second expose reads the first one's rows."""
        contract = _contract(
            _expose(LAKE_FORMATION, "rowFilters", expose_id="ruled"),
            _expose(LAKE_FORMATION, None, expose_id="open"),
        )
        contract["accessPolicy"]["grants"][0]["resources"] = [ON_OPEN]
        bindings, warnings = compile_policy(contract)
        assert bindings == []
        (warning,) = [w for w in warnings if w.startswith("No binding was written")]
        assert "'open': expose 'ruled', on the same table, declares policy.authz.rowFilters" in (
            warning
        )

    @pytest.mark.parametrize("version", ["0.8.0", "0.8.0-preview.2"])
    def test_later_versions_too(self, version):
        contract = _contract(_expose(LAKE_FORMATION, "rowFilters"), version=version)
        assert compile_policy(contract)[0] == []

    @pytest.mark.parametrize("rule", sorted(RULES))
    @pytest.mark.parametrize("target", sorted(DESCRIPTIVE))
    def test_an_earlier_version_as_before(self, target, rule):
        contract = _contract(_expose(DESCRIPTIVE[target], rule), version="0.7.6")
        assert compile_policy(contract)[0]

    @pytest.mark.parametrize("rule", ["rowFilters", "columnRestrictions"])
    def test_a_snowflake_table_apply_protects_keeps_its_grant(self, rule):
        binding = {**SNOWFLAKE_VIEW, "format": "snowflake_table"}
        bindings, _warnings = compile_policy(_contract(_expose(binding, rule)))
        assert [b["provider"] for b in bindings] == ["snowflake"]

    def test_compile_exits_0_and_the_file_passes_its_check(self, tmp_path, monkeypatch):
        contract = _contract(_expose(LAKE_FORMATION, "rowFilters"))
        monkeypatch.setattr(policy_compile, "load_contract_with_overlay", lambda *_a: contract)
        out = tmp_path / "bindings.json"
        args = argparse.Namespace(contract="c.yaml", env=None, out=str(out))
        assert policy_compile.run(args, logging.getLogger("test")) == 0
        assert json.loads(out.read_text())["bindings"] == []
        assert validate_bindings_json("policy/bindings.json", out.read_bytes()) == []


class TestALakekeeperGrantIsRefused:
    @pytest.mark.parametrize("version", ["0.7.6", PREVIEW])
    @pytest.mark.parametrize("rule", sorted(RULES))
    def test_in_every_version(self, rule, version):
        with pytest.raises(UnkeptRuleError, match=rule):
            compile_policy(_contract(_expose(LAKEKEEPER, rule), version=version))

    def test_without_a_rule_it_is_compiled(self):
        bindings, _warnings = compile_policy(_contract(_expose(LAKEKEEPER, None), version="0.7.6"))
        assert "lakekeeper" in {b["provider"] for b in bindings}

    @pytest.mark.parametrize("rule", sorted(RULES))
    def test_a_grant_on_another_expose_of_the_table_is_refused(self, rule):
        """Lakekeeper grants the table: it knows nothing of the expose the grant came through."""
        contract = _contract(
            _expose(LAKEKEEPER, rule, expose_id="ruled"),
            _expose(LAKEKEEPER, None, expose_id="open"),
            version="0.7.6",
        )
        contract["accessPolicy"]["grants"][0]["resources"] = [ON_OPEN]
        with pytest.raises(UnkeptRuleError, match=rf"exposes\[ruled\] declares .*{rule}"):
            compile_policy(contract)

    def test_a_rule_on_another_table_refuses_nothing(self):
        stock = {**LAKEKEEPER, "location": {**LAKEKEEPER["location"], "table": "stock"}}
        elsewhere = {**LAKEKEEPER, "location": {**LAKEKEEPER["location"], "warehouse": "other"}}
        for binding in (stock, elsewhere):
            contract = _contract(
                _expose(LAKEKEEPER, "rowFilters", expose_id="ruled"),
                _expose(binding, None, expose_id="open"),
                version="0.7.6",
            )
            contract["accessPolicy"]["grants"][0]["resources"] = [ON_OPEN]
            bindings, _warnings = compile_policy(contract)
            assert {b["exposeId"] for b in bindings if b["provider"] == "lakekeeper"} == {"open"}

    def test_the_rule_of_an_id_used_twice_is_not_lost(self):
        contract = _contract(
            _expose(LAKEKEEPER, "rowFilters"), _expose(LAKEKEEPER, None), version="0.7.6"
        )
        with pytest.raises(UnkeptRuleError, match="rowFilters"):
            compile_policy(contract)

    def test_policy_compile_writes_no_file(self, tmp_path, monkeypatch):
        contract = _contract(_expose(LAKEKEEPER, "rowFilters"), version="0.7.6")
        monkeypatch.setattr(policy_compile, "load_contract_with_overlay", lambda *_a: contract)
        args = argparse.Namespace(contract="c.yaml", env=None, out=str(tmp_path / "bindings.json"))
        with pytest.raises(CLIError) as refused:
            policy_compile.run(args, logging.getLogger("test"))
        assert refused.value.event == "policy_compile_refused"
        assert not (tmp_path / "bindings.json").exists()

    def test_generate_artifacts_refuses_in_its_checks(self, tmp_path, monkeypatch):
        contract = _contract(_expose(LAKEKEEPER, "rowFilters"), version="0.7.6")
        monkeypatch.setattr(artifact_fanout, "_load_contract", lambda _path: contract)
        with pytest.raises(artifact_fanout.FanoutError, match="rowFilters"):
            artifact_fanout._refuse_unkept_rules(tmp_path / "contract.fluid.yaml")


class TestTheGateway:
    """``fluid mcp output-port serve`` gives rows to its callers, so it grants access too."""

    @pytest.mark.parametrize("version", ["0.7.6", PREVIEW])
    def test_a_row_level_policy_serves_nothing(self, version):
        contract = _contract(_expose(SNOWFLAKE_VIEW, "rowLevelPolicy"), version=version)
        assert "nothing is served" in served_refusal(contract, contract["exposes"][0])

    def test_one_line_holds_it_for_the_preview_and_later(self, monkeypatch):
        monkeypatch.setattr(unkept_rules, "SERVED_SINCE", unkept_rules.SINCE)
        earlier = _contract(_expose(SNOWFLAKE_VIEW, "rowLevelPolicy"), version="0.7.6")
        assert served_refusal(earlier, earlier["exposes"][0]) is None
        later = _contract(_expose(SNOWFLAKE_VIEW, "rowLevelPolicy"))
        assert served_refusal(later, later["exposes"][0])

    @pytest.mark.parametrize("rule", ["rowFilters", "columnRestrictions"])
    def test_the_rules_it_applies_are_served(self, rule):
        contract = _contract(_expose(SNOWFLAKE_VIEW, rule))
        assert served_refusal(contract, contract["exposes"][0]) is None

    def test_masking_is_not_one_of_these_rules(self):
        exposure = {"policy": {"privacy": {"masking": [{"column": "email", "strategy": "hash"}]}}}
        assert declared_rules(exposure) == []

    def test_the_command_does_not_start(self, tmp_path, monkeypatch, capsys):
        contract = _contract(_expose(SNOWFLAKE_VIEW, "rowLevelPolicy"), version="0.7.6")
        monkeypatch.setattr(_mcp_compat, "require_sdk", lambda *_a: None)
        monkeypatch.setattr(mcp_output_port, "_resolve_contract_path", lambda _args: tmp_path)
        monkeypatch.setattr(
            mcp_output_port, "load_contract_with_overlay", lambda *_a, **_k: contract
        )
        monkeypatch.setattr(mcp_output_port, "_contract_refusal", lambda *_a, **_k: None)
        args = argparse.Namespace(env=None, transport="stdio", expose_id="orders", consumer=None)
        assert mcp_output_port._run_serve(args, logging.getLogger("test")) == 1
        assert "nothing is served" in capsys.readouterr().err

    @pytest.mark.parametrize("rule", ["rowLevelPolicy", "rowFilters"])
    def test_a_port_beside_a_rule_is_served_with_a_warning(
        self, rule, tmp_path, monkeypatch, capsys
    ):
        contract = _contract(
            _expose(SNOWFLAKE_VIEW, rule, expose_id="ruled"),
            _expose(SNOWFLAKE_VIEW, None, expose_id="open"),
            version="0.7.6",
        )

        class Served(Exception):
            pass

        def serve(*_args, **_kwargs):
            raise Served

        monkeypatch.setattr(_mcp_compat, "require_sdk", lambda *_a: None)
        monkeypatch.setattr(mcp_output_port, "_resolve_contract_path", lambda _args: tmp_path)
        monkeypatch.setattr(
            mcp_output_port, "load_contract_with_overlay", lambda *_a, **_k: contract
        )
        monkeypatch.setattr(mcp_output_port, "_contract_refusal", lambda *_a, **_k: None)
        monkeypatch.setattr(mcp_output_port, "_build_policy", serve)
        args = argparse.Namespace(env=None, transport="stdio", expose_id="open", consumer=None)
        with pytest.raises(Served):
            mcp_output_port._run_serve(args, logging.getLogger("test"))
        said = " ".join(capsys.readouterr().err.split())
        assert "warning: exposes[ruled] and exposes[open] name one table." in said
        assert rule in said and "every caller of this port reads every row" in said

    @pytest.mark.parametrize(
        ("first", "second", "table"),
        [
            ("columnRestrictions", None, "ORDERS"),  # said by the check of the columns
            ("rowFilters", "rowFilters", "ORDERS"),
            ("rowFilters", None, "STOCK"),
        ],
    )
    def test_nothing_is_said_of_a_port_that_limits_rows_or_reads_another_table(
        self, first, second, table
    ):
        binding = {**SNOWFLAKE_VIEW, "location": {**_SF, "table": table}}
        contract = _contract(
            _expose(SNOWFLAKE_VIEW, first, expose_id="one"),
            _expose(binding, second, expose_id="two"),
        )
        assert served_beside_a_rule(contract, contract["exposes"][1]) is None
