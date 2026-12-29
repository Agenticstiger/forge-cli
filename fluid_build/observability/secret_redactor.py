# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Central logging redaction for secret-like values.

Two layers, in this order:

1. **Exact-value masking** (:func:`redact_known_values`) — every credential the
   process actually *holds* is registered here and removed from a log line by
   literal substring match. Delimiter-agnostic by construction: it cannot
   truncate, because it never has to guess where the value ends.
2. **Pattern masking** (:func:`redact_secret_text`'s regex chain) — the
   secondary net for values we do NOT hold (a credential echoed by a
   third-party library, a provider error body, an operator's pasted string).

Layer 1 is the design borrowed from `misprint <https://pypi.org/project/misprint>`_,
which masks by exact string as well as by pattern, and matches how Pydantic
Logfire's scrubber treats known values. It exists because layer 2 alone is
*structurally* unable to be correct: an assignment regex has to terminate the
value somewhere, and every candidate terminator (``;`` ``,`` ``}`` ``]``
space ``"`` ``&``) is a character a password may legally contain, so any
choice tail-leaks some real secret. Widening the terminator set does not fix
that — it only moves the leak and costs precision elsewhere. Registering the
literal does fix it.

Layer 2's terminator set is therefore deliberately left at the long-shipped
one. Callers that hold a credential MUST register it (see :func:`register_secret` /
:func:`register_secrets_from_environ`) rather than rely on the pattern layer.

Both layers read a text that holds ESC or a C1 control four ways
(:func:`redact_through_terminal_readings`): as written, as a terminal shows it,
as a viewer that drops the sequences it knows shows it, and as strip-ansi shows it. A colour glued to a
key (``\\x1b[31mPASSWORD=``) or a key split by one (``pass\\x1b[0mword=``) is no
key to a pattern as written, and the plain key to a person. A secret any reading
shows is masked; every other byte, control sequences included, stays as written.
"""

from __future__ import annotations

import functools
import logging
import os
import re
import threading
import traceback
from bisect import bisect_left
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from fluid_build.observability.spoken_names import (
    give_spoken_names_back,
    join_spoken_names,
    names_an_argument,
)
from fluid_build.observability.sql_credentials import mask_sql_credentials, sets_an_argument

if TYPE_CHECKING:
    from fluid_build.observability._terminal_text import Reading

# The key names whose ``key=value`` / ``key: value`` VALUE is a credential: one
# vocabulary for the assignment rule and the placeholder rule below.
_CREDENTIAL_KEY_WORDS = (
    # the separators are optional, so the camelCase names of a JSON body or an SDK's repr
    # (``SecretAccessKey``, ``SessionToken``, ``clientSecret``) are the same keys
    r"api[_-]?key|authorization|aws_secret_access_key|secret[_.-]?access[_.-]?key|secret[_.-]key|"
    r"client[_-]?secret|credentials?|oauth[_-]?token|password|passphrase|"
    r"private[_-]?key(?:_passphrase)?|session[_-]?token|secret|token|"
    # the secret an AWS Secrets Manager response carries (``SecretString=...``)
    r"secret[_-]?string|"
    # PagerDuty's Events API key, by its two names
    r"routing[_-]?key|integration[_-]?key|genie[_-]?key|"
    # the short spelling of a password, and the keys that sign (``pwd`` is a dict-key name only:
    # as an assignment it would eat the text after ``MYSQL_PWD=<value>``)
    r"passwd|signing[_-]?key|hmac[_-]?key|"
    # the secret a keyed distortion (scale, shift, permute) draws its parameters from
    r"distortion[_-]?key|"
    # the keys of an Azure connection string
    r"account[_-]?key|shared[_-]?access[_-]?(?:key|signature)|"
    # the variables the database clients read a password from
    r"pgpassword|mysql_pwd|"
    # the whole-word names of :data:`_SENSITIVE_KEY_WORDS` (``DB_PASS``, ``X_PW``, ``X_SALT``, a
    # personal access token's ``GITHUB_PAT``), each only after a name it ends (``DB_``, ``db``,
    # ``DB-``, ``datasource.``): alone it is ordinary text (dbt's ``PASS=5`` summary, ``pass: true``,
    # ``does not pass: ...``), and a word inside another one (``BYPASS``, ``COMPASS``, ``PATH``)
    # has no word boundary
    r"(?<=[A-Za-z0-9_.-])(?:pass|pat|pw|salt)"
)
#: The names of :func:`_wider_rules`: those, and more.
_WIDER_KEY_WORDS = (
    # The letter of a written line break (``\\n``) is no name before one of the short words
    # (``pass: true``), unless the word has a capital, as a variable does (``PASS=...``).
    _CREDENTIAL_KEY_WORDS.replace(r"(?:pass|", r"(?:(?<!\\[nrt])|(?-i:(?=[A-Z])))(?:pass|")
    # the names of several capitalised words in a request of an AWS client: ``AccessToken``,
    # ``RandomPassword``, ``adminUserPassword``. Not any ``...Token``: ``NextToken`` turns a page.
    + r"|secret[_-]?binary|(?:access|refresh|rotation)[_-]?token|"
    r"(?-i:[A-Za-z][A-Za-z0-9]{0,63}?(?:Password|Passphrase|ClientSecret|AccessToken|RefreshToken))|"
    # a signed statement of who somebody is, which a service takes for a login
    r"saml[_-]?(?:assertion|response)"
)

_REDACTED = "***REDACTED***"
# What the provider loggers write for a known value while their patterns still run: one
# alphanumeric token with no space, ``;``, ``,``, ``}`` or ``]`` in it, so an assignment
# whose value holds it is masked whole (a glued tail included), and it is turned into the
# logger's own placeholder at the end. ``[REDACTED]`` itself ends an assignment at its ``]``.
KNOWN_VALUE_SENTINEL = "REDACTEDKNOWNVALUE0"
# Substring-match list: a mapping/env key is sensitive when any entry is
# a substring of the lower-cased key name. Keep alphabetically sorted.
_SENSITIVE_KEY_PARTS = (
    "account_key",
    "accountkey",
    "api_key",
    "apikey",
    # Bare ``auth`` — a dict key literally named ``auth`` carries the
    # credential (e.g. a ``Basic <base64>`` header value). Symmetric with the
    # Snowflake twin's exact-match ``"auth"`` in SENSITIVE_KEYS. Substring
    # matching also covers ``oauth``/``authorization``, and ``authn``, ``authz``
    # and ``author``, whose values are modes and names: a value under one is
    # masked where it stands, and the literal registry leaves it out only when it
    # is a known mode word (``_names_auth_mode``, ``AUTH_MODE_WORDS``), since a
    # literal is masked wherever its letters appear.
    "auth",
    "auth_token",
    "authorization",
    "aws_access_key",
    "aws_secret_key",
    "azure_sas_token",
    "bearer",
    "client_secret",
    # ``conn_str`` / ``connection_url`` — ODBC / JDBC connection strings whose
    # value embeds the password (``Pwd=...``). Mirror the Snowflake twin's
    # ``conn_str`` / ``connection_url`` keys so the two layers stay symmetric.
    "conn_str",
    "connection_string",
    "connection_url",
    # the camelCase spelling of a connection string (``connectionString``), whose value
    # embeds the password
    "connectionstring",
    "credential",
    "distortion_key",
    "distortionkey",
    "hmac_key",
    "hmackey",
    # Opsgenie's key, and the camelCase spellings of PagerDuty's two (a JSON body's
    # ``routingKey``, an options map's ``integrationKey``)
    "genie_key",
    "geniekey",
    # PagerDuty's Events API key (``routing_key`` in the request, the integration key)
    "integration_key",
    "integrationkey",
    # ``sasl.jaas.config`` (incl. the connector's ``iceberg.kafka.sasl.jaas.config``)
    # carries the SASL password/token inside the value, but the key name has no
    # other sensitive substring — so the substring matcher misses it without this
    # part. Wholesale-masks the whole JAAS string (RFC-streaming-extension §6.8).
    "jaas",
    "jwt",
    "mysql_pwd",
    "oauth_token",
    "passwd",
    "password",
    "passphrase",
    "private_key",
    # ``privateKey``, a key's PEM in a camelCase document
    "privatekey",
    "routing_key",
    "routingkey",
    # ``SAMLAssertion``, ``SAMLResponse``: a signed statement a service takes for a login
    "saml_assertion",
    "saml_response",
    "samlassertion",
    "samlresponse",
    "secret",
    "shared_access_key",
    "sharedaccesskey",
    "shared_access_signature",
    "sharedaccesssignature",
    "session_token",
    "signing_key",
    "signingkey",
    "token",
)
# Names that are a credential's only as the WHOLE key (lower case, every character that is not a
# letter or a digit dropped): as parts they would match ``monkey``, ``primary_key`` and
# ``signature``. ``pwd`` is the short spelling of a password; ``key`` and ``sig`` alone name the
# secret in a signed request.
# The two headers that carry a session are read the same way.
_SENSITIVE_KEY_NAMES = frozenset({"cookie", "key", "pwd", "setcookie", "sig"})
# Of those, the ones whose value is NOT registered as a secret literal: a bare ``key`` holds an
# identifier as often as a secret, and every later line would have that identifier masked.
_AMBIGUOUS_KEY_NAMES = frozenset({"cookie", "key", "setcookie", "sig"})
# Words that name a credential only as a whole word of the key (split on every character
# that is not a letter or a digit): ``DB_PASS``, ``db-pw``, ``SALT`` and ``GITHUB_PAT`` (a personal
# access token, as ``--github-pat`` and the ``_PAT`` credential suffix of ``protected_env`` read
# it), but not ``PASSED_ROWS``, ``BYPASS_CACHE``, ``SALTY``, ``PATH`` or ``PATTERN``. A short
# password name is still a password. A ``dsn`` is not one of them: its value is a URL or a
# connection string, whose password the URL, connection-string and ``key=value`` rules mask with
# the host kept, which an operator needs to read.
_SENSITIVE_KEY_WORDS = frozenset({"pass", "pat", "pw", "salt"})
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]")
# Words that start with ``auth`` and name a MODE or a person, not a credential: ``authn`` and
# ``authz`` (a contract's authentication and authorization modes: ``custom``, ``none``, ``iam``,
# ``jwt``, ...), ``authenticator`` (a driver's mode: ``externalbrowser``) and ``author``.
# ``authorization`` and ``authentication`` are not among them: either can hold a credential (a
# header), and ``authorization`` has a part of its own above. A key is a mode key only when such a
# word is its LAST word: ``authn`` and ``snowflake_authenticator`` are modes, ``authn_data``,
# ``authentication_header`` and ``okta_authn_cookie`` hold what they name. A word outside the list
# (``authority``, ``authorizer``) names no mode: its key is registered as before. A value under a
# mode key is left out of the registry only when it is a known mode word (``AUTH_MODE_WORDS``);
# any other value is registered and masked. Adapted from gitleaks, whose generic-api-key rule keeps
# ``auth`` as a keyword and then rejects a match that holds ``author``.
_AUTH_MODE_WORD_RE = re.compile(r"authn|authz|authenticator|author")
# ``auth``, ``oauth``, ``authentication`` and ``authorization``, followed by one of the qualifiers
# below as the LAST two words of a key, name a mode too: ``auth_type``, ``authMode``,
# ``oauth_flow``, ``rest.auth.type``, ``authorization_type``.
_AUTH_WORDS = frozenset({"auth", "authentication", "authorization", "oauth"})
_AUTH_MODE_QUALIFIERS = frozenset({"flow", "method", "mode", "scheme", "type"})
#: The values a mode key may hold without the value being registered as a secret. A mode is a word
#: of ordinary text (``custom``, ``none``), which an exact-match mask would rewrite wherever its
#: letters appear (``customer``). A pinned list, compared on the value stripped and lower-cased
#: (:func:`is_auth_mode_word`), in three parts: the ``policy.authn`` values of the contract schema
#: (a test reads them from every bundled schema, so a value added there fails it until it is added
#: here), the ``authenticator`` values of the Snowflake connector and provider, and the plain
#: words for an authentication scheme (``pat`` is a personal access token's). Any other value
#: under a mode key is registered, like one under ``password``.
AUTH_MODE_WORDS = frozenset(
    {
        # the contract schema's policy.authn
        "api_key",
        "custom",
        "iam",
        "jwt",
        "none",
        "oauth2",
        "oidc",
        # the authenticator values of the Snowflake connector and provider
        "externalbrowser",
        "oauth",
        "oauth_authorization_code",
        "oauth_client_credentials",
        "programmatic_access_token",
        "snowflake",
        "snowflake_jwt",
        "username_password_mfa",
        "workload_identity",
        # plain words for an authentication scheme
        "basic",
        "bearer",
        "digest",
        "pat",
    }
)
# Words that name a credential although the key list above does not: a key that ends in a mode
# word after one of them (``creds_authn``, ``otp_authn``, ``cookie_authn``) is registered as before.
_AUTH_SCOPE_CREDENTIAL_WORDS = frozenset(
    {
        "bearer",
        "cookie",
        "cookies",
        "cred",
        "creds",
        "hmac",
        "otp",
        "passcode",
        "priv",
        "private",
        "sas",
        "session",
        "signature",
        "totp",
    }
)
# A capital that starts a word of two or more letters (``authType``), not a one-letter suffix
# (``authN``).
_CAMEL_BOUNDARY_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z][a-z])")
# A JWT, JWS or JWE in compact form (RFC 7519, RFC 7515 §7.1, RFC 7516 §7.1):
# base64url segments joined by ``.``, the first of them the protected header, a JSON
# object. Every JOSE library writes that object as ``{"``, which base64url-encodes to
# ``eyJ``, so this rule anchors there, as gitleaks' ``jwt`` rule (``ey``) and
# detect-secrets' ``JwtTokenDetector`` (``eyJ``) do. A JWS has a payload and a
# signature after the header, a JWE an encrypted key, IV, ciphertext and tag. The
# second segment may be empty: a JWE with direct encryption has no encrypted key
# (``header..iv.ciphertext.tag``), and a detached JWS has no payload. The rule starts
# where no base64url character precedes ``eyJ``; ``\b`` also matched after every ``-``,
# which made the scan quadratic on ``eyJ-eyJ-…``. A header glued to a word
# (``x-eyJ…``, ``token_eyJ…``) is :data:`_JWT_RE`'s.
_JWT_ANCHORED_RE = re.compile(
    r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]*\.[A-Za-z0-9_-]+"
    r"(?:\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)?"
)
# Two-segment JWT (header.payload, no signature). Anchored on the ``eyJ``
# base64url prefix of the JSON ``{"`` header so we don't redact arbitrary
# dotted identifiers. Complements ``_JWT_ANCHORED_RE``, which needs three segments.
# It starts where :data:`_JWT_ANCHORED_RE` does, for the same reason.
_JWT_TWO_SEGMENT_RE = re.compile(r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")
# A run of 12 or more characters and every dotted segment after it, empty ones included
# (a JWE has five), masked from the first segment that holds a JOSE header
# (:func:`_mask_if_jose`): one
# written with a space or a newline (``{ "`` encodes to ``eyA``, ``{\n`` to ``ewo``;
# trufflehog's JWT detector anchors on ``ewogIC`` for these), or one glued to a word
# (``token_eyJ…``, ``x-eyJ…``), where the two ``eyJ`` rules do not start. It used to
# mask any three runs of 12 or more unseen, and a fully qualified table name is three:
# ``fluid apply`` printed ``table=***REDACTED***`` for
# ``northwind_towers.bronze_smart_meters.smart_meters`` and the name of the next table,
# whose last part had 11 characters. A run starts where no base64url character
# precedes it, for the reason given above (``a-a-a-…``).
_JWT_RE = re.compile(r"(?<![A-Za-z0-9_-])[A-Za-z0-9_-]{12,}(?:\.[A-Za-z0-9_-]*)+")
# How many places inside one segment :func:`_mask_if_jose` tries as the start of a glued
# header. Bounded, so a segment of many cannot cost a decode each.
_GLUED_HEADER_TRIES = 6
_BEARER_RE = re.compile(r"(?i)\b(Bearer\s+)([^\s,;]+)")
# An ``Authorization: Basic <base64 user:password>`` header in plain text: the credential
# follows the word ``Basic``, which the assignment pattern would take for the value.
_BASIC_AUTH_RE = re.compile(r"(?i)(\bAuthorization\s*[:=]\s*['\"]?Basic\s+)([A-Za-z0-9+/=_\-]{4,})")
# SECURITY_REVIEW S-010: provider-specific token shapes. These don't
# need surrounding assignment syntax — the string itself is distinctive
# enough that any leak is a leak. Order matters: more-specific first so
# we don't accidentally strip everything after a prefix match.
_STRIPE_KEY_RE = re.compile(r"\b[sr]k_(?:live|test)_[A-Za-z0-9]{16,}")
_GITHUB_TOKEN_RE = re.compile(r"\bgh[oprsu]_[A-Za-z0-9]{30,}|\bgithub_pat_[A-Za-z0-9_]{20,}")
# Provider API-key shapes. Regexes follow the standard detect-secrets /
# gitleaks rule prefixes (OpenAI ``sk-``, Anthropic ``sk-ant-``, AWS
# ``AKIA``/``ASIA``, GCP ``AIza``, Slack ``xox*``, HuggingFace ``hf_``,
# Replicate ``r8_``, GitLab ``glpat-``, Vercel ``vc_``, Tavily ``tvly-``,
# Brave ``BSA``). A leak of any of these is a leak regardless of
# surrounding assignment syntax.
#
# Anthropic must run before OpenAI: ``sk-ant-...`` is a strict prefix of
# the looser OpenAI ``sk-...`` shape, so the more specific pattern goes
# first to keep the redacted span tight.
_SIGNED_URL_SIG_RE = re.compile(r"(?i)(?<=[?&]sig=)[A-Za-z0-9%_\-]{16,256}")
_TELEGRAM_BOT_TOKEN_RE = re.compile(r"\bbot[0-9]{6,12}:[A-Za-z0-9_\-]{30,64}")
_PROVIDER_KEY_RES = (
    re.compile(r"\bsk-ant-[A-Za-z0-9-]{30,}"),  # Anthropic
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}"),  # OpenAI (incl. sk-proj-/sk-svcacct-/sk-admin-)
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),  # AWS access key id
    # GCP API key, with no ``\b`` before it, as for Databricks below: after ``_``
    # (``GOOGLE_API_KEY_AIza...``) or ``%3D`` there is a word character before the ``A``.
    re.compile(r"AIza[0-9A-Za-z_\-]{35}"),
    re.compile(r"\bxox[abprs]-[0-9A-Za-z-]{10,}"),  # Slack token
    # A Slack incoming webhook: the URL is the secret, whoever holds it can post to the channel.
    re.compile(
        r"(?i)\bhttps?://hooks\.slack\.com/(?:services|workflows|triggers)/[A-Za-z0-9/_-]{8,256}"
    ),
    # Incident-service integration URLs, whose path holds the integration key (an alert
    # route's webhook connection): Zenduty's Generic Integration and its legacy events API,
    # PagerDuty's Events integration URLs (US and EU).
    re.compile(
        r"(?i)\bhttps?://(?:events\.zenduty\.com/integration|(?:www\.)?zenduty\.com/api/events)"
        r"/[A-Za-z0-9/_-]{8,256}"
    ),
    re.compile(
        r"(?i)\bhttps?://events(?:\.eu)?\.pagerduty\.com/(?:x-ere|integration)/[A-Za-z0-9/_-]{8,256}"
    ),
    # Opsgenie's API key as its Authorization header carries it.
    re.compile(r"(?i)\bGenieKey\s{1,8}[A-Za-z0-9-]{20,128}"),
    # Incoming webhooks whose URL is the secret: Microsoft Teams (the Workflows and the
    # Office 365 connector forms) and Discord.
    re.compile(
        r"(?i)\bhttps?://[a-z0-9.\-]{1,100}\.webhook\.office(?:365)?\.com/[A-Za-z0-9/_@.\-]{8,512}"
    ),
    re.compile(r"(?i)\bhttps?://outlook\.office(?:365)?\.com/webhook/[A-Za-z0-9/_@.\-]{8,512}"),
    re.compile(
        r"(?i)\bhttps?://(?:(?:canary|ptb)\.)?discord(?:app)?\.com/api(?:/v\d{1,2})?/webhooks/"
        r"\d{5,25}/[A-Za-z0-9_\-]{20,128}"
    ),
    # A Telegram bot token, which a Bot API URL (``api.telegram.org/bot<token>/sendMessage``)
    # carries in its path.
    _TELEGRAM_BOT_TOKEN_RE,
    # A signed URL's signature (``sig=``): it alone lets the holder post to a Teams Workflows
    # webhook (``*.logic.azure.com/workflows/...``, ``*.api.powerplatform.com/...``) or read an
    # Azure SAS URL. The URL around it is kept.
    _SIGNED_URL_SIG_RE,
    # An AWS Signature Version 4 ``Authorization`` value: the access key id, the signed headers
    # and the signature, which a request object's ``repr`` prints with the header.
    re.compile(
        r"(?i)\bAWS4-HMAC-SHA256\s{1,8}Credential=[^\s,'\"]{1,256}"
        r"(?:,\s{0,8}SignedHeaders=[^\s,'\"]{1,512})?(?:,\s{0,8}Signature=[0-9a-f]{16,128})?"
    ),
    re.compile(r"\bhf_[A-Za-z0-9]{30,}"),  # HuggingFace
    re.compile(r"\br8_[A-Za-z0-9]{30,}"),  # Replicate
    re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}"),  # GitLab PAT
    re.compile(r"\bvc_[A-Za-z0-9]{20,}"),  # Vercel
    re.compile(r"\btvly-[A-Za-z0-9_-]{16,}"),  # Tavily (incl. tvly-dev-…) search key
    re.compile(r"\bBSA[A-Za-z0-9_-]{20,}"),  # Brave Search subscription token
    # Databricks PAT: gitleaks' (MIT) ``databricks-api-token`` regex, without its
    # word boundaries and case: a token after ``_`` or URL-encoded after ``%3D``
    # would leak, and redacting a look-alike costs nothing. OAuth client secrets
    # have no public format: key-name coverage only.
    re.compile(r"dapi[a-fA-F0-9]{32}(?:-\d)?"),
)
# Fernet token — URL-safe base64 starting with the fixed ``gAAAAA`` header
# emitted by ``cryptography.fernet`` (version byte 0x80 + timestamp).
_FERNET_TOKEN_RE = re.compile(r"\bgAAAAA[A-Za-z0-9_-]{20,}")
# The password in URL userinfo: ``scheme://user:password@host``, and the password-only  # pragma: allowlist secret
# ``scheme://:password@host`` of redis, AMQP and Celery brokers. Only the password is masked;
# the scheme, the user and the host stay, since a URL is safe to log.
#
# URL consumers disagree on what a password may hold. RFC 3986, ``urllib`` and the WHATWG URL
# parser end the authority at the first ``/``, ``?`` or ``#`` and split the userinfo at the LAST
# ``@`` before it, so a password may hold a raw ``@``. SQLAlchemy reads the password to the
# FIRST ``@`` and lets it hold a raw ``/``. A password is masked as far as either of them reads
# it (:func:`_redact_url_userinfo`):
#
# * an ``@`` inside the authority: the password runs from the first ``:`` of the userinfo to
#   the last ``@`` of the authority, before any quote that follows the first. ``u:p@h/a/@b``
#   masks ``p``; ``:p@ss@h`` masks ``p@ss``.
# * no ``@`` inside the authority, and a ``:`` that is no port's: the password runs from that
#   ``:`` across any ``/`` to the first ``@`` after it, and on over later ones until a ``/``,
#   ``?`` or ``#``. ``u:Zx9/Qw+k7=@db`` is masked. A ``?``, a ``#`` or a quote before that ``@``
#   makes it an ``@`` in a query, a fragment or the next value of a document, and nothing is
#   masked here: ``api:${PORT}/v1?token=a@b`` is left to the ``key=value`` rule, which masks the
#   whole value, and so is the email of ``{"u":"http://h","o":"/team","e":"a@b"}``. ``host:8080/q?to=a@b``,
#   ``registry:5000/img@sha256:x``, ``h1:27017,h2:27017/db?x=a@b``, ``example.com/@alice`` and
#   ``user@host`` are not masked either.
#
# What no reading can tell apart is left to the first rule: a password that holds an ``@`` and
# a later ``/`` reads as a user, a password, a host and a path; one of digits that holds a ``/``
# reads as a port and a path; a raw ``?``, ``#`` or quote in a password that holds a ``/`` ends it, as
# it did before.
#
# This is a scan and not one pattern. With a raw ``/`` allowed in the password, a bounded
# pattern rescans its whole bound at every ``scheme://user:`` in the text (seconds on a few
# hundred kilobytes that hold many), and the log filter scrubs every record and traceback. The
# scan reads each run of text once. Its authority rules are those of RFC 3986 and of ``urllib``'s
# ``_userinfo``; a scan that took the password to the last ``@`` of the whole run of text would
# mask the path of ``host:8080/q?to=a@b``.
# A password that is already the ``***`` mask is left alone: masking it again turned
# ``postgres://u:***@db/x`` into ``postgres://u:***REDACTED***@db/x``.
#
# Every layer calls this one function (the console, the log filter and the provider twins), so
# they cannot drift: the "extend every layer" rule of CLAUDE.md, kept by one source of truth.
# The ``://`` may be percent-encoded, whole or in part (``postgresql%3A%2F%2Fu:p@h``, a URL
# copied out of a query string); the userinfo after it is read as written.
_URL_SCHEME_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]{0,40}(?::|%3[Aa])(?://|%2[Ff]%2[Ff])")
# What ends an authority, and what ends the run of text a URL sits in.
_URL_AUTHORITY_END_RE = re.compile(r"[/?#]")
# What ends the stretch rule B reads as a password: an ``@`` closes it; a ``?`` or ``#`` means it
# was a query or a fragment, and a quote that it ran into the next value of a document.
_URL_STOP_RE = re.compile(r"[@?#\"']")
# No host holds a quote, and in compact JSON the next field follows the one that holds the URL.
_URL_QUOTE_RE = re.compile(r"[\"']")
_URL_RUN_END_RE = re.compile(r"[ \t\r\n]")
# A ``:`` that is no port's: not followed by digits and then a ``,`` (a host list) or the end.
_URL_NOT_A_PORT_RE = re.compile(r":(?![0-9]*(?:,|$))")
# The other userinfo shape: a token as the ONLY userinfo, ``https://<token>@host`` (a ``git clone``
# URL, a personal access token or an API key), with no ``:`` for the scan above to start at. A user name is no secret and stays (``https://alice@host``), so only a run of 16 or
# more characters of a token's alphabet that holds both a letter and a digit is masked. Two
# unnamed groups (the text up to the token, and the ``@``), rendered like the rule above, and
# shared with the Snowflake twin. Every repeat is length-bounded.
_URL_TOKEN_USERINFO_RE = re.compile(
    r"([A-Za-z][A-Za-z0-9+.\-]{0,40}://)"
    r"(?=[A-Za-z0-9_.~%\-]{0,256}\d)(?=[A-Za-z0-9_.~%\-]{0,256}[A-Za-z])"
    r"[A-Za-z0-9_.~%\-]{16,256}(@)"
)
# Oracle JDBC thin / OCI URL with the login in it, ``jdbc:oracle:thin:user/password@host:1521/svc``
# (``@//host`` too; ``oci``, ``oci8``, ``kprb``; any case). The password is what stands between
# the ``/`` after the user and the LAST ``@`` of the word, so one that holds an ``@`` is masked
# whole; one in double quotes (``scott/"p@ss"@h``, or with the quotes backslash-escaped) is read to
# its closing quote, and so is a user name in double quotes (``"SCOTT"/pw@h``). ``thin:@host``
# and ``thin:user@host`` have no password: no match. Two unnamed
# groups (the text up to the password, and the ``@``), so the Snowflake twin renders it as
# ``\1[REDACTED]\2`` and imports THIS object, as it does :data:`_URL_TOKEN_USERINFO_RE`. Every
# repeat is length-bounded: the cost is linear in the line.
_ORACLE_JDBC_RE = re.compile(
    r"(?i)(jdbc:oracle:(?:thin|oci8?|kprb):(?:\\?\"[^\"\r\n]{1,128}\\?\"|[^/@\s'\"]{1,128})/)"
    r"(?:\\?\"[^\"\r\n]{0,512}\"|[^\s'\"]{1,512})(@)"
)
# The BEGIN and END lines of a PEM private-key block (RSA, EC, OPENSSH, DSA, ENCRYPTED, or the
# bare PKCS#8 ``-----BEGIN PRIVATE KEY-----``: the algorithm word is optional).
# :func:`_mask_pem_blocks` masks from each BEGIN line to the first END line after it, across
# lines, so a key in a multiline traceback is masked whole. ``[^-]*`` stops at the next dash, so
# each search stays linear in the length of the text.
_PEM_BEGIN_RE = re.compile(r"-----BEGIN [^-]*PRIVATE KEY-----")
_PEM_END_RE = re.compile(r"-----END [^-]*PRIVATE KEY-----")
# A ``Basic`` credential in any spelling of the header that carries it (``Authorization =>
# Basic``, ``headers['Authorization'] = 'Basic ...'``, ``auth=Basic ...``): base64 of
# ``user:password`` (RFC 7617). Masked when the value decodes to text that holds a ``:``
# (:func:`_is_basic_credential`), so the word "basic" in a sentence is left alone;
# :data:`_BASIC_AUTH_RE` masks the ``Authorization: Basic`` header whatever it holds.
_BASIC_CREDENTIAL_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_])(basic\s{1,8})([A-Za-z0-9+/]{6,2048}={0,2})(?![A-Za-z0-9+/=])"
)
# A credential given on a command line as the next word (``--password hunter2``,
# ``--client-secret s3cr3t``), in a logged or printed command: a flag whose last word names a
# credential, as :data:`SENSITIVE_FLAGS` and :data:`SENSITIVE_FLAG_SUFFIXES` do (but not a switch or a
# limit such as ``--no-password`` or ``--max-token``), less the flags
# whose value is a path, a column or a key name (``--key``, ``--key-file``, ``--sort-key``), and
# the ones whose value is a whole connection or a file (``--dsn``, ``--connection-string``,
# ``--credentials``), whose password the URL and ``key=value`` rules mask with the host kept, or
# that name a boolean (``--allow-inline-credentials``). A value that is another
# flag, a variable (``$TOKEN``, ``%TOKEN%``) or a placeholder (``<token>``) is left as written;
# ``--password=...`` is the assignment rule's.
_CLI_FLAG_SECRET_RE = re.compile(
    r"(?i)(?P<flag>(?<![\w-])--"
    r"(?!(?:no|skip|max|min|allow|use|with|without|ask|prompt|require|disable|enable|show|hide|"
    r"print|read|reset|rotate|expire|change|check|list)-)(?:[a-z0-9]{1,32}-){0,6}"
    r"(?:password|passwd|passphrase|secret|token|pat|bearer|apikey|"
    r"(?:api|access|secret|private|account|signing|hmac|master|encryption)-key)(?![\w-]))"
    r"(?P<sep>[ \t]{1,8})"
    r"(?P<value>(?![-$<%])(?:\"(?:[^\"\\\r\n]|\\.)*\"|'[^'\r\n]*'|[^\s'\"]+))"
)


# A connection string's credential attribute (ODBC, ADO.NET, JDBC, an Azure Storage
# connection string): ``Pwd=``, ``Password=``, ``AccountKey=`` ... after a ``;``, or first in
# the string when a ``;`` ends its value. Its value is brace-quoted (MS-ODBCSTR: everything up
# to a ``}``, which ``}}`` escapes, so a ``;`` inside belongs to the password) or runs to the
# ``;``, a quote or the end of the line, spaces included, as a driver reads it. Keys compare in
# any case (SQLDriverConnect).
def _connection_string_key(words: str) -> str:
    return r"(?:[A-Za-z0-9_]{0,64}_)?(?:pwd|" + words + r")"


# A ``{`` inside a braced value is not read as part of it, so a run of unclosed braces fails at once.
_BRACED_VALUE = r"\{(?:[^{}\r\n]|\}\}){0,2048}\}"
# An unbraced value, spaces inside it included: an ``=`` in it only as base64 padding, and no
# bracket, brace or comma, since a value that holds one is braced (SQLDriverConnect); ``a=1 b=2``
# is two attributes, not one value.
_UNBRACED_VALUE = r"[^;\r\n\"'=\s\[\]{}(),](?:[^;\r\n\"'=\[\]{}(),]|=(?=[=;\s\"']|$)){0,1023}"


# A braced value anywhere a credential key takes one (``Pwd={a;b}}c}``): masked before the
# assignment rules, which end a value at the ``;`` inside it.
def _braced_pattern(words: str) -> re.Pattern[str]:
    return re.compile(
        r"(?i)(?P<key>\b" + _connection_string_key(words) + r")(?P<sep>[ \t]{0,8}=[ \t]{0,8})"
        r"(?P<value>" + _BRACED_VALUE + r")"
    )


def _attribute_pattern(words: str) -> re.Pattern[str]:
    return re.compile(
        r"(?i)(?P<key>(?<=;)[ \t]{0,8}" + _connection_string_key(words) + r")"
        r"(?P<sep>[ \t]{0,8}=[ \t]{0,8})"
        r"(?P<value>" + _BRACED_VALUE + "|" + _UNBRACED_VALUE + r"(?=[ \t]{0,8}(?:[;\"'\r\n]|$))"
        r"|[^;\s\"']{1,1024})"
    )


# A cheap test, made first, that a ``;`` follows within the longest value and its spaces, through
# characters a value may hold: most starts of a long line with no ``;`` fail here at once.
_VALUE_REACHES_SEMICOLON = r"(?=[^;\r\n\"'\[\]{}(),]{0,1032};)"


# The unbraced value is read once, with no step back (a lookahead and a backreference, as an
# atomic group needs Python 3.11), so a long run of ``pwd= `` with no ``;`` is read in linear time.
def _first_attribute_pattern(words: str) -> re.Pattern[str]:
    return re.compile(
        r"(?i)(?P<key>(?<![^\s\"'(=])" + _connection_string_key(words) + r")"
        r"(?P<sep>[ \t]{0,8}=[ \t]{0,8})"
        r"(?P<value>"
        + _BRACED_VALUE
        + "|(?="
        + _VALUE_REACHES_SEMICOLON
        + "(?P<_run>"
        + _UNBRACED_VALUE
        + r"))(?P=_run))(?=[ \t]{0,8};)"
    )


# An Oracle login with no ``jdbc:oracle:`` prefix, as sqlplus and the Python drivers take it:
# ``user/password@//host:1521/svc``, ``user/password@host:1521/svc`` or
# ``user/password@db.example.com/svc``. As Oracle reads a login: an unquoted user starts with
# a letter and holds no dot, a port has two digits at least, and a host is a name that starts
# with a letter, an IPv4 address or a bracketed IPv6 one, so a time (``daily/job@10:30``) and an
# image digest (``repo/img@sha256:...``) are no login. A host with neither a port nor a service
# (``scott/tiger@orcl``) reads like ``owner/repo@v4`` and is left alone. Two unnamed groups, as
# :data:`_ORACLE_JDBC_RE`.
_ORACLE_HOST = (
    r"(?:[A-Za-z][A-Za-z0-9-]{0,62}(?:\.[A-Za-z0-9-]{1,63}){0,16}"
    r"|\d{1,3}(?:\.\d{1,3}){3}|\[[0-9A-Fa-f:.]{2,45}\])"
)
_ORACLE_EZCONNECT_RE = re.compile(
    r"(?<![\w./:@$#%-])([A-Za-z][A-Za-z0-9_$#]{0,127}/)"
    r"(?:\"[^\"\r\n]{1,512}\"|[^\s/@'\"]{1,512})"
    r"(@)(?=//" + _ORACLE_HOST + "|" + _ORACLE_HOST + r":\d{2,5}(?:[/\s'\"),;]|$)"
    r"|[A-Za-z][A-Za-z0-9-]{0,62}(?:\.[A-Za-z0-9-]{1,63}){1,16}/[A-Za-z0-9_.$-])"
)
# The password of a login written with no scheme (``user:password@db.example.com/lib``,
# ``user:password@host:5432``): a DSN, a ``mysql`` or ``redis-cli`` argument. Masked only when
# a port follows the host, or a path follows a dotted host, so an address after a label
# (``email:bob@example.com``) and a name like ``repo:OWNER@OWNER-ID/REPO`` are left alone, and
# so is a time (``12:30@...``): the user starts with a letter. Three unnamed groups: the user and
# its ``:``, the password, the ``@``.
_SCHEMELESS_USERINFO_RE = re.compile(
    r"(?<![\w.%+/:@-])([A-Za-z_][A-Za-z0-9._%+-]{0,127}:)([^\s:/@'\"]{1,512})(@)"
    r"(?=[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63}){1,16}(?::\d{2,5})?/"
    r"|[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63}){0,16}:\d{2,5}(?:[/\s'\"),;?]|$))"
)
# A database URL as SQLAlchemy reads it (``make_url``): the password runs from the first ``:``
# after the user to the first ``@``, and may hold a space, a ``?`` or a ``#`` that the
# scan of :func:`_redact_url_userinfo` takes for the end of the authority. Read so only for the
# schemes SQLAlchemy names a database by, and only where the text after the ``:`` is no port
# (``postgresql://db:5432/app as a@b`` and a host list keep their URL). One line at most,
# and never across a ``/``, a ``,`` or a ``;`` (a sentence that names the URL and then an
# address). Three unnamed groups: up to the ``:``, the password, the ``@``.
_DB_URL_PASSWORD_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9+.\-])((?:postgres(?:ql)?|mysql|mariadb|mssql|oracle|redshift|"
    r"snowflake|cockroachdb)(?:\+[A-Za-z0-9_]{1,32})?://[^:@/\s\[\]]{0,256}:)"
    r"(?!\d{1,5}(?:[/?#\s,]|$))([^@/,;\r\n]{1,1024})(@)"
)
# A URL percent-encoded whole (a URL inside a query string or a ``--url=`` value):
# ``postgresql%3A%2F%2Fapp%3Apassword%40host``. The password runs from the first encoded ``:``
# after the scheme to the first encoded ``@``. Three unnamed groups, as above.
_ENCODED_URL_USERINFO_RE = re.compile(
    r"(?i)([A-Za-z][A-Za-z0-9+.\-]{0,40}%3A%2F%2F[A-Za-z0-9._~!$&'()*+,;=-]{0,128}?%3A)"
    r"((?:(?!%40)[^\s/?#'\"%]|%(?!40)){1,256})(%40)"
)


# Quantifiers are upper-bounded ({,N}) so an adversarial log line can't
# trigger catastrophic backtracking — the key prefix, separator padding
# and value span are all length-capped.
#
# ``credentials?`` and the standalone ``passphrase`` alternative mirror the
# Snowflake twin (``providers/snowflake/util/logging.py`` lines 64/98) so a bare
# ``credentials=…`` / ``passphrase=…`` is masked here too (CLAUDE.md symmetry).
# ``sep`` admits an OPTIONAL closing quote before the ``:``/``=`` so a
# quoted-JSON key (``"credentials": "…"``) is caught on the text path — the
# quoted-key shape the Snowflake twin covers with its dedicated ``"credentials":``
# JSON pattern. The optional quote is a single bounded char, so it adds no
# backtracking risk.
#
# VALUE TERMINATION — deliberately UNCHANGED from the long-shipped form.
#
# This pattern cannot be made leak-free, and trying is how it got worse. It
# must decide where an unquoted value ends, and every candidate terminator
# (``;`` ``,`` ``}`` ``]`` whitespace ``"`` ``&``) is a character some real
# password legally contains, so whichever set is chosen, some secret is masked
# only up to the first one and its tail is emitted verbatim. A previous attempt
# swapped ``;,}]`` for ``"&``: it fixed four inputs and broke others that this
# form handles correctly — ``jdbc:snowflake://h/?password="p@ss"&user=x`` and  # pragma: allowlist secret
# ``<conn password="p@ss"/>`` went from fully masked to emitting the password  # pragma: allowlist secret
# verbatim, because a quoted branch that requires a specific character after
# the closing quote falls through to an unquoted branch that can match ZERO
# characters. Net: a strictly worse leak surface.
#
# The correct fix for a value we HOLD is :func:`redact_known_values`, which runs
# first and matches the literal — no terminator to guess, no truncation
# possible, and it covers every delimiter including whitespace (which this
# pattern can never terminate on without destroying the surrounding log text).
# This regex is the secondary net for values we do NOT hold; its residual
# truncation on such values is a known, documented limit, not an oversight.
# Pinned by ``tests/security/test_security_regressions_round3.py``.
#: Where a name starts: also after a line break or a tab that a ``repr`` or a JSON string writes as
#: ``\\n``, whose letter would otherwise be read as the name's first.
_NAME_START = r"(?:\b|(?<=\\[nrt]))"


#: What may stand before one of the names: ``DB_`` and, in ``dbPassword``, ``db``.
_BEFORE_A_NAME = r"(?:[A-Za-z0-9_]{,128}_|(?-i:[a-z][a-z0-9]{0,63}(?=[A-Z])))?"


def _assignment_pattern(words: str, *, wider: bool = False) -> "re.Pattern[str]":
    """The ``key=value`` assignment pattern for the credential key names ``words`` (an
    alternation)."""
    # A value that reads like a name, with a colon and a space after it, may be a key over another
    # one (``credentials:`` over ``password: ...``) or a password (``password=GardenPassword:
    # access denied``). Nothing tells which, so what follows it is masked with it.
    names = (
        r"(?:[\[{('\"]{0,8}(?:[A-Za-z0-9_.-]{0,128}[_.-]|(?-i:[a-z][a-z0-9]{0,63}(?=[A-Z])))?"
        r"(?:pwd|" + words + r")\b['\"]?\s{0,8}[:=]\s{1,8}){0,3}"
    )
    return re.compile(
        r"(?ix)"
        r"(?P<key>" + (_NAME_START if wider else r"\b") + _BEFORE_A_NAME + r"(?:" + words + r")\b)"
        # ``=>`` is a hash's separator in Ruby, Perl and PHP (``'Authorization' => '...'``)
        r"(?P<sep>['\"]?\s{,8}(?:=>|[:=])\s{,8})"
        r"(?P<quote>['\"]?)"
        r"(?P<value>" + (names if wider else "") + r".{,256}?)(?P=quote)"
        r"(?=(?:[\s,;}\]]|$))"
    )


#: The ``repr`` of a JSON body doubles each backslash, so an escaped quote in a password looks like
#: the end of it. Such a value leaves this behind it, and the rest of the line goes with it once
#: every rule for a value in quotes has run: the string around it is then masked whole first.
_REST_OF_THE_LINE = "REDACTEDRESTOFLINE0"


# A credential key's QUOTED value, read to its closing quote with backslash escapes inside it,
# up to 8,192 characters on one line, and masked between its quotes: a long value (a SAS token,
# the JSON document of a ``SecretString``) holds the delimiters and the length the rule above
# stops at, and a JSON member stays one. It runs first; the rule above then finds the mark.
def _quoted_pattern(words: str, *, wider: bool = False) -> re.Pattern[str]:
    return re.compile(
        r"(?i)(?P<key>"
        + (_NAME_START if wider else r"\b")
        + _BEFORE_A_NAME
        + r"(?:"
        + words
        + r")\b)"
        # ``b'...'``: a header's value in the repr of a request
        r"(?P<sep>['\"]?\s{,8}(?:=>|[:=])\s{,8}" + (r"(?:b(?=[\"']))?" if wider else "") + r")"
        r"(?P<quote>[\"'])(?P<value>(?:(?!(?P=quote))[^\\\r\n]|\\.){0,8192})(?P=quote)"
    )


def _member_pattern(words: str) -> re.Pattern[str]:
    """``"credentials": {`` for :func:`_mask_container_members`."""
    return re.compile(r"(?i)(\"(?:[A-Za-z0-9_]{,128}_)?(?:" + words + r")\"\s{,8}:\s{,8})[{\[]")


#: The length from which a value with no quotes is masked whole, however long it is.
LONG_VALUE = 200


@functools.lru_cache(maxsize=1)
def _long_value_re() -> re.Pattern[str]:
    """A long value after a credential's name. The assignment rule reads 256 characters, and an
    AWS session token, for one, is longer. In quotes it is read to a quote or a backslash, and
    the rules for a quoted value go on from there; without quotes to what ends any value."""
    ends = r"\s,;}\]"
    return re.compile(
        r"(?i)(?P<head>"
        + _NAME_START
        + _BEFORE_A_NAME
        + r"(?:(?:"
        + _WIDER_KEY_WORDS
        + r")\b|pwd\b(?="
        + _PWD_AND_NO_PATH
        + r"))"
        r"['\"]?\s{,8}(?:=>|[:=])\s{,8})"
        rf"(?:(?P<quote>b?['\"])[^{ends}'\"\\]{{{LONG_VALUE},}}|(?!b?['\"]|[\[{{])[^{ends}]{{{LONG_VALUE},}})"
    )


#: After ``PWD``: a separator and no path, which would be the working directory.
_PWD_AND_NO_PATH = r"['\"]?\s{0,8}[:=](?!\s{0,8}['\"]?(?:[/~]|\.{1,2}[/\\]|[A-Za-z]:[\\/]))"
# Three rules for the text of a message that a client library sends or receives. Each is one pattern
# that masks more than the value rather than look for its end, which it could get wrong: a stranger
# may have written the text.


@functools.lru_cache(maxsize=1)
def _element_re() -> re.Pattern[str]:
    """``<SecretAccessKey>...``: an element of a fixed list of names, to the next ``<`` or the end of
    the line. With their capitals only: ``<password>`` in a text stands for a password."""
    return re.compile(
        r"(<[A-Za-z0-9_.:-]{0,64}(?:SecretAccessKey|SecretKey|SecretString|SecretBinary|ClientSecret"
        r"|CredentialSecret|(?:Session|Security|Access|Refresh|Identity|Id)Token|Password|Passphrase"
        r"|PrivateKey|ApiKey|SAMLAssertion|SAMLResponse)>)\s{0,64}[^<\r\n]+"
    )


@functools.lru_cache(maxsize=1)
def _nested_member_re() -> re.Pattern[str]:
    """``\\"password\\": \\"...``: a member of a JSON document inside a string, to the end of the line."""
    return re.compile(
        r"(?i)("
        + _NAME_START
        + _BEFORE_A_NAME
        + r"(?:"
        + _WIDER_KEY_WORDS
        + r"|pwd(?!\\{1,8}\"\s{0,8}:\s{0,8}\\{1,8}\"[/~.]))"
        r"\\{1,8}\"\s{0,8}:\s{0,8})[^\r\n]*"
    )


@functools.lru_cache(maxsize=1)
def _cookie_re() -> re.Pattern[str]:
    """``Cookie: name=...`` and ``Set-Cookie``, as a line, a member or a pair, to the end of the
    line. Only before a ``name=``, so that a sentence about cookies stays."""
    return re.compile(
        r"(?i)(" + _NAME_START + r"(?:set-)?cookie2?(?:['\"]\s{0,4},|['\"]?\s{0,4}[:=])\s{0,4}"
        r"(?:b?['\"])?)(?=[^\s=;'\"]{1,256}=)[^\r\n]*"
    )


# ``pwd=`` / ``PWD:`` as an assignment, the short name of a password, unless the value is a
# path: ``PWD=/home/...`` in an environment dump is the working directory. Its quoted value is
# read as :func:`_quoted_pattern` reads one, first.
_PWD_KEY = r"(?P<key>\b(?:[A-Za-z0-9_]{,128}_)?pwd\b)(?P<sep>['\"]?\s{,8}[:=]\s{,8})"
_WIDER_PWD_KEY = _PWD_KEY.replace(r"(?P<key>\b", r"(?P<key>" + _NAME_START)
# read past any space the separator leaves to the value, so a shorter separator cannot skip it
_NOT_A_PATH = r"(?!\s{0,8}['\"]?(?:[/~]|\.{1,2}[/\\]|[A-Za-z]:[\\/]))"
_QUOTED_PWD_RE = re.compile(
    r"(?i)"
    + _PWD_KEY
    + _NOT_A_PATH
    + r"(?P<quote>[\"'])(?P<value>(?:(?!(?P=quote))[^\\\r\n]|\\.){0,8192})(?P=quote)"
)
# The lookahead after the quote is a cheap test, made first, that a separator or the end of the
# text lies within the longest value (no run of 258 other characters): a long run of keys with
# none fails at once, not after a lazy read of 256 characters from each.
_PWD_ASSIGNMENT_RE = re.compile(
    r"(?i)"
    + _PWD_KEY
    + _NOT_A_PATH
    + r"(?P<quote>['\"]?)(?![^\s,;}\]]{258})(?P<value>(?!(?<!['\"])[\s,;}\]]).{1,256}?)(?P=quote)"
    r"(?=(?:[\s,;}\]]|$))"
)
# Two more readings of a key by the same rules, made before a rule when the text has a line break or
# a key like ``dbPwd`` (:func:`_mask_pwd_keys`). ``dbPwd=``, whose value
# stands on its own line and opens no mapping or list. And a key over another one (``db_pwd:``
# over ``pwd: ...``) is passed over, so the value of the key below it is masked: the rules above
# take the lower key itself for the value.
_CAMEL_PWD = r"(?-i:[A-Za-z][A-Za-z0-9]{0,63}(?<=[a-z0-9])(?=P))"
_CAMEL_PWD_KEY = (
    r"(?P<key>\b" + _CAMEL_PWD + r"pwd\b)"
    r"(?P<sep>['\"]?[ \t]{,8}[:=][ \t]{,8})(?![ \t]{0,8}[\r\n{\[])"
)
_LOWER_PWD_KEY = (
    r"(?P<key>\b(?:[A-Za-z0-9_]{,128}_)?pwd\b)"
    r"(?!['\"]?\s{0,8}[:=][ \t]{0,8}[\r\n]\s{0,8}['\"]?(?:[A-Za-z0-9_]{0,64}_|"
    + _CAMEL_PWD
    + r")?pwd['\"]?\s{0,8}[:=])(?P<sep>['\"]?\s{,8}[:=]\s{,8})"
)


def _holds_pwd(text: str) -> bool:
    """Whether ``text`` holds the three letters every reading of a ``pwd`` key needs. Asked before
    each reading: few texts do, so a command that prints none runs none of them, and compiles
    none but the two rules above."""
    return "pwd" in text.lower()


# The three below are compiled at their first use, not when this module is imported.
@functools.lru_cache(maxsize=None)
def _pwd_name_re() -> re.Pattern[str]:
    """A mapping key whose last word is ``pwd`` (``db_pwd``, ``DB-PWD``, ``dbPwd``), as the
    assignment rule reads it, for :func:`is_password_entry`."""
    return re.compile(r"(?i)(?:^|[^a-z0-9]|(?-i:(?<=[a-z0-9])(?=P)))pwd\s{,8}\Z")


@functools.lru_cache(maxsize=None)
def _no_path_re() -> re.Pattern[str]:
    """The start of a value that is no path, as the assignment rule reads it."""
    return re.compile(_NOT_A_PATH)


@functools.lru_cache(maxsize=None)
def _preceding_pwd_re() -> re.Pattern[str]:
    """What stands before a ``%`` placeholder when its key ends in the word ``pwd``. The argument
    is masked unless it is a path."""
    return re.compile(
        r"(?i)(?:^|[^a-z0-9]|(?-i:(?<=[a-z0-9])(?=P)))pwd['\"]?\s{,8}[:=]\s{,8}['\"]?\n?\Z"
    )


@functools.lru_cache(maxsize=None)
def _first_pwd_rules(rule: re.Pattern[str]) -> tuple[re.Pattern[str], ...]:
    """The two more readings of a key by ``rule``."""
    return tuple(
        re.compile(rule.pattern.replace(_WIDER_PWD_KEY, key).replace(_PWD_KEY, key))
        for key in (_LOWER_PWD_KEY, _CAMEL_PWD_KEY)
    )


@functools.lru_cache(maxsize=None)
def _camel_pwd_re() -> re.Pattern[str]:
    """What a key such as ``dbPwd`` or ``db2Pwd`` needs in the text."""
    return re.compile(r"[a-z0-9]P[Ww][Dd]")


def _mask_pwd_keys(text: str, rule: re.Pattern[str], mask: Callable[[re.Match[str]], str]) -> str:
    """``text`` with the value of each ``pwd`` key masked by ``rule``, after the two more readings.

    With no line break in the text and no key like ``dbPwd``, one of the two finds nothing and the
    other reads as ``rule`` does. So ``rule`` alone is run, and a second time only when the first
    changed the text: a long value that holds another key may fit once that key's value is masked.
    """
    if not _holds_pwd(text):
        return text
    if "\n" in text or "\r" in text or _camel_pwd_re().search(text):
        for first in _first_pwd_rules(rule):
            text = first.sub(mask, text)
        return rule.sub(mask, text)
    once = rule.sub(mask, text)
    return once if once == text else rule.sub(mask, once)


# ``sasl.jaas.config`` carries the SASL login secret inside the value, often in a
# field the generic assignment regex does NOT recognize (OAuthBearer
# ``clientSecret=``, custom ``rawCredentialBlob=``). The dict-key path masks it
# when it is a mapping key (the ``jaas`` key-part); this matches the WHOLE quoted
# value on the TEXT path too — e.g. a serialized config / Kafka Connect failure
# trace — so the two paths stay symmetric (RFC-streaming-extension §6.8).
# Escaped-quote-safe value class (``\"`` doesn't end the match) + length-bounded.
# The dotted key prefix is upper-bounded ({,64}) like every other quantifier in
# this module: an UNbounded ``[\w.]*`` backtracks O(n^2) on an adversarial line
# (a long word-run that never reaches ``sasl.jaas.config``), which trips the
# anti-ReDoS bound test; a real prefix (``iceberg.kafka.``) is short.
_JAAS_CONFIG_RE = re.compile(
    r'(?i)([\w.]{,64}sasl\.jaas\.config"?\s{,8}[:=]\s{,8}")((?:[^"\\]|\\.){,2048})(")'
)
# Matches a single printf-style placeholder. We use this to walk a log message
# left-to-right so we can map placeholder *positions* to positional args.
# Group 1 = named placeholder name (``%(name)s``), empty for positional.
_PLACEHOLDER_RE = re.compile(
    r"%(?:\(([^)]+)\))?[#0\- +]*(?:\d+|\*)?(?:\.(?:\d+|\*))?[hlL]?[diouxXeEfFgGcrsa%]"
)
# Matches the key-like token sitting just before a ``%`` placeholder. We only
# inspect the last ~64 characters before each placeholder so the regex stays
# linear in the message length.
_PRECEDING_SENSITIVE_KEY_RE = re.compile(
    r"(?ix)\b(?:[A-Za-z0-9_]*_)?(?:" + _WIDER_KEY_WORDS + r")\b\s*[:=]\s*$"
)
# The C1 controls (``\x9b`` is the 8-bit CSI, ``\x9d`` the OSC). With ESC they open every
# terminal sequence; a text holding neither takes exactly the path it always took, at the cost
# of one ``in`` scan (and ``isascii``, which needs no scan, for the C1 range).
_C1_CONTROL_RE = re.compile(r"[\x80-\x9f]")
# The characters that render as nothing: every Unicode format character (general category Cf,
# the same 170 code points in Unicode 15.0 and 16.0: zero-width space and joiners, the bidi
# controls, the word joiner, tag characters ...) and the other default-ignorable code points
# (variation selectors, the combining grapheme joiner, the Hangul fillers). A key split by one
# (``pass<U+200B>word=``) reads as the plain key to a person and is no key to a pattern, so a
# text that holds one is also read with them dropped. Written as escapes, so no source line
# holds one.
INVISIBLE_CHARS = (
    "\u00ad\u034f\u0600-\u0605\u061c\u06dd\u070f\u0890\u0891\u08e2\u115f\u1160\u17b4\u17b5"
    "\u180b-\u180f\u200b-\u200f\u202a-\u202e\u2060-\u206f\u3164\ufe00-\ufe0f\ufeff\uffa0"
    "\ufff9-\ufffb\U000110bd\U000110cd\U00013430-\U0001343f\U0001bca0-\U0001bca3"
    "\U0001d173-\U0001d17a\U000e0000-\U000e0fff"
)
_INVISIBLE_RE = re.compile("[" + INVISIBLE_CHARS + "]")
_HIDING_RE = re.compile("[\x80-\x9f" + INVISIBLE_CHARS + "]")


def _holds_terminal_sequence(text: str) -> bool:
    """Whether ``text`` holds ESC, a C1 control or a character that renders as nothing, so a
    sequence or an invisible character may hide a secret in it."""
    return "\x1b" in text or (not text.isascii() and _HIDING_RE.search(text) is not None)


def redact_through_terminal_readings(
    text: str, core: Callable[[str], str], placeholder: str
) -> str:
    """``core(text)``, and when ``text`` holds ESC or a C1 control, every secret ``core``
    masks in a reading of ``text`` with its sequences acted on, masked in ``text``.

    ``core`` is a redactor whose output is its input with spans replaced by ``placeholder``
    (each layer's own pattern pass). Only a secret's characters are replaced; every sequence
    stays as written, so a caller that spells control characters out (the console) still
    can. Shared by both layers (the Snowflake twin passes its ``redact_string`` pass and
    ``[REDACTED]``), so a sequence cannot hide a secret from one and not the other.
    """
    if not _holds_terminal_sequence(text):
        return core(text)
    # Deferred: the module is stdlib only, but nothing on the ``fluid --help`` path needs it.
    from fluid_build.observability import _terminal_text

    return _terminal_text.redact_through_readings(text, core, placeholder)


def _terminal_readings(text: str) -> tuple[Reading, ...]:
    """``text`` as a viewer and a terminal show it, or nothing when it holds no sequence."""
    if not _holds_terminal_sequence(text):
        return ()
    from fluid_build.observability import _terminal_text

    return _terminal_text.readings(text)


# ---------------------------------------------------------------------------
# Layer 1 — exact-value masking of the credentials this process HOLDS
# ---------------------------------------------------------------------------
#
# Borrowed from ``misprint`` (https://pypi.org/project/misprint), which masks
# registered secrets by exact string in addition to by pattern. The insight:
# at redaction time the credential's literal value is already in hand (it came
# from an env var, a keyring adapter, or the contract), so there is nothing to
# infer. Matching the literal is delimiter-agnostic — a value containing
# ``;`` ``,`` ``}`` ``]`` ``"`` ``&`` or a space is masked whole — and it can
# never truncate, which is exactly the failure mode the pattern layer cannot
# escape.

# Shorter values are refused. A 3-character secret registered globally would
# match inside ordinary words and blanket-redact the log, destroying far more
# signal than it protects (masking "dev" would eat every "development"). Eight
# is Snowflake's own minimum password length; six leaves headroom for shorter
# API tokens while still being longer than nearly every English word that
# appears mid-identifier. A refused value is NOT silently dropped — see
# ``_warn_once``: the operator is told the pattern layer is all that guards it.
_MIN_REGISTERED_SECRET_LEN = 6
# Bounded so a pathological caller (registering per-row values in a loop)
# cannot grow the registry without limit and turn every log call into an
# O(registry) scan. Hitting the cap is warned about, loudly and once.
_MAX_REGISTERED_SECRETS = 1024
# A value made of these characters only is spelled the same inside a URL, so it
# has no other spelling to mask (``~`` is left out: Java's URLEncoder escapes it).
_URL_PLAIN_RE = re.compile(r"[A-Za-z0-9_.-]*")

# Words the PATTERN layer keys on. A secret that is a substring of one of them
# must NOT be registered, because masking it rewrites the key name itself and
# silently disables the pattern layer for that line — which then leaks a
# DIFFERENT secret. Measured: with the literal ``phrase`` registered (a real
# ``SNOWFLAKE_PRIVATE_KEY_PASSPHRASE`` value), ``passphrase=letmein`` came out
# as ``pass[REDACTED]=letmein`` — the key mangled and ``letmein`` emitted
# verbatim, because ``passphrase`` no longer matched the assignment regex.
# Refusing these is fail-safe: the pattern layer still masks ``key=<word>``,
# and a credential this guessable is a credential to rotate, not to redact.
_KEY_VOCABULARY = frozenset(
    _SENSITIVE_KEY_PARTS
    + (
        "aws_secret_access_key",
        "bearer",
        # The key words the patterns and the provider layers anchor on that no part above
        # holds: a registered value equal to one would rewrite the key and hide its value.
        "api-key",
        "basic",
        "genie-key",
        "hmac-key",
        "integration-key",
        "oauthtoken",
        "pgpassword",
        "privatekey",
        "routing-key",
        "secret-key",
        "secret.key",
        "sessiontoken",
        "sig",
        "signing-key",
        "credentials",
        "oauth-token",
        "private-key",
        "private_key_passphrase",
        "sasl.jaas.config",
        "secret-access-key",
        "secret_access_key",
        "session-token",
        "-----begin private key-----",
        "-----begin rsa private key-----",
        # Both layers' placeholders, so a registered literal cannot chew up an
        # already-redacted marker and make a redacted line look unredacted.
        _REDACTED.lower(),
        "[redacted]",
    )
)
# RESIDUAL, documented rather than hidden: this guard covers a candidate that
# is a substring OF a key name — the case that actually occurs (a weak,
# dictionary-fragment credential). A candidate that *spans* a key name (e.g.
# someone registering the whole string ``"password=abc"`` instead of ``abc``)
# could still suppress the pattern layer for that one line. Registration is
# fed only from credential-shaped sources — env values, resolved provider
# config, contract values under a credential key — never from free text, so a
# spanning candidate would mean the caller registered the wrong thing.
# ``tests/security/test_security_regressions_round3.py`` pins both halves.

_registry_lock = threading.Lock()
_known_secret_set: set[str] = set()
# Longest-first snapshot, rebound atomically under the lock so readers never
# need to take it. Longest-first matters when one secret is a substring of
# another: masking the shorter one first would leave the longer one's
# remainder in the output.
_known_secrets: tuple[str, ...] = ()
_warned: set[str] = set()

_registry_log = logging.getLogger("fluid.observability.redaction")


def _warn_once(key: str, message: str, *args: Any) -> None:
    """Emit ``message`` at WARNING the first time ``key`` is seen.

    Registration failures must be visible — a credential that is not in the
    registry is protected only by the pattern layer, and the operator is the
    one who can fix that. Never include the value itself.
    """
    with _registry_lock:
        if key in _warned:
            return
        _warned.add(key)
    _registry_log.warning(message, *args)


_KEY_VOCABULARY_WORDS = frozenset(
    word for entry in _KEY_VOCABULARY for word in re.split(r"[^a-z0-9]+", entry) if word
)


# Spellings of a flag or of nothing. A literal in the registry is masked wherever it stands as a
# whole word, so ``true`` would blank every boolean of a JSON record and ``on`` every sentence that
# holds it. A name that reads as a credential's (``CI_PAT=true``, ``password: false``) does not
# make its value a secret.
_HARMLESS_WORDS = frozenset(
    {"true", "false", "yes", "no", "on", "off", "null", "none", "nil", "undefined"}
)
# A number: a count or a flag written as a digit (``5``, ``-3``, ``0.5``).
_NUMBER_RE = re.compile(r"[+-]?[0-9]+(?:\.[0-9]+)?")


def _is_harmless_literal(value: str) -> bool:
    """Whether ``value`` is a flag or null word, or, under :data:`_MIN_REGISTERED_SECRET_LEN`
    characters, only a number or holds ``*`` or ``?`` (a glob such as ``*.py``): text that stands
    for itself and is no credential, whatever name holds it. Compared stripped of spaces and
    quotes, in lower case. A number of :data:`_MIN_REGISTERED_SECRET_LEN` characters or more stays
    registrable (a PIN can be real), as does any other short value under a credential key."""
    text = value.strip().strip("\"'").strip().lower()
    if text in _HARMLESS_WORDS:
        return True
    if len(text) >= _MIN_REGISTERED_SECRET_LEN:
        return False
    return _NUMBER_RE.fullmatch(text) is not None or "*" in text or "?" in text


def _acceptable_secret(value: Any, *, credential_key: bool = False) -> str | None:
    """Return ``value`` when it is safe to register as an exact-match secret.

    ``credential_key``: the value is held under a key that names a credential (``password``,
    ``token``, ...), so it is a secret whatever its length, and a short one is accepted: it is
    then masked only where it stands as a whole word (:func:`redact_known_values`), never inside
    another word. The length rule is for a value with no such key to vouch for it. A flag, a null
    word, a short number or a short glob is refused under any key (:func:`_is_harmless_literal`).
    """
    if not isinstance(value, str) or not value.strip():
        # Empty / non-string: nothing to mask, and masking "" would replace
        # every character boundary in every log line.
        return None
    if "{{" in value and "}}" in value:
        # An unresolved ``{{ env.X }}`` placeholder is the *absence* of a
        # credential. Registering it would mask the placeholder text that the
        # IaC env-template guard deliberately leaves literal so operators can
        # see which variable was refused.
        return None
    if _is_harmless_literal(value):
        return None
    if credential_key and len(value) < _MIN_REGISTERED_SECRET_LEN:
        # Held under a credential's key: kept at any length. Only a value that is a whole word
        # of a key name is refused (masking ``key`` would rewrite ``api-key`` in every line).
        return None if value.lower() in _KEY_VOCABULARY_WORDS else value
    if len(value) < _MIN_REGISTERED_SECRET_LEN:
        _warn_once(
            "short-secret",
            "A credential shorter than %d characters was not added to the exact-match "
            "redaction registry (masking it would match inside ordinary words and "
            "destroy the logs). It is covered only by the pattern layer, which can "
            "truncate at a delimiter inside the value. Use a longer credential.",
            _MIN_REGISTERED_SECRET_LEN,
        )
        return None
    lowered = value.lower()
    if any(lowered in word for word in _KEY_VOCABULARY):
        _warn_once(
            "vocabulary-collision",
            "A credential that is a substring of a redaction key name (e.g. a "
            "passphrase of 'phrase') was not added to the exact-match redaction "
            "registry: masking it would rewrite the key name in every log line and "
            "DISABLE the pattern layer there, leaking other values. It is covered "
            "only by the pattern layer. Rotate to a credential that is not a "
            "dictionary fragment.",
        )
        return None
    return value


def register_secret(value: Any, *, credential_key: bool = False) -> bool:
    """Register one literal credential for exact-match redaction.

    ``credential_key``: the value comes from a key that names a credential (an env variable
    ending in ``_PASSWORD``, a ``password:`` field), so it is registered at any length (see
    :func:`_acceptable_secret`). Without it, a value under 6 characters is refused.

    Call this wherever a credential is resolved — env var, keyring adapter,
    contract literal — so every later log line, traceback and published
    artifact has it removed by value rather than by pattern guesswork.

    Returns ``True`` when the value was registered (or already present).
    Registration is idempotent and process-wide; the registry is never
    persisted or serialized.
    """
    secret = _acceptable_secret(value, credential_key=credential_key)
    if secret is None:
        return False
    global _known_secrets
    with _registry_lock:
        call = _call_of_this_code()
        if call is not None and call is not _call:
            _remember_for_the_host({secret})  # a worker that outlived its call
            return True
        if call is None and _call is not None:
            _call.of_the_host.add(secret)
        if secret in _known_secret_set:
            return True
        if len(_known_secret_set) >= _MAX_REGISTERED_SECRETS:
            full = True
        else:
            _known_secret_set.add(secret)
            _known_secrets = tuple(sorted(_known_secret_set, key=lambda s: (-len(s), s)))
            full = False
    if full:
        _warn_once(
            "registry-full",
            "The exact-match secret-redaction registry is full (%d entries); further "
            "credentials are protected only by the pattern layer, which can truncate "
            "at a delimiter inside the value. This means something is registering "
            "secrets in a loop — fix the caller.",
            _MAX_REGISTERED_SECRETS,
        )
        return False
    return True


@dataclass(eq=False)
class _Call:
    """One call that a host runs for one of its callers."""

    #: The threads that ran when the call began.
    others: frozenset[threading.Thread]
    #: What the host registered meanwhile.
    of_the_host: set[str] = field(default_factory=set)


#: The call that runs now. Calls do not overlap (``engine._STAGE_LOCK``).
_call: _Call | None = None
#: The call this code belongs to, also when that has ended. A task and ``asyncio.to_thread`` copy
#: it; a thread started by hand does not (:func:`_call_of_this_code`).
_CALL: ContextVar[_Call | None] = ContextVar("fluid_secrets_of_one_call", default=None)
#: Whether this code masks a log record that only the host reads.
_MASKS_A_RECORD: ContextVar[bool] = ContextVar("fluid_masks_a_record", default=False)
#: What earlier calls registered, the oldest first: known to the host's own log lines, which may
#: be written or formatted later, and to nothing else.
_past_secrets: tuple[str, ...] = ()
_MAX_PAST_SECRETS = 64
#: ``(_known_secrets, _past_secrets, both)`` of the last look.
_host_view: tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]] = ((), (), ())


def _call_of_this_code() -> _Call | None:
    """The call that this code runs for, or ``None`` for the host's own."""
    mark = _CALL.get()
    if mark is not None:
        return mark
    # No mark: a thread that ran before the call is the host's, a new one a worker of the stage.
    call = _call  # read once: it may end meanwhile
    return call if call is not None and threading.current_thread() not in call.others else None


def _visible_secrets() -> tuple[str, ...]:
    """What masks a text here, longest first: what the host knows, and what a running call
    registered. A log record of the host is masked for what earlier calls registered as well
    (:class:`SecretRedactingFilter`), and no other text is, since a caller may get it."""
    global _host_view
    known, past = _known_secrets, _past_secrets
    if not past or not _MASKS_A_RECORD.get():
        return known
    call = _call
    if call is not None and _call_of_this_code() is call:
        return known  # not so for code that outlived its call
    view = _host_view
    if view[0] is not known or view[1] is not past:
        both = tuple(sorted({*known, *past}, key=lambda s: (-len(s), s)))
        view = _host_view = (known, past, both)
    return view[2]


def _remember_for_the_host(secrets: set[str]) -> None:
    """Under ``_registry_lock``."""
    global _past_secrets
    kept = dict.fromkeys(s for s in _past_secrets if s not in secrets)
    _past_secrets = (*kept, *sorted(secrets))[-max(_MAX_PAST_SECRETS, len(secrets)) :]


@contextmanager
def secrets_of_one_call() -> Iterator[None]:
    """Give the registry back at the end as the call found it, so that what one caller's call
    learned does not reach the next one.

    What the host registers meanwhile stays, and the host's own log lines stay masked for the
    call's secrets too (:data:`_past_secrets`). Mask what the caller gets before this ends:
    afterwards another call may run, and mask it with its own secrets.
    """
    global _call, _known_secrets
    with _registry_lock:
        secrets, warned, outer = set(_known_secret_set), set(_warned), _call
        call = _call = _Call(frozenset(threading.enumerate()))
    mark = _CALL.set(call)
    try:
        yield
    finally:
        with _registry_lock:
            _call = outer
            if outer is not None:
                outer.of_the_host |= call.of_the_host
            kept = secrets | call.of_the_host
            _remember_for_the_host(_known_secret_set - kept)
            _known_secret_set.clear()
            _known_secret_set.update(kept)
            _known_secrets = tuple(sorted(kept, key=lambda s: (-len(s), s)))
            _warned.clear()
            _warned.update(warned)
        # Last: a coroutine of a loop that was closed is ended in another context, where the mark
        # cannot be taken back, and nothing after this would run.
        with suppress(ValueError):
            _CALL.reset(mark)


def register_secrets(values: Iterable[Any], *, credential_key: bool = False) -> int:
    """Register several literals; returns how many were accepted."""
    return sum(1 for value in values if register_secret(value, credential_key=credential_key))


def collect_secret_values(payload: Any, *, max_depth: int = 12) -> tuple[str, ...]:
    """Walk ``payload`` and return the string values held under sensitive keys.

    Only a value whose OWN key is credential-shaped is collected — a container
    under a sensitive key is recursed into normally rather than having all of
    its leaves swept up, so ``credentials: {password: …, user: bob}`` yields
    the password and not the username. Over-collecting would blanket-mask
    ordinary identifiers everywhere they appear. A key that names a mode
    (``authn``, ``auth_type``) holds a mode word as a rule, so a value under
    it is collected unless it is a known mode word (:data:`AUTH_MODE_WORDS`):
    ``custom`` is left alone, any other value is a secret.

    Used both to feed :func:`register_secret` and, for one-shot callers that do
    not want a process-wide side effect, to build ``extra_secrets`` for a
    single :func:`redact_secret_text` call.
    """
    found: list[str] = []
    seen: set[int] = set()

    def _walk(node: Any, depth: int, key_is_sensitive: bool, mode_key: bool = False) -> None:
        if depth <= 0:
            return
        if isinstance(node, str):
            # A mode key keeps a known mode word out: it is a word of ordinary text.
            holds_secret = key_is_sensitive or (mode_key and not is_auth_mode_word(node))
            if holds_secret and _acceptable_secret(node, credential_key=True) is not None:
                found.append(node)
            return
        if isinstance(node, Mapping):
            if id(node) in seen:
                return
            seen.add(id(node))
            for key, item in node.items():
                _walk(item, depth - 1, _is_secret_holding_key(key), is_auth_mode_key_name(key))
            return
        if isinstance(node, (list, tuple, set, frozenset)):
            if id(node) in seen:
                return
            seen.add(id(node))
            for item in node:
                _walk(item, depth - 1, key_is_sensitive, mode_key)

    _walk(payload, max_depth, False)
    # De-duplicate, keep longest-first so a nested secret can't leave a tail.
    return tuple(sorted(set(found), key=lambda s: (-len(s), s)))


def register_secrets_from_payload(payload: Any, *, max_depth: int = 12) -> int:
    """Register every credential-shaped literal found in ``payload``: each is held under a key
    that names a credential, so a short one is registered too."""
    return register_secrets(
        collect_secret_values(payload, max_depth=max_depth), credential_key=True
    )


# Env harvesting is governed by an ALLOWLIST of name suffixes, deliberately
# NOT by ``_is_sensitive_key``. That predicate is a substring matcher tuned for
# mapping keys inside a payload, where over-matching costs a redundant mask
# where the value stands (the literal registry leaves out a known mode word under
# the keys that only name a mode, ``_names_auth_mode``). Applied to the environment it
# over-collects badly, and every
# over-collection registers a NON-secret literal that is then masked everywhere
# it appears. Measured on a real shell during this fix:
#
#   SNOWFLAKE_AUTHENTICATOR=snowflake  -> "snowflake" registered; the live
#       ``fluid apply`` then logged ``"provider": "***REDACTED***"``
#   SSH_AUTH_SOCK=/private/tmp/.../s   -> a socket path registered
#   CLAUDE_CODE_OAUTH_SCOPES=user:...  -> an OAuth scope list registered
#   CLAUDE_CODE_SDK_HAS_OAUTH_REFRESH=1 -> a boolean, warned about on every run
#
# A suffix allowlist keeps the coverage that matters (``*_PASSWORD``,
# ``*_API_KEY``, ``*_TOKEN``, ``*_SECRET``, ``*_PAT``) and excludes all four of the above.
# Deliberately absent: ``*_CREDENTIALS`` (``GOOGLE_APPLICATION_CREDENTIALS`` is
# a file path) and ``*_URL`` (a connection URL's password is already masked by
# ``_redact_url_userinfo``, which ends it at an ``@`` that RFC 3986 and the URL
# parsers require rather than at one it guesses, so it cannot truncate, and registering the
# whole URL would additionally mask the host, which is safe and useful to log).
_SECRET_ENV_SUFFIXES = (
    "PASSWORD",
    # the database clients' password variables; never ``_PWD`` or ``PWD``, which name a
    # working directory (``PWD``, ``OLDPWD``, ``OLD_PWD``)
    "DB_PWD",
    "MYSQL_PWD",
    "PASSWD",
    "PASSPHRASE",
    # ``SECRET`` subsumes CLIENT_SECRET / *_SECRET; ``TOKEN`` subsumes
    # AUTH_TOKEN / SESSION_TOKEN / SAS_TOKEN / OAUTH_TOKEN. Spelled short on
    # purpose — a longer list is easier to get wrong than ``endswith``.
    "SECRET",
    "TOKEN",
    # a personal access token (``GITHUB_PAT``, ``AZURE_DEVOPS_EXT_PAT``), as the dotenv policy's
    # ``_PAT`` suffix reads it; the underscore keeps ``PATH`` and ``CLASSPATH`` out
    "_PAT",
    "API_KEY",
    "APIKEY",
    "ACCESS_KEY",
    "SECRET_KEY",
    "PRIVATE_KEY",
)


def register_secrets_from_environ(environ: Mapping[str, str] | None = None) -> int:
    """Register the values of credential-named environment variables.

    This is where the process's own credentials come from in practice
    (``SNOWFLAKE_PASSWORD``, ``*_API_KEY``, ``*_TOKEN``), and it is the case
    the pattern layer handles worst: a password containing a ``;`` or a space
    is truncated by any assignment regex, but is masked whole once its literal
    is known. Called once at CLI logging setup.

    Only names ending in :data:`_SECRET_ENV_SUFFIXES` are harvested — see the
    note there for why a substring predicate is the wrong tool here.
    """
    env = os.environ if environ is None else environ
    accepted = 0
    for name, value in env.items():
        if not name.upper().endswith(_SECRET_ENV_SUFFIXES):
            continue
        # the name vouches for the value: kept at any length
        accepted += int(register_secret(value, credential_key=True))
        if (
            isinstance(value, str)
            and value.strip()
            and len(value) < _MIN_REGISTERED_SECRET_LEN
            and not _is_harmless_literal(value)
        ):
            _warn_short_environ_value(name)
    return accepted


def _warn_short_environ_value(name: str) -> None:
    """One warning per variable that holds a credential shorter than the printed rule's floor.

    Such a value (``AWS_SECRET_ACCESS_KEY=test`` for a local emulator) is masked in log records and
    in what forge keeps, but not in printed output and not in the files ``--out`` and ``--report``
    write, where it is a common word more often than a secret. Names the variable, never the value.
    """
    _warn_once(
        f"short-environ:{name.upper()}",
        "%s holds a value shorter than %d characters: it is not masked in printed output or in "
        "--out and --report files (log records and what forge stores still mask it). Use a longer "
        "credential for anything but a local emulator.",
        name,
        _MIN_REGISTERED_SECRET_LEN,
    )


def forget_known_secrets() -> None:
    """Drop every registered secret. For tests and long-lived-process teardown."""
    global _known_secrets, _past_secrets
    with _registry_lock:
        _known_secret_set.clear()
        _known_secrets = _past_secrets = ()
        _warned.clear()


def known_secret_count() -> int:
    """How many literals the exact-match layer currently holds."""
    return len(_known_secrets)


def redact_known_values(
    text: str,
    *,
    placeholder: str = _REDACTED,
    extra: Iterable[str] = (),
    short_values: bool = True,
) -> str:
    """Replace every registered (and ``extra``) literal secret in ``text``.

    Each secret is also masked in its URL-encoded spellings
    (:func:`_url_spellings`), which a log line or an error that prints a URL
    holding it carries.

    ``placeholder`` differs between the two layers (``***REDACTED***``
    globally, ``[REDACTED]`` in the Snowflake twin), so it is a parameter —
    the registry itself is shared, which is what keeps the layers from
    drifting.

    A value split by a terminal control sequence is masked too
    (:func:`redact_through_terminal_readings`).

    ``short_values=False`` leaves a value shorter than :data:`_MIN_REGISTERED_SECRET_LEN`
    unmasked: for the printed surfaces that ask for it (see :func:`fluid_build._console._redact_str`),
    where such a value is a common word (``test``) more often than a secret. Every other
    caller, log records and stored files (run records, receipts) included, keeps the default.
    """
    if not isinstance(text, str) or not text:
        return text
    # Read once: each reading of the text needs every value.
    held = tuple(extra) if extra else ()
    if not held and not _visible_secrets():
        return text
    if not _holds_terminal_sequence(text):
        return _redact_known_values(
            text, placeholder=placeholder, extra=held, short_values=short_values
        )
    return redact_through_terminal_readings(
        text,
        lambda part: _redact_known_values(
            part, placeholder=placeholder, extra=held, short_values=short_values
        ),
        placeholder,
    )


def redact_held_secrets(text: str, *, extra: Iterable[str] = ()) -> str:
    """``text`` with the secrets known to be secrets masked: the registered ones, ``extra``, and
    the password of a URL. No pattern reads a word as a secret for how it looks, so a text that
    holds none of them comes back as it is (:func:`redact_secret_text` reads patterns too)."""
    return _redact_url_userinfo(redact_known_values(text, extra=extra))


def mask_assigned_tails(text: str, placeholder: str) -> str:
    """``text`` with the value after ``placeholder=`` masked as well.

    A registered value that is followed by ``=`` is a key (``ss=b&sig``) and what follows
    the ``=`` is its value: both are masked, so a key written as a known value cannot
    expose it. It runs once, after the patterns, so the patterns still see every key word
    that follows a known value (``prod=1|password=...``).
    """
    if placeholder + "=" not in text:
        return text
    return re.sub(re.escape(placeholder) + r"=[^\s&;,\"']*", placeholder, text)


def _redact_known_values(
    text: str, *, placeholder: str, extra: tuple[str, ...], short_values: bool = True
) -> str:
    """:func:`redact_known_values` on one reading of the text."""
    candidates: tuple[str, ...] = _visible_secrets()
    passed: frozenset[str] = frozenset()
    if extra:
        # What a caller passes it holds as a credential, so a short one counts too.
        accepted = [
            s for s in (_acceptable_secret(e, credential_key=True) for e in extra) if s is not None
        ]
        if accepted:
            passed = frozenset(accepted)
            candidates = tuple(sorted(set(candidates).union(accepted), key=lambda s: (-len(s), s)))
    if not candidates:
        return text
    forms = [(secret, len(secret) < _MIN_REGISTERED_SECRET_LEN) for secret in candidates]
    if not short_values:
        # Only the registry's short values follow the printed rule: a value the caller passed
        # for this call (a URI's password) is masked at any length.
        forms = [form for form in forms if not form[1] or form[0] in passed]
        if not forms:
            return text
    if "%" in text or "+" in text:
        # A value written into a URL (a password in a connection string, a token in a query)
        # is printed in its URL-encoded spelling: that spelling is the same secret.
        forms.extend(
            (spelling, short)
            for secret, short in list(forms)
            for spelling in _url_spellings(secret)
        )
        forms.sort(key=lambda form: (-len(form[0]), form[0]))
    for secret, short in forms:
        if short:
            # Held under a credential's key, at any length: masked where it stands as a whole
            # word (never inside ``development``), so the line around it survives.
            text = re.sub(
                r"(?<![A-Za-z0-9_])" + re.escape(secret) + r"(?![A-Za-z0-9_])",
                placeholder,
                text,
            )
        elif secret in text:
            text = text.replace(secret, placeholder)
    return text


def _url_spellings(secret: str) -> tuple[str, ...]:
    """How ``secret`` is spelled inside a URL, when that differs from ``secret``.

    Percent-encoded as :func:`urllib.parse.quote` writes it (with ``/`` kept, its
    default, and escaped, as in a userinfo), and form-encoded as
    :func:`urllib.parse.quote_plus` and Java's ``URLEncoder`` write it (a space
    as ``+``; Java keeps ``*`` and escapes ``~``). Each uses upper-case hex.
    """
    if _URL_PLAIN_RE.fullmatch(secret):
        return ()
    from urllib.parse import quote, quote_plus

    try:
        spellings = {
            quote(secret),
            quote(secret, safe=""),
            quote_plus(secret),
            quote_plus(secret, safe="*").replace("~", "%7E"),
        }
    except UnicodeError:
        # A lone surrogate has no UTF-8 bytes, so no URL spelling; the log line must not fail.
        return ()
    spellings.discard(secret)
    return tuple(sorted(spellings))


# The pre-2026-10 name, kept so library callers keep working. Internal code
# calls ``redact_known_values``: CodeQL's sensitive-data heuristic treats a
# call to a function whose name contains "secret" as a SOURCE of secrets
# (``SensitiveFunctionCall``), so every call to the old name made the
# redactor's own OUTPUT look like a credential, and each log line or file
# that carried already-redacted text was reported as a clear-text leak.
# Names containing "redact" are on CodeQL's ``notSensitiveRegexp`` list
# (github/codeql shared/concepts/.../SensitiveDataHeuristics.qll).
mask_known_secrets = redact_known_values


def _mask_assignment(match: "re.Match[str]", mark: str = _REDACTED) -> str:
    """Replace the value of a ``key=value`` assignment, keeping the key name.

    ``quote`` is ``''`` for an unquoted value; re-emitting it keeps the
    surrounding structure (JSON / repr) intact. A bare value after a quoted key (a JSON
    member's number or ``true``) is written as a string, so a document that parsed still does.
    """
    quote = match.group("quote") or ""
    sep = match.group("sep")
    if not quote and sep[:1] in "\"'":
        quote = sep[0]
    return f"{match.group('key')}{sep}{quote}{mark}{quote}"


def _is_basic_credential(value: str) -> bool:
    """Whether ``value`` is base64 of ``user:password`` text (RFC 7617), as a ``Basic``
    credential is. ``base64`` is imported here: it stays off the ``fluid --help`` path."""
    import base64
    import binascii

    try:
        decoded = base64.b64decode(value + "=" * (-len(value) % 4), validate=True)
        text = decoded.decode("utf-8")
    except (binascii.Error, ValueError):
        # binascii.Error and UnicodeDecodeError are ValueErrors.
        return False
    return ":" in text and text.isprintable()


def _mask_basic_credential(match: "re.Match[str]", mark: str) -> str:
    """:data:`_BASIC_CREDENTIAL_RE`'s match with the credential masked, when it is one."""
    if _is_basic_credential(match.group(2)):
        return match.group(1) + mark
    return match.group(0)


def _mask_pem_blocks(text: str, mark: str) -> str:
    """``text`` with each PEM private-key block, from its BEGIN line to the first END line after
    it, replaced by ``mark``.

    The END line is looked for once per block: when a BEGIN line has no END line after it, no
    later BEGIN line has one either, so the scan stops there. A text of many BEGIN lines and no
    END line costs time linear in its length, where a ``BEGIN.*?END`` pattern reads from every
    BEGIN line to the end of the text, which costs the square of its length.
    """
    if "PRIVATE KEY-----" not in text:
        return text
    pieces: list[str] = []
    done = 0
    while (begin := _PEM_BEGIN_RE.search(text, done)) is not None:
        end = _PEM_END_RE.search(text, begin.end())
        if end is None:
            break
        pieces += (text[done : begin.start()], mark)
        done = end.end()
    if not pieces:
        return text
    pieces.append(text[done:])
    return "".join(pieces)


def _mask_value(match: "re.Match[str]", mark: str) -> str:
    """``key``, ``sep`` and a masked ``value`` (a pattern's named groups): a quoted value keeps its
    quotes."""
    value = match.group("value")
    quote = value[:1] if value[:1] in "\"'" and len(value) > 1 and value[-1] == value[0] else ""
    return f"{match.group('key')}{match.group('sep')}{quote}{mark}{quote}"


def _mask_quoted_value(match: "re.Match[str]", mark: str) -> str:
    """:func:`_quoted_pattern`'s match with the text between its quotes masked."""
    quote = match.group("quote")
    return f"{match.group('key')}{match.group('sep')}{quote}{mark}{quote}"


def _mask_quoted_value_and_say_so(match: "re.Match[str]", mark: str) -> str:
    """The same for :func:`_wider_rules`, with :data:`_REST_OF_THE_LINE` where it is needed."""
    rest = match.group("quote") == '"' and match.group("value").endswith("\\\\")
    return _mask_quoted_value(match, mark) + (_REST_OF_THE_LINE if rest else "")


def _closing_quote(value: str, quote: str) -> int:
    """The index of the quote that closes the string ``value`` opens, backslash escapes read, or
    -1 when it does not close."""
    index = 1
    while index < len(value):
        char = value[index]
        if char == "\\":
            index += 2
            continue
        if char == quote:
            return index
        index += 1
    return -1


_STRUCTURE_TAIL_RE = re.compile(r"[\]})]+")


def _mask_layer_assignment(match: "re.Match[str]", mark: str) -> str:
    """A provider logger's ``key``/``sep``/``value`` assignment match with its value masked, the
    document around it kept.

    Those loggers read a value as an optional quoted string and then an unquoted tail, both
    masked. A closed quoted string keeps its quotes, and a tail of closing brackets after it is
    the document's (``{"distortion_key": "..."}``), not the value's, so it is kept. A bare value
    after a quoted key is a member's number or ``true``: the closing brackets after it are kept
    and the mark is written as a string, so a line that parsed as JSON still does.
    """
    key, sep, value = match.group("key"), match.group("sep"), match.group("value")
    quote = value[:1]
    if quote in ('"', "'"):
        end = _closing_quote(value, quote)
        if end > 0:
            tail = value[end + 1 :]
            kept = tail if _STRUCTURE_TAIL_RE.fullmatch(tail) else ""
            return f"{key}{sep}{quote}{mark}{quote}{kept}"
    elif sep[:1] in "\"'":
        bare = value.rstrip("]})")
        return f"{key}{sep}{sep[0]}{mark}{sep[0]}{value[len(bare):]}"
    return f"{key}{sep}{mark}"


def _mask_between_groups(match: "re.Match[str]", mark: str) -> str:
    """The first and the last group of ``match`` kept, what lies between them masked."""
    return f"{match.group(1)}{mark}{match.group(match.re.groups)}"


def json_member_pattern(keys: str) -> "re.Pattern[str]":
    """A JSON member whose key is one of ``keys`` (an alternation, any case) and whose value is
    a string, read to its closing quote with backslash escapes inside it. Two groups (up to the
    opening quote, and the closing quote), so :func:`apply_layer_patterns` masks the string's
    text and keeps the member. Linear: each character is read once."""
    return re.compile(r'(?i)("(?:' + keys + r')"\s*:\s*")(?:[^"\\]|\\.)*(")')


def apply_layer_patterns(text: str, patterns: Iterable["re.Pattern[str]"], mark: str) -> str:
    """``text`` with every match of a provider logger's own ``patterns`` masked as ``mark``.

    Three shapes, by the pattern's groups: named ``key``/``sep``/``value`` groups keep the key,
    the separator and the document around the value (:func:`_mask_layer_assignment`); two or
    more unnamed groups keep the first and the last around the mark (``\\1<mark>\\2``); any other
    pattern is masked whole. The loggers run them after :func:`_redact_secret_text`'s core, so a
    rule only one logger has can only mask more there.
    """
    for pattern in patterns:
        if "key" in pattern.groupindex and "value" in pattern.groupindex:
            text = pattern.sub(lambda m: _mask_layer_assignment(m, mark), text)
        elif pattern.groups >= 2:
            text = pattern.sub(lambda m: _mask_between_groups(m, mark), text)
        else:
            text = pattern.sub(mark, text)
    return text


def _is_jose_header(segment: str) -> bool:
    """Whether ``segment`` is a JOSE protected header: base64url of a JSON object with
    the ``alg`` member that RFC 7515 and RFC 7516 (section 4.1.1 each) require.

    detect-secrets' ``JwtTokenDetector.is_formally_valid`` checks a JWT the same way,
    by decoding its parts and parsing them as JSON. A dotted name's part decodes to
    bytes that are not JSON, and ``alg`` keeps a short one such as ``e30`` (``{}``) from
    counting. The imports are deferred: ``base64`` stays off the ``fluid --help`` path,
    which loads this module for its logging filter.
    """
    import base64
    import json

    try:
        decoded = json.loads(base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4)))
        return isinstance(decoded, dict) and "alg" in decoded
    except (ValueError, RecursionError):
        # binascii.Error, UnicodeDecodeError and JSONDecodeError are ValueErrors.
        return False


