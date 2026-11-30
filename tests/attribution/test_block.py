# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The attribution block: its schema, determinism, and its place in MANIFEST.json."""

from __future__ import annotations

import io
import json
import tarfile
from pathlib import Path

import pytest

from fluid_build.attribution import block as attr_block
from fluid_build.attribution import keys
from fluid_build.forge.core import bundle

pytestmark = [pytest.mark.unit]

jsonschema = pytest.importorskip("jsonschema")


def _contract(domain: bool = True):
    meta = {"domain": "parks"} if domain else {}
    return {
        "id": "gold.garden_plots",
        "name": "Garden plots",
        "metadata": meta,
        "exposes": [
            {
                "exposeId": "plots",
                "binding": {
                    "platform": "aws",
                    "format": "parquet",
                    "location": {"database": "parks", "table": "plots", "bucket": "garden-lake"},
                },
                "contract": {"schema": [{"name": "plot_id", "type": "string"}]},
            },
            {
                "exposeId": "beds",
                "binding": {
                    "platform": "gcp",
                    "format": "bigquery_table",
                    "location": {"project": "garden-proj", "dataset": "parks", "table": "beds"},
                },
                "contract": {"schema": [{"name": "bed_id", "type": "string"}]},
            },
        ],
    }


def test_block_validates_against_its_committed_schema():
    block = attr_block.build_attribution_block(_contract(), env="prod")
    jsonschema.validate(block, attr_block.block_schema())
    assert block["$schema"] == attr_block.SCHEMA_URL == attr_block.block_schema()["$id"]
    assert block["version"] == attr_block.BLOCK_VERSION
    assert block["keys"] == list(keys.CANONICAL_KEYS)
    assert block["product"]["fluid_env"] == "prod"


def test_block_records_each_clouds_values_exactly_as_written():
    block = attr_block.build_attribution_block(_contract(), env="prod")
    assert block["clouds"]["aws"]["values"]["fluid_product_id"] == "gold.garden_plots"
    assert block["clouds"]["gcp"]["values"]["fluid_product_id"] == "gold_garden_plots"
    assert block["clouds"]["aws"]["legacy"]["fluid:contract:id"] == "gold.garden_plots"
    assert block["deprecated"]["keptFor"] == keys.LEGACY_KEPT_FOR


def test_every_billable_line_names_provider_type_address_and_carries_the_key_set():
    block = attr_block.build_attribution_block(_contract())
    assert block["resources"], "the sample contract reaches billable resources"
    for line in block["resources"]:
        assert {"provider", "type", "address", "tags"} <= set(line)
        assert line["address"].startswith(line["type"] + ".")
        assert line["missing"] == [], line
    assert not block.get("unclassified")


def test_resources_that_cannot_carry_the_keys_say_why():
    emitted = {
        "aws_s3_bucket": {"lake": {"tags": keys.tags_for("aws", _contract())}},
        "aws_s3_bucket_policy": {"lake": {"bucket": "lake"}},
        "aws_mystery_service": {"thing": {"name": "thing"}},
    }
    sorted_lines = attr_block.classify_resources("aws", emitted)
    assert [r["address"] for r in sorted_lines["billable"]] == ["aws_s3_bucket.lake"]
    assert sorted_lines["billable"][0]["missing"] == []
    (policy,) = sorted_lines["uncarried"]
    assert policy["address"] == "aws_s3_bucket_policy.lake" and policy["reason"]
    # A type nobody decided about is surfaced, never dropped.
    assert [r["type"] for r in sorted_lines["unclassified"]] == ["aws_mystery_service"]


def test_a_billable_resource_missing_a_key_is_reported():
    tags = keys.tags_for("aws", _contract(), env="prod")
    del tags["fluid_env"]
    values = keys.attribution_values(_contract(), env="prod")
    (line,) = attr_block.classify_resources(
        "aws", {"aws_s3_bucket": {"b": {"tags": tags}}}, values
    )["billable"]
    assert line["missing"] == ["fluid_env"]


def test_block_is_byte_stable():
    one = attr_block.block_json(attr_block.build_attribution_block(_contract(), env="qa"))
    two = attr_block.block_json(attr_block.build_attribution_block(_contract(), env="qa"))
    assert one == two
    assert "\n" not in one


def test_domain_is_absent_when_the_contract_declares_none():
    block = attr_block.build_attribution_block(_contract(domain=False))
    assert "fluid_domain" not in block["product"]
    for line in block["resources"]:
        assert all(k.lower() != "fluid_domain" for k in line["tags"])


def test_an_emitter_that_refuses_is_reported_not_raised(monkeypatch):
    class Boom:
        name = "aws"

        def emit(self, contract, actions=()):
            raise RuntimeError("secret detail that must not leak")

    from fluid_build import iac

    real = iac.get_iac_plugin
    monkeypatch.setattr(iac, "get_iac_plugin", lambda n: Boom() if n == "aws" else real(n))
    block = attr_block.build_attribution_block(_contract())
    assert block["clouds"]["aws"]["status"] == "unavailable"
    assert "RuntimeError" in block["clouds"]["aws"]["reason"]
    assert "secret detail" not in json.dumps(block)
    jsonschema.validate(block, attr_block.block_schema())


def test_manifest_attribution_sits_outside_the_digest():
    files = {"contract.resolved.yaml": b"id: x\n"}
    plain = bundle.build_manifest(files, contract_id="x")
    with_block = bundle.build_manifest(
        files, contract_id="x", attribution=attr_block.build_attribution_block(_contract())
    )
    assert with_block["digest"] == plain["digest"]
    assert with_block["files"] == plain["files"]
    assert "attribution" in with_block and "attribution" not in plain


def test_bundle_carries_the_block_and_stays_byte_identical_and_valid(tmp_path: Path):
    contract = _contract()
    first = tmp_path / "a" / "one.tgz"
    second = tmp_path / "b" / "two.tgz"
    block = attr_block.build_attribution_block(contract)
    d1 = bundle.build_bundle_tgz(
        contract, first, contract_id="gold.garden_plots", attribution=block
    )
    d2 = bundle.build_bundle_tgz(
        contract, second, contract_id="gold.garden_plots", attribution=block
    )
    assert d1 == d2
    assert first.read_bytes() == second.read_bytes()
    bundle.validate_manifest(first)
    with tarfile.open(first, "r:gz") as tar:
        manifest = json.load(io.TextIOWrapper(tar.extractfile("MANIFEST.json"), "utf-8"))
    jsonschema.validate(manifest["attribution"], attr_block.block_schema())
    assert manifest["digest"] == d1


def test_a_contract_with_no_id_lists_each_resource_with_the_reason():
    contract = _contract()
    del contract["id"]
    block = attr_block.build_attribution_block(contract, env="prod")
    jsonschema.validate(block, attr_block.block_schema())
    assert block["unattributed"] == keys.NO_ID_REASON
    assert block["product"] == {"fluid_env": "prod", "fluid_domain": "parks"}
    assert block["resources"]
    for line in block["resources"]:
        assert line["reason"] == keys.NO_ID_REASON
        assert not {"fluid_product_id", "fluid_product_hash"} & set(line["tags"])
        assert {"fluid_product_id", "fluid_product_hash"} <= set(
            k.lower() for k in line["missing"]
        ), line
