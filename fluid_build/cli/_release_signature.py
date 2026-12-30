# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Sign a sealed release, and require that signature before ``fluid apply`` reads anything else.

``release.json`` pins the plan, the bundle and the identity by digest, so ``fluid runs
verify-release`` proves a release is self-consistent. It does not show who made it: anyone who
can write the folder can seal a different release that is just as consistent.

``fluid ship --release-dir DIR --sign`` signs ``release.json`` with cosign into one Sigstore
bundle beside it, ``release.json.sigstore.json`` (keyless, or ``--sign-key`` for a key). One
signature covers the index, and the index pins every other file, so the plan format does not
change. ``fluid apply DIR --require-signed`` verifies that signature for the signer it is given
(``--verify-key``, or an identity and an issuer, each exact or an expression) before the release
is read for anything else. The artifacts are then checked against the signed index by the
verification ``fluid apply`` always makes, so a digest that does not match after a good
signature is still a refusal. Both are off by default: a release without the flags is written and
applied exactly as before.

A signature proves who signed, not which release was meant: an older release of the same signer
verifies too. So ``--require-signed`` also needs ``--expect-release-digest`` (or
``FLUID_EXPECT_RELEASE_DIGEST``), the ``identity_digest`` ``fluid ship`` prints when it seals a
release. :func:`expected_release` reads it before anything of the release, and
:func:`require_expected_release` compares it with the digest the release verification recomputed.
It is compared without ``--require-signed`` too, and where there is no release to compare it with,
the run is refused.

The signature is checked on a private copy of the bytes of ``release.json`` that were read once.
:func:`require_signed_index` then compares that signed content with the file the release
verification hashed, so a ``release.json`` replaced after the check is refused.

Standard library at module scope: cosign runs through ``fluid_build.cli._signing`` as an argument
list, no shell, and ``_signing`` is imported when a signature is made or checked.

What a signature publishes: signing with a key writes to no transparency log (``_signing.sign_blob``
passes a signing config that names no service), and a key check asks no Sigstore service. Keyless
signing uses the public Sigstore, which records the signer's identity and the digest of
``release.json`` for good: ``--signing-config`` (ship) and ``--trusted-root`` (apply) name a Sigstore
of your own. There is no exemption by environment: with ``--require-signed`` set, an unsigned
release is refused for every ``--env``.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence, Tuple

from fluid_build._contract_loader import CLIError

#: The index a release is signed through, and the bundle ``cosign sign-blob`` writes for it.
INDEX_NAME = "release.json"
SIGNATURE_NAME = INDEX_NAME + ".sigstore.json"
#: Bytes of ``release.json`` read (the limit ``fluid apply`` reads it with) and of the bundle (a
#: Sigstore bundle is a few kilobytes).
_MAX_INDEX_BYTES = 1_048_576
_MAX_SIGNATURE_BYTES = 1_048_576
#: ``cosign`` timed out or could not run: the answer is not "no", it is no answer.
_NO_ANSWER = (124, 127)

#: The apply flags that name the signer, with the cosign argument each becomes.
SIGNER_FLAGS = (
    "verify_key",
    "trusted_root",
    "certificate_identity",
    "certificate_oidc_issuer",
    "identity_regexp",
    "oidc_issuer_regexp",
)

#: The flag and the variable that name the release ``fluid apply`` is meant to apply; the flag wins.
PIN_FLAG = "--expect-release-digest"
PIN_VARIABLE = "FLUID_EXPECT_RELEASE_DIGEST"
_RELEASE_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
#: Where the digest comes from. Never the folder that is applied: that one names itself.
_PIN_SOURCE = (
    "Take the digest from the run that sealed the release ('fluid ship --release-dir' prints it) "
    "or from its approval, not from the folder you apply. Nothing was unpacked or applied."
)


class SigningRefused(Exception):
    """``--sign`` could not sign ``release.json``; nothing is published."""


