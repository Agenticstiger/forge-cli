# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The key registry: key names, hash, per-cloud value rules, environment and deprecated spellings."""

from __future__ import annotations

import re

import pytest

from fluid_build.attribution import keys

pytestmark = [pytest.mark.unit]

CONTRACT = {"id": "Gold.Garden_Plots", "metadata": {"domain": "Parks.North"}}


def test_the_key_set_is_the_four_canonical_keys():
    assert keys.CANONICAL_KEYS == (
        "fluid_product_id",
        "fluid_product_hash",
        "fluid_env",
        "fluid_domain",
    )


def test_hash_is_short_stable_lowercase_hex_of_the_exact_id():
    first = keys.product_hash("Gold.Garden_Plots")
    assert first == keys.product_hash("Gold.Garden_Plots")
    assert re.fullmatch(r"[0-9a-f]{12}", first)
    # Cloud rules rewrite an id (GCP lowercases it, turns a dot into an underscore). The hash
    # is of the exact id, so ids that collapse to one label value still differ.
    assert keys.product_hash("gold.garden_plots") != first
    assert keys.gcp_value("Gold.Garden_Plots") == keys.gcp_value("gold.garden_plots")
    assert keys.gcp_value("a.b") == keys.gcp_value("a_b")
    assert keys.product_hash("a.b") != keys.product_hash("a_b")


def test_gcp_values_follow_label_rules():
    labels = keys.gcp_labels(CONTRACT, env="Prod")
    assert labels["fluid_product_id"] == "gold_garden_plots"
    assert labels["fluid_env"] == "prod"
    assert labels["fluid_domain"] == "parks_north"
    for value in labels.values():
        assert re.fullmatch(r"[a-z0-9_-]{0,63}", value), value
    long_id = "x" * 100
    assert len(keys.gcp_labels({"id": long_id})["fluid_product_id"]) == 63


def test_aws_values_keep_the_id_as_written_and_clean_disallowed_characters():
    tags = keys.aws_tags(CONTRACT, env="prod")
    assert tags["fluid_product_id"] == "Gold.Garden_Plots"
    assert tags["fluid_domain"] == "Parks.North"
    assert keys.aws_value("a$b#c") == "a_b_c"
    assert len(keys.aws_value("y" * 300)) == 256


def test_snowflake_writes_upper_case_tag_names_and_keeps_the_value():
    tags = keys.snowflake_tags(CONTRACT, env="prod")
    assert tags["FLUID_PRODUCT_ID"] == "Gold.Garden_Plots"
    assert tags["FLUID_PRODUCT_HASH"] == keys.product_hash("Gold.Garden_Plots")
    assert "fluid_product_id" not in tags
    assert len(keys.snowflake_value("z" * 300)) == 256


def test_databricks_tags_carry_the_key_set():
    tags = keys.databricks_tags(CONTRACT, env="prod")
    assert set(keys.key_set("databricks")) <= set(tags)
    assert tags["fluid_product"] == "Gold.Garden_Plots"


def test_domain_is_the_contracts_domain_then_metadata_domain():
    assert keys.attribution_values({"id": "a", "domain": "Parks"}).domain == "Parks"
    assert keys.attribution_values({"id": "a", "metadata": {"domain": "Gyms"}}).domain == "Gyms"
    both = {"id": "a", "domain": "Parks", "metadata": {"domain": "Gyms"}}
    assert keys.attribution_values(both).domain == "Parks"


def test_domain_is_left_out_when_the_contract_has_none():
    for cloud in keys.CLOUDS:
        out = keys.tags_for(cloud, {"id": "x.y"}, env="dev")
        assert not any(k.lower() == "fluid_domain" for k in out)
        # never an empty value
        assert all(v != "" for v in out.values())


def test_environment_is_the_commands_env_and_never_invented(monkeypatch):
    monkeypatch.setenv("FLUID_ENV", "staging")  # not an overlay choice: ignored
    assert keys.resolve_environment() is None
    assert "fluid_env" not in keys.tags_for("aws", CONTRACT)
    assert "FLUID_ENV" not in keys.tags_for("snowflake", CONTRACT)
    with keys.use_environment("prod"):
        assert keys.resolve_environment() == "prod"
        assert keys.resolve_environment("explicit") == "explicit"
        assert keys.tags_for("aws", CONTRACT)["fluid_env"] == "prod"
        with keys.use_environment(None):
            assert keys.resolve_environment() is None
    assert keys.resolve_environment() is None
    with keys.use_environment("  "):
        assert keys.resolve_environment() is None


