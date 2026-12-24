# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Two contracts, or two environments, never plan against one OpenTofu state unnoticed.

``loans-v1`` and ``loans_v1`` lead to one state location: always for local state, and for a
remote key when one of them has a ``packaging`` block. Measured before the check: the second
one's ``tofu plan`` ran against the first one's resources. The runs here go through
``apply_via_opentofu`` with only the ``tofu`` calls replaced, so no binary and no cloud is
needed; the rest pins what :mod:`fluid_build.iac.state_owner` reads, provider by provider.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shlex
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
import yaml

from fluid_build.attribution.keys import product_hash, tags_for
from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.cli._common import CLIError
from fluid_build.iac import runner, state_migration, target_identity
from fluid_build.iac.state_migration import MIGRATED, StateReconciliation

pytestmark = [
    pytest.mark.unit,
    pytest.mark.provider,
    pytest.mark.usefixtures("in_a_scratch_directory"),
]

_LOG = logging.getLogger("test.state_owner")
_DASH, _UNDERSCORE = "loans-v1", "loans_v1"
_FOLDER = Path(".fluid") / "iac" / "aws" / "loans_v1"


@pytest.fixture(autouse=True)
def _no_ambient_settings(monkeypatch):
    for name in ("FLUID_STATE_BACKEND", "FLUID_STATE_ENCRYPTION", "TF_WORKSPACE", "FLUID_ENV"):
        monkeypatch.delenv(name, raising=False)


def _contract(cid: str, **extra: Any) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.5",
        "kind": "DataProduct",
        "id": cid,
        "name": "Loans",
        "domain": "Library",
        "metadata": {"layer": "Silver", "owner": {"team": "lending"}},
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {
                    "platform": "aws",
                    "format": "parquet",
                    "location": {"bucket": "library-hall", "path": "loans/"},
                },
                "contract": {"schema": [{"name": "loan_id", "type": "VARCHAR"}]},
            }
        ],
        **extra,
    }


def _resource(kind: str, name: str, attributes: Dict[str, Any], mode: str = "managed"):
    """One resource as ``tofu state pull`` prints it."""
    provider = 'provider["registry.opentofu.org/hashicorp/aws"]'
    return {
        "mode": mode,
        "type": kind,
        "name": name,
        "provider": provider,
        "instances": [{"attributes": {"id": name, **attributes}}],
    }


def _bucket(cid: str, name: str = "hall") -> Dict[str, Any]:
    return _resource("aws_s3_bucket", name, {"tags": tags_for("aws", {"id": cid})})


def _glue_table(cid: str, name: str = "loans") -> Dict[str, Any]:
    parameters = {"managed_by": "fluid", "fluid_product_id": cid}
    return _resource("aws_glue_catalog_table", name, {"parameters": parameters})


def _state_machine(cid: str, name: str = "etl") -> Dict[str, Any]:
    return _resource("aws_sfn_state_machine", name, {"tags": tags_for("aws", {"id": cid})})


class _Tofu:
    """The ``tofu`` calls of a run: one state, and a plan that removes ``deletes`` of it."""

    def __init__(self, monkeypatch, state: List[Dict[str, Any]], deletes: List[str] = ()) -> None:
        self.calls: List[str] = []
        self.state, self.deletes = state, list(deletes)
        self.module: Optional[str] = None
        #: What is at a remote key, where it is not ``state``.
        self.remote: Dict[str, List[Dict[str, Any]]] = {}

        def _unexpected(args, **_kw):
            raise AssertionError(f"unexpected tofu {' '.join(args)}")

        monkeypatch.setattr(runner, "_run", _unexpected)
        monkeypatch.setattr(runner, "tofu_path", lambda: "/usr/bin/tofu")
        monkeypatch.setattr(runner, "require_tofu_version", lambda: None)
        monkeypatch.setattr(runner, "tofu_init", self._init)
        monkeypatch.setattr(runner, "tofu_state_pull", self._pull)
        monkeypatch.setattr(runner, "tofu_state_list", lambda *a, **k: self._addresses())
        monkeypatch.setattr(runner, "tofu_state_resources", lambda *a, **k: [])
        monkeypatch.setattr(runner, "tofu_prior_state_resources", lambda *a, **k: [])
        monkeypatch.setattr(
            runner, "tofu_import", lambda *a, **k: runner.TofuResult("import", 1, "", "absent")
        )
        monkeypatch.setattr(runner, "tofu_plan", self._plan)
        monkeypatch.setattr(runner, "tofu_show_plan", self._show)
        monkeypatch.setattr(runner, "tofu_apply", self._apply)
        monkeypatch.setattr(engine, "native_actions", lambda contract, logger, **_: [])

    def _addresses(self) -> List[str]:
        return [f"{r['type']}.{r['name']}" for r in self.state]

    def _init(self, workdir, **_kw):
        self.module = (Path(workdir) / "main.tf.json").read_text(encoding="utf-8")
        local = Path(workdir) / "terraform.tfstate"
        if local.exists():
            local.write_text(self._document() or "{}", encoding="utf-8")
        return runner.TofuResult("init", 0, "", "")

    def _document(self, resources: Optional[List[Dict[str, Any]]] = None) -> str:
        """``resources``, the run's own by default, as state; nothing for an empty list."""
        held = self.state if resources is None else resources
        return json.dumps({"lineage": "l-1", "serial": 3, "resources": held}) if held else ""

    def _pull(self, workdir, *, env=None):
        """The state of the backend the module in ``workdir`` names, as OpenTofu finds it."""
        self.calls.append("state pull")
        module = json.loads((Path(workdir) / "main.tf.json").read_text(encoding="utf-8"))
        backend = module.get("terraform", {}).get("backend") or {}
        if "s3" in backend:
            key = backend["s3"]["key"]
            text = self._document(self.remote.get(key, self.state))
        else:
            path = Path((backend.get("local") or {}).get("path") or workdir)
            path = path / "terraform.tfstate" if path.is_dir() else path
            text = path.read_text(encoding="utf-8") if path.exists() else ""
            if "encrypted_data" in text or (Path(workdir) / "terraform.tfstate.d").exists():
                text = self._document()
        return runner.TofuResult("state-pull", 0, text, "")

    def _plan(self, workdir, **_kw):
        self.calls.append("plan")
        events: List[Dict[str, Any]] = [
            {
                "type": "planned_change",
                "change": {
                    "action": "delete",
                    "resource": {"addr": address, "resource_type": address.split(".")[0]},
                },
            }
            for address in self.deletes
        ]
        changes = {"add": 0, "change": 0, "remove": len(self.deletes)}
        events.append({"type": "change_summary", "changes": changes})
        return runner.TofuResult("plan", 0, "", "", events=events)

    def _show(self, workdir, **_kw):
        self.calls.append("show plan")
        return {
            "resource_changes": [
                {
                    "address": address,
                    "mode": "managed",
                    "type": resource["type"],
                    "change": {
                        "actions": ["delete"] if address in self.deletes else ["no-op"],
                        "before": resource["instances"][0]["attributes"],
                        "after": None,
                    },
                }
                for address, resource in zip(self._addresses(), self.state, strict=True)
            ]
        }

    def _apply(self, workdir, **_kw):
        self.calls.append("apply")
        summary = {"type": "change_summary", "changes": {"add": 0, "change": 0, "remove": 0}}
        return runner.TofuResult("apply", 0, "", "", events=[summary])


def _run(
    root: Path,
    contract: Dict[str, Any],
    *,
    flag: Optional[str] = None,
    env: Optional[str] = None,
    dry_run: bool = True,
    allow_data_loss: bool = False,
    state_owner_env: Optional[str] = None,
) -> int:
    path = root / f"{contract['id']}.fluid.yaml"
    path.write_text(yaml.safe_dump(contract), encoding="utf-8")
    args = argparse.Namespace(
        contract=str(path),
        env=env,
        provider=None,
        workspace_dir=str(root),
        state_backend=flag,
        dry_run=dry_run,
        allow_data_loss=allow_data_loss,
        state_owner_env=state_owner_env,
    )
    return engine.apply_via_opentofu(args, _LOG, contract=contract)