@dataclass(frozen=True)
class Signer:
    """Who must have signed: a cosign key, or a keyless signer's identity and issuer, each exact
    or an expression."""

    key_ref: Optional[str] = None
    certificate_identity: Optional[str] = None
    certificate_oidc_issuer: Optional[str] = None
    identity_regexp: Optional[str] = None
    oidc_issuer_regexp: Optional[str] = None
    #: A Sigstore trusted root (a file) for a Sigstore of your own; ``None``: the public one.
    trusted_root: Optional[str] = None


#: Text that looks like no particular signer: an identity (an email, a workflow URL) and an
#: issuer (a URL). An expression that matches any of them names nobody in particular.
_STRANGERS = (
    "zz-not-a-signer-zz",
    "stranger@example.net",
    "https://stranger.invalid/org/repo/.github/workflows/w.yml@refs/heads/main",
    "https://stranger-issuer.invalid",
)
#: What cosign says when it could not fetch or read the Sigstore trust material it needs, or
#: could not reach a service, as opposed to a signature that does not verify. Matched against the
#: last line of its error only, and only these phrases: a signer's own name, which cosign repeats
#: in a mismatch, must not choose the exit code.
_UNREACHABLE = re.compile(
    r"getting (?:live )?trusted root|failed to create tuf client|tuf refresh failed|"
    r"\bdial tcp\b|no such host|connection refused|connection reset by peer|i/o timeout|"
    r"context deadline exceeded|tls handshake timeout|network is unreachable|proxyconnect tcp",
    re.IGNORECASE,
)


#: Why a signer expression is refused, by the construct, so the message can name it.
_POSIX_CLASS = "posix_class"
_SET_FORM = "set_form"
_NOT_READ = "not_read"
_MATCHES_ANY = "matches_any"

#: The characters Python reserves to double inside a bracket expression (``[a&&b]``).
_RESERVED_DOUBLES = "-&~|"


def _set_construct(expression: str) -> Optional[str]:
    """``_POSIX_CLASS`` or ``_SET_FORM`` when a bracket expression of ``expression`` is read
    differently by Python and Go, else ``None``.

    Go reads ``[[:print:]]`` as any printable character; Python reads the same text as a set of
    a few characters and a literal ``]``, and warns only when the class opens the set, so
    ``[^[:space:]]`` and ``[a[:digit:]]`` pass in silence. The walk follows ``parseClass`` of Go's
    ``regexp/syntax``: a backslash takes the next character, a first ``]`` belongs to the set, a
    ``[:`` at the start of a member with a ``:]`` after it is a class (a name Go does not know is
    an error there, so it is refused too), and a range takes its upper end whole. A set form
    Python reserves is refused too: a ``[`` that opens the set, or a doubled ``-``, ``&``, ``~``
    or ``|`` after a first member (Python warns of these, and may read them as operators later).
    """
    index, size = 0, len(expression)
    last_close = expression.rfind(":]")  # one search, so a long text is not scanned per member
    found: Optional[str] = None
    while index < size:
        char = expression[index]
        index += 2 if char == "\\" else 1
        if char != "[":
            continue
        index, construct = _walk_set(expression, index, last_close)
        if construct == _POSIX_CLASS:
            return construct
        found = found or construct
    return found


def _walk_set(expression: str, index: int, last_close: int) -> Tuple[int, Optional[str]]:
    """Walk the bracket expression whose ``[`` ends just before ``index``: the index after it,
    and the construct found in it (``_POSIX_CLASS`` as soon as one is, else ``_SET_FORM``)."""
    found: Optional[str] = _SET_FORM if expression.startswith("[", index) else None
    if expression.startswith("^", index):
        index += 1
    members = 0
    while index < len(expression) and (expression[index] != "]" or members == 0):
        if expression.startswith("[:", index) and last_close >= index + 2:
            return index, _POSIX_CLASS
        if _reserved_form_at(expression, index, members):
            found = found or _SET_FORM
        members += 1
        index = _skip_member(expression, index)
    return index + 1, found


