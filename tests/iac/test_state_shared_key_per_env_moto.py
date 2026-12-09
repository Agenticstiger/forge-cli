# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``--env`` with a bucket-only ``--state-backend`` and a contract without ``packaging``.

Measured on real S3: every environment resolved to ``fluid/terraform.tfstate``, so a
``--env prod`` apply planned to destroy what ``--env dev`` had created, and only the
data-loss gate stopped it. An environment now keeps the contract's own key, as a
bucket-only ``FLUID_STATE_BACKEND`` gives one. State already at the shared key moves
only on the operator's answer, and only when a plan of this contract against it
destroys nothing, since every contract without a packaging block shares that key.

Everything here is real ``tofu`` against moto (the state bucket, and the product's S3
bucket and Glue tables). Skipped unless ``tofu`` is on PATH and moto's ``server`` extra
is installed.
"""

from __future__ import annotations

import argparse
import base64
import json
import logging
import re
from pathlib import Path
from typing import Any, Dict, Optional, Sequence
from urllib.parse import urlparse

import httpx
import pytest
import yaml

from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.cli._common import CLIError
from fluid_build.iac import encryption, runner
from fluid_build.iac import state_migration as mig
from fluid_build.testing.cli import run_fluid

# The moto server holding one state bucket, and the readers of what is in it.
from .test_iac_state_key_migration_moto import (  # noqa: F401 - moto is a fixture
    _STATE_BUCKET,
    _addresses,
    _have_moto_server,
    _keys,
    _object,
    moto,
)

pytestmark = [pytest.mark.integration, pytest.mark.provider, pytest.mark.aws]
pytestmark.append(
    pytest.mark.skipif(
        runner.tofu_path() is None or not _have_moto_server(),
        reason="needs `tofu` on PATH + moto server extra (pip install 'moto[server]')",
    )
)

_LOG = logging.getLogger("test.iac.state_shared_key")
_SPEC = f"s3://{_STATE_BUCKET}"
_SHARED = "fluid/terraform.tfstate"
_CID = "library.loans"


def _key(env: str, cid: str = _CID) -> str:
    return f"fluid/{cid}/aws/{env}/terraform.tfstate"


@pytest.fixture(autouse=True)
def _unencrypted_state(monkeypatch):
    monkeypatch.setenv("FLUID_STATE_ENCRYPTION", "")


def _expose(table: str, database: str, bucket: str) -> Dict[str, Any]:
    return {
        "exposeId": table,
        "kind": "table",
        "binding": {
            "platform": "aws",
            "format": "parquet",
            "location": {
                "database": database,
                "table": table,
                "bucket": bucket,
                "path": f"bronze/{table}/",
            },
        },
        "contract": {"schema": [{"name": "id", "type": "VARCHAR", "required": True}]},
    }


def _project(
    root: Path,
    *,
    cid: str = _CID,
    tables: Sequence[str] = ("loans",),
    name: str = "loans",
) -> Path:
    """A contract without a ``packaging`` block. Its ``dev`` overlay changes nothing; its
    ``prod`` overlay gives prod a database and a bucket of its own."""
    database, bucket = f"library_{name}", f"library-{name}-data"
    root.mkdir(parents=True, exist_ok=True)
    contract = {
        "fluidVersion": "0.7.5",
        "kind": "DataProduct",
        "id": cid,
        "name": f"Library {name}",
        "domain": "Library",
        "metadata": {"layer": "Bronze", "owner": {"team": "library-desk"}},
        "exposes": [_expose(table, database, bucket) for table in tables],
    }
    (root / "contract.fluid.yaml").write_text(yaml.safe_dump(contract, sort_keys=False))
    (root / "overlays").mkdir(exist_ok=True)
    (root / "overlays" / "dev.yaml").write_text("{}\n")
    prod = {
        "exposes": [
            {
                "exposeId": table,
                "binding": {
                    "location": {"database": f"{database}_prod", "bucket": f"{bucket}-prod"}
                },
            }
            for table in tables
        ]
    }
    (root / "overlays" / "prod.yaml").write_text(yaml.safe_dump(prod, sort_keys=False))
    return root


def _apply(
    project: Path, env: Optional[str] = None, *, owner: Optional[str] = None, dry_run=False
) -> None:
    args = argparse.Namespace(
        contract=str(project / "contract.fluid.yaml"),
        env=env,
        provider=None,
        workspace_dir=str(project),
        state_backend=_SPEC,
        dry_run=dry_run,
        allow_data_loss=False,
        no_verify_plan_binding=True,
        state_owner_env=owner,
    )
    assert engine.apply_via_opentofu(args, _LOG) == 0


def _refused(project: Path, env: str, **kwargs: Any) -> CLIError:
    with pytest.raises(CLIError) as raised:
        _apply(project, env, **kwargs)
    return raised.value


def _printed(capsys) -> str:
    # The console wraps long lines; the checks read the text unwrapped.
    return capsys.readouterr().out.replace("\n", "")


def test_dev_then_prod_keep_two_states_and_prod_destroys_nothing(moto, tmp_path, capfd):
    """The measured case, through the real CLI."""
    project = _project(tmp_path / "loans")
    for env in ("dev", "prod"):
        code, out, err = run_fluid(
            capfd,
            "apply",
            str(project / "contract.fluid.yaml"),
            "--env",
            env,
            "--state-backend",
            _SPEC,
            "--workspace-dir",
            str(project),
            "--yes",
        )
        assert code == 0, out + err
        assert "tofu plan: +3 ~0 -0" in out.replace("\n", ""), out
    assert _keys(moto) == {_key("dev"), _key("prod")}


def test_state_at_the_shared_key_is_asked_about_then_copied(moto, tmp_path, capsys):
    project = _project(tmp_path / "loans")
    _apply(project)  # no --env: the shared key, as before
    shared = _object(moto, _SHARED)
    capsys.readouterr()

    asked = _refused(project, "dev")
    assert asked.event == "state_env_owner_unknown"
    assert "holds the state of every contract without a packaging block" in asked.context["error"]
    assert "the usual answer is default" in asked.context["error"]
    fixes = " ".join(asked.suggestions)
    assert "--state-backend <the same>" in fixes and "--state-owner-env default" in fixes
    assert _keys(moto) == {_SHARED}

    # A dry run with the answer reads the shared key and writes nothing.
    _apply(project, "dev", owner="dev", dry_run=True)
    dry = _printed(capsys)
    assert f"read from s3://{_STATE_BUCKET}/{_SHARED}" in dry
    assert re.search(r"tofu plan: \+\d+ ~\d+ -0(?!\d)", dry), dry
    assert _keys(moto) == {_SHARED} and _object(moto, _SHARED) == shared

    _apply(project, "dev", owner="dev")
    moved = _printed(capsys)
    assert f"state move:  moved {len(shared['resources'])} resource(s)" in moved
    # The cleanup hint warns that other contracts may keep state at that key.
    assert "shared by every contract without a packaging block" in moved
    assert _object(moto, _SHARED) == shared  # left where it was
    assert _addresses(_object(moto, _key("dev"))) == _addresses(shared)

    _apply(project, "dev")  # answered once
    assert "state move:" not in _printed(capsys)


def _recorded_during_the_check(monkeypatch, endpoint: str) -> list:
    """What reaches the cloud while the check runs, from moto's request recorder."""
    calls: list = []
    check = mig.refuse_undeclared_resources

    def recorded(*args: Any) -> None:
        httpx.post(f"{endpoint}/moto-api/recorder/reset-recording").raise_for_status()
        httpx.post(f"{endpoint}/moto-api/recorder/start-recording").raise_for_status()
        try:
            check(*args)
        finally:
            httpx.post(f"{endpoint}/moto-api/recorder/stop-recording").raise_for_status()
            log = httpx.get(f"{endpoint}/moto-api/recorder/download-recording").text
            calls.extend(json.loads(line) for line in log.splitlines() if line)

    monkeypatch.setattr(mig, "refuse_undeclared_resources", recorded)
    return calls


