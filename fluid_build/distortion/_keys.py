# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The secret a distortion is keyed by, and every parameter derived from it.

The operator supplies the secret through an environment variable (``FLUID_DISTORTION_SECRET``
unless a rule names another whose name starts ``FLUID_DISTORTION_``) or an entry of the ``fluid-cli`` OS keyring service whose name
starts with ``distortion.`` (the service also holds stored credentials). It is never
read from the contract or a workspace file, and nothing here writes it: errors name the
variable or the entry, never the value, and the value is registered with the exact-value log
redactor the moment it is read.

The secret is stretched once, then every parameter is expanded from the result. Stretching
is scrypt (RFC 7914) with the domain tag ``fluid-distortion/v1`` as the salt and the cost
parameters N=2**14, r=8, p=1 (about 16 MiB of memory and tens of milliseconds, paid once per
key per run). It is memory-hard on purpose: an operator's secret is human-chosen more often
than not, and if one factor is ever inferred the stretch makes each guess of the secret cost
real memory and time instead of one HMAC call. Each parameter is then one block of HKDF-Expand
(RFC 5869) over the stretched key, whose ``info`` is the tag followed by the parameter's parts
(its kind, its family, a contributor ...), each length-prefixed so that no two part lists
share an encoding. One secret therefore yields independent parameters per purpose, and a
parameter tells nothing about another or about the secret. The raw secret never reaches HMAC.
Python's standard library has no HKDF, and Expand is one HMAC call.

Borrowed: the per-purpose HMAC-SHA256 with a domain-separation tag follows TIDE 2.0's date
jitter (``susom/tide2-core``, MIT), which keys each patient's offset by
``HMAC(key, "date_jitter_v1:" || id)``.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import unicodedata
from dataclasses import dataclass
from typing import Callable, Mapping, NoReturn, Optional, Tuple

DOMAIN_TAG = "fluid-distortion/v1"
DEFAULT_SECRET_ENV = "FLUID_DISTORTION_SECRET"  # pragma: allowlist secret (a variable name)
#: ``credentials.keyring_store.KeyringCredentialStore.SERVICE_NAME``.
KEYRING_SERVICE = "fluid-cli"
#: RFC 2104 section 3: a key shorter than the hash output (32 bytes) is "strongly discouraged".
MIN_SECRET_BYTES = 32
#: scrypt (RFC 7914) cost: 128 * N * r bytes = 16 MiB, once per key per run.
_SCRYPT_N = 2**14
_SCRYPT_R = 8
_SCRYPT_P = 1
_GENERATE_HINT = 'python -c "import secrets; print(secrets.token_urlsafe(32))"'

# A contract names the variable, and it may be someone else's contract: the operator's other
# credentials (``AWS_SECRET_ACCESS_KEY``, a token) are not for it to read, or its output would
# be a guessing oracle for them. So only a name in this namespace is accepted, the same way the
# keyring is limited to ``distortion.`` entries. A name that is not one is never echoed: a
# secret pasted where its variable's NAME belongs is refused without being repeated into a log
# or a record. ``build_runners._masking`` holds the same rule and the schema its pattern.
_ENV_NAME_RE = re.compile(r"FLUID_DISTORTION_[A-Z0-9_]{1,100}")
#: The ``fluid-cli`` keyring also holds stored credentials (a warehouse password), so a
#: distortion may read only an entry under this prefix.
KEYRING_ENTRY_PREFIX = "distortion."
_KEYRING_ENTRY_RE = re.compile(re.escape(KEYRING_ENTRY_PREFIX) + r"[A-Za-z0-9_.:-]{1,117}")
_TAG = DOMAIN_TAG.encode("ascii")


class DistortionError(ValueError):
    """A distortion that cannot be applied as written. Messages never hold a secret or a value."""

    code = "distortion_invalid"


class DistortionSecretMissing(DistortionError):
    """The secret is unset, empty or too short."""

    code = "distortion_secret_missing"


@dataclass(frozen=True)
class SecretSource:
    """Where the secret is read: an environment variable, or an entry of the ``fluid-cli``
    keyring service. Neither given means :data:`DEFAULT_SECRET_ENV`."""

    env: Optional[str] = None
    keyring: Optional[str] = None

    def __post_init__(self) -> None:
        if self.env is not None and self.keyring is not None:
            raise DistortionError(
                "a distortion secret is read from one place: name an environment variable or a "
                "keyring entry, not both"
            )
        if self.env is not None and (
            not isinstance(self.env, str) or not _ENV_NAME_RE.fullmatch(self.env)
        ):
            raise DistortionError(
                "the secret's environment variable must be named FLUID_DISTORTION_ followed by "
                "upper case letters, digits and _ ([A-Z0-9_], 1 to 100 characters); the name "
                "given is not repeated here"
            )
        if self.keyring is not None and (
            not isinstance(self.keyring, str) or not _KEYRING_ENTRY_RE.fullmatch(self.keyring)
        ):
            raise DistortionError(
                "the secret's keyring entry must start with 'distortion.' and then use letters, "
                "digits and _ . : -; it must not be a secret or the name of another stored "
                "credential, and the name given is not repeated here"
            )

    @property
    def env_name(self) -> str:
        return self.env or DEFAULT_SECRET_ENV

    def describe(self) -> str:
        if self.keyring is not None:
            return f"keyring entry {self.keyring!r} of service {KEYRING_SERVICE!r}"
        return f"environment variable {self.env_name}"