def _reserved_form_at(expression: str, index: int, members: int) -> bool:
    """Whether the member at ``index`` starts a form Python warns of: a character it reserves
    to double after a first member (``[a&&b]``), or a range whose upper end is ``-``
    (``[a--]``)."""
    char = expression[index]
    doubled = bool(members) and char in _RESERVED_DOUBLES and expression.startswith(char, index + 1)
    return doubled or expression.startswith("--", _skip_set_char(expression, index))


def _skip_member(expression: str, index: int) -> int:
    """The index after the set member (a character or a range) that starts at ``index``.

    Go reads a ``-`` after a class escape (``\\d-``) as a member, not a range."""
    escape_class = expression.startswith("\\", index) and expression[index + 1 : index + 2] in (
        tuple("dDsSwWpP")
    )
    index = _skip_set_char(expression, index)
    if (
        not escape_class
        and expression.startswith("-", index)
        and not expression.startswith("-]", index)
    ):
        index = _skip_set_char(expression, index + 1)
    return index


def _skip_set_char(expression: str, index: int) -> int:
    return index + (2 if expression.startswith("\\", index) else 1)


def _refusal_reason(expression: str) -> Optional[str]:
    """Why ``expression`` names no signer in particular, or ``None`` when it names one.

    It matches a stranger, or it is not one Python reads (cosign reads Go's syntax, which
    differs a little: a form only Go reads such as ``\\pL``, ``\\Q..\\E``, ``(?U)`` or ``\\z``
    is refused rather than guessed at), or a bracket expression is one Python and Go read as
    different sets (see :func:`_set_construct`). Python is the wider reading of ``$`` (it also
    matches before a final newline), ``\\d``, ``\\w`` and ``{,n}``, so those stay on the safe side.
    """
    construct = _set_construct(expression)
    if construct is not None:
        return construct
    try:
        pattern = re.compile(expression)
    except (re.error, OverflowError, RecursionError):
        return _NOT_READ
    if any(pattern.search(stranger) for stranger in _STRANGERS):
        return _MATCHES_ANY
    return None


def _matches_anyone(expression: str) -> bool:
    """Whether ``expression`` names no signer in particular (see :func:`_refusal_reason`)."""
    return _refusal_reason(expression) is not None


_REFUSAL_TEXT = {
    _POSIX_CLASS: (
        "uses a POSIX character class such as [[:alpha:]], which Python and Go read "
        "differently, so it names no signer: write the range, for example [A-Za-z]"
    ),
    _SET_FORM: (
        "uses a bracket form Python and Go may read differently ([a&&b], [a||b], [a~~b], "
        "[a--b], or a [ that opens a set), so it names no signer: escape the character or "
        "write the members out"
    ),
    _NOT_READ: (
        "is not an expression Python and Go both read (a form only Go reads, such as \\pL, "
        "\\Q..\\E, (?U) or \\z, or one Python cannot compile), so it names no signer: use "
        "plain syntax and anchor it with ^ and $ around the signer's name"
    ),
    _MATCHES_ANY: (
        "matches any text, so it names no signer: anchor it with ^ and $ around the "
        "signer's name"
    ),
}


def _last_line(text: str) -> str:
    lines = [line for line in text.splitlines() if line.strip()]
    return lines[-1] if lines else ""


def signer_flags_given(args: Any) -> bool:
    """Whether ``--require-signed``, or a flag that names its signer, is on the command line."""
    return bool(getattr(args, "require_signed", False)) or any(
        getattr(args, name, None) is not None for name in SIGNER_FLAGS
    )


def _signer_refused(why: str) -> CLIError:
    return CLIError(2, "apply_require_signed_signer", {"error": why})


def _refuse_unreadable_expressions(given: Mapping[str, Any]) -> None:
    """Refuse a signer expression that names no signer in particular, naming the construct."""
    for expression in ("identity_regexp", "oidc_issuer_regexp"):
        reason = None if given[expression] is None else _refusal_reason(str(given[expression]))
        if reason is not None:
            raise _signer_refused(f"--{expression.replace('_', '-')} {_REFUSAL_TEXT[reason]}")