def _local_state(root: Path, env: str = "") -> Path:
    """State an earlier apply left in the folder both ids lead to."""
    workdir = root / _FOLDER / env
    workdir.mkdir(parents=True, exist_ok=True)
    (workdir / "terraform.tfstate").write_text("{}", encoding="utf-8")
    return workdir


def _refused(*args: Any, **kwargs: Any) -> CLIError:
    with pytest.raises(CLIError) as caught:
        _run(*args, **kwargs)
    return caught.value


# --------------------------------------------------------------------------- two contracts


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry-run", "apply"])
@pytest.mark.parametrize("holder, second", [(_DASH, _UNDERSCORE), (_UNDERSCORE, _DASH)])
def test_local_state_of_the_twin_is_refused_before_the_plan(
    tmp_path, monkeypatch, holder, second, dry_run
):
    _local_state(tmp_path)
    tofu = _Tofu(monkeypatch, [_bucket(holder)])
    refused = _refused(tmp_path, _contract(second), dry_run=dry_run)
    assert refused.event == "state_of_another_contract"
    assert repr(holder) in refused.context["error"] and repr(second) in refused.context["error"]
    assert str(tmp_path / _FOLDER) in refused.context["error"]
    assert "--workspace-dir" in refused.suggestions[0]
    assert "plan" not in tofu.calls
    assert not (tmp_path / _FOLDER / ".fluid-contract").exists()


_PACKAGED = {"packaging": {"mode": "isolated"}}


@pytest.mark.parametrize(
    "holder, second, extra",
    [
        # With a packaging block the flag keys state by the folded id, without one an
        # environment keys it by the id as written: one key.
        (_UNDERSCORE, _DASH, _PACKAGED),
        (_DASH, _UNDERSCORE, {}),
        (_DASH, _UNDERSCORE, _PACKAGED),
    ],
)
def test_remote_state_of_the_twin_is_refused_before_the_plan(
    tmp_path, monkeypatch, holder, second, extra
):
    tofu = _Tofu(monkeypatch, [_bucket(holder)])
    refused = _refused(tmp_path, _contract(second, **extra), flag="s3://library-state", env="dev")
    key = "s3://library-state/fluid/loans_v1/aws/dev/terraform.tfstate"
    assert refused.event == "state_of_another_contract"
    assert key in refused.context["error"] and repr(holder) in refused.context["error"]
    assert refused.suggestions[1].endswith(f"--state-backend {key}")
    # A spelled location gets no environment of its own: the way out must say so.
    assert "with --env dev" in refused.suggestions[0]
    assert "--workspace-dir" in refused.suggestions[0]
    assert "for every environment" in refused.suggestions[2]
    assert "plan" not in tofu.calls


@pytest.mark.parametrize("second", [_DASH, _UNDERSCORE])
def test_the_remote_way_out_is_a_location_that_works(tmp_path, monkeypatch, second):
    other = _UNDERSCORE if second == _DASH else _DASH
    tofu = _Tofu(monkeypatch, [_bucket(other)])
    contract = _contract(second, **_PACKAGED)
    refused = _refused(tmp_path, contract, flag="s3://library-state?region=eu-west-1")
    location = shlex.split(refused.suggestions[0].split("--state-backend ", 1)[1])[0]
    assert "/fluid/loans_v1/" not in location and location.endswith("?region=eu-west-1")
    tofu.state = []
    assert _run(tmp_path, contract, flag=location) == 0
    assert json.loads(tofu.module)["terraform"]["backend"]["s3"]["bucket"] == "library-state"


def test_encrypted_local_state_is_read_through_tofu(tmp_path, monkeypatch):
    workdir = _local_state(tmp_path)
    tofu = _Tofu(monkeypatch, [_bucket(_DASH)])
    sealed = json.dumps({"lineage": "l-1", "serial": 3, "encrypted_data": "c2VhbGVk"})
    monkeypatch.setattr(
        runner,
        "tofu_init",
        lambda *a, **k: (
            (workdir / "terraform.tfstate").write_text(sealed, encoding="utf-8"),
            runner.TofuResult("init", 0, "", ""),
        )[1],
    )
    assert _refused(tmp_path, _contract(_UNDERSCORE)).event == "state_of_another_contract"
    assert "state pull" in tofu.calls


def test_the_folder_is_printed_in_full(tmp_path, monkeypatch):
    """An apply of a contract elsewhere moves there: a relative path would name another folder
    where the command was typed."""
    monkeypatch.chdir(tmp_path)
    args = argparse.Namespace(state_backend=None, workspace_dir=None, env=None)
    workdir = _local_state(Path("."))
    (workdir / ".fluid-contract").write_text("loans-v1\n", encoding="utf-8")
    with pytest.raises(CLIError) as caught:
        engine.resolve_state_target(args, _contract(_UNDERSCORE), "aws")
    record = os.path.join(os.getcwd(), str(_FOLDER), ".fluid-contract")
    assert f"rm -f {shlex.quote(record)} " in caught.value.suggestions[1]


def test_the_refusal_quotes_no_value_of_the_state(tmp_path, monkeypatch):
    _local_state(tmp_path)
    resource = _bucket(_DASH)
    resource["instances"][0]["attributes"]["policy"] = "a-value-of-the-state"
    _Tofu(monkeypatch, [resource])
    refused = _refused(tmp_path, _contract(_UNDERSCORE))
    assert "a-value-of-the-state" not in f"{refused.context} {refused.suggestions}"


# --------------------------------------------------------------------------- nobody else


def _quiet(tmp_path, monkeypatch, capsys, cid, state, **kwargs) -> _Tofu:
    """The run plans, and says nothing about whose the state is."""
    tofu = _Tofu(monkeypatch, state)
    assert _run(tmp_path, _contract(cid), **kwargs) == 0
    assert "plan" in tofu.calls
    said = " ".join(capsys.readouterr().out.split())
    assert "another contract" not in said and "one state location" not in said
    return tofu


@pytest.mark.parametrize("cid", [_DASH, _UNDERSCORE, "library.loans-v1", "Loans"])
def test_a_contract_with_its_own_state_notices_nothing(tmp_path, monkeypatch, capsys, cid):
    from fluid_build.iac.naming import safe_ident

    workdir = tmp_path / ".fluid" / "iac" / "aws" / safe_ident(cid)
    workdir.mkdir(parents=True)
    (workdir / "terraform.tfstate").write_text("{}", encoding="utf-8")
    _quiet(tmp_path, monkeypatch, capsys, cid, [_bucket(cid), _glue_table(cid)])


@pytest.mark.parametrize("flag", [None, "s3://library-state"], ids=["local", "remote"])
def test_nothing_differs_from_a_run_without_the_check(tmp_path, monkeypatch, capsys, flag):
    """A plan that removes nothing: the module, the calls and every printed line."""
    runs = []
    for place_of in (lambda *a, **k: None, engine.place_of):
        monkeypatch.setattr(engine, "place_of", place_of)
        _local_state(tmp_path)
        tofu = _Tofu(monkeypatch, [_bucket(_UNDERSCORE), _glue_table(_UNDERSCORE)])
        contract = _contract(_UNDERSCORE, **_PACKAGED)
        assert _run(tmp_path, contract, flag=flag) == 0
        calls = [call for call in tofu.calls if call != "state pull"]
        runs.append((tofu.module, calls, capsys.readouterr().out))
    assert runs[0] == runs[1]


def test_a_renamed_contract_goes_on(tmp_path, monkeypatch, capsys):
    """Everything in the state names the id before the rename, which leads somewhere else."""
    _local_state(tmp_path)
    _quiet(tmp_path, monkeypatch, capsys, _UNDERSCORE, [_bucket("lending"), _glue_table("lending")])


def test_an_adopted_table_that_names_the_old_product_goes_on(tmp_path, monkeypatch, capsys):
    """``--adopt-tables`` leaves a Glue table's parameters as they are, the old id in them."""
    _local_state(tmp_path)
    _quiet(tmp_path, monkeypatch, capsys, _DASH, [_glue_table("desk.returns")])


