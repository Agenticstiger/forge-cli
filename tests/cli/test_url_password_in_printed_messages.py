# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A URL password in a contract key or a declared path is masked where a message is built.

* the ``--format json`` name-clash refusal of ``fluid bundle`` names a JSON pointer, whose
  ``/`` is written ``~1``;
* the issue for an OpenAPI ``$ref`` that leaves its document names the same kind of pointer;
* ``fluid verify`` names a declared file in the text of a failed read, and the reader quotes
  the path as ``Path`` folds it (``scheme:/user:password@host``).

Hosts are loopback addresses only.
"""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
from typing import Any

import pytest

from fluid_build.util.masked_values import mask_printed

pytestmark = pytest.mark.unit

PASSWORD = "Sup3rS3cretPw"  # pragma: allowlist secret
URL = f"postgresql://app:{PASSWORD}@127.0.0.1/lib"
MARKER = "***REDACTED***"


#: The arguments of ``fluid bundle --format json`` that write to stdout.
_BUNDLE_ARGS = {"out": "-", "env": None, "format": "json", "sign": False, "sign_key": None}


def _bundle_json(tmp_path: Path, key: str, capsys: pytest.CaptureFixture[str]) -> tuple[int, str]:
    from fluid_build.cli import bundle

    contract = tmp_path / "contract.fluid.yaml"
    lines = ["fluidVersion: 0.7.1", "kind: DataProduct", "id: example.orders", "name: orders"]
    contract.write_text(
        "\n".join([*lines, f'"{key}":', "  1: a", '  "1": b', ""]), encoding="utf-8"
    )
    args = argparse.Namespace(contract=str(contract), attest=False, verbose=False, **_BUNDLE_ARGS)
    code = bundle.run(args, logging.getLogger("t"))
    return code, capsys.readouterr().err


def test_bundle_json_clash_masks_a_url_password_in_the_pointer(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, err = _bundle_json(tmp_path, URL, capsys)

    assert code == 2 and "cannot write this contract" in err
    assert PASSWORD not in err
    assert MARKER in err
    assert "has the keys 1 and '1'" in err


def test_bundle_json_clash_masks_a_url_password_before_a_long_pointer_is_cut(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, err = _bundle_json(tmp_path, f"{'k' * 176}{URL}", capsys)

    assert code == 2
    assert PASSWORD not in err
    assert PASSWORD[:4] not in err


def test_bundle_json_clash_keeps_a_plain_pointer_as_written(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from fluid_build.cli import bundle

    code, err = _bundle_json(tmp_path, "plain_labels", capsys)

    assert code == 2
    assert (
        bundle.shown_error(bundle._json_name_clash_message("/plain_labels", [1, "1"], "1")) in err
    )
    assert "JSON pointer '/plain_labels'" in err


def _openapi_spec(path_key: str, ref: str) -> dict[str, Any]:
    return {
        "openapi": "3.0.3",
        "info": {"title": "t", "version": "1"},
        "paths": {path_key: {"get": {"responses": {"200": {"$ref": ref}}}}},
    }


def test_openapi_external_ref_issue_masks_a_url_password_in_the_pointer() -> None:
    from fluid_build.forge.core.validators import _external_openapi_ref_issues

    issues = _external_openapi_ref_issues("api.json", _openapi_spec(URL, "file:///data/x.yaml#/A"))

    assert [i.code for i in issues] == ["OAS-REF-EXTERNAL"]
    assert PASSWORD not in issues[0].message
    assert MARKER in issues[0].message
    assert "is a URL" in issues[0].message


def test_openapi_external_ref_value_is_masked() -> None:
    from fluid_build.forge.core.validators import _external_openapi_ref_issues

    issues = _external_openapi_ref_issues("api.json", _openapi_spec("/a", f"{URL}/x.yaml#/A"))

    assert issues
    assert PASSWORD not in issues[0].message


def test_openapi_external_ref_issue_keeps_a_plain_pointer_as_written() -> None:
    from fluid_build.forge.core.validators import _external_openapi_ref_issues

    issues = _external_openapi_ref_issues("api.json", _openapi_spec("/a", "file:///data/x.yaml"))

    assert "JSON pointer '/paths/~1a/get/responses/200'" in issues[0].message


def _verify(tmp_path: Path, path: str) -> dict[str, Any]:
    from fluid_build.cli.verify import _verify_local_file

    binding = {"platform": "local", "format": "parquet", "location": {"path": path}}
    return _verify_local_file("orders", {"binding": binding}, "parquet", anchor_dir=tmp_path)


def test_verify_read_error_masks_a_url_password_in_the_folded_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("duckdb")
    monkeypatch.chdir(tmp_path)
    folded = tmp_path / "postgresql:" / f"app:{PASSWORD}@127.0.0.1" / "lib.parquet"
    folded.parent.mkdir(parents=True)
    folded.write_bytes(b"not a parquet file")

    result = _verify(tmp_path, f"{URL}.parquet")

    assert result["status"] == "error"
    assert result["error"].startswith("DuckDB could not read ")
    assert PASSWORD not in result["error"]
    assert PASSWORD not in json.dumps(mask_printed(result))
    assert f"postgresql://app:{MARKER}@127.0.0.1/lib.parquet" in result["error"]
    assert "postgresql:/app" not in result["error"]


def test_verify_read_error_masks_a_spelling_of_the_path_it_did_not_expect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fluid_build.cli import verify

    monkeypatch.chdir(tmp_path)
    (tmp_path / "postgresql:" / f"app:{PASSWORD}@127.0.0.1").mkdir(parents=True)
    (tmp_path / "postgresql:" / f"app:{PASSWORD}@127.0.0.1" / "lib.parquet").write_bytes(b"x")

    def _fails(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError(
            f"cannot open '/srv/data/postgresql:/app:{PASSWORD}@127.0.0.1/lib.parquet', "
            f"host part app:{PASSWORD}@127.0.0.1, retry with 'postgresql:\\\\app:{PASSWORD}@x'"
        )

    monkeypatch.setattr(verify, "_read_output", _fails)

    result = _verify(tmp_path, f"{URL}.parquet")

    assert result["status"] == "error"
    assert PASSWORD not in result["error"]
    assert "cannot open" in result["error"] and "retry with" in result["error"]


def test_verify_read_error_masks_the_userinfo_whole_so_a_short_password_leaves_other_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fluid_build.cli import verify

    monkeypatch.chdir(tmp_path)
    folder = tmp_path / "postgresql:" / "app:ab@localhost"
    folder.mkdir(parents=True)
    (folder / "lib.parquet").write_bytes(b"x")

    def _fails(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("table abc has label ab at app:ab@localhost")

    monkeypatch.setattr(verify, "_read_output", _fails)

    result = _verify(tmp_path, "postgresql://app:ab@localhost/lib.parquet")

    assert result["status"] == "error"
    assert "app:ab@" not in result["error"]
    assert "table abc has label ab at" in result["error"]


def test_verify_read_error_for_a_plain_path_keeps_the_reader_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fluid_build.cli import verify

    monkeypatch.chdir(tmp_path)
    (tmp_path / "out.parquet").write_bytes(b"x")

    def _fails(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("No magic bytes found at end of file 'out.parquet' token: abc12345")

    monkeypatch.setattr(verify, "_read_output", _fails)

    result = _verify(tmp_path, "out.parquet")

    assert result["error"] == (
        f"DuckDB could not read {tmp_path / 'out.parquet'}: "
        "No magic bytes found at end of file 'out.parquet' token: abc12345"
    )


def test_verify_read_error_for_a_declared_url_with_a_malformed_host_is_still_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("duckdb")
    monkeypatch.chdir(tmp_path)
    folded = tmp_path / "postgresql:" / f"app:{PASSWORD}@[::1" / "lib.parquet"
    folded.parent.mkdir(parents=True)
    folded.write_bytes(b"not a parquet file")

    result = _verify(tmp_path, f"postgresql://app:{PASSWORD}@[::1/lib.parquet")

    assert result["status"] == "error"
    assert result["error"].startswith("DuckDB could not read ")
    assert PASSWORD not in result["error"]


@pytest.mark.parametrize(
    "declared",
    [
        "postgresql://127.0.0.1/lib.parquet?password=FakePw123",
        "postgresql://app:Fake/Pw123@localhost/lib.parquet",
        "postgresql://app:Fake?Pw123@localhost/lib.parquet",
    ],
)
def test_verify_read_error_masks_the_declared_path_wherever_the_reader_quotes_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, declared: str
) -> None:
    pytest.importorskip("duckdb")
    monkeypatch.chdir(tmp_path)
    folded = tmp_path / declared.replace("://", ":/")
    folded.parent.mkdir(parents=True)
    folded.write_bytes(b"not a parquet file")

    result = _verify(tmp_path, declared)

    assert result["status"] == "error"
    assert "FakePw123" not in result["error"] and "Pw123" not in result["error"]


# ── a password that holds what ends an authority ───────────────────────────


#: Passwords with a mark that ends a URL's authority for most readers, as somebody types them.
MARKED = [
    "Zq9/Wx7Kp",
    "Zq9?Wx7Kp",
    "Zq9#Wx7Kp",
    "Zq9//Wx7Kp",
    "Zq9@Wx7Kp",
    "Zq9/Wx@7Kp",
    "Zq9 Wx7Kp",
]


@pytest.mark.parametrize("password", MARKED)
@pytest.mark.parametrize("scheme", ["https", "postgresql", "ftp"])
@pytest.mark.parametrize("there", ["unreadable", "missing", "a folder"])
def test_verify_masks_such_a_password_in_every_message_for_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scheme: str, password: str, there: str
) -> None:
    pytest.importorskip("duckdb")
    monkeypatch.chdir(tmp_path)
    declared = f"{scheme}://app:{password}@localhost/lib.parquet"
    folded = tmp_path / declared
    if there == "a folder":
        folded.mkdir(parents=True)
    elif there == "unreadable":
        folded.parent.mkdir(parents=True)
        folded.write_bytes(b"not a parquet file")

    result = _verify(tmp_path, declared)

    assert result["status"] == "error"
    said = json.dumps(result)
    assert "7Kp" not in said and "Zq9" not in said
    assert f"{scheme}://app:{MARKER}@localhost/lib.parquet" == result["path"]


@pytest.mark.parametrize("before", ["", "x" * 268], ids=["short", "cut in the password"])
def test_verify_masks_the_login_of_an_object_location(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, before: str
) -> None:
    from fluid_build.cli import verify

    def _fails(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError(f"no object at {before} s3://app:Zq9?Wx7Kp@shelf/lib.parquet")

    monkeypatch.setattr(verify, "_read_output", _fails)

    result = _verify(tmp_path, "s3://app:Zq9?Wx7Kp@shelf/lib.parquet")

    assert result["status"] == "error"
    assert "7Kp" not in json.dumps(result) and "Zq9" not in json.dumps(result)
    assert "no object at" in result["error"]


@pytest.mark.parametrize(
    "url, login",
    [
        ("https://app:pw@host/x", "app:pw"),  # pragma: allowlist secret
        ("https://app:p@w@host/x@y", "app:p@w"),
        ("https://app:p/w@host/x@y", "app:p/w"),
        ("https://app:p?w@host", "app:p?w"),
        ("https://app:p#w@host?to=a@b", "app:p#w"),
        ("https:///app:pw@host/x", "app:pw"),
        ("https://app@host/x", None),
        ("https://host.example.org/x@y", None),
        ("https://host.example.org:8443/x@y", None),
        ("https://localhost:8080?to=a@b", None),
        ("https://host.example.org/?mail=a:b@c", None),
        ("s3://shelf/loans@2026/x.parquet", None),
        ("file:///C:/data/a@b.csv", None),
        ("out/app:pw@host.csv", None),
        ("https://", None),
    ],
)
def test_the_login_of_a_declared_url(url: str, login: str | None) -> None:
    from fluid_build.providers._export_safety import declared_login

    assert declared_login(url) == login


# ── what a verifier hands back ─────────────────────────────────────────────


def test_a_library_error_in_a_result_is_masked_for_every_verifier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Of forty places that quote an error, none has to remember to mask it."""
    from fluid_build.cli import main, verify

    contract = tmp_path / "contract.fluid.yaml"
    contract.write_text(
        "fluidVersion: 0.7.6\nkind: DataProduct\nid: library.loans\nname: Loans\n"
        "domain: library\n"
        "metadata: {layer: Silver, owner: {team: library, email: a@library.example.org}}\n"
        "exposes:\n"
        "  - exposeId: loans\n    kind: table\n    version: 1.0.0\n"
        "    binding: {platform: local, format: csv, location: {path: out/loans.csv}}\n"
        "    contract: {schema: [{name: loan_id, type: integer}]}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        verify,
        "_verify_local_file",
        lambda **kwargs: {
            "status": "error",
            "error": f"proxy {URL} refused",
            "dimensions": {"retention": {"status": "error", "message": f"not read: {URL}"}},
            "exists": None,
        },
    )
    seen: list[Any] = []
    real = verify.mask_emitted

    def recording(value: Any) -> Any:
        masked = real(value)
        seen.append((value, masked))
        return masked

    monkeypatch.setattr(verify, "mask_emitted", recording)
    monkeypatch.chdir(tmp_path)

    code = main(["verify", contract.name, "--out", "report.json"])

    assert code != 0
    first, masked = seen[0]
    assert PASSWORD in json.dumps(first) and PASSWORD not in json.dumps(masked)
    report, before = (tmp_path / "report.json").read_text(encoding="utf-8"), seen[-1][0]
    assert PASSWORD not in json.dumps(before["results"])  # masked before the report is
    assert PASSWORD not in report and "refused" in report
    out = capsys.readouterr()
    assert PASSWORD not in out.out + out.err


# ── the OpenAPI checks that quote the document ─────────────────────────────


def test_openapi_messages_that_quote_the_document_are_masked() -> None:
    pytest.importorskip("openapi_spec_validator")
    from fluid_build.forge.core.validators import validate_openapi

    broken = f'openapi: 3.0.3\ninfo: {{title: t, version: "1"}}\npaths:\n  "{URL}": 7\n'
    unread = f'openapi: 3.0.3\ninfo: "{URL}\n'
    for text in (broken, unread):
        issues = validate_openapi("api.yaml", text.encode("utf-8"), strict=True)
        assert issues
        assert PASSWORD not in " ".join(issue.message for issue in issues)


# ── the work of a pointer ──────────────────────────────────────────────────


def test_a_pointer_is_masked_with_one_look_at_each_key() -> None:
    from fluid_build.util.masked_values import _mask_pointer

    looked_at: list[str] = []

    def mask(key: str) -> str:
        looked_at.append(key)
        return key

    pointer = "/paths/~1orders~1{id}" * 500 + "/" + "a b " * 5_000

    assert _mask_pointer(pointer, mask) == pointer
    assert len(looked_at) == 502  # the 501 keys, and the empty text before the first "/"
    assert sum(map(len, looked_at)) <= len(pointer)
