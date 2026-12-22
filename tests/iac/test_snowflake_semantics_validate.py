# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Integration: a module with semantic views is accepted by real ``tofu validate``.

The provider's own schema checks the ``snowflake_semantic_view`` body (its tables, relationships,
dimensions and metrics blocks), the ``terraform_data`` digest it is replaced by, and the grants on
it. Needs ``tofu`` and the provider (no Snowflake credentials); skipped when ``tofu`` is absent.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fluid_build.iac import build_module, runner

from .conftest import snowflake_plugin
from .test_snowflake_semantics import _contract

pytestmark = [pytest.mark.integration, pytest.mark.provider, pytest.mark.snowflake]


def test_a_module_with_semantic_views_validates(tofu_binary, tofu_env, tmp_path: Path) -> None:
    text = build_module(snowflake_plugin(), _contract())
    resources = json.loads(text)["resource"]
    assert len(resources["snowflake_semantic_view"]) == 2
    (tmp_path / "main.tf.json").write_text(text, encoding="utf-8")
    init = runner.tofu_init(str(tmp_path), backend=False, env=tofu_env)
    assert init.ok, f"tofu init failed:\n{init.stderr or init.stdout}"
    result = runner.tofu_validate(str(tmp_path), env=tofu_env)
    assert result.ok, f"tofu validate failed:\n{result.stderr or result.stdout}"
