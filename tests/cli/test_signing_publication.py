# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What cosign is asked, and so what a signature publishes (``_signing.sign_blob`` and ``verify_blob``).

Signing with a key used to write to the public Sigstore transparency log and ask its timestamp
authority, which cannot be undone: the signature, the key's hint and the file's digest went public
for good. A key now signs with a signing config that names no service (cosign 3; ``--tlog-upload=false``
for cosign 2), and a key is checked with ``--insecure-ignore-tlog``, so a keyed run asks no
Sigstore service. Keyless signing is the public Sigstore by design: the signer's identity is the
point of it. ``--signing-config`` and ``--trusted-root`` name a Sigstore of your own. Every key-mode
signature takes this path: the release signature, a release receipt and ``fluid bundle --sign``.

A stand-in ``cosign`` on PATH records each argument list and, for ``sign-blob``, the signing config
as it was while cosign ran (the file is gone afterwards).
"""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

from fluid_build.cli import _release_receipt as receipts
from fluid_build.cli import _signing
from fluid_build.cli._common import CLIError

pytestmark = pytest.mark.unit

_SCRIPT = """#!{python}
import json, os, pathlib, sys
argv = sys.argv[1:]
log = pathlib.Path(os.environ["FAKE_COSIGN_LOG"])
call = {{"argv": argv}}
if argv[0] == "version":
    print(os.environ.get("FAKE_COSIGN_VERSION", "GitVersion:    v3.1.6"))
elif argv[0] == "sign-blob":
    if "--signing-config" in argv:
        config = pathlib.Path(argv[argv.index("--signing-config") + 1])
        call["config_text"] = config.read_text() if config.is_file() else None
    pathlib.Path(argv[argv.index("--bundle") + 1]).write_text("{{}}")
with log.open("a") as handle:
    handle.write(json.dumps(call) + "\\n")
"""


@pytest.fixture
def cosign(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "calls.jsonl"
    script = bin_dir / "cosign"
    script.write_text(_SCRIPT.format(python=sys.executable))
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_COSIGN_LOG", str(log))
    monkeypatch.delenv("FAKE_COSIGN_VERSION", raising=False)

    def calls(verb: str) -> List[Dict[str, Any]]:
        rows = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        return [row for row in rows if row["argv"][0] == verb]

    return {"calls": calls, "dir": tmp_path}


def _blob(folder: Path) -> Path:
    blob = folder / "release.json"
    blob.write_text("{}")
    return blob


def _key(folder: Path) -> str:
    key = folder / "cosign.key"
    key.write_text("key")
    return str(key)


# ── signing ──────────────────────────────────────────────────────────────


def test_a_key_signs_with_a_signing_config_that_names_no_service(cosign: Dict[str, Any]) -> None:
    folder: Path = cosign["dir"]
    _signing.sign_blob(str(_blob(folder)), key_ref=_key(folder))
    (call,) = cosign["calls"]("sign-blob")
    argv = call["argv"]
    assert "--key" in argv and "--tlog-upload=false" not in argv
    config = Path(argv[argv.index("--signing-config") + 1])
    assert json.loads(call["config_text"]) == {
        "mediaType": "application/vnd.dev.sigstore.signingconfig.v0.2+json",
        "rekorTlogConfig": {},
        "tsaConfig": {},
    }
    assert not config.exists(), "the temporary config does not outlive the call"


def test_a_key_on_cosign_2_switches_the_log_off(
    cosign: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_COSIGN_VERSION", "GitVersion:    v2.4.1")
    folder: Path = cosign["dir"]
    _signing.sign_blob(str(_blob(folder)), key_ref=_key(folder))
    (call,) = cosign["calls"]("sign-blob")
    assert "--tlog-upload=false" in call["argv"] and "--signing-config" not in call["argv"]


def test_a_cosign_that_does_not_say_its_version_signs_nothing_with_a_key(
    cosign: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cosign 2 and 3 switch the log off in different ways: a guess could publish."""
    monkeypatch.setenv("FAKE_COSIGN_VERSION", "no version here")
    folder: Path = cosign["dir"]
    with pytest.raises(CLIError) as err:
        _signing.sign_blob(str(_blob(folder)), key_ref=_key(folder))
    assert err.value.event == "signing_cosign_version_unknown" and err.value.exit_code == 2
    assert cosign["calls"]("sign-blob") == []
    _signing.sign_blob(str(_blob(folder)))  # keyless needs no version
    assert len(cosign["calls"]("sign-blob")) == 1


