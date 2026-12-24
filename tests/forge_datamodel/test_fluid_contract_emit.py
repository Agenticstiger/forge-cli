# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

from fluid_build.copilot.schemas.data_model import (
    DimensionalModel,
    DimensionTable,
    FactTable,
    FieldDefinition,
)
from fluid_build.copilot.schemas.osi import (
    OSIAIContext,
    OSIDataset,
    OSIDimension,
    OSIExpression,
    OSIExpressionDialect,
    OSIField,
    OSIMetric,
    OSISemanticModel,
)
from fluid_build.copilot.schemas.stage_outputs import LogicalDraft
from fluid_build.forge_datamodel.emit.fluid_contract import build_contract_from_logical
from fluid_build.forge_datamodel.emit.validator import FluidContractValidator


def test_second_time_grain_is_normalized_before_contract_validation():
    logical = LogicalDraft(
        name="healthcare_events",
        description="Healthcare event analytics",
        technique="dimensional",
        dimensional=DimensionalModel(
            facts=[
                FactTable(
                    name="fact_events",
                    grain_statement="one row per clinical event",
                    measures=[FieldDefinition(name="event_count", data_type="INTEGER")],
                    foreign_keys=["patient_id"],
                    degenerate_dimensions=["event_timestamp"],
                )
            ],
            dimensions=[DimensionTable(name="dim_patient", natural_keys=["patient_id"])],
        ),
        osi=OSISemanticModel(
            name="healthcare_events",
            ai_context=OSIAIContext(),
            datasets=[
                OSIDataset(
                    name="events",
                    primary_key=["event_id"],
                    fields=[
                        OSIField(name="event_id", data_type="STRING"),
                        OSIField(
                            name="event_timestamp",
                            data_type="TIMESTAMP",
                            expression=OSIExpression(
                                dialects=[
                                    OSIExpressionDialect(
                                        dialect="ANSI_SQL",
                                        expression="event_timestamp",
                                    )
                                ]
                            ),
                            dimension=OSIDimension(is_time=True, grain="second"),
                        ),
                        OSIField(name="patient_id", data_type="STRING"),
                        OSIField(name="event_count", data_type="INTEGER"),
                    ],
                )
            ],
            metrics=[
                OSIMetric(
                    name="event_count",
                    description="Count of clinical events",
                    expression=OSIExpression(
                        dialects=[
                            OSIExpressionDialect(
                                dialect="ANSI_SQL",
                                expression="COUNT(event_id)",
                            )
                        ]
                    ),
                )
            ],
        ),
    )

    contract = build_contract_from_logical(logical)
    dimensions = contract["exposes"][0]["semantics"]["dimensions"]
    event_time = next(item for item in dimensions if item["name"] == "event_timestamp")

    assert event_time["type"] == "time"
    assert event_time["typeParams"]["timeGranularity"] == "minute"
    report = FluidContractValidator().validate(logical=logical, contract=contract)
    assert report.passes_schema is True


def test_everything_a_catalog_reports_gives_a_contract_that_validates():
    """``metadata`` is a closed object: a catalog's own fields go to the root or to labels."""
    logical = LogicalDraft(
        name="garden_orders",
        description="Orders of a garden shop",
        technique="dimensional",
        dimensional=DimensionalModel(
            facts=[
                FactTable(
                    name="fact_orders",
                    grain_statement="one row per order",
                    measures=[FieldDefinition(name="amount", data_type="INTEGER")],
                    foreign_keys=["plant_id"],
                )
            ],
            dimensions=[DimensionTable(name="dim_plant", natural_keys=["plant_id"])],
        ),
        source_summary={
            "source_kind": "catalog",
            "source_catalog_name": "glue",
            "source_database": "garden",
            "dominant_owner": "garden",
            "dominant_owner_source": "tag",
            "dominant_domain": "gardening",
            "creating_roles": ["SYSADMIN"],
            "sensitivity_tags": ["pii"],
            "classifications": ["internal"],
            "lineage_upstream": ["raw.orders", "raw.plants"],
            "data_quality_score_min": 0.9,
            "freshness_sla_set": ["PT1H", "PT24H"],
        },
    )

    contract = build_contract_from_logical(logical)

    report = FluidContractValidator().validate(logical=logical, contract=contract)
    assert report.passes_schema, [issue.message for issue in report.issues]
    assert contract["domain"] == "gardening"
    assert contract["metadata"] == {"layer": "Logical", "owner": {"team": "garden"}}
    assert contract["labels"]["catalogLineageUpstream"] == "raw.orders,raw.plants"
    assert contract["labels"]["freshnessSlaSet"] == "PT1H,PT24H"
