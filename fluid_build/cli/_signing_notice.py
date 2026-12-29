# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What ``--sign`` publishes, in words: the help of the commands that sign and the line printed
after a signed write, so ``fluid ship``, ``fluid runs receipt record`` and ``fluid runs deploy``
say the same thing.

Keyless signing uses two public Sigstore services. Fulcio, the certificate authority, receives the
signer's OIDC identity token and appends each certificate it issues to its own public
certificate-transparency log (docs.sigstore.dev/certificate_authority/certificate-issuing-overview).
The transparency log (Rekor) keeps an entry that cannot be removed. The entry holds the SHA-256 of the signed file, the signature and the
certificate, whose subject is the signer's identity (an email address, or a workload identity
such as a CI job) and which carries the OIDC issuer and, for a CI job, the repository, workflow,
branch and commit. The file itself is never sent. Signing with a key publishes nothing
(``_signing.sign_blob`` gives cosign a signing config that names no service), unless
``--signing-config`` names one: ``fluid ship`` takes that flag, and the receipt commands do not.
What such a service keeps is its own matter, so the line then names the flag and claims nothing.
The text does not name a timestamp: where one is recorded depends on the cosign version.

Standard library only: the parsers import this module when they are built, and cosign code is
not loaded until something is signed.
"""

from __future__ import annotations

from typing import Any, Mapping, Optional


def _fields(what: str) -> str:
    return (
        f"the SHA-256 of {what}, the signature and the certificate with the signer's identity "
        "(an email address or a workload identity, with the OIDC issuer and, for a CI job, "
        "details such as the repository, workflow, branch and commit)"
    )


def help_text(*, own_sigstore: bool = False) -> str:
    """The sentence of a ``--sign`` help string about the log, kept short: the help of ``fluid
    ship`` has a line cap, and the full list of fields is in :func:`notice` and the docs.
    ``own_sigstore``: the command also takes ``--signing-config``, which sends the entry to the
    services that file names, so ``--sign-key`` alone does not decide."""
    if own_sigstore:
        return (
            "Keyless signing publishes an entry to the public Sigstore log; --sign-key with no "
            "--signing-config publishes nothing."
        )
    return (
        "Keyless signing publishes an entry to the public Sigstore log; --sign-key publishes "
        "nothing. See the receipts page."
    )


def notice(
    key_ref: Optional[str], what: str = "the statement", *, signing_config: Optional[str] = None
) -> str:
    """The line printed after a signed write: what the public services now hold, or that nothing
    was published (``key_ref`` set). ``signing_config``: the services are the ones it names."""
    if signing_config:
        return (
            "Signed with the services that --signing-config names: they decide what is recorded "
            f"of the signature of {what}, and who can read it."
        )
    if key_ref:
        return "Signed with a key: nothing was published to a transparency log."
    return (
        "Signed keyless: the public Sigstore transparency log now holds an entry that cannot "
        f"be removed: {_fields(what)}. The log never received {what} itself. Fulcio, the public "
        "Sigstore certificate authority, received the signer's identity token and keeps the "
        "certificate in its public certificate-transparency log."
    )


def left_behind(
    key_ref: Optional[str],
    what: str,
    *,
    signing_config: Optional[str] = None,
    certain: bool = True,
) -> str:
    """For the error of a run that signed ``what`` and did not store it: what the signature left
    with a public service. Empty when it left nothing (``key_ref`` alone). ``certain`` False:
    cosign ended without a bundle, so whether it signed is not known."""
    if signing_config:
        did = "keep" if certain else "may keep"
        return f"the services that --signing-config names {did} what they record of {what}"
    if key_ref:
        return ""
    holds = "now holds" if certain else "may hold"
    return (
        f"the public Sigstore transparency log {holds} an entry for {what}, and an entry cannot "
        "be removed"
    )


def may_have_signed(result: Mapping[str, Any]) -> bool:
    """Whether a cosign run that left no bundle can have signed all the same: it says it did (0),
    it was stopped at its time limit (124, ``_signing``) or by a signal, or it named its log entry
    before it failed. cosign uploads first and writes its files then."""
    code = result.get("exit_code")
    stopped = isinstance(code, int) and (code in (0, 124) or code < 0 or code > 128)
    return stopped or "tlog entry created" in str(result.get("stderr_tail") or "")
