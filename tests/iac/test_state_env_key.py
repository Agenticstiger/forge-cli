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
import json
import logging
from dataclasses import replace
from pathlib import Path

import pytest

from fluid_build.cli._apply_opentofu_engine import (
    StateTarget,
    _applied_env,
    _env_state_error,
    _name_planned_env,
    _state_env,
    resolve_state_target,
)
from fluid_build.cli._common import CLIError
from fluid_build.iac import state_migration as mig
from fluid_build.iac.backend import (
    default_state_key,
    envless_default_backend,
    parse_backend,
    state_env,
)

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


def test_a_bucket_only_flag_keys_each_environment_by_the_contract(tmp_path):
    """Measured on real S3: the key every contract without packaging shares took no
    environment, so a --env prod apply planned against the state --env dev wrote."""
    dev = resolve_state_target(_args(tmp_path, "dev", "s3://ci-state"), _CONTRACT, "aws")
    prod = resolve_state_target(_args(tmp_path, "prod", "s3://ci-state"), _CONTRACT, "aws")
    assert dev.backend == {
        "s3": {"bucket": "ci-state", "key": f"fluid/{_CID}/aws/dev/terraform.tfstate"}
    }
    assert prod.backend["s3"]["key"] == f"fluid/{_CID}/aws/prod/terraform.tfstate"
    # The shared key is where the state was: asked about, never planned against.
    shared = {"s3": {"bucket": "ci-state", "key": "fluid/terraform.tfstate"}}
    assert dev.old_backends == (shared,)
    assert dev.shared_backend == shared


def test_a_bucket_only_flag_without_an_environment_keeps_the_shared_key(tmp_path):
    plain = resolve_state_target(_args(tmp_path, flag="s3://ci-state"), _CONTRACT, "aws")
    assert plain.backend == {"s3": {"bucket": "ci-state", "key": "fluid/terraform.tfstate"}}
    assert plain.old_backends == ()
    assert plain.shared_backend is None


def test_the_flag_and_the_variable_give_an_environment_the_same_key(tmp_path, monkeypatch):
    flag = resolve_state_target(_args(tmp_path, "prod", "s3://ci-state"), _CONTRACT, "aws")
    monkeypatch.setenv("FLUID_STATE_BACKEND", "s3://ci-state")
    variable = resolve_state_target(_args(tmp_path, "prod"), _CONTRACT, "aws")
    assert flag.backend == variable.backend
    # The variable's old key is the contract's own, which nobody shares.
    assert variable.shared_backend is None


def test_the_region_of_a_bucket_only_flag_follows_the_environment_s_key(tmp_path):
    target = resolve_state_target(
        _args(tmp_path, "prod", "s3://ci-state?region=eu-west-1"), _CONTRACT, "aws"
    )
    assert target.backend["s3"] == {
        "bucket": "ci-state",
        "key": f"fluid/{_CID}/aws/prod/terraform.tfstate",
        "region": "eu-west-1",
    }
    assert target.shared_backend["s3"]["region"] == "eu-west-1"


def test_a_bucket_only_gcs_flag_gives_each_environment_the_contract_s_prefix(tmp_path):
    dev = resolve_state_target(_args(tmp_path, "dev", "gcs://ci-state"), _CONTRACT, "gcp")
    assert dev.backend == {"gcs": {"bucket": "ci-state", "prefix": f"fluid/{_CID}/gcp/dev"}}
    # The shared state was at the bucket's root, under no prefix.
    assert dev.old_backends == ({"gcs": {"bucket": "ci-state"}},)
    assert dev.shared_backend == {"gcs": {"bucket": "ci-state"}}
    plain = resolve_state_target(_args(tmp_path, flag="gcs://ci-state"), _CONTRACT, "gcp")
    assert plain.backend == {"gcs": {"bucket": "ci-state"}}


def test_a_packaging_contract_s_old_key_is_its_own(tmp_path):
    target = resolve_state_target(_args(tmp_path, "prod", "s3://ci-state"), _PACKAGED, "aws")
    assert target.shared_backend is None


