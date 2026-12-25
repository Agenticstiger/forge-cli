# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A governed table's name becomes a dbt alias, which dbt prints: it names no credential."""

from __future__ import annotations

import pytest

from fluid_build.engines.dbt.schema_yml import _declared_alias

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("platform", ["BigQuery", "Snowflake"])
@pytest.mark.parametrize(
    "name",
    ["GCP_SERVICE_ACCOUNT_JSON", "DATABRICKS_PAT", "FLUID_ENCRYPTION_KEY", "DB_PWD", "MY_PASSWORD"],
)
def test_an_alias_names_no_credential_variable(platform: str, name: str) -> None:
    with pytest.raises(ValueError, match=r"exposes\[orders\]") as refused:
        _declared_alias(f"{{{{ env.{name} }}}}", "orders", platform=platform)
    assert name in str(refused.value)


@pytest.mark.parametrize("name", ["TABLE_NAME", "SORT_KEY"])
def test_another_variable_becomes_dbts_own(name: str) -> None:
    assert _declared_alias(f"{{{{ env.{name} }}}}", "orders") == f"{{{{ env_var('{name}') }}}}"
