# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The report sinks the command sweep cannot reach: publish, results rows, soda, artifacts.

The sweep over the commands is ``test_no_url_password_in_output.py``.
"""

from __future__ import annotations

import json
import sys
import time
from collections import namedtuple
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

from fluid_build.cli import main
from fluid_build.cli._test_results_databricks import results_rows
from fluid_build.cli.contract_validation import CheckOutcome, ValidationReport
from fluid_build.util.masked_values import mask_name, mask_pointer, mask_printed, mask_stored

pytestmark = pytest.mark.unit

PASSWORD = "Zq7wvNk3pLm9"  # pragma: allowlist secret
URL = "postgresql://gym:" + PASSWORD + "@db.gym.example/members"
MASKED = "postgresql://gym:***REDACTED***@db.gym.example/members"
#: A name that a token pattern rewrites, and that a report is joined on.
_BSA = "BSA_suspicious_activity"


def _contract() -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "gym.members_v1",
        "name": "Gym members",
        "domain": "gym",
        "metadata": {"layer": "Bronze", "owner": {"team": "front-desk"}},
        "exposes": [
            {
                "exposeId": "members",
                "kind": URL,
                "binding": {
                    "platform": "local",
                    "format": "parquet",
                    "location": {"path": "output/members.parquet"},
                },
                "contract": {
                    "schema": [{"name": "member", "type": "VARCHAR"}],
                    "dq": {
                        "rules": [
                            {
                                "id": "known_member",
                                "type": "valid_values",
                                "selector": "member",
                                "severity": "error",
                                "values": [URL],
                            }
                        ]
                    },
                },
            }
        ],
    }


@pytest.fixture()
def work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "contract.fluid.yaml").write_text(
        yaml.safe_dump(_contract(), sort_keys=False), encoding="utf-8"
    )
    return tmp_path


def test_publish_sends_the_masked_report(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from fluid_build.providers.datamesh_manager.datamesh_manager import DataMeshManagerProvider

    sent: List[Any] = []
    monkeypatch.setenv("DMM_API_KEY", "unused")
    monkeypatch.setattr(
        DataMeshManagerProvider,
        "publish_test_results",
        lambda self, report, **kwargs: sent.append(report) or {"status_code": 200},
    )
    main(["test", "contract.fluid.yaml", "--no-cache", "--publish", "https://dmm.example/results"])

    (report,) = sent
    messages = " ".join(i.message for i in report.issues)
    assert MASKED in messages and PASSWORD not in messages


def test_results_rows_are_masked_with_what_they_take_from_the_contract() -> None:
    report = ValidationReport(
        contract_path="contract.fluid.yaml",
        contract_id="gym.members_v1",
        contract_version="0.0.0",
        validation_time=datetime.now(timezone.utc),
        duration=0.1,
    )
    report.record_check(
        CheckOutcome(name="members.r", category="quality", passed=False, message=URL, actual=URL)
    )
    contract = _contract()
    contract["version"] = URL
    contract["metadata"]["layer"] = URL

    rows = results_rows(report, contract, run_id="run-a", fluid_version="0.7.6")

    assert rows and PASSWORD not in json.dumps(rows, default=str)
    assert rows[0]["message"] == MASKED and rows[0]["layer"] == MASKED


_FAKE_SODA = """#!{python}
import sys
print("1/1 checks FAILED:")
print("    members in gym")
print("      invalid_count(member) = 0 for {url} [FAILED]")
print("Oops! 1 failures. 0 warnings. 0 errors. 0 pass.")
sys.stderr.write("x" * {padding} + " {url} could not connect\\n")
sys.exit(2)
"""


@pytest.mark.parametrize("output", ["text", "json", "junit"])
@pytest.mark.parametrize("padding", [0, 500 - len("postgresql://gym:" + PASSWORD)])
def test_a_soda_report_holds_no_password(
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    output: str,
    padding: int,
) -> None:
    """The padding puts the URL across the cut of the stderr the report shows."""
    if sys.platform == "win32":
        pytest.skip("the fake soda is a script with a shebang")
    # One rule Soda runs, and one it cannot, whose id is reported as unmapped.
    contract = _contract()
    contract["exposes"][0]["contract"]["dq"]["rules"] = [
        {"id": "present", "type": "completeness", "selector": "member", "severity": "error"},
        {"id": URL, "type": "valid_values", "selector": "member", "severity": "error"},
    ]
    (work / "contract.fluid.yaml").write_text(yaml.safe_dump(contract), encoding="utf-8")
    soda = work / "soda"
    soda.write_text(
        _FAKE_SODA.format(python=sys.executable, url=URL, padding=padding), encoding="utf-8"
    )
    soda.chmod(0o700)
    monkeypatch.setenv("SODA_EXECUTABLE", str(soda))
    argv = ["test", "contract.fluid.yaml", "--engine", "soda", "--datasource", "gym"]
    main(argv + ["--output", output])
    printed = capfd.readouterr()
    assert PASSWORD[:6] not in printed.out + printed.err

    if output != "text":
        main(argv + ["--output", output, "--output-file", "soda.report"])
        assert PASSWORD[:6] not in (work / "soda.report").read_text(encoding="utf-8")


def test_the_docs_catalog_masks_a_url_password_and_keeps_prose(work: Path) -> None:
    contract = _contract()
    contract["description"] = "Stores the auth token: expires hourly"
    contract["name"] = "password: ${DB_PASSWORD} for " + URL
    (work / "contract.fluid.yaml").write_text(yaml.safe_dump(contract), encoding="utf-8")

    main(["docs", "--src", ".", "--out", "site"])

    text = "\n".join(
        path.read_text(encoding="utf-8") for path in (work / "site").rglob("*") if path.is_file()
    )
    assert "Stores the auth token: expires hourly" in text
    assert "${DB_PASSWORD}" in text
    assert PASSWORD not in text and "postgresql://gym:***REDACTED***@db.gym.example" in text


def test_the_artifact_validation_report_file_is_masked(work: Path) -> None:
    from fluid_build.forge.core.bundle import build_manifest

    artifact = yaml.safe_dump({"apiVersion": "v3.1.0", "kind": URL, "id": "m"}).encode()
    arts = work / "arts"
    (arts / "odcs").mkdir(parents=True)
    (arts / "odcs" / "members.odcs.yaml").write_bytes(artifact)
    manifest = build_manifest({"odcs/members.odcs.yaml": artifact})
    (arts / "MANIFEST.json").write_text(json.dumps(manifest), encoding="utf-8")

    main(["validate-artifacts", "arts", "--report", "report.json"])

    report = (work / "report.json").read_text(encoding="utf-8")
    assert PASSWORD not in report and "***REDACTED***" in report


def test_a_masked_copy_keeps_the_shape_and_what_has_nothing_to_mask() -> None:
    Point = namedtuple("Point", "label count")
    clean = {"a": ["b", 1, True, None], "t": ("x",), "s": {"y"}}
    assert mask_printed(clean) == clean
    assert mask_stored(Point(URL, 3)) == Point(MASKED, 3)
    # Two keys that differ only in the password stay two entries.
    other = URL.replace(PASSWORD, "Another9Pw")  # pragma: allowlist secret
    assert mask_stored({URL: 1, other: 2}) == {MASKED: 1, f"{MASKED} (2)": 2}
    original = ["unchanged"]
    assert mask_stored(original)[0] is original[0]


def test_a_pointer_to_a_key_that_is_a_url_is_masked_key_by_key() -> None:
    """In a pointer the ``/`` of a key is ``~1``, which a mask does not take for a URL."""
    escaped = "/exposes/0/" + URL.replace("/", "~1")
    shown = mask_pointer(escaped)
    assert PASSWORD not in shown
    assert shown == "/exposes/0/" + MASKED.replace("/", "~1")
    # What holds nothing to mask is returned as it was, odd escapes included.
    for plain in ("", "/", "/exposes/0/kind", "/a~0b/c~1d", "/a~/b~2"):
        assert mask_pointer(plain) == plain
    # A report field named ``pointer`` is read as one, whichever way the report is masked.
    for mask in (mask_printed, mask_stored):
        assert mask({"pointer": escaped})["pointer"] == shown


def test_a_pointer_keeps_a_plain_identifier_as_written() -> None:
    """A key a token pattern would rewrite is still the name the reader joins on."""
    plain = "/labels/BSA_suspicious_activity"
    assert mask_pointer(plain) == plain
    for mask in (mask_printed, mask_stored):
        assert mask({"pointer": plain}) == {"pointer": plain}
    assert mask_pointer("/exposes/0/gold.aml.BSA_suspicious_activity_reports") == (
        "/exposes/0/gold.aml.BSA_suspicious_activity_reports"
    )
    # A key that holds a URL password is not a plain identifier, whatever its neighbours are.
    shown = mask_pointer("/labels/BSA_suspicious_activity/" + URL.replace("/", "~1"))
    assert PASSWORD not in shown
    assert shown.startswith("/labels/BSA_suspicious_activity/")


def test_a_name_is_masked_unless_it_is_a_plain_identifier() -> None:
    assert mask_name("BSA_suspicious_activity") == "BSA_suspicious_activity"
    assert mask_name(URL) == MASKED


def test_many_keys_that_mask_alike_cost_linear_time() -> None:
    """A contract may hold thousands of URL keys that differ only in the password."""
    from fluid_build.util.masked_values import _walk

    started = time.perf_counter()
    shown = _walk({f"k{i}@x": i for i in range(20_000)}, lambda _text: "same")
    assert time.perf_counter() - started < 5
    assert list(shown)[:3] == ["same", "same (2)", "same (3)"] and len(shown) == 20_000


class _Severity(str, Enum):
    ERROR = "error"


def test_a_str_enum_stays_the_member_it_is() -> None:
    assert mask_printed({"severity": _Severity.ERROR})["severity"] is _Severity.ERROR
    assert mask_stored([_Severity.ERROR])[0] is _Severity.ERROR


def test_drift_finds_the_history_of_a_resource_whose_name_is_masked(tmp_path: Path) -> None:
    from fluid_build.providers.validation_cache import ValidationResultHistory
    from fluid_build.providers.validation_provider import ValidationResult

    history = ValidationResultHistory(history_dir=tmp_path)
    for _ in range(2):
        history.record_validation(
            "contract.fluid.yaml",
            ValidationResult(resource_name=URL, success=True, issues=[]),
            "local",
        )
    assert PASSWORD not in history.history_file.read_text(encoding="utf-8")
    assert (
        history.detect_drift("contract.fluid.yaml", URL)["message"]
        != "Insufficient historical data"
    )


def test_drift_finds_the_history_of_a_resource_a_token_pattern_would_rewrite(
    tmp_path: Path,
) -> None:
    from fluid_build.providers.validation_cache import ValidationResultHistory
    from fluid_build.providers.validation_provider import ValidationResult

    history = ValidationResultHistory(history_dir=tmp_path)
    for _ in range(3):
        history.record_validation(
            "contract.fluid.yaml",
            ValidationResult(resource_name=_BSA, success=True, issues=[]),
            "local",
        )

    found = history.detect_drift("contract.fluid.yaml", _BSA)

    assert found["message"] != "Insufficient historical data"


#: Names a provider-token pattern reads as a key, which a schema-valid id may well be.
_TOKEN_LIKE = ("gold.aml.BSA_suspicious_activity_reports", "demand_forecast_v2_weekly_totals")


def test_a_token_shaped_identifier_is_kept_where_it_is_joined_on() -> None:
    contract_id, expose_id = _TOKEN_LIKE
    report = ValidationReport(
        contract_path="contract.fluid.yaml",
        contract_id=contract_id,
        contract_version="1.0.0",
        validation_time=datetime.now(timezone.utc),
        duration=0.1,
    )
    report.record_check(
        CheckOutcome(name="r", category="quality", passed=True, rule_id="r", expose_id=expose_id)
    )
    location = {"database": "gym", "schema": "gold", "table": "members"}
    contract = {
        "id": contract_id,
        "exposes": [{"exposeId": expose_id, "version": "2.0.0", "binding": {"location": location}}],
    }

    rows = results_rows(mask_printed(report), contract, run_id="run-a", fluid_version="0.7.6")

    assert rows[0]["product_id"] == contract_id and rows[0]["expose_id"] == expose_id
    assert rows[0]["table_name"] == "gym.gold.members" and rows[0]["product_version"] == "2.0.0"
    # A URL under the same name is not a plain identifier, and is masked.
    assert mask_stored({"id": URL, "name": "Gym " + URL}) == {"id": MASKED, "name": "Gym " + MASKED}


def test_a_diff_report_names_an_expose_the_same_way_in_every_field(tmp_path: Path) -> None:
    from fluid_build.cli.diff import _extract_resource_ids

    actions = [
        {"op": "provisionDataset", "id": _BSA, "table": _BSA, "dataset": _BSA},
        {"op": "grantAccess", "resource_type": "table", "resource_id": _BSA},
        {"op": "registerSchema", "tableReference": _BSA, "name": _BSA},
    ]
    added = sorted(_extract_resource_ids(actions))
    report = {
        "changes": {"added": added, "removed": added[:1], "unchanged": []},
        "desired_actions": actions,
    }

    masked = mask_stored(report)

    assert masked == report
    assert any(item.startswith("table:") for item in added)
    # A URL in the same places is not a plain identifier.
    urls = mask_stored({"changes": {"added": ["table:" + URL]}, "desired_actions": [{"id": URL}]})
    assert PASSWORD not in json.dumps(urls)


def test_a_soda_report_names_an_expose_the_same_way_in_every_field(work: Path) -> None:
    from fluid_build.build_runners.soda.runner import SodaResult
    from fluid_build.cli.test import _emit_soda_json
    from fluid_build.exporters.sodacl import SodaclRendering, UnmappedRule

    result = SodaResult(
        return_code=1, raw_stdout="", raw_stderr="", checks_failed=1, failed_check_names=[_BSA]
    )
    rendering = SodaclRendering(
        text="",
        mapped=[f"{_BSA}.known_member"],
        unmapped=[UnmappedRule(_BSA, "rule", "custom", "no check")],
    )

    _emit_soda_json(mask_printed(result), "gym", "soda.json", mask_printed(rendering))

    data = json.loads((work / "soda.json").read_text(encoding="utf-8"))
    assert data["failed_check_names"] == [_BSA]
    assert data["rules_mapped"] == [f"{_BSA}.known_member"]
    assert data["unmapped_rules"][0]["expose"] == _BSA


#: Shapes a provider issues, built from parts so no file holds one whole.
_TOKENS = (
    "AKIA" + "IOSFODNN7EXAMPLE",
    "ASIA" + "IOSFODNN7EXAMPLE",
    "ghp_" + "a" * 36,
    "gho_" + "b" * 40,
    "sk-" + "a" * 30,
    "xoxb-" + "1234567890-abcdefghij",
    "eyJhbGciOiJIUzI1NiJ9" + ".eyJzdWIiOiJneW0ifQ." + "c2lnbmF0dXJl",
    "sk_" + "live_" + "a" * 24,
    "rk_" + "live_" + "a" * 24,
    "AIza" + "S" * 35,
    "sk-" + "ant-" + "a" * 32,
    "sk_" + "test_" + "a" * 24,
    "github_" + "pat_" + "A1" * 15,
    "gl" + "pat-" + "a" * 24,
    "hf_" + "a" * 34,
    "r8_" + "a" * 34,
    "vc_" + "a" * 24,
    "tv" + "ly-" + "dev-" + "a" * 20,
    "dapi" + "0123456789abcdef" * 2,
    "gAAAAA" + "B" * 40,
    "eyJhbGciOiJIUzI1NiJ9" + ".eyJzdWIiOiJneW0ifQ",
)


@pytest.mark.parametrize("token", _TOKENS)
def test_a_token_shape_is_masked_even_under_an_identity_name(token: str) -> None:
    for mask in (mask_printed, mask_stored):
        masked = mask({"name": token, "id": token, "version": token, "labels": [token]})
        assert token not in json.dumps(masked), (mask.__name__, masked)
    assert token not in mask_pointer("/exposes/0/" + token)


def test_every_credential_pattern_of_the_redactor_is_in_the_name_check() -> None:
    """The check reads the redactor's own patterns, so a pattern added there is not missed.

    Each pattern the redactor names a credential shape by is either one the check applies or
    the one rule that is meant to leave names alone.
    """
    import re

    from fluid_build.observability import secret_redactor
    from fluid_build.util.masked_values import _NAME_EXEMPT_RULE, _credential_shapes

    exempt = [p for p in secret_redactor._PROVIDER_KEY_RES if p.pattern == _NAME_EXEMPT_RULE]
    assert len(exempt) == 1, "the redactor's one rule that leaves names alone has changed"
    checked = set(_credential_shapes())
    assert exempt[0] not in checked

    for pattern in secret_redactor._PROVIDER_KEY_RES:
        assert pattern in checked or pattern is exempt[0], pattern

    #: Patterns named for a key, a token or a JWT that read more than a name: a block of
    #: lines, an assignment, any run of letters and dots (decoded before it is masked).
    not_a_shape = {"_JWT_RE", "_PEM_PRIVATE_KEY_RE", "_PRECEDING_SENSITIVE_KEY_RE"}
    named = {
        value
        for name, value in vars(secret_redactor).items()
        if isinstance(value, re.Pattern)
        and re.fullmatch(r"_(?:[A-Z]+_)*(?:KEY|TOKEN|JWT[A-Z_]*|ANCHORED|TWO_SEGMENT)_RE", name)
        and name not in not_a_shape
    }
    assert named, "no credential pattern found by name"
    missing = [p.pattern for p in named if p not in checked]
    assert not missing, f"the name check does not apply: {missing}"


def test_a_key_that_is_a_plain_identifier_is_kept_as_written() -> None:
    nested = {"results": {_BSA: 1, "customer_order_summary": 2}, "labels": {"a": {_BSA: [1]}}}
    for mask in (mask_printed, mask_stored):
        assert mask(nested) == nested
    # A key that holds a URL password, or a credential shape, is masked, and two keys that
    # mask alike stay two entries.
    token = "dapi" + "0123456789abcdef" * 2
    other = URL.replace(PASSWORD, "Another9Pw")  # pragma: allowlist secret
    masked = mask_stored({"r": {URL: 1, other: 2, token: 3, _BSA: 4}})
    assert masked == {"r": {MASKED: 1, f"{MASKED} (2)": 2, "***REDACTED***": 3, _BSA: 4}}


def test_the_verify_report_is_keyed_by_the_expose_ids_as_written(work: Path) -> None:
    contract = _contract()
    expose = contract["exposes"][0]
    expose["kind"] = "table"
    contract["exposes"] = [
        {**expose, "exposeId": name, "binding": {**expose["binding"]}}
        for name in (_BSA, "customer_order_summary")
    ]
    (work / "contract.fluid.yaml").write_text(yaml.safe_dump(contract), encoding="utf-8")

    main(["verify", "contract.fluid.yaml", "--out", "rep.json"])

    report = json.loads((work / "rep.json").read_text(encoding="utf-8"))
    assert list(report["results"]) == [_BSA, "customer_order_summary"]


def test_status_masks_an_id_that_is_a_credential_shape(
    work: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    token = "dapi" + "0123456789abcdef" * 2
    contract = _contract()
    contract["id"] = token
    (work / "contract.fluid.yaml").write_text(yaml.safe_dump(contract), encoding="utf-8")

    main(["status"])

    printed = capfd.readouterr()
    assert token not in printed.out + printed.err


def test_a_name_a_token_pattern_would_rewrite_is_kept_under_an_identity_name() -> None:
    for name in (*_TOKEN_LIKE, "BSA_suspicious_activity", "ghp_notatokenjustaname"):
        assert mask_stored({"name": name, "id": name}) == {"name": name, "id": name}


def test_the_dry_run_preview_masks_a_credential_named_value(
    work: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    contract = _contract()
    contract["metadata"]["labels"] = {"password": "hunter2Secretxyz"}  # pragma: allowlist secret
    (work / "contract.fluid.yaml").write_text(yaml.safe_dump(contract), encoding="utf-8")

    argv = ["datamesh-manager", "publish", "contract.fluid.yaml", "--dry-run", "--with-contract"]
    main(argv + ["--api-key", "unused"])

    printed = capfd.readouterr()
    assert "Dry Run" in printed.out and "hunter2Secretxyz" not in printed.out + printed.err