def _holds_jose_header(segment: str) -> bool:
    """Whether ``segment`` is a JOSE header, or ends in one glued to a word.

    A header is base64url of ``{``, so it starts with ``e``: a glued one starts at an
    ``e`` after ``-`` or ``_`` (``x-ewog…``, ``token_eyAi…``) or at an ``eyJ``
    (``tokeneyJ…``). At most :data:`_GLUED_HEADER_TRIES` of those places are tried.
    """
    if _is_jose_header(segment):
        return True
    tries = 0
    at = segment.find("e", 1)
    while at > 0 and tries < _GLUED_HEADER_TRIES:
        if segment[at - 1] in "-_" or segment.startswith("eyJ", at):
            tries += 1
            if _is_jose_header(segment[at:]):
                return True
        at = segment.find("e", at + 1)
    return False


def _mask_if_jose(match: "re.Match[str]", placeholder: str) -> str:
    """The ``_JWT_RE`` run ``match`` with the JOSE token in it masked, else unchanged.

    The token may start in any segment: one glued after a dotted name
    (``northwind_towers.x-<header>.<payload>``) is masked, the name kept.
    """
    segments = match.group(0).split(".")
    for index, segment in enumerate(segments):
        if _holds_jose_header(segment):
            return ".".join(segments[:index] + [placeholder])
    return match.group(0)


