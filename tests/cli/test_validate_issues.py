# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid validate``: the authoring lint, and the ``issues[]`` every finding becomes.

The agent eval of #851 (``tests/agent_evals``) found the validate loop to be what
makes an agent's contract right: an agent with the FLUID skills and a validate hook
passed 11 of 11 scenarios. Two things it could not catch then are pinned here:

* the authoring lint: a placeholder or invented email (the embedded forge arm made
  one up in all 9 of its runs), the starter template's values, TODO and ``<...>``
  stand-ins, and an SDP that joins or consumes another product;
* the JSON shape: each error, warning and note is also an ``issues[]`` entry with a
  stable code, a JSON pointer, a fix and an example, so an agent knows where to edit
  and what to write.
"""

from __future__ import annotations

import ast
import copy
import json
import re
import shlex
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest
import yaml

from fluid_build import _error_catalog as catalog
from fluid_build._validation_issues import ISSUE_KEYS, json_pointer, message_pointer

REPO = Path(__file__).resolve().parents[2]

#: A clean contract in the shape the eval's reference solutions have: a team, no email.
BASE: Dict[str, Any] = {
    "fluidVersion": "0.7.6",
    "kind": "DataProduct",
    "id": "sales.orders_raw",
    "name": "orders_raw",
    "description": "Raw orders from the shop's daily CSV export, with types and checks.",
    "domain": "sales",
    "metadata": {"productType": "SDP", "layer": "Bronze", "owner": {"team": "sales-data"}},
    "builds": [
        {
            "id": "ingest_orders",
            "pattern": "embedded-logic",
            "engine": "sql",
            "properties": {"sql": "SELECT * FROM read_csv_auto('data/orders.csv', header=true)"},
            "execution": {
                "trigger": {"type": "schedule", "cron": "0 2 * * *"},
                "runtime": {"platform": "local"},
            },
        }
    ],
    "exposes": [
        {
            "exposeId": "orders_raw",
            "kind": "table",
            "binding": {
                "platform": "local",
                "format": "parquet",
                "location": {"path": "runtime/out/orders_raw.parquet"},
            },
            "contract": {
                "schema": [
                    {"name": "order_id", "type": "string", "required": True},
                    {"name": "amount", "type": "decimal(12,2)", "required": True},
                ]
            },
        }
    ],
}

LINT_CODES = {
    "ERR_CONTRACT_PLACEHOLDER_EMAIL",
    "ERR_CONTRACT_TEMPLATE_RESIDUE",
    "ERR_CONTRACT_PLACEHOLDER_VALUE",
    "ERR_CONTRACT_SDP_JOINS",
    "ERR_CONTRACT_SDP_CONSUMES_PRODUCTS",
    "ERR_CONTRACT_UNRENDERED_BUILD_STEP_REF",
}


def _contract(**changes: Any) -> Dict[str, Any]:
    """``BASE`` with ``changes`` merged in: a mapping merges, anything else replaces."""
    doc = copy.deepcopy(BASE)
    _merge(doc, changes)
    return doc


def _merge(into: Dict[str, Any], changes: Dict[str, Any]) -> None:
    for key, value in changes.items():
        if isinstance(value, dict) and isinstance(into.get(key), dict):
            _merge(into[key], value)
        elif isinstance(value, list) and isinstance(into.get(key), list):
            # Lists merge by position, so an example can patch the first expose.
            for index, item in enumerate(value):
                if index < len(into[key]) and isinstance(item, dict):
                    _merge(into[key][index], item)
                elif index < len(into[key]):
                    into[key][index] = item
                else:
                    into[key].append(item)
        else:
            into[key] = value


@pytest.fixture
def run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture):
    """``fluid validate <contract> --offline [args]``, in-process: ``(exit code, stdout)``."""
    from fluid_build.cli import main
    from fluid_build.credentials.dotenv_store import DOTENV_SWITCH

    monkeypatch.delenv(DOTENV_SWITCH, raising=False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".fluid").mkdir()  # a workspace boundary: the composition scan stops here

    def invoke(contract: Dict[str, Any], *args: str) -> Tuple[int, str]:
        path = tmp_path / "contract.fluid.yaml"
        path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
        capsys.readouterr()
        try:
            code = main(["validate", str(path), "--offline", *args])
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
        return code, capsys.readouterr().out

    return invoke


def _json(run, contract: Dict[str, Any], *args: str) -> Tuple[int, Dict[str, Any]]:
    code, out = run(contract, "--format", "json", *args)
    return code, json.loads(out[out.index("{") :])


def _issues(doc: Dict[str, Any], code: str) -> List[Dict[str, Any]]:
    return [issue for issue in doc.get("issues", []) if issue["code"] == code]


def _resolve(document: Any, pointer: str) -> Any:
    """The value at an RFC 6901 ``pointer``; ``KeyError``/``IndexError`` when absent."""
    node = document
    for token in pointer.split("/")[1:] if pointer else []:
        token = token.replace("~1", "/").replace("~0", "~")
        node = node[int(token)] if isinstance(node, list) else node[token]
    return node


# ---------------------------------------------------------------------------
# The base is clean, and a clean contract keeps the document it always had
# ---------------------------------------------------------------------------


def test_a_clean_contract_has_no_issues_and_the_document_it_always_had(run) -> None:
    code, doc = _json(run, BASE, "--strict")

    assert code == 0, doc
    assert list(doc) == ["valid", "schema_version", "errors", "warnings", "validation_time"]


# ---------------------------------------------------------------------------
# Authoring lint
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "address",
    [
        "sales-data@example.com",  # what the forge arm invented in #851
        "orders@mail.example.org",
        "data-team@company.com",  # the starter template's
        "ops@billing.example",
        "ops@company.co.uk",
        "noreply@acme-retail.io",
        "owner@acme-retail.io",
        "test@acme-retail.io",
    ],
)
def test_a_placeholder_owner_email_is_a_warning_with_its_fix(run, address: str) -> None:
    contract = _contract(metadata={"owner": {"email": address}})

    plain, doc = _json(run, contract)
    strict, _ = _json(run, contract, "--strict")

    assert (plain, strict) == (0, 1), "a warning: validate passes, --strict fails"
    [issue] = _issues(doc, "ERR_CONTRACT_PLACEHOLDER_EMAIL")
    assert issue["severity"] == "warning"
    assert issue["pointer"] == "/metadata/owner/email"
    assert address in issue["message"]
    assert issue["fix"] == (
        "Use the owning team's real address, never a guess; if there is none, "
        "delete the key (it is optional)."
    )
    assert "@" not in issue["example"], "the example must not teach another address"


@pytest.mark.parametrize(
    "address", ["sales-data@acme-retail.io", "orders-team@shop.co.uk", "dpo@examplefirm.com"]
)
def test_an_address_that_may_be_real_is_not_flagged(run, address: str) -> None:
    code, doc = _json(run, _contract(metadata={"owner": {"email": address}}), "--strict")

    assert code == 0, doc
    assert "issues" not in doc


def test_a_placeholder_address_inside_a_contact_text_is_flagged_where_it_is(run) -> None:
    contract = _contract(metadata={"owner": {"oncall": "Page analysts@example.com first."}})

    _, doc = _json(run, contract)

    [issue] = _issues(doc, "ERR_CONTRACT_PLACEHOLDER_EMAIL")
    assert issue["pointer"] == "/metadata/owner/oncall"
    assert issue["fix"] == "Replace it with a real address, never a guess, or remove it."


def test_only_contact_fields_are_read_for_addresses() -> None:
    """An access grant's principal is the governance check's: not a contact."""
    from fluid_build.cli._authoring_lint import lint_contract

    contract = _contract(
        accessPolicy={"grants": [{"principal": "group:analysts@example.com"}]},
        description="Questions go to analysts@example.com.",
    )

    assert not [f for f in lint_contract(contract) if f.event == "contract_placeholder_email"]


@pytest.mark.parametrize(
    "value",
    [
        "postgresql://svc:Hunter2Secret99@db.staging.test:5432/orders",  # pragma: allowlist secret
        "redis://:Hunter2Secret99@cache.example.org/0",
        "svc:Hunter2Secret99@db.example.com",
        # the final security check's attack strings: a credential's tail is never an address
        "svc:ab!Hunter2Secret99@db.staging.test",
        "svc:p@Hunter2Secret99@db.staging.test",
        "svc%3AHunter2Secret99@db.staging.test",
        "smtp password=Hunter2Secret99@mail.test",
    ],
)
def test_a_uris_credentials_are_never_read_as_an_address(value: str) -> None:
    """``user:password@host`` is a URI's userinfo: echoing the "address" would print the
    password past the console's URL redaction (security review of this change)."""
    from fluid_build.cli._authoring_lint import lint_contract

    contract = _contract(metadata={"owner": {"oncall": value}}, support_email=value)

    findings = lint_contract(contract)

    assert not [f for f in findings if f.event == "contract_placeholder_email"]
    assert all("Hunter2Secret99" not in f.message for f in findings)


