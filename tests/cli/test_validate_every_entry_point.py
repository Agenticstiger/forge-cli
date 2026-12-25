# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Every way to validate a contract gives the verdict of ``fluid validate <contract>``.

A run over a workspace, ``run_on_contract_dict`` (the check before a Data Mesh Manager publish)
and the ``validate_contract`` MCP tool ran the schema check only. The contract here is right by
the schema and asks for a permission no Snowflake grant has, which ``fluid apply`` refuses.
"""

from __future__ import annotations

import copy
import importlib
import json
from pathlib import Path
from typing import Any, Callable, Dict, List

import pytest
import yaml

from fluid_build.cli import main
from fluid_build.cli import validate as validate_mod
from fluid_build.cli.mcp.dispatch import _call_tool

pytestmark = pytest.mark.unit

GRANT = {"principal": "role:SHELF_READER", "permissions": ["read"]}


def _contract(permission: str = "read") -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "library.loans",
        "name": "Library loans",
        "description": "Book loans of a public library.",
        "domain": "library",
        "metadata": {"layer": "Gold", "owner": {"team": "circulation"}},
        "accessPolicy": {"grants": [{**GRANT, "permissions": [permission]}]},
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {
                    "platform": "snowflake",
                    "format": "snowflake_table",
                    "location": {"database": "SHELF_DB", "schema": "LENDING", "table": "LOANS"},
                },
                "contract": {"schema": [{"name": "BOOK_ID", "type": "integer"}]},
            }
        ],
    }


def _by_file(root: Path, contract: Dict[str, Any], capsys: Any) -> List[str]:
    main(["validate", _written(root, contract), "--format", "json"])
    return json.loads(capsys.readouterr().out)["errors"]


def _by_workspace(root: Path, contract: Dict[str, Any], capsys: Any) -> List[str]:
    (root / "fluid.workspace.yaml").write_text("name: library\n", encoding="utf-8")
    _written(root, contract)
    main(["validate", "--format", "json"])
    (product,) = json.loads(capsys.readouterr().out)["products"]
    return product["errors"]


def _by_dict(root: Path, contract: Dict[str, Any], capsys: Any) -> List[str]:
    result, code = validate_mod.run_on_contract_dict(contract)
    assert code == (1 if result.errors else 0)
    return result.errors


def _by_mcp(root: Path, contract: Dict[str, Any], capsys: Any) -> List[str]:
    arguments = {"contract_path": _written(root, contract)}
    report = _call_tool("validate_contract", arguments, read_only=True)
    errors = [issue["message"] for issue in report["issues"] if issue["severity"] == "error"]
    assert report["passes_schema"] is not bool(errors)
    # The tool also asks for a semantics block, which fluid validate does not.
    return [message for message in errors if "semantics block" not in message]


def _written(root: Path, contract: Dict[str, Any]) -> str:
    path = root / "loans" / "contract.fluid.yaml"
    path.parent.mkdir(exist_ok=True)
    path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    return str(path)


ENTRIES = pytest.mark.parametrize(
    "entry",
    [_by_file, _by_workspace, _by_dict, _by_mcp],
    ids=["file", "workspace", "dict", "mcp tool"],
)


@pytest.fixture(autouse=True)
def _workdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)


@ENTRIES
def test_a_grant_no_binding_can_apply_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], entry: Callable[..., List[str]]
) -> None:
    errors = entry(tmp_path, _contract("borrow"), capsys)

    assert any("borrow" in message for message in errors), errors


@ENTRIES
def test_a_contract_every_binding_can_apply_passes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], entry: Callable[..., List[str]]
) -> None:
    assert entry(tmp_path, _contract(), capsys) == []


@ENTRIES
def test_a_check_that_stops_is_an_error_everywhere(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    entry: Callable[..., List[str]],
) -> None:
    def stops(_: Any) -> Any:
        raise RuntimeError("no such shelf")

    monkeypatch.setattr("fluid_build.iac.governance_validation.validate_governance", stops)

    (message,) = entry(tmp_path, _contract(), capsys)

    assert "The governance check stopped with RuntimeError" in message


def test_the_contract_given_is_not_changed() -> None:
    contract = _contract()
    before = copy.deepcopy(contract)

    validate_mod.run_on_contract_dict(contract)

    assert contract == before


def test_a_workspace_reads_each_products_own_file_for_its_checks(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rules that look beside the contract get the product's path, not the workspace's."""
    seen: List[str] = []
    rules = validate_mod._run_contract_rules

    def recording(contract: Any, version: Any, result: Any, args: Any, *rest: Any, **kw: Any):
        seen.append(args.contract)
        return rules(contract, version, result, args, *rest, **kw)

    monkeypatch.setattr(validate_mod, "_run_contract_rules", recording)

    assert _by_workspace(tmp_path, _contract(), capsys) == []

    assert [Path(path).parts[-2:] for path in seen] == [("loans", "contract.fluid.yaml")]


