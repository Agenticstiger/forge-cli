# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What names a schema version asks which one is the default: a text calls a version a preview
only while it is newer, and templates, blueprints and the editor schema follow the default."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
import yaml

from fluid_build import _schema_versions, schema_authoring
from fluid_build._schema_versions import latest_bundled_version, marked_if_preview, schema_label
from fluid_build.cli._market_bundled_blueprints import (
    BUNDLED_BLUEPRINTS,
    render_bundled_contract,
)
from fluid_build.cli.init import copy_template
from fluid_build.schema_manager import FluidSchemaManager, consumer_preview_text

pytestmark = pytest.mark.unit

_TEMPLATES = Path(__file__).resolve().parents[1] / "fluid_build" / "templates"
_FILE_TEMPLATES = sorted(p.parent.name for p in _TEMPLATES.glob("*/contract.fluid.yaml"))


@pytest.fixture(params=["0.7.7 is a preview", "0.7.7 is the default"])
def preview(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> bool:
    """Both sides of the line in ``_schema_versions`` that names the previews."""
    is_preview = request.param == "0.7.7 is a preview"
    previews = frozenset({"0.7.7"} if is_preview else ())
    monkeypatch.setattr(_schema_versions, "PREVIEW_VERSIONS", previews)
    return is_preview


def test_a_version_is_a_preview_only_while_it_is_newer_than_the_default(preview: bool) -> None:
    assert schema_label("0.7.7") == ("0.7.7 preview" if preview else "0.7.7")
    assert marked_if_preview("0.7.7") == ("0.7.7 (preview)" if preview else "0.7.7")
    for older in ("0.7.1", "0.7.5", "0.7.6"):
        assert schema_label(older) == older == marked_if_preview(older)


@pytest.mark.parametrize(
    "addition",
    [
        {"privacy": {}},
        {"consumers": [{"name": "desk", "audience": "internal"}]},
        {"builds": [{"id": "b", "pattern": "declarative", "engine": "lakeflow"}]},
    ],
    ids=["field", "consumer field", "engine"],
)
def test_what_an_older_contract_is_told_about_0_7_7(preview: bool, addition: dict) -> None:
    contract = {"fluidVersion": "0.7.6", "kind": "DataProduct", "id": "a.b", "name": "b"}
    result = FluidSchemaManager().validate_contract(
        {**contract, **addition}, schema_version="0.7.6", offline_only=True
    )
    said = [e for e in result.errors if "0.7.7" in e]
    assert said, result.errors
    for message in said:
        assert ("0.7.7 preview schema" in message) is preview
        assert "0.7.7 schema" in message.replace(" preview", "")
    assert ("preview" in consumer_preview_text(["audience"])) is preview


@pytest.mark.parametrize("template", _FILE_TEMPLATES)
def test_a_scaffolded_template_declares_the_default_version(
    preview: bool, template: str, tmp_path: Path
) -> None:
    assert copy_template(tmp_path / "p", template, logging.getLogger(__name__))
    text = (tmp_path / "p" / "contract.fluid.yaml").read_text(encoding="utf-8")
    contract = yaml.safe_load(text)
    assert contract["fluidVersion"] == latest_bundled_version()
    result = FluidSchemaManager().validate_contract(
        contract, schema_version=contract["fluidVersion"], offline_only=True
    )
    assert result.is_valid, result.errors
    # Nothing but that line is another than the template's.
    shipped = (_TEMPLATES / template / "contract.fluid.yaml").read_text(encoding="utf-8")
    assert [a for a, b in zip(text.split("\n"), shipped.split("\n"), strict=True) if a != b] == [
        f"fluidVersion: {latest_bundled_version()}"
    ]


@pytest.mark.parametrize("blueprint", BUNDLED_BLUEPRINTS, ids=lambda b: b["id"])
def test_a_blueprint_declares_the_default_version(blueprint: dict) -> None:
    contract = render_bundled_contract(blueprint, {"product_name": "Garden Sales"})
    assert contract["fluidVersion"] == latest_bundled_version()
    assert "__FLUID_VERSION__" not in blueprint["contract_template"]
    for version in (latest_bundled_version(), "0.7.7"):  # this side of the line and the other
        declared = {**contract, "fluidVersion": version}
        result = FluidSchemaManager().validate_contract(declared, version, offline_only=True)
        assert result.is_valid, result.errors


def test_the_default_version_has_an_editor_schema(preview: bool) -> None:
    assert latest_bundled_version() in schema_authoring.AUTHORING_VERSIONS
    assert schema_authoring.authoring_schema_path(latest_bundled_version()).is_file()