def signer_from_args(args: Any) -> Optional[Signer]:
    """The signer ``--require-signed`` names, or ``None`` when the check is off.

    A keyless signer is named by its identity and its issuer, never by one of them: any Sigstore
    user can get a certificate for their own identity, so a check that names no issuer proves
    nothing. An empty value (an unset CI variable) names nothing either. A key and a keyless
    signer together are ambiguous. None of the messages repeats a value, which may be a path.

    Raises:
        CLIError: (exit 2, ``apply_require_signed_signer``) the flags do not name one signer.
    """
    given = {name: getattr(args, name, None) for name in SIGNER_FLAGS}
    if not getattr(args, "require_signed", False):
        if any(value is not None for value in given.values()):
            raise _signer_refused(
                "--verify-key, --certificate-identity, --certificate-oidc-issuer, "
                "--identity-regexp and --oidc-issuer-regexp name the signer of --require-signed: "
                "add --require-signed"
            )
        return None
    blank = [name for name, value in given.items() if value is not None and not str(value).strip()]
    if blank:
        raise _signer_refused(
            f"--{blank[0].replace('_', '-')} is empty, so it names no signer (an unset variable?)"
        )
    keyless = {
        name: value for name, value in given.items() if name not in ("verify_key", "trusted_root")
    }
    root = given["trusted_root"]
    if root is not None and not Path(str(root)).is_file():
        raise _signer_refused("--trusted-root is not a file")
    root = None if root is None else str(Path(str(root)).resolve())
    if given["verify_key"] is not None:
        if any(value is not None for value in keyless.values()):
            raise _signer_refused(
                "--require-signed takes --verify-key or a keyless signer's identity and issuer, "
                "not both"
            )
        return Signer(key_ref=given["verify_key"], trusted_root=root)
    for exact, expression, what in (
        ("certificate_identity", "identity_regexp", "identity"),
        ("certificate_oidc_issuer", "oidc_issuer_regexp", "issuer"),
    ):
        if given[exact] is not None and given[expression] is not None:
            raise _signer_refused(f"name the signer's {what} once: exactly or as an expression")
        if given[exact] is None and given[expression] is None:
            raise _signer_refused(
                "--require-signed needs the signer: --verify-key, or the identity "
                "(--certificate-identity or --identity-regexp) and the issuer "
                "(--certificate-oidc-issuer or --oidc-issuer-regexp)"
            )
    _refuse_unreadable_expressions(given)
    return Signer(trusted_root=root, **keyless)


# ---------------------------------------------------------------------------
# Signing: fluid ship --sign
# ---------------------------------------------------------------------------


def sign_release(
    index: Path, key_ref: Optional[str] = None, signing_config: Optional[str] = None
) -> Path:
    """Sign ``index`` (a ``release.json``) with cosign into the bundle beside it; its path.
    Signing with a key publishes nothing and keyless signing publishes to the public Sigstore,
    unless ``signing_config`` names another one (``_signing.sign_blob``).

    Raises:
        SigningRefused: cosign could not sign, or wrote no bundle where it was asked to. The
            message names the file and never the key.
    """
    from fluid_build.cli import _signing, _signing_notice

    why = f"cosign could not sign {INDEX_NAME}, so no release was published"
    try:
        result = _signing.sign_blob(str(index), key_ref=key_ref, signing_config=signing_config)
    except CLIError:
        raise SigningRefused(why) from None
    bundle = index.with_name(SIGNATURE_NAME)
    if result.get("exit_code") != 0 or not _regular(bundle):
        left = ""
        if _signing_notice.may_have_signed(result):
            left = _signing_notice.left_behind(
                key_ref, INDEX_NAME, signing_config=signing_config, certain=False
            )
        raise SigningRefused(f"{why}; {left}" if left else why)
    return bundle


