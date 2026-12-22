# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What ``--sign`` publishes, in words: the help of the commands that sign and the line printed
after a signed write, so ``fluid ship``, ``fluid runs receipt record`` and ``fluid runs deploy``
say the same thing.

Keyless signing uses the public Sigstore services: the transparency log keeps an entry that
cannot be removed. The entry holds the SHA-256 of the signed file, the signature and the
certificate, whose subject is the signer's identity (an email address, or a workload identity
such as a CI job) and which carries the OIDC issuer and, for a CI job, the repository, workflow,
branch and commit. The file itself is never sent. Signing with a key publishes nothing
(``_signing.sign_blob`` gives cosign a signing config that names no service), unless
``--signing-config`` names one: ``fluid ship`` takes that flag, and the receipt commands do not.
The text does not name a timestamp: where one is recorded depends on the cosign version.

Standard library only: the parsers import this module when they are built, and cosign code is
not loaded until something is signed.
"""

from __future__ import annotations

from typing import Optional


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


def notice(key_ref: Optional[str], what: str = "the statement") -> str:
    """The line printed after a signed write: what the log now holds, or that nothing was
    published (``key_ref`` set). For commands that take no ``--signing-config``."""
    if key_ref:
        return "Signed with a key: nothing was published to a transparency log."
    return (
        "Signed keyless: the public Sigstore transparency log now holds an entry that cannot "
        f"be removed: {_fields(what)}. The log never received {what} itself."
    )
