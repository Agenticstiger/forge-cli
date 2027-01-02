# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``exposes[].policy.privacy.masking[]`` applied to the rows before they land.

Every bundled schema (fluid-schema 0.7.1 to 0.7.7) accepts
``{column, strategy: mask|hash|tokenize|encrypt|k_anonymity, params}`` on an
expose, and until this module only the MCP output-port gateway read it (it
drops every masked column from what it serves). The DuckDB acquisition runner
landed the column in cleartext, so a contract could declare ``msisdn`` hashed
and ship the phone numbers to S3.

The runner now rewrites each masked column inside the ``COPY`` statement, so
what reaches the destination (a local file, an S3 object, the file a BigQuery
load job reads, and the DLQ) is already treated. Quality gates still run on the
source values, before the rewrite. A treated column always lands as a string,
so the contract must declare it with a string type (``string``, or ``VARCHAR``
where ``schemaPolicy`` compares the source's own type names).

Strategies, and what a landed value looks like (``fluid verify`` checks every
non-null value of a masked column against these shapes):

``hash``
    Lowercase hex SHA-256 of ``salt || value`` (both UTF-8), so the same value
    always hashes the same and joins across products that share the salt still
    work. The salt comes from the environment variable ``params.saltEnv``
    names, default ``FLUID_PII_HASH_SECRET``, and must be at least 16 bytes. An
    unsalted SHA-256 of a phone number is reversed by enumerating the numbering
    plan, so an unset salt refuses the build rather than hashing without one.
    Shape: 64 characters ``[0-9a-f]``. The same digest in SQL:
    ``lower(to_hex(sha256(to_utf8(salt || value))))`` on Athena,
    ``sha256(salt || value)`` on DuckDB.
``mask``
    Every character except the first ``params.keepFirst`` (default 0) and the
    last ``params.keepLast`` (default 4) replaced by ``*``, length preserved:
    ``+46701234567`` becomes ``********4567``. A value no longer than
    ``keepFirst + keepLast`` is masked entirely. No secret. Shape: the kept
    characters around at least one ``*``, or ``*`` only.
``tokenize``
    HMAC-SHA256 of the value keyed by the environment variable
    ``params.keyEnv`` names, default ``FLUID_PII_TOKENIZATION_KEY``, truncated
    to 32 lowercase hex characters: the token ``tokenize_pii`` (the ``preLand``
    hook) already produces, from the same variable, so both paths agree.
    Deterministic for one key. The key must be at least 32 bytes (RFC 2104
    section 3: a key shorter than the hash output is "strongly discouraged").
    Unset, the build is refused; the hook's ephemeral-key fallback is not
    reused, because tokens nobody can reproduce are not what a declared policy
    asks for. Shape: 32 characters ``[0-9a-f]``.
``encrypt``
    AES-GCM with a random 96-bit nonce and the column name as associated data,
    written as ``aesgcm:v1:`` followed by unpadded base64url of
    ``nonce || ciphertext || tag``. The key is the base64 of 16, 24 or 32 bytes
    in the environment variable ``params.keyEnv`` names, default
    ``FLUID_PII_ENCRYPTION_SECRET_KEY`` (``openssl rand -base64 32``). Reversible with
    the key (:func:`decrypt_value`), not deterministic, so joins on it do not
    work. With random 96-bit nonces NIST SP 800-38D caps one key at 2^32
    encryptions, so rotate it well before that many values have been written.
    Shape: ``aesgcm:v1:`` then at least 38 characters ``[A-Za-z0-9_-]``.
``k_anonymity``
    Refused (:class:`MaskingStrategyUnsupported`). k-anonymity is a property of
    a whole table over a set of quasi-identifiers, not something one value can
    be turned into: Google's Sensitive Data Protection computes it as a risk
    analysis job over a table's quasi-identifiers, not as a transformation. A
    per-column rule landed batch by batch cannot guarantee it, and landing the
    column untreated would be the cleartext this module exists to prevent.

Secrets are read from the environment only, never from the contract, so they
cannot reach the Glue table's ``fluid_contract`` parameter, the plan or argv.
They live in the closures of the DuckDB UDFs that apply them, never in SQL
text (DuckDB echoes a failing statement into its error, which the runner
records), and every value read is registered with the exact-value log redactor.
A literal ``salt`` or ``key`` in ``params`` is refused, for the same reason.

Borrowed, not built:

* The strategy set and the parameter shapes follow Microsoft Presidio's
  anonymizer operators (``presidio_anonymizer/operators``): ``hash`` appends
  its salt to the text and hex-digests SHA-256, and refuses a salt under 16
  bytes; ``mask`` replaces a count of characters with one masking character.
  Presidio's ``hash`` falls back to a random salt when none is given, which
  makes it non-deterministic; here the salt is required, because a hash that
  cannot join is not what ``hash`` promises.
* The keep-first/keep-last partial mask is SQL Server Dynamic Data Masking's
  ``partial(prefix, padding, suffix)`` and PostgreSQL Anonymizer's
  ``anon.partial``; unlike ``partial`` the length is preserved, so the masked
  column still says how long the value was, and a too-short value is masked
  whole rather than partly exposed.
* PostgreSQL Anonymizer's ``anon.digest(value, salt, algorithm)`` takes its
  salt from a secret setting (``anon.salt``) and says the salt must be
  protected like the data itself; hence the environment variable.
* ``tokenize`` is ``_hmac_token`` from ``build_runners/hooks/tokenize_pii.py``
  (repeated, see :func:`tokenize_value`).
* ``encrypt`` diverges from Presidio, whose ``encrypt`` is AES-CBC without
  authentication: AES-GCM through ``cryptography``'s ``AESGCM`` (already a core
  dependency) authenticates the ciphertext, and a 96-bit random nonce is the
  length its documentation recommends.
* The MCP gateway (``output_ports/mcp/drivers/base.py``) has no strategy
  definitions to reuse: it drops every column a masking rule names.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import importlib
import logging
import os
import re
from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple

from fluid_build.providers._sql_safety import validate_ident

LOG = logging.getLogger("fluid.acquire.masking")

HASH = "hash"
MASK = "mask"
TOKENIZE = "tokenize"
ENCRYPT = "encrypt"
K_ANONYMITY = "k_anonymity"
SCALE = "scale"
SHIFT = "shift"
PERMUTE = "permute"

#: The strategies that keep a column's type: a keyed number factor, a keyed number of days
#: and a keyed relabelling of the declared levels (``fluid_build/distortion``). They are
#: applied by :mod:`fluid_build.distortion._apply`, not by a per-value function.
DISTORTION_STRATEGIES: Tuple[str, ...] = (SCALE, SHIFT, PERMUTE)
#: Every strategy the contract schema's enum accepts (fluid-schema 0.7.1 to 0.7.7; the
#: distortion strategies from 0.7.7).
SCHEMA_STRATEGIES: Tuple[str, ...] = (
    MASK,
    HASH,
    TOKENIZE,
    ENCRYPT,
    K_ANONYMITY,
    *DISTORTION_STRATEGIES,
)
#: The strategies a value can be put through at landing as a string: each lands a string.
LANDING_STRATEGIES: Tuple[str, ...] = (HASH, MASK, TOKENIZE, ENCRYPT)