def _encode(kind: str, parts: Tuple[str, ...]) -> bytes:
    out = bytearray(_TAG)
    for part in (kind, *parts):
        data = unicodedata.normalize("NFC", str(part)).encode("utf-8")
        out += len(data).to_bytes(4, "big") + data
    return bytes(out)


class DistortionKey:
    """The pseudorandom key every parameter is expanded from.

    The secret (at least :data:`MIN_SECRET_BYTES` bytes) is stretched once with scrypt
    (RFC 7914; N=2**14, r=8, p=1, the domain tag as salt, 32 bytes out), and each parameter is
    then one block of HKDF-Expand (RFC 5869) over that key. Build one key per secret source
    per run: the stretch costs about 16 MiB and tens of milliseconds.

    It keeps no copy of the secret, shows only where the secret came from, and refuses to be
    pickled, so it is not written by accident (a cache, a worker pipe).
    """

    __slots__ = ("_prk", "source")

    def __init__(self, secret: bytes, source: Optional[SecretSource] = None) -> None:
        if not isinstance(secret, (bytes, bytearray)) or not secret:
            raise DistortionSecretMissing("a distortion secret must be non-empty bytes")
        if len(secret) < MIN_SECRET_BYTES:
            raise DistortionSecretMissing(
                f"a distortion secret must be at least {MIN_SECRET_BYTES} bytes; "
                f"{_GENERATE_HINT} makes one."
            )
        try:
            self._prk = hashlib.scrypt(
                bytes(secret), salt=_TAG, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P, dklen=32
            )
        except (AttributeError, ValueError):
            # A Python built without scrypt, or an OpenSSL that refuses it: say so by name.
            raise DistortionError(
                "this Python cannot run scrypt (hashlib.scrypt), which a distortion secret is "
                "stretched with; use a Python whose OpenSSL provides it"
            ) from None
        self.source = source

    def __repr__(self) -> str:
        where = self.source.describe() if self.source is not None else "a secret"
        return f"DistortionKey(from {where})"

    __str__ = __repr__

    def __reduce__(self) -> NoReturn:  # pragma: no cover - the message is the behaviour
        raise TypeError("a distortion key is never serialised")

    def derive(self, kind: str, *parts: str) -> bytes:
        """HKDF-Expand, one 32-byte block: ``HMAC(stretched key, info || 0x01)``."""
        return hmac.new(self._prk, _encode(kind, parts) + b"\x01", hashlib.sha256).digest()

    def uniform(self, kind: str, *parts: str) -> float:
        """A draw in the open interval (0, 1), from 53 bits of the parameter."""
        bits = int.from_bytes(self.derive(kind, *parts)[:8], "big") >> 11
        return (bits + 0.5) / 2.0**53

    def below(self, n: int, kind: str, *parts: str) -> int:
        """A draw in ``range(n)``; 128 bits make the modulo bias negligible."""
        if n < 1:
            raise ValueError("below() needs a positive bound")
        return int.from_bytes(self.derive(kind, *parts)[:16], "big") % n


def read_key(
    source: SecretSource,
    *,
    environ: Optional[Mapping[str, str]] = None,
    keyring_get: Optional[Callable[[str], Optional[str]]] = None,
) -> DistortionKey:
    """The :class:`DistortionKey` of the secret ``source`` names.

    Refuses an unset, empty, short or undecodable secret (:class:`DistortionSecretMissing`) with
    one text for all four, naming where it looked and never the value. The value is registered for
    exact-value log redaction.
    """
    if source.keyring is not None:
        if keyring_get is None:
            from fluid_build.credentials.keyring_store import KeyringCredentialStore

            keyring_get = KeyringCredentialStore.get_credential
        text = keyring_get(source.keyring) or ""
    else:
        import os

        env = os.environ if environ is None else environ
        text = env.get(source.env_name, "")
    # One refusal for every way the secret can be unusable. A contract names the variable, and it
    # may be someone else's contract: a refusal that told an unset variable from an empty one or
    # a short one would tell its author whether the variable is set and roughly how long it is.
    refusal = DistortionSecretMissing(
        f"the distortion secret in {source.describe()} is unset, empty or shorter than the "
        f"{MIN_SECRET_BYTES} bytes required. Set it where the run reads it "
        f"({_GENERATE_HINT} makes one); it never goes in the contract."
    )
    if not text:
        raise refusal
    try:
        secret = text.encode("utf-8")
    except UnicodeError:
        # The error would carry the whole value in its arguments: drop it.
        raise refusal from None
    if len(secret) < MIN_SECRET_BYTES:
        raise refusal
    from fluid_build.observability.secret_redactor import register_secret

    register_secret(text, credential_key=True)
    return DistortionKey(secret, source)


__all__ = [
    "DEFAULT_SECRET_ENV",
    "DOMAIN_TAG",
    "KEYRING_SERVICE",
    "MIN_SECRET_BYTES",
    "DistortionError",
    "DistortionKey",
    "DistortionSecretMissing",
    "SecretSource",
    "read_key",
]
