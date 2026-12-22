# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid apply RELEASE_DIR --require-signed``: apply only a release someone trusted signed.

``release.json`` pins the plan, the bundle and the identity by digest, so a verified release is
self-consistent, and anyone who can write the folder can seal a different one that is just as
consistent. ``fluid ship --release-dir DIR --sign`` signs ``release.json`` with cosign, into
``release.json.sigstore.json`` beside it; ``fluid apply DIR --require-signed`` then checks that
signature, for a key (``--verify-key``) or a keyless signer (an identity and an issuer, exact or
as expressions), before it reads anything else of the release. The signature covers the bytes of
``release.json``, which pins every other file, so the artifacts are checked next against that
signed file. Off by default: without the flag a release is applied exactly as before.

A signature proves who signed, not which release was meant, so ``--require-signed`` also needs
``--expect-release-digest``: the helpers here name the digest of the release they apply, and
``test_apply_release_pin.py`` holds the tests of the pin itself.

The tests stand in for the cosign binary (``_signing.sign_blob`` and ``verify_blob``), which
needs the Sigstore services: the stand-in signs by writing the file's sha256 and the signer, and
verifies when both match.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import stat
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

from fluid_build.cli import _signing, build_parser
from fluid_build.cli._common import CLIError
from fluid_build.cli.apply import run as apply_run
from tests.cli._release_tars import seal

LOG = logging.getLogger("test_apply_release_signature")
pytestmark = pytest.mark.unit

SIGNER = ("ci@example.org", "https://issuer.example.org")
KEY = "release-signing.pub"
BUNDLE = "release.json.sigstore.json"
_SQL_BUILD = {
    "id": "loans",
    "pattern": "embedded-logic",
    "engine": "sql",
    "properties": {"sql": "SELECT 1 AS id, 'a' AS title"},
    "execution": {"trigger": {"type": "manual"}, "runtime": {"platform": "local"}},
    "outputs": ["loans"],
}


def _contract(title: str = "Loans") -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.5",
        "kind": "DataProduct",
        "id": "example.library_loans",
        "name": title,
        "domain": "library",
        "metadata": {"layer": "Silver", "owner": {"team": "data-platform"}},
        "builds": [_SQL_BUILD],
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "csv",
                    "location": {"path": "out/loans.csv"},
                },
                "contract": {"schema": [{"name": "id", "type": "integer"}]},
            }
        ],
    }


def _names(actual: str, exact: Any, expression: Any) -> bool:
    """Whether the signer's ``actual`` identity (or issuer) is the one named, exactly or by an
    expression, as cosign reads them."""
    if exact is not None:
        return bool(actual == exact)
    return expression is not None and re.search(expression, actual) is not None


def _digest(path: str) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