def test_a_starter_value_is_named_by_its_token_never_quoted() -> None:
    """A value can be a connection string: a cut-off quote of it would print a password
    past the URL redaction, which needs the ``@`` (the final security check of this change)."""
    from fluid_build.cli._authoring_lint import lint_contract

    dsn = (
        "postgresql://svc_reader:"
        + "Xk9vQ2mLp7RtZs4WbN8cYh3JdF6gUe1AqPw0Lm5n"  # pragma: allowlist secret
        + "@db.corp.com/starter_table"
    )
    contract = _contract(exposes=[{"binding": {"location": {"dsn": dsn}}}])

    [finding] = [f for f in lint_contract(contract) if f.event == "contract_template_residue"]
    assert "Xk9v" not in finding.message and "svc_reader" not in finding.message
    assert "'starter_table'" in finding.message


def test_catalog_auth_values_are_never_read() -> None:
    """The repo never quotes a ``catalogAuth`` value (``_UNQUOTED_VALUE_PATHS``)."""
    from fluid_build.cli._authoring_lint import lint_contract

    secret = "TODO starter_table s3cr3t-owner@example.com"  # pragma: allowlist secret
    contract = _contract(exposes=[{"binding": {"catalogAuth": {"tokenEnv": secret}}}])

    assert all("s3cr3t" not in f.message for f in lint_contract(contract))
    assert not [f for f in lint_contract(contract) if "catalogAuth" in f.pointer]