# The default variable names are credential-shaped on purpose: the repo's own
# redactor (``secret_redactor.is_sensitive_key_name``) then treats them as
# secrets, so ``fluid apply`` leaves a ``{{ env.FLUID_PII_HASH_SECRET }}``
# written into a contract literal instead of resolving the salt into
# ``main.tf.json`` and the Glue table's ``fluid_contract`` parameter
# (``cli/_common.py::resolve_env_templates_in_contract``), and the CLI registers
# ``*_SECRET`` / ``*_SECRET_KEY`` values for exact-value log redaction at start.
# ``FLUID_PII_HASH_SALT`` would have been neither. A variable a rule names
# itself should follow the same rule; its value is registered here either way.
DEFAULT_SALT_ENV = "FLUID_PII_HASH_SECRET"
#: The variable the ``tokenize_pii`` preLand hook already reads
#: (``hooks/tokenize_pii.py::_TOKEN_KEY_ENV``; a test pins that they agree).
DEFAULT_TOKENIZATION_KEY_ENV = "FLUID_PII_TOKENIZATION_KEY"
#: ``hooks/tokenize_pii.py::_TOKEN_HEX_LEN``: 128 bits of the HMAC.
TOKEN_HEX_LEN = 32
DEFAULT_ENCRYPTION_KEY_ENV = "FLUID_PII_ENCRYPTION_SECRET_KEY"

DEFAULT_KEEP_FIRST = 0
DEFAULT_KEEP_LAST = 4
#: Upper bound for keepFirst / keepLast: a mask that keeps more is not a mask,
#: and it keeps the shape regex's repetition counts small.
MAX_KEEP = 64
MASK_CHAR = "*"

#: Presidio's floor for a hash salt.
MIN_SALT_BYTES = 16
#: RFC 2104 section 3: less than L bytes (32 for SHA-256) is strongly discouraged.
MIN_TOKENIZATION_KEY_BYTES = 32
#: AES-128, AES-192, AES-256.
ENCRYPTION_KEY_BYTES: Tuple[int, ...] = (16, 24, 32)
ENCRYPTED_PREFIX = "aesgcm:v1:"
_NONCE_BYTES = 12
_TAG_BYTES = 16

#: The namespace a ``saltEnv`` or ``keyEnv`` may name a variable in. A contract may be written by
#: someone else, and the environment also holds the operator's other credentials
#: (``AWS_SECRET_ACCESS_KEY``): a rule that could name any variable could key a hash, a token or a
#: ciphertext on one. The three defaults are in it, so are a rule's own (``FLUID_PII_MEMBERS_SALT``),
#: and the same rule limits a distortion to ``FLUID_DISTORTION_``. Upper case only, 128 characters
#: at most, and a value that is not a name is never echoed: a salt pasted into ``saltEnv`` by
#: mistake (``openssl rand -hex`` output is lower case, base64 has lower case and ``+/=``) is
#: refused without being repeated into the run record, instead of being looked up and named as a
#: missing variable. The 0.7.7 schema holds the same pattern (``params.saltEnv``, ``params.keyEnv``).
_SECRET_ENV_PREFIX = "FLUID_PII_"  # pragma: allowlist secret (a variable name prefix)
_ENV_NAME_RE = re.compile(r"FLUID_PII_[A-Z0-9_]{1,118}")

#: The variable a distortion reads its secret from unless the rule names another
#: (``distortion._keys.DEFAULT_SECRET_ENV``; a test pins that they agree).
DEFAULT_DISTORTION_SECRET_ENV = "FLUID_DISTORTION_SECRET"  # pragma: allowlist secret

#: A variable a distortion may read its secret from. A contract names it, and it may be someone
#: else's: the operator's other credentials are not for it to read, so the name must start
#: ``FLUID_DISTORTION_`` (the same rule is in ``distortion._keys``; this module imports no
#: distortion code).
_DISTORTION_ENV_NAME_RE = re.compile(r"FLUID_DISTORTION_[A-Z0-9_]{1,100}")

#: A keyring entry a distortion may read. The ``fluid-cli`` keyring also holds stored
#: credentials, so only entries under this prefix are accepted; the same rule is in
#: ``distortion._keys`` (this module imports no distortion code).
_KEYRING_ENTRY_RE = re.compile(r"distortion\.[A-Za-z0-9_.:-]{1,117}")
#: A distortion family's name: letters, digits and underscores, starting with a letter.
_FAMILY_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,62}")

_SECRET_PARAM = {
    HASH: "saltEnv",
    TOKENIZE: "keyEnv",
    ENCRYPT: "keyEnv",
    SCALE: "secretEnv",
    SHIFT: "secretEnv",
    PERMUTE: "secretEnv",
}
_DEFAULT_SECRET_ENV = {
    HASH: DEFAULT_SALT_ENV,
    TOKENIZE: DEFAULT_TOKENIZATION_KEY_ENV,
    ENCRYPT: DEFAULT_ENCRYPTION_KEY_ENV,
}
_DISTORTION_PARAMS = ("family", "secretEnv", "secretKeyring")
#: The bands a distortion may widen, never narrow: percentages of a scale factor's move and
#: whole days of a shift (``distortion._draws`` holds the same defaults; a test pins that).
DEFAULT_MIN_PERCENT, DEFAULT_MAX_PERCENT = 5, 15
DEFAULT_MIN_DAYS, DEFAULT_MAX_DAYS = 3, 60
MAX_SHIFT_DAYS = 3650
#: A factor is held to nine decimal places, so a percentage has seven.
MAX_PERCENT_PLACES = 7
_ALLOWED_PARAMS: Dict[str, Tuple[str, ...]] = {
    HASH: ("saltEnv",),
    MASK: ("keepFirst", "keepLast"),
    TOKENIZE: ("keyEnv",),
    ENCRYPT: ("keyEnv",),
    SCALE: _DISTORTION_PARAMS + ("minPercent", "maxPercent"),
    SHIFT: _DISTORTION_PARAMS + ("minDays", "maxDays"),
    PERMUTE: _DISTORTION_PARAMS,
}
#: A param with one of these names carries a secret in the contract itself.
_LITERAL_SECRET_PARAMS = ("salt", "key", "secret", "hmacKey", "encryptionKey", "password")

#: Declared column types a treated (string) column may carry. Compared on the
#: lower-cased base name, so ``VARCHAR(64)`` and ``character varying`` pass.
_STRING_TYPES = frozenset(
    {
        "string",
        "str",
        "text",
        "varchar",
        "char",
        "character",
        "character varying",
        "nvarchar",
        "nchar",
        "bpchar",
        "utf8",
    }
)

_UDF_PREFIX = "__fluid_mask_"


# ── Errors ──────────────────────────────────────────────────────────────