@pytest.fixture
def cosign(monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    """A stand-in for cosign: a bundle is the sha256 of the blob and who signed; verifying
    checks both, for a key or for the (identity, issuer) pair the caller names."""
    state: Dict[str, Any] = {"calls": []}

    def verify(path: str, *, bundle_path: str, **kw: Any) -> Dict[str, Any]:
        state["calls"].append({"path": path, "bundle_path": bundle_path, **kw})
        if state.get("answer") is not None:
            return state["answer"]
        try:
            bundle = json.loads(Path(bundle_path).read_bytes())
        except ValueError:
            return {"exit_code": 1, "stderr_tail": "not a bundle"}
        if bundle["sha256"] != _digest(path):
            return {"exit_code": 1, "stderr_tail": "invalid signature"}
        if kw.get("key_ref") is not None:
            ok = bundle["signer"] == ["key", kw["key_ref"]]
        else:
            who, issuer = bundle["signer"]
            ok = _names(who, kw.get("certificate_identity"), kw.get("identity_regexp")) and _names(
                issuer, kw.get("certificate_oidc_issuer"), kw.get("oidc_issuer_regexp")
            )
        return {"exit_code": 0 if ok else 1, "stderr_tail": "" if ok else "no matching signatures"}

    monkeypatch.setattr(_signing, "cosign_available", lambda: True)
    monkeypatch.setattr(_signing, "verify_blob", verify)
    return state


def _sign(release: Path, signer: Tuple[str, str] = SIGNER) -> Path:
    """What ``fluid ship --sign`` leaves beside ``release.json``, for the stand-in cosign."""
    index = release / "release.json"
    bundle = release / BUNDLE
    bundle.write_text(json.dumps({"sha256": _digest(str(index)), "signer": list(signer)}))
    return bundle


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("FLUID_ENV", "FLUID_PROVIDER", "FLUID_RUN_ID"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = tmp_path / "work"
    folder.mkdir()
    monkeypatch.chdir(folder)
    return folder


@pytest.fixture
def rel(tmp_path: Path) -> Path:
    path = tmp_path / "rel"
    seal(path, _contract())
    return path


_BY_CI = ["--certificate-identity", SIGNER[0], "--certificate-oidc-issuer", SIGNER[1]]


def _args(release: Path, *extra: str) -> Any:
    index = release / "release.json"
    if "--require-signed" in extra and index.is_file():
        # The digest --require-signed also needs: the one of the release that is applied here.
        extra += ("--expect-release-digest", json.loads(index.read_text())["identity_digest"])
    return build_parser().parse_args(["apply", str(release), "--env", "dev", "--yes", *extra])


def _apply(release: Path, *extra: str) -> int:
    return apply_run(_args(release, "--dry-run", *extra), LOG)


def _refused(release: Path, *extra: str, dry_run: bool = True) -> CLIError:
    flags = (["--dry-run"] if dry_run else []) + list(extra)
    with pytest.raises(CLIError) as err:
        apply_run(_args(release, *flags), LOG)
    return err.value


def _nothing_written(work: Path) -> bool:
    return not any(work.iterdir())


# ── accepted ───────────────────────────────────────────────────────────────


def test_a_release_signed_by_the_named_identity_is_accepted(
    work: Path, rel: Path, cosign: Dict[str, Any]
) -> None:
    _sign(rel)
    assert _apply(rel, "--require-signed", *_BY_CI) == 0
    (call,) = cosign["calls"]
    assert call["certificate_identity"] == SIGNER[0]
    assert call["certificate_oidc_issuer"] == SIGNER[1]
    assert _nothing_written(work)


def test_a_release_signed_with_the_named_key_is_accepted(
    work: Path, rel: Path, cosign: Dict[str, Any]
) -> None:
    _sign(rel, ("key", KEY))
    assert _apply(rel, "--require-signed", "--verify-key", KEY) == 0
    assert cosign["calls"][0]["key_ref"] == KEY


def test_the_signer_may_be_named_by_expressions(
    work: Path, rel: Path, cosign: Dict[str, Any]
) -> None:
    _sign(rel)
    flags = ["--require-signed", "--identity-regexp", ".*@example.org"]
    assert _apply(rel, *flags, "--certificate-oidc-issuer", SIGNER[1]) == 0
    assert _apply(rel, *flags, "--oidc-issuer-regexp", "https://issuer.example.org") == 0


def test_the_signature_is_checked_on_a_private_copy_not_on_the_release(
    work: Path, rel: Path, cosign: Dict[str, Any]
) -> None:
    _sign(rel)
    _apply(rel, "--require-signed", *_BY_CI)
    (call,) = cosign["calls"]
    assert Path(call["path"]).resolve().parent != rel.resolve()
    assert Path(call["bundle_path"]).resolve().parent != rel.resolve()
    assert Path(call["path"]).name == "release.json" and Path(call["bundle_path"]).name == BUNDLE


# ── refused ────────────────────────────────────────────────────────────────


def test_an_unsigned_release_is_refused_and_nothing_is_written(
    work: Path, rel: Path, cosign: Dict[str, Any]
) -> None:
    err = _refused(rel, "--require-signed", *_BY_CI)
    assert err.event == "apply_release_unsigned" and err.exit_code == 1
    assert BUNDLE in json.dumps(err.context, default=str)
    assert cosign["calls"] == [] and _nothing_written(work)


def test_a_release_sealed_again_with_other_files_does_not_carry_the_signature_over(
    tmp_path: Path, work: Path, rel: Path, cosign: Dict[str, Any]
) -> None:
    """Every digest of the other release is consistent, and the signature is not its own."""
    other = tmp_path / "other"
    seal(other, _contract("Loans, changed"))
    _sign(rel)
    (other / BUNDLE).write_bytes((rel / BUNDLE).read_bytes())
    err = _refused(other, "--require-signed", *_BY_CI)
    assert err.event == "apply_release_signature_invalid" and err.exit_code == 1
    assert _nothing_written(work)


def test_an_edited_release_json_is_refused(work: Path, rel: Path, cosign: Dict[str, Any]) -> None:
    _sign(rel)
    index = json.loads((rel / "release.json").read_text())
    index["provenance"] = {"run_id": "edited"}
    (rel / "release.json").write_text(json.dumps(index, indent=2, sort_keys=True) + "\n")
    assert _refused(rel, "--require-signed", *_BY_CI).event == "apply_release_signature_invalid"


@pytest.mark.parametrize(
    "flags",
    [
        ["--certificate-identity", "other@example.org", "--certificate-oidc-issuer", SIGNER[1]],
        ["--certificate-identity", SIGNER[0], "--certificate-oidc-issuer", "https://other.example"],
        ["--verify-key", "another.pub"],
    ],
    ids=["identity", "issuer", "key"],
)
def test_a_release_signed_by_someone_else_is_refused(
    work: Path, rel: Path, cosign: Dict[str, Any], flags: List[str]
) -> None:
    _sign(rel)
    assert _refused(rel, "--require-signed", *flags).event == "apply_release_signature_invalid"


def test_a_good_signature_does_not_excuse_an_artifact_that_does_not_match(
    work: Path, rel: Path, cosign: Dict[str, Any]
) -> None:
    _sign(rel)
    bundle = rel / "bundle.tgz"
    bundle.write_bytes(bundle.read_bytes() + b"x")
    err = _refused(rel, "--require-signed", *_BY_CI)
    assert err.event == "apply_release_not_intact"
    assert len(cosign["calls"]) == 1, "the signature was checked first"
    assert _nothing_written(work)


def test_the_signature_is_checked_before_the_rest_of_the_release(
    work: Path, rel: Path, cosign: Dict[str, Any]
) -> None:
    (rel / "bundle.tgz").write_bytes(b"not the bundle")
    assert _refused(rel, "--require-signed", *_BY_CI).event == "apply_release_unsigned"


def test_a_release_json_swapped_after_the_signature_was_checked_is_refused(
    work: Path, rel: Path, cosign: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _sign(rel)
    real = _signing.verify_blob

    def verify_then_swap(path: str, **kw: Any) -> Dict[str, Any]:
        done = real(path, **kw)
        (rel / "release.json").write_text((rel / "release.json").read_text() + "\n")
        return done

    monkeypatch.setattr(_signing, "verify_blob", verify_then_swap)
    err = _refused(rel, "--require-signed", *_BY_CI)
    assert err.event == "apply_release_signature_changed" and err.exit_code == 1
    assert _nothing_written(work)


@pytest.mark.parametrize("exit_code", [124, 127])
def test_a_cosign_that_cannot_answer_is_undecided_not_a_pass(
    work: Path, rel: Path, cosign: Dict[str, Any], monkeypatch: pytest.MonkeyPatch, exit_code: int
) -> None:
    _sign(rel)
    monkeypatch.setattr(
        _signing, "verify_blob", lambda *a, **k: {"exit_code": exit_code, "stderr_tail": "x"}
    )
    err = _refused(rel, "--require-signed", *_BY_CI)
    assert err.event == "apply_release_signature_undecided" and err.exit_code == 2


def test_a_missing_cosign_is_undecided(
    work: Path, rel: Path, cosign: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _sign(rel)
    monkeypatch.setattr(_signing, "cosign_available", lambda: False)
    err = _refused(rel, "--require-signed", *_BY_CI)
    assert err.event == "apply_release_signature_undecided" and err.exit_code == 2
    assert "cosign" in json.dumps(err.context, default=str)


def test_a_signature_that_is_a_link_or_not_a_file_is_not_followed(
    tmp_path: Path, work: Path, rel: Path, cosign: Dict[str, Any]
) -> None:
    real = tmp_path / "elsewhere.sigstore.json"
    real.write_text(json.dumps({"sha256": _digest(str(rel / "release.json")), "signer": SIGNER}))
    (rel / BUNDLE).symlink_to(real)
    assert _refused(rel, "--require-signed", *_BY_CI).event == "apply_release_unsigned"
    (rel / BUNDLE).unlink()
    (rel / BUNDLE).mkdir()
    assert _refused(rel, "--require-signed", *_BY_CI).event == "apply_release_unsigned"
    assert cosign["calls"] == []


def test_a_signature_file_that_is_too_large_is_refused_unread(
    work: Path, rel: Path, cosign: Dict[str, Any]
) -> None:
    (rel / BUNDLE).write_bytes(b"x" * (2 * 1024 * 1024))
    assert _refused(rel, "--require-signed", *_BY_CI).event == "apply_release_unsigned"
    assert cosign["calls"] == []


def test_a_refusal_names_the_file_and_never_the_key(
    work: Path, rel: Path, cosign: Dict[str, Any]
) -> None:
    secret = "/private/keys/team-signing.pub"
    _sign(rel)
    err = _refused(rel, "--require-signed", "--verify-key", secret)
    text = json.dumps(err.context, default=str) + str(err)
    assert err.event == "apply_release_signature_invalid"
    assert "release.json" in text and secret not in text and "team-signing" not in text


# ── the signer must be named ────────────────────────────────────────────────


@pytest.mark.parametrize(
    "flags",
    [
        [],
        ["--certificate-identity", SIGNER[0]],
        ["--certificate-oidc-issuer", SIGNER[1]],
        ["--identity-regexp", ".*"],
        ["--certificate-identity", "  ", "--certificate-oidc-issuer", SIGNER[1]],
        ["--certificate-identity", SIGNER[0], "--certificate-oidc-issuer", ""],
        ["--verify-key", KEY, "--certificate-identity", SIGNER[0]],
        ["--verify-key", KEY, "--identity-regexp", ".*"],
        ["--verify-key", ""],
    ],
    ids=[
        "nothing",
        "identity-alone",
        "issuer-alone",
        "regexp-alone",
        "blank-identity",
        "blank-issuer",
        "key-and-identity",
        "key-and-regexp",
        "blank-key",
    ],
)
def test_require_signed_needs_a_whole_signer_before_anything_is_read(
    work: Path, rel: Path, cosign: Dict[str, Any], flags: List[str]
) -> None:
    _sign(rel)
    err = _refused(rel, "--require-signed", *flags)
    assert err.event == "apply_require_signed_signer" and err.exit_code == 2
    assert cosign["calls"] == [] and _nothing_written(work)


@pytest.mark.parametrize(
    "flags",
    [["--verify-key", KEY], _BY_CI, ["--identity-regexp", ".*"], ["--oidc-issuer-regexp", ".*"]],
    ids=["key", "identity", "identity-regexp", "issuer-regexp"],
)
def test_a_signer_without_require_signed_is_a_usage_error(
    work: Path, rel: Path, cosign: Dict[str, Any], flags: List[str]
) -> None:
    err = _refused(rel, *flags)
    assert err.event == "apply_require_signed_signer" and err.exit_code == 2
    assert "--require-signed" in json.dumps(err.context, default=str)


def test_require_signed_is_for_a_release_directory_only(
    tmp_path: Path, work: Path, cosign: Dict[str, Any]
) -> None:
    plan = tmp_path / "plan.json"
    plan.write_text("{}")
    with pytest.raises(CLIError) as err:
        apply_run(_args(plan, "--require-signed", *_BY_CI), LOG)
    assert err.value.event == "apply_require_signed_input" and err.value.exit_code == 2
    assert _nothing_written(work)


# ── off by default ───────────────────────────────────────────────────────────


def test_without_the_flag_a_release_is_applied_as_before_and_cosign_is_never_asked(
    work: Path, rel: Path, cosign: Dict[str, Any]
) -> None:
    assert _apply(rel) == 0
    _sign(rel)
    assert _apply(rel) == 0
    (rel / BUNDLE).write_text("not a signature")
    assert _apply(rel) == 0
    assert cosign["calls"] == [] and _nothing_written(work)


def test_the_flags_default_to_off() -> None:
    args = build_parser().parse_args(["apply", "r", "--env", "dev"])
    assert args.require_signed is False
    for name in (
        "verify_key",
        "certificate_identity",
        "certificate_oidc_issuer",
        "identity_regexp",
        "oidc_issuer_regexp",
        "expect_release_digest",
    ):
        assert getattr(args, name) is None


# ── the real argument list ───────────────────────────────────────────────────


@pytest.mark.skipif(sys.platform == "win32", reason="a shell script stands in for the binary")
def test_cosign_is_run_with_an_argument_list_on_a_copy_and_names_the_signer(
    tmp_path: Path, work: Path, rel: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real ``_signing.verify_blob`` runs a stand-in binary: one argv, no shell, the signer
    as ``--flag=value`` elements, and nothing of the release folder but a copy."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "argv.json"
    script = bin_dir / "cosign"
    script.write_text(
        f"#!{sys.executable}\nimport json, sys\n"
        f"open({str(log)!r}, 'w').write(json.dumps(sys.argv[1:]))\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    _sign(rel)
    assert _apply(rel, "--require-signed", *_BY_CI) == 0
    argv: List[str] = json.loads(log.read_text())
    assert argv[0] == "verify-blob" and argv[1] == "--bundle"
    assert f"--certificate-identity={SIGNER[0]}" in argv
    assert f"--certificate-oidc-issuer={SIGNER[1]}" in argv
    assert all(str(rel) not in element for element in argv)
    assert argv[-1].endswith("release.json") and argv[2].endswith(BUNDLE)


# ── the trusted root, the expressions, and cosign that cannot reach its trust material ──


def test_a_trusted_root_of_your_own_is_passed_on(
    tmp_path: Path, work: Path, rel: Path, cosign: Dict[str, Any]
) -> None:
    root = tmp_path / "trusted_root.json"
    root.write_text("{}")
    _sign(rel)
    assert _apply(rel, "--require-signed", *_BY_CI, "--trusted-root", str(root)) == 0
    assert cosign["calls"][0]["trusted_root"] == str(root.resolve())
    assert _apply(rel, "--require-signed", *_BY_CI) == 0
    assert cosign["calls"][1]["trusted_root"] is None


@pytest.mark.parametrize("value", [None, "", "  "], ids=["missing-file", "empty", "blank"])
def test_a_trusted_root_that_names_nothing_is_a_usage_error(
    tmp_path: Path, work: Path, rel: Path, cosign: Dict[str, Any], value: Any
) -> None:
    _sign(rel)
    given = str(tmp_path / "none.json") if value is None else value
    err = _refused(rel, "--require-signed", *_BY_CI, "--trusted-root", given)
    assert err.event == "apply_require_signed_signer" and err.exit_code == 2
    assert "none.json" not in json.dumps(err.context, default=str)
    assert cosign["calls"] == []


def test_trusted_root_alone_is_a_usage_error(
    tmp_path: Path, work: Path, rel: Path, cosign: Dict[str, Any]
) -> None:
    root = tmp_path / "trusted_root.json"
    root.write_text("{}")
    assert _refused(rel, "--trusted-root", str(root)).event == "apply_require_signed_signer"


@pytest.mark.parametrize(
    "expression",
    [
        ".*",
        "^.*$",
        ".+",
        ".",
        "(?s).*",
        ".+@.+",
        ".*@.*",
        "https://.*",
        r".*\z",
        "(?U).*",
        r"\A.*\z",
        # Go reads a POSIX class inside a set; Python reads those characters as plain members
        "^[[:print:]]+$",
        "^[[:graph:]]*@[[:graph:]]*$",
        "^[a[:digit:]]+$",
        "^[^[:space:]]+$",
        "^[a-z[:upper:]]+$",
        "^[[:alpha:][:digit:]]+$",
        "^[[:nosuchclass:]]$",
        # Python reserves another meaning for these set forms
        "^[a&&b]+$",
        "^[a||b]+$",
        # forms Go reads that Python cannot compile: refused, not skipped
        r"^\p{L}+$",
        r"^\pL+$",
        r"^\Q.*\E$",
        r"^(?U).*$",
        r"^.*\z",
    ],
)
def test_an_expression_that_matches_any_signer_names_no_signer(
    work: Path, rel: Path, cosign: Dict[str, Any], expression: str
) -> None:
    for flags in (
        ["--identity-regexp", expression, "--certificate-oidc-issuer", SIGNER[1]],
        ["--certificate-identity", SIGNER[0], "--oidc-issuer-regexp", expression],
    ):
        err = _refused(rel, "--require-signed", *flags)
        assert err.event == "apply_require_signed_signer" and err.exit_code == 2
        assert expression not in json.dumps(err.context, default=str)
    assert cosign["calls"] == []


def test_an_anchored_expression_is_accepted(work: Path, rel: Path, cosign: Dict[str, Any]) -> None:
    _sign(rel)
    flags = ["--identity-regexp", r"^ci@example\.org$", "--oidc-issuer-regexp", "^https://issuer"]
    assert _apply(rel, "--require-signed", *flags) == 0
    assert cosign["calls"][0]["identity_regexp"] == r"^ci@example\.org$"


@pytest.mark.parametrize(
    "stderr",
    [
        "getting trusted root from TUF: Get https://tuf-repo-cdn.sigstore.dev/17.root.json",
        "dial tcp 127.0.0.1:9: connect: connection refused",
        "context deadline exceeded",
        "x509: failed to load system roots; TLS handshake timeout",
    ],
)
def test_cosign_that_cannot_reach_its_trust_material_is_undecided_not_invalid(
    work: Path, rel: Path, cosign: Dict[str, Any], stderr: str
) -> None:
    _sign(rel)
    cosign["answer"] = {"exit_code": 1, "stderr_tail": stderr}
    err = _refused(rel, "--require-signed", *_BY_CI)
    assert err.event == "apply_release_signature_undecided" and err.exit_code == 2
    assert stderr not in json.dumps(err.context, default=str)


def test_a_signer_name_that_looks_like_a_network_error_does_not_choose_the_exit_code(
    work: Path, rel: Path, cosign: Dict[str, Any]
) -> None:
    """cosign repeats the certificate's subject in a mismatch: a signer called ``stuff@...`` or
    ``tuf-bot`` is a refusal (exit 1), never 'try again' (exit 2). Only the last line counts."""
    _sign(rel)
    for stderr in (
        "Error: none of the expected identities matched what was in the certificate, got "
        "subjects [stuff@example.net tuf-bot@example.org] with issuer https://issuer.example",
        "dial tcp lookup failed earlier\nError: no matching signatures: got subjects [x]",
    ):
        cosign["answer"] = {"exit_code": 1, "stderr_tail": stderr}
        err = _refused(rel, "--require-signed", *_BY_CI)
        assert err.event == "apply_release_signature_invalid" and err.exit_code == 1


def test_cosign_saying_no_is_invalid_and_its_words_are_not_shown(
    work: Path, rel: Path, cosign: Dict[str, Any]
) -> None:
    _sign(rel)
    cosign["answer"] = {"exit_code": 1, "stderr_tail": "no matching signatures: /keys/team.pub"}
    err = _refused(rel, "--require-signed", *_BY_CI)
    assert err.event == "apply_release_signature_invalid" and err.exit_code == 1
    assert "team.pub" not in json.dumps(err.context, default=str)


@pytest.mark.skipif(sys.platform == "win32", reason="a shell script stands in for the binary")
@pytest.mark.parametrize("keyed", [True, False])
def test_the_real_argument_list_asks_a_key_nothing_and_a_keyless_signer_the_log(
    tmp_path: Path, work: Path, rel: Path, monkeypatch: pytest.MonkeyPatch, keyed: bool
) -> None:
    bin_dir = tmp_path / "bin2"
    bin_dir.mkdir()
    log = tmp_path / "argv2.json"
    script = bin_dir / "cosign"
    script.write_text(
        f"#!{sys.executable}\nimport json, sys\n"
        f"open({str(log)!r}, 'w').write(json.dumps(sys.argv[1:]))\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    key = tmp_path / "release.pub"
    key.write_text("key")
    _sign(rel)
    flags = ["--verify-key", str(key)] if keyed else _BY_CI
    assert _apply(rel, "--require-signed", *flags) == 0
    argv: List[str] = json.loads(log.read_text())
    assert ("--insecure-ignore-tlog" in argv) is keyed
    assert ("--key" in argv) is keyed


#: Expressions Python and Go read the same way: none uses a POSIX class or a reserved set form.
_READ_ALIKE = [
    r"^ci@example\.org$",
    r"^https://github\.com/org/repo/\.github/workflows/release\.yml@refs/tags/v.*$",
    "^[A-Za-z]+@example\\.org$",
    r"^[\w.-]+@example\.org$",
    r"^\[:print:\]$",  # escaped brackets: a literal text
    r"^[\[:print:]x]$",  # an escaped [ inside a set
    r"^[]:print:[]+x$",  # a first ] is a member of the set
    r"^[^]:]x$",
    r"^[a-]+x$",
]


_READ_DIFFERENTLY = [
    "^[[:print:]]+$",
    "^[a[:digit:]]+$",
    "^[^[:space:]]+$",
    "^[a-z[:upper:]]+$",
    "^[[:^alpha:]]$",
    "^[x[:alnum:]]$",
    "^[[:nosuchclass:]]$",
    "^[a&&b]+$",
    "^[a||b]+$",
    "^[a~~b]+$",
    "^[[]x$",  # Python warns of a nested set here; escape the bracket
    "^[+--]$",  # a range whose upper end is -: Python warns of a set difference
    "^[b--]x$",
    r"^[\d-[:alpha:]]$",  # Go reads a - after a class escape as a member, then a class
    r"^[\w-[:alpha:]]$",
    r"^\p{L}+$",
    r"^\pL+$",
    r"^\Q.*\E$",
    r"^(?U).*$",
    r"^.*\z",
    "^a{4294967296}$",  # too large a repeat for Python: refused, not an error out of the check
    "(" * 3000 + ")" * 3000,  # nested too deep to compile
]


@pytest.mark.parametrize(
    ("expression", "refused"),
    [(text, False) for text in _READ_ALIKE] + [(text, True) for text in _READ_DIFFERENTLY],
)
def test_a_posix_class_or_reserved_set_form_is_refused_and_nothing_else_is(
    expression: str, refused: bool
) -> None:
    import warnings

    from fluid_build.cli import _release_signature as signature

    with warnings.catch_warnings():
        warnings.simplefilter("error")  # no warning may escape the check
        assert signature._matches_anyone(expression) is refused


def test_a_set_form_is_refused_even_when_the_same_text_was_compiled_before() -> None:
    import warnings

    from fluid_build.cli import _release_signature as signature

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        re.compile("^[a&&b]+x$")  # the compile cache now holds it, and Python will not warn again
    assert signature._matches_anyone("^[a&&b]+x$") is True


@pytest.mark.parametrize(
    ("expression", "wording"),
    [
        ("^[[:alpha:]]+$", "POSIX character class"),
        ("^[a&&b]+$", "bracket form"),
        (r"^\pL+$", "not an expression Python and Go both read"),
        (".*", "matches any text"),
    ],
)
def test_the_refusal_names_the_construct_and_does_not_repeat_the_expression(
    work: Path, rel: Path, cosign: Dict[str, Any], expression: str, wording: str
) -> None:
    err = _refused(
        rel,
        "--require-signed",
        "--identity-regexp",
        expression,
        "--certificate-oidc-issuer",
        SIGNER[1],
    )
    text = json.dumps(err.context, default=str)
    assert wording in text
    assert expression not in text
    if wording == "POSIX character class":
        assert "[A-Za-z]" in text


def test_every_bracket_text_python_warns_about_is_refused() -> None:
    """The scanner finds the set forms Python warns of by itself, so no refusal depends on the
    warning filters of the process or on Python's compile cache."""
    import itertools
    import warnings

    from fluid_build.cli import _release_signature as signature

    missed = []
    for size in range(1, 6):
        for chars in itertools.product("[]^-&|~a", repeat=size):
            text = "".join(chars)
            re.purge()  # a cached pattern would not warn again
            with warnings.catch_warnings():
                warnings.simplefilter("error", FutureWarning)
                try:
                    re.compile(text)
                except FutureWarning:
                    if signature._refusal_reason(text) is None:
                        missed.append(text)
                except re.error:
                    # Not a set form: Python cannot compile it, so it does not warn.
                    pass
    assert missed == []
