# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""An ``accessPolicy`` grant with ``conditions`` is not written without them.

The GCP emitter and Lakekeeper cannot hold the conditions of a grant. GCP refuses the grant, as
Snowflake and Databricks do; ``fluid policy compile`` compiles no binding for it.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

from fluid_build.cli import main
from fluid_build.cli._apply_opentofu_engine import emit_module
from fluid_build.cli._common import CLIError
from fluid_build.iac import get_iac_plugin
from fluid_build.iac.access import normalize_access_grants
from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.iac.governance_validation import validate_governance
from fluid_build.policy.compiler import compile_policy

pytestmark = pytest.mark.unit

READERS = "group:readers@library.example.com"
OFFICE = {"ipRange": "203.0.113.0/24"}
KIND = "gcp-grant-conditions-unmapped"


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FLUID_PROVIDER", raising=False)
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "library-prod")
    monkeypatch.setenv("NO_GCE_CHECK", "true")


def _grant(**extra: Any) -> Dict[str, Any]:
    return {"principal": READERS, "permissions": ["read"], **extra}


def _only(expose: str) -> List[str]:
    return [f"$.exposes[?(@.exposeId=='{expose}')]"]


def _table(name: str) -> Dict[str, Any]:
    location = {"project": "library-prod", "dataset": "library", "table": name, "region": "EU"}
    return _expose(name, {"platform": "gcp", "format": "bigquery_table", "location": location})


def _bucket(name: str) -> Dict[str, Any]:
    location = {"bucket": "library-shelves", "path": f"{name}/", "region": "EU"}
    return _expose(name, {"platform": "gcp", "format": "gcs_file", "location": location})


def _expose(name: str, binding: Dict[str, Any]) -> Dict[str, Any]:
    schema = {"schema": [{"name": "loan_id", "type": "string"}]}
    return {"exposeId": name, "kind": "table", "binding": binding, "contract": schema}


def _contract(*grants: Dict[str, Any], exposes: Any = None) -> Dict[str, Any]:
    owner = {"team": "library", "email": "team@library.example.com"}
    return {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "silver.library.loans_v1",
        "name": "Library loans",
        "description": "Loans of a library",
        "domain": "library",
        "metadata": {"layer": "Silver", "owner": owner},
        "accessPolicy": {"grants": list(grants)},
        "exposes": exposes or [_table("loans")],
    }


def _emit(contract: Dict[str, Any]) -> Dict[str, Any]:
    return get_iac_plugin("gcp").emit(contract, [])


def _members(resources: Dict[str, Any]) -> List[str]:
    return sorted(kind for kind in resources if kind.endswith("_iam_member"))


class TestGcp:
    @pytest.mark.parametrize("expose", [_table("loans"), _bucket("loans")], ids=["table", "bucket"])
    def test_a_grant_with_conditions_is_refused(self, expose):
        contract = _contract(_grant(conditions=OFFICE), exposes=[expose])
        with pytest.raises(UnsupportedBindingError) as refused:
            _emit(contract)
        assert refused.value.kind == KIND
        assert READERS in str(refused.value) and "'loans'" in str(refused.value)
        assert "203.0.113.0" not in str(refused.value)
        (error,) = [e for e in validate_governance(contract)[0] if "has conditions" in e]
        assert READERS in error

    @pytest.mark.parametrize("none", [{}, None])
    def test_no_conditions_is_the_module_as_before(self, none):
        plain = _emit(_contract(_grant()))
        assert _members(plain) == ["google_bigquery_dataset_iam_member"]
        assert _emit(_contract(_grant(conditions=none))) == plain

    @pytest.mark.parametrize("odd", [[OFFICE], "office hours", 1, False, []])
    def test_conditions_that_cannot_be_read_are_conditions(self, odd):
        with pytest.raises(UnsupportedBindingError) as refused:
            _emit(_contract(_grant(conditions=odd)))
        assert refused.value.kind == KIND

    @pytest.mark.parametrize("first", [True, False])
    def test_the_same_grant_without_conditions_does_not_hide_it(self, first):
        grants = [_grant(conditions=OFFICE), _grant()]
        with pytest.raises(UnsupportedBindingError) as refused:
            _emit(_contract(*(grants if first else reversed(grants))))
        assert refused.value.kind == KIND
        assert len(normalize_access_grants(_contract(*grants))) == 2

    def test_a_grant_for_another_platforms_expose_is_left_to_it(self):
        location = {"account": "library", "database": "LIBRARY", "schema": "S", "table": "FINES"}
        binding = {"platform": "snowflake", "format": "snowflake_table", "location": location}
        exposes = [_table("loans"), _expose("fines", binding)]
        scoped = _grant(conditions=OFFICE, resources=_only("fines"))
        contract = _contract(_grant(resources=_only("loans")), scoped, exposes=exposes)
        assert _members(_emit(contract))
        assert not [e for e in validate_governance(contract)[0] if "the GCP emitter" in e]

    def test_a_principal_with_no_identity_there_is_given_nothing(self):
        nobody, other = _table("loans"), _table("fines")
        nobody["binding"]["principals"] = {READERS: []}
        grant = _grant(conditions=OFFICE)
        assert _members(_emit(_contract(grant, exposes=[nobody]))) == []
        with pytest.raises(UnsupportedBindingError, match="on 'fines' the access") as refused:
            _emit(_contract(grant, exposes=[nobody, other]))
        assert refused.value.kind == KIND

    def test_apply_refuses_it_before_a_module_exists(self):
        """Every apply builds its module here, one of a saved plan too."""
        contract = _contract(_grant(conditions=OFFICE))
        with pytest.raises(CLIError) as refused:
            emit_module(get_iac_plugin("gcp"), contract, None, logging.getLogger("t"))
        assert refused.value.context["kind"] == KIND

    def test_an_aws_contract_is_not_judged_by_it(self):
        location = {"bucket": "library-shelves", "path": "loans/", "database": "l", "table": "t"}
        binding = {"platform": "aws", "format": "iceberg", "location": location}
        contract = _contract(_grant(conditions=OFFICE), exposes=[_expose("loans", binding)])
        assert not [e for e in validate_governance(contract)[0] if "has conditions" in e]

    def test_every_command_refuses_it(self, tmp_path, capsys, monkeypatch):
        monkeypatch.chdir(tmp_path)
        path = tmp_path / "contract.fluid.yaml"
        path.write_text(yaml.safe_dump(_contract(_grant(conditions=OFFICE))), encoding="utf-8")
        for command in (
            ["validate", str(path)],
            ["plan", str(path), "--out", str(tmp_path / "plan.json")],
            ["generate", "iac", str(path), "--out", str(tmp_path / "out")],
        ):
            assert main(command) == 1, command
            shown = capsys.readouterr()
            assert "has conditions" in " ".join((shown.out + shown.err).split()), command
        assert not (tmp_path / "plan.json").exists()
        assert not (tmp_path / "out" / "main.tf.json").exists()


