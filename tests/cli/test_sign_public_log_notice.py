# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What ``--sign`` says about the public transparency log.

Keyless signing records an entry in the public Sigstore log; signing with a key publishes
nothing. ``fluid runs receipt record --sign``, ``fluid runs deploy --sign`` and
``fluid ship --sign`` say so in their help, and each prints one line after a signed write (ship's
is tested in ``test_ship_release.py``). cosign runs through a fake: no network and no real signing.
"""

from __future__ import annotations

import argparse
import json
import logging
import re
from pathlib import Path
from typing import Any, Callable, Dict, List

import pytest

from fluid_build.cli import _release_deploy as deploys
from fluid_build.cli import _release_receipt as receipts
from fluid_build.cli import ship
from tests.cli._release_fixtures import sealed
from tests.cli.test_release_deploy import _parse
from tests.cli.test_release_receipt import _report, _run

LOG = "public Sigstore transparency log"
KEY = "awskms:///alias/receipts"


class _Cosign:
    """cosign as the receipt code calls it: it signs by writing a bundle, and keeps each key."""

    def __init__(self) -> None:
        self.keys: List[Any] = []

    def __call__(self, path: str, *, key_ref: Any = None) -> Dict[str, Any]:
        self.keys.append(key_ref)
        bundle = Path(f"{path}.sigstore.json")
        bundle.write_bytes(b"bundle")
        return {"exit_code": 0, "bundle_path": str(bundle)}


@pytest.fixture
def key_refs(monkeypatch: pytest.MonkeyPatch) -> List[Any]:
    """cosign on PATH; the key reference of each signing call."""
    from fluid_build.cli import _signing

    cosign = _Cosign()
    monkeypatch.setattr(_signing, "cosign_available", lambda: True)
    monkeypatch.setattr(_signing, "sign_blob", cosign)
    return cosign.keys


@pytest.fixture
def record(tmp_path: Path) -> List[str]:
    """The arguments of ``runs receipt record`` for a sealed release and its passing report."""
    sealed(tmp_path / "nonprod", environment="nonprod")
    report = _report(tmp_path / "verify.json", tmp_path / "nonprod")
    return ["record", str(tmp_path / "nonprod"), "--report", str(report)]


def _said(capsys: pytest.CaptureFixture[str]) -> str:
    return " ".join(capsys.readouterr().out.split())


@pytest.mark.parametrize(
    "parse",
    [lambda capsys: _run(capsys, "record", "--help"), lambda capsys: _parse("--help")],
    ids=["receipt-record", "deploy"],
)
def test_the_help_of_sign_says_what_goes_to_the_public_log(
    capsys: pytest.CaptureFixture[str], parse: Callable[[Any], Any]
) -> None:
    with pytest.raises(SystemExit):
        parse(capsys)
    said = _said(capsys)
    wanted = ("public Sigstore log", "--sign-key publishes nothing")
    assert [part for part in wanted if part not in said] == []


def test_the_help_of_ship_sign_names_the_signing_config(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """With ``--signing-config`` the entry goes to the services that file names, so ship does
    not claim that ``--sign-key`` alone decides."""
    parser = argparse.ArgumentParser()
    ship._add_signing_options(parser.add_argument_group("signing"))
    text = " ".join(parser.format_help().split())
    assert "public Sigstore log" in text
    assert "--sign-key with no --signing-config publishes nothing" in text


def test_a_keyless_receipt_says_what_the_public_log_now_holds(
    capsys: pytest.CaptureFixture[str], key_refs: List[Any], record: List[str]
) -> None:
    code, out = _run(capsys, *record, "--sign")
    assert code == 0 and out.startswith("Receipt PASSED: ")
    notice = " ".join(next(line for line in out.splitlines() if LOG in line).split())
    for part in ("SHA-256", "signature", "certificate", "identity", "OIDC issuer"):
        assert part in notice
    assert "never received the statement itself" in notice and key_refs == [None]
    # What the other public service gets: the token, and the certificate for its own log.
    assert "Fulcio" in notice and "identity token" in notice
    assert "certificate-transparency log" in notice


def test_a_receipt_signed_with_a_key_says_nothing_was_published(
    capsys: pytest.CaptureFixture[str], key_refs: List[Any], record: List[str]
) -> None:
    code, out = _run(capsys, *record, "--sign", "--sign-key", KEY)
    assert code == 0 and LOG not in out and key_refs == [KEY]
    assert any("nothing was published" in line for line in out.splitlines())


def test_an_unsigned_receipt_prints_no_notice(
    capsys: pytest.CaptureFixture[str], record: List[str]
) -> None:
    code, out = _run(capsys, *record)
    assert code == 0 and "transparency" not in out and "published" not in out


def test_the_json_of_a_signed_receipt_is_unchanged(
    capsys: pytest.CaptureFixture[str], key_refs: List[Any], record: List[str]
) -> None:
    code, out = _run(capsys, *record, "--sign", "--json")
    assert code == 0 and set(json.loads(out)) == {"uri", "written", "receipt"}
    assert "transparency" not in out


class _Deploy:
    """A stand-in for ``deploy_release`` that reports the receipt it is given."""

    def __init__(self, receipt: Any) -> None:
        self.receipt = receipt

    def __call__(self, source: str, **kwargs: Any) -> deploys.Deployed:
        return deploys.Deployed(
            source=source,
            environment=kwargs["environment"],
            exit_code=deploys.PASS,
            reason="every target is current",
            receipt=self.receipt,
        )


def _deployed(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, receipt: Any, *argv: str
) -> Any:
    monkeypatch.setattr(deploys, "deploy_release", _Deploy(receipt))
    args = _parse("rel", "--env", "prod", *argv)
    code = args.func(args, logging.getLogger("test"))
    return code, capsys.readouterr().out


def test_a_keyless_deploy_receipt_says_what_the_public_log_now_holds(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    code, out = _deployed(capsys, monkeypatch, "s3://acme-releases/d.json", "--sign")
    assert code == 0 and "receipt  s3://acme-releases/d.json" in out
    assert LOG in out and "SHA-256" in out and "identity" in out


def test_a_deploy_receipt_signed_with_a_key_says_nothing_was_published(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    done = _deployed(capsys, monkeypatch, "s3://acme-releases/d.json", "--sign", "--sign-key", KEY)
    assert done[0] == 0 and LOG not in done[1] and "nothing was published" in done[1]


@pytest.mark.parametrize("receipt, argv", [("s3://acme-releases/d.json", ()), (None, ("--sign",))])
def test_a_deploy_without_a_signed_receipt_prints_no_notice(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    receipt: Any,
    argv: Any,
) -> None:
    code, out = _deployed(capsys, monkeypatch, receipt, *argv)
    assert code == 0 and "transparency" not in out and "published" not in out


def test_the_json_of_a_signed_deploy_is_unchanged(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    code, out = _deployed(capsys, monkeypatch, "s3://acme-releases/d.json", "--sign", "--json")
    assert code == 0 and "transparency" not in out
    assert set(json.loads(out)) == set(deploys.Deployed("s", "e", 0, "r").as_dict())


# --- a signature whose record is not stored -------------------------------------------------------

HOLDS = "now holds an entry"
MAY = "may hold an entry"


def _failing_write(
    monkeypatch: pytest.MonkeyPatch, at: int, *, stores: bool = False, fails: Any = None
) -> List[str]:
    """The disk store's write number ``at`` (from 0) fails, before it stores the file or after
    (``stores``: its answer was lost). The names it was given."""
    names: List[str] = []
    real = receipts._DirStore.write_once

    def write_once(self: Any, name: str, data: bytes) -> None:
        names.append(name)
        failing = len(names) == at + 1
        if not failing or stores:
            real(self, name, data)
        if failing:
            raise fails or receipts.ReceiptError(
                f"{name} cannot be written (OSError)", receipts.UNDECIDED
            )

    monkeypatch.setattr(receipts._DirStore, "write_once", write_once)
    return names


@pytest.mark.parametrize("stores", [False, True], ids=["not stored", "stored, answer lost"])
@pytest.mark.parametrize(
    ("fails", "code"), [(None, 2), (KeyboardInterrupt(), 130)], ids=["error", "ctrl-c"]
)
@pytest.mark.parametrize("at", [0, 1, 2, 3])
def test_a_write_that_fails_after_keyless_signing_names_the_log_entry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    key_refs: List[Any],
    record: List[str],
    at: int,
    stores: bool,
    fails: Any,
    code: int,
) -> None:
    names = _failing_write(monkeypatch, at, stores=stores, fails=fails)

    got, out = _run(capsys, *record, "--sign")

    said = caplog.text + out
    assert got == code and key_refs == [None]
    assert ("interrupted" if fails else "cannot be written (OSError)") in said
    assert said.count("cannot be removed") == 1 and LOG in said and HOLDS in said
    listed = re.search(
        r"\bStored: (.+?)\. Perhaps stored: (.+?)\. Not stored: (.+?)\. The receipt", said
    )
    assert listed is not None
    stored, perhaps, missing = (set(part.split(", ")) for part in listed.groups())
    there = {path.name for path in (tmp_path / "receipts").rglob("*") if path.is_file()}
    # What is said to be stored is there, what is said not to be is not, and only the file whose
    # write failed is left open.
    assert perhaps == {names[at]} and there == set(names[:at]) | ({names[at]} if stores else set())
    assert stored == (set(names[:at]) or {"nothing"})
    assert len(missing) == max(3 - at, 1) and not missing & there
    assert (missing == {"nothing else"}) is (at == 3)


@pytest.mark.parametrize("flags", [(), ("--sign-key", KEY)], ids=["keyless", "key"])
def test_ctrl_c_while_cosign_signs(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    record: List[str],
    flags: Any,
) -> None:
    from fluid_build.cli import _signing

    def stopped(path: str, *, key_ref: Any = None) -> Dict[str, Any]:
        raise KeyboardInterrupt

    monkeypatch.setattr(_signing, "cosign_available", lambda: True)
    monkeypatch.setattr(_signing, "sign_blob", stopped)
    if flags:  # nothing was published, so it ends as any Ctrl-C does
        with pytest.raises(KeyboardInterrupt):
            _run(capsys, *record, "--sign", *flags)
        return
    code, out = _run(capsys, *record, "--sign")
    said = caplog.text + out
    assert code == 130 and MAY in said and "nothing was written" in said


def test_a_write_that_fails_after_signing_with_a_key_says_what_it_said(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    key_refs: List[Any],
    record: List[str],
) -> None:
    _failing_write(monkeypatch, 1)
    code, out = _run(capsys, *record, "--sign", "--sign-key", KEY)
    said = caplog.text + out
    assert code == 2 and key_refs == [KEY] and "cannot be written (OSError)" in said
    assert "Sigstore" not in said and "Stored:" not in said


@pytest.mark.parametrize(
    ("result", "flags", "may"),
    [
        ({"exit_code": 0, "bundle_path": "/nowhere/b.json"}, (), True),
        ({"exit_code": 124, "stderr_tail": "timeout after 300s"}, (), True),
        ({"exit_code": -9}, (), True),
        ({"exit_code": 137}, (), True),
        ({"exit_code": 1, "stderr_tail": "tlog entry created with index: 7\nno space"}, (), True),
        ({"exit_code": 1, "stderr_tail": "no identity token"}, (), False),
        ({"exit_code": 127}, (), False),
        ({"exit_code": 0, "bundle_path": "/nowhere/b.json"}, ("--sign-key", KEY), False),
    ],
    ids=[
        "no bundle",
        "a timeout",
        "killed",
        "killed in a shell",
        "failed after its entry",
        "refused",
        "not started",
        "no bundle with a key",
    ],
)
def test_cosign_that_may_have_signed_says_that_an_entry_may_exist(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    record: List[str],
    result: Dict[str, Any],
    flags: Any,
    may: bool,
) -> None:
    from fluid_build.cli import _signing

    monkeypatch.setattr(_signing, "cosign_available", lambda: True)
    monkeypatch.setattr(_signing, "sign_blob", lambda path, *, key_ref=None: result)

    code, out = _run(capsys, *record, "--sign", *flags)

    said = caplog.text + out
    assert code == 2 and "nothing was written" in said
    assert (MAY in said) is may and HOLDS not in said