@pytest.mark.parametrize(
    "state",
    [
        [],
        [_resource("aws_iam_role_policy", "p", {"policy": "{}"})],
        [_resource("aws_s3_bucket", "b", {"tags": None})],
        [_resource("kafka_topic", "loans", {"name": "loans"})],
        # Read, not managed: another product's bucket this one only looks up.
        [_resource("aws_s3_bucket", "pool", {"tags": {"fluid_product_id": _DASH}}, mode="data")],
    ],
)
def test_a_state_that_names_nobody_goes_on(tmp_path, monkeypatch, capsys, state):
    _local_state(tmp_path)
    _quiet(tmp_path, monkeypatch, capsys, _UNDERSCORE, state)


def test_an_explicit_key_is_never_read(tmp_path, monkeypatch, capsys):
    key = "s3://library-state/fluid/loans_v1/aws/terraform.tfstate"
    tofu = _quiet(tmp_path, monkeypatch, capsys, _UNDERSCORE, [_bucket(_DASH)], flag=key)
    assert "state pull" not in tofu.calls


def test_an_id_no_other_folds_onto_is_never_read(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("FLUID_STATE_BACKEND", "s3://library-state")
    tofu = _quiet(tmp_path, monkeypatch, capsys, _DASH, [_bucket(_DASH)])
    # The one read is the move from an older key's, which every default key makes.
    assert tofu.calls.count("state pull") == 1


# --------------------------------------------------------------------------- both


_BOTH = [_bucket(_UNDERSCORE), _bucket(_DASH, "archive"), _state_machine(_DASH)]


def test_a_state_that_names_both_is_said_once_and_goes_on(tmp_path, monkeypatch, capsys):
    _local_state(tmp_path)
    tofu = _Tofu(monkeypatch, _BOTH)
    assert _run(tmp_path, _contract(_UNDERSCORE)) == 0
    said = " ".join(capsys.readouterr().out.split())
    assert "plan" in tofu.calls and said.count("name another contract") == 1
    assert "2 of 'loans-v1'" in said


@pytest.mark.parametrize("recorded", [True, False], ids=["recorded", "not-recorded"])
def test_deleting_what_names_the_other_stops_before_the_apply(tmp_path, monkeypatch, recorded):
    """A state machine is not table data, so the data-loss gate alone let this one through."""
    _local_state(tmp_path)
    if recorded:
        (tmp_path / _FOLDER / ".fluid-contract").write_text(_UNDERSCORE + "\n", encoding="utf-8")
    tofu = _Tofu(monkeypatch, _BOTH, deletes=["aws_sfn_state_machine.etl"])
    refused = _refused(tmp_path, _contract(_UNDERSCORE), dry_run=False)
    assert refused.event == "state_removes_another_contract"
    error = refused.context["error"]
    assert "aws_sfn_state_machine.etl" in error
    assert repr(_DASH) in error and repr(_UNDERSCORE) in error
    assert "aws_s3_bucket" not in error
    # The way that deletes nothing comes first, the flag last.
    assert "tofu state rm" in refused.suggestions[0]
    assert "--allow-data-loss" in refused.suggestions[-1]
    assert "apply" not in tofu.calls


def test_the_stop_says_whose_a_table_is_before_the_data_loss_gate_speaks(tmp_path, monkeypatch):
    _local_state(tmp_path)
    _Tofu(monkeypatch, _BOTH, deletes=["aws_s3_bucket.archive"])
    refused = _refused(tmp_path, _contract(_UNDERSCORE), dry_run=False)
    assert refused.event == "state_removes_another_contract"


def test_the_flag_lets_the_delete_through_and_says_so(tmp_path, monkeypatch, capsys, caplog):
    _local_state(tmp_path)
    tofu = _Tofu(monkeypatch, _BOTH, deletes=["aws_sfn_state_machine.etl"])
    with caplog.at_level(logging.WARNING, logger=_LOG.name):
        contract = _contract(_UNDERSCORE)
        assert _run(tmp_path, contract, dry_run=False, allow_data_loss=True) == 0
    assert "apply" in tofu.calls
    assert "aws_sfn_state_machine.etl" in " ".join(capsys.readouterr().out.split())
    assert "name another contract" in caplog.text


def test_deleting_its_own_resource_is_the_data_loss_gates_alone(tmp_path, monkeypatch):
    _local_state(tmp_path)
    _Tofu(monkeypatch, _BOTH, deletes=["aws_s3_bucket.hall"])
    refused = _refused(tmp_path, _contract(_UNDERSCORE), dry_run=False)
    assert refused.event == "opentofu_data_loss_gate"


def _grant(name: str = "reader") -> Dict[str, Any]:
    """An access grant: it carries no tag, so it names nobody."""
    return _resource("aws_lakeformation_permissions", name, {"principal": "analyst"})


@pytest.mark.parametrize("recorded", [True, False], ids=["recorded", "not-recorded"])
def test_deleting_what_names_nobody_stops_in_a_state_that_holds_two(
    tmp_path, monkeypatch, recorded
):
    """It can be the other contract's, and the data-loss gate does not count a grant."""
    _local_state(tmp_path)
    if recorded:
        (tmp_path / _FOLDER / ".fluid-contract").write_text(_UNDERSCORE + "\n", encoding="utf-8")
    tofu = _Tofu(monkeypatch, [*_BOTH, _grant()], deletes=["aws_lakeformation_permissions.reader"])
    refused = _refused(tmp_path, _contract(_UNDERSCORE), dry_run=False)
    assert refused.event == "state_removes_another_contract"
    error = refused.context["error"]
    said = "1 resource(s) that name no contract, in a state that holds two: "
    assert said + "aws_lakeformation_permissions.reader" in error
    assert refused.context["other_contracts"] == [_DASH]
    assert "apply" not in tofu.calls
    assert any("still gives access" in fix for fix in refused.suggestions)


def test_dropping_a_grant_is_ordinary_where_the_state_holds_one_contract(tmp_path, monkeypatch):
    _local_state(tmp_path)
    state = [_bucket(_UNDERSCORE), _grant()]
    tofu = _Tofu(monkeypatch, state, deletes=["aws_lakeformation_permissions.reader"])
    assert _run(tmp_path, _contract(_UNDERSCORE), dry_run=False) == 0
    assert "apply" in tofu.calls


def _review(tmp_path, *changes, prior=None, flag=None, env=None, contract=None):
    """The review of a saved plan with ``changes``: ``(resource, actions)`` each."""
    from fluid_build.cli._apply_state_owner import review_removals

    args = argparse.Namespace(state_backend=flag, workspace_dir=str(tmp_path), env=env)
    target = engine.resolve_state_target(args, contract or _contract(_UNDERSCORE), "aws")
    target.workdir.mkdir(parents=True, exist_ok=True)
    held = [resource for resource, _ in changes] if prior is None else prior
    shown = {
        "prior_state": {
            "values": {
                "root_module": {
                    "resources": [
                        {
                            "mode": "managed",
                            "type": resource["type"],
                            "values": resource["instances"][0]["attributes"],
                        }
                        for resource in held
                    ]
                }
            }
        },
        "resource_changes": [
            {
                "address": f"{resource['type']}.{resource['name']}",
                "type": resource["type"],
                "change": {
                    "actions": actions,
                    "before": resource["instances"][0]["attributes"],
                },
            }
            for resource, actions in changes
        ],
    }
    removed = sum("delete" in actions for _, actions in changes)
    with pytest.raises(CLIError) as caught:
        review_removals(target, args, _LOG, {"remove": removed}, shown, {})
    return caught.value


_KEPT = [(_bucket(_UNDERSCORE), ["no-op"]), (_bucket(_DASH, "archive"), ["no-op"])]


def test_replacing_what_names_nobody_stops_too_and_is_not_forgotten(tmp_path):
    """The old object is deleted either way. This contract declares it: forgetting it would make
    the next plan create it again."""
    refused = _review(tmp_path, *_KEPT, (_grant(), ["delete", "create"]))
    assert "aws_lakeformation_permissions.reader" in refused.context["error"]
    assert not any("tofu state rm" in fix for fix in refused.suggestions)
    said = f"{_UNDERSCORE} declares these, and they name no contract: aws_lakeformation"
    assert said in refused.suggestions[0]
    both = _review(tmp_path, *_KEPT, (_grant(), ["create", "delete"]), (_grant("old"), ["delete"]))
    assert "aws_lakeformation_permissions.old" in both.suggestions[0]
    assert "aws_lakeformation_permissions.reader" not in both.suggestions[0]
    assert any("no contract: aws_lakeformation_permissions.reader." in f for f in both.suggestions)


def test_an_object_both_declare_has_no_command(tmp_path):
    """Each contract's copy of the state would keep it."""
    table = _glue_table(_DASH)
    refused = _review(tmp_path, *_KEPT, (table, ["delete", "create"]))
    first = refused.suggestions[0]
    assert f"{_UNDERSCORE} and {_DASH!r} both declare these: aws_glue_catalog_table.loans." in first
    assert "One object can have one owner" in first and "replaces the other contract's" in first
    assert not any("tofu state rm" in fix for fix in refused.suggestions)


def test_a_mixture_gets_the_command_for_what_is_only_deleted(tmp_path):
    refused = _review(
        tmp_path,
        *_KEPT,
        (_glue_table(_DASH), ["delete", "create"]),
        (_state_machine(_DASH), ["delete"]),
    )
    assert "aws_sfn_state_machine.etl" in refused.suggestions[0]
    assert "aws_glue_catalog_table.loans" not in refused.suggestions[0]
    assert any(
        "both declare these: aws_glue_catalog_table.loans." in f for f in refused.suggestions
    )


def test_what_names_an_unrelated_product_counts_as_nobodys(tmp_path):
    refused = _review(tmp_path, *_KEPT, (_glue_table("library.old-loans"), ["delete"]))
    assert "name no contract, in a state that holds two" in refused.context["error"]


def test_a_marker_set_to_the_new_id_ends_it(tmp_path):
    """After a rename an old table can keep the old id for good. The plan has read the corrected
    marker from the cloud; the state still has the old one."""
    refused = _review(tmp_path, *_KEPT, (_grant(), ["delete"]))
    (marker,) = [fix for fix in refused.suggestions if "renamed" in fix]
    assert f"fluid_product_id to {_UNDERSCORE}" in marker
    assert product_hash(_UNDERSCORE) in marker and "parameter of a Glue table" in marker
    corrected = [_bucket(_UNDERSCORE), _bucket(_UNDERSCORE, "archive"), _grant()]
    with pytest.raises(pytest.fail.Exception, match="DID NOT RAISE"):
        _review(tmp_path, *_KEPT, (_grant(), ["delete"]), prior=corrected)


def test_the_ways_on_never_name_another_id(tmp_path):
    """Every address is made from the id: with another one, all of it would be replaced."""
    refused = _review(tmp_path, *_KEPT, (_grant(), ["delete"]))
    assert not any("another id" in fix for fix in refused.suggestions)
    assert "Keep its id." in refused.suggestions[0]


def test_a_command_too_long_for_a_message_is_in_a_file_whole(tmp_path):
    grants = [(_grant(f"reader_{n}"), ["delete"]) for n in range(45)]
    refused = _review(tmp_path, *_KEPT, *grants)
    script = tmp_path / _FOLDER / "separate-state.sh"
    assert f"sh {script}" in refused.suggestions[0]
    assert "and 25 more" in refused.context["error"]
    text = script.read_text(encoding="utf-8")
    assert all(f"aws_lakeformation_permissions.reader_{n}" in text for n in range(45))
    assert script.stat().st_mode & 0o777 == 0o600
    assert subprocess.run(["sh", "-n", str(script)], check=False).returncode == 0


def test_an_address_is_quoted_for_the_shell(tmp_path):
    """And stays as it is: a key of ``for_each`` can hold braces."""
    for flag in (None, "s3://library-state", "gcs://library-state"):
        refused = _review(
            tmp_path,
            *_KEPT,
            (_grant('it["a {b} {} {0}"]'), ["delete"]),
            flag=flag,
            env="dev",
        )
        quoted = """'aws_lakeformation_permissions.it["a {b} {} {0}"]'"""
        assert refused.suggestions[0].count(quoted) == 1


def test_the_local_command_never_writes_over_a_state(tmp_path):
    """Run again after the contract has applied in its new folder, it would bring the old
    resources back."""
    first = _review(tmp_path, *_KEPT, (_grant(), ["delete"])).suggestions[0]
    command = first.split("then run: ", 1)[1].split("  Then ", 1)[0]
    (tmp_path / _FOLDER / "terraform.tfstate").write_text("old", encoding="utf-8")
    tofu = tmp_path / "bin" / "tofu"
    tofu.parent.mkdir()
    tofu.write_text("#!/bin/sh\nexit ${TOFU_RC:-0}\n", encoding="utf-8")
    tofu.chmod(0o755)
    new = tmp_path / "own project"
    env = {"PATH": f"{tofu.parent}:/usr/bin:/bin", "NEW": str(new)}
    state = new / _FOLDER / "terraform.tfstate"

    def run(**more: str) -> "subprocess.CompletedProcess[str]":
        return subprocess.run(
            ["sh", "-c", command], env={**env, **more}, capture_output=True, text=True, check=False
        )

    # A step that fails leaves no state there that still holds both.
    assert run(TOFU_RC="1").returncode != 0 and not state.exists()
    assert run().returncode == 0 and state.read_text(encoding="utf-8") == "old"
    state.write_text("applied since", encoding="utf-8")
    again = run()
    assert again.returncode != 0 and "Nothing was copied" in again.stderr
    assert state.read_text(encoding="utf-8") == "applied since"


@pytest.mark.parametrize("scheme", ["s3", "gcs"])
def test_the_remote_copy_goes_to_a_location_of_its_own(tmp_path, scheme):
    refused = _review(
        tmp_path,
        *_KEPT,
        (_grant(), ["delete"]),
        flag=f"{scheme}://library-state",
        env="dev",
        contract=_contract(_DASH, **_PACKAGED),
        prior=[_bucket(_UNDERSCORE), _bucket(_DASH)],
    )
    first = refused.suggestions[0]
    own, shared = "library-state/fluid/loans-v1/aws/dev", "library-state/fluid/loans_v1/aws/dev"
    if scheme == "s3":
        assert f"aws s3 cp s3://{shared}/terraform.tfstate copy.tfstate && tofu" in first
        # The last word writes only where there is no object.
        key = own.split("/", 1)[1]
        put = f"--bucket library-state --key {key}/terraform.tfstate --body copy.tfstate "
        assert f"aws s3api put-object {put}--if-none-match '*' || " in first
        assert f"--state-backend s3://{own}/terraform.tfstate and --env dev" in first
    else:
        assert f"gcloud storage cp gs://{shared}/default.tfstate copy.tfstate && tofu" in first
        put = f"--if-generation-match=0 copy.tfstate gs://{own}/default.tfstate"
        assert f"gcloud storage cp {put} || " in first
        assert f"--state-backend gcs://{own} and --env dev" in first
    # One workdir for both ids: OpenTofu would refuse the second location in it.
    assert "--workspace-dir" in first
    assert "Nothing was copied" in first
    # The shared state is only read: what goes wrong half way leaves it whole.
    assert first.count("tofu state rm -state=copy.tfstate") == first.count("tofu state rm") == 1


@pytest.mark.parametrize("why", ["workspace", "encrypted"])
def test_no_command_where_it_would_copy_the_wrong_state(tmp_path, monkeypatch, why):
    if why == "workspace":
        monkeypatch.setenv("TF_WORKSPACE", "blue")
    else:
        monkeypatch.setenv(
            "FLUID_STATE_ENCRYPTION", "aws-kms://arn:aws:kms:eu-west-1:111122223333:key/k"
        )
    first = _review(tmp_path, *_KEPT, (_grant(), ["delete"])).suggestions[0]
    assert "There is no command here" in first and "&&" not in first


@pytest.mark.parametrize(
    "state, event",
    [
        (_BOTH, "state_removes_another_contract"),
        # Nothing of a twin's in the state: the gates that were there decide, as before.
        ([_bucket(_UNDERSCORE)], "opentofu_data_loss_gate"),
    ],
    ids=["both", "own"],
)
def test_a_plan_that_cannot_be_read_back_stops_where_a_twin_could_lose_by_it(
    tmp_path, monkeypatch, state, event
):
    _local_state(tmp_path)
    _Tofu(monkeypatch, state, deletes=["aws_s3_bucket.hall"])
    monkeypatch.setattr(runner, "tofu_show_plan", lambda *a, **k: None)
    refused = _refused(tmp_path, _contract(_UNDERSCORE), dry_run=False)
    assert refused.event == event


def test_a_saved_plan_is_checked_again_before_it_is_applied(tmp_path, monkeypatch):
    """One made before the other contract's state was there, or by a release without the check."""
    _local_state(tmp_path)
    state = {"lineage": "l-1", "serial": 1, "resources": [_bucket(_DASH)]}
    text = json.dumps(state)
    (tmp_path / _FOLDER / "terraform.tfstate").write_text(text, encoding="utf-8")
    args = argparse.Namespace(state_backend=None, workspace_dir=str(tmp_path), env=None)
    target = engine.resolve_state_target(args, _contract(_UNDERSCORE), "aws")
    eng = argparse.Namespace(target=target, provider="aws", env={}, workdir=str(target.workdir))
    monkeypatch.setattr(engine, "_refuse_another_target", lambda *a, **k: None)
    with pytest.raises(CLIError) as caught:
        engine._apply_bound_plan(eng, args, _LOG, {}, b"", applied_state=None)
    assert caught.value.event == "state_of_another_contract"
    assert not (target.workdir / "tfplan").exists()


# --------------------------------------------------------------------------- the record


def test_the_first_apply_records_the_folder_and_the_twin_is_refused_by_it(tmp_path, monkeypatch):
    """A state that names nobody (Kafka, or one from before the ids were written)."""
    unnamed = [_resource("aws_iam_role_policy", "p", {"policy": "{}"})]
    _local_state(tmp_path)
    tofu = _Tofu(monkeypatch, unnamed)
    assert _run(tmp_path, _contract(_DASH), dry_run=False) == 0
    record = tmp_path / _FOLDER / ".fluid-contract"
    assert record.read_text(encoding="utf-8") == "loans-v1\n"

    tofu.state = [_bucket(_UNDERSCORE)]
    assert _run(tmp_path, _contract(_DASH), dry_run=False) == 0, "the record settles it"

    refused = _refused(tmp_path, _contract(_UNDERSCORE), dry_run=False)
    assert refused.event == "state_of_another_contract"
    assert repr(_DASH) in refused.context["error"]


def test_the_printed_command_is_the_way_on_after_a_rename(tmp_path, monkeypatch):
    _local_state(tmp_path)
    _Tofu(monkeypatch, [_bucket(_DASH)])
    refused = _refused(tmp_path, _contract(_UNDERSCORE))
    command = refused.suggestions[1].split("To record it: ", 1)[1]
    subprocess.run(["sh", "-c", command], check=True)
    assert _run(tmp_path, _contract(_UNDERSCORE)) == 0


def test_a_dry_run_records_nothing(tmp_path, monkeypatch):
    _local_state(tmp_path)
    _Tofu(monkeypatch, [])
    assert _run(tmp_path, _contract(_DASH)) == 0
    assert not (tmp_path / _FOLDER / ".fluid-contract").exists()


def test_a_record_without_state_stops_nobody(tmp_path, monkeypatch):
    """Its state was removed since: the other contract may have the folder."""
    (tmp_path / _FOLDER).mkdir(parents=True)
    record = tmp_path / _FOLDER / ".fluid-contract"
    record.write_text("loans-v1\n", encoding="utf-8")
    _Tofu(monkeypatch, [])
    assert _run(tmp_path, _contract(_UNDERSCORE), dry_run=False) == 0
    assert record.read_text(encoding="utf-8") == "loans_v1\n"


def test_a_leftover_record_does_not_claim_state_this_run_writes(tmp_path, monkeypatch):
    """The twin's first apply failed. An import writes the state before this run's apply."""
    (tmp_path / _FOLDER).mkdir(parents=True)
    record = tmp_path / _FOLDER / ".fluid-contract"
    record.write_text("loans-v1\n", encoding="utf-8")
    tofu = _Tofu(monkeypatch, [])

    def _plan(workdir, **kwargs):
        _local_state(tmp_path)
        return tofu._plan(workdir, **kwargs)

    monkeypatch.setattr(runner, "tofu_plan", _plan)
    assert _run(tmp_path, _contract(_UNDERSCORE), dry_run=False) == 0
    assert record.read_text(encoding="utf-8") == "loans_v1\n"


@pytest.mark.parametrize("content", [b"", b"x" * 2000, b"two\nlines\n", b"\xff\xfe", b"\x1b[2J"])
def test_a_file_that_is_no_record_is_not_one(tmp_path, content):
    from fluid_build.iac.state_owner import recorded_id

    (tmp_path / ".fluid-contract").write_bytes(content)
    assert recorded_id(tmp_path) is None


def test_a_record_behind_a_link_is_not_read_or_written_through(tmp_path):
    from fluid_build.iac.state_owner import recorded_id, write_contract_record

    outside = tmp_path / "outside"
    outside.write_text("loans-v1\n", encoding="utf-8")
    folder = tmp_path / "project" / _FOLDER
    folder.mkdir(parents=True)
    (folder / ".fluid-contract").symlink_to(outside)
    assert recorded_id(folder) is None
    write_contract_record(_UNDERSCORE, folder, tmp_path / "project")
    assert outside.read_text(encoding="utf-8") == "loans-v1\n"
    assert recorded_id(folder) == _UNDERSCORE


def test_a_link_to_the_state_beside_it_is_replaced_not_written_through(tmp_path, monkeypatch):
    """A checkout can hold the link; the state it leads to is the user's."""
    workdir = _local_state(tmp_path)
    (workdir / ".fluid-contract").symlink_to("terraform.tfstate")
    _Tofu(monkeypatch, [_bucket(_DASH)])
    assert _run(tmp_path, _contract(_DASH), dry_run=False) == 0
    state = json.loads((workdir / "terraform.tfstate").read_text(encoding="utf-8"))
    assert state["resources"]
    assert not (workdir / ".fluid-contract").is_symlink()
    assert (workdir / ".fluid-contract").read_text(encoding="utf-8") == "loans-v1\n"


def test_the_printed_command_replaces_a_link_too(tmp_path, monkeypatch):
    workdir = _local_state(tmp_path)
    outside = tmp_path / "profile"
    outside.write_text("mine", encoding="utf-8")
    (workdir / ".fluid-contract").symlink_to(outside)
    _Tofu(monkeypatch, [_bucket(_DASH)])
    refused = _refused(tmp_path, _contract(_UNDERSCORE))
    command = refused.suggestions[1].split("To record it: ", 1)[1]
    subprocess.run(["sh", "-c", command], check=True)
    assert outside.read_text(encoding="utf-8") == "mine"
    assert (workdir / ".fluid-contract").read_text(encoding="utf-8") == "loans_v1\n"


def test_one_environment_says_nothing_about_another(tmp_path, monkeypatch):
    """The twin's state is in prod. A run in dev must not claim prod with it."""
    _local_state(tmp_path, "prod")
    tofu = _Tofu(monkeypatch, [])
    assert _run(tmp_path, _contract(_DASH), env="dev", dry_run=False) == 0
    tofu.state = [_bucket(_UNDERSCORE)]
    refused = _refused(tmp_path, _contract(_DASH), env="prod", dry_run=False)
    assert refused.event == "state_of_another_contract"
    assert _run(tmp_path, _contract(_UNDERSCORE), env="prod", dry_run=False) == 0


def test_twins_that_never_share_an_environment_are_both_left_alone(tmp_path, monkeypatch):
    for cid, env in ((_DASH, "dev"), (_UNDERSCORE, "prod")) * 2:
        _local_state(tmp_path, env)
        _Tofu(monkeypatch, [_bucket(cid)])
        assert _run(tmp_path, _contract(cid), env=env, dry_run=False) == 0


def test_a_record_that_came_along_with_a_moved_folder_stops_nobody(tmp_path, monkeypatch, capsys):
    """Renamed from ``lending``, its folder moved by hand: that id leads somewhere else."""
    record = _local_state(tmp_path) / ".fluid-contract"
    record.write_text("lending\n", encoding="utf-8")
    _quiet(tmp_path, monkeypatch, capsys, _DASH, [_bucket("lending")], dry_run=False)
    assert record.read_text(encoding="utf-8") == "loans-v1\n"


def test_with_workspaces_opentofu_says_which_state_it_is(tmp_path, monkeypatch):
    """``tofu workspace select`` is kept in OpenTofu's own data directory."""
    workdir = _local_state(tmp_path)
    (workdir / "terraform.tfstate").unlink()
    (workdir / "terraform.tfstate.d" / "blue").mkdir(parents=True)
    tofu = _Tofu(monkeypatch, [_bucket(_DASH)])
    assert _refused(tmp_path, _contract(_UNDERSCORE)).event == "state_of_another_contract"
    assert "state pull" in tofu.calls
    assert _run(tmp_path, _contract(_DASH), dry_run=False) == 0
    assert not (workdir / ".fluid-contract").exists(), "it would speak for every workspace"


# --------------------------------------------------------------------------- state that would move


def _state_without_environment(root: Path, resources: List[Dict[str, Any]]) -> Path:
    workdir = _local_state(root)
    state = {"lineage": "l-0", "serial": 1, "resources": resources}
    (workdir / "terraform.tfstate").write_text(json.dumps(state), encoding="utf-8")
    return workdir


_UNNAMED = _resource("aws_iam_role_policy", "p", {"policy": "{}"})


@pytest.mark.parametrize("answer", [None, "dev"])
@pytest.mark.parametrize("named", [True, False], ids=["named", "recorded"])
def test_the_twins_older_state_is_not_copied_to_an_environment(
    tmp_path, monkeypatch, named, answer
):
    """A copy left by a run that stopped would be the other contract's dev from then on."""
    workdir = _state_without_environment(tmp_path, [_bucket(_DASH) if named else _UNNAMED])
    if not named:
        (workdir / ".fluid-contract").write_text("loans-v1\n", encoding="utf-8")
    _Tofu(monkeypatch, [])
    contract = _contract(_UNDERSCORE)
    refused = _refused(tmp_path, contract, env="dev", dry_run=False, state_owner_env=answer)
    assert refused.event == "state_of_another_contract"
    assert repr(_DASH) in refused.context["error"]
    assert "--state-owner-env default" in refused.suggestions[0]
    assert str(workdir / ".fluid-contract") in refused.suggestions[1]
    assert not (workdir / "dev" / "terraform.tfstate").exists()


def test_a_run_that_asks_whose_state_it_is_records_nothing(tmp_path, monkeypatch):
    """Left there, its record would refuse the other contract, which then starts dev empty."""
    workdir = _state_without_environment(tmp_path, [_UNNAMED])
    (workdir / ".fluid-contract").write_text("loans-v1\n", encoding="utf-8")
    _Tofu(monkeypatch, [])
    asked = _refused(tmp_path, _contract(_DASH), env="dev", dry_run=False)
    assert asked.event == "state_env_owner_unknown"
    assert not (workdir / "dev" / ".fluid-contract").exists()

    # What "default" writes: a state with the answer and no resources.
    answered = json.dumps({"lineage": "l-2", "serial": 1, "resources": []})
    (workdir / "dev" / "terraform.tfstate").write_text(answered, encoding="utf-8")
    contract = _contract(_UNDERSCORE)
    assert _run(tmp_path, contract, env="dev", dry_run=False, state_owner_env="default") == 0


def test_a_leftover_record_does_not_claim_the_recorded_answer(tmp_path, monkeypatch):
    """``--state-owner-env default`` writes a state without resources to dev."""
    dev = _state_without_environment(tmp_path, [_UNNAMED]) / "dev"
    dev.mkdir()
    (dev / ".fluid-contract").write_text("loans-v1\n", encoding="utf-8")
    monkeypatch.setattr(
        state_migration, "_record_answer", lambda *a, **k: _local_state(tmp_path, "dev")
    )
    _Tofu(monkeypatch, [])
    contract = _contract(_UNDERSCORE)
    assert _run(tmp_path, contract, env="dev", dry_run=False, state_owner_env="default") == 0
    assert (dev / ".fluid-contract").read_text(encoding="utf-8") == "loans_v1\n"


@pytest.mark.parametrize("recorded, carried", [(_DASH, True), ("lending", False)])
def test_a_record_goes_along_with_the_state_it_is_about(tmp_path, monkeypatch, recorded, carried):
    workdir = _state_without_environment(tmp_path, [_UNNAMED])
    (workdir / ".fluid-contract").write_text(f"{recorded}\n", encoding="utf-8")
    _Tofu(monkeypatch, [])

    def _moved(*, sources, current, **_kw):
        assert not (workdir / "dev" / ".fluid-contract").exists(), "not before the copy"
        return StateReconciliation(MIGRATED, sources[0], current, 1, env="dev", owner="dev")

    monkeypatch.setattr(engine, "reconcile_env_state", _moved)
    # A dry run: no apply writes a record of its own.
    assert _run(tmp_path, _contract(_DASH), env="dev", state_owner_env="dev") == 0
    assert (workdir / "dev" / ".fluid-contract").exists() is carried


def test_a_twin_that_applied_since_the_plan_keeps_its_record(tmp_path, monkeypatch):
    """Two runs at once: the second one must not record the first one's state as its own."""
    from fluid_build.cli._apply_state_owner import record_owner

    args = argparse.Namespace(state_backend=None, workspace_dir=str(tmp_path), env=None)
    target = engine.resolve_state_target(args, _contract(_UNDERSCORE), "aws")
    record = _local_state(tmp_path) / ".fluid-contract"
    record.write_text("loans-v1\n", encoding="utf-8")
    with pytest.raises(CLIError) as caught:
        record_owner(target, _LOG)
    assert caught.value.event == "state_of_another_contract"
    assert record.read_text(encoding="utf-8") == "loans-v1\n"


def test_the_twins_older_remote_state_is_not_copied_either(tmp_path, monkeypatch):
    tofu = _Tofu(monkeypatch, [])
    old, new = "fluid/loans_v1/terraform.tfstate", "fluid/loans_v1/aws/terraform.tfstate"
    tofu.remote = {old: [_bucket(_DASH)], new: []}
    contract = _contract(_UNDERSCORE, **_PACKAGED)
    refused = _refused(tmp_path, contract, flag="s3://library-state", dry_run=False)
    assert refused.event == "state_of_another_contract"
    assert f"s3://library-state/{old} holds" in refused.context["error"]
    assert refused.suggestions[1].endswith(f"--state-backend s3://library-state/{old}")
    assert "plan" not in tofu.calls


# --------------------------------------------------------------------------- case


def _disk_ignores_case(path: Path) -> bool:
    (path / "probe").mkdir()
    return (path / "PROBE").exists()


def test_an_environment_spelled_in_other_case_is_refused(tmp_path, monkeypatch):
    if not _disk_ignores_case(tmp_path):
        pytest.skip("this disk keeps names that differ in case apart")
    _local_state(tmp_path, "Prod")
    tofu = _Tofu(monkeypatch, [_bucket(_UNDERSCORE)])
    refused = _refused(tmp_path, _contract(_UNDERSCORE), env="prod")
    assert refused.event == "state_of_another_environment"
    assert "'Prod'" in refused.context["error"] and tofu.calls == []
    assert _run(tmp_path, _contract(_UNDERSCORE), env="Prod") == 0

    command = refused.suggestions[1].split("rename its folder: ", 1)[1]
    subprocess.run(["sh", "-c", command], check=True)
    assert "prod" in os.listdir(tmp_path / _FOLDER)
    assert _run(tmp_path, _contract(_UNDERSCORE), env="prod") == 0


def _spell(monkeypatch, name: str) -> None:
    """A disk that ignores case and has ``name`` where a run spells it otherwise."""
    monkeypatch.setattr(
        "fluid_build.iac.state_owner.spelled_on_disk",
        lambda folder: name if folder.name.casefold() == name.casefold() else None,
    )


def test_an_environment_in_other_case_is_refused_whatever_disk_runs_this(tmp_path, monkeypatch):
    _local_state(tmp_path, "prod")
    _spell(monkeypatch, "Prod")
    tofu = _Tofu(monkeypatch, [_bucket(_UNDERSCORE)])
    refused = _refused(tmp_path, _contract(_UNDERSCORE), env="prod")
    assert refused.event == "state_of_another_environment" and tofu.calls == []


def test_an_id_in_other_case_is_refused_whatever_disk_runs_this(tmp_path, monkeypatch):
    folder = _local_state(tmp_path)
    _Tofu(monkeypatch, [_UNNAMED])
    with monkeypatch.context() as patch:
        _spell(patch, "Loans_v1")
        refused = _refused(tmp_path, _contract(_UNDERSCORE))
    assert refused.event == "state_of_another_contract" and "'Loans_v1'" in str(refused.context)

    (folder / ".fluid-contract").write_text("Loans_v1\n", encoding="utf-8")
    monkeypatch.setattr("fluid_build.iac.state_owner._ignores_case", lambda _folder: False)
    assert _run(tmp_path, _contract(_UNDERSCORE)) == 0
    monkeypatch.setattr("fluid_build.iac.state_owner._ignores_case", lambda _folder: True)
    refused = _refused(tmp_path, _contract(_UNDERSCORE))
    assert refused.event == "state_of_another_contract" and "'Loans_v1'" in str(refused.context)


def test_older_state_in_a_folder_of_other_case_is_not_copied(tmp_path, monkeypatch):
    """It names nobody and has no record: the folder's name alone says whose it is."""
    workdir = _state_without_environment(tmp_path, [_UNNAMED])
    _spell(monkeypatch, "Loans_v1")
    _Tofu(monkeypatch, [])
    contract = _contract(_UNDERSCORE)
    refused = _refused(tmp_path, contract, env="dev", dry_run=False, state_owner_env="dev")
    assert refused.event == "state_of_another_contract" and "'Loans_v1'" in str(refused.context)
    assert not (workdir / "dev" / "terraform.tfstate").exists()


def test_environments_that_differ_in_case_are_apart_where_the_disk_keeps_them(
    tmp_path, monkeypatch
):
    if _disk_ignores_case(tmp_path):
        pytest.skip("this disk ignores case")
    _local_state(tmp_path, "Prod")
    _Tofu(monkeypatch, [])
    assert _run(tmp_path, _contract(_UNDERSCORE), env="prod") == 0


def test_a_folder_in_other_case_without_state_stops_nobody(tmp_path, monkeypatch):
    """A dry run with the wrong spelling makes one. The state that lands in it is prod's."""
    contract = _contract(_UNDERSCORE)
    tofu = _Tofu(monkeypatch, [])
    assert _run(tmp_path, contract, env="Prod") == 0
    tofu.state = [_bucket(_UNDERSCORE)]
    for _again in range(2):
        assert _run(tmp_path, contract, env="prod", dry_run=False) == 0
        _local_state(tmp_path, "prod")
    assert "prod" in os.listdir(tmp_path / _FOLDER)


def test_a_rename_that_fails_lets_this_run_go_on_and_the_next_one_say_how(tmp_path, monkeypatch):
    (tmp_path / _FOLDER / "prod").mkdir(parents=True)
    _spell(monkeypatch, "Prod")
    tried = []

    def _refuse(self, target):
        tried.append((self.name, Path(target).name))
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(Path, "rename", _refuse)
    tofu = _Tofu(monkeypatch, [])
    contract = _contract(_UNDERSCORE)
    assert _run(tmp_path, contract, env="prod", dry_run=False) == 0
    assert tried == [("Prod", "prod")] and "apply" in tofu.calls

    _local_state(tmp_path, "prod")
    refused = _refused(tmp_path, contract, env="prod")
    assert refused.event == "state_of_another_environment"
    assert "rename its folder: mv " in refused.suggestions[1]


def test_a_record_that_cannot_be_removed_lets_this_run_go_on_too(tmp_path, monkeypatch):
    """Nor can it be replaced: the folder is not writable."""
    (tmp_path / _FOLDER).mkdir(parents=True)
    record = tmp_path / _FOLDER / ".fluid-contract"
    record.write_text("loans-v1\n", encoding="utf-8")
    unlink, tried = Path.unlink, []

    def _refuse(self, missing_ok=False):
        if self.name != record.name:
            return unlink(self, missing_ok=missing_ok)
        tried.append(self.name)
        raise PermissionError(13, "Permission denied")

    def _unwritten(*_args):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(Path, "unlink", _refuse)
    monkeypatch.setattr("fluid_build.iac.state_owner.write_contract_record", _unwritten)
    tofu = _Tofu(monkeypatch, [])
    assert _run(tmp_path, _contract(_UNDERSCORE), dry_run=False) == 0
    assert tried == [record.name] and "apply" in tofu.calls

    _local_state(tmp_path)
    refused = _refused(tmp_path, _contract(_UNDERSCORE))
    assert refused.event == "state_of_another_contract"
    assert "To record it: rm -f " in refused.suggestions[1]


@pytest.mark.parametrize("env", [None, "dev"])
def test_a_folder_with_state_is_left_as_it_is(tmp_path, monkeypatch, env):
    """A record names a twin, and the name differs in case: with state there, both stay."""
    from fluid_build.cli._apply_state_owner import take_empty_folder

    args = argparse.Namespace(state_backend=None, workspace_dir=str(tmp_path), env=env)
    target = engine.resolve_state_target(args, _contract(_UNDERSCORE), "aws")
    record = _local_state(tmp_path, env or "") / ".fluid-contract"
    record.write_text("loans-v1\n", encoding="utf-8")
    _spell(monkeypatch, "Dev")
    renamed = []
    monkeypatch.setattr(Path, "rename", lambda self, to: renamed.append((self, to)))
    take_empty_folder(target)
    assert record.read_text(encoding="utf-8") == "loans-v1\n"
    assert renamed == []


@pytest.mark.parametrize("named", [True, False], ids=["named", "unnamed"])
def test_an_id_in_other_case_is_refused_on_a_disk_that_ignores_it(tmp_path, monkeypatch, named):
    if not _disk_ignores_case(tmp_path):
        pytest.skip("this disk keeps names that differ in case apart")
    _local_state(tmp_path)
    state = [_bucket(_UNDERSCORE) if named else _resource("aws_iam_role_policy", "p", {})]
    _Tofu(monkeypatch, state)
    refused = _refused(tmp_path, _contract("Loans_v1"))
    assert refused.event == "state_of_another_contract"
    assert "'loans_v1'" in refused.context["error"]


def test_the_name_on_disk_is_found_whatever_disk_runs_this(tmp_path, monkeypatch):
    from fluid_build.iac import state_owner

    (tmp_path / "prod").mkdir()
    assert state_owner.spelled_on_disk(tmp_path / "prod") is None
    assert state_owner.spelled_on_disk(tmp_path / "absent") is None
    monkeypatch.setattr(state_owner.os, "listdir", lambda _path: ["dev", "Prod"])
    monkeypatch.setattr(state_owner.os.path, "samefile", lambda a, b: True)
    assert state_owner.spelled_on_disk(tmp_path / "prod") == "Prod"


# --------------------------------------------------------------------------- what is read


def _place(cid: str, segment: str = "loans_v1", **kwargs: Any):
    from fluid_build.iac.state_owner import StatePlace

    return StatePlace(cid, segment, **kwargs)


def _association(cid: str) -> Dict[str, Any]:
    tag = '"LIBRARY"."PUBLIC"."FLUID_PRODUCT_ID"'
    return _resource("snowflake_tag_association", "t", {"tag_id": tag, "tag_value": cid})


def _gcp(kind: str, cid: str) -> Dict[str, Any]:
    return _resource(kind, "g", {"labels": tags_for("gcp", {"id": cid})})


_NAMING = {
    "aws-tags": lambda cid: _state_machine(cid),
    "aws-glue-parameters": lambda cid: _glue_table(cid),
    "gcp-labels": lambda cid: _gcp("google_bigquery_table", cid),
    "snowflake-tag": _association,
    "snowflake-comment": lambda cid: _resource(
        "snowflake_view", "v", {"comment": f"FLUID product: {cid}\n\nLoans"}
    ),
    "databricks-compute": lambda cid: _resource(
        "databricks_job", "j", {"tags": tags_for("databricks", {"id": cid}, compute=True)}
    ),
    "databricks-tag": lambda cid: _resource(
        "databricks_entity_tag_assignment", "a", {"tag_key": "fluid_product_id", "tag_value": cid}
    ),
}


@pytest.mark.parametrize("naming", sorted(_NAMING))
@pytest.mark.parametrize("this, other", [(_DASH, _UNDERSCORE), (_UNDERSCORE, _DASH)])
def test_each_provider_tells_the_twins_apart(naming, this, other):
    from fluid_build.iac.state_owner import owners

    make = _NAMING[naming]
    assert owners(_place(this), [make(this)]).this is True
    assert owners(_place(this), [make(this)]).others == {}
    found = owners(_place(this), [make(other), make(other)])
    assert found.this is False and sum(found.others.values()) == 2
    # An id that leads elsewhere says nothing about this state.
    elsewhere = owners(_place(this), [make("desk.returns")])
    assert elsewhere.this is False and elsewhere.others == {}


@pytest.mark.parametrize(
    "resource",
    [
        # Products share a database and a schema: the comment names whichever came first.
        _resource("snowflake_schema", "s", {"comment": "FLUID product: loans-v1"}),
        _resource("snowflake_database", "d", {"comment": "FLUID product: loans-v1"}),
        # Another tag's value, and a label without the hash of the exact id.
        _resource("snowflake_tag_association", "t", {"tag_id": '"A"."B"."X"', "tag_value": _DASH}),
        _resource("google_storage_bucket", "b", {"labels": {"fluid_product_id": "loans-v1"}}),
        _resource("aws_s3_bucket", "b", {"tags": "not a map"}),
        {"mode": "managed", "type": "aws_s3_bucket", "name": "b", "instances": [None, {}]},
    ],
)
def test_what_does_not_say_whose_it_is_counts_for_nobody(resource):
    from fluid_build.iac.state_owner import owners

    found = owners(_place(_UNDERSCORE), [resource])
    assert found.this is False and found.others == {}


def test_an_id_a_cloud_rewrites_is_recognised_by_its_hash():
    from fluid_build.iac.state_owner import owners

    long_id = "library." + "loans-" * 12 + "v1"
    assert len(long_id) > 63
    assert owners(_place(long_id), [_gcp("google_bigquery_dataset", long_id)]).this is True


@pytest.mark.parametrize(
    "contract, spec, env, segment",
    [
        ({"id": _DASH, **_PACKAGED}, "s3://b", None, "loans_v1"),
        ({"id": _DASH, **_PACKAGED}, "gcs://b", "dev", "loans_v1"),
        ({"id": _UNDERSCORE}, "s3://b", "dev", "loans_v1"),
        # As written, with a character no other id folds to.
        ({"id": _DASH}, "s3://b", "dev", None),
        # The location every contract without packaging shares by design.
        ({"id": _UNDERSCORE}, "s3://b", None, None),
        ({"id": _UNDERSCORE}, "gcs://b", None, None),
        # Spelled by the operator, the default's own key included.
        ({"id": _UNDERSCORE}, "s3://b/fluid/loans_v1/aws/terraform.tfstate", None, None),
        ({"id": _UNDERSCORE}, "gcs://b/fluid/loans_v1/aws?region=eu-west-1", None, None),
        ({**_PACKAGED}, "s3://b", None, None),
    ],
)
def test_only_a_location_two_ids_can_lead_to_has_a_place(tmp_path, contract, spec, env, segment):
    args = argparse.Namespace(state_backend=spec, workspace_dir=str(tmp_path), env=env)
    place = engine.resolve_state_target(args, contract, "aws").place
    assert (place.segment if place else None) == segment


def test_the_own_location_of_the_folded_spelling_holds_its_hash():
    from fluid_build.iac.state_owner import own_key

    backend = {"gcs": {"bucket": "b", "prefix": "fluid/loans_v1/gcp/dev"}}
    assert own_key(_place(_DASH), backend)["gcs"]["prefix"] == "fluid/loans-v1/gcp/dev"
    own = own_key(_place(_UNDERSCORE), backend)["gcs"]["prefix"]
    assert own == f"fluid/loans_v1-{product_hash(_UNDERSCORE)}/gcp/dev"


# --------------------------------------------------------------------------- the other commands


def test_fluid_plan_says_that_the_apply_will_stop(tmp_path, capsys):
    from fluid_build.cli._apply_state_owner import review_removals

    args = argparse.Namespace(state_backend=None, workspace_dir=str(tmp_path), env=None)
    target = engine.resolve_state_target(args, _contract(_UNDERSCORE), "aws")
    change = {"actions": ["delete", "create"], "before": {"tags": {"fluid_product_id": _DASH}}}
    shown = {
        "prior_state": {"values": {"root_module": {"resources": []}}},
        "resource_changes": [
            {"address": "aws_glue_job.etl", "type": "aws_glue_job", "change": change}
        ],
    }
    review_removals(target, args, _LOG, {"remove": 1}, shown, {}, enforce=False)
    said = " ".join(capsys.readouterr().out.split())
    assert "aws_glue_job.etl" in said and "will stop unless given --allow-data-loss" in said


def test_fluid_plan_with_tofu_goes_on_and_says_so(tmp_path, monkeypatch, capsys):
    _local_state(tmp_path)
    tofu = _Tofu(monkeypatch, _BOTH, deletes=["aws_sfn_state_machine.etl"])

    def _plan(workdir, **kwargs):
        (Path(workdir) / "tfplan").write_bytes(b"plan")
        return tofu._plan(workdir, **kwargs)

    monkeypatch.setattr(runner, "tofu_plan", _plan)
    no_account = lambda env, region: ("", "not read")  # noqa: E731
    monkeypatch.setattr(target_identity, "aws_caller_account", no_account)
    contract = _contract(_UNDERSCORE)
    path = tmp_path / "loans.fluid.yaml"
    path.write_text(yaml.safe_dump(contract), encoding="utf-8")
    args = argparse.Namespace(
        contract=str(path), provider=None, state_backend=None, workspace_dir=str(tmp_path), env=None
    )
    engine.plan_with_opentofu(args, _LOG, contract, str(tmp_path / "plan.json"))
    said = " ".join(capsys.readouterr().out.split())
    assert "aws_sfn_state_machine.etl" in said and "`fluid apply` will stop" in said


def test_a_gcp_label_is_not_shown_as_an_id(tmp_path, monkeypatch):
    """The label of ``loans.v1`` reads ``loans_v1``: this contract's own id."""
    _local_state(tmp_path)
    _Tofu(monkeypatch, [_gcp("google_bigquery_table", "loans.v1")])
    refused = _refused(tmp_path, _contract(_UNDERSCORE))
    assert (
        "contract 'loans_v1 (GCP label)', and this run is for 'loans_v1'"
        in refused.context["error"]
    )


@pytest.mark.parametrize("recorded", [True, False], ids=["recorded", "named"])
def test_fluid_diff_reports_no_drift_against_the_twins_state(tmp_path, monkeypatch, recorded):
    from fluid_build.cli._diff_state import check_state_drift

    folder = _local_state(tmp_path)
    if recorded:
        (folder / ".fluid-contract").write_text("loans-v1\n", encoding="utf-8")
    _Tofu(monkeypatch, [_bucket(_DASH)])
    args = argparse.Namespace(
        contract=None, provider=None, state_backend=None, workspace_dir=str(tmp_path), env=None
    )
    report = check_state_drift(_contract(_UNDERSCORE), args, _LOG)
    assert report.status == "error"
    assert "'loans-v1'" in report.detail and "Nothing was changed" in report.detail
    assert "--workspace-dir names one" in report.detail and "To record it: rm -f" in report.detail