def redact_jose_tokens(text: str, *, placeholder: str = _REDACTED) -> str:
    """``text`` with every JWT, JWS and JWE masked, and dotted names left as written.

    One implementation for both redaction layers: the Snowflake twin
    (``providers/snowflake/util/logging.py``) calls it with its own placeholder, so the two
    cannot drift.
    """
    if not isinstance(text, str) or not text:
        return text
    if not _holds_terminal_sequence(text):
        return _redact_jose_tokens(text, placeholder=placeholder)
    return redact_through_terminal_readings(
        text, lambda part: _redact_jose_tokens(part, placeholder=placeholder), placeholder
    )


def _redact_jose_tokens(text: str, *, placeholder: str) -> str:
    """:func:`redact_jose_tokens` on one reading of the text."""
    text = _JWT_ANCHORED_RE.sub(placeholder, text)
    # Before the two-segment rule, which would mask an ``eyJ`` payload and its
    # signature and leave a header this rule no longer sees as one token.
    text = _JWT_RE.sub(lambda match: _mask_if_jose(match, placeholder), text)
    return _JWT_TWO_SEGMENT_RE.sub(placeholder, text)


def redact_provider_tokens(text: str, *, placeholder: str = _REDACTED) -> str:
    """``text`` with every provider-specific token shape masked (Stripe, GitHub, the cloud and
    model-provider API keys, Slack, GitLab, Fernet, ...): shapes distinctive enough that a
    match is a leak wherever it stands, with no ``key=`` in front. For callers that read a
    value that is no log line, a data path for one, where the assignment rules would misread
    ``a=b`` segments."""
    if not isinstance(text, str) or not text:
        return text
    if not _holds_terminal_sequence(text):
        return _redact_provider_tokens(text, placeholder=placeholder)
    return redact_through_terminal_readings(
        text, lambda part: _redact_provider_tokens(part, placeholder=placeholder), placeholder
    )


