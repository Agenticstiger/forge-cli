# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid apply RELEASE_DIR --expect-release-digest``: apply only the release that was meant.

A signature proves who signed a release, not which one the run means: an older release of the same
signer verifies too. The pin names the release by the ``identity_digest`` that ``fluid ship``
prints. ``--require-signed`` needs it, and without ``--require-signed`` it is checked as well. It
is given by the flag or by ``FLUID_EXPECT_RELEASE_DIGEST``, and it is never ignored: where there
is no sealed release to compare, the run is refused.

The stand-in for cosign is the one of ``test_apply_release_signature.py``.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

from fluid_build.cli import build_parser
from fluid_build.cli._common import CLIError
from fluid_build.cli.apply import run as apply_run
from tests.cli._release_tars import seal
from tests.cli.test_apply_release_signature import (  # noqa: F401 - fixtures
    _BY_CI,
    LOG,
    _clean_env,
    _contract,
    _nothing_written,
    _sign,
    cosign,
    rel,
    work,
)

pytestmark = pytest.mark.unit

FLAG = "--expect-release-digest"
VARIABLE = "FLUID_EXPECT_RELEASE_DIGEST"
OTHER = "sha256:" + "0" * 64
_SIGNED = ["--require-signed", *_BY_CI]
#: Values that name no release: an unset variable, a digest cut short, another spelling.
_NO_DIGEST = {
    "empty": "",
    "blank": "  ",
    "no-algorithm": "0" * 64,
    "short": "sha256:" + "0" * 63,
    "long": "sha256:" + "0" * 65,
    "upper-case": "sha256:" + "A" * 64,
    "not-hex": "sha256:" + "g" * 64,
    "other-algorithm": "sha512:" + "0" * 64,
    "newline": OTHER + "\n",
}


def _digest_of(release: Path) -> str:
    index: Dict[str, str] = json.loads((release / "release.json").read_bytes())
    return index["identity_digest"]


def _apply(target: Path, *extra: str, dry_run: bool = True) -> int:
    flags = ["--dry-run"] if dry_run else []
    args = build_parser().parse_args(
        ["apply", str(target), "--env", "dev", "--yes", *flags, *extra]
    )
    return apply_run(args, LOG)


def _refused(target: Path, *extra: str, dry_run: bool = True) -> CLIError:
    with pytest.raises(CLIError) as err:
        _apply(target, *extra, dry_run=dry_run)
    return err.value


def _text(err: CLIError) -> str:
    return json.dumps(err.context, default=str) + str(err)


@pytest.fixture
def two(tmp_path: Path, rel: Path) -> Tuple[Path, Path]:  # noqa: F811 - the fixture
    """An older and a newer release, each sealed and signed by the same signer."""
    newer = tmp_path / "newer"
    seal(newer, _contract("Loans, second edition"))
    _sign(rel)
    _sign(newer)
    assert _digest_of(rel) != _digest_of(newer)
    return rel, newer


# ── the release that was meant, and another one the same signer signed ─────


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry-run", "apply"])
def test_another_release_of_the_same_signer_is_refused_and_nothing_is_written(
    work: Path, two: Tuple[Path, Path], cosign: Dict[str, Any], dry_run: bool  # noqa: F811
) -> None:
    older, newer = two
    err = _refused(older, *_SIGNED, FLAG, _digest_of(newer), dry_run=dry_run)
    assert err.event == "apply_release_unexpected" and err.exit_code == 1
    assert len(cosign["calls"]) == 1, "its signature is good: the pin is what refuses it"
    assert _nothing_written(work)


def test_the_release_that_is_named_is_accepted(
    work: Path, two: Tuple[Path, Path], cosign: Dict[str, Any]  # noqa: F811
) -> None:
    _older, newer = two
    assert _apply(newer, *_SIGNED, FLAG, _digest_of(newer)) == 0
    assert len(cosign["calls"]) == 1


def test_the_refusal_says_what_to_do_and_prints_neither_digest(
    work: Path, two: Tuple[Path, Path], cosign: Dict[str, Any]  # noqa: F811
) -> None:
    older, newer = two
    text = _text(_refused(older, *_SIGNED, FLAG, _digest_of(newer)))
    assert "is not the release" in text and "fluid ship" in text
    assert "not from the folder you apply" in text and "Nothing was unpacked or applied" in text
    for release in two:
        assert _digest_of(release) not in text
        assert _digest_of(release).split(":")[1][:12] not in text


def test_the_pin_is_compared_before_the_environment(
    work: Path, two: Tuple[Path, Path], cosign: Dict[str, Any]  # noqa: F811
) -> None:
    older, newer = two
    assert _refused(older, FLAG, _digest_of(newer), "--env", "prod").event == (
        "apply_release_unexpected"
    )