class MaskingPolicyError(ValueError):
    """A masking rule the build cannot apply, so it refuses to land anything.

    Messages name columns, strategies and environment variable NAMES, never a
    secret's value or a row's value, because the runner records them.
    """

    code = "masking_policy_invalid"

    def __init__(
        self, message: str, *, column: Optional[str] = None, strategy: Optional[str] = None
    ) -> None:
        super().__init__(message)
        self.column = column
        self.strategy = strategy


class MaskingStrategyUnsupported(MaskingPolicyError):
    """A schema-valid strategy this runner cannot apply honestly (``k_anonymity``)."""

    code = "masking_strategy_unsupported"


class MaskingSecretMissing(MaskingPolicyError):
    """The salt or key variable is unset, empty, too short or not decodable."""

    code = "masking_secret_missing"


class MaskingColumnMissing(MaskingPolicyError):
    """A rule names a column the landed data does not have."""

    code = "masking_column_missing"


class MaskingTypeIncompatible(MaskingPolicyError):
    """The contract declares a masked column with a type a treated value cannot have."""

    code = "masking_type_incompatible"


class MaskingDependencyMissing(MaskingPolicyError):
    """DuckDB is installed without numpy, so it cannot register the landing UDFs."""

    code = "masking_dependency_missing"


# ── Rules ───────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class MaskingRule:
    """One ``policy.privacy.masking[]`` entry, validated."""

    column: str
    strategy: str
    keep_first: int = DEFAULT_KEEP_FIRST
    keep_last: int = DEFAULT_KEEP_LAST
    #: The environment variable holding the salt or key; ``None`` for ``mask``. For a
    #: distortion, the variable the rule names (``None``: the default variable).
    secret_env: Optional[str] = None
    #: A distortion's family name, when the rule names one.
    family: Optional[str] = None
    #: The keyring entry a distortion reads its secret from, instead of a variable.
    secret_keyring: Optional[str] = field(default=None, repr=False)
    #: A scale's band as percentages (``None``: the default), a shift's as whole days.
    min_percent: Optional[Decimal] = None
    max_percent: Optional[Decimal] = None
    min_days: Optional[int] = None
    max_days: Optional[int] = None

    @property
    def appliable(self) -> bool:
        """Whether the rule lands a string a per-value function made (not a distortion)."""
        return self.strategy in LANDING_STRATEGIES

    @property
    def distorting(self) -> bool:
        """Whether the rule keeps the column's type and is applied by ``distortion``."""
        return self.strategy in DISTORTION_STRATEGIES

    @property
    def shape(self) -> Optional[str]:
        """The regex a treated value fully matches; ``None`` when there is none.

        Unanchored and written in the subset RE2 (DuckDB), Joni and RE2J
        (Athena) and Python's ``re`` share: callers full-match it
        (``regexp_full_match``, ``\\A(?:...)\\z``, ``re.fullmatch``).
        ``[\\s\\S]`` rather than ``.``, which stops at a newline in all three.
        """
        if self.strategy == HASH:
            return "[0-9a-f]{64}"
        if self.strategy == TOKENIZE:
            return f"[0-9a-f]{{{TOKEN_HEX_LEN}}}"
        if self.strategy == ENCRYPT:
            # 12-byte nonce + 16-byte tag at least: 28 bytes, 38 base64url chars.
            # The prefix holds no regex metacharacter.
            return ENCRYPTED_PREFIX + "[A-Za-z0-9_-]{38,}"
        if self.strategy == MASK:
            head = f"[\\s\\S]{{{self.keep_first}}}" if self.keep_first else ""
            tail = f"[\\s\\S]{{{self.keep_last}}}" if self.keep_last else ""
            return f"{head}\\*+{tail}|\\**"
        return None

    @property
    def shape_description(self) -> str:
        if self.strategy == HASH:
            return "64 lowercase hexadecimal characters (SHA-256)"
        if self.strategy == TOKENIZE:
            return "32 lowercase hexadecimal characters (HMAC-SHA256 token)"
        if self.strategy == ENCRYPT:
            return f"'{ENCRYPTED_PREFIX}' followed by base64url (AES-GCM)"
        if self.strategy == MASK:
            kept = [
                f"the first {self.keep_first}" if self.keep_first else "",
                f"the last {self.keep_last}" if self.keep_last else "",
            ]
            but = " and ".join(k for k in kept if k)
            return f"'{MASK_CHAR}' in place of every character" + (f" but {but}" if but else "")
        if self.strategy == PERMUTE:
            return "a declared level of the column, or one of its placeholders"
        if self.distorting:
            return f"the column's own type kept ({self.strategy} keeps the type)"
        return f"no per-value shape: {self.strategy} is not applied to values"

    def matches_shape(self, value: Any) -> bool:
        """Whether one landed value has this rule's shape. ``None`` always does."""
        if value is None:
            return True
        shape = self.shape
        return shape is not None and re.fullmatch(shape, str(value)) is not None

    def describe(self) -> Dict[str, Any]:
        """What the run record says about this rule: never a secret, only its variable."""
        out: Dict[str, Any] = {"strategy": self.strategy}
        if self.strategy == MASK:
            out["keepFirst"] = self.keep_first
            out["keepLast"] = self.keep_last
        if self.family:
            out["family"] = self.family
        if self.secret_env:
            out[_SECRET_PARAM[self.strategy]] = self.secret_env
        if self.secret_keyring:
            out["secretKeyring"] = self.secret_keyring
        return out

    @property
    def band(self) -> Tuple[Any, Any]:
        """The effective band: percentages for ``scale``, days for ``shift``."""
        if self.strategy == SCALE:
            low = self.min_percent if self.min_percent is not None else DEFAULT_MIN_PERCENT
            high = self.max_percent if self.max_percent is not None else DEFAULT_MAX_PERCENT
            return Decimal(low), Decimal(high)
        low_d = self.min_days if self.min_days is not None else DEFAULT_MIN_DAYS
        high_d = self.max_days if self.max_days is not None else DEFAULT_MAX_DAYS
        return low_d, high_d


def _expose_label(expose: Mapping[str, Any]) -> str:
    return str(expose.get("exposeId") or expose.get("id") or "?")


def _int_param(
    params: Mapping[str, Any], name: str, default: int, where: str, column: str, strategy: str
) -> int:
    value = params.get(name, default)
    # bool is an int subclass; ``keepLast: true`` is a typo, not a 1.
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_KEEP:
        raise MaskingPolicyError(
            f"{where}: params.{name} for column {column!r} must be a whole number from 0 to "
            f"{MAX_KEEP}, got {value!r}",
            column=column,
            strategy=strategy,
        )
    return value