def _redact_provider_tokens(text: str, *, placeholder: str) -> str:
    """:func:`redact_provider_tokens` on one reading of the text."""
    text = _STRIPE_KEY_RE.sub(placeholder, text)
    text = _GITHUB_TOKEN_RE.sub(placeholder, text)
    for provider_re in _PROVIDER_KEY_RES:
        text = provider_re.sub(placeholder, text)
    return _FERNET_TOKEN_RE.sub(placeholder, text)


def _url_userinfo_span(
    text: str, start: int, run_end: int, last_at: int, stops: list[int]
) -> tuple[int, int]:
    """The ``:`` that starts the password in the userinfo of the URL whose authority begins at
    ``start``, and the ``@`` that ends it.

    Returns ``(colon, at)``: ``at`` is -1 when the URL has no userinfo; ``colon`` is -1 when the
    userinfo is a user name alone. ``run_end`` ends the run of text the URL sits in, ``last_at``
    is the last ``@`` in it, and ``stops`` holds the ``@``, ``?`` and ``#`` of the run, found
    on the first URL that needs them (a list the caller empties when a run ends). The rules are
    in the note above :data:`_URL_SCHEME_RE`.
    """
    stop = _URL_AUTHORITY_END_RE.search(text, start, run_end)
    authority_end = stop.start() if stop is not None else run_end
    first = text.find("@", start, authority_end)
    if first >= 0:
        # An "@" inside the authority: the userinfo ends at the last one, before any quote.
        quote = _URL_QUOTE_RE.search(text, first + 1, authority_end)
        at = text.rfind("@", first, quote.start() if quote is not None else authority_end)
        return text.find(":", start, at), at
    colon = text.find(":", start, authority_end)
    if (
        colon < 0
        or last_at <= authority_end
        or text.find("[", start, authority_end) >= 0
        or _URL_QUOTE_RE.search(text, start, authority_end) is not None
        or _URL_NOT_A_PORT_RE.search(text, start, authority_end) is None
    ):
        return colon, -1
    # The userinfo runs past a "/": to the first "@" after it, unless a "?", a "#" or a quote
    # comes first (an "@" after one sits in a query, a fragment or the next value of a
    # document), and on over the later ones that sit before the end of the host. ``stops`` is read by position, so a run with many URLs is not
    # scanned once for each.
    if not stops:
        stops.extend(m.start() for m in _URL_STOP_RE.finditer(text, start, run_end))
    first_at = stops[bisect_left(stops, authority_end)]
    if text[first_at] != "@":
        return colon, -1
    stop = _URL_AUTHORITY_END_RE.search(text, first_at + 1, run_end)
    return colon, text.rfind("@", first_at, stop.start() if stop is not None else run_end)