def test_a_release_that_states_the_expected_digest_without_having_it_is_refused(
    work: Path, two: Tuple[Path, Path]  # noqa: F811
) -> None:
    """The digest is recomputed from what the release holds, not read from what it says."""
    older, newer = two
    index = json.loads((older / "release.json").read_text())
    index["identity_digest"] = _digest_of(newer)
    (older / "release.json").write_text(json.dumps(index))
    assert _refused(older, FLAG, _digest_of(newer)).event == "apply_release_not_intact"
    assert _nothing_written(work)


# ── --require-signed needs a digest, and a digest is one value ─────────────


def test_require_signed_without_a_digest_is_a_usage_error_before_anything_is_read(
    work: Path, two: Tuple[Path, Path], cosign: Dict[str, Any]  # noqa: F811
) -> None:
    err = _refused(two[1], *_SIGNED)
    assert (err.event, err.exit_code) == ("apply_expect_release_digest", 2)
    for name in (FLAG, VARIABLE):
        assert name in _text(err)
    assert not cosign["calls"], "refused before the signature is read"
    assert _nothing_written(work)


@pytest.mark.parametrize("signed", [True, False], ids=["signed", "unsigned"])
@pytest.mark.parametrize("by_flag", [True, False], ids=["flag", "variable"])
@pytest.mark.parametrize("value", list(_NO_DIGEST.values()), ids=list(_NO_DIGEST))
def test_a_value_that_is_no_digest_is_a_usage_error_that_names_where_it_came_from(
    work: Path,  # noqa: F811
    two: Tuple[Path, Path],
    cosign: Dict[str, Any],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    value: str,
    by_flag: bool,
    signed: bool,
) -> None:
    flags: List[str] = list(_SIGNED) if signed else []
    if by_flag:
        flags += [f"{FLAG}={value}"]
    else:
        monkeypatch.setenv(VARIABLE, value)
        if VARIABLE not in os.environ:
            pytest.skip("this system keeps no empty variable")
    err = _refused(two[1], *flags)
    assert err.event == "apply_expect_release_digest" and err.exit_code == 2
    assert (FLAG if by_flag else VARIABLE) in str(err.context["error"])
    assert not value.strip() or value.strip() not in _text(err)
    assert cosign["calls"] == [] and _nothing_written(work)


# ── the variable ───────────────────────────────────────────────────────────


def test_the_variable_names_the_release_and_the_flag_wins(
    work: Path,  # noqa: F811
    two: Tuple[Path, Path],
    cosign: Dict[str, Any],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    older, newer = two
    monkeypatch.setenv(VARIABLE, _digest_of(newer))
    assert _apply(newer, *_SIGNED) == 0
    assert _refused(older, *_SIGNED).event == "apply_release_unexpected"
    assert _apply(older, *_SIGNED, FLAG, _digest_of(older)) == 0


# ── without --require-signed it is checked too, and never ignored ──────────


@pytest.mark.parametrize("by_flag", [True, False], ids=["flag", "variable"])
def test_without_require_signed_the_pin_is_checked_and_cosign_is_not_asked(
    work: Path,  # noqa: F811
    two: Tuple[Path, Path],
    cosign: Dict[str, Any],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    by_flag: bool,
) -> None:
    older, newer = two
    flags = [FLAG, _digest_of(newer)] if by_flag else []
    if not by_flag:
        monkeypatch.setenv(VARIABLE, _digest_of(newer))
    assert _apply(newer, *flags) == 0
    err = _refused(older, *flags)
    assert err.event == "apply_release_unexpected" and err.exit_code == 1
    assert cosign["calls"] == [] and _nothing_written(work)


@pytest.mark.parametrize("by_flag", [True, False], ids=["flag", "variable"])
@pytest.mark.parametrize("kind", ["contract", "plan", "bundle", "folder"])
def test_where_there_is_no_release_the_pin_is_refused_not_ignored(
    tmp_path: Path,
    work: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    by_flag: bool,
) -> None:
    target = tmp_path / {"contract": "contract.fluid.yaml", "plan": "plan.json"}.get(kind, kind)
    if kind == "folder":
        target.mkdir()
    else:
        target.write_text("{}")
    flags = [FLAG, OTHER] if by_flag else []
    if not by_flag:
        monkeypatch.setenv(VARIABLE, OTHER)
    err = _refused(target, *flags)
    assert err.event == "apply_expect_release_digest_input" and err.exit_code == 2
    error = str(err.context["error"])
    assert (FLAG if by_flag else VARIABLE) in error
    assert (VARIABLE if by_flag else FLAG) not in error
    assert _nothing_written(work)


def test_without_a_pin_nothing_changes(work: Path, two: Tuple[Path, Path]) -> None:  # noqa: F811
    for release in two:
        assert _apply(release) == 0