def test_environment_decorators_scope_a_commands_env():
    class Args:
        env = "qa"
        contract = "bundle.tgz"

    @keys.environment_from_args
    def run(args, logger):
        return keys.resolve_environment()

    @keys.environment_scoped(lambda args: args.contract.upper())
    def other(args, logger):
        return keys.resolve_environment()

    assert run(Args(), None) == "qa"
    assert other(Args(), None) == "BUNDLE.TGZ"
    assert keys.resolve_environment() is None


def test_hash_is_sha256_over_the_utf8_bytes_of_the_exact_id():
    import hashlib

    for product_id in ("a.b", "Gold.Garden_Plots", "caf\u00e9.plots", " spaced "):
        digest = hashlib.sha256(product_id.encode("utf-8")).hexdigest()
        assert keys.product_hash(product_id) == digest[:12]
    assert len(keys.product_hash("x")) == keys.HASH_LENGTH == 12


def test_aws_value_class_keeps_ascii_at_sign_and_replaces_fullwidth():
    at, fullwidth_at = chr(0x40), chr(0xFF20)
    assert at == "@" and ord(fullwidth_at) == 0xFF20
    assert keys.aws_value(f"plots{at}parks") == f"plots{at}parks"
    assert keys.aws_value(f"plots{fullwidth_at}parks") == "plots_parks"
    assert keys.databricks_value(f"a{at}b") == f"a{at}b"
    assert keys.databricks_value(f"a{fullwidth_at}b") == "a_b"
    # Unicode letters are kept: AWS accepts them.
    assert keys.aws_value("caf\u00e9 plots") == "caf\u00e9 plots"


@pytest.mark.parametrize("contract", [{}, {"name": "Garden plots"}, {"id": "  "}, {"id": None}])
def test_a_contract_with_no_id_gets_no_keys_not_a_name_or_a_placeholder(contract):
    values = keys.attribution_values(contract, env="prod")
    assert values.product_id is None and values.product_hash is None
    assert values.as_dict() == {"fluid_env": "prod"}
    for cloud in keys.CLOUDS:
        written = keys.tags_for(cloud, contract, env="prod")
        assert {k.lower() for k in written} == {"fluid_env"}, cloud  # no id, hash or old spelling
    assert keys.NO_ID_REASON == "the contract has no id"


def test_every_old_spelling_is_kept_on_the_cloud_that_carried_it():
    expected = {
        "aws": {"fluid_contract", "fluid:contract:id", "fluid:contract_id"},
        "gcp": {"fluid_contract", "fluid_contract_id", "fluid-contract-id"},
        "snowflake": {"FLUID_CONTRACT_ID"},
        "databricks": {"fluid_product"},
    }
    for cloud, names in expected.items():
        assert set(keys.legacy_tags(cloud, keys.attribution_values(CONTRACT))) == names
        assert names <= set(keys.tags_for(cloud, CONTRACT))
        assert names.isdisjoint(keys.tags_for(cloud, CONTRACT, legacy=False))
    assert {s.key for s in keys.LEGACY_SPELLINGS} == set(keys.LEGACY_KEY_NAMES)
    assert "FLUID_CONTRACT_ID" in keys.DEPRECATION_NOTE
    assert keys.LEGACY_KEPT_FOR in keys.DEPRECATION_NOTE
    assert not any(ch.isdigit() for ch in keys.LEGACY_KEPT_FOR)  # no release number is decided


def test_legacy_values_are_the_ones_forge_wrote_before():
    aws = keys.aws_tags(CONTRACT)
    assert aws["fluid_contract"] == "Gold_Garden_Plots"  # the OpenTofu identifier
    assert aws["fluid:contract:id"] == "Gold.Garden_Plots"  # the exact id
    assert keys.gcp_labels(CONTRACT)["fluid-contract-id"] == "gold-garden_plots"


def test_missing_keys_names_what_a_resource_lacks():
    values = keys.attribution_values(CONTRACT, env="prod")
    full = keys.tags_for("aws", CONTRACT, env="prod")
    assert keys.missing_keys("aws", full, values) == ()
    partial = {k: v for k, v in full.items() if k != "fluid_env"}
    assert keys.missing_keys("aws", partial, values) == ("fluid_env",)
    # A run with no environment does not expect the key.
    assert keys.missing_keys("aws", partial) == ()


def test_an_unknown_cloud_is_refused():
    with pytest.raises(ValueError, match="no attribution rules"):
        keys.tags_for("azure", CONTRACT)


def test_a_command_that_learns_its_environment_late_sets_it_and_loses_it_when_it_ends():
    @keys.environment_from_args
    def run(args, logger):
        assert keys.resolve_environment() is None
        keys.set_environment("prod")
        inside = keys.tags_for("aws", CONTRACT)["fluid_env"]
        keys.set_environment("  ")
        return inside, keys.resolve_environment()

    class Args:
        env = None

    assert run(Args(), None) == ("prod", None)
    assert keys.resolve_environment() is None