@pytest.mark.parametrize(
    "contract",
    [_CONTRACT, {"id": _CID, "packaging": {"mode": "nonsense"}}],
    ids=["no-packaging", "malformed-packaging"],
)
def test_an_environment_never_takes_the_shared_key(contract):
    """A block that does not parse falls back to the shared key without an environment
    (the emitter reports it right after); with one it must not share either."""
    assert default_state_key(contract, provider="aws", env="qa") == (
        f"fluid/{_CID}/aws/qa/terraform.tfstate"
    )
    assert default_state_key(contract, provider="aws") == "fluid/terraform.tfstate"


def test_an_environment_with_no_contract_to_name_is_refused_not_shared():
    with pytest.raises(ValueError, match="contract"):
        default_state_key(None, provider="aws", env="qa")
    with pytest.raises(ValueError, match="contract"):
        parse_backend("s3://ci-state", provider="aws", env="qa")
    # An explicit key needs no contract, and no environment still means the shared key.
    assert parse_backend("s3://ci-state/ours.tfstate", provider="aws", env="qa") == {
        "s3": {"bucket": "ci-state", "key": "ours.tfstate"}
    }
    assert default_state_key(None) == "fluid/terraform.tfstate"


@pytest.mark.parametrize("cid", ["library loans", "..", "a/b", None])
def test_a_flag_run_with_an_environment_refuses_an_id_that_cannot_key_a_state(tmp_path, cid):
    with pytest.raises(CLIError) as raised:
        resolve_state_target(_args(tmp_path, "prod", "s3://ci-state"), {"id": cid}, "aws")
    assert raised.value.event == "apply_state_backend_invalid"
    assert raised.value.context["source"] == "--state-backend"
    assert "cannot name its own state" in raised.value.context["error"]


def test_a_recorded_prefix_is_not_mistaken_for_the_bucket_root(tmp_path):
    """The GCS shared state sits at the bucket's root: a workdir that recorded an
    environment's prefix must not read as one that recorded the root."""
    record = tmp_path / ".terraform" / "terraform.tfstate"
    record.parent.mkdir()
    config = {"bucket": "ci-state", "prefix": f"fluid/{_CID}/gcp/prod"}
    record.write_text(json.dumps({"backend": {"type": "gcs", "config": config}}))
    assert not mig.records_backend(tmp_path, {"gcs": {"bucket": "ci-state"}})
    assert mig.records_backend(tmp_path, {"gcs": config})
    record.write_text(
        json.dumps({"backend": {"type": "gcs", "config": {"bucket": "ci-state", "prefix": None}}})
    )
    assert mig.records_backend(tmp_path, {"gcs": {"bucket": "ci-state"}})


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


@pytest.mark.parametrize("env", [None, "prod"], ids=["host-call", "child-apply-with-env"])
def test_parse_backend_keeps_the_call_shape_a_host_asserts(env):
    """A host's call: an explicit key, ``per_contract_default`` and ``provider``, no
    environment. The apply it starts names one, and the key it was given stays as it is."""
    spec = "s3://acme-state/fluid/org-a/bronze.telco.voice_cdr/aws/terraform.tfstate"
    spec += "?region=eu-west-1"
    contract = {"id": "bronze.telco.voice_cdr"}
    named = {} if env is None else {"env": env}
    block = parse_backend(spec, contract, per_contract_default=True, provider="aws", **named)
    assert block == {
        "s3": {
            "bucket": "acme-state",
            "key": "fluid/org-a/bronze.telco.voice_cdr/aws/terraform.tfstate",
            "region": "eu-west-1",
        }
    }
    # Nothing to move or to ask about: the key never changes with the environment.
    old = envless_default_backend(
        spec, contract, per_contract_default=True, provider="aws", env=env or "prod"
    )
    assert old is None


# --- the refusals of the shared state ----------------------------------------

_SHARED_STATE = {"s3": {"bucket": "ci-state", "key": "fluid/terraform.tfstate"}}
_DEV_STATE = {"s3": {"bucket": "ci-state", "key": f"fluid/{_CID}/aws/dev/terraform.tfstate"}}
_ANSWER = "fluid plan <contract> --tofu --env dev --state-backend <the same> --state-owner-env"
# A run that carries --migrate-state-encryption is an apply: `fluid plan` has no such flag.
_APPLY_ANSWER = (
    "fluid apply <contract> --env dev --state-backend <the same> --migrate-state-encryption "
    "--state-owner-env"
)
_DEV_STATE_AT = f"s3://ci-state/fluid/{_CID}/aws/dev/terraform.tfstate"


