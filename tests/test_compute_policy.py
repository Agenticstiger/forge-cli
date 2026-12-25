# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The compute policy file: found at the workspace root only, read as the untrusted input it is,
validated against its schema, and answering what a class is in an environment."""

from __future__ import annotations

import os
import stat
import tempfile
from pathlib import Path
from typing import Any, Dict, Optional

import pytest

from fluid_build import compute_policy as cp

pytestmark = pytest.mark.unit

_POLICY = """\
fluidComputePolicy: 1
environments: [dev, staging, prod]
defaultEnvironment: dev
snowflake:
  defaultClass: transform-small
  classes:
    transform-small:
      description: dbt builds that scan up to about 10 GB
      statementTimeoutSeconds: 3600
      limits: {type: STANDARD, maxSize: SMALL}
      warehouses: {dev: DEV_TRANSFORM_XS, staging: STG_TRANSFORM_S, prod: PRD_TRANSFORM_S}
    serve-bi:
      statementTimeoutSeconds: 300
      statementQueuedTimeoutSeconds: 60
      limits: {type: ADAPTIVE, maxPerformanceLevel: MEDIUM}
      warehouses: {dev: DEV_BI, prod: PRD_BI}
"""


def _parse(text: str = _POLICY) -> cp.ComputePolicy:
    return cp.parse_policy(text.encode("utf-8"))


def _refused(text: str) -> cp.ComputePolicyError:
    with pytest.raises(cp.ComputePolicyError) as caught:
        cp.parse_policy(text.encode("utf-8"))
    return caught.value


def _contract(**resources: Any) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.lending.loans_v1",
        "builds": [
            {
                "id": "transform",
                "execution": {"runtime": {"platform": "snowflake", "resources": resources}},
            }
        ],
    }


# --- parsing ---------------------------------------------------------------------------------


def test_a_policy_parses_into_classes_environments_and_a_digest() -> None:
    policy = _parse()
    assert policy.environments == ("dev", "staging", "prod")
    assert policy.default_environment == "dev"
    assert policy.snowflake_default_class == "transform-small"
    assert policy.class_names() == ["transform-small", "serve-bi"]
    small = policy.snowflake_classes["transform-small"]
    assert small.statement_timeout_seconds == 3600
    assert small.warehouses["prod"] == "PRD_TRANSFORM_S"
    assert dict(small.limits) == {"type": "STANDARD", "maxSize": "SMALL"}
    assert policy.snowflake_classes["serve-bi"].statement_queued_timeout_seconds == 60
    assert policy.digest.startswith("sha256:") and len(policy.digest) == 71
    assert _parse().digest == policy.digest  # the digest is of the bytes, nothing else


def test_the_digest_follows_the_bytes() -> None:
    assert _parse(_POLICY + "# a comment\n").digest != _parse().digest


@pytest.mark.parametrize(
    "text, fragment",
    [
        ("fluidComputePolicy: 2\nenvironments: [dev]\n", "fluidComputePolicy"),
        ("environments: [dev]\n", "fluidComputePolicy"),
        ("fluidComputePolicy: 1\n", "environments"),
        ("fluidComputePolicy: 1\nenvironments: []\n", "environments"),
        ("fluidComputePolicy: 1\nenvironments: [dev, dev]\n", "environments"),
        ("fluidComputePolicy: 1\nenvironments: [dev]\nextra: 1\n", "extra"),
        ("fluidComputePolicy: 1\nenvironments: ['d ev']\n", "environments"),
        ("- a\n- b\n", "mapping"),
        ("just text\n", "mapping"),
        (
            "fluidComputePolicy: 1\nenvironments: [dev]\nsnowflake:\n  classes:\n    'bad name':\n"
            "      warehouses: {dev: W}\n",
            "snowflake.classes",
        ),
        (
            "fluidComputePolicy: 1\nenvironments: [dev]\nsnowflake:\n  classes:\n    a:\n"
            "      warehouses: {dev: 'W; DROP'}\n",
            "snowflake.classes.a.warehouses.dev",
        ),
        (
            "fluidComputePolicy: 1\nenvironments: [dev]\nsnowflake:\n  classes:\n    a:\n"
            "      warehouses: {dev: '\"W\"'}\n",
            "snowflake.classes.a.warehouses.dev",
        ),
        (
            "fluidComputePolicy: 1\nenvironments: [dev]\nsnowflake:\n  classes:\n    a:\n"
            "      warehouses: {}\n",
            "snowflake.classes.a.warehouses",
        ),
        (
            "fluidComputePolicy: 1\nenvironments: [dev]\nsnowflake:\n  classes:\n    a:\n"
            "      statementTimeoutSeconds: 0\n      warehouses: {dev: W}\n",
            "statementTimeoutSeconds",
        ),
        (
            "fluidComputePolicy: 1\nenvironments: [dev]\nsnowflake:\n  classes:\n    a:\n"
            "      limits: {type: HUGE}\n      warehouses: {dev: W}\n",
            "limits.type",
        ),
    ],
)
def test_a_file_that_is_no_policy_is_refused_naming_the_field(text: str, fragment: str) -> None:
    refused = _refused(text)
    assert refused.kind in ("compute-policy-invalid",)
    assert fragment in str(refused)
    assert refused.remediation


@pytest.mark.parametrize(
    "text, fragment",
    [
        (
            "fluidComputePolicy: 1\nenvironments: [dev]\ndefaultEnvironment: prod\n",
            "defaultEnvironment",
        ),
        (
            "fluidComputePolicy: 1\nenvironments: [dev]\nsnowflake:\n  classes:\n    a:\n"
            "      warehouses: {dev: W, prod: P}\n",
            "prod",
        ),
        (
            "fluidComputePolicy: 1\nenvironments: [dev]\nsnowflake:\n  defaultClass: nope\n"
            "  classes:\n    a:\n      warehouses: {dev: W}\n",
            "defaultClass",
        ),
    ],
)
def test_a_policy_that_contradicts_itself_is_refused(text: str, fragment: str) -> None:
    refused = _refused(text)
    assert refused.kind == "compute-policy-invalid"
    assert fragment in str(refused)


def test_a_key_written_twice_is_refused_not_resolved_by_the_last() -> None:
    text = _POLICY + "environments: [prod]\n"
    assert _refused(text).kind == "compute-policy-unreadable"


def test_an_alias_bomb_is_refused_before_it_is_built() -> None:
    levels = ["a0: &a0 [x, x]"] + [f"a{i}: &a{i} [*a{i - 1}, *a{i - 1}]" for i in range(1, 30)]
    bomb = "fluidComputePolicy: 1\nenvironments: [dev]\n" + "\n".join(levels) + "\n"
    assert _refused(bomb).kind == "compute-policy-unreadable"


def test_bytes_that_are_not_utf_8_are_refused() -> None:
    with pytest.raises(cp.ComputePolicyError) as caught:
        cp.parse_policy(b"fluidComputePolicy: 1\nenvironments: [\xff\xfe]\n")
    assert caught.value.kind == "compute-policy-unreadable"


def test_a_file_over_the_size_cap_is_refused_without_parsing_it() -> None:
    with pytest.raises(cp.ComputePolicyError) as caught:
        cp.parse_policy(b"#" * (cp.MAX_POLICY_BYTES + 1))
    assert caught.value.kind == "compute-policy-too-large"


def test_a_refusal_quotes_no_more_of_the_file_than_a_short_piece() -> None:
    long_name = "W" * 5000
    text = (
        "fluidComputePolicy: 1\nenvironments: [dev]\nsnowflake:\n  classes:\n    a:\n"
        f"      warehouses: {{dev: {long_name}}}\n"
    )
    assert len(str(_refused(text))) < 600


# --- finding the file ------------------------------------------------------------------------


def _workspace(tmp_path: Path, *, marker: bool = True, policy: Optional[str] = _POLICY) -> Path:
    root = tmp_path / "workspace"
    (root / "products" / "loans").mkdir(parents=True)
    if marker:
        (root / "fluid.workspace.yaml").write_text("version: 1\n")
        (root / ".git").mkdir()  # a workspace above a contract is trusted inside its repository
    if policy is not None:
        (root / cp.POLICY_FILENAME).write_text(policy)
    (root / "products" / "loans" / "contract.fluid.yaml").write_text("id: x\n")
    return root


def test_the_policy_is_found_at_the_workspace_root_from_a_contract_below_it(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    found_root, path = cp.locate(root / "products" / "loans" / "contract.fluid.yaml")
    assert found_root == root.resolve()
    assert path == (root / cp.POLICY_FILENAME).resolve()
    assert cp.load_policy(path).snowflake_default_class == "transform-small"


def test_without_a_workspace_file_the_contracts_own_directory_is_the_root(tmp_path: Path) -> None:
    root = _workspace(tmp_path, marker=False, policy=None)
    contract_dir = root / "products" / "loans"
    (contract_dir / cp.POLICY_FILENAME).write_text(_POLICY)
    # a policy higher up, outside the contract's directory, is not the contract's
    (root / cp.POLICY_FILENAME).write_text(_POLICY.replace("transform-small", "elsewhere"))
    found_root, path = cp.locate(contract_dir / "contract.fluid.yaml")
    assert found_root == contract_dir.resolve()
    assert path == (contract_dir / cp.POLICY_FILENAME).resolve()


def test_no_file_is_none_and_not_an_error(tmp_path: Path) -> None:
    root = _workspace(tmp_path, policy=None)
    assert cp.locate(root / "products" / "loans" / "contract.fluid.yaml")[1] is None


def test_the_file_is_looked_for_at_the_root_only(tmp_path: Path) -> None:
    root = _workspace(tmp_path, policy=None)
    (root / "products" / cp.POLICY_FILENAME).write_text(_POLICY)  # a folder below the root
    assert cp.locate(root / "products" / "loans" / "contract.fluid.yaml")[1] is None


@pytest.mark.skipif(os.name == "nt", reason="symbolic links")
def test_a_link_that_leaves_the_workspace_is_refused(tmp_path: Path) -> None:
    root = _workspace(tmp_path, policy=None)
    outside = tmp_path / "elsewhere.yaml"
    outside.write_text(_POLICY)
    (root / cp.POLICY_FILENAME).symlink_to(outside)
    with pytest.raises(cp.ComputePolicyError) as caught:
        cp.locate(root / "products" / "loans" / "contract.fluid.yaml")
    assert caught.value.kind == "compute-policy-outside-root"
    assert "leads out of the workspace" in str(caught.value)


@pytest.mark.skipif(os.name == "nt", reason="symbolic links")
def test_a_link_to_a_file_inside_the_workspace_is_read(tmp_path: Path) -> None:
    root = _workspace(tmp_path, policy=None)
    (root / "policy").mkdir()
    (root / "policy" / "real.yaml").write_text(_POLICY)
    (root / cp.POLICY_FILENAME).symlink_to(root / "policy" / "real.yaml")
    _root, path = cp.locate(root / "products" / "loans" / "contract.fluid.yaml")
    assert path == (root / "policy" / "real.yaml").resolve()
    assert cp.load_policy(path).snowflake_default_class == "transform-small"


@pytest.mark.skipif(os.name == "nt", reason="symbolic links")
def test_a_dangling_link_is_refused_not_ignored(tmp_path: Path) -> None:
    root = _workspace(tmp_path, policy=None)
    (root / cp.POLICY_FILENAME).symlink_to(tmp_path / "nowhere.yaml")
    with pytest.raises(cp.ComputePolicyError):
        cp.locate(root / "products" / "loans" / "contract.fluid.yaml")


def test_a_directory_with_the_files_name_is_not_read(tmp_path: Path) -> None:
    root = _workspace(tmp_path, policy=None)
    (root / cp.POLICY_FILENAME).mkdir()
    _root, path = cp.locate(root / "products" / "loans" / "contract.fluid.yaml")
    assert path is not None
    with pytest.raises(cp.ComputePolicyError) as caught:
        cp.load_policy(path)
    assert caught.value.kind == "compute-policy-unreadable"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="named pipes")
def test_a_named_pipe_is_not_read(tmp_path: Path) -> None:
    root = _workspace(tmp_path, policy=None)
    fifo = root / cp.POLICY_FILENAME
    os.mkfifo(fifo)
    assert stat.S_ISFIFO(fifo.stat().st_mode)
    _root, path = cp.locate(root / "products" / "loans" / "contract.fluid.yaml")
    with pytest.raises(cp.ComputePolicyError) as caught:
        cp.load_policy(path)
    assert caught.value.kind == "compute-policy-unreadable"


def test_a_file_over_the_cap_on_disk_is_refused_unread(tmp_path: Path) -> None:
    root = _workspace(tmp_path, policy="#" * (cp.MAX_POLICY_BYTES + 10))
    _root, path = cp.locate(root / "products" / "loans" / "contract.fluid.yaml")
    with pytest.raises(cp.ComputePolicyError) as caught:
        cp.load_policy(path)
    assert caught.value.kind == "compute-policy-too-large"


# --- resolving -------------------------------------------------------------------------------


def test_a_class_resolves_to_the_warehouse_of_the_environment() -> None:
    klass, env = cp.resolve(_parse(), "serve-bi", "prod")
    assert (klass.name, env, klass.warehouses[env]) == ("serve-bi", "prod", "PRD_BI")


def test_no_class_means_the_default_class_and_no_environment_the_default_environment() -> None:
    klass, env = cp.resolve(_parse(), None, None)
    assert (klass.name, env) == ("transform-small", "dev")


@pytest.mark.parametrize(
    "class_name, environment, kind",
    [
        ("nope", "dev", "compute-class-unknown"),
        ("serve-bi", "staging", "compute-environment-unmapped"),
        ("serve-bi", "qa", "compute-environment-unmapped"),
    ],
)
def test_what_cannot_be_resolved_is_refused_with_a_kind(
    class_name: str, environment: str, kind: str
) -> None:
    with pytest.raises(cp.ComputePolicyError) as caught:
        cp.resolve(_parse(), class_name, environment)
    assert caught.value.kind == kind


def test_no_class_and_no_default_class_is_refused() -> None:
    policy = _parse(_POLICY.replace("  defaultClass: transform-small\n", ""))
    with pytest.raises(cp.ComputePolicyError) as caught:
        cp.resolve(policy, None, "dev")
    assert caught.value.kind == "compute-class-none"


def test_no_environment_and_no_default_environment_is_refused() -> None:
    policy = _parse(_POLICY.replace("defaultEnvironment: dev\n", ""))
    with pytest.raises(cp.ComputePolicyError) as caught:
        cp.resolve(policy, "serve-bi", None)
    assert caught.value.kind == "compute-environment-none"


def test_the_decisions_of_a_contract_say_where_each_class_came_from() -> None:
    contract = _contract(computeClass="serve-bi")
    contract["builds"].append(
        {"id": "plain", "execution": {"runtime": {"platform": "snowflake", "resources": {}}}}
    )
    contract["builds"].append(
        {"id": "other", "execution": {"runtime": {"platform": "aws", "resources": {}}}}
    )
    decisions = cp.build_decisions(contract, _parse(), "prod")
    assert [(d.build, d.class_name, d.source, d.warehouse) for d in decisions] == [
        ("transform", "serve-bi", "contract", "PRD_BI"),
        ("plain", "transform-small", "policy default", "PRD_TRANSFORM_S"),
    ]
    assert decisions[0].statement_timeout_seconds == 300


# --- what validate says ----------------------------------------------------------------------


def _findings(
    contract: Dict[str, Any],
    policy: Optional[cp.ComputePolicy] = None,
    environment: Optional[str] = None,
) -> list:
    return cp.contract_findings(
        contract,
        policy=policy,
        policy_problem=None,
        where="/work",
        environment=environment,
    )


def test_a_contract_that_names_no_class_has_nothing_to_check_and_no_policy_is_needed() -> None:
    assert _findings(_contract()) == []
    assert _findings(_contract(warehouse="LOANS_WH")) == []


def test_a_class_with_no_policy_file_says_where_it_looked_and_what_to_do() -> None:
    (message,) = _findings(_contract(computeClass="serve-bi"))
    assert "needs fluid.compute.yaml at the workspace root (none found from /work)" in message
    assert "Add one or name a warehouse." in message


def test_a_policy_that_cannot_be_used_is_reported_with_its_fix() -> None:
    problem = cp.ComputePolicyError("compute-policy-invalid", "fluid.compute.yaml: bad", "Fix it.")
    (message,) = cp.contract_findings(
        _contract(computeClass="serve-bi"),
        policy=None,
        policy_problem=problem,
        where="/work",
    )
    assert message == "fluid.compute.yaml: bad Fix it."


def test_an_unknown_class_lists_the_defined_ones() -> None:
    (message,) = _findings(_contract(computeClass="transform-xl"), _parse())
    assert "'transform-xl' is not in fluid.compute.yaml" in message
    assert "Defined: transform-small, serve-bi." in message


def test_a_class_with_no_warehouse_for_an_environment_names_it_and_the_fix() -> None:
    contract = _contract(computeClass="serve-bi")
    (message,) = _findings(contract, _parse())
    assert "Class 'serve-bi' has no warehouse for 'staging'" in message
    assert "warehouses.staging" in message and "--env dev or --env prod" in message
    assert _findings(contract, _parse(), "prod") == []
    (other,) = _findings(contract, _parse(), "staging")
    assert "'staging'" in other


def test_an_environment_the_policy_does_not_list_is_named() -> None:
    (message,) = _findings(_contract(computeClass="serve-bi"), _parse(), "qa")
    assert "'qa' is not one fluid.compute.yaml maps (dev, staging, prod)" in message


def test_warehouse_and_class_together_keep_the_class() -> None:
    contract = _contract(computeClass="transform-small", warehouse="LOANS_WH")
    (message,) = _findings(contract, _parse(), "dev")
    assert "sets warehouse and computeClass, which cannot be used together" in message
    assert "the class chooses the warehouse. Remove one of them." in message


def test_a_class_on_a_build_that_does_not_run_on_snowflake_is_refused() -> None:
    contract = _contract(computeClass="transform-small")
    contract["builds"][0]["execution"]["runtime"]["platform"] = "aws"
    (message,) = _findings(contract, _parse(), "dev")
    assert "runtime.platform is aws" in message
    del contract["builds"][0]["execution"]["runtime"]["platform"]
    (message,) = _findings(contract, _parse(), "dev")
    assert "runtime.platform is not set" in message


@pytest.mark.parametrize("value", ["", " serve-bi", "serve bi", "a" * 70, 3, ["x"], None])
def test_a_class_that_is_no_name_is_refused(value: Any) -> None:
    (message,) = _findings(_contract(computeClass=value), _parse(), "dev")
    assert "is not a class name" in message


# --- the review edges -------------------------------------------------------------------------


_BASE = "fluidComputePolicy: 1\nenvironments: [dev, prod]\n"


@pytest.mark.parametrize(
    "text",
    [
        _BASE + 'snowflake:\n  classes:\n    a:\n      warehouses: {dev: W1, prod: "W2\\n"}\n',
        _BASE + "snowflake:\n  classes:\n    a:\n      warehouses:\n        dev: |\n          W1\n",
        'fluidComputePolicy: 1\nenvironments: ["dev\\n"]\n',
        _BASE + 'snowflake:\n  classes:\n    "a\\n":\n      warehouses: {dev: W}\n',
        _BASE + 'defaultEnvironment: "dev\\n"\n',
        _BASE
        + 'snowflake:\n  defaultClass: "a\\n"\n  classes:\n    a:\n      warehouses: {dev: W}\n',
        _BASE + 'snowflake:\n  classes:\n    a:\n      warehouses: {dev: W, "prod\\n": P}\n',
    ],
    ids=[
        "warehouse-trailing-newline",
        "warehouse-block-scalar",
        "environment",
        "class",
        "default-environment",
        "default-class",
        "warehouse-environment",
    ],
)
def test_a_name_with_a_trailing_line_break_is_refused(text: str) -> None:
    refused = _refused(text)
    assert refused.kind == "compute-policy-invalid"


@pytest.mark.parametrize("name", ["W", "w_1$", "_x", "A" * 255])
def test_a_plain_warehouse_name_is_accepted(name: str) -> None:
    text = _BASE + f"snowflake:\n  classes:\n    a:\n      warehouses: {{dev: {name}}}\n"
    assert _parse(text).snowflake_classes["a"].warehouses["dev"] == name


def test_a_timeout_written_as_a_float_is_a_whole_number() -> None:
    text = (
        _BASE
        + "snowflake:\n  classes:\n    a:\n      statementTimeoutSeconds: 3600.0\n"
        + "      statementQueuedTimeoutSeconds: 0.0\n      warehouses: {dev: W}\n"
    )
    klass = _parse(text).snowflake_classes["a"]
    assert klass.statement_timeout_seconds == 3600
    assert isinstance(klass.statement_timeout_seconds, int)
    assert klass.statement_queued_timeout_seconds == 0
    assert isinstance(klass.statement_queued_timeout_seconds, int)


@pytest.mark.skipif(os.name == "nt", reason="symbolic links")
@pytest.mark.parametrize("through", [None, "other.yaml"], ids=["itself", "another link"])
def test_a_policy_that_links_to_itself_is_refused_as_a_policy_problem(
    tmp_path: Path, through: Optional[str]
) -> None:
    """On every Python version: ``Path.resolve`` raises for such a link before 3.13 only."""
    root = _workspace(tmp_path, policy=None)
    policy = root / cp.POLICY_FILENAME
    if through is None:
        policy.symlink_to(policy)
    else:
        policy.symlink_to(root / through)
        (root / through).symlink_to(policy)
    with pytest.raises(cp.ComputePolicyError) as caught:
        cp.locate(root / "products" / "loans" / "contract.fluid.yaml")
    assert caught.value.kind == "compute-policy-unreadable"


def test_a_contract_that_names_no_class_never_looks_for_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def touched(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("the policy file was looked for")

    monkeypatch.setattr(cp, "locate", touched)
    monkeypatch.setattr(cp, "load_policy", touched)
    for resources in ({}, {"warehouse": "LOANS_WH"}, {"cpu": "2"}):
        assert cp.validation_findings(_contract(**resources), tmp_path / "c.yaml") == []
    assert cp.validation_findings({"builds": "not a list"}, tmp_path / "c.yaml") == []
    assert cp.validation_findings({"builds": [None, "x", {"execution": []}]}, None) == []


@pytest.mark.parametrize("shape", [None, "text", [], ["x"], 3])
def test_odd_shapes_of_a_build_name_no_class_and_break_nothing(shape: Any) -> None:
    contract = {
        "builds": [{"id": "b", "execution": shape}, {"id": "c", "execution": {"runtime": shape}}]
    }
    assert cp.declared_classes(contract) == []
    contract = {"builds": [{"id": "b", "execution": {"runtime": {"resources": shape}}}]}
    assert cp.declared_classes(contract) == []


def test_the_policy_is_found_from_the_contract_and_not_from_a_parent_without_a_workspace_file(
    tmp_path: Path,
) -> None:
    root = _workspace(tmp_path, marker=False, policy=None)
    (root / cp.POLICY_FILENAME).write_text(_POLICY)
    assert cp.locate(root / "products" / "loans" / "contract.fluid.yaml")[1] is None


# ------------------------------------------------- a workspace above the contract is not trusted

_CONTRACT = ("products", "loans", "contract.fluid.yaml")


def _refusal_kind(root: Path) -> str:
    with pytest.raises(cp.ComputePolicyError) as caught:
        cp.locate(root.joinpath(*_CONTRACT))
    assert caught.value.kind == "compute-policy-outside-repository"
    return str(caught.value)


def test_a_policy_above_the_repository_is_refused(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    (root / ".git").rmdir()
    (root / "products" / ".git").mkdir()
    assert "is not inside the repository" in _refusal_kind(root)


def test_a_policy_above_a_contract_in_no_repository_is_refused(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    (root / ".git").rmdir()
    _refusal_kind(root)


def _names_a_root(root: Path, value: str = ".") -> None:
    (root / "fluid.workspace.yaml").write_text(f"version: 1\nref_root: {value}\n")


def test_in_no_repository_a_workspace_that_names_a_root_is_trusted(tmp_path: Path) -> None:
    """A container image or an unpacked archive has no ``.git``."""
    root = _workspace(tmp_path)
    (root / ".git").rmdir()
    _names_a_root(root)
    assert cp.locate(root.joinpath(*_CONTRACT))[1] == (root / cp.POLICY_FILENAME).resolve()


def test_a_named_root_that_does_not_hold_the_contract_is_not_trusted(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    (root / ".git").rmdir()
    (root / "other").mkdir()
    _names_a_root(root, "other")
    _refusal_kind(root)


def test_a_workspace_planted_in_a_temp_root_is_not_trusted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _workspace(tmp_path)
    (root / ".git").rmdir()
    _names_a_root(root, "products")  # a root the loader accepts, under a file it must not
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    _refusal_kind(root)


def test_a_workspace_root_switched_off_trusts_no_ancestor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _workspace(tmp_path)
    (root / ".git").rmdir()
    _names_a_root(root)
    monkeypatch.setenv("FLUID_IGNORE_WORKSPACE_REF_ROOT", "1")
    _refusal_kind(root)


def test_the_refusal_names_the_ways_out(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    (root / ".git").rmdir()
    with pytest.raises(cp.ComputePolicyError) as caught:
        cp.locate(root.joinpath(*_CONTRACT))
    assert "git repository" in caught.value.remediation and "ref_root" in caught.value.remediation


def test_a_git_file_marks_a_repository(tmp_path: Path) -> None:
    """A worktree and a submodule have a ``.git`` file."""
    root = _workspace(tmp_path)
    (root / ".git").rmdir()
    (root / ".git").write_text("gitdir: elsewhere\n")
    assert cp.locate(root.joinpath(*_CONTRACT))[1] == (root / cp.POLICY_FILENAME).resolve()


def test_in_no_repository_the_contracts_own_folder_is_trusted(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    (root / ".git").rmdir()
    own = root.joinpath(*_CONTRACT).parent
    (own / cp.POLICY_FILENAME).write_text(_POLICY)
    assert cp.locate(own / "contract.fluid.yaml")[1] == (own / cp.POLICY_FILENAME).resolve()


def test_a_home_that_is_a_repository_does_not_make_it_a_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _workspace(tmp_path)
    monkeypatch.setenv("HOME", str(root))
    _refused_beside(root, "that folder is a home folder, and a policy there is never read")


def _refused_beside(root: Path, why: str) -> None:
    """The refusal says why, and the way out it names is the contract's own folder."""
    with pytest.raises(cp.ComputePolicyError) as caught:
        cp.locate(root.joinpath(*_CONTRACT))
    assert why in str(caught.value)
    assert "inside the repository" not in str(caught.value)
    own = root.joinpath(*_CONTRACT).parent.resolve()
    assert caught.value.remediation == f"Put {cp.POLICY_FILENAME} beside the contract in {own}."