def _parse_rule(raw: Any, where: str, *, allow_unsupported: bool) -> MaskingRule:
    if not isinstance(raw, Mapping):
        raise MaskingPolicyError(f"{where}: a masking rule must be a mapping, got {raw!r}")
    column = raw.get("column")
    strategy = raw.get("strategy")
    if not isinstance(column, str) or not column:
        raise MaskingPolicyError(f"{where}: a masking rule needs a column name")
    try:
        validate_ident(column)
    except ValueError:
        raise MaskingPolicyError(
            f"{where}: masking column {column!r} is not a plain identifier "
            "(letters, digits and underscores, not starting with a digit)",
            column=column,
        ) from None
    if strategy not in SCHEMA_STRATEGIES:
        raise MaskingPolicyError(
            f"{where}: column {column!r} has masking strategy {strategy!r}; "
            f"the schema allows {', '.join(SCHEMA_STRATEGIES)}",
            column=column,
        )
    if strategy == K_ANONYMITY:
        if allow_unsupported:
            return MaskingRule(column=column, strategy=strategy)
        raise MaskingStrategyUnsupported(
            f"{where}: masking strategy 'k_anonymity' on column {column!r} is not applied at "
            "landing, so the build refuses to run rather than land the column untreated. "
            "k-anonymity is a property of a whole table over a set of quasi-identifiers, "
            "which a per-column rule applied batch by batch cannot guarantee. Use hash, "
            "tokenize, mask or encrypt for this column, or generalise the quasi-identifiers "
            "in a transformation build.",
            column=column,
            strategy=strategy,
        )

    params = raw.get("params") or {}
    if not isinstance(params, Mapping):
        raise MaskingPolicyError(
            f"{where}: params for column {column!r} must be a mapping, got "
            f"{type(params).__name__}",
            column=column,
            strategy=strategy,
        )
    literal = sorted(k for k in params if str(k) in _LITERAL_SECRET_PARAMS)
    if literal:
        raise MaskingPolicyError(
            f"{where}: column {column!r} carries a literal {literal[0]!r} in params. A salt "
            "or key written into the contract is published with it (plan, bundle, the Glue "
            f"table's fluid_contract parameter); name an environment variable in "
            f"params.{_SECRET_PARAM.get(strategy, 'keyEnv')} instead.",
            column=column,
            strategy=strategy,
        )
    allowed = _ALLOWED_PARAMS[strategy]
    unknown = sorted(str(k) for k in params if k not in allowed)
    if unknown:
        raise MaskingPolicyError(
            f"{where}: column {column!r} ({strategy}) has unknown params "
            f"{', '.join(unknown)}; {strategy} takes {', '.join(allowed)}",
            column=column,
            strategy=strategy,
        )

    if strategy == MASK:
        return MaskingRule(
            column=column,
            strategy=strategy,
            keep_first=_int_param(params, "keepFirst", DEFAULT_KEEP_FIRST, where, column, strategy),
            keep_last=_int_param(params, "keepLast", DEFAULT_KEEP_LAST, where, column, strategy),
        )
    if strategy in DISTORTION_STRATEGIES:
        return _parse_distortion(params, where, column, strategy)
    param = _SECRET_PARAM[strategy]
    env_name = params.get(param, _DEFAULT_SECRET_ENV[strategy])
    if not isinstance(env_name, str) or not _ENV_NAME_RE.fullmatch(env_name):
        raise MaskingPolicyError(
            f"{where}: params.{param} for column {column!r} must be the NAME of an environment "
            f"variable that starts with '{_SECRET_ENV_PREFIX}' and then uses upper case letters, "
            "digits and underscores (at most 128 characters), not a salt or key; the name given "
            f"is not repeated here. Other variables are refused because the environment also "
            f"holds the operator's other credentials; rename the variable (the salt or key "
            f"stays the same, so the output does) and set the new name in the build's environment",
            column=column,
            strategy=strategy,
        )
    return MaskingRule(column=column, strategy=strategy, secret_env=env_name)


def _parse_distortion(
    params: Mapping[str, Any], where: str, column: str, strategy: str
) -> MaskingRule:
    """A ``scale``, ``shift`` or ``permute`` rule: a family name and where its secret is read.

    Name the family with ``params.family`` to keep its parameters across edits of the
    contract: a family left unnamed takes its key from its smallest distorted column, so a
    rule added or removed elsewhere can change which column that is and re-key the release.
    """
    family = params.get("family")
    if family is not None and (not isinstance(family, str) or not _FAMILY_RE.fullmatch(family)):
        raise MaskingPolicyError(
            f"{where}: params.family for column {column!r} must be a name of letters, digits "
            "and underscores, starting with a letter (at most 63 characters)",
            column=column,
            strategy=strategy,
        )
    env_name = params.get("secretEnv")
    keyring = params.get("secretKeyring")
    if env_name is not None and keyring is not None:
        raise MaskingPolicyError(
            f"{where}: column {column!r} names both params.secretEnv and params.secretKeyring; "
            "the secret is read from one place",
            column=column,
            strategy=strategy,
        )
    if env_name is not None and (
        not isinstance(env_name, str) or not _DISTORTION_ENV_NAME_RE.fullmatch(env_name)
    ):
        raise MaskingPolicyError(
            f"{where}: params.secretEnv for column {column!r} must be the NAME of an "
            "environment variable that starts with 'FLUID_DISTORTION_' (then upper case "
            "letters, digits and _, 1 to 100 characters), not a secret and not the name of "
            "any other credential; the name given is not repeated here",
            column=column,
            strategy=strategy,
        )
    if keyring is not None and (
        not isinstance(keyring, str) or not _KEYRING_ENTRY_RE.fullmatch(keyring)
    ):
        raise MaskingPolicyError(
            f"{where}: params.secretKeyring for column {column!r} must be the name of a "
            "keyring entry that starts with 'distortion.' (then letters, digits and _ . : -), "
            "not a secret and not the name of any other stored credential; the name given is "
            "not repeated here",
            column=column,
            strategy=strategy,
        )
    bands: Dict[str, Any] = {}
    if strategy == SCALE:
        low = _band_param(params, "minPercent", DEFAULT_MIN_PERCENT, where, column, strategy)
        high = _band_param(params, "maxPercent", DEFAULT_MAX_PERCENT, where, column, strategy)
        if high >= 100:
            raise MaskingPolicyError(
                f"{where}: params.maxPercent for column {column!r} must be below 100",
                column=column,
                strategy=strategy,
            )
        for name, bound in (("minPercent", low), ("maxPercent", high)):
            # _band_param returns a finite value, so the exponent is an int; the isinstance
            # narrows typeshed's int | Literal['n', 'N', 'F'] for the type checker
            exponent = bound.normalize().as_tuple().exponent
            if isinstance(exponent, int) and exponent < -(MAX_PERCENT_PLACES):
                raise MaskingPolicyError(
                    f"{where}: params.{name} for column {column!r} has more than "
                    f"{MAX_PERCENT_PLACES} decimal places; a factor is held to nine decimal "
                    "places, so a finer bound would not be the one applied",
                    column=column,
                    strategy=strategy,
                )
        if high - low < DEFAULT_MAX_PERCENT - DEFAULT_MIN_PERCENT:
            raise MaskingPolicyError(
                f"{where}: params.maxPercent minus params.minPercent for column {column!r} "
                f"must be at least {DEFAULT_MAX_PERCENT - DEFAULT_MIN_PERCENT} percentage "
                "points, the spread of the default band: a band may widen and never narrow",
                column=column,
                strategy=strategy,
            )
        bands = {"min_percent": low, "max_percent": high}
    elif strategy == SHIFT:
        low_days = _band_param(
            params, "minDays", DEFAULT_MIN_DAYS, where, column, strategy, whole=True
        )
        high_days = _band_param(
            params, "maxDays", DEFAULT_MAX_DAYS, where, column, strategy, whole=True
        )
        if high_days > MAX_SHIFT_DAYS:
            raise MaskingPolicyError(
                f"{where}: params.maxDays for column {column!r} must be at most {MAX_SHIFT_DAYS}",
                column=column,
                strategy=strategy,
            )
        if high_days - low_days < DEFAULT_MAX_DAYS - DEFAULT_MIN_DAYS:
            raise MaskingPolicyError(
                f"{where}: params.maxDays minus params.minDays for column {column!r} must be "
                f"at least {DEFAULT_MAX_DAYS - DEFAULT_MIN_DAYS} days, the spread of the "
                "default band: a band may widen and never narrow",
                column=column,
                strategy=strategy,
            )
        bands = {"min_days": int(low_days), "max_days": int(high_days)}
    return MaskingRule(
        column=column,
        strategy=strategy,
        secret_env=env_name,
        family=family,
        secret_keyring=keyring,
        **bands,
    )


