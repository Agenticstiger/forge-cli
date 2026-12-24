# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""DDL-driven forge-data-model pipeline."""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from typing import List, Optional

from fluid_build.copilot.agents.base import StageSession
from fluid_build.copilot.agents.coordinator import CoordinatorResult, StageCoordinator
from fluid_build.forge_datamodel.emit.validator import FluidContractValidator
from fluid_build.forge_datamodel.from_ddl.parser import DDLParser, TableDefinition
from fluid_build.util.source_names import holds_placeholder, usable_table

LOG = logging.getLogger("fluid.forge.from_ddl")


@dataclass
class DDLPipelineResult:
    coordinator: CoordinatorResult
    tables: List[TableDefinition]
    validation: object


def _with_usable_names(tables: List[TableDefinition]) -> List[TableDefinition]:
    """``tables`` less each table and column whose name a contract cannot use
    (``util/source_names.py``), naming them in a warning."""
    kept = []
    for table in tables:
        columns = [(column.name, column.logical_type) for column in table.columns]
        usable = usable_table([table.name], columns, LOG.warning)
        if usable is not None:
            kept.append(
                replace(
                    table,
                    columns=[column for column in table.columns if column.name in usable],
                    primary_keys=[key for key in table.primary_keys if not holds_placeholder(key)],
                )
            )
    return kept


def run_from_ddl(
    session: StageSession,
    *,
    name: str,
    ddl_texts: List[str],
    technique: str,
    source_type: Optional[str] = None,
    engine: str = "dbt",
) -> DDLPipelineResult:
    parser = DDLParser()
    tables: List[TableDefinition] = []
    for ddl_text in ddl_texts:
        tables.extend(parser.parse_ddl_content(ddl_text, dialect=source_type))
    if not tables:
        raise ValueError(
            "No CREATE TABLE statements were parsed from the supplied DDL. "
            "Check the dialect/source type or the DDL export format."
        )
    tables = _with_usable_names(tables)
    if not tables:
        raise ValueError("Every table of the DDL has a name that a contract cannot use.")
    coordinator = StageCoordinator()
    result = coordinator.from_tables(
        session,
        name=name,
        tables=tables,
        technique=technique,
        source_type=source_type,
        engine=engine,
        include_physical=False,
    )
    validation = FluidContractValidator().validate(
        logical=result.logical,
        contract=result.contract,
        industry_pack=session.industry_pack,
    )
    return DDLPipelineResult(coordinator=result, tables=tables, validation=validation)
