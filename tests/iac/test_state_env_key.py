# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""One contract applied to two environments keeps two states.

Measured on 0.46.0: ``resolve_state_target`` gave ``--env dev`` and ``--env prod`` of
one contract the same workdir (``.fluid/iac/<provider>/<id>/``) and the same default
remote key (``fluid/<id>/<provider>/terraform.tfstate``), so the second apply planned
against the first one's resources. These pins are offline: the location an
environment's state is kept at, the grammar of an environment name, and where the
environment comes from. ``test_state_env_owner.py`` runs the move of state kept before
environments had a location of their own.
"""

from __future__ import annotations

import argparse
import logging
from pathlib import Path

import pytest

from fluid_build.cli._apply_opentofu_engine import _applied_env, _state_env, resolve_state_target
from fluid_build.cli._common import CLIError
from fluid_build.iac.backend import default_state_key, parse_backend, state_env

pytestmark = pytest.mark.unit

_CID = "library.loans"
_CONTRACT = {"id": _CID, "name": "Loans"}
_PACKAGED = {"id": _CID, "packaging": {"mode": "isolated"}}
_EXAMPLE = (
    Path(__file__).resolve().parents[2] / "examples" / "aws-s3-glue-athena" / "contract.fluid.yaml"
)


def _args(tmp_path: Path, env=None, flag=None, **extra) -> argparse.Namespace:
    return argparse.Namespace(state_backend=flag, workspace_dir=str(tmp_path), env=env, **extra)


@pytest.fixture(autouse=True)
def _no_ambient_backend(monkeypatch):
    monkeypatch.delenv("FLUID_STATE_BACKEND", raising=False)


# --- the location -----------------------------------------------------------


def test_two_environments_get_two_local_workdirs(tmp_path):
    dev = resolve_state_target(_args(tmp_path, "dev"), _CONTRACT, "databricks")
    prod = resolve_state_target(_args(tmp_path, "prod"), _CONTRACT, "databricks")
    assert dev.workdir == tmp_path / ".fluid" / "iac" / "databricks" / "library_loans" / "dev"
    assert prod.workdir == tmp_path / ".fluid" / "iac" / "databricks" / "library_loans" / "prod"
    assert dev.location != prod.location
    assert dev.env == "dev" and prod.env == "prod"


def test_no_environment_keeps_the_workdir_and_the_location_it_always_had(tmp_path):
    target = resolve_state_target(_args(tmp_path), _CONTRACT, "databricks")
    assert target.workdir == tmp_path / ".fluid" / "iac" / "databricks" / "library_loans"
    assert target.location == f"local: {target.workdir / 'terraform.tfstate'}"
    assert target.env is None


def test_two_environments_get_two_remote_keys_from_a_bucket_only_spec(tmp_path, monkeypatch):
    monkeypatch.setenv("FLUID_STATE_BACKEND", "s3://library-state")
    dev = resolve_state_target(_args(tmp_path, "dev"), _CONTRACT, "aws")
    prod = resolve_state_target(_args(tmp_path, "prod"), _CONTRACT, "aws")
    plain = resolve_state_target(_args(tmp_path), _CONTRACT, "aws")
    assert dev.backend == {
        "s3": {"bucket": "library-state", "key": f"fluid/{_CID}/aws/dev/terraform.tfstate"}
    }
    assert prod.backend["s3"]["key"] == f"fluid/{_CID}/aws/prod/terraform.tfstate"
    assert plain.backend["s3"]["key"] == f"fluid/{_CID}/aws/terraform.tfstate"


def test_a_packaging_contract_on_the_flag_gets_the_environment_segment(tmp_path):
    target = resolve_state_target(_args(tmp_path, "prod", "s3://ci-state"), _PACKAGED, "aws")
    assert target.backend["s3"]["key"] == "fluid/library_loans/aws/prod/terraform.tfstate"


def test_a_gcs_prefix_names_the_environment_too(tmp_path, monkeypatch):
    monkeypatch.setenv("FLUID_STATE_BACKEND", "gcs://team-state")
    target = resolve_state_target(_args(tmp_path, "prod"), _CONTRACT, "gcp")
    assert target.backend == {"gcs": {"bucket": "team-state", "prefix": f"fluid/{_CID}/gcp/prod"}}


def test_an_explicit_key_is_never_changed_by_the_environment(tmp_path):
    spec = "s3://ci-state/ours/loans.tfstate"
    target = resolve_state_target(_args(tmp_path, "prod", spec), _CONTRACT, "aws")
    assert target.backend == {"s3": {"bucket": "ci-state", "key": "ours/loans.tfstate"}}
    # The workdir is still the environment's own: it holds the init and the plan files.
    assert target.workdir.name == "prod"
    gcs = resolve_state_target(_args(tmp_path, "prod", "gcs://ci-state/ours"), _CONTRACT, "gcp")
    assert gcs.backend == {"gcs": {"bucket": "ci-state", "prefix": "ours"}}


def test_the_shared_legacy_key_never_takes_the_environment(tmp_path):
    target = resolve_state_target(_args(tmp_path, "prod", "s3://ci-state"), _CONTRACT, "aws")
    assert target.backend["s3"]["key"] == "fluid/terraform.tfstate"


def test_the_environment_joins_the_key_after_the_provider():
    key = default_state_key(_PACKAGED, provider="aws", env="prod")
    assert key == "fluid/library_loans/aws/prod/terraform.tfstate"
    assert (
        default_state_key(_PACKAGED, provider="aws") == "fluid/library_loans/aws/terraform.tfstate"
    )
    assert default_state_key(_CONTRACT, per_contract=True, provider="aws", env="qa") == (
        f"fluid/{_CID}/aws/qa/terraform.tfstate"
    )


def test_an_environment_without_a_provider_is_refused():
    with pytest.raises(ValueError, match="provider"):
        default_state_key(_PACKAGED, env="prod")


def test_parse_backend_keeps_the_call_shape_a_host_asserts():
    """A host's call: an explicit key, ``per_contract_default`` and ``provider``, no environment."""
    block = parse_backend(
        "s3://acme-state/fluid/org-a/bronze.telco.voice_cdr/aws/terraform.tfstate?region=eu-west-1",
        {"id": "bronze.telco.voice_cdr"},
        per_contract_default=True,
        provider="aws",
    )
    assert block == {
        "s3": {
            "bucket": "acme-state",
            "key": "fluid/org-a/bronze.telco.voice_cdr/aws/terraform.tfstate",
            "region": "eu-west-1",
        }
    }