def _band_param(
    params: Mapping[str, Any],
    name: str,
    floor: int,
    where: str,
    column: str,
    strategy: str,
    *,
    whole: bool = False,
) -> Decimal:
    """A band bound a contract may set: a number (a whole number for days) not below the
    default, which is its floor, since a band may widen and never narrow."""
    raw = params.get(name)
    if raw is None:
        return Decimal(floor)
    kind = "a whole number" if whole else "a number"
    if isinstance(raw, bool) or not isinstance(raw, (int, float, Decimal)):
        raise MaskingPolicyError(
            f"{where}: params.{name} for column {column!r} must be {kind}",
            column=column,
            strategy=strategy,
        )
    value = Decimal(str(raw))
    if not value.is_finite() or (whole and value != value.to_integral_value()):
        raise MaskingPolicyError(
            f"{where}: params.{name} for column {column!r} must be {kind}",
            column=column,
            strategy=strategy,
        )
    if value < floor:
        raise MaskingPolicyError(
            f"{where}: params.{name} for column {column!r} is below {floor}, the floor "
            "of the default band; a band may widen and never narrow",
            column=column,
            strategy=strategy,
        )
    return value


def rules_place(expose: Mapping[str, Any], index: int) -> str:
    """The list in which the author wrote the rule that is at ``index`` of the expose's masking:
    ``policy.privacy.masking``, or from FLUID 0.8 on the one of Forge's extension."""
    if not expose.get("extensions"):
        return "policy.privacy.masking"
    from fluid_build._written_places import place

    return place(expose, "policy", "privacy", "masking", index).rsplit("[", 1)[0]


def masking_rules(
    expose: Optional[Mapping[str, Any]], *, allow_unsupported: bool = False
) -> List[MaskingRule]:
    """The expose's masking rules, validated; ``[]`` when it declares none.

    ``allow_unsupported`` returns a ``k_anonymity`` rule instead of refusing it,
    for ``fluid verify``, which reports it rather than applying it. Raises
    :class:`MaskingPolicyError` for a rule the build cannot apply as written.
    """
    if not isinstance(expose, Mapping):
        return []
    from fluid_build._forge_extensions import refuse_unread

    refuse_unread(expose)
    policy = expose.get("policy") or {}
    privacy = policy.get("privacy") if isinstance(policy, Mapping) else None
    raw_rules = privacy.get("masking") if isinstance(privacy, Mapping) else None
    if not raw_rules:
        return []
    where = f"exposes[{_expose_label(expose)}].policy.privacy.masking"
    if not isinstance(raw_rules, list):
        raise MaskingPolicyError(f"{where} must be a list of rules")
    rules: List[MaskingRule] = []
    seen: Dict[str, str] = {}
    for index, raw in enumerate(raw_rules):
        where = f"exposes[{_expose_label(expose)}].{rules_place(expose, index)}"
        rule = _parse_rule(raw, where, allow_unsupported=allow_unsupported)
        key = rule.column.lower()
        if key in seen:
            raise MaskingPolicyError(
                f"{where}: column {rule.column!r} has two masking rules ({seen[key]} and "
                f"{rule.strategy}); one column lands one way",
                column=rule.column,
                strategy=rule.strategy,
            )
        seen[key] = rule.strategy
        rules.append(rule)
    return rules


def _declared_schema(expose: Mapping[str, Any]) -> List[Mapping[str, Any]]:
    section = expose.get("contract")
    raw = (section.get("schema") if isinstance(section, Mapping) else None) or expose.get("schema")
    if isinstance(raw, Mapping):
        raw = raw.get("fields")
    if not isinstance(raw, list):
        return []
    return [c for c in raw if isinstance(c, Mapping) and c.get("name")]


def rules_not_applied(outputs: Sequence[Mapping[str, Any]]) -> str:
    """Why a DuckDB acquisition build that names ``outputs`` would not apply every rule they
    declare, else ``""``.

    The build treats all its rows, the dead-letter file included, with the rules of its first
    output. A later output may leave some of them out, but a rule that the first one does not
    have in the same form (column, strategy and parameters) would not be applied. Nor would a
    distortion, even in the same form: it is planned from the schema, the invariants and the
    contributor key of the first output. An output that another stage delivers is not counted.
    The runner, ``fluid validate`` and ``fluid plan`` all ask here. Raises
    :class:`MaskingPolicyError` for a rule that cannot be read.
    """
    from ._acquisition_destination import _split_delivered

    landed = _split_delivered(outputs)[0]
    if len(landed) < 2:
        return ""

    def folded(rule: MaskingRule) -> MaskingRule:
        return replace(rule, column=rule.column.lower())

    first = [folded(rule) for rule in masking_rules(landed[0])]
    missing = {
        _expose_label(other): [
            rule.column
            for rule in masking_rules(other)
            if rule.distorting or folded(rule) not in first
        ]
        for other in landed[1:]
    }
    named = [f"{label} ({', '.join(columns)})" for label, columns in missing.items() if columns]
    if not named:
        return ""
    return (
        f"the build would not apply policy.privacy.masking of {', '.join(named)}: it treats all "
        f"its rows with the rules of its first output, {_expose_label(landed[0])}. Give each "
        "masked output a build of its own."
    )


def is_string_type(declared: Any) -> bool:
    """Whether a declared column type can hold a treated value (always a string)."""
    base = re.sub(r"\s*\(.*\)\s*$", "", str(declared or "").strip().lower())
    return base in _STRING_TYPES