@pytest.mark.parametrize(
    ("changes", "pointer"),
    [
        ({"id": "starter-product.starter"}, "/id"),
        ({"name": "starter-product"}, "/name"),
        ({"metadata": {"owner": {"team": "data-team"}}}, "/metadata/owner/team"),
        (
            {
                "builds": [
                    {"properties": {"sql": "SELECT 1 AS id, CURRENT_TIMESTAMP AS created_at"}}
                ]
            },
            "/builds/0/properties/sql",
        ),
        ({"exposes": [{"exposeId": "starter_table"}]}, "/exposes/0/exposeId"),
    ],
)
def test_a_starter_template_value_is_a_warning_at_its_place(
    run, changes: Dict[str, Any], pointer: str
) -> None:
    plain, doc = _json(run, _contract(**changes))

    assert plain == 0
    [issue] = _issues(doc, "ERR_CONTRACT_TEMPLATE_RESIDUE")
    assert issue["pointer"] == pointer
    assert issue["fix"] and issue["fix"] in issue["message"]


@pytest.mark.parametrize(
    ("name", "domain", "fix"),
    [
        ("Sales Orders Raw", "Sales Ops", "sales_ops.sales_orders_raw"),
        # ``data-team`` is residue as the owner's team only: as a domain it is a name like another
        ("Orders", "data-team", "data_team.orders"),
    ],
)
def test_the_starter_id_fix_is_a_valid_id_whatever_the_name(
    run, name: str, domain: str, fix: str
) -> None:
    contract = _contract(id="starter-product.x", name=name, domain=domain)

    _, doc = _json(run, contract)

    [issue] = _issues(doc, "ERR_CONTRACT_TEMPLATE_RESIDUE")
    assert issue["fix"].endswith(f": {fix}.")


def test_a_mailto_placeholder_is_flagged() -> None:
    from fluid_build.cli._authoring_lint import lint_contract

    contract = _contract(metadata={"owner": {"oncall": "mailto:test@example.com"}})

    assert [f.pointer for f in lint_contract(contract)] == ["/metadata/owner/oncall"]


def test_the_starter_id_fix_names_the_contracts_own_domain_and_name(run) -> None:
    _, doc = _json(run, _contract(id="starter-product.starter"))

    [issue] = _issues(doc, "ERR_CONTRACT_TEMPLATE_RESIDUE")
    assert issue["fix"] == "Write the product's own id, <domain>.<name>: sales.orders_raw."


