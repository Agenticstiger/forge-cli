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
    assert block["clouds"]["aws"]["reason"] == attr_block.REFUSED_REASON
    assert "RuntimeError" not in json.dumps(block)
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


def test_a_bundle_carries_no_block_so_its_bytes_do_not_depend_on_the_builders_environment(
    tmp_path: Path,
):
    contract = _contract()
    first = tmp_path / "a" / "one.tgz"
    second = tmp_path / "b" / "two.tgz"
    d1 = bundle.build_bundle_tgz(contract, first, contract_id="gold.garden_plots")
    d2 = bundle.build_bundle_tgz(contract, second, contract_id="gold.garden_plots")
    assert d1 == d2
    assert first.read_bytes() == second.read_bytes()
    bundle.validate_manifest(first)
    with tarfile.open(first, "r:gz") as tar:
        manifest = json.load(io.TextIOWrapper(tar.extractfile("MANIFEST.json"), "utf-8"))
    assert "attribution" not in manifest


def test_the_block_names_the_environment_it_was_given_on_every_resource():
    block = attr_block.build_attribution_block(_contract(), env="prod")
    assert block["product"]["fluid_env"] == "prod"
    assert block["resources"]
    for line in block["resources"]:
        assert line["missing"] == [], line
        assert line["tags"].get("fluid_env") == "prod" or line["tags"].get("FLUID_ENV") == "prod"


def test_only_the_plans_provider_gets_the_planned_actions(monkeypatch):
    seen = {}

    class Recorder:
        def __init__(self, name):
            self.name = name

        def emit(self, contract, actions=()):
            seen[self.name] = list(actions)
            return {}

    from fluid_build import iac

    monkeypatch.setattr(iac, "get_iac_plugin", lambda n: Recorder(n))
    attr_block.build_attribution_block(_contract(), [{"op": "provisionDataset"}], provider="gcp")
    assert seen == {"aws": [], "gcp": [{"op": "provisionDataset"}]}


def _recording_emitters(monkeypatch):
    ran = []

    class Recorder:
        def __init__(self, name):
            self.name = name

        def emit(self, contract, actions=()):
            ran.append(self.name)
            return {}

    from fluid_build import iac

    monkeypatch.setattr(iac, "get_iac_plugin", lambda n: Recorder(n))
    return ran


def test_only_the_emitters_of_the_clouds_the_contract_declares_run(monkeypatch):
    ran = _recording_emitters(monkeypatch)
    attr_block.build_attribution_block(_contract())
    assert ran == ["aws", "gcp"]


def test_a_contract_on_a_local_engine_runs_no_cloud_emitter(monkeypatch):
    contract = _contract()
    for expose in contract["exposes"]:
        expose["binding"]["platform"] = "local"
    ran = _recording_emitters(monkeypatch)
    block = attr_block.build_attribution_block(contract)
    assert ran == []
    assert block["clouds"] == {} and block["resources"] == [] and block["uncarried"] == []


def test_the_plans_provider_is_emitted_for_a_contract_that_declares_no_platform(monkeypatch):
    contract = _contract()
    for expose in contract["exposes"]:
        del expose["binding"]["platform"]
    ran = _recording_emitters(monkeypatch)
    attr_block.build_attribution_block(contract, provider="snowflake")
    assert ran == ["snowflake"]


def test_a_contract_that_declares_no_platform_and_names_no_provider_runs_every_emitter(
    monkeypatch,
):
    contract = _contract()
    for expose in contract["exposes"]:
        del expose["binding"]["platform"]
    ran = _recording_emitters(monkeypatch)
    attr_block.build_attribution_block(contract)
    assert ran == list(keys.CLOUDS)


def test_the_emitters_run_in_the_commands_contract_source(monkeypatch, tmp_path: Path):
    """A relative path in the contract resolves from the file, as apply resolves it."""
    from fluid_build import iac
    from fluid_build.iac.source import current_contract_source

    contract_file = tmp_path / "contract.fluid.yaml"
    contract_file.write_text("id: x\n", encoding="utf-8")
    seen = []

    class Recorder:
        name = "aws"

        def emit(self, contract, actions=()):
            seen.append(current_contract_source())
            return {}

    monkeypatch.setattr(iac, "get_iac_plugin", lambda n: Recorder())
    attr_block.build_attribution_block(_contract(), source=str(contract_file))
    assert seen and all(path == contract_file for path in seen)


def test_a_missing_emitter_changes_neither_the_block_nor_the_plan_digest(monkeypatch):
    """The block sits under planDigest. An emitter that is not installed here is a note for the
    caller, never a field of the block, so two machines digest the same contract the same."""
    from fluid_build import iac
    from fluid_build.forge.core.plan_digest import compute_plan_digest

    contract = _contract()
    # A contract that declares no platform: every cloud's emitter builds its block.
    for expose in contract["exposes"]:
        del expose["binding"]["platform"]
    full = attr_block.build_attribution_block(contract, env="qa")
    real = iac.get_iac_plugin
    # The contract reaches AWS and GCP only: Snowflake and Databricks emit nothing for it.
    monkeypatch.setattr(
        iac, "get_iac_plugin", lambda n: None if n in {"snowflake", "databricks"} else real(n)
    )
    notes: list = []
    without = attr_block.build_attribution_block(contract, env="qa", notes=notes)
    assert attr_block.block_json(without) == attr_block.block_json(full)
    assert compute_plan_digest({"attribution": without}) == compute_plan_digest(
        {"attribution": full}
    )
    assert sorted(notes) == [
        "the databricks emitter is not installed, so its resources are not in the block",
        "the snowflake emitter is not installed, so its resources are not in the block",
    ]
    assert all(c in ("aws", "gcp") for c in without["clouds"])


def test_the_block_of_a_local_contract_imports_no_cloud_emitter():
    """``fluid plan`` builds the block on every run: a contract on the local engine must not pay
    for loading or running the cloud emitters it never uses."""
    import subprocess
    import sys

    script = (
        "import sys\n"
        "from fluid_build.attribution.block import build_attribution_block\n"
        "import fluid_build.iac.source\n"
        "before = set(sys.modules)\n"
        "contract = {'id': 'gold.plots', 'exposes': [{'exposeId': 'plots', "
        "'binding': {'platform': 'local', 'format': 'csv', 'location': {'path': 'p.csv'}}}]}\n"
        "build_attribution_block(contract)\n"
        "print(sorted(m for m in set(sys.modules) - before if 'providers' in m))\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=True
    ).stdout
    assert out.strip() == "[]"


def test_a_contract_whose_bindings_cannot_be_read_runs_every_emitter():
    assert attr_block._clouds_to_emit({"exposes": ["plots"]}, None) == keys.CLOUDS
