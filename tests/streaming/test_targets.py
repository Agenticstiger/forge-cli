# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The compiler's target seam: the operator's bytes stay what they were."""

import copy

import pytest

from fluid_build.streaming import compiler
from fluid_build.streaming.compiler import (
    _TARGETS,
    OperatorTarget,
    compile_contract,
    config_schema,
    managed_config,
    target_for,
)

#: The digest of examples/flink-iceberg before the compiler was split into a neutral half
#: and a target. A digest names the ConfigMap, so a change here redeploys every job.
EXAMPLE_OPERATOR_DIGEST = (
    "2760a0773de8c4efe5fa50cfad792eaf77fcfae74586947187d84a038a346eed"  # pragma: allowlist secret
)


def test_the_example_keeps_its_operator_digest_and_plan_action(contract):
    (artifact,) = compile_contract(contract)
    assert artifact.digest == EXAMPLE_OPERATOR_DIGEST
    assert artifact.target == "operator"
    action = artifact.plan_action(1)
    assert (action["provider"], action["op"], action["action_type"]) == (
        "flink-operator",
        "flink.reconcile",
        "flink.reconcile",
    )
    assert action["payload"]["stateImpact"].startswith("savepoint upgrade")
    assert artifact.resources[0]["metadata"]["name"] == f"commerce-orders-{artifact.digest[:16]}"


def test_the_registry_holds_the_operator_and_picks_it_for_any_unknown_value():
    assert isinstance(_TARGETS["operator"], OperatorTarget)
    assert target_for({"management": "operator"}).name == "operator"
    # The schema check, not the lookup, reports what is wrong with a value.
    assert target_for({"management": "kubernetes"}).name == "operator"
    assert target_for({}).name == "operator"
    assert target_for({"management": 3}).name == "operator"


def test_config_schema_joins_the_shared_keys_with_the_targets_own():
    schema = config_schema(_TARGETS["operator"])
    assert schema["required"] == ["management", "source", "deployment"]
    assert {"management", "source", "deployment", "catalogAuth"} <= set(schema["properties"])
    assert schema["properties"]["management"] == {"enum": ["operator", "session"]}
    # A copy: a caller cannot change the shared schema through it.
    schema["properties"].pop("deployment")
    assert "deployment" in config_schema(_TARGETS["operator"])["properties"]


def test_an_unknown_management_names_the_values_there_are(contract):
    managed_config(contract["builds"][0])["management"] = "kubernetes"
    with pytest.raises(ValueError, match=r"management: must be one of \['operator', 'session'\]"):
        compile_contract(contract)


def test_the_neutral_half_does_not_read_the_operators_keys(contract):
    """What a second target would rely on: statements come out without ``deployment``."""
    build = contract["builds"][0]
    cfg = copy.deepcopy(managed_config(build))
    cfg.pop("deployment")
    neutral = compiler._build_neutral(contract, build, cfg, _NoCheck())
    assert neutral.statements[0].startswith("CREATE CATALOG `lake`")
    assert neutral.statements[-1].startswith("INSERT INTO ")
    assert neutral.expose_id == "orders"


class _NoCheck:
    name = "none"
    config_properties: dict = {}
    config_required: tuple = ()

    def check(self, cfg):
        return None


def test_a_target_with_no_check_cannot_be_registered():
    class _NoPolicy:
        name = "nopolicy"
        config_properties: dict = {}
        config_required: tuple = ()

    with pytest.raises(TypeError, match="has no check"):
        compiler.register_target(_NoPolicy())  # type: ignore[arg-type]
    assert "nopolicy" not in _TARGETS


def test_the_neutral_build_holds_setup_then_inserts_and_a_dead_letter_slot(contract):
    build = contract["builds"][0]
    neutral = compiler._build_neutral(contract, build, managed_config(build), _TARGETS["operator"])
    assert len(neutral.setup) == 4 and len(neutral.inserts) == 1
    assert neutral.statements == (*neutral.setup, *neutral.inserts)
    assert neutral.dead_letter is None