# -- what lies beside the contract --------------------------------------------------------------


def _with_class(root: Path, *, repository: bool = True) -> Dict[str, Any]:
    """A contract whose build names a compute class that its own workspace defines."""
    # A workspace's policy is read inside the repository the contract is in, or with no
    # repository when the workspace file names its root.
    if repository:
        (root / ".git").mkdir(exist_ok=True)
    workspace = "name: library\n" if repository else "name: library\nref_root: .\n"
    (root / "fluid.workspace.yaml").write_text(workspace, encoding="utf-8")
    (root / "fluid.compute.yaml").write_text(
        yaml.safe_dump(
            {
                "fluidComputePolicy": 1,
                "environments": ["dev", "attic"],
                "snowflake": {"classes": {"small": {"warehouses": {"dev": "DESK_WH"}}}},
            }
        ),
        encoding="utf-8",
    )
    contract = _contract()
    contract["builds"] = [
        {
            "id": "load_loans",
            "pattern": "embedded-logic",
            "engine": "sql",
            "properties": {"sql": "SELECT 1 AS BOOK_ID"},
            "execution": {
                "trigger": {"type": "manual"},
                "runtime": {"platform": "snowflake", "resources": {"computeClass": "small"}},
            },
        }
    ]
    return contract


def _elsewhere(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    other = tmp_path / "elsewhere"
    other.mkdir()
    monkeypatch.chdir(other)


def _class_messages(messages: List[str]) -> List[str]:
    return [message for message in messages if "compute" in message.lower()]


@pytest.mark.parametrize("repository", [True, False], ids=["repository", "named-root"])
def test_a_path_is_where_the_rules_look_not_the_directory_of_the_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repository: bool
) -> None:
    home = tmp_path / "library"
    home.mkdir()
    contract = _with_class(home, repository=repository)
    path = _written(home, contract)
    _elsewhere(tmp_path, monkeypatch)

    result, _code = validate_mod.run_on_contract_dict(contract, contract_path=path, env="dev")

    assert _class_messages([*result.errors, *result.warnings]) == []

    result, _code = validate_mod.run_on_contract_dict(contract, contract_path=path, env="attic")

    assert any("attic" in message for message in _class_messages(result.errors)), result.errors


