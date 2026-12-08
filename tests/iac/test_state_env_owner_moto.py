# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The environment's state move on a remote default key, against moto.

The local rows (``test_state_env_owner.py``) cover the question and its answers on a
state file. Here the old state is an S3 object at the key a release without environments
wrote (``fluid/<id>/<provider>/terraform.tfstate``, and before that ``fluid/<id>/terraform.tfstate``)
and every ``tofu`` call is real, against a moto S3: the refusal that names both keys, the copy
an answer makes (the old object stays), and the look for a copy an earlier answer already made
in a sibling environment. A remote copy gets a fresh lineage (OpenTofu writes it into an empty
key and its remote state clears the lineage it was given), so here a sibling holding the same
objects is evidence the question shows, and the operator's answer is taken.

Skipped unless ``tofu`` is on PATH and moto's ``server`` extra is installed.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
from pathlib import Path
from typing import Any, Dict, Iterator

import pytest

from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.cli._common import CLIError
from fluid_build.iac import runner
from fluid_build.iac import state_migration as mig

from .test_state_env_owner import _OLD, _doc, _job

pytestmark = [pytest.mark.integration, pytest.mark.provider, pytest.mark.aws]

_LOG = logging.getLogger("test.iac.state_env_owner_moto")
_BUCKET = "library-state"
_CID = "library.loans"
_ENVLESS = f"fluid/{_CID}/databricks/terraform.tfstate"
_OLDEST_KEY = f"fluid/{_CID}/terraform.tfstate"


def _have_moto_server() -> bool:
    try:
        from moto.server import ThreadedMotoServer  # noqa: F401

        return True
    except Exception:  # noqa: BLE001
        return False


pytestmark.append(
    pytest.mark.skipif(
        runner.tofu_path() is None or not _have_moto_server(),
        reason="needs `tofu` on PATH + moto server extra (pip install 'moto[server]')",
    )
)


@pytest.fixture
def moto(monkeypatch, tmp_path: Path) -> Iterator[str]:
    import httpx
    from moto.server import ThreadedMotoServer

    server = ThreadedMotoServer(port=0, verbose=False)
    server.start()
    try:
        _, port = server.get_host_and_port()
        endpoint = f"http://127.0.0.1:{port}"
        with contextlib.suppress(Exception):
            httpx.post(f"{endpoint}/moto-api/reset", timeout=5)
        for var in ("AWS_PROFILE", "AWS_SESSION_TOKEN", "FLUID_PROVIDER", "TF_WORKSPACE"):
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setenv("FLUID_STATE_BACKEND", f"s3://{_BUCKET}")
        monkeypatch.setenv("FLUID_STATE_ENCRYPTION", "")
        monkeypatch.setenv("AWS_ENDPOINT_URL", endpoint)
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")  # pragma: allowlist secret
        monkeypatch.setenv("AWS_REGION", "us-east-1")
        monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
        monkeypatch.setenv("AWS_CONFIG_FILE", "/dev/null")
        monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", "/dev/null")
        monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
        monkeypatch.chdir(tmp_path)
        _s3(endpoint).create_bucket(Bucket=_BUCKET)
        yield endpoint
    finally:
        server.stop()


def _s3(endpoint: str):
    import boto3

    return boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id="testing",
        aws_secret_access_key="testing",  # pragma: allowlist secret
        region_name="us-east-1",
    )


class _Remote:
    def __init__(self, endpoint: str, root: Path) -> None:
        self.s3 = _s3(endpoint)
        self.root = root
        self.contract_path = root / "contract.fluid.yaml"
        self.contract_path.write_text(f"id: {_CID}\n", encoding="utf-8")
        for env in ("dev", "prod", "qa"):
            overlay = root / "overlays" / f"{env}.yaml"
            overlay.parent.mkdir(exist_ok=True)
            overlay.write_text("{}\n", encoding="utf-8")

    def put(self, key: str, doc: Any) -> None:
        body = doc if isinstance(doc, str) else json.dumps(doc)
        self.s3.put_object(Bucket=_BUCKET, Key=key, Body=body.encode())

    def get(self, key: str) -> Dict[str, Any]:
        return json.loads(self.s3.get_object(Bucket=_BUCKET, Key=key)["Body"].read())

    def keys(self) -> set:
        return {o["Key"] for o in self.s3.list_objects_v2(Bucket=_BUCKET).get("Contents", [])}

    def key_of(self, env: str) -> str:
        return f"fluid/{_CID}/databricks/{env}/terraform.tfstate"

    def run(self, env: str, owner=None, *, migrate=True, ask="apply", spec=None):
        import argparse

        args = argparse.Namespace(
            env=env,
            state_backend=spec,
            workspace_dir=str(self.root),
            state_owner_env=owner,
            migrate_state_encryption=False,
            contract=str(self.contract_path),
        )
        target = engine.resolve_state_target(args, {"id": _CID}, "databricks")
        target.workdir.mkdir(parents=True, exist_ok=True)
        (target.workdir / "main.tf.json").write_text(
            json.dumps({"terraform": {"backend": target.backend}}), encoding="utf-8"
        )
        env_vars = dict(os.environ)
        assert runner.tofu_init(str(target.workdir), env=env_vars).ok
        return target, engine.reconcile_state_key(
            target, "databricks", env_vars, _LOG, migrate=migrate, ask=ask
        )