def check_declared_types(expose: Mapping[str, Any], rules: Sequence[MaskingRule]) -> None:
    """Refuse a masked column the contract declares with a non-string type.

    A hashed ``customer_id INTEGER`` lands as 64 hex characters: the Glue table
    would declare ``int`` over a string column and Athena would refuse to read
    it. A column the schema does not declare, or declares without a type, is
    not checked here; the landed column still has to exist.
    """
    by_name = {str(c["name"]).lower(): c for c in _declared_schema(expose)}
    for rule in rules:
        if not rule.appliable:
            continue
        declared = by_name.get(rule.column.lower())
        if declared is None or not declared.get("type"):
            continue
        if not is_string_type(declared.get("type")):
            raise MaskingTypeIncompatible(
                f"exposes[{_expose_label(expose)}].contract.schema declares {rule.column!r} as "
                f"{declared.get('type')}, but {rule.strategy} lands it as a string "
                f"({rule.shape_description}). Declare it with a string type: string, or "
                "VARCHAR where schemaPolicy compares the source's own type names.",
                column=rule.column,
                strategy=rule.strategy,
            )


# ── Value functions ─────────────────────────────────────────────────────


def mask_value(
    value: str, *, keep_first: int = DEFAULT_KEEP_FIRST, keep_last: int = DEFAULT_KEEP_LAST
) -> str:
    """``mask``: keep the first and last characters asked for, ``*`` the rest."""
    length = len(value)
    if length <= keep_first + keep_last:
        return MASK_CHAR * length
    hidden = MASK_CHAR * (length - keep_first - keep_last)
    return value[:keep_first] + hidden + value[length - keep_last :]


def hash_value(value: str, *, salt: bytes) -> str:
    """``hash``: lowercase hex SHA-256 of ``salt || value``."""
    return hashlib.sha256(salt + value.encode("utf-8")).hexdigest()


def tokenize_value(value: str, *, key: bytes) -> str:
    """``tokenize``: the ``tokenize_pii`` hook's HMAC-SHA256 token.

    The hook's ``_hmac_token``, repeated rather than imported: a build that merely masks a
    column has no use for the hook package, and the hook resolves its key (and warns about an
    ephemeral one) when it starts, which a masking rule never does.
    ``tests/build_runners/test_masking.py`` pins the two to the same token.
    """
    return hmac.new(key, value.encode("utf-8"), hashlib.sha256).hexdigest()[:TOKEN_HEX_LEN]


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def encrypt_value(value: str, *, key: bytes, column: str) -> str:
    """``encrypt``: ``aesgcm:v1:`` + base64url(nonce || ciphertext || tag)."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    nonce = os.urandom(_NONCE_BYTES)
    sealed = AESGCM(key).encrypt(nonce, value.encode("utf-8"), column.encode("utf-8"))
    return ENCRYPTED_PREFIX + _b64url(nonce + sealed)


def decrypt_value(token: str, *, key: bytes, column: str) -> str:
    """Reverse :func:`encrypt_value`. Raises ``ValueError`` for a malformed token
    and ``cryptography.exceptions.InvalidTag`` for a wrong key or column."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if not token.startswith(ENCRYPTED_PREFIX):
        raise ValueError(f"not an {ENCRYPTED_PREFIX} value")
    body = token[len(ENCRYPTED_PREFIX) :]
    try:
        raw = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))
    except (binascii.Error, ValueError) as exc:
        raise ValueError("the encrypted value is not base64url") from exc
    if len(raw) < _NONCE_BYTES + _TAG_BYTES:
        raise ValueError("the encrypted value is too short to hold a nonce and a tag")
    nonce, sealed = raw[:_NONCE_BYTES], raw[_NONCE_BYTES:]
    # bytes(...): the strict CI gate type-checks without cryptography installed.
    plain = bytes(AESGCM(key).decrypt(nonce, sealed, column.encode("utf-8")))
    return plain.decode("utf-8")


def _decode_encryption_key(text: str) -> Optional[bytes]:
    compact = "".join(text.split())
    try:
        raw = base64.b64decode(
            compact.replace("-", "+").replace("_", "/") + "=" * (-len(compact) % 4),
            validate=True,
        )
    except (binascii.Error, ValueError):
        return None
    return raw if len(raw) in ENCRYPTION_KEY_BYTES else None


#: What each strategy's secret must be: the one place the refusal of an unusable secret reads
#: from, so that it says the same whether the variable is unset, empty, too short or malformed.
_SECRET_REQUIREMENT = {
    HASH: "a salt of at least 16 bytes (openssl rand -hex 32 makes one)",
    TOKENIZE: "a key of at least 32 bytes (openssl rand -hex 32 makes one)",
    ENCRYPT: "the base64 of a 16, 24 or 32-byte AES key (openssl rand -base64 32 makes one)",
}


def _unusable_secret(rule: MaskingRule, env_name: str) -> MaskingSecretMissing:
    """The one refusal for a secret that is unset, empty, too short or not a key. A contract
    names the variable, and it may be someone else's contract: a text that told these apart would
    tell its author whether an unrelated variable is set and roughly how long it is."""
    return MaskingSecretMissing(
        f"masking {rule.strategy} on column {rule.column!r} needs {_SECRET_REQUIREMENT[rule.strategy]} "
        f"in the environment variable {env_name}, which is unset, empty or not usable. Refusing to "
        f"land the column untreated: set {env_name} in the build's environment (a CI credential, "
        "never the contract).",
        column=rule.column,
        strategy=rule.strategy,
    )


def _read_secret(rule: MaskingRule, environ: Mapping[str, str]) -> bytes:
    """The salt or key ``rule`` names, as bytes. Never puts the value in an error."""
    env_name = rule.secret_env or ""
    text = environ.get(env_name, "")
    if not text:
        raise _unusable_secret(rule, env_name)
    if rule.strategy == ENCRYPT:
        key = _decode_encryption_key(text)
        if key is None:
            raise _unusable_secret(rule, env_name)
    else:
        key = text.encode("utf-8")
        floor = MIN_SALT_BYTES if rule.strategy == HASH else MIN_TOKENIZATION_KEY_BYTES
        if len(key) < floor:
            raise _unusable_secret(rule, env_name)
    # Exact-value log redaction for the rest of the process, so a value that
    # reaches a log line by any route is masked by value.
    from fluid_build.observability.secret_redactor import register_secret

    register_secret(text)
    return key


def _value_function(rule: MaskingRule, secret: Optional[bytes]) -> Callable[[str], str]:
    if rule.strategy == MASK:
        first, last = rule.keep_first, rule.keep_last
        return lambda value: mask_value(value, keep_first=first, keep_last=last)
    if secret is None:  # pragma: no cover - _read_secret raised already
        raise MaskingSecretMissing(f"no secret resolved for {rule.column!r}")
    if rule.strategy == HASH:
        return lambda value: hash_value(value, salt=secret)
    if rule.strategy == TOKENIZE:
        return lambda value: tokenize_value(value, key=secret)
    column = rule.column
    return lambda value: encrypt_value(value, key=secret, column=column)