def _may_hold_userinfo(text: str) -> bool:
    """Whether ``text`` can hold a URL with userinfo: an ``@``, and a ``://`` as written or
    percent-encoded."""
    return "@" in text and ("://" in text or "%" in text)


def _redact_url_userinfo(text: str, *, placeholder: str = _REDACTED) -> str:
    """``text`` with the password in the userinfo of every URL in it masked.

    The rules, and why this is a scan and not one pattern, are in the note above
    :data:`_URL_SCHEME_RE`. The work is linear in the length of the text: a run of text with no
    space, tab or line break is measured once, with its last ``@``; each URL in it reads its
    authority and, when it has to, on to the ``@`` that ends its password (:func:`_url_userinfo_span`);
    and the scan goes on after that ``@``, so no character is read for a second URL.
    ``placeholder`` is the layer's.
    """
    if not _may_hold_userinfo(text):
        return text
    pieces: list[str] = []
    copied = 0  # text[:copied] is in ``pieces``
    pos = 0  # where the next scheme is looked for
    run_end = -1  # the end of the run of text that holds the scheme being read
    last_at = -1  # the last "@" in that run
    stops: list[int] = []  # the "@", "?" and "#" of that run, once a URL in it needs them
    while True:
        scheme = _URL_SCHEME_RE.search(text, pos)
        if scheme is None:
            break
        start = scheme.end()
        if start >= run_end:
            stop = _URL_RUN_END_RE.search(text, start)
            run_end = stop.start() if stop is not None else len(text)
            last_at = text.rfind("@", start, run_end)
            stops.clear()
        if last_at < start:
            pos = run_end  # no "@" is left in this run, for this URL or a later one in it
            continue
        colon, at = _url_userinfo_span(text, start, run_end, last_at, stops)
        if at < 0:
            pos = start  # no userinfo in this URL
            continue
        pos = at + 1
        if colon < 0 or colon + 1 >= at or text[colon + 1 : at] in ("***", placeholder):
            continue  # a user name alone, an empty password, or one masked already
        pieces.append(text[copied : colon + 1])
        pieces.append(placeholder)
        copied = at
    if not pieces:
        return text
    pieces.append(text[copied:])
    return "".join(pieces)