def _ways_out(answer: str) -> list:
    return [
        f"If none of it is dev's, run: {answer} default (leaves it untouched and starts dev empty).",
        "If it is dev's but the contract changed since it was last applied, check out the version "
        f"applied last, run: {answer} dev (copies it), then apply the new version.",
        f"If it belongs to another environment, run: {answer} <another environment> "
        "(leaves it untouched and starts dev empty).",
        f"If only part of it is dev's, move that part to {_DEV_STATE_AT} yourself (`tofu state "
        "pull`, `tofu state mv -state-out`, `tofu state push`), then run this again.",
    ]


_WAYS_OUT = _ways_out(_ANSWER)


def _dev_refusal(tmp_path: Path, error: mig.StateMigrationError, **target_fields) -> CLIError:
    target = StateTarget(
        workdir=tmp_path,
        backend=_DEV_STATE,
        origin="--state-backend",
        env="dev",
        old_backends=(_SHARED_STATE,),
        shared_backend=_SHARED_STATE,
        **target_fields,
    )
    return _env_state_error(error, target, "apply")


def _found() -> mig.StateReconciliation:
    return mig.StateReconciliation(mig.NOTHING, _SHARED_STATE, _DEV_STATE, env="dev")


def test_the_undeclared_refusal_gives_counts_and_both_ways_out(tmp_path):
    refused = _dev_refusal(tmp_path, mig._shared_undeclared(_found(), 2, 1))
    assert refused.event == "state_env_shared_undeclared"
    assert refused.context["error"] == (
        "s3://ci-state/fluid/terraform.tfstate, which every contract without a packaging block "
        "shares, holds 2 resource(s) this contract does not declare for --env dev (another "
        "contract's, another environment's, or ones it removed) and 1 resource(s) that a plan of "
        f"this contract would replace. Copied to s3://ci-state/fluid/{_CID}/aws/dev/"
        "terraform.tfstate, the next apply of --env dev would destroy them, so nothing was moved "
        "and nothing was planned."
    )
    assert (refused.context["undeclared"], refused.context["replaced"]) == (2, 1)
    assert refused.suggestions == _WAYS_OUT


def test_the_unchecked_refusal_names_why_and_both_ways_out(tmp_path):
    why = "the read-only `tofu plan` exited 1"
    refused = _dev_refusal(tmp_path, mig._shared_unchecked(_found(), why))
    assert refused.event == "state_env_shared_unchecked"
    assert refused.context["error"] == (
        "s3://ci-state/fluid/terraform.tfstate, which every contract without a packaging block "
        "shares, could not be checked for resources this contract does not declare, so nothing "
        f"was moved to s3://ci-state/fluid/{_CID}/aws/dev/terraform.tfstate and nothing was "
        f"planned: {why}"
    )
    assert refused.suggestions == [
        f"To see what tofu says, copy {tmp_path / 'main.tf.json'} into an empty directory, point "
        "its backend at s3://ci-state/fluid/terraform.tfstate, and run `tofu init` and `tofu "
        "plan -refresh=false -lock=false` there.",
        *_WAYS_OUT,
    ]


@pytest.mark.parametrize("code", ["state_migration_ambiguous", "state_migration_probe_failed"])
def test_a_shared_state_that_cannot_be_read_or_told_offers_to_leave_it(tmp_path, code):
    refused = _dev_refusal(tmp_path, mig.StateMigrationError(code, "cannot tell"))
    assert refused.suggestions == [
        "If s3://ci-state/fluid/terraform.tfstate, which every contract without a packaging "
        f"block shares, is not this contract's, run: {_ANSWER} default (leaves it untouched and "
        "starts dev empty)."
    ]


