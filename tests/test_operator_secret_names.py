# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The operator's masking and distortion variables are never rendered into a contract's text."""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "name", ["FLUID_PII_MEMBERS_KEY", "FLUID_PII_X", "fluid_pii_pepper", "FLUID_DISTORTION_GYM"]
)
def test_a_contract_cannot_render_an_operators_masking_variable_into_its_text(name, monkeypatch):
    """``{{ env.NAME }}`` renders any variable the redactor does not call sensitive, into a file,
    the state and a catalog. The masking and distortion namespaces are the operator's whatever
    their last word."""
    from fluid_build.observability.secret_redactor import is_sensitive_key_name
    from fluid_build.util.env_templates import render_contract

    monkeypatch.setenv(name, "operator-value-0123456789abcdef")
    assert is_sensitive_key_name(name)
    rendered = render_contract({"description": "{{ env." + name + " }}"})
    assert "operator-value" not in str(rendered)
    assert rendered["description"] == "{{ env." + name + " }}"