def test_an_unedited_starter_scaffold_is_flagged_value_by_value(
    tmp_path: Path, run, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The command the authoring skill tells agents to run first, exactly."""
    from fluid_build.cli import main

    scaffold = tmp_path / "scaffold"
    scaffold.mkdir()
    monkeypatch.chdir(scaffold)
    rc = main("forge --template starter --non-interactive --yes --target-dir . --no-memory".split())
    assert rc in (0, None)
    contract = yaml.safe_load((scaffold / "contract.fluid.yaml").read_text(encoding="utf-8"))

    plain, doc = _json(run, contract)

    assert plain == 0, "the starter is valid: the lint warns, it does not fail it"
    pointers = {i["pointer"] for i in _issues(doc, "ERR_CONTRACT_TEMPLATE_RESIDUE")}
    assert {"/id", "/name", "/metadata/owner/team", "/exposes/0/exposeId"} <= pointers
    assert any(p.startswith("/builds/0") for p in pointers)
    # It writes no stand-in email: a blank one is left out of the contract.
    assert not _issues(doc, "ERR_CONTRACT_PLACEHOLDER_EMAIL")
    assert "email" not in contract["metadata"]["owner"]


@pytest.mark.parametrize(
    "description", ["TODO", "Owner: TBD", "FIXME before go-live", "Owned by <your-team>"]
)
def test_a_placeholder_value_is_a_warning(run, description: str) -> None:
    _, doc = _json(run, _contract(description=description))

    [issue] = _issues(doc, "ERR_CONTRACT_PLACEHOLDER_VALUE")
    assert issue["pointer"] == "/description"


def test_operators_types_markup_and_lower_case_words_are_not_placeholders(run) -> None:
    contract = _contract(
        description="Orders of the <b>shop</b>, for the todo list app, at <https://shop.io>.",
        builds=[{"properties": {"sql": "SELECT * FROM o WHERE amount <> 0 AND qty < 5 OR x > 2"}}],
    )

    code, doc = _json(run, contract, "--strict")

    assert code == 0, doc.get("issues")


@pytest.mark.parametrize(
    "description",
    [
        "Surrogate key of the site and run row, built as EDG-<site_id>-<yyyymmdd> from the run.",
        "Key of the asset-month row, CAP-<route_id or edge_facility_id>-<yyyymm>.",
        "Identifier of one limit row, <country>-<GP|OC>-v<year>.",
        "GHG Protocol scope: S1, S2 or S3_C<n>.",
    ],
)
def test_a_key_template_is_not_a_placeholder(description: str) -> None:
    """A slot joined to literal text is a template the column's values follow, not a gap."""
    assert not _lint(_contract(description=description), "contract_placeholder_value")


@pytest.mark.parametrize(
    "description",
    [
        "Write <domain>.<name> here.",
        "Owned by <your-team>, here.",
        "Owned by (<team>).",
        "Key <site_id>-<yyyymmdd> goes here.",
    ],
)
def test_a_stand_in_beside_punctuation_is_still_a_placeholder(description: str) -> None:
    """A slot with no literal text next to it leaves only punctuation: a gap, not a template."""
    assert _lint(_contract(description=description), "contract_placeholder_value")


@pytest.mark.parametrize(
    "description",
    [
        "Served from https://<your-host>/api.",
        "Lands in s3://<bucket>/raw.",
        "Role arn:aws:iam::<account-id>:role/x.",
        "Contact <team>@example.com.",
        "Reads projects/<project>/datasets.",
        "Set key=<value> first.",
        "Owner:<your-team>",
        "Written by <first name>.<last name>.",
    ],
)
def test_a_stand_in_in_an_address_or_a_path_is_still_a_placeholder(description: str) -> None:
    """A slot beside ``:``, ``/``, ``@`` or ``=`` is an address or a path, not a key template."""
    assert _lint(_contract(description=description), "contract_placeholder_value")


@pytest.mark.parametrize(
    "description",
    ["Version v<major>.<minor> of the row.", "Key EDG-<site id>-<yyyymm>.", "Id <a>-<b>-x."],
)
def test_a_template_whose_slots_hold_spaces_or_dots_is_not_a_placeholder(description: str) -> None:
    assert not _lint(_contract(description=description), "contract_placeholder_value")


@pytest.mark.parametrize(
    "description",
    [
        "Loan key, built as LN-<branch_id>-<yyyymmdd>, from the loan.",
        "Key of the loan (LN-<branch_id>-<yyyymmdd>).",
        'Key of the loan, "LN-<branch_id>".',
        "Key LN-<branch_id>: the branch that lent the book.",
        "Key LN-<branch_id>; the date comes next.",
    ],
)
def test_a_key_template_in_quotes_brackets_or_before_a_comma_is_not_a_placeholder(
    description: str,
) -> None:
    """Prose puts quotes, brackets and stops around a word: they are not part of the template."""
    assert not _lint(_contract(description=description), "contract_placeholder_value")


@pytest.mark.parametrize(
    "parts",
    [
        ("exposes", 0, "contract", "schema", 0, "businessDefinition"),
        ("description", "usage"),
        ("orchestration", "tasks", 0, "docMd"),
    ],
)
def test_a_key_template_in_other_prose_is_not_a_placeholder(parts) -> None:
    from fluid_build.cli._authoring_lint import _placeholder

    assert _placeholder("Built as LN-<branch_id>-<yyyymmdd>.", parts) is None


@pytest.mark.parametrize(
    ("parts", "value"),
    [
        (("id",), "library.<your-product>"),
        (("metadata", "owner", "team"), "<your-team>-data"),
        (("exposes", 0, "binding", "location", "bucket"), "<your-bucket>-prod"),
        (("exposes", 0, "binding", "location", "account"), "<your-account>.example.com"),
        (("exposes", 0, "title"), "LN-<branch_id>"),
    ],
)
def test_a_stand_in_joined_to_text_in_a_value_is_still_a_placeholder(parts, value: str) -> None:
    """Outside prose a ``<...>`` is part of the value itself, so text next to it makes no template."""
    from fluid_build.cli._authoring_lint import _placeholder

    assert _placeholder(value, parts) is not None


def test_a_stand_in_joined_to_text_in_a_value_is_reported_by_validate() -> None:
    [finding] = _lint(_contract(id="library.<your-product>"), "contract_placeholder_value")
    assert finding.pointer == "/id"


def test_a_nul_in_a_description_does_not_join_a_stand_in_to_text() -> None:
    from fluid_build.cli._authoring_lint import _placeholder

    assert _placeholder("Owned by team-\0<your-team> now.", ("description",)) == "<your-team>"


@pytest.mark.parametrize(
    ("shape", "n"),
    [
        (lambda n: "<x>" + "a" * n + "!", 5000),
        (lambda n: "A-<xy>-" * n, 500),
        (lambda n: "-<x>" * n + "a", 500),
        (lambda n: "EDG-<id> " * n, 5000),
    ],
    ids=["slot-then-letters-then-bang", "template-run", "dense-slots", "many-words"],
)
def test_the_placeholder_check_is_linear_in_the_length_of_a_value(shape, n: int) -> None:
    """A value four times as long must not take sixteen times as long to read.

    The time is this process's CPU time, so other work on the machine does not move it. A linear
    check takes about four times as long on the longer value, a walk that restarts for every slot
    about sixteen times, and the bound sits between the two.
    """
    import time

    from fluid_build.cli._authoring_lint import _placeholder

    def seconds(count: int) -> float:
        value = shape(count)
        best = float("inf")
        for _ in range(3):
            started = time.process_time()
            _placeholder(value, ("description",))
            best = min(best, time.process_time() - started)
        return best

    once, four_times = seconds(n), seconds(4 * n)

    assert four_times < 8 * once + 0.05, (once, four_times)


def test_a_metavariable_in_a_code_span_is_not_a_placeholder() -> None:
    """From the demo env: a description that shows a command, `fluid <verb> --env x`."""
    assert not _lint(
        _contract(description="Each overlay applies via `fluid <verb>\n --env aws`."),
        "contract_placeholder_value",
    )


def test_an_sdp_build_that_joins_is_a_warning(run) -> None:
    sql = "SELECT o.*, c.name FROM orders o JOIN customers c ON o.customer_id = c.id"
    _, doc = _json(run, _contract(builds=[{"properties": {"sql": sql}}]))

    [issue] = _issues(doc, "ERR_CONTRACT_SDP_JOINS")
    assert issue["pointer"] == "/builds/0/properties/sql"
    assert "ADP" in issue["fix"]


@pytest.mark.parametrize(
    ("metadata", "sql"),
    [
        ({"productType": "ADP", "layer": "Silver"}, "SELECT * FROM a JOIN b ON a.id = b.id"),
        ({}, "SELECT e.id, t.tag FROM events e CROSS JOIN UNNEST(e.tags) AS t(tag)"),
        ({}, "SELECT * FROM a -- a JOIN would go here\nWHERE note <> 'JOIN'"),
    ],
)
def test_a_join_an_sdp_may_have_or_an_adp_build_is_not_flagged(
    run, metadata: Dict[str, Any], sql: str
) -> None:
    contract = _contract(metadata=metadata, builds=[{"properties": {"sql": sql}}])

    _, doc = _json(run, contract)

    assert not _issues(doc, "ERR_CONTRACT_SDP_JOINS")


def test_an_sdp_that_consumes_an_unresolved_product_is_a_warning(run) -> None:
    contract = _contract(consumes=[{"productId": "crm.customers", "exposeId": "customers"}])

    plain, doc = _json(run, contract)

    assert plain == 0
    [issue] = _issues(doc, "ERR_CONTRACT_SDP_CONSUMES_PRODUCTS")
    assert issue["pointer"] == "/consumes/0"
    assert "crm.customers" in issue["message"] and "ADP" in issue["fix"]


def test_an_adp_may_consume_a_product_of_another_workspace(run) -> None:
    contract = _contract(
        metadata={"productType": "ADP", "layer": "Silver"},
        consumes=[{"productId": "crm.customers", "exposeId": "customers"}],
    )

    code, doc = _json(run, contract, "--strict")

    assert code == 0, doc.get("issues")


def test_text_output_prints_the_fix_with_the_warning(run) -> None:
    code, out = run(_contract(metadata={"owner": {"email": "sales-data@example.com"}}))

    assert code == 0
    assert "metadata.owner.email: 'sales-data@example.com' is a placeholder address" in out
    assert "if there is none, delete the key (it is optional)" in out


# ---------------------------------------------------------------------------
# The issues[] shape
# ---------------------------------------------------------------------------


def _broken() -> Dict[str, Any]:
    """A contract with a schema error of each common kind and two rule findings."""
    contract = _contract(
        metadata={"productType": "CDP", "owner": {"email": "x@example.com"}},
        exposes=[{"kind": "tabel", "surprise": True}],
    )
    del contract["exposes"][0]["binding"]
    return contract


def test_every_finding_is_an_issue_with_code_pointer_fix_and_example(run) -> None:
    contract = _broken()

    code, doc = _json(run, contract)

    assert code == 1
    assert doc["errors"] and all(isinstance(e, str) for e in doc["errors"])
    assert list(doc) == [
        "valid",
        "schema_version",
        "errors",
        "warnings",
        "issues",
        "validation_time",
    ]
    issues = doc["issues"]
    expected = [("error", m) for m in doc["errors"]] + [("warning", m) for m in doc["warnings"]]
    assert [(i["severity"], i["message"]) for i in issues] == expected
    for issue in issues:
        assert tuple(issue) == ISSUE_KEYS
        assert re.fullmatch(r"ERR_[A-Z0-9_]+", issue["code"]), issue
        event = issue["code"][len("ERR_") :].lower()
        assert catalog.is_catalogued(event), f"{issue['code']} has no catalog entry"
        assert issue["pointer"] == "" or issue["pointer"].startswith("/"), issue
        assert issue["fix"].strip() and issue["example"].strip(), issue
        assert issue["docs_url"].startswith(catalog.DOC_BASE), issue


def test_schema_errors_carry_their_keyword_code_and_exact_pointer(run) -> None:
    _, doc = _json(run, _broken())

    found = {(i["code"], i["pointer"]) for i in doc["issues"]}
    assert ("ERR_CONTRACT_SCHEMA_ENUM", "/exposes/0/kind") in found
    assert ("ERR_CONTRACT_SCHEMA_UNKNOWN_FIELD", "/exposes/0/surprise") in found
    assert ("ERR_CONTRACT_SCHEMA_REQUIRED", "/exposes/0") in found


def test_a_schema_error_pointer_resolves_in_the_contract(run) -> None:
    contract = _broken()

    _, doc = _json(run, contract)

    for issue in doc["issues"]:
        if issue["code"].startswith("ERR_CONTRACT_SCHEMA_"):
            _resolve(contract, issue["pointer"])  # raises when the pointer is wrong


def test_a_schema_errors_example_is_the_block_it_is_in(run) -> None:
    contract = _contract(exposes=[{"colour": "blue", "binding": {"format": "parket"}}])

    _, doc = _json(run, contract)

    examples = {i["pointer"]: i["example"] for i in doc["issues"]}
    assert examples["/exposes/0/colour"].startswith("exposes:\n- exposeId:")
    assert examples["/exposes/0/binding/format"].startswith("# exposes[].binding")


def test_a_contract_rule_finding_carries_its_check_code(run) -> None:
    contract = _contract(metadata={"productType": "CDP", "layer": "Bronze"})

    code, doc = _json(run, contract)

    assert code == 1
    [issue] = _issues(doc, "ERR_CONTRACT_PRODUCT_TYPE_INCONSISTENT")
    assert issue["severity"] == "error" and issue["pointer"] == "/metadata"
    assert "SDP with Bronze" in issue["fix"]


# ---------------------------------------------------------------------------
# message_pointer and json_pointer
# ---------------------------------------------------------------------------

_NAME = "io.github.agenticstiger.forge.privacy"
_HELD = f"/exposes/0/extensions/{_NAME}"


@pytest.mark.parametrize(
    ("message", "pointer"),
    [
        ("exposes[0].binding.location: needs a path", "/exposes/0/binding/location"),
        ("exposes[orders_raw] declares a grant nothing enforces", "/exposes/0"),
        ("exposes[0].contract.schema.amount: bad nested type", "/exposes/0/contract/schema/1"),
        ("fragments/x.yaml:21 (exposes[0].binding): unknown", "/exposes/0/binding"),
        ("❌ exposes[0].binding: region outside allowedRegions", "/exposes/0/binding"),
        ("expose 'orders_raw': binding.location.catalog 'x' is unknown", "/exposes/0"),
        ("builds[ingest_orders] runs forever", "/builds/0"),
        ("metadata consistency: Silver and CDP disagree", "/metadata"),
        ("composition rule: nothing here", "/fallback"),
        ("exposes[9].binding: no such expose", "/exposes"),
    ],
)
def test_message_pointer_finds_the_place_a_message_names(message: str, pointer: str) -> None:
    assert message_pointer(message, BASE, default="/fallback") == pointer


@pytest.mark.parametrize(
    ("message", "pointer"),
    [
        (f"exposes[a].extensions.{_NAME}.masking[1].column: no", f"{_HELD}/masking/1/column"),
        (f"exposes[0].extensions.{_NAME}.masking: day (shift)", f"{_HELD}/masking"),
        (f"exposes[0].extensions.{_NAME}: not read", _HELD),
        (f"exposes[0].extensions.{_NAME}-v2.masking: no", f"{_HELD}-v2/masking"),
        (f"exposes[0].extensions.{_NAME}.nothing: no", _HELD),
        (f"x.yaml:3 (exposes[0].extensions.{_NAME}.masking[0]): no", f"{_HELD}/masking/0"),
        ("exposes[0].extensions.com.example.other: no", "/exposes/0/extensions"),
        ("exposes[0].headers.x: no", "/exposes/0/headers/x"),
        ("exposes[0].headers.x.y/z: no", "/exposes/0/headers/x"),
        ("exposes[0].headers.x.1st: no", "/exposes/0/headers/x.1st"),
    ],
)
def test_a_pointer_goes_through_a_key_that_has_dots(message: str, pointer: str) -> None:
    held = {"masking": [{"column": "day"}, {"column": "fee"}]}
    extensions = {_NAME: held, f"{_NAME}-v2": held}
    headers = {"x": 1, "x.1st": 2}
    document = {"exposes": [{"exposeId": "a", "extensions": extensions, "headers": headers}]}

    assert message_pointer(message, document, default="/fallback") == pointer


def test_the_place_of_a_secret_goes_through_a_key_that_has_dots() -> None:
    from fluid_build._validation_issues import path_pointer

    held = {"secretRef": "env:A"}  # pragma: allowlist secret
    document = {"builds": [{"headers": {"x.api/key": held}}]}

    found = path_pointer("builds[0].headers.x.api/key.secretRef", document)

    assert found == "/builds/0/headers/x.api~1key/secretRef"


def test_json_pointer_escapes_tilde_and_slash() -> None:
    assert json_pointer(["a/b", "c~d", 0]) == "/a~1b/c~0d/0"
    assert json_pointer([]) == ""


# ---------------------------------------------------------------------------
# The catalog covers every code validate reports
# ---------------------------------------------------------------------------

_SOURCES = ("fluid_build/cli/validate.py", "fluid_build/schema_manager.py")


def _event_literals() -> List[Tuple[str, int, str]]:
    """``(file, line, event)`` of every ``event=`` a finding is recorded with."""
    found = []
    for rel in _SOURCES:
        tree = ast.parse((REPO / rel).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = getattr(node.func, "attr", getattr(node.func, "id", ""))
            if name in ("add_error", "add_warning", "add_note"):
                kws = {k.arg: k.value for k in node.keywords}
                assert "event" in kws, f"{rel}:{node.lineno}: {name}() without event="
                value = kws["event"]
            elif name == "_add_findings":
                value = node.args[2]
            else:
                continue
            if isinstance(value, ast.Constant):
                found.append((rel, node.lineno, value.value))
    return found


def test_every_finding_validate_records_names_a_catalogued_check() -> None:
    literals = _event_literals()

    assert len(literals) >= 30, literals
    missing = [f"{f}:{n} {e}" for f, n, e in literals if not catalog.is_catalogued(e)]
    assert not missing, missing


def test_every_schema_keyword_event_and_lint_event_is_catalogued() -> None:
    from fluid_build.schema_manager import _SCHEMA_EVENTS

    events = set(_SCHEMA_EVENTS.values()) | {"contract_schema_invalid"}
    events |= {code[len("ERR_") :].lower() for code in LINT_CODES}
    assert not [e for e in sorted(events) if not catalog.is_catalogued(e)]


@pytest.mark.parametrize("event", catalog.validation_events())
def test_every_validation_code_has_a_fix_a_docs_page_and_an_example(event: str) -> None:
    assert catalog.fix_for(event).strip()
    assert catalog.docs_url_for(event).startswith(catalog.DOC_BASE)
    assert (catalog.example_for(event) or "").strip(), f"{event} has no example"


#: ``# exposes[].binding`` on an example's first line: the fragment kind it validates as.
FRAGMENT_KINDS = {
    "exposes[].binding": "binding",
    "exposes[].contract.schema[]": "column",
    "exposes[].contract.dq": "dqSpec",
    "builds[]": "build",
}
#: Every example an issue can carry: each event's own, and each block's for schema errors.
_EXAMPLES = sorted(
    {catalog.example_for(e) for e in catalog.catalogued_events() if catalog.example_for(e)}
    | set(catalog.block_examples())
)


@pytest.mark.parametrize("example", _EXAMPLES, ids=[e.splitlines()[0][:40] for e in _EXAMPLES])
def test_every_example_is_valid_fluid_that_passes_the_lint(
    example: str, run, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    from fluid_build.cli import build_parser, main

    if example.startswith("fluid "):
        build_parser().parse_args(shlex.split(example)[1:])  # a real command and flags
        return
    first = example.splitlines()[0].lstrip("# ").strip()
    if first in FRAGMENT_KINDS:
        fragment = tmp_path / "fragment.yaml"
        fragment.write_text(example, encoding="utf-8")
        doc = yaml.safe_load(example)
        for item in doc if isinstance(doc, list) else [doc]:
            fragment.write_text(yaml.safe_dump(item, sort_keys=False), encoding="utf-8")
            capsys.readouterr()
            code = main(
                ["validate", "--fragment", FRAGMENT_KINDS[first], str(fragment)]
                + ["--schema-version", "0.7.6"]
            )
            assert code == 0, capsys.readouterr().out
        return
    doc = yaml.safe_load(example)
    assert isinstance(doc, dict), example
    code, result = _json(run, _contract(**doc), "--strict")
    assert code == 0, f"{example}: {result}"


# ---------------------------------------------------------------------------
# Defect scan of this change: each confirmed defect, pinned
# ---------------------------------------------------------------------------


def _lint(contract: Dict[str, Any], event: str) -> List[Any]:
    from fluid_build.cli._authoring_lint import lint_contract

    return [f for f in lint_contract(contract) if f.event == event]


@pytest.mark.parametrize(
    "sql", ["SELECT 1 AS identifier FROM t", "select 1 as id_x from t", "SELECT 1 AS ids"]
)
def test_a_longer_name_is_not_the_starter_sql(sql: str) -> None:
    assert not _lint(_contract(builds=[{"properties": {"sql": sql}}]), "contract_template_residue")


def test_residue_is_reported_whatever_else_the_value_holds() -> None:
    contract = _contract(description="starter-product, contact test@example.com")

    assert [f.pointer for f in _lint(contract, "contract_template_residue")] == ["/description"]


def test_data_team_is_residue_only_as_the_owners_team() -> None:
    """The starter writes ``data-team`` as the owner's team. As an alert route's option, a tag
    or a label it is an ordinary name: the rule reads that field, not every string."""
    contract = _contract(
        alerts={
            "routes": [
                {"name": "page", "kind": "teams", "options": {"channel": "data-team"}},
            ]
        },
        exposes=[{"tags": ["data-team"]}],
        labels={"team": "data-team"},
        metadata={"owner": {"team": "payments", "slack": "data-team"}},
    )

    assert not _lint(contract, "contract_template_residue")


@pytest.mark.parametrize("spelling", ["data-team", "Data-Team", "  data-team "])
def test_data_team_as_the_owners_team_is_still_residue_with_its_fix(spelling: str) -> None:
    contract = _contract(metadata={"owner": {"team": spelling}})

    [finding] = _lint(contract, "contract_template_residue")

    assert finding.pointer == "/metadata/owner/team"
    assert "still holds the starter template's 'data-team'" in finding.message
    assert finding.fix == "Write the owning team's real name, never a guess."


def test_a_distinctive_starter_token_is_residue_wherever_it_sits() -> None:
    contract = _contract(
        alerts={
            "routes": [
                {"name": "page", "kind": "teams", "options": {"channel": "starter-product"}},
            ]
        },
    )

    assert [f.pointer for f in _lint(contract, "contract_template_residue")] == [
        "/alerts/routes/0/options/channel"
    ]


@pytest.mark.parametrize(
    "markup", ["<h1>Orders</h1>", "<blockquote>x</blockquote>", "Press <kbd>Enter</kbd>"]
)
def test_html_markup_is_not_a_placeholder(markup: str) -> None:
    assert not _lint(_contract(description=markup), "contract_placeholder_value")


def test_a_todo_value_in_sql_is_data_but_a_todo_comment_is_not() -> None:
    data = "SELECT * FROM t WHERE status = 'TODO'"
    comment = "SELECT * FROM t -- TODO: filter cancelled orders"

    assert not _lint(
        _contract(builds=[{"properties": {"sql": data}}]), "contract_placeholder_value"
    )
    assert _lint(_contract(builds=[{"properties": {"sql": comment}}]), "contract_placeholder_value")


def test_an_apostrophe_in_a_sql_comment_does_not_hide_its_todo() -> None:
    sql = "SELECT * FROM t -- it's a TODO"

    assert _lint(_contract(builds=[{"properties": {"sql": sql}}]), "contract_placeholder_value")


def test_a_bracket_that_names_no_expose_keeps_the_default() -> None:
    assert message_pointer("[WARN] something", BASE, default="/sovereignty") == "/sovereignty"


def test_a_backslash_escape_does_not_hide_a_join() -> None:
    sql = "SELECT 'it\\'s' AS a, o.* FROM orders o JOIN customers c ON o.c = c.id"

    assert _lint(_contract(builds=[{"properties": {"sql": sql}}]), "contract_sdp_joins")


def test_an_address_under_a_contact_block_is_read() -> None:
    """``$defs.notification`` puts the address in ``target``, under ``notifications``."""
    notifications = [{"type": "email", "target": "test@example.com"}]
    contract = _contract(builds=[{"execution": {"notifications": notifications}}])

    [finding] = _lint(contract, "contract_placeholder_email")
    assert finding.pointer == "/builds/0/execution/notifications/0/target"


@pytest.mark.parametrize("key", ["endpoint", "authorizedUsers", "authorization"])
def test_a_key_that_only_contains_a_contact_word_is_not_a_contact(key: str) -> None:
    contract = _contract(exposes=[{"binding": {"location": {key: "svc@db.example.com"}}}])

    assert not _lint(contract, "contract_placeholder_email")


def test_an_sdp_with_builds_of_the_wrong_type_keeps_the_other_findings() -> None:
    from fluid_build.cli._authoring_lint import lint_contract

    contract = _contract(description="TODO")
    contract["builds"] = 5

    assert [f.event for f in lint_contract(contract)] == ["contract_placeholder_value"]


@pytest.mark.parametrize("message", ["expose '²': bad", "exposes[²] x", "builds[³].sql: y"])
def test_a_non_ascii_digit_never_breaks_the_pointer(message: str) -> None:
    document = {"exposes": [{"exposeId": "²"}], "builds": []}

    assert message_pointer(message, document, default="/d") in {"/exposes/0", "/builds"}


def test_a_duplicate_contract_id_on_a_non_ascii_expose_id_is_reported(run) -> None:
    contract = _contract()
    second = copy.deepcopy(contract["exposes"][0])
    second["exposeId"] = "²"
    contract["exposes"][0]["contract"]["id"] = second["contract"]["id"] = "sales.orders"
    contract["exposes"].append(second)

    code, doc = _json(run, contract)

    assert code == 1, "the run reports, it does not crash"
    assert _issues(doc, "ERR_CONTRACT_DUPLICATE_ID")


def test_a_sovereignty_message_points_at_the_expose_it_names() -> None:
    message = "❌ [orders_raw] Region 'us-east1' is not in allowedRegions"

    assert message_pointer(message, BASE, default="/sovereignty") == "/exposes/0"


@pytest.mark.parametrize(
    ("contract_id", "build_id", "pointer"),
    [("1orders", "ingest_orders", "/id"), ("sales.orders_raw", "2bad", "/builds/0/id")],
)
def test_a_build_id_warning_points_at_the_id(run, contract_id, build_id, pointer) -> None:
    _, doc = _json(run, _contract(id=contract_id, builds=[{"id": build_id}]))

    [issue] = _issues(doc, "ERR_CONTRACT_BUILD_ID")
    assert issue["pointer"] == pointer


def test_a_top_level_schema_error_gets_its_own_example() -> None:
    assert catalog.example_for("contract_schema_pattern", "/id") == "id: sales.orders_raw\n"
    assert catalog.example_for("contract_schema_enum", "/fluidVersion").startswith("fluidVersion:")
    assert catalog.example_for("contract_schema_required", "").startswith("fluidVersion:")


def test_a_bundles_contract_rule_issues_carry_code_pointer_and_fix(
    run, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    from fluid_build.cli import main

    contract = tmp_path / "contract.fluid.yaml"
    contract.write_text(
        yaml.safe_dump(_contract(metadata={"owner": {"email": "x@example.com"}})),
        encoding="utf-8",
    )
    assert main(["bundle", str(contract), "--format", "tgz", "--out", str(tmp_path / "b.tgz")]) == 0
    capsys.readouterr()
    main(["validate", str(tmp_path / "b.tgz"), "--offline", "--format", "json"])
    out = capsys.readouterr().out
    report = json.loads(out[out.index("{") :])

    [issue] = [i for i in report["issues"] if i.get("rule") == "ERR_CONTRACT_PLACEHOLDER_EMAIL"]
    assert issue["code"] == "CONTRACT-RULE"
    assert issue["pointer"] == "/metadata/owner/email" and issue["fix"] and issue["example"]


def test_a_finding_in_a_fragment_names_the_fragments_file_and_line(
    tmp_path: Path, run, capsys: pytest.CaptureFixture
) -> None:
    from fluid_build.cli import main

    root = tmp_path / "p"
    (root / "frag").mkdir(parents=True)
    (root / "frag" / "owner.yaml").write_text(
        "team: sales-data\nemail: x@example.com\n", encoding="utf-8"
    )
    doc = _contract()
    doc["metadata"]["owner"] = {"$ref": "./frag/owner.yaml"}
    (root / "contract.fluid.yaml").write_text(yaml.safe_dump(doc), encoding="utf-8")

    capsys.readouterr()
    main(["validate", str(root / "contract.fluid.yaml"), "--offline", "--format", "json"])
    out = capsys.readouterr().out
    report = json.loads(out[out.index("{") :])

    [issue] = [i for i in report["issues"] if i["code"] == "ERR_CONTRACT_PLACEHOLDER_EMAIL"]
    assert issue["message"].startswith("frag/owner.yaml:2 (metadata.owner.email):"), issue
    assert issue["pointer"] == "/metadata/owner/email"
