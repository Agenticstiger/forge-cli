# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""How the live Snowflake tier signs in: the same variables the OpenTofu provider reads.

The provider (``tofu``) and the test's verification connection must sign in as the same
user, so both read the environment the provider documents: ``SNOWFLAKE_ACCOUNT`` (or
``SNOWFLAKE_ORGANIZATION_NAME`` with ``SNOWFLAKE_ACCOUNT_NAME``), ``SNOWFLAKE_USER``, and
either a key pair or a password. Snowflake is retiring single-factor password sign-in for
service users, so a key pair is the expected setup:

* ``SNOWFLAKE_PRIVATE_KEY_PATH`` (a PEM file) or ``SNOWFLAKE_PRIVATE_KEY`` (the PEM text),
* ``SNOWFLAKE_PRIVATE_KEY_PASSPHRASE`` when the key is encrypted,
* ``SNOWFLAKE_AUTHENTICATOR=SNOWFLAKE_JWT`` (implied by a key when unset).

The key is decrypted here and handed to the connector as DER bytes, which every connector
release this project supports accepts (4.x takes no PEM text, and renamed the passphrase
argument in 5.x). Nothing here prints or logs a value.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

#: A key pair, then a password: the order the provider prefers them in.
_KEY_VARIABLES = ("SNOWFLAKE_PRIVATE_KEY_PATH", "SNOWFLAKE_PRIVATE_KEY")


def snowflake_account(environ: Mapping[str, str]) -> Optional[str]:
    """``SNOWFLAKE_ACCOUNT``, or ``<org>-<account>`` from the provider's two v2 variables."""
    account = (environ.get("SNOWFLAKE_ACCOUNT") or "").strip()
    if account:
        return account
    org = (environ.get("SNOWFLAKE_ORGANIZATION_NAME") or "").strip()
    name = (environ.get("SNOWFLAKE_ACCOUNT_NAME") or "").strip()
    return f"{org}-{name}" if org and name else None


def missing_settings(environ: Mapping[str, str]) -> List[str]:
    """What the live tier still needs, by variable name (empty when it can sign in)."""
    missing: List[str] = []
    if snowflake_account(environ) is None:
        missing.append(
            "SNOWFLAKE_ACCOUNT (or SNOWFLAKE_ORGANIZATION_NAME and SNOWFLAKE_ACCOUNT_NAME)"
        )
    if not (environ.get("SNOWFLAKE_USER") or "").strip():
        missing.append("SNOWFLAKE_USER")
    if not any((environ.get(v) or "").strip() for v in (*_KEY_VARIABLES, "SNOWFLAKE_PASSWORD")):
        missing.append(
            "a key pair (SNOWFLAKE_PRIVATE_KEY_PATH or SNOWFLAKE_PRIVATE_KEY) or SNOWFLAKE_PASSWORD"
        )
    return missing


class LiveSnowflakeKeyError(RuntimeError):
    """The key pair the environment names cannot be read; the message names variables only."""


def _private_key_der(environ: Mapping[str, str]) -> Optional[bytes]:
    """The private key as unencrypted PKCS#8 DER bytes, or ``None`` when none is set."""
    text = environ.get("SNOWFLAKE_PRIVATE_KEY") or ""
    # The provider reads the PEM text, so with both set the text wins: the verification
    # connection then signs in with the key ``tofu`` uses, whatever file the path names.
    path = "" if text.strip() else (environ.get("SNOWFLAKE_PRIVATE_KEY_PATH") or "").strip()
    if not path and not text.strip():
        return None
    source = "SNOWFLAKE_PRIVATE_KEY_PATH" if path else "SNOWFLAKE_PRIVATE_KEY"
    if path:
        try:
            pem = Path(path).expanduser().read_bytes()
        except OSError as exc:
            raise LiveSnowflakeKeyError(
                f"cannot read the key file SNOWFLAKE_PRIVATE_KEY_PATH names ({exc.strerror})"
            ) from None
    else:
        # A CI secret often stores the PEM on one line with literal "\n" separators.
        if "\\n" in text and "\n" not in text:
            text = text.replace("\\n", "\n")
        pem = text.encode()
    passphrase = environ.get("SNOWFLAKE_PRIVATE_KEY_PASSPHRASE") or None

    from cryptography.hazmat.primitives import serialization

    try:
        key = serialization.load_pem_private_key(
            pem, password=passphrase.encode() if passphrase else None
        )
    except TypeError:
        # The key is encrypted and no passphrase was given, or the reverse.
        raise LiveSnowflakeKeyError(
            f"the key in {source} is encrypted and SNOWFLAKE_PRIVATE_KEY_PASSPHRASE is not set"
            if not passphrase
            else f"SNOWFLAKE_PRIVATE_KEY_PASSPHRASE is set but the key in {source} is not encrypted"
        ) from None
    except ValueError:
        raise LiveSnowflakeKeyError(
            f"the key in {source} is not a PEM private key, or "
            "SNOWFLAKE_PRIVATE_KEY_PASSPHRASE does not decrypt it"
        ) from None
    return key.private_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )


def connect_kwargs(environ: Mapping[str, str]) -> Dict[str, Any]:
    """The arguments for ``snowflake.connector.connect`` this environment describes."""
    kwargs: Dict[str, Any] = {
        "account": snowflake_account(environ),
        "user": (environ.get("SNOWFLAKE_USER") or "").strip(),
    }
    for variable, argument in (("SNOWFLAKE_ROLE", "role"), ("SNOWFLAKE_WAREHOUSE", "warehouse")):
        value = (environ.get(variable) or "").strip()
        if value:
            kwargs[argument] = value
    authenticator = (environ.get("SNOWFLAKE_AUTHENTICATOR") or "").strip()
    key = _private_key_der(environ)
    if key is not None:
        kwargs["private_key"] = key
        kwargs["authenticator"] = authenticator or "SNOWFLAKE_JWT"
    else:
        kwargs["password"] = environ.get("SNOWFLAKE_PASSWORD")
        if authenticator:
            kwargs["authenticator"] = authenticator
    return kwargs


__all__ = ["LiveSnowflakeKeyError", "connect_kwargs", "missing_settings", "snowflake_account"]