def test_the_check_reads_the_state_and_no_resource_of_it(moto, tmp_path, monkeypatch):
    """No refresh, no lock, no write: only the state object is read, besides the identity
    call the AWS provider makes to configure itself (it needs no permission)."""
    project = _project(tmp_path / "loans")
    _apply(project)
    calls = _recorded_during_the_check(monkeypatch, moto)

    _apply(project, "dev", owner="dev")

    assert calls, "the check ran and was recorded"
    for call in calls:
        path = urlparse(call["url"]).path
        body = call.get("body") or ""
        if call.get("body_encoded"):
            body = base64.b64decode(body).decode("utf-8", "replace")
        if "Action=GetCallerIdentity" in body:
            continue
        assert call["method"] in ("GET", "HEAD"), (call["method"], path)
        assert path.split("/")[1] == _STATE_BUCKET, (call["method"], path)


def test_prod_cannot_claim_the_state_dev_took(moto, tmp_path, capsys):
    project = _project(tmp_path / "loans")
    _apply(project)
    _apply(project, "dev", owner="dev")
    keys = _keys(moto)
    capsys.readouterr()

    asked = _refused(project, "prod")
    assert asked.event == "state_env_owner_unknown"
    assert "state of dev" in asked.context["error"]  # the evidence line
    for dry_run in (True, False):
        claimed = _refused(project, "prod", owner="prod", dry_run=dry_run)
        assert claimed.event == "state_env_shared_undeclared"
        # prod declares other names, so dev's three objects are not its.
        assert "3 resource(s) this contract does not declare" in claimed.context["error"]
        assert _keys(moto) == keys

    _apply(project, "prod", owner="dev")
    assert "tofu plan: +3 ~0 -0" in _printed(capsys)
    assert _key("prod") in _keys(moto)