# ── Landing ─────────────────────────────────────────────────────────────


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def require_udf_dependencies() -> None:
    """Refuse, naming the extra to install, when DuckDB cannot register the UDFs.

    DuckDB's ``create_function`` needs numpy even for a native (row at a time)
    UDF, and the ``duckdb`` wheel lists numpy only under its ``all`` extra, so an
    environment whose DuckDB came from ``pip install duckdb`` or ``dbt-duckdb``
    has none. Without this check the run fails at :meth:`LandingMasker.install` with DuckDB's own
    "'numpy' is required for this operation", after the run has opened.
    Upstream: duckdb/duckdb#17052 (the requirement arrived in 1.2.2) and
    duckdb/duckdb-python#538 (an open PR that would limit it to vectorized
    UDFs). ``import numpy`` is what DuckDB itself attempts, so a numpy that is
    installed but broken is refused here too, with its own error.
    """
    try:
        importlib.import_module("numpy")
    except ImportError as exc:
        raise MaskingDependencyMissing(
            f"masking at landing needs numpy, which could not be imported ({exc}): DuckDB "
            "applies each masking strategy as a Python UDF, and its create_function requires "
            "numpy, which the duckdb package does not install. Install the local extra: "
            "pip install 'data-product-forge[local]'. Nothing was landed."
        ) from exc


@dataclass
class LandingMasker:
    """The masking a build applies: rules plus the functions that apply them.

    The secrets live only inside ``_functions``' closures (and the distortion plan's keys),
    and neither the dataclass ``repr`` nor :meth:`facet` shows them. String strategies are
    DuckDB UDFs; ``scale``, ``shift`` and ``permute`` are SQL layers of a
    :class:`~fluid_build.distortion._apply.DistortionPlan`, which keep the column's type.
    """

    expose_id: str
    rules: Tuple[MaskingRule, ...]
    _functions: Dict[str, Callable[[str], str]] = field(default_factory=dict, repr=False)
    _plan: Any = field(default=None, repr=False)

    @classmethod
    def for_expose(
        cls,
        expose: Optional[Mapping[str, Any]],
        *,
        cursor_field: Optional[str] = None,
        environ: Optional[Mapping[str, str]] = None,
        contract: Optional[Mapping[str, Any]] = None,
    ) -> Optional["LandingMasker"]:
        """Everything that can be refused before a byte moves. ``None``: no rules.

        ``cursor_field`` is the incremental cursor, which cannot be masked: the
        next run filters the source on the landed maximum. ``contract`` is the whole
        contract, which the distortion rules are planned from: a family spans exposes.
        """
        rules = masking_rules(expose)
        if expose is None:
            return None
        if rules:
            check_declared_types(expose, rules)
        _refuse_masked_cursor(rules, cursor_field)
        env = os.environ if environ is None else environ
        label = _expose_label(expose)
        plan = _distortion_plan_for(contract, label, env)
        if contract:
            require_distortion_planned(rules, plan, label)
        if not rules and plan is None:
            return None
        _refuse_distorted_cursor(plan, label, cursor_field)
        return cls(
            expose_id=label,
            rules=tuple(rules),
            _functions=_string_functions(rules, env),
            _plan=plan,
        )

    def _udf_name(self, index: int) -> str:
        # Per expose: two exposes with string rules share one connection (``fluid mask``),
        # and a function of one name would give the second expose the first one's secret.
        scope = hashlib.sha256(self.expose_id.encode("utf-8")).hexdigest()[:8]
        return f"{_UDF_PREFIX}{scope}_{index}"

    def _string_rules(self) -> List[Tuple[int, MaskingRule]]:
        return [(i, r) for i, r in enumerate(self.rules) if not r.distorting]

    @property
    def needs_udfs(self) -> bool:
        return bool(self._string_rules())

    def install(self, con: Any) -> None:
        """Register one scalar UDF per string rule on ``con`` (VARCHAR in, VARCHAR out).

        DuckDB's default null handling passes NULL through untouched. ``encrypt``
        is registered with ``side_effects`` so DuckDB never folds two calls
        into one: each value gets its own nonce. Without numpy this raises
        :class:`MaskingDependencyMissing` before registering anything.
        """
        if not self.needs_udfs:
            return
        require_udf_dependencies()
        for index, rule in self._string_rules():
            con.create_function(
                self._udf_name(index),
                self._functions[rule.column],
                ["VARCHAR"],
                "VARCHAR",
                side_effects=rule.strategy == ENCRYPT,
            )

    def landed_columns(self, con: Any, select_sql: str, stream: str) -> Dict[str, str]:
        """Each rule's column as the stream spells it; refuses a missing one."""
        described = con.execute(f"DESCRIBE {select_sql}").fetchall()
        names = {str(row[0]).lower(): str(row[0]) for row in described}
        resolved: Dict[str, str] = {}
        for rule in self.rules:
            actual = names.get(rule.column.lower())
            if actual is None:
                raise MaskingColumnMissing(
                    f"exposes[{self.expose_id}].policy.privacy.masking names column "
                    f"{rule.column!r}, which stream {stream!r} does not have (it has "
                    f"{', '.join(sorted(names.values())) or 'no columns'}). Fix the rule or the "
                    "source; nothing was landed.",
                    column=rule.column,
                    strategy=rule.strategy,
                )
            resolved[rule.column] = actual
        return resolved

    def distorted(self, con: Any, select_sql: str) -> str:
        """``select_sql`` with its distortion layers (itself when the expose has none)."""
        if self._plan is None:
            return select_sql
        from fluid_build.distortion._keys import DistortionError

        try:
            return str(self._plan.layer(con, self.expose_id, select_sql))
        except DistortionError as exc:
            raise MaskingPolicyError(str(exc)) from None

    @property
    def has_distortion(self) -> bool:
        """Whether a distortion plan is active: an engine message may then hold a distorted
        value, so a run record keeps :func:`~fluid_build.distortion._apply.safe_message`."""
        return self._plan is not None

    def check_before_landing(self, con: Any, select_sql: str, stream: str) -> None:
        """Refuse what the stream's records cannot take (a missing column, a type a distortion
        cannot keep, a rule of the expose that held on the source and fails on the distorted
        records), so a run with several streams refuses before the first one lands. Nothing it
        builds outlives the call."""
        if self._plan is None:
            return
        self.landed_columns(con, select_sql, stream)
        try:
            distorted = self.distorted(con, select_sql)
            self._check_rules(con, select_sql, distorted)
        finally:
            self._plan.close(con)

    def _check_rules(self, con: Any, source_sql: str, distorted_sql: str) -> None:
        """Measure the expose's own executable rules on the source and on the distorted
        records; refuse, naming the id, one that held and now fails."""
        from fluid_build.data_rules import _compile
        from fluid_build.distortion._apply import measure_rule

        rules = [
            r
            for r in _compile.compile_rules(self._plan.contract, dialect="duckdb")
            if r.expose == self.expose_id
            and r.status == _compile.EXECUTABLE
            and r.counts is not None
            and not r.reads
        ]
        if not rules:
            return
        views = {"source": "__fluid_landing_source", "distorted": "__fluid_landing_distorted"}
        con.execute(f'CREATE OR REPLACE TEMP VIEW "{views["source"]}" AS {source_sql}')
        con.execute(f'CREATE OR REPLACE TEMP VIEW "{views["distorted"]}" AS {distorted_sql}')
        broken: List[str] = []
        try:
            for rule in rules:
                if not measure_rule(con, rule, lambda _e: f'"{views["source"]}"'):
                    continue
                if not measure_rule(con, rule, lambda _e: f'"{views["distorted"]}"'):
                    broken.append(rule.id)
        finally:
            for view in views.values():
                con.execute(f'DROP VIEW IF EXISTS "{view}"')
        if broken:
            raise MaskingPolicyError(
                f"exposes[{self.expose_id}]: the distorted records would break "
                f"{len(broken)} rule(s) that held on the source: {', '.join(sorted(set(broken)))}"
                "; nothing was written"
            )

    def projection(self, select_sql: str, columns: Mapping[str, str], con: Any = None) -> str:
        """``select_sql`` with every masked column replaced by its treated value.

        ``con`` is needed when the expose has a distortion rule: its layers read the
        records' types.
        """
        if self._plan is not None:
            if con is None:  # pragma: no cover - the runner always passes it
                raise MaskingPolicyError("a distortion is applied on a connection")
            select_sql = self.distorted(con, select_sql)
        replaced = []
        for index, rule in self._string_rules():
            ident = _quote_ident(columns.get(rule.column, rule.column))
            replaced.append(f"{self._udf_name(index)}(CAST({ident} AS VARCHAR)) AS {ident}")
        if not replaced:
            return select_sql
        return f"SELECT * REPLACE ({', '.join(replaced)}) FROM ({select_sql})"

    def facet(self) -> Dict[str, Any]:
        """``facets.masking`` of the run record."""
        columns: Dict[str, Any] = {}
        for rule in self.rules:
            if rule.distorting and self._plan is not None:
                kind, label = self._plan.columns(self.expose_id).get(
                    _nfc_name(rule.column), (rule.strategy, rule.family or "")
                )
                columns[rule.column] = {"strategy": kind, "family": label}
            else:
                columns[rule.column] = rule.describe()
        if self._plan is not None:
            for column, (kind, label) in self._plan.columns(self.expose_id).items():
                columns.setdefault(column, {"strategy": kind, "family": label})
        return {"applied": "at_landing", "expose": self.expose_id, "columns": columns}