class TestPolicyCompile:
    def test_a_grant_with_conditions_gets_no_binding(self):
        other = "group:desk@library.example.com"
        contract = _contract(_grant(conditions=OFFICE), {**_grant(), "principal": other})
        bindings, warnings = compile_policy(contract)
        assert bindings == []  # apply refuses the contract, so the other grant is not deployed
        assert [w for w in warnings if "has conditions" in w and READERS in w]
        assert [w for w in warnings if "none of its access is deployed" in w]
        assert "203.0.113.0" not in json.dumps(warnings)

    def _shelf(self, name: str) -> Dict[str, Any]:
        location = {
            "catalog": "lakekeeper",
            "uri": "https://lakekeeper.library.test/catalog",
            "warehouse": "library",
            "database": "curated",
            "table": name,
        }
        return _expose(name, {"platform": "local", "format": "iceberg", "location": location})

    def test_a_lakekeeper_table_it_covers_is_left_alone(self):
        """policy-apply revokes what a table's bindings do not name, so the other grant of the
        table gets no binding either. Another table keeps its own."""
        desk = {**_grant(), "principal": "group:desk"}
        limited = _grant(conditions=OFFICE, resources=_only("loans"))
        contract = _contract(desk, limited, exposes=[self._shelf("loans"), self._shelf("fines")])
        bindings, warnings = compile_policy(contract)
        assert {(b["exposeId"], b["principal"]) for b in bindings} == {("fines", "group:desk")}
        (warning,) = [w for w in warnings if w.startswith("Lakekeeper expose 'loans'")]
        assert READERS in warning and "leaves the table's grants as they are" in warning

    def test_a_principal_with_no_identity_in_lakekeeper_does_not_hold_the_table(self):
        shelf = self._shelf("loans")
        shelf["binding"]["principals"] = {READERS: [], "group:desk": "group:desk"}
        desk = {**_grant(), "principal": "group:desk"}
        bindings, _ = compile_policy(_contract(desk, _grant(conditions=OFFICE), exposes=[shelf]))
        assert [b["principal"] for b in bindings] == ["group:desk"]

    def test_a_table_named_by_two_exposes_is_left_alone(self):
        limited = _grant(conditions=OFFICE, resources=_only("loans"))
        twin = {**self._shelf("loans"), "exposeId": "loans_again"}
        contract = _contract(_grant(), limited, exposes=[self._shelf("loans"), twin])
        assert compile_policy(contract)[0] == []


def test_the_file_is_written_as_before_without_conditions(tmp_path: Path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(_contract(_grant())), encoding="utf-8")
    assert main(["generate", "iac", str(path), "--out", str(tmp_path / "out")]) == 0
    module = json.loads((tmp_path / "out" / "main.tf.json").read_text(encoding="utf-8"))
    assert _members(module["resource"]) == ["google_bigquery_dataset_iam_member"]