def test_keyless_signing_names_no_config_because_the_public_sigstore_is_the_point(
    cosign: Dict[str, Any],
) -> None:
    _signing.sign_blob(str(_blob(cosign["dir"])))
    (call,) = cosign["calls"]("sign-blob")
    assert "--key" not in call["argv"]
    assert "--signing-config" not in call["argv"] and "--tlog-upload=false" not in call["argv"]
    assert cosign["calls"]("version") == [], "no need to ask the version"


@pytest.mark.parametrize("keyed", [True, False])
def test_a_signing_config_of_your_own_replaces_the_default(
    cosign: Dict[str, Any], keyed: bool
) -> None:
    folder: Path = cosign["dir"]
    mine = folder / "mine.json"
    mine.write_text("{}")
    _signing.sign_blob(
        str(_blob(folder)), key_ref=_key(folder) if keyed else None, signing_config=str(mine)
    )
    (call,) = cosign["calls"]("sign-blob")
    argv = call["argv"]
    assert argv[argv.index("--signing-config") + 1] == str(mine.resolve())
    assert argv.count("--signing-config") == 1 and call["config_text"] == "{}"


def test_a_signing_config_that_is_not_a_file_is_refused_before_cosign_signs(
    cosign: Dict[str, Any],
) -> None:
    folder: Path = cosign["dir"]
    with pytest.raises(CLIError) as err:
        _signing.sign_blob(str(_blob(folder)), signing_config=str(folder / "missing.json"))
    assert err.value.event == "signing_config_not_file" and err.value.exit_code == 2
    assert "missing.json" not in json.dumps(err.value.context)
    assert cosign["calls"]("sign-blob") == []


def test_a_release_receipt_signs_with_a_key_the_same_way(
    cosign: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(receipts, "statement", lambda receipt, data: {})
    receipts._signed("nonprod.json", b"", {}, _key(cosign["dir"]))
    (call,) = cosign["calls"]("sign-blob")
    assert "--signing-config" in call["argv"] and "--key" in call["argv"]
    assert json.loads(call["config_text"])["rekorTlogConfig"] == {}


# ── verifying ────────────────────────────────────────────────────────────


def _verify(folder: Path, **kw: Any) -> Dict[str, Any]:
    blob = _blob(folder)
    bundle = folder / "release.json.sigstore.json"
    bundle.write_text("{}")
    return _signing.verify_blob(str(blob), bundle_path=str(bundle), **kw)


def test_a_key_is_checked_without_asking_any_sigstore_service(cosign: Dict[str, Any]) -> None:
    _verify(cosign["dir"], key_ref=_key(cosign["dir"]))
    (call,) = cosign["calls"]("verify-blob")
    assert "--insecure-ignore-tlog" in call["argv"] and "--trusted-root" not in call["argv"]


def test_a_keyless_check_never_ignores_the_log_and_may_name_a_trusted_root(
    cosign: Dict[str, Any],
) -> None:
    folder: Path = cosign["dir"]
    root = folder / "trusted_root.json"
    root.write_text("{}")
    flags = dict(certificate_identity="ci@example.org", certificate_oidc_issuer="https://i.example")
    _verify(folder, **flags)
    _verify(folder, trusted_root=str(root), **flags)
    plain, with_root = cosign["calls"]("verify-blob")
    assert "--insecure-ignore-tlog" not in plain["argv"] + with_root["argv"]
    assert "--trusted-root" not in plain["argv"]
    assert with_root["argv"][with_root["argv"].index("--trusted-root") + 1] == str(root.resolve())


def test_a_trusted_root_that_is_not_a_file_is_refused(cosign: Dict[str, Any]) -> None:
    folder: Path = cosign["dir"]
    with pytest.raises(CLIError) as err:
        _verify(
            folder,
            certificate_identity="ci@example.org",
            certificate_oidc_issuer="https://i.example",
            trusted_root=str(folder / "none.json"),
        )
    assert err.value.event == "signing_config_not_file"
    assert cosign["calls"]("verify-blob") == []