def test_another_contract_s_state_at_the_shared_key_is_never_copied(moto, tmp_path, capsys):
    members = _project(tmp_path / "members", cid="library.members", name="members")
    _apply(members)  # the shared key now holds the members product
    shared = _object(moto, _SHARED)
    loans = _project(tmp_path / "loans")
    capsys.readouterr()

    refused = _refused(loans, "dev", owner="dev")

    assert refused.event == "state_env_shared_undeclared"
    assert "3 resource(s) this contract does not declare" in refused.context["error"]
    fixes = " ".join(refused.suggestions)
    assert "tofu state mv" in fixes and "--state-owner-env <another environment>" in fixes
    # Never a resource of the other contract: not in the error, not in the output.
    said = refused.context["error"] + fixes + capsys.readouterr().out
    for name in ("library_members", "library-members-data", "aws_s3_bucket", "aws_glue"):
        assert name not in said
    assert _keys(moto) == {_SHARED} and _object(moto, _SHARED) == shared

    _apply(loans, "dev", owner="default")
    assert "tofu plan: +3 ~0 -0" in _printed(capsys)
    assert _object(moto, _SHARED) == shared
    assert _keys(moto) == {_SHARED, _key("dev")}


def test_a_resource_this_contract_removed_stops_the_copy(moto, tmp_path):
    project = _project(tmp_path / "loans", tables=("loans", "returns"))
    _apply(project)
    shared = _object(moto, _SHARED)
    _project(project, tables=("loans",))  # the contract drops a table

    refused = _refused(project, "dev", owner="dev")

    assert refused.event == "state_env_shared_undeclared"
    assert "1 resource(s) this contract does not declare" in refused.context["error"]
    assert _keys(moto) == {_SHARED} and _object(moto, _SHARED) == shared


def test_fluid_plan_runs_the_same_check_before_it_copies(moto, tmp_path, capfd, monkeypatch):
    members = _project(tmp_path / "members", cid="library.members", name="members")
    _apply(members)
    loans = _project(tmp_path / "loans")
    monkeypatch.chdir(loans)  # fluid plan keeps its workdir under the current directory
    capfd.readouterr()

    code, out, err = run_fluid(
        capfd,
        "plan",
        str(loans / "contract.fluid.yaml"),
        "--tofu",
        "--env",
        "dev",
        "--state-backend",
        _SPEC,
        "--state-owner-env",
        "dev",
        "--out",
        str(loans / "plan.json"),
    )

    assert code != 0, out + err
    assert "this contract does not declare" in (out + err).replace("\n", " ")
    assert _keys(moto) == {_SHARED}
    assert not (loans / "plan.json").exists()


@pytest.mark.skipif(
    (runner.tofu_version() or (0,)) < encryption.MIN_TOFU_VERSION,
    reason="state encryption needs OpenTofu 1.13 or newer",
)
def test_the_check_reads_an_encrypted_shared_state_with_the_run_s_key(moto, tmp_path, monkeypatch):
    monkeypatch.setenv("FLUID_STATE_ENCRYPTION", "pbkdf2+env://FLUID_TEST_STATE_PASSPHRASE")
    monkeypatch.setenv(
        "FLUID_TEST_STATE_PASSPHRASE", "library-test-passphrase-9f3a"  # pragma: allowlist secret
    )
    project = _project(tmp_path / "loans", tables=("loans", "returns"))
    _apply(project)
    assert "encrypted_data" in _object(moto, _SHARED)

    _project(project, tables=("loans",))
    refused = _refused(project, "dev", owner="dev")
    # Counted, so the encrypted state was read: not "could not be checked".
    assert refused.event == "state_env_shared_undeclared"
    assert "1 resource(s) this contract does not declare" in refused.context["error"]
    assert _keys(moto) == {_SHARED}

    _project(project, tables=("loans", "returns"))
    _apply(project, "dev", owner="dev")
    moved = _object(moto, _key("dev"))
    assert "encrypted_data" in moved and "resources" not in moved


def test_the_answer_through_fluid_plan_copies_and_its_saved_plan_applies(
    moto, tmp_path, capfd, monkeypatch
):
    """The command the question gives: ``plan --tofu`` with the answer deploys nothing, and
    the plan it saves applies into the environment."""
    project = _project(tmp_path / "loans")
    _apply(project)
    shared = _object(moto, _SHARED)
    monkeypatch.chdir(project)  # fluid plan keeps its workdir under the current directory
    capfd.readouterr()
    flags = ["--state-backend", _SPEC]

    code, out, err = run_fluid(
        capfd, "plan", "contract.fluid.yaml", "--tofu", "--env", "dev", *flags,
        "--state-owner-env", "dev", "--out", "plan.json",
    )  # fmt: skip
    assert code == 0, out + err
    assert "state move:  moved" in out.replace("\n", "")
    assert _addresses(_object(moto, _key("dev"))) == _addresses(shared)
    assert _object(moto, _SHARED) == shared

    code, out, err = run_fluid(capfd, "apply", "plan.json", *flags, "--yes")
    assert code == 0, out + err
    assert _object(moto, _SHARED) == shared
