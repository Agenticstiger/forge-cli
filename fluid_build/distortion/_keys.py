# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The secret a distortion is keyed by, and every parameter derived from it.

The operator supplies the secret through an environment variable (``FLUID_DISTORTION_SECRET``
unless a rule names another) or an entry of the ``fluid-cli`` OS keyring service. It is never
read from the contract or a workspace file, and nothing here writes it: errors name the
variable or the entry, never the value, and the value is registered with the exact-value log
redactor the moment it is read.

Every parameter is HKDF with SHA-256 (RFC 5869): Extract once, with the domain tag
``fluid-distortion/v1`` as the salt, then one block of Expand per parameter, whose ``info`` is
the tag followed by the parameter's parts (its kind, its family, a contributor ...), each
length-prefixed so that no two part lists share an encoding. One secret therefore yields
independent parameters per purpose, and a parameter tells nothing about another or about the
secret. Python's standard library has no HKDF, and both steps are one HMAC call each.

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

# Upper case only, and a value that is not one is never echoed: a secret pasted where its
# variable's NAME belongs is refused without being repeated into a log or a record.
_ENV_NAME_RE = re.compile(r"[A-Z_][A-Z0-9_]{0,127}")
_KEYRING_ENTRY_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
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
                "the secret's environment variable must be a NAME in upper case "
                "([A-Z_][A-Z0-9_]*), not a secret; its value is not repeated here"
            )
        if self.keyring is not None and (
            not isinstance(self.keyring, str) or not _KEYRING_ENTRY_RE.fullmatch(self.keyring)
        ):
            raise DistortionError(
                "the secret's keyring entry must be a name of letters, digits and _ . : -, not a "
                "secret; its value is not repeated here"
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
    """The pseudorandom key (HKDF-Extract of the secret) every parameter is expanded from.

    It keeps no copy of the secret, shows only where the secret came from, and refuses to be
    pickled, so it is not written by accident (a cache, a worker pipe).
    """

    __slots__ = ("_prk", "source")

    def __init__(self, secret: bytes, source: Optional[SecretSource] = None) -> None:
        if not isinstance(secret, (bytes, bytearray)) or not secret:
            raise DistortionSecretMissing("a distortion secret must be non-empty bytes")
        self._prk = hmac.new(_TAG, bytes(secret), hashlib.sha256).digest()
        self.source = source

    def __repr__(self) -> str:
        where = self.source.describe() if self.source is not None else "a secret"
        return f"DistortionKey(from {where})"

    __str__ = __repr__

    def __reduce__(self) -> NoReturn:  # pragma: no cover - the message is the behaviour
        raise TypeError("a distortion key is never serialised")

    def derive(self, kind: str, *parts: str) -> bytes:
        """HKDF-Expand, one 32-byte block: ``HMAC(PRK, info || 0x01)``."""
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

    Refuses an unset, empty or short secret (:class:`DistortionSecretMissing`), naming where it
    looked and never the value. The value is registered for exact-value log redaction.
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
    if not text:
        raise DistortionSecretMissing(
            f"the distortion secret in {source.describe()} is unset or empty. Set it where the "
            "run reads it (openssl rand -hex 32 makes one); it never goes in the contract."
        )
    secret = text.encode("utf-8")
    if len(secret) < MIN_SECRET_BYTES:
        raise DistortionSecretMissing(
            f"the distortion secret in {source.describe()} is shorter than the "
            f"{MIN_SECRET_BYTES} bytes required (openssl rand -hex 32 makes one)."
        )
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