def test_without_a_path_nothing_beside_the_process_is_read_and_a_warning_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    contract = _with_class(tmp_path)
    contract["consumes"] = [{"productId": "library.books", "exposeId": "books"}]

    def reads(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("a file beside the process was looked for")

    # It takes ``index_contract_paths`` by name: imported first below, it would keep the stand-in.
    importlib.import_module("fluid_build.build_runners._reference_files")
    monkeypatch.setattr("fluid_build.compute_policy.locate", reads)
    monkeypatch.setattr("fluid_build.forge.product_types._iter_fluid_yaml", reads)
    monkeypatch.setattr("fluid_build.util.upstream_discovery.index_contract_paths", reads)

    result, code = validate_mod.run_on_contract_dict(contract)

    assert (result.errors, code) == ([], 0)
    (unread,) = [m for m in result.warnings if "were not read" in m]
    assert "the compute classes it names, the products it consumes were not checked" in unread


def test_the_mcp_tool_reads_no_other_file_and_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "library"
    home.mkdir()
    path = _written(home, _with_class(home))
    _elsewhere(tmp_path, monkeypatch)

    report = _call_tool("validate_contract", {"contract_path": path}, read_only=True)

    messages = [issue["message"] for issue in report["issues"]]
    (said,) = _class_messages(messages)
    assert "were not read" in said


def test_a_path_as_typed_reads_the_workspace_above_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``publish contract.fluid.yaml`` in the product's folder checks what validate checks there."""
    (tmp_path / "fluid.workspace.yaml").write_text("name: library\n", encoding="utf-8")
    (tmp_path / ".git").mkdir()
    upstream = tmp_path / "books" / "contract.fluid.yaml"
    upstream.parent.mkdir()
    books = {**_contract(), "id": "library.books", "metadata": _layer("Gold")}
    upstream.write_text(yaml.safe_dump(books, sort_keys=False), encoding="utf-8")
    contract = {
        **_contract(),
        "metadata": _layer("Silver"),
        "consumes": [{"productId": "library.books", "exposeId": "loans"}],
    }
    path = Path(_written(tmp_path, contract))
    monkeypatch.chdir(path.parent)

    by_name = validate_mod.validate_loaded_contract(contract, contract_path=path.name)
    in_full = validate_mod.validate_loaded_contract(contract, contract_path=str(path))

    assert in_full.errors and "composition rule" in in_full.errors[0]
    assert by_name.errors == in_full.errors


def _layer(layer: str) -> Dict[str, Any]:
    return {"layer": layer, "owner": {"team": "circulation"}}


@pytest.mark.parametrize(
    "part, said",
    [
        ("repository", "the dbt projects its Databricks builds run"),
        ("reference", "the products its columns reference"),
    ],
)
def test_the_warning_names_each_thing_that_was_not_read(part: str, said: str) -> None:
    contract = _contract()
    if part == "repository":
        contract["exposes"][0]["binding"]["platform"] = "databricks"
        contract["builds"] = [{"id": "load_loans", "engine": "dbt", "repository": "./shelves"}]
    else:
        column = contract["exposes"][0]["contract"]["schema"][0]
        column["labels"] = {"references": "library.books.BOOK_ID"}
    result = validate_mod.ValidationResult(is_valid=True)

    validate_mod._add_unread_workspace(result, contract)

    (warning,) = result.warnings
    assert said in warning


def test_the_mcp_tool_cuts_a_finding_that_names_a_policy_setting() -> None:
    from fluid_build.cli.mcp.dispatch import _without_settings

    refused = (
        "builds[0]: sink.auth names SHELF_KEY. The run refuses it until the operator adds it to "
        "FLUID_ACQUISITION_SECRET_REF_ALLOWLIST, now DESK_KEY@desk.example.org"
    )

    said = _without_settings(refused, "/builds/0")

    assert said.startswith("builds[0]: sink.auth names SHELF_KEY. The rest names a setting")
    assert "DESK_KEY" not in said
    assert _without_settings("set FLUID_SECRET_SCHEMES", "/builds/0").startswith(
        "/builds/0 is refused. The rest names a setting"
    )


def test_the_mcp_tool_cuts_a_list_of_prefixes_however_they_were_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``aws://`` is another spelling of ``aws-sm://``, and a Spark finding names no setting."""
    from fluid_build.cli.mcp.dispatch import _without_settings
    from fluid_build.secrets.policy import SecretPolicyError, check_prefix
    from fluid_build.secrets.ref import parse_secret_ref

    monkeypatch.setenv("FLUID_SECRET_PREFIXES", "aws://reading-room/")
    with pytest.raises(SecretPolicyError) as refusal:
        check_prefix(parse_secret_ref("aws-sm://attic/key"))
    finding = f"Spark build b: {refusal.value.what}. {refusal.value.why}"
    assert "reading-room" in finding

    said = _without_settings(finding, "")

    assert "aws-sm://attic/key cannot resolve" in said
    assert "reading-room" not in said


def test_the_mcp_tool_keeps_a_finding_that_shows_no_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A word that a setting holds too, ``file`` here, takes nothing away."""
    monkeypatch.setenv("FLUID_SECRET_SCHEMES", "env,file,vault")
    contract = {**_contract(), "consumes": [{"productId": "library.books", "exposeId": "books"}]}
    from fluid_build.cli.mcp.dispatch import _contract_check

    assert any(
        m.startswith("The files beside the contract") for m in _contract_check(contract).warnings
    )


def test_the_mcp_tool_gives_no_reason_that_comes_from_the_servers_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FLUID_SECRET_PREFIXES", "env://READING_ROOM_")
    monkeypatch.delenv("SHELF_TABLE", raising=False)
    contract = _contract()
    contract["exposes"][0]["binding"]["location"]["table"] = "{{ env.SHELF_TABLE }}"
    contract["builds"] = [
        {
            "id": "load_loans",
            "pattern": "acquisition",
            "properties": {
                "source": {
                    "connection": {"secretRef": "env://ATTIC_KEY"}  # pragma: allowlist secret
                }
            },
        }
    ]
    from fluid_build.cli.mcp.dispatch import _contract_check

    given = validate_mod.validate_loaded_contract(contract)
    assert any("READING_ROOM_" in message for message in given.errors), given.errors
    assert any("SHELF_TABLE" in message for message in given.warnings), given.warnings

    shown = _contract_check(contract)

    said = [*shown.errors, *shown.warnings]
    assert not [message for message in said if "READING_ROOM_" in message]
    assert not [message for message in said if "SHELF_TABLE" in message]
    (refused,) = [message for message in shown.errors if "env://ATTIC_KEY" in message]
    assert "is left out: run fluid validate there" in refused


def test_the_mcp_tool_lists_a_finding_once(tmp_path: Path) -> None:
    path = _written(tmp_path, {**_contract("borrow"), "name": 5})

    report = _call_tool("validate_contract", {"contract_path": path}, read_only=True)

    messages = [issue["message"] for issue in report["issues"]]
    assert len(messages) == len(set(messages)) >= 2


def _with_registry(url: str) -> Dict[str, Any]:
    contract = _contract()
    del contract["accessPolicy"]
    contract["exposes"] = [
        {
            "exposeId": "loans",
            "kind": "stream",
            "binding": {
                "platform": "confluent",
                "format": "kafka_topic",
                "location": {"topic": "loans.v1"},
                "serialization": {"value": "json"},
                "properties": {"registry": {"kind": "confluent", "url": url}},
            },
            "contract": {"schema": [{"name": "book_id", "type": "string"}]},
        }
    ]
    return contract


@pytest.fixture
def lookups(monkeypatch: pytest.MonkeyPatch) -> List[str]:
    """The names asked of the resolver, which answers with a documentation address."""
    import socket

    asked: List[str] = []
    real = socket.getaddrinfo

    def answer(host: Any, port: Any, *args: Any, flags: int = 0, **kwargs: Any) -> Any:
        if flags & socket.AI_NUMERICHOST:
            return real(host, port, *args, flags=flags, **kwargs)
        asked.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("203.0.113.9", 0))]

    monkeypatch.setattr("socket.getaddrinfo", answer)
    return asked


def test_the_mcp_tool_looks_up_no_host_name_and_says_so(tmp_path: Path, lookups: List[str]) -> None:
    contract = _with_registry("https://catalogue.example.org")
    path = _written(tmp_path, contract)

    report = _call_tool("validate_contract", {"contract_path": path}, read_only=True)

    assert lookups == []
    messages = [issue["message"] for issue in report["issues"]]
    assert [m for m in messages if m.startswith("No host name was looked up")], messages

    beside = validate_mod.validate_loaded_contract(contract, contract_path=path)

    assert "catalogue.example.org" in lookups
    # A name that was not looked up is let pass, not refused.
    refused = [issue["message"] for issue in report["issues"] if issue["severity"] == "error"]
    assert [m for m in refused if "semantics block" not in m] == beside.errors
    assert not [m for m in beside.warnings if m.startswith("No host name was looked up")]


def test_a_metadata_address_is_refused_without_a_lookup(lookups: List[str]) -> None:
    result = validate_mod.validate_loaded_contract(_with_registry("http://169.254.169.254"))

    assert any("link-local" in message for message in result.errors), result.errors
    assert lookups == []


def test_publish_gives_the_rules_the_contracts_file_and_overlay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fluid_build.cli import datamesh_manager

    seen: Dict[str, Any] = {}

    def recording(contract: Any, **given: Any) -> Any:
        seen.update(given)
        return None, 1

    monkeypatch.setattr(datamesh_manager, "run_on_contract_dict", recording, raising=False)
    path = _written(tmp_path, _contract())

    code = main(["datamesh-manager", "publish", path, "--validation-mode", "strict", "--dry-run"])

    assert code == 1
    assert (seen["contract_path"], seen["env"]) == (path, None)


# -- contracts the schema refuses ------------------------------------------------------------------

_SHAPES = [None, 5, "text", [], ["text"], {}, {"text": 5}]


@pytest.mark.parametrize(
    "key",
    [
        "sovereignty",
        "agentPolicy",
        "accessPolicy",
        "metadata",
        "consumes",
        "builds",
        "exposes",
        "packaging",
        "environments",
        "extensions",
        "alerts",
        "privacy",
        "policy",
        "binding",
        "contract",
        "semantics",
        "lifecycle",
        "qos",
        "exposeId",
    ],
)
def test_a_contract_the_schema_refuses_keeps_its_schema_errors(key: str) -> None:
    """No rule takes the schema errors away by stopping on the shape they name."""
    for shape in _SHAPES:
        inside = _contract()
        inside["exposes"][0][key] = shape
        for contract in ({**_contract(), key: shape}, inside):
            schema = validate_mod.FluidSchemaManager().validate_contract(
                copy.deepcopy(contract), offline_only=True
            )

            result = validate_mod.validate_loaded_contract(contract, plugins=False)

            if schema.errors:
                assert result.errors, (key, shape)
