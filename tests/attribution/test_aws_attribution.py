# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Every billable AWS resource forge emits carries the cost-attribution key set.

Both engine paths are covered: the OpenTofu emitter (``get_iac_plugin("aws").emit``) and the
native planner and schedule actions. A resource type that is neither a carrier nor listed as
unable to carry the keys fails the test, so a new emitter has to decide.
"""

from __future__ import annotations

import copy
import logging
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Tuple

import pytest
import yaml

from fluid_build.attribution.carriers import (
    CANNOT_CARRY,
    CARRIERS,
    FIELD_PARAMETERS,
    FIELD_TAGS,
    LEGACY_EXEMPT,
)
from fluid_build.attribution.keys import (
    KEY_DOMAIN,
    KEY_ENV,
    attribution_values,
    key_set,
    missing_keys,
    tags_for,
    use_environment,
)
from fluid_build.iac import get_iac_plugin
from fluid_build.providers.aws.plan.planner import plan_actions
from fluid_build.providers.aws.plan.schedule import plan_schedule_actions
from tests.iac.test_iac_aws_spark_infra import CONTRACT as SPARK_CONTRACT
from tests.iac.test_iac_aws_spark_infra import operator_policy  # noqa: F401 - autouse fixture

pytestmark = [pytest.mark.unit, pytest.mark.provider]

_ENV = "prod"
_EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
#: The Glue table parameter that holds the recorded contract, which a table cannot also use for
#: the deprecated tag of the same name.
_RECORDED_CONTRACT = "fluid_contract"


def _library(*, domain: bool = True) -> Dict[str, Any]:
    schema = [{"name": "id", "type": "string", "required": True}]
    contract: Dict[str, Any] = {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "gold.library_loans",
        "name": "Library loans",
        "metadata": {"layer": "Gold", "owner": {"team": "library", "email": "l@example.com"}},
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {
                    "platform": "aws",
                    "format": "parquet",
                    "location": {
                        "database": "library",
                        "table": "loans",
                        "bucket": "library-lake",
                        "path": "gold/loans/",
                    },
                    "encryption": {"kms": "product"},
                    "governance": {"lakeFormation": {"registerLocation": True, "grants": []}},
                },
                "lifecycle": {"retention": "P30D", "expire": True},
                "contract": {"schema": schema},
            },
            {
                "exposeId": "returns",
                "binding": {
                    "platform": "aws",
                    "format": "kinesis_stream",
                    "location": {"stream": "library-returns"},
                },
            },
            {
                "exposeId": "stats",
                "binding": {
                    "platform": "aws",
                    "format": "redshift_serverless",
                    "location": {
                        "namespace": "library-ns",
                        "workgroup": "library-wg",
                        "database": "library",
                    },
                },
            },
        ],
    }
    if domain:
        contract["metadata"]["domain"] = "Library"
    return contract


def _scheduled(contract: Dict[str, Any]) -> Dict[str, Any]:
    contract = copy.deepcopy(contract)
    # The scheduler of this engine runs the schedule: AWS plans nothing for it.
    contract["orchestration"] = {"schedule": "0 6 * * *", "engine": "dagster"}
    return contract


def _schedule_actions(contract: Mapping[str, Any]) -> List[Dict[str, Any]]:
    return plan_schedule_actions(
        dict(contract), "123456789012", "eu-west-1", logging.getLogger("test")
    )


def _example_contracts() -> List[Tuple[str, Dict[str, Any]]]:
    found = []
    for path in sorted(_EXAMPLES.glob("aws-*/**/*.fluid.yaml")):
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict) and loaded.get("exposes"):
            found.append((str(path.relative_to(_EXAMPLES)), loaded))
    return found


_SHAPES: List[Tuple[str, Dict[str, Any]]] = [
    ("library", _library()),
    ("library_no_domain", _library(domain=False)),
    ("library_scheduled", _scheduled(_library())),
    ("spark_build", copy.deepcopy(SPARK_CONTRACT)),
    *_example_contracts(),
]


def _emit(contract: Mapping[str, Any]) -> Dict[str, Any]:
    actions = _schedule_actions(contract) if contract.get("orchestration") else []
    return get_iac_plugin("aws").emit(dict(contract), actions)


def _resources(emitted: Mapping[str, Any]) -> Iterator[Tuple[str, str, Mapping[str, Any]]]:
    for rtype, bodies in emitted.items():
        if not rtype.startswith("aws_") and rtype != "null_resource":
            continue
        for name, body in bodies.items():
            yield rtype, name, body


def _assert_attributed(contract: Mapping[str, Any], emitted: Mapping[str, Any]) -> int:
    values = attribution_values(contract, env=_ENV)
    expected = tags_for("aws", contract, env=_ENV)
    checked = 0
    for rtype, name, body in _resources(emitted):
        if rtype in CARRIERS["aws"]:
            field = CARRIERS["aws"][rtype]
            assert field in (FIELD_TAGS, FIELD_PARAMETERS), rtype
            carried = body.get(field) or {}
            # Glue parameters and S3 objects never carry the deprecated spellings.
            old_spellings = field == FIELD_PARAMETERS or rtype in LEGACY_EXEMPT["aws"]
            for key in key_set("aws", values, legacy=not old_spellings):
                if field == FIELD_PARAMETERS and key == _RECORDED_CONTRACT:
                    assert carried.get(key) != expected[key]  # the record, never the tag
                    continue
                assert key in carried, f"{rtype}.{name} lacks {key}"
                assert carried[key] == expected[key], f"{rtype}.{name} {key}"
            if KEY_DOMAIN not in values.as_dict():
                assert KEY_DOMAIN not in carried, f"{rtype}.{name} carries an empty domain"
            checked += 1
        else:
            assert rtype in CANNOT_CARRY["aws"], f"{rtype} is not classified"
    return checked


@pytest.mark.parametrize("contract", [c for _, c in _SHAPES], ids=[n for n, _ in _SHAPES])
def test_opentofu_emitter_carries_the_key_set(contract):
    with use_environment(_ENV):
        emitted = _emit(contract)
    assert _assert_attributed(contract, emitted) > 0


def test_opentofu_emitter_covers_the_carrier_types_it_emits():
    contract = _scheduled(_library())
    with use_environment(_ENV):
        emitted = _emit(contract)
    types = {t for t, _, _ in _resources(emitted)}
    assert {
        "aws_s3_bucket",
        "aws_kinesis_stream",
        "aws_redshiftserverless_namespace",
        "aws_redshiftserverless_workgroup",
        "aws_glue_catalog_database",
        "aws_glue_catalog_table",
        "aws_kms_key",
    } <= types


def test_a_spark_build_carries_the_keys_on_its_own_resources():
    with use_environment(_ENV):
        emitted = _emit(SPARK_CONTRACT)
    types = {t for t, _, _ in _resources(emitted)}
    assert {"aws_glue_job", "aws_iam_role"} & types or "aws_emrserverless_application" in types


def test_the_domain_reaches_every_carrier_when_the_contract_declares_one():
    contract = _library()
    with use_environment(_ENV):
        emitted = _emit(contract)
    for rtype, name, body in _resources(emitted):
        if rtype in CARRIERS["aws"]:
            assert body[CARRIERS["aws"][rtype]][KEY_DOMAIN] == "Library", f"{rtype}.{name}"


def test_a_contract_without_a_domain_has_no_domain_key_anywhere():
    contract = _scheduled(_library(domain=False))
    with use_environment(_ENV):
        emitted = _emit(contract)
        actions = plan_actions(contract, "123456789012", "eu-west-1")
    for rtype, name, body in _resources(emitted):
        if rtype in CARRIERS["aws"]:
            assert KEY_DOMAIN not in body[CARRIERS["aws"][rtype]], f"{rtype}.{name}"
    for action in actions:
        assert KEY_DOMAIN not in (action.get("tags") or {})


def test_without_an_environment_scope_the_env_key_is_absent_and_nothing_else_is_missing():
    contract = _library()
    emitted = _emit(contract)
    values = attribution_values(contract)
    assert KEY_ENV not in values.as_dict()
    for rtype, name, body in _resources(emitted):
        if rtype in CARRIERS["aws"] and CARRIERS["aws"][rtype] == FIELD_TAGS:
            carried = body.get(FIELD_TAGS) or {}
            assert KEY_ENV not in carried, f"{rtype}.{name}"
            assert missing_keys("aws", carried, values) == (), f"{rtype}.{name}"


def test_native_planner_actions_carry_the_key_set():
    contract = _scheduled(_library())
    with use_environment(_ENV):
        expected = tags_for("aws", contract)
        names = key_set("aws", attribution_values(contract))
        tagged = [a for a in plan_actions(contract, "123456789012", "eu-west-1") if a.get("tags")]
    assert tagged
    for action in tagged:
        for key in names:
            assert action["tags"][key] == expected[key], action["op"]
        assert action["tags"]["fluid:domain"] == "Library"


def test_native_schedule_actions_carry_the_key_set():
    contract = _scheduled(_library())
    contract["orchestration"]["engine"] = "airflow"  # AWS plans the MWAA environment
    with use_environment(_ENV):
        expected = tags_for("aws", contract)
        names = key_set("aws", attribution_values(contract))
        tagged = [a for a in _schedule_actions(contract) if a.get("tags")]
    assert tagged
    for action in tagged:
        for key in names:
            assert action["tags"][key] == expected[key], action["op"]


def test_a_glue_table_holds_the_canonical_keys_and_never_the_old_spellings():
    from fluid_build.attribution.keys import LEGACY_SPELLINGS

    contract = {
        "id": "gold.garden_plots",
        "domain": "Parks",
        "exposes": [
            {
                "exposeId": "plots",
                "binding": {
                    "platform": "aws",
                    "format": "parquet",
                    "location": {"database": "parks", "table": "plots", "bucket": "garden-lake"},
                },
                "contract": {"schema": [{"name": "plot_id", "type": "string"}]},
            }
        ],
    }
    from fluid_build.attribution.keys import use_environment

    with use_environment("prod"):
        (table,) = get_iac_plugin("aws").emit(contract, [])["aws_glue_catalog_table"].values()
    parameters = table["parameters"]
    assert parameters["fluid_product_id"] == "gold.garden_plots"
    assert parameters["fluid_env"] == "prod"
    for spelling in (s.key for s in LEGACY_SPELLINGS if s.cloud == "aws"):
        if spelling != "fluid_contract":  # the recorded contract document, as before
            assert spelling not in parameters