def redact_secret_text(
    text: str,
    *,
    extra_secrets: Iterable[str] = (),
    short_values: bool = True,
    known_values: bool = True,
    placeholder: str = _REDACTED,
) -> str:
    """Redact secret-like substrings in plain text.

    ``extra_secrets`` are literals to mask for THIS call only — for callers
    that hold a credential but must not register it process-wide (e.g. the
    Snowflake IaC table COMMENT, which carries whatever one contract spelled
    inline and should not affect redaction of anything else).

    A secret next to or inside a terminal control sequence is masked too
    (:func:`redact_through_terminal_readings`).

    ``known_values=False`` runs the patterns only: the credentials this process holds (the
    environment's ``*_PASSWORD`` values, say) are not looked for. A document written for others,
    which must not depend on the environment that wrote it, asks for this; the default is
    unchanged for every other layer.

    ``short_values=False``: a registered value shorter than 6 characters is not masked by its
    literal (see :func:`redact_known_values`); the ``key=value`` patterns still apply. Pass it
    only for the printed or emitted surfaces that ask for it (see
    :func:`fluid_build._console._redact_str`), never for a log record or a stored file.

    ``placeholder`` is what a secret becomes; a provider logger passes its own (``[REDACTED]``).
    """
    if not isinstance(text, str) or not text:
        return text
    # Read once: each reading of the text needs every value.
    held = tuple(extra_secrets) if extra_secrets else ()
    if not _holds_terminal_sequence(text):
        return _redact_secret_text(
            text,
            extra_secrets=held,
            short_values=short_values,
            known_values=known_values,
            placeholder=placeholder,
        )
    return redact_through_terminal_readings(
        text,
        lambda part: _redact_secret_text(
            part,
            extra_secrets=held,
            short_values=short_values,
            known_values=known_values,
            placeholder=placeholder,
        ),
        placeholder,
    )


def _redact_secret_text(
    text: str,
    *,
    extra_secrets: tuple[str, ...],
    short_values: bool = True,
    known_values: bool = True,
    placeholder: str = _REDACTED,
    extras: Callable[[str, str], str] | None = None,
) -> str:
    """:func:`redact_secret_text` on one reading of the text: the one core every redaction layer
    runs (the console, the log filter and the four provider loggers).

    ``placeholder`` is the layer's. Every pass writes a mark: the placeholder itself when it is
    the global one, else :data:`KNOWN_VALUE_SENTINEL`, which holds no character an assignment
    stops at (``[REDACTED]`` holds ``]``), so a value that holds a mark is still read whole by
    the passes after it; the mark becomes the placeholder at the end. ``extras(text, mark)`` is a
    provider logger's own pass (:func:`apply_layer_patterns`), run at the end of each reading by
    name (:func:`_mask_by_names`): a rule only one logger has can only mask more there, and a new secret shape added here reaches all of
    them.
    """
    mark = placeholder if placeholder == _REDACTED else KNOWN_VALUE_SENTINEL
    # Layer 1 FIRST: remove the literals we hold before any pattern gets a
    # chance to chew a value into a truncated fragment.
    redacted = (
        _redact_known_values(text, placeholder=mark, extra=extra_secrets, short_values=short_values)
        if known_values
        else text
    )
    # A name written with a space (``bearer token: ...``, ``API key: ...``) is one word for the rules
    # below, before the first of them takes the word after ``bearer`` for the value.
    redacted, spoken = join_spoken_names(redacted, mark)
    # The same as SQL writes it, with neither ``:`` nor ``=`` (``PASSWORD '...'``).
    redacted = mask_sql_credentials(redacted, mark)
    redacted = _BEARER_RE.sub(lambda m: m.group(1) + mark, redacted)
    redacted = _BASIC_AUTH_RE.sub(lambda m: m.group(1) + mark, redacted)
    redacted = _BASIC_CREDENTIAL_RE.sub(lambda m: _mask_basic_credential(m, mark), redacted)
    # PEM blocks first: a multiline key block can itself contain ``.``/``=``
    # runs that would otherwise be partially mangled by the token regexes.
    redacted = _mask_pem_blocks(redacted, mark)
    redacted = _redact_jose_tokens(redacted, placeholder=mark)
    # S-010: provider-token shapes run before the assignment regex so
    # ``api_key=sk_live_...`` hits the Stripe pattern in addition to the
    # assignment pattern, which also works.
    redacted = _redact_provider_tokens(redacted, placeholder=mark)
    # Mask the password in any ``scheme://user:password@host`` URL (scheme/user/  # pragma: allowlist secret
    # host preserved). Runs before the assignment regex so a credentialed URL is
    # scrubbed even when its key name isn't credential-shaped (``uri=https://u:p@h``,
    # ``connection_url=...``).
    redacted = _redact_url_userinfo(redacted, placeholder=mark)
    # The readings the scan leaves to others: a database URL as SQLAlchemy reads it, a URL
    # encoded whole, and a login with no scheme.
    redacted = _DB_URL_PASSWORD_RE.sub(lambda m: _mask_login(m, mark, placeholder), redacted)
    if "%40" in redacted:
        redacted = _ENCODED_URL_USERINFO_RE.sub(
            lambda m: _mask_login(m, mark, placeholder), redacted
        )
    # A token as the only userinfo (``https://<token>@host``), which has no ``:`` to start at.
    redacted = _URL_TOKEN_USERINFO_RE.sub(lambda m: m.group(1) + mark + m.group(2), redacted)
    # The same for an Oracle JDBC URL, whose login has no ``://`` and no ``:`` before the password.
    redacted = _ORACLE_JDBC_RE.sub(lambda m: m.group(1) + mark + m.group(2), redacted)
    redacted = _ORACLE_EZCONNECT_RE.sub(lambda m: m.group(1) + mark + m.group(2), redacted)
    redacted = _SCHEMELESS_USERINFO_RE.sub(lambda m: _mask_login(m, mark, placeholder), redacted)
    # Mask the whole sasl.jaas.config value BEFORE the assignment regex (which
    # would only catch an inner ``password=`` and leave a non-standard secret).
    redacted = _JAAS_CONFIG_RE.sub(lambda m: m.group(1) + mark + m.group(3), redacted)
    redacted = _mask_named_values(redacted, mark, extras)
    redacted = give_spoken_names_back(mask_assigned_tails(redacted, mark), spoken)
    return redacted if mark == placeholder else redacted.replace(mark, placeholder)