def _refuse_masked_cursor(rules: Sequence[MaskingRule], cursor_field: Optional[str]) -> None:
    """Refuse a masking rule on the incremental cursor: the next run filters the source on the
    landed maximum, so a treated value would break it."""
    if not cursor_field:
        return
    for rule in rules:
        if rule.column.lower() == cursor_field.lower():
            raise MaskingPolicyError(
                f"column {rule.column!r} is the incremental cursor_field; masking it "
                "would make the next run filter the source on a treated value. Mask "
                "another column or use another cursor.",
                column=rule.column,
                strategy=rule.strategy,
            )


def _distortion_plan_for(
    contract: Optional[Mapping[str, Any]], label: str, env: Mapping[str, str]
) -> Any:
    """The contract's distortion plan when it applies to expose ``label``, else ``None``."""
    plan = _distortion_plan(contract, label, env) if contract else None
    if plan is not None and not plan.applies_to(label):
        return None
    return plan


def _refuse_distorted_cursor(plan: Any, label: str, cursor_field: Optional[str]) -> None:
    """Refuse an incremental cursor a distortion changes (a rule on it, or a column recomputed
    from one)."""
    if not cursor_field or plan is None:
        return
    for column in plan.columns(label):
        if column.lower() == cursor_field.lower():
            raise MaskingPolicyError(
                f"exposes[{label}]: the incremental cursor "
                f"{cursor_field!r} is changed by a distortion (a rule on it, or a "
                "column recomputed from one): the next run filters the source on the "
                "landed maximum, so it cannot be distorted",
                column=column,
                strategy="distortion",
            )


def _string_functions(
    rules: Sequence[MaskingRule], env: Mapping[str, str]
) -> Dict[str, Callable[[str], str]]:
    """The value function of each string (non distorting) rule, keyed by column."""
    functions: Dict[str, Callable[[str], str]] = {}
    for rule in rules:
        if rule.distorting:
            continue
        secret = _read_secret(rule, env) if rule.secret_env else None
        functions[rule.column] = _value_function(rule, secret)
    return functions


def require_distortion_planned(rules: Sequence[MaskingRule], plan: Any, label: str) -> None:
    """Refuse a distortion rule the ``plan`` does not carry for expose ``label``.

    The plan is read by a string ``exposeId``; an expose spelled another way (an ``id``, a
    number) gets none, and its scale, shift or permute rules would be skipped with the source
    values landed. A landing never goes on without every one of them in its plan.
    """
    distorting = [r for r in rules if r.distorting]
    if not distorting:
        return
    planned = plan.columns(label) if plan is not None else {}
    for rule in distorting:
        if _nfc_name(rule.column) not in planned:
            raise MaskingPolicyError(
                f"exposes[{label}].policy.privacy.masking: the {rule.strategy} rule on column "
                f"{rule.column!r} has no place in the distortion plan, so it would not be "
                "applied. The expose needs a string `exposeId` (an `id` or a number is not "
                "read); nothing was landed.",
                column=rule.column,
                strategy=rule.strategy,
            )


def _nfc_name(name: str) -> str:
    import unicodedata

    return unicodedata.normalize("NFC", name)


def _distortion_plan(contract: Mapping[str, Any], landed: str, environ: Mapping[str, str]) -> Any:
    """The contract's :class:`DistortionPlan` for landing ``landed``, or ``None``. A distortion
    that cannot be applied is a masking refusal, with the secret's variable named."""
    from fluid_build.distortion._keys import DistortionError, DistortionSecretMissing

    try:
        from fluid_build.distortion._apply import DistortionPlan

        return DistortionPlan.build(contract, landed=landed, environ=environ)
    except DistortionSecretMissing as exc:
        raise MaskingSecretMissing(str(exc)) from None
    except DistortionError as exc:
        raise MaskingPolicyError(str(exc)) from None


def secret_columns(expose: Optional[Mapping[str, Any]]) -> FrozenSet[str]:
    """The lower-cased names of the columns that the contract masks or restricts."""
    try:
        names = [rule.column for rule in masking_rules(expose, allow_unsupported=True)]
    except MaskingPolicyError:
        names = []  # the build refuses the rule on its own
    policy = (expose or {}).get("policy")
    authz = policy.get("authz") if isinstance(policy, Mapping) else None
    restrictions = authz.get("columnRestrictions") if isinstance(authz, Mapping) else None
    for restriction in restrictions if isinstance(restrictions, list) else []:
        columns = restriction.get("columns") if isinstance(restriction, Mapping) else None
        names += [str(name) for name in (columns if isinstance(columns, list) else [])]
    return frozenset(name.lower() for name in names)


def masked_column_types(expose: Optional[Mapping[str, Any]]) -> Dict[str, str]:
    """``{column (lower-cased): "VARCHAR"}`` for the columns a build would treat.

    For the schema fingerprint: the declared schema describes what LANDS, so a
    masked column is compared as the string it becomes. An invalid rule yields
    nothing here; the build refuses it on its own.
    """
    try:
        rules = masking_rules(expose)
    except MaskingPolicyError:
        return {}
    return {rule.column.lower(): "VARCHAR" for rule in rules if rule.appliable}