def test_an_encrypted_run_over_a_plaintext_shared_state_offers_to_leave_it(tmp_path):
    # OpenTofu's own words for a plaintext state read under an encryption setting.
    failure = "`tofu state pull` failed: encountered unencrypted payload without a method"
    refused = _dev_refusal(
        tmp_path, mig.StateMigrationError("state_migration_probe_failed", failure)
    )
    assert refused.event == "opentofu_state_not_encrypted"
    assert refused.suggestions[-1].endswith(
        f"run: {_ANSWER} default (leaves it untouched and starts dev empty)."
    )


def test_the_question_about_the_shared_state_offers_default_first(tmp_path):
    found = replace(_found(), resources=3)
    refused = _dev_refusal(tmp_path, mig._owner_unknown(found, "aws", [], [], shared=True))
    assert refused.context["error"].endswith(
        "s3://ci-state/fluid/terraform.tfstate holds the state of every contract without a "
        "packaging block, so it may be another contract's: for a contract that never wrote "
        "there, the usual answer is default, which leaves it."
    )
    assert refused.suggestions[1] == (
        f"If this contract never wrote there, the usual answer is default: {_ANSWER} default "
        "(leaves it untouched and starts dev empty). A copy is refused unless a plan of this "
        "contract against it destroys nothing."
    )


# --- a run that migrates the state's encryption is answered on `fluid apply` -----------
#
# The flag is an apply's, so `fluid plan` cannot read the plaintext state a copy starts from:
# an answer given there would meet "unencrypted payload" again.

_MIGRATING = {"migrate_encryption": True}


def test_fluid_plan_has_no_flag_to_migrate_the_encryption(capsys):
    from fluid_build.cli import build_parser

    parser = build_parser()
    assert parser.parse_args(["apply", "c.fluid.yaml", "--migrate-state-encryption"])
    with pytest.raises(SystemExit):
        parser.parse_args(["plan", "c.fluid.yaml", "--tofu", "--migrate-state-encryption"])
    assert "unrecognized arguments: --migrate-state-encryption" in capsys.readouterr().err


def test_the_question_of_a_migrating_run_is_answered_on_apply(tmp_path):
    found = replace(_found(), resources=3)
    refused = _dev_refusal(
        tmp_path, mig._owner_unknown(found, "aws", [], [], shared=False), **_MIGRATING
    )
    leaves = "(leaves it untouched and starts dev empty)"
    assert refused.event == "state_env_owner_unknown"
    assert refused.suggestions[:4] == [
        "Answer once, from a terminal, and never put --state-owner-env in a pipeline: there it "
        "answers for whichever environment runs first after the upgrade. This run carries "
        "--migrate-state-encryption, which `fluid plan` does not take, so the answer goes on "
        "`fluid apply`, and that run goes on to apply.",
        f"If it is dev's, run: {_APPLY_ANSWER} dev (copies it to remote: {_DEV_STATE_AT}; the "
        "old one stays where it is).",
        f"If it belongs to another environment, run: {_APPLY_ANSWER} <that environment> {leaves}.",
        f"If it belongs to runs without --env, run: {_APPLY_ANSWER} default {leaves}.",
    ]
    assert not [line for line in refused.suggestions if "fluid plan <contract>" in line]


def test_the_shared_refusals_of_a_migrating_run_are_answered_on_apply_too(tmp_path):
    undeclared = _dev_refusal(tmp_path, mig._shared_undeclared(_found(), 2, 1), **_MIGRATING)
    assert undeclared.suggestions == _ways_out(_APPLY_ANSWER)

    unread = mig.StateMigrationError("state_migration_ambiguous", "cannot tell")
    assert _dev_refusal(tmp_path, unread, **_MIGRATING).suggestions == [
        "If s3://ci-state/fluid/terraform.tfstate, which every contract without a packaging "
        f"block shares, is not this contract's, run: {_APPLY_ANSWER} default (leaves it "
        "untouched and starts dev empty)."
    ]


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
        "fluid-drift.tfplan",
        "s3-endpoint.json",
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


# --- whether a sibling's state is a copy of the old one ------------------------

_DBX = 'provider["registry.opentofu.org/databricks/databricks"]'


def _job(name: str, object_id) -> dict:
    attributes = {} if object_id is None else {"id": object_id}
    return {
        "mode": "managed",
        "type": "databricks_job",
        "name": name,
        "provider": _DBX,
        "instances": [{"schema_version": 0, "attributes": attributes}],
    }