@pytest.fixture
def remote(moto, tmp_path) -> _Remote:
    return _Remote(moto, tmp_path)


def _refusal(remote: _Remote, env: str, owner=None, **kw) -> CLIError:
    with pytest.raises(CLIError) as raised:
        remote.run(env, owner, **kw)
    return raised.value


def test_without_an_answer_both_keys_are_named_and_nothing_is_written(remote):
    remote.put(_ENVLESS, _OLD)
    err = _refusal(remote, "prod")
    assert err.event == "state_env_owner_unknown"
    assert f"s3://{_BUCKET}/{_ENVLESS}" in err.context["error"]
    assert f"s3://{_BUCKET}/{remote.key_of('prod')}" in err.context["error"]
    assert remote.keys() == {_ENVLESS}
    assert "job-1" not in err.context["error"]


def test_the_answer_copies_the_object_and_the_old_one_stays(remote):
    remote.put(_ENVLESS, _OLD)
    _, outcome = remote.run("prod", "prod")
    assert outcome.outcome == mig.MIGRATED
    assert remote.keys() >= {_ENVLESS, remote.key_of("prod")}
    old_ids = mig._managed_ids(remote.get(_ENVLESS)["resources"])
    assert mig._managed_ids(remote.get(remote.key_of("prod"))["resources"]) == old_ids
    _, again = remote.run("prod", "prod")
    assert again.outcome == mig.CURRENT


def test_the_key_from_before_the_provider_joined_it_is_asked_about_too(remote):
    remote.put(_OLDEST_KEY, _OLD)
    err = _refusal(remote, "prod")
    assert f"s3://{_BUCKET}/{_OLDEST_KEY}" in err.context["error"]
    _, outcome = remote.run("prod", "prod")
    assert outcome.outcome == mig.MIGRATED
    assert _OLDEST_KEY in remote.keys()


def test_the_environment_less_key_is_looked_at_before_the_older_one(remote):
    remote.put(_ENVLESS, _OLD)
    remote.put(_OLDEST_KEY, _doc("22222222-stale", _job("stale", "job-0")))
    err = _refusal(remote, "prod")
    assert f"s3://{_BUCKET}/{_ENVLESS}" in err.context["error"]


def test_another_environment_s_answer_leaves_both_keys_unread(remote):
    remote.put(_ENVLESS, "not a state document")
    _, outcome = remote.run("prod", "dev")
    assert outcome.outcome == mig.LEFT
    assert remote.keys() == {_ENVLESS, remote.key_of("prod")}  # only the kept answer
    assert remote.get(remote.key_of("prod"))["resources"] == []


def test_after_prod_s_copy_dev_is_asked_with_the_evidence(remote):
    remote.put(_ENVLESS, _OLD)
    remote.run("prod", "prod")
    # OpenTofu gives a remote copy a fresh lineage, so only its objects show it.
    assert remote.get(remote.key_of("prod"))["lineage"] != _OLD["lineage"]

    err = _refusal(remote, "dev")

    assert err.event == "state_env_owner_unknown"
    prod = f"s3://{_BUCKET}/{remote.key_of('prod')}"
    assert f"The state of prod ({prod}) holds the same 2 object(s)" in err.context["error"]
    assert "job-1" not in err.context["error"] + " ".join(err.suggestions)
    assert remote.key_of("dev") not in remote.keys()

    _, left = remote.run("dev", "prod")  # it was copied to prod
    assert left.outcome == mig.LEFT
    assert remote.get(remote.key_of("dev"))["resources"] == []  # only the kept answer


