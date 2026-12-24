# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""
Snowflake Code Generation for Orchestration Engines.

Generates executable DAG/pipeline code from FLUID contracts for:
- Dagster
"""

from .dagster import generate_dagster_pipeline

__all__ = [
    "generate_dagster_pipeline",
]