@dataclass(frozen=True)
class _NameRules:
    """The rules that find a value by the name in front of it."""

    braced: re.Pattern[str]
    member: re.Pattern[str]
    quoted: re.Pattern[str]
    quoted_pwd: re.Pattern[str]
    assignment: re.Pattern[str]
    pwd_assignment: re.Pattern[str]
    attribute: re.Pattern[str]
    first_attribute: re.Pattern[str]
    wider: bool


def _name_rules(words: str, *, wider: bool = False) -> _NameRules:
    def of_pwd(rule: re.Pattern[str]) -> re.Pattern[str]:
        return re.compile(rule.pattern.replace(_PWD_KEY, _WIDER_PWD_KEY)) if wider else rule

    return _NameRules(
        braced=_braced_pattern(words),
        member=_member_pattern(words),
        quoted=_quoted_pattern(words, wider=wider),
        quoted_pwd=of_pwd(_QUOTED_PWD_RE),
        assignment=_assignment_pattern(words, wider=wider),
        pwd_assignment=of_pwd(_PWD_ASSIGNMENT_RE),
        attribute=_attribute_pattern(words),
        first_attribute=_first_attribute_pattern(words),
        wider=wider,
    )


_NAME_RULES = _name_rules(_CREDENTIAL_KEY_WORDS)


@functools.lru_cache(maxsize=1)
def _wider_rules() -> _NameRules:
    """The rules for more names and longer values. Compiled at their first use."""
    return _name_rules(_WIDER_KEY_WORDS, wider=True)


@functools.lru_cache(maxsize=1)
def _wider_sign_re() -> re.Pattern[str]:
    """What a text holds that :func:`_wider_rules` read in another way than the first rules: one of
    their names, a name behind a written line break, a name behind another one, a long value,
    ``b'...'``, a doubled backslash or a written quote, an element, or a cookie."""
    return re.compile(
        r"Pass(?:word|phrase)|ClientSecret|(?i:(?:access|refresh|rotation)[_-]?token"
        r"|secret[_-]?binary|saml[_-]?(?:assertion|response)|cookie)|\\|[bB]['\"]|<[A-Za-z_]"
        r"|(?:=>|[:=])[\s\[{('\"]{0,16}[A-Za-z0-9_.-]{2,192}['\"]?\s{0,8}[:=]\s"
        rf"|[^\s,;}}\]]{{{LONG_VALUE}}}"
    )


#: A part of every name that :func:`_wider_rules` look for, of the elements and of the cookies, and
#: the mark one of the rules leaves for another. Read with the flag of the rules.
_PART_OF_A_NAME_RE = re.compile(
    r"(?i)key|secret|token|pass|auth|cred|pw|pat|salt|signature|saml|cookie|" + _REST_OF_THE_LINE
)


def _can_hold_a_name(text: str) -> bool:
    """Whether the wider rules can find anything in ``text``. The counts of a nested JSON object
    look like a name behind another one, and the first compiling of the rules takes longer than
    all else in a command's log.

    When in doubt, yes: for a letter that is not ASCII, since a rule that ignores case takes a few
    of them for a plain one (the dotless ``i``, the long ``s``), and when the look itself fails.
    """
    try:
        return not text.isascii() or _PART_OF_A_NAME_RE.search(text) is not None
    except Exception:  # noqa: BLE001 - the rules decide then
        return True


def _mask_named_values(
    text: str, mark: str, extras: Callable[[str, str], str] | None = None
) -> str:
    """``text`` with every value masked that stands behind a credential's name.

    It is read twice, by the first rules and by the wider ones. The wider ones find more, and each
    name more can also take the name behind it for its value (``InvalidPassword: Password=a b;``)
    and hide it from the rule that masks that one's value to its end. No order of the rules avoids
    that for every text. So where the wider reading shows something that the first one masks, the
    result is ``text`` with all masked that either of them masks.
    """
    first = _mask_by_names(text, mark, _NAME_RULES, extras)
    if _wider_sign_re().search(text) is None or not _can_hold_a_name(text):
        return first
    wider = _mask_by_names(text, mark, _wider_rules(), extras)
    if wider == first or not _shown(wider, mark) - _shown(first, mark):
        return wider
    from fluid_build.observability import _terminal_text

    return _terminal_text.mask_what_either_masks(text, (first, wider), mark)


def _shown(text: str, mark: str) -> Counter[str]:
    """The words and the signs of ``text`` outside its marks, counted. Not the quotes: a mark may
    bring its own. A known limit: a word that the first reading masks in one place and shows in
    another is not noticed when the wider one does it the other way round."""
    return Counter(re.findall(r"\w+|[^\w\s\"']", text.replace(mark, " ")))


def _mask_by_names(
    text: str, mark: str, rules: _NameRules, extras: Callable[[str, str], str] | None
) -> str:
    """One reading of ``text`` for :func:`_mask_named_values`, a provider logger's own rules
    (``extras``) included."""
    quoted = _mask_quoted_value_and_say_so if rules.wider else _mask_quoted_value
    # A braced connection-string value before the assignment rules, which end a value at the
    # ``;`` it may hold.
    text = rules.braced.sub(lambda m: _mask_value(m, mark), text)
    text = _CLI_FLAG_SECRET_RE.sub(lambda m: _mask_value_after(m, "flag", mark), text)
    text = _mask_container_members(text, mark, rules.member)
    text = rules.quoted.sub(lambda m: quoted(m, mark), text)
    text = _mask_pwd_keys(text, rules.quoted_pwd, lambda m: quoted(m, mark))
    if rules.wider:
        if _REST_OF_THE_LINE in text:
            # Only right behind a mark: the word may stand in a stranger's text too.
            behind = "(" + re.escape(mark) + '")' + _REST_OF_THE_LINE + r"[^\r\n]*"
            text = re.sub(behind, r"\1", text)
        # An AWS session token is longer than the value the assignment rule below reads. After the
        # rules for a value in quotes, in braces and for a list, which know where theirs ends.
        if len(text) > LONG_VALUE:
            text = _long_value_re().sub(
                lambda m: m.group("head") + (m.group("quote") or "") + mark, text
            )
    text = rules.assignment.sub(lambda m: _mask_assignment(m, mark), text)
    text = _mask_pwd_keys(text, rules.pwd_assignment, lambda m: _mask_assignment(m, mark))
    # A connection string's unbraced attribute after them: it reads on past the space or the
    # ``,`` an assignment stops at, to the ``;`` that ends the attribute, so the rest of a
    # value they masked the start of goes too, and the quote around the string stays.
    text = rules.attribute.sub(lambda m: _mask_value(m, mark), text)
    text = rules.first_attribute.sub(lambda m: _mask_value(m, mark), text)
    if extras is not None:
        text = extras(text, mark)
    if rules.wider:
        # After every other rule, so none of these can cut a value that one of them masks whole.
        lowered = text.lower()
        # A new rule here also goes into tests/observability/test_wider_rules_need_a_name.py.
        for sign, rule in (("<", _element_re), ('\\"', _nested_member_re), ("cookie", _cookie_re)):
            if sign in lowered:
                text = rule().sub(lambda m: m.group(1) + mark, text)
    return text


def _mask_login(match: "re.Match[str]", mark: str, placeholder: str) -> str:
    """A three-group login match (up to the password, the password, its end) with the password
    masked, unless it is masked already (``***`` in a printed example, or a placeholder)."""
    if match.group(2) in ("***", mark, placeholder, _REDACTED):
        return match.group(0)
    return match.group(1) + mark + match.group(3)


def _mask_container_members(text: str, mark: str, member: re.Pattern[str]) -> str:
    """``text`` with the object or array value of every credential member masked whole and
    written as a string (``{"credentials": {...}}`` becomes ``{"credentials": "<mark>"}``), read
    to its matching bracket with strings and escapes respected, up to 8,192 characters. A value
    that does not close in that span is left to the rules after this one. The brackets read in
    one call are bounded (:data:`_CONTAINER_BUDGET`), so a line of many unclosed members costs
    no more than one long one."""
    if '"' not in text:
        return text
    pieces: list[str] = []
    copied = 0
    budget = [_CONTAINER_BUDGET]
    for match in member.finditer(text):
        if match.start() < copied:
            continue
        if budget[0] <= 0:
            break
        end = _container_end(text, match.end() - 1, budget)
        if end < 0:
            continue
        pieces.append(text[copied : match.end() - 1])
        pieces.append(f'"{mark}"')
        copied = end
    if not pieces:
        return text
    pieces.append(text[copied:])
    return "".join(pieces)


#: How many quotes, backslashes and brackets :func:`_mask_container_members` reads in one call.
_CONTAINER_BUDGET = 65_536
_CONTAINER_DELIMITER_RE = re.compile(r'["\\\[\]{}]')


def _container_end(text: str, start: int, budget: list[int]) -> int:
    """The index just past the bracket that closes the one at ``start``, or -1. ``budget[0]``
    counts down the tokens read."""
    depth = 0
    in_string = False
    skip_to = -1
    for token in _CONTAINER_DELIMITER_RE.finditer(text, start, min(len(text), start + 8192)):
        budget[0] -= 1
        if budget[0] < 0:
            return -1
        at = token.start()
        if at < skip_to:
            continue
        char = token.group()
        if in_string:
            if char == "\\":
                skip_to = at + 2
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char in "{[":
            depth += 1
        elif char in "}]":
            depth -= 1
            if depth == 0:
                return at + 1
    return -1


def _mask_value_after(match: "re.Match[str]", head: str, mark: str) -> str:
    """``head`` and ``sep`` of ``match`` kept, its ``value`` masked (its quotes kept)."""
    value = match.group("value")
    quote = value[:1] if value[:1] in "\"'" else ""
    return f"{match.group(head)}{match.group('sep')}{quote}{mark}{quote}"


def _names_auth_mode(key: Any) -> bool:
    """Whether ``key`` names an authentication mode or a person, not a credential: its LAST
    word is one of :data:`_AUTH_MODE_WORD_RE` (``authn``, ``snowflake_authenticator``,
    ``author``), or its last two are an auth word and a qualifier (``auth_type``,
    ``rest.auth.type``), and the words before them are not credential-shaped. A key that goes
    on after the mode word (``authn_data``, ``authentication_header``, ``okta_authn_cookie``,
    ``authenticator_creds``) holds what its last word names, so it is not one, and neither is a
    key with a letter outside ASCII once the invisible characters are gone: it is read as
    written. Fail-safe by construction: a key this does not recognise is registered as before,
    and a value under a mode key is registered too unless it is a known mode word
    (:func:`is_auth_mode_word`)."""
    if not isinstance(key, str):
        return False
    key = _INVISIBLE_RE.sub("", key)
    if not key.isascii():
        return False
    words = [w for w in _NON_ALNUM_RE.split(_CAMEL_BOUNDARY_RE.sub("_", key).lower()) if w]
    if len(words) >= 2 and words[-1] in _AUTH_MODE_QUALIFIERS and words[-2] in _AUTH_WORDS:
        scope = words[:-2]
    elif words and _AUTH_MODE_WORD_RE.fullmatch(words[-1]):
        scope = words[:-1]
    else:
        return False
    return _AUTH_SCOPE_CREDENTIAL_WORDS.isdisjoint(scope) and not _is_sensitive_key("_".join(scope))


def _is_secret_holding_key(key: Any) -> bool:
    """A credential-shaped key whose value is a secret to register as a literal: not a bare
    ``key`` or ``sig``, which hold an identifier as often as a secret (they are masked where
    they stand, not everywhere their value appears), and not a mode key (``authn``,
    ``auth_type``, ``author``: see :func:`_names_auth_mode`), whose value is registered only
    when it is no known mode word (:func:`collect_secret_values`): a mode is a word of ordinary
    text that would be masked wherever its letters appear (``custom`` inside ``customer``)."""
    if not _is_sensitive_key(key):
        return False
    if _NON_ALNUM_RE.sub("", str(key).lower()) in _AMBIGUOUS_KEY_NAMES:
        return False
    return not is_auth_mode_key_name(key)


#: Variables the operator keeps for a masking or distortion rule: its salt, key or secret
#: (``FLUID_PII_MEMBERS_KEY``, ``FLUID_DISTORTION_GYM``). A name in these namespaces is the
#: operator's whatever its last word is, so a contract's ``{{ env.NAME }}`` never renders one into a
#: file, state or catalog: ``is_sensitive_key_name`` says yes, and the template resolver leaves it
#: as written. Not part of ``_is_sensitive_key``: a mapping key under these names is not a value the
#: log layer must blank.
_OPERATOR_SECRET_PREFIXES = ("fluid_pii_", "fluid_distortion_")


def _is_sensitive_key(key: Any) -> bool:
    if not isinstance(key, str):
        return False
    if not key.isascii():
        # a key read as it shows: with the characters that render as nothing dropped
        key = _INVISIBLE_RE.sub("", key)
    # ``x-api-key`` and ``routing-key`` are read as ``x_api_key`` and ``routing_key``.
    lowered = key.lower().replace("-", "_")
    return (
        any(part in lowered for part in _SENSITIVE_KEY_PARTS)
        or _NON_ALNUM_RE.sub("", lowered) in _SENSITIVE_KEY_NAMES
        or not _SENSITIVE_KEY_WORDS.isdisjoint(_NON_ALNUM_RE.split(lowered))
    )


def is_sensitive_key_name(name: str) -> bool:
    """Public predicate: True when ``name`` looks like a credential-bearing key.

    Single source of truth for "is this env var / mapping key secret-shaped?"
    so callers outside this module (e.g. the contract env-template walker in
    ``cli/_common.py``) stay in lock-step with the redactor's view of what
    counts as sensitive.
    """
    return _is_sensitive_key(name) or str(name).lower().replace("-", "_").startswith(
        _OPERATOR_SECRET_PREFIXES
    )


#: Words that only contain a credential's name, and are none: ``authorized_by``, ``tokenizer``,
#: ``secretary``. What judges a name by its words leaves them out first. A word stands here only when
#: every reader may pass over it; each names its own further ones.
ORDINARY_WORDS = frozenset(
    {"author", "authors", "authored", "authority", "authorities", "authorized", "authorised"}
    | {"tokenizer", "tokenizers", "tokenize", "tokenized", "secretary", "secretaries"}
)
#: Variables that hold a credential, or a whole file of them, under a name no other rule knows.
_CREDENTIAL_VARIABLES = frozenset(
    {
        "COSIGN_PKCS11_PIN",
        "GCLOUD_KEYFILE_JSON",
        "GCP_SERVICE_ACCOUNT_JSON",
        "GOOGLE_CLOUD_KEYFILE_JSON",
        "GOOGLE_SERVICE_ACCOUNT_JSON",
        "IDENTITY_HEADER",
        "SNOWFLAKE_CONNECTIONS",
        "SNOWFLAKE_PASSCODE",
    }
)
#: The word before ``_KEY`` that says a variable holds no secret: the id of a KMS key, the public
#: half of a pair, a column. Not ``PRIMARY``: ``AZURE_PRIMARY_KEY`` is a storage account's secret.
_HARMLESS_KEY_WORDS = frozenset({"KMS", "PARTITION", "PUBLIC", "SORT"})


def is_credential_variable_name(name: str) -> bool:
    """Public predicate: True when the environment VARIABLE ``name`` looks like it holds a
    credential, so a contract's ``{{ env.NAME }}`` is not filled in with its value.

    Wider than :func:`is_sensitive_key_name`, which also judges the key of a mapping, where
    ``partition_key`` and ``primary_key`` are ordinary names. A variable is judged before
    anyone sees its value, so the suffixes the dotenv policy reads as a credential
    (``credentials/protected_env.py::CREDENTIAL_NAME_SUFFIXES``: ``_KEY``, ``_PWD`` ...) count
    here too, and so do the variables in ``_CREDENTIAL_VARIABLES``. Whether the
    VALUE under a key of a document is a secret is a third question
    (``util/masked_values.py::_is_credential_key``), which leaves out ``secret_name`` and
    ``token_url``. ``tests/test_credential_variable_names.py`` holds the answers side by side.
    """
    from fluid_build.credentials.protected_env import CREDENTIAL_NAME_SUFFIXES

    # Every separator reads as ``_`` (``DB.KEY``), and a letter as its capital, as Windows looks
    # a variable up.
    plain = re.sub(r"[^A-Z0-9]", "_", _INVISIBLE_RE.sub("", str(name)).upper())
    if is_sensitive_key_name(name) or is_sensitive_key_name(plain):
        return True
    if plain in _CREDENTIAL_VARIABLES:
        return True
    if not plain.endswith(CREDENTIAL_NAME_SUFFIXES):
        return False
    words = plain.split("_")
    return not (words[-1] == "KEY" and words[-2] in _HARMLESS_KEY_WORDS)