def test_same_named_objects_elsewhere_do_not_stop_the_environment_s_own_claim(remote):
    """Separate workspaces holding the same names: the claim is taken and copied."""
    remote.put(_ENVLESS, _OLD)
    remote.put(
        remote.key_of("qa"), _doc("66666666-qa", _job("loans", "job-1"), _job("alerts", "alert-1"))
    )
    assert "holds the same 2 object(s)" in _refusal(remote, "dev").context["error"]

    _, outcome = remote.run("dev", "dev")

    assert outcome.outcome == mig.MIGRATED
    assert remote.key_of("dev") in remote.keys()


def test_an_object_prod_replaced_since_the_copy_means_dev_is_asked(remote):
    remote.put(_ENVLESS, _OLD)
    remote.run("prod", "prod")
    prod = remote.get(remote.key_of("prod"))
    prod["resources"][0]["instances"][0]["attributes"]["id"] = "job-replaced"
    prod["serial"] += 1
    remote.put(remote.key_of("prod"), prod)
    assert _refusal(remote, "dev").event == "state_env_owner_unknown"


def test_a_fresh_sibling_that_shares_one_object_is_not_a_copy(remote):
    remote.put(_ENVLESS, _OLD)
    remote.put(remote.key_of("qa"), _doc("88888888-qa", _job("grant", "job-1")))
    err = _refusal(remote, "dev")
    assert err.event == "state_env_owner_unknown"
    assert "holds the same" not in err.context["error"]


def test_a_sibling_that_cannot_be_read_still_asks_and_is_named(remote):
    remote.put(_ENVLESS, _OLD)
    remote.put(remote.key_of("prod"), "not a state document")
    err = _refusal(remote, "dev")
    assert err.event == "state_env_owner_unknown"
    assert "state of prod could not be read" in err.context["error"]


def test_an_explicit_key_is_no_question(remote):
    remote.put(_ENVLESS, _OLD)
    target, outcome = remote.run("prod", spec=f"s3://{_BUCKET}/ours/loans.tfstate")
    assert outcome is None
    assert target.backend["s3"]["key"] == "ours/loans.tfstate"


def test_the_read_only_pass_asks_the_same_question_and_writes_nothing(remote):
    remote.put(_ENVLESS, _OLD)
    err = _refusal(remote, "prod", migrate=False, ask="read")
    assert err.event == "state_env_owner_unknown"
    assert err.suggestions[-1] == "Then run this command again."
    assert remote.keys() == {_ENVLESS}


def test_an_emptied_environment_less_key_hides_the_stale_one_behind_it(remote):
    """The provider's move left the older object in place: it is not offered again."""
    remote.put(_ENVLESS, _doc("33333333-emptied"))
    remote.put(_OLDEST_KEY, _OLD)
    _, outcome = remote.run("prod")
    assert outcome.outcome == mig.NOTHING
    assert remote.key_of("prod") not in remote.keys()


def test_the_run_after_a_dry_run_reconfigures_the_backend_it_recorded(remote):
    remote.put(_ENVLESS, _OLD)
    target, outcome = remote.run("prod", "prod", migrate=False)
    assert outcome.outcome == mig.PENDING
    env = dict(os.environ)
    # What the dry run does: the module on the old key, initialised in the env's workdir.
    (target.workdir / "main.tf.json").write_text(
        json.dumps({"terraform": {"backend": outcome.legacy}}), encoding="utf-8"
    )
    assert runner.tofu_init(str(target.workdir), env=env, reconfigure=True).ok
    assert engine.recorded_legacy_backend(target)
    (target.workdir / "main.tf.json").write_text(
        json.dumps({"terraform": {"backend": target.backend}}), encoding="utf-8"
    )
    init = runner.tofu_init(
        str(target.workdir), env=env, reconfigure=engine.recorded_legacy_backend(target)
    )
    assert init.ok, init.stderr


def test_a_leave_answer_is_kept_at_the_environment_s_key(remote):
    remote.put(_ENVLESS, _OLD)
    remote.run("prod", "default")
    assert remote.get(remote.key_of("prod"))["resources"] == []
    _, outcome = remote.run("prod")  # a pipeline's run: no answer, not asked
    assert outcome.outcome == mig.LEFT and outcome.recorded
    assert remote.get(_ENVLESS)["lineage"] == _OLD["lineage"]