# --- the name -------------------------------------------------------------


@pytest.mark.parametrize(
    "name", ["dev", "prod", "Prod", "prod.eu", "a..b", "1-stage", "qa_2", "x" * 64, "a-b.c_d"]
)
def test_the_names_publish_accepts_name_a_state(name):
    assert state_env(name) == name


@pytest.mark.parametrize(
    "name",
    [
        "",
        ".",
        "..",
        "../x",
        "a/b",
        "a\\b",
        "a\x00b",
        "prod\n",
        "pro d",
        "prod+eu",
        ".hidden",
        "-x",
        "x" * 65,
        "default",
        "Default",
        "tfplan",
        "TFPLAN",
        "main.tf.json",
        "terraform.tfstate",
        "terraform.tfstate.d",
        "C:prod",
    ],
)
def test_a_name_that_is_not_one_safe_segment_is_refused_never_sanitised(name):
    with pytest.raises(ValueError, match="cannot name a state location"):
        state_env(name)


def test_the_refusal_prints_a_control_character_escaped():
    with pytest.raises(ValueError) as raised:
        state_env("prod\nforged: line")
    assert "\n" not in str(raised.value)


@pytest.mark.parametrize("name", ["..", "a/b", "prod+eu", "default", "tfplan"])
def test_an_apply_with_a_bad_environment_stops_before_it_initialises_anything(tmp_path, name):
    with pytest.raises(CLIError) as raised:
        resolve_state_target(_args(tmp_path, name), _CONTRACT, "aws")
    assert raised.value.event == "apply_state_env_invalid"
    assert "Nothing was initialised" in raised.value.context["error"]
    assert raised.value.suggestions  # the fix: rename the environment
    assert not (tmp_path / ".fluid").exists()


# --- where the environment comes from ---------------------------------------


def test_the_flag_names_the_environment():
    assert _state_env(argparse.Namespace(env="prod", bundle=None, contract="c.yaml")) == "prod"


def test_no_flag_and_no_bundle_is_no_environment():
    assert _state_env(argparse.Namespace(env=None, bundle=None, contract="c.yaml")) is None
    assert _state_env(argparse.Namespace(env="", bundle=None, contract="c.yaml")) is None


def test_a_bundle_names_the_environment_it_was_built_for(tmp_path):
    from fluid_build.cli import bundle as bundle_cmd

    contract = _EXAMPLE
    out = tmp_path / "b.tgz"
    args = argparse.Namespace(contract=str(contract), env="prod", out=str(out), format="tgz")
    assert bundle_cmd.run(args, logging.getLogger("test")) == 0
    assert _state_env(argparse.Namespace(env=None, bundle=str(out), contract="plan.json")) == "prod"
    assert _state_env(argparse.Namespace(env=None, bundle=None, contract=str(out))) == "prod"


def test_a_bundle_that_cannot_be_read_refuses_where_the_report_field_stays_blank(tmp_path):
    broken = tmp_path / "broken.tgz"
    broken.write_bytes(b"not a gzip tarball")
    args = argparse.Namespace(env=None, bundle=str(broken), contract="plan.json")
    # The run report and the credential scope keep reading "no environment"...
    assert _applied_env(args) is None
    # ...but state is keyed by the environment, so the same read error refuses.
    with pytest.raises(CLIError) as raised:
        _state_env(args)
    assert raised.value.event == "apply_state_env_unreadable"
    assert str(broken) in raised.value.context["error"]
    assert "Nothing was initialised" in raised.value.context["error"]
    assert raised.value.suggestions


def test_the_flag_wins_over_an_unreadable_bundle(tmp_path):
    broken = tmp_path / "broken.tgz"
    broken.write_bytes(b"x")
    args = argparse.Namespace(env="qa", bundle=str(broken), contract="plan.json")
    assert _state_env(args) == "qa"