def is_password_entry(key: Any, value: Any) -> bool:
    """Public predicate: True when ``key`` ends in the word ``pwd`` and ``value`` is a password.

    ``PWD`` and ``OLD_PWD`` name a working directory, so the name alone does not tell: a value
    that is a path is none, as in the text rule (``_PWD_KEY``). For the entries of a mapping
    only, whose string value may still stand in the quotes of a JSON document. An environment
    variable is judged by its name before it has a value
    (:func:`is_sensitive_key_name`), and there these names stay out.
    """
    if not isinstance(key, str):
        return False
    name = key if key.isascii() else _INVISIBLE_RE.sub("", key)
    if not _holds_pwd(name) or _pwd_name_re().search(name) is None:
        return False
    return not isinstance(value, str) or _no_path_re().match(value) is not None


def is_auth_mode_key_name(name: str) -> bool:
    """Public predicate: True when ``name`` looks credential-shaped only because it names an
    authentication mode or a person (``authn``, ``AUTH_MODE``, ``AUTHOR``,
    ``SNOWFLAKE_AUTHENTICATOR``). Its value is an enumerated mode or a name as a rule, so a
    caller that registers values by key name for exact-match masking leaves out one that is a
    known mode word (:func:`is_auth_mode_word`) and registers any other. A key that
    goes on after the mode word (``authn_data``, ``AUTHENTICATION_HEADER``) or carries a
    credential word (``authn_secret``, ``AUTH_TOKEN``) is not one, and neither is a name in an
    operator namespace (``FLUID_PII_*``, ``FLUID_DISTORTION_*``): those are the operator's
    whatever their last word is."""
    operator = (
        _INVISIBLE_RE.sub("", str(name))
        .lower()
        .replace("-", "_")
        .startswith(_OPERATOR_SECRET_PREFIXES)
    )
    return _names_auth_mode(name) and not operator


def is_auth_mode_word(value: Any) -> bool:
    """Public predicate: True when ``value`` is a known authentication mode word
    (:data:`AUTH_MODE_WORDS`), compared stripped and in lower case. A value that is not ASCII
    text is never one, so a look-alike spelling is read as the value it is. A caller that
    registers the value held under a mode key (:func:`is_auth_mode_key_name`) as a secret leaves
    out one that is, since a literal is masked wherever its letters appear (``custom`` inside
    ``customer``), and registers every other."""
    return isinstance(value, str) and value.isascii() and value.strip().lower() in AUTH_MODE_WORDS


# Command-line flags that carry a credential, and the cleaning of a command line (
# SECURITY_REVIEW S-011): ``fluid auth`` logs argv through it and the ODPS export reads
# the same rules, so they live here with no environment reads and no CLI imports.
SENSITIVE_FLAG_SUFFIXES = (
    "-secret",
    "-key",
    "-token",
    "-password",
    "-passphrase",
    "-credential",
    "-credentials",
    "-pat",
    "-connection-string",
    "-conn-string",
    "-dsn",
    "-cert",
    "-bearer",
    "-token-file",
    "-key-file",
    "-key-path",
)
SENSITIVE_FLAGS = frozenset(
    {
        "--password",
        "--pass",
        "--token",
        "--api-key",
        "--key-file",
        "--key",
        "--secret",
        "--passphrase",
        "--credentials",
        "-p",
    }
)


def sanitize_argv(command: list[str]) -> list[str]:
    """Return a copy of ``command`` with credential-bearing argv values
    replaced by ``***REDACTED***``.

    Handles two shapes:
    - ``["--password", "hunter2"]`` → the next element is redacted.
    - ``["--password=hunter2"]`` → the RHS of ``=`` is redacted.

    Sensitive flags are the exact entries in ``SENSITIVE_FLAGS`` plus
    anything ending in ``-secret``, ``-key``, ``-token``, ``-password``,
    ``-passphrase`` (catches provider-specific variants like
    ``--client-secret`` or ``--service-account-key``).
    """
    out: list[str] = []
    redact_next = False
    for arg in command:
        if redact_next:
            # Always redact the token after a sensitive flag. We do NOT
            # skip tokens that look like flags: a secret value can
            # legitimately start with '-', and a redaction function must
            # fail safe (over-redact) rather than risk leaking a secret.
            # The only cost is cosmetic: a valueless mode flag (e.g.
            # databricks ``--token``) followed by another flag will see
            # that next flag redacted in DEBUG logs. Harmless; never a
            # missed secret.
            out.append(_REDACTED)
            redact_next = False
            continue
        if "=" in arg and arg.startswith("--"):
            flag, _, _ = arg.partition("=")
            if flag in SENSITIVE_FLAGS or any(
                flag.endswith(suffix) for suffix in SENSITIVE_FLAG_SUFFIXES
            ):
                out.append(f"{flag}={_REDACTED}")
                continue
        if arg in SENSITIVE_FLAGS or any(
            arg.endswith(suffix) for suffix in SENSITIVE_FLAG_SUFFIXES
        ):
            out.append(arg)
            redact_next = True
            continue
        out.append(arg)
    return out


def redact_value(value: Any, *, short_values: bool = True) -> Any:
    """Recursively redact secret-like values in logging payloads.

    ``short_values=False`` is :func:`redact_secret_text`'s: for the report a command prints or
    writes to the file the operator asked for, never for a log record or a stored file."""
    if isinstance(value, str):
        return redact_secret_text(value, short_values=short_values)
    if isinstance(value, Mapping):
        return {
            key: (
                _REDACTED
                if _is_sensitive_key(key) or is_password_entry(key, item)
                else redact_value(item, short_values=short_values)
            )
            for key, item in value.items()
        }
    if isinstance(value, tuple):
        return tuple(redact_value(item, short_values=short_values) for item in value)
    if isinstance(value, list):
        return [redact_value(item, short_values=short_values) for item in value]
    if isinstance(value, set):
        return {redact_value(item, short_values=short_values) for item in value}
    if isinstance(value, BaseException):
        # ``logger.error(exc)`` / a bare exception nested in a container binds
        # the exception as ``record.msg`` (or a container item). Scrub its
        # rendered text like any other string so a credential in the exception
        # body can't leak.
        return redact_secret_text(str(value), short_values=short_values)
    return _redact_object(value, short_values=short_values)


def _redact_object(value: Any, *, short_values: bool = True) -> Any:
    """``value`` itself, or its masked text when it is an object whose own text holds a secret
    (a request object whose ``repr`` prints its ``Authorization`` header): a log call that binds
    one as an argument shows that text, not a string this module would have scanned. Numbers,
    booleans and ``None`` are returned as they are; an object whose text cannot be made, or that
    holds nothing to mask, is too."""
    rendered = _rendered(value)
    if rendered is None:
        return value
    masked = redact_secret_text(rendered, short_values=short_values)
    # Text that holds a terminal sequence is returned as text too, so the logging filter sees
    # it (a colour from an object's ``__str__``) without making that text a second time.
    return value if masked == rendered and not _holds_terminal_sequence(rendered) else masked


def _rendered(value: Any) -> str | None:
    """The text a log call prints for the argument ``value``, or ``None`` for a number, a
    boolean, ``None`` itself, or an object whose text cannot be made."""
    if value is None or isinstance(value, (bool, int, float)):
        return None
    try:
        return str(value)
    except Exception:  # noqa: BLE001 - a log call must never fail on an argument's own text
        return None


def _scan_sensitive_placeholders(msg: str, args: Any) -> tuple[set[int], set[str]]:
    """Return the positional indices and named keys whose placeholder is
    preceded by a sensitive-key token in ``msg``. ``args`` are the record's arguments: one
    after ``pwd=`` counts unless it is a path (:func:`is_password_entry`).

    Walks placeholders left-to-right so positional indices line up with
    ``record.args`` in the same order Python's logging formatter would consume
    them. ``%%`` literals are skipped and do not consume an argument.

    A template holding ESC or a C1 control is also read as a terminal
    and a viewer show it: ``\\x1b[31mpassword=%s`` has a key there. The
    placeholders are still the template's own, so the indices do not move.
    """
    positional_hits: set[int] = set()
    named_hits: set[str] = set()
    positional_index = 0
    readings = _terminal_readings(msg)
    for match in _PLACEHOLDER_RE.finditer(msg):
        token = match.group(0)
        if token == "%%":
            continue
        name = match.group(1)
        preceding = msg[max(0, match.start() - 64) : match.start()]
        is_sensitive = bool(_PRECEDING_SENSITIVE_KEY_RE.search(preceding)) or any(
            _PRECEDING_SENSITIVE_KEY_RE.search(reading.before(match.start(), 64))
            for reading in readings
        )
        if not is_sensitive and _holds_pwd(preceding) and _preceding_pwd_re().search(preceding):
            is_sensitive = is_password_entry("pwd", _argument(args, positional_index, name))
        if name is None:
            if is_sensitive:
                positional_hits.add(positional_index)
            positional_index += 1
        else:
            if is_sensitive or _is_sensitive_key(name):
                named_hits.add(name)
    return positional_hits, named_hits


def _argument(args: Any, index: int, name: str | None) -> Any:
    """The argument a placeholder takes, ``None`` when there is none."""
    if name is not None:
        return args.get(name) if isinstance(args, Mapping) else None
    return args[index] if isinstance(args, (tuple, list)) and index < len(args) else None


def _redact_positional_args(args: Any, sensitive_indices: set[int]) -> Any:
    """Redact only the positional args whose index is marked sensitive."""
    if not isinstance(args, (tuple, list)):
        return args

    redacted_items = []
    for index, arg in enumerate(args):
        if index in sensitive_indices:
            redacted_items.append(_REDACTED)
        elif isinstance(arg, (Mapping, list, tuple, set)):
            redacted_items.append(redact_value(arg))
        elif isinstance(arg, str):
            redacted_items.append(redact_secret_text(arg))
        elif isinstance(arg, BaseException):
            # ``except X as exc: LOG.warning("... %s", exc)`` is pervasive.
            # An exception is neither a str nor a container, so it would
            # otherwise fall through to the preserve branch and leak
            # ``str(exc)`` (which can embed a credential) verbatim. Route its
            # rendered text through the same redactor as any other string.
            redacted_items.append(redact_secret_text(str(arg)))
        else:
            # Numbers, booleans and ``None`` are preserved so observability metrics
            # aren't clobbered; an object is too, unless its own text holds a secret.
            redacted_items.append(_redact_object(arg))
    return tuple(redacted_items) if isinstance(args, tuple) else redacted_items


def _redact_named_args(args: Mapping[str, Any], sensitive_names: set[str]) -> dict[str, Any]:
    """Redact only the named args whose key is sensitive (by placeholder
    adjacency or by key name)."""
    redacted: dict[str, Any] = {}
    for key, value in args.items():
        if key in sensitive_names or _is_sensitive_key(key) or is_password_entry(key, value):
            redacted[key] = _REDACTED
        elif isinstance(value, (Mapping, list, tuple, set)):
            redacted[key] = redact_value(value)
        elif isinstance(value, str):
            redacted[key] = redact_secret_text(value)
        elif isinstance(value, BaseException):
            # Mirror the positional path: scrub ``str(exc)`` so a credential
            # embedded in a logged exception body doesn't leak.
            redacted[key] = redact_secret_text(str(value))
        else:
            redacted[key] = _redact_object(value)
    return redacted


def _holds_terminal_control(msg: Any, args: Any) -> bool:
    """Whether the template or an argument's text holds ESC or a C1 control."""
    if isinstance(args, Mapping):
        values = list(args.values())
    elif isinstance(args, (tuple, list)):
        values = list(args)
    else:
        values = [args]
    # An argument whose own text holds one is already that text (``_redact_object``); a
    # template that is not a string is read as the text it prints.
    template = msg if isinstance(msg, str) else _rendered(msg)
    return any(
        isinstance(value, str) and _holds_terminal_sequence(value) for value in [template, *values]
    )


def _mask_rendered_message(record: logging.LogRecord) -> None:
    """Mask the message as it will print, when that shows a secret the arguments alone did not.

    A sequence can join a key to a value across the template and its arguments
    (``"%spassword=%s"`` with a colour first, or a ``%s`` inside the template's own
    ``\\x1b[%sm``), so the rendered message is redacted too, and replaces the template and
    its arguments only when that masked something. So can a name of several words, and SQL
    (``API key: [%s]``, ``PASSWORD '%s'``). A record that cannot render is left as
    it is: the handler reports that, as it always did.
    """
    try:
        rendered = record.getMessage()
    except Exception:  # noqa: BLE001 - formatting errors are the handler's to report
        return
    masked = redact_secret_text(rendered)
    if masked != rendered:
        record.msg = masked
        record.args = ()


_TEMPLATE_PLACEHOLDER_RE = re.compile(
    r"%(?:\([^)]*\))?[#0\- +]*(?:\*|\d+)?(?:\.(?:\*|\d+))?[hlL]?[a-zA-Z%]"
)


_TEMPLATE_KEY_TAIL_RE = re.compile(r"[A-Za-z0-9_.\-]+[ \t]*[=:][ \t]*$")


def _mask_template(template: str) -> str:
    """Mask a log template while its ``%`` placeholders stay in place.

    The template is split on its placeholders, each piece of literal text between them is
    masked on its own, and the pieces are joined with the placeholders again. A registered
    value or a ``key=value`` pair written into the template is masked, and ``password=%s`` keeps
    its placeholder: the argument bound to it is masked by what it follows.
    """
    holders = _TEMPLATE_PLACEHOLDER_RE.findall(template)
    if not holders:
        return redact_secret_text(template)
    raw_pieces = _TEMPLATE_PLACEHOLDER_RE.split(template)
    masked: list[str] = []
    for index, piece in enumerate(raw_pieces):
        tail = ""
        if index < len(holders):
            # A ``key=`` or ``key:`` that directly precedes a placeholder is kept as written:
            # the argument bound to it is masked by what it follows, so one marker is printed.
            found = _TEMPLATE_KEY_TAIL_RE.search(piece)
            if found:
                piece, tail = piece[: found.start()], found.group(0)
        masked.append(redact_secret_text(piece) + tail)
        if index < len(holders):
            masked.append(holders[index])
    return "".join(masked)


class SecretRedactingFilter(logging.Filter):
    """Best-effort log filter that scrubs common credential leaks.

    The filter is precision-scoped: only args bound to a placeholder sitting
    immediately after a sensitive-key token (``password=%s``) — or args whose
    own mapping key is sensitive — are replaced with ``***REDACTED***``. Other
    args are left intact for unrelated fields to keep observability signal.
    """

    #: Whether only the host reads what this filter lets through. The one that captures a call's
    #: records for its caller sets it to ``False``.
    for_the_host = True

    def filter(self, record: logging.LogRecord) -> bool:
        """Mask ``record`` in place, for the host with the secrets of earlier calls too."""
        mark = _MASKS_A_RECORD.set(self.for_the_host)
        try:
            return self._mask(record)
        finally:
            _MASKS_A_RECORD.reset(mark)

    def _mask(self, record: logging.LogRecord) -> bool:
        if hasattr(record, "args") and record.args:
            msg = record.msg if isinstance(record.msg, str) else ""
            positional_hits, named_hits = _scan_sensitive_placeholders(msg, record.args)
            if isinstance(record.args, Mapping):
                record.args = _redact_named_args(record.args, named_hits)
            elif isinstance(record.args, (tuple, list)):
                record.args = _redact_positional_args(record.args, positional_hits)
            else:
                record.args = redact_value(record.args)
            # A name of several words, or SQL, tells its value only as a whole text.
            if isinstance(record.msg, str) and (
                names_an_argument(record.msg) or sets_an_argument(record.msg)
            ):
                _mask_rendered_message(record)
            # The template is text too: a registered value or a ``key=value`` pair written
            # into it is masked, and the placeholders of the arguments are kept.
            if isinstance(record.msg, str) and record.args:
                record.msg = _mask_template(record.msg)
            if _holds_terminal_control(record.msg, record.args):
                _mask_rendered_message(record)
        elif hasattr(record, "msg"):
            record.msg = redact_value(record.msg)
        # Exception text is a multiline string: ``redact_secret_text`` masks
        # a PEM block from its BEGIN line to its END line, so a private key
        # in a traceback is scrubbed across line boundaries. Cover both an
        # unformatted ``exc_info`` tuple and an already-rendered ``exc_text``
        # (a prior formatter may have populated one without the other).
        if record.exc_info:
            record.exc_text = redact_secret_text(
                "".join(traceback.format_exception(*record.exc_info))
            )
        else:
            # ``record.exc_text`` is ``str | None``; bind it to a local so the
            # truthiness check narrows it to ``str`` for the type checker — a
            # bare ``elif getattr(...)`` guard does not narrow the attribute.
            exc_text = getattr(record, "exc_text", None)
            if exc_text:
                record.exc_text = redact_secret_text(exc_text)
        if record.stack_info:
            record.stack_info = redact_secret_text(record.stack_info)
        return True


def install_secret_redacting_filter(logger: logging.Logger) -> SecretRedactingFilter:
    """Attach one shared secret-redacting filter to a logger and its handlers."""
    for existing in logger.filters:
        if isinstance(existing, SecretRedactingFilter):
            secret_filter = existing
            break
    else:
        secret_filter = SecretRedactingFilter()
        logger.addFilter(secret_filter)

    for handler in logger.handlers:
        if not any(isinstance(existing, SecretRedactingFilter) for existing in handler.filters):
            handler.addFilter(secret_filter)

    return secret_filter