def _state(lineage: str, *resources: dict) -> mig.StateDoc:
    document = {"lineage": lineage, "serial": 1, "resources": list(resources)}
    return mig.parse_state(json.dumps(document))


def test_the_same_lineage_is_proof_of_a_copy():
    assert mig.same_lineage(_state("L", _job("a", None)), _state("L"))


def test_a_state_with_no_lineage_proves_nothing():
    assert not mig.same_lineage(_state("", _job("a", None)), _state(""))
    assert not mig.same_lineage(_state("L1"), _state("L2"))


def test_every_managed_object_of_the_old_state_must_be_in_the_other():
    old = _state("L1", _job("a", "1"), _job("b", "2"))
    assert (
        mig.shared_objects(old, _state("L2", _job("a", "1"), _job("b", "2"), _job("c", "3"))) == 2
    )
    assert mig.shared_objects(old, _state("L2", _job("a", "1"))) == 0
    assert mig.shared_objects(old, _state("L2", _job("a", "1"), _job("b", "9"))) == 0
    assert mig.shared_objects(old, _state("L2", _job("a", "1"), _job("renamed", "2"))) == 0


def test_data_sources_and_instances_without_an_id_are_not_objects():
    data = dict(_job("a", "1"), mode="data")
    assert mig.shared_objects(_state("L1", data), _state("L2", data)) == 0
    assert mig.shared_objects(_state("L1", _job("a", None)), _state("L2", _job("a", None))) == 0
    assert mig.shared_objects(_state("L1"), _state("L2", _job("a", "1"))) == 0


def test_an_index_key_and_a_module_are_part_of_the_address():
    one = dict(_job("a", "1"), module="module.one")
    two = dict(_job("a", "1"), module="module.two")
    assert mig.shared_objects(_state("L1", one), _state("L2", two)) == 0
    keyed = _job("a", "1")
    keyed["instances"][0]["index_key"] = "x"
    assert mig.shared_objects(_state("L1", keyed), _state("L2", _job("a", "1"))) == 0


# --- a saved plan carries its environment ---------------------------------------


def _plan(path: Path, env, *, source: Path = None) -> Path:
    metadata = {"env": env} if env else {}
    if source is not None:
        metadata["source_path"] = str(source)
    path.write_text(json.dumps({"contract_metadata": metadata, "contract": _CONTRACT}))
    return path


def test_a_saved_plan_keys_the_state_of_the_environment_it_was_made_for():
    """The environment of the plan the engine verified, not a second read of the file."""
    args = argparse.Namespace(env=None, bundle=None, contract="plan.json")
    _name_planned_env(args, {"contract_metadata": {"env": "prod"}})
    assert _state_env(args) == "prod"
    flagged = argparse.Namespace(env="qa", bundle=None, contract="plan.json")
    _name_planned_env(flagged, {"contract_metadata": {"env": "prod"}})
    assert _state_env(flagged) == "qa"
    for plain in ({"contract_metadata": {}}, {}, None):
        _name_planned_env(args, plain)
        assert _state_env(args) is None


def test_the_siblings_of_a_saved_plan_come_from_the_contract_it_was_made_from(
    tmp_path, monkeypatch
):
    source = tmp_path / "contract.fluid.yaml"
    source.write_text(f"id: {_CID}\n")
    (tmp_path / "overlays").mkdir()
    for env in ("dev", "prod"):
        (tmp_path / "overlays" / f"{env}.yaml").write_text("{}\n")
    plan = _plan(tmp_path / "plan.json", "prod", source=source)
    monkeypatch.setenv("FLUID_STATE_BACKEND", "s3://library-state")
    args = argparse.Namespace(
        env=None, bundle=None, contract=str(plan), state_backend=None, workspace_dir=str(tmp_path)
    )
    _name_planned_env(args, json.loads(plan.read_text()))
    target = resolve_state_target(args, _CONTRACT, "aws")
    assert target.env == "prod"
    assert [name for name, _ in target.siblings] == ["dev"]
    assert target.siblings[0][1]["s3"]["key"] == f"fluid/{_CID}/aws/dev/terraform.tfstate"