def _regular(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_size > 0


# ---------------------------------------------------------------------------
# Checking: fluid apply --require-signed
# ---------------------------------------------------------------------------


def _refusal(exit_code: int, event: str, release: Path, why: str, hint: str) -> CLIError:
    return CLIError(
        exit_code,
        event,
        {"release": str(release), "file": INDEX_NAME, "error": why, "hint": hint},
    )


def verify_signed_index(release: Path, signer: Signer) -> str:
    """Verify the signature of ``release/release.json`` for ``signer``; the sha256 (hex) of the
    bytes that were signed.

    ``release.json`` and its bundle are each read once, and cosign checks a private copy of
    those bytes, so what it verified is what the caller hashes.

    Raises:
        CLIError: ``apply_release_unsigned`` (exit 1: no readable signature file),
            ``apply_release_signature_invalid`` (exit 1: it does not verify for the signer) or
            ``apply_release_signature_undecided`` (exit 2: cosign is missing, timed out or
            cannot read the signer's key).
    """
    from fluid_build.cli import _apply_release, _signing

    if not _signing.cosign_available():
        raise _refusal(
            2,
            "apply_release_signature_undecided",
            release,
            "--require-signed needs cosign on PATH",
            "Install cosign (https://docs.sigstore.dev), or apply without --require-signed.",
        )
    # The readers of the release itself: a regular file, opened without following a link.
    read, not_intact = _apply_release._read_regular, _apply_release._not_intact
    try:
        index = read(release / INDEX_NAME, _MAX_INDEX_BYTES)
    except OSError:
        raise not_intact(release, f"{INDEX_NAME} cannot be read") from None
    try:
        bundle = read(release / SIGNATURE_NAME, _MAX_SIGNATURE_BYTES)
    except OSError:
        raise _refusal(
            1,
            "apply_release_unsigned",
            release,
            f"{SIGNATURE_NAME} is missing, is not a regular file or is too large to be a "
            f"signature of {INDEX_NAME}",
            "Seal the release with 'fluid ship --release-dir DIR --sign', or apply without "
            "--require-signed. Nothing was unpacked or applied.",
        ) from None
    with tempfile.TemporaryDirectory(prefix="fluid-release-signature-") as scratch:
        blob, signature = Path(scratch) / INDEX_NAME, Path(scratch) / SIGNATURE_NAME
        for path, data in ((blob, index), (signature, bundle)):
            path.write_bytes(data)
        try:
            result = _signing.verify_blob(
                str(blob),
                bundle_path=str(signature),
                key_ref=signer.key_ref,
                certificate_identity=signer.certificate_identity,
                certificate_oidc_issuer=signer.certificate_oidc_issuer,
                identity_regexp=signer.identity_regexp,
                oidc_issuer_regexp=signer.oidc_issuer_regexp,
                trusted_root=signer.trusted_root,
            )
        except CLIError as exc:
            raise _refusal(
                2,
                "apply_release_signature_undecided",
                release,
                f"--require-signed: cosign was not run ({exc.event})",
                "Check the signer flags. Nothing was unpacked or applied.",
            ) from None
    code = result.get("exit_code")
    # cosign exits 1 both for a signature that does not verify and for trust material it could
    # not fetch: the second is no answer. Its own words are matched here and never shown.
    unreachable = code == 1 and _UNREACHABLE.search(
        _last_line(str(result.get("stderr_tail") or ""))
    )
    if code in _NO_ANSWER or unreachable:
        raise _refusal(
            2,
            "apply_release_signature_undecided",
            release,
            f"cosign did not answer for the signature of {INDEX_NAME}",
            "Check that cosign runs and can reach the Sigstore services (or name a Sigstore of "
            "your own with --trusted-root), then run again. Nothing was unpacked or applied.",
        )
    if code != 0:
        raise _refusal(
            1,
            "apply_release_signature_invalid",
            release,
            f"the signature of {INDEX_NAME} does not verify for the signer named",
            f"Run 'cosign verify-blob' on {INDEX_NAME} with {SIGNATURE_NAME} for cosign's own "
            "reason (the file changed, another signer signed it, or another cosign major "
            "wrote the bundle). Nothing was unpacked or applied.",
        )
    return hashlib.sha256(index).hexdigest()


def require_signed_index(release: Path, objects: Sequence[Mapping[str, Any]], signed: str) -> None:
    """``release.json`` as the release verification hashed it is the one whose signature was
    checked.

    Raises:
        CLIError: ``apply_release_signature_changed`` (exit 1) when it is not: the file was
            replaced between the two reads.
    """
    hashed = {str(o.get("path")): o.get("sha256") for o in objects}
    if hashed.get(INDEX_NAME) != signed:
        raise _refusal(
            1,
            "apply_release_signature_changed",
            release,
            f"{INDEX_NAME} is not the file whose signature was checked: it changed afterwards",
            "Nothing was unpacked or applied. Run again on a release nobody is writing to.",
        )


# ---------------------------------------------------------------------------
# The release that is meant: fluid apply --expect-release-digest
# ---------------------------------------------------------------------------


def _pin_given(args: Any) -> Tuple[Optional[str], str]:
    """The expected digest as it was given, and the flag or the variable that gave it. An empty
    value counts as given: it is a variable nobody filled, not a decision to check nothing."""
    typed: Optional[str] = getattr(args, "expect_release_digest", None)
    return (os.environ.get(PIN_VARIABLE), PIN_VARIABLE) if typed is None else (typed, PIN_FLAG)


def expected_release(args: Any) -> Optional[str]:
    """The digest of the release this run is meant to apply, or ``None`` when none is named.

    Raises:
        CLIError: (exit 2, ``apply_expect_release_digest``) ``--require-signed`` is given without
            one, or the value is no digest. The message names where the value came from and does
            not repeat it.
    """
    value, source = _pin_given(args)
    if value is None:
        if not getattr(args, "require_signed", False):
            return None
        why = (
            f"--require-signed needs {PIN_FLAG} (or {PIN_VARIABLE}): a signature proves who "
            "signed a release, not that it is the one you mean"
        )
    elif _RELEASE_DIGEST.fullmatch(value):
        return value
    elif not value.strip():
        why = f"{source} is empty, so it names no release (an unset variable?)"
    else:
        why = f"{source} is not a release digest: sha256: and 64 lowercase hex digits"
    raise CLIError(2, "apply_expect_release_digest", {"error": why, "hint": _PIN_SOURCE})


def refuse_pin_without_release(args: Any) -> None:
    """An expected digest where there is no sealed release to compare it with is refused, not
    ignored: the run would apply something nobody compared.

    Raises:
        CLIError: (exit 2, ``apply_expect_release_digest_input``) naming the flag or the variable.
    """
    value, source = _pin_given(args)
    if value is None:
        return
    raise CLIError(
        2,
        "apply_expect_release_digest_input",
        {
            "error": f"{source} names the sealed release to apply, and this input is not one",
            "hint": "Apply the release folder 'fluid ship --release-dir DIR' wrote, or run "
            f"without {source}. Nothing was applied.",
        },
    )


def require_expected_release(release: Path, found: Optional[str], expected: Optional[str]) -> None:
    """``found``, the digest the release verification recomputed, is the ``expected`` one.

    Raises:
        CLIError: ``apply_release_unexpected`` (exit 1) when it is not.
    """
    if expected is None or found == expected:
        return
    # The digest that was found is left out on purpose: printed here, it would be copied into the
    # flag to make the error go away, and the check would then accept the wrong release.
    raise _refusal(
        1,
        "apply_release_unexpected",
        release,
        "this is not the release that was expected: its digest is another one",
        _PIN_SOURCE,
    )


__all__ = [
    "INDEX_NAME",
    "PIN_FLAG",
    "PIN_VARIABLE",
    "SIGNATURE_NAME",
    "SIGNER_FLAGS",
    "Signer",
    "SigningRefused",
    "expected_release",
    "refuse_pin_without_release",
    "require_expected_release",
    "require_signed_index",
    "sign_release",
    "signer_flags_given",
    "signer_from_args",
    "verify_signed_index",
]