@pytest.mark.parametrize(
    "reason, why",
    [
        ("home_ancestor", "that folder holds a home folder"),
        ("user_home", "that folder is a home folder"),
        ("temp_root", "that folder is a temp folder"),
        ("filesystem_root", "that folder is the filesystem root"),
    ],
)
def test_a_broad_workspace_is_named_for_what_it_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str, why: str
) -> None:
    from fluid_build.providers import _duckdb_sandbox

    root = _workspace(tmp_path)  # in a repository, and naming its root: neither helps here
    _names_a_root(root)
    monkeypatch.setattr(_duckdb_sandbox, "broad_root_reason", lambda path: reason)
    _refused_beside(root, why)


def test_a_refused_ref_root_is_named(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    (root / ".git").rmdir()
    (root / "other").mkdir()
    _names_a_root(root, "other")
    _refused_beside(root, "the ref_root in its fluid.workspace.yaml is not accepted")


def test_the_switch_that_turns_ref_root_off_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _workspace(tmp_path)
    (root / ".git").rmdir()
    _names_a_root(root)
    monkeypatch.setenv("FLUID_IGNORE_WORKSPACE_REF_ROOT", "1")
    _refused_beside(root, "FLUID_IGNORE_WORKSPACE_REF_ROOT is set")


@pytest.mark.skipif(os.name == "nt", reason="hard links")
def test_a_policy_with_a_second_name_is_not_read(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    os.link(root / cp.POLICY_FILENAME, tmp_path / "second-name.yaml")
    with pytest.raises(cp.ComputePolicyError) as caught:
        cp.load_policy(root / cp.POLICY_FILENAME)
    assert caught.value.kind == "compute-policy-unreadable"


@pytest.mark.skipif(os.name == "nt", reason="symbolic links")
def test_a_link_is_not_followed_by_the_read(tmp_path: Path) -> None:
    root = _workspace(tmp_path, policy=None)
    (tmp_path / "real.yaml").write_text(_POLICY)
    (root / cp.POLICY_FILENAME).symlink_to(tmp_path / "real.yaml")
    with pytest.raises(cp.ComputePolicyError):
        cp.load_policy(root / cp.POLICY_FILENAME)