def test_the_contract_s_own_environments_are_siblings_without_a_file(tmp_path, monkeypatch):
    monkeypatch.setenv("FLUID_STATE_BACKEND", "s3://library-state")
    contract = {**_CONTRACT, "environments": {"dev": {}, "qa": {}, "prod": {}}}
    target = resolve_state_target(_args(tmp_path, "prod"), contract, "aws")
    assert [name for name, _ in target.siblings] == ["dev", "qa"]


def test_environments_that_cannot_be_listed_are_marked(tmp_path, monkeypatch):
    monkeypatch.setenv("FLUID_STATE_BACKEND", "s3://library-state")
    unlisted = resolve_state_target(_args(tmp_path, "prod"), _CONTRACT, "aws")
    assert unlisted.siblings_unlisted
    contract = tmp_path / "contract.fluid.yaml"
    contract.write_text(f"id: {_CID}\n")
    listed = resolve_state_target(_args(tmp_path, "prod", contract=str(contract)), _CONTRACT, "aws")
    assert not listed.siblings_unlisted and listed.siblings == ()


@pytest.mark.parametrize(
    "legacy",
    [
        {"s3": {"bucket": "b", "key": "k"}},
        {"gcs": {"bucket": "b", "prefix": "p"}},
        {"local": {"path": "/w/terraform.tfstate"}},
    ],
)
def test_the_removal_hint_of_an_environment_s_move_keeps_the_runs_without_one_in_mind(legacy):
    hint = mig.StateReconciliation(mig.MIGRATED, legacy, legacy, 1, env="prod").cleanup_hint()
    assert "nothing applies this contract without --env" in hint
    plain = mig.StateReconciliation(mig.MIGRATED, legacy, legacy, 1).cleanup_hint()
    assert "without --env" not in plain


# --- a GCS prefix gets an empty state just by being read ------------------------

_AWS = 'provider["registry.opentofu.org/hashicorp/aws"]'


def _old_locations(monkeypatch, tmp_path: Path, scheme: str):
    """``reconcile_env_state`` over two old locations: the first holds an empty state, as a
    GCS backend leaves one under a prefix it was only asked to read, the older one resources."""
    key = "prefix" if scheme == "gcs" else "key"
    first = {scheme: {"bucket": "b", key: "fluid/p/aws"}}
    older = {scheme: {"bucket": "b", key: "fluid/p"}}
    holds = _state("L", {**_job("shelf", "shelf-1"), "type": "aws_s3_bucket", "provider": _AWS})
    found = {"fluid/p/aws": _state("read-only-created"), "fluid/p": holds}
    monkeypatch.setattr(mig, "_pull", lambda workdir, env: mig.StateDoc("", 0, ()))
    monkeypatch.setattr(
        mig, "_probe", lambda tmp, block, env, encryption=None: found[block[scheme][key]]
    )
    return mig.reconcile_env_state(
        workdir=tmp_path,
        current={scheme: {"bucket": "b", key: "fluid/p/aws/prod"}},
        sources=[first, older],
        siblings=[],
        provider="aws",
        env_name="prod",
        owner=None,
        env={},
        migrate=True,
    )


def test_on_gcs_an_empty_state_does_not_hide_the_older_one(monkeypatch, tmp_path):
    with pytest.raises(mig.StateMigrationError) as raised:
        _old_locations(monkeypatch, tmp_path, "gcs")
    assert raised.value.code == "state_env_owner_unknown"
    assert "gcs://b/fluid/p holds 1 resource(s)" in str(raised.value)


def test_on_s3_an_emptied_state_hides_the_stale_one_behind_it(monkeypatch, tmp_path):
    assert _old_locations(monkeypatch, tmp_path, "s3").outcome == mig.NOTHING


@pytest.mark.parametrize(
    "actions, kept",
    [(["no-op"], True), (["read"], True), (["delete"], False), (["create"], False), (None, False)],
)
def test_only_a_plan_that_changes_no_resource_records_an_answer(actions, kept):
    plan = {"resource_changes": [{"address": "a.b", "change": {"actions": actions}}]}
    assert mig._changes_no_resource(plan) is kept
    assert mig._changes_no_resource({}) is True
