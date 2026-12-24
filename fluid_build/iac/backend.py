# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""OpenTofu state-backend block generation.

The default is local state; a ``--state-backend s3://… | gcs://…`` spec
machine-generates a remote ``terraform.backend`` block so multi-user /
CI apply has durable, shared state.

**The per-contract state key (RFC-packaging-modes.md file 7).** Historically
every contract defaulted to the *same* ``fluid/terraform.tfstate`` key, so two
contracts pointed at one ``--state-backend`` silently clobbered each other's
state. Pooled infrastructure is exactly the topology that amplifies the bug —
a platform team hands out one state bucket — so the fix ships with the
packaging feature, **gated on it**: a contract carrying a ``packaging`` block
defaults to ``fluid/<safe_ident(id)>/terraform.tfstate``, while a contract
without one keeps the legacy key byte-for-byte (which is what
``tests/iac/test_iac_packaging_default_pin.py`` pins), unless the run names an
environment (below). Flipping the default
for *everyone* is a deliberate follow-up (it relocates state for existing
users and wants its own migration note) — see the RFC's open question 3.

A spec taken from :data:`STATE_BACKEND_ENV` is the exception. One CI job sets
it once for every product it applies, so the legacy key would put all of them
in one state, and each apply would plan to destroy the resources of the
others. When it names no key, every contract gets its own key, packaging
block or not: ``fluid/<id>/terraform.tfstate``, with the contract id exactly
as written. ``safe_ident`` would not do there: it folds ``.`` and ``-`` into
``_``, so ``a.b``, ``a-b`` and ``a_b``, all valid ids, would share one state
again. An id outside the FLUID identifier grammar cannot key a state and is
refused. The variable is new, so no state lives at a key it chose before.

**The provider is part of the default key.** One contract deployed to two
clouds through overlays (``--env aws`` and ``--env gcp``) is one id, so a key
made of the id alone put the aws and the gcp apply in one state: each plan
then read the other cloud's resources as orphans to destroy, and
``--allow-data-loss`` would have destroyed them. Every per-contract default is
now ``fluid/<id>/<provider>/terraform.tfstate`` (the GCS prefix
``fluid/<id>/<provider>``) when the caller names the provider, as ``fluid
apply`` always does. The shared legacy key ``fluid/terraform.tfstate`` is
unchanged, and so is an explicit key in the spec. State the previous default
wrote is moved by :mod:`fluid_build.iac.state_migration`, with OpenTofu's own
``init -migrate-state``; :func:`legacy_default_backend` names where it was.

**The environment is part of the default key.** One contract applied with
``--env dev`` and ``--env prod`` is one id and one provider, so a key made of
those two put both applies in one state: the second plan read the first one's
resources as its own, updated its job in place and removed what its own module
did not declare. A run that names an environment now keeps
``fluid/<id>/<provider>/<env>/terraform.tfstate`` (the GCS prefix
``fluid/<id>/<provider>/<env>``), and its workdir is the environment's own
(``fluid apply``). A run without one keeps today's key byte for byte, and so
does an explicit key or prefix, which neither segment ever joins. Which
environment state kept before this owned is not recorded in it, so
:mod:`fluid_build.iac.state_migration` asks the operator instead of guessing.
The segment is held to :func:`state_env`, the grammar ``fluid publish --env``
already enforces (``_env_names``), so every environment a pipeline runs fits.

**An environment never uses the shared legacy key.** A contract without a
``packaging`` block (or with one that does not parse) shares
``fluid/terraform.tfstate`` with every other such contract, so ``--env dev`` and
``--env prod`` planned against each other's resources there. With an
environment it gets the key a bucket-only :data:`STATE_BACKEND_ENV` gives it,
``fluid/<id>/<provider>/<env>/terraform.tfstate`` by the id as written, so the
flag and the variable agree and no key is shared. State already at the shared
key moves only on the operator's answer, and only when a plan of this contract
against it destroys nothing (:mod:`fluid_build.iac.state_migration`).
"""

from __future__ import annotations

import os
import re
from typing import Any, Dict, Mapping, Optional, Tuple

from fluid_build._env_names import ENV_NAME_RE, ENV_NAME_RULE

from .naming import safe_ident
from .packaging import LEGACY, PackagingError, resolve_packaging

#: The pre-packaging default — one shared key for every contract.
LEGACY_STATE_KEY = "fluid/terraform.tfstate"

#: The FLUID schema's ``identifier`` grammar (0.7.3 on; 0.7.1-0.7.2 accept a
#: lowercase subset). Such an id holds only ``[A-Za-z0-9_.-]``, which S3 keys
#: and GCS object names take unchanged, and can be no ``.`` or ``..`` segment.
#: ``fullmatch``, so a trailing newline is refused too.
_CONTRACT_ID_RE = re.compile(r"[A-Za-z0-9_](?:[A-Za-z0-9_.-]*[A-Za-z0-9_])?")

#: What an S3 or GCS bucket name is made of (older S3 names allow upper case
#: and ``_``). Anything else, a ``user:secret@`` prefix for one, is refused,
#: so the state location ``fluid apply`` prints can carry no credential.
_BUCKET_RE = re.compile(r"[A-Za-z0-9._-]+")

#: Control characters: refused in a key or prefix, which ``fluid apply``
#: prints on its state line (a newline there would forge a line of output).
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
# ``?region=<aws region>`` closing an s3 spec names the *state bucket's* region
# (it may differ from the region the resources live in). Only this exact tail is
# read as a region; any other ``?`` stays part of the key, as before.
_S3_REGION_TAIL_RE = re.compile(r"\?region=([a-z]{2}(?:-[a-z]+)+-[0-9]{1,2})$")

#: What a provider name in a state key may hold: an IaC plugin name (``aws``,
#: ``databricks``, ...) and nothing that could add a path segment or a control
#: character to the key.
_PROVIDER_RE = re.compile(r"[a-z][a-z0-9_-]{0,31}")

#: Environment names a state location refuses on top of the ``fluid publish --env``
#: grammar. ``default`` would read like "no environment" and is not it (a run without
#: one keeps the key it always had); the others are files an apply keeps in the workdir
#: (``main.tf.json``, the saved plan ``tfplan``, the drift pass's plan, the S3 endpoint
#: record, ``terraform.tfstate`` and its siblings), which the environment's directory beside
#: them must not collide with.
_RESERVED_ENVS = frozenset(
    {"default", "tfplan", "main.tf.json", "fluid-drift.tfplan", "s3-endpoint.json"}
)
_RESERVED_ENV_PREFIX = "terraform."

#: Environment variable ``fluid apply`` reads for the state backend when
#: ``--state-backend`` is not on the command line. A CI job sets it once so
#: OpenTofu state lives in a bucket rather than the workspace, which CI
#: wipes after every run (a wiped local state re-plans every resource as
#: new on the next run).
STATE_BACKEND_ENV = "FLUID_STATE_BACKEND"


def resolve_state_backend_spec(
    flag_value: Optional[str], environ: Optional[Mapping[str, str]] = None
) -> Tuple[Optional[str], str]:
    """Pick the backend spec and say where it came from: ``(spec, origin)``.

    Precedence is flag, then environment, then local state:

    * ``--state-backend`` given (``flag_value`` is not ``None``) always wins.
      An empty value is an explicit request for local state, so one job can
      opt out of a ``FLUID_STATE_BACKEND`` its environment sets.
    * otherwise a non-blank :data:`STATE_BACKEND_ENV`;
    * otherwise ``(None, "default")``: local state.

    ``origin`` is ``"--state-backend"``, ``"FLUID_STATE_BACKEND"`` or
    ``"default"``, for messages. The spec itself is parsed by
    :func:`parse_backend`.
    """
    if flag_value is not None:
        return (flag_value.strip() or None, "--state-backend")
    env_value = (os.environ if environ is None else environ).get(STATE_BACKEND_ENV, "")
    if env_value and env_value.strip():
        return (env_value.strip(), STATE_BACKEND_ENV)
    return (None, "default")


def default_state_key(
    contract: Optional[Mapping[str, Any]],
    *,
    per_contract: bool = False,
    provider: Optional[str] = None,
    env: Optional[str] = None,
) -> str:
    """The default state key for ``contract`` — legacy unless packaging is declared.

    Returns :data:`LEGACY_STATE_KEY` when ``contract`` is ``None`` or resolves
    to the ``packaging.LEGACY`` sentinel, and no ``env`` is given; the
    per-contract ``fluid/<safe_ident(id)>/terraform.tfstate`` otherwise.

    ``provider`` (``fluid apply`` passes the one it resolved) adds a segment to
    every per-contract key, ``fluid/<id>/<provider>/terraform.tfstate``, so the
    same contract applied to two clouds keeps two states (see the module
    docstring). The legacy shared key never takes it. A provider name outside
    ``[a-z][a-z0-9_-]*`` is a ``ValueError``.

    ``env`` (the environment the apply is for) adds one more segment after the
    provider, ``fluid/<id>/<provider>/<env>/terraform.tfstate``, so one contract
    applied to two environments keeps two states. It never takes the shared key
    (see the module docstring). A name :func:`state_env` refuses, an ``env``
    without a ``provider`` or a contract, or an id that cannot be written into the
    key, is a ``ValueError``.

    ``per_contract=True`` (the spec came from :data:`STATE_BACKEND_ENV`; see
    the module docstring) skips the packaging test and keys every contract by
    its id as written, ``fluid/<id>/terraform.tfstate``, so two distinct ids
    never share a state. It raises ``ValueError`` for an id outside the FLUID
    identifier grammar, the error :func:`parse_backend` gives for a spec it
    cannot use.

    A malformed ``packaging`` block counts as none rather than raising: this
    runs *before* the emit path, which resolves the same block moments later and
    reports the failure as a typed ``CLIError``.
    """
    if contract is None:
        if env is None:
            return LEGACY_STATE_KEY
        raise ValueError("an environment's state key names the contract: pass it, or a key")
    segment = "" if provider is None else f"{_state_provider(provider)}/"
    if env is not None:
        if provider is None:
            raise ValueError(
                "an environment keeps its state under a provider: pass the provider with the env"
            )
        segment += f"{state_env(env)}/"
    if per_contract:
        return f"fluid/{_state_id(contract)}/{segment}terraform.tfstate"
    try:
        resolution = resolve_packaging(contract)
    except PackagingError:
        resolution = LEGACY
    if resolution is LEGACY:
        if env is None:
            return LEGACY_STATE_KEY
        cid = _state_id(contract)  # Every such contract shares that key: no env takes it.
    else:
        cid = safe_ident(contract.get("id") or contract.get("name") or "contract")
    return f"fluid/{cid}/{segment}terraform.tfstate"


def _state_provider(provider: str) -> str:
    """``provider``, once it is proven to be one safe key segment."""
    if isinstance(provider, str) and _PROVIDER_RE.fullmatch(provider):
        return provider
    raise ValueError(
        f"provider {provider!r} cannot name a state key segment "
        "([a-z][a-z0-9_-]*, at most 32 characters)"
    )


def state_env(env: str) -> str:
    """``env``, once it is proven to be one safe segment of a state location.

    The grammar ``fluid publish --env`` enforces (:data:`ENV_NAME_RE`: letters,
    digits, ``.``, ``_`` and ``-``, at most 64 characters, starting with a letter or
    digit, so no ``.`` or ``..`` segment, no separator, no control character), and not
    one of the names ``_RESERVED_ENVS`` holds back, compared without case because a
    case-insensitive disk would put ``TFPLAN`` and ``tfplan`` in one place. A name
    that fails is refused with the rule, never sanitised: two environments folded to
    one segment would share a state again. The loader accepts any one path component,
    so a name such as ``prod+eu`` that loads still fails here.
    """
    if isinstance(env, str) and ENV_NAME_RE.fullmatch(env):
        lowered = env.lower()
        if lowered not in _RESERVED_ENVS and not lowered.startswith(_RESERVED_ENV_PREFIX):
            return env
    raise ValueError(
        f"environment {env!r} cannot name a state location: state is kept per environment, "
        f"so {ENV_NAME_RULE}; the name may not be 'default', 'tfplan', 'main.tf.json', "
        f"'fluid-drift.tfplan' or 's3-endpoint.json', or start with '{_RESERVED_ENV_PREFIX}'"
    )


def _state_id(contract: Mapping[str, Any]) -> str:
    """The contract id, verbatim, once it is proven to fit a state key."""
    raw = contract.get("id")
    if isinstance(raw, str) and _CONTRACT_ID_RE.fullmatch(raw):
        return raw
    raise ValueError(
        f"contract id {raw!r} cannot name its own state: a bucket-only "
        f"{STATE_BACKEND_ENV}, and a bucket-only --state-backend with --env, key state by "
        "the id as written, which must be a FLUID identifier ([A-Za-z0-9_.-], starting "
        "and ending with a letter, digit or '_'). Fix the id, or put a key in the spec"
    )


def parse_backend(
    spec: Optional[str],
    contract: Optional[Mapping[str, Any]] = None,
    *,
    per_contract_default: bool = False,
    provider: Optional[str] = None,
    env: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Parse a backend spec into a ``terraform.backend`` block.

    ``None`` / empty → local state (returns ``None``). Supported specs:

    * ``s3://<bucket>/<key>``     — AWS S3 backend; a trailing
      ``?region=<region>`` names the state bucket's region and is emitted as
      the backend's ``region`` (without it tofu reads ``AWS_REGION``). Locking
      (``use_lockfile``) is passed at init, see ``runner._s3_backend_args``.
    * ``gcs://<bucket>/<prefix>`` — Google Cloud Storage backend

    An explicit key / prefix in the spec always wins. When the spec omits
    one, ``contract`` (optional) selects the default via
    :func:`default_state_key` — per-contract for packaging-bearing
    contracts, the shared legacy key otherwise (with ``env``, never the
    shared one). ``per_contract_default``
    gives every contract its own default, keyed by its id as written
    (``fluid apply`` sets it for a spec from :data:`STATE_BACKEND_ENV`).
    ``provider`` puts the provider into every per-contract default (see
    :func:`default_state_key`); an explicit key or prefix is never changed.
    ``env`` does the same for the environment the apply is for (``fluid/<id>/<provider>/<env>/``);
    it is optional, so a caller that names none gets the key it always got.

    The backend block carries no credentials — ``tofu`` reads those from
    the environment (``AWS_*`` / ``GOOGLE_*``). A bucket name holding
    anything but ``[A-Za-z0-9._-]``, a key or prefix holding a control
    character, and an unsupported spec are refused without echoing the spec.
    """
    if not spec:
        return None
    spec = spec.strip()

    if spec.startswith("s3://"):
        rest = spec[len("s3://") :]
        region_tail = _S3_REGION_TAIL_RE.search(rest)
        region = region_tail.group(1) if region_tail else None
        if region_tail:
            rest = rest[: region_tail.start()]
        bucket, _, key = rest.partition("/")
        if not bucket:
            raise ValueError(f"s3 backend spec needs a bucket: {spec!r}")
        _check_bucket(bucket, "s3")
        _check_path(key, "s3", "key")
        if not key:
            key = default_state_key(
                contract, per_contract=per_contract_default, provider=provider, env=env
            )
        s3: Dict[str, Any] = {"bucket": bucket, "key": key}
        if region:
            s3["region"] = region
        return {"s3": s3}

    if spec.startswith("gcs://"):
        bucket, _, prefix = spec[len("gcs://") :].partition("/")
        if not bucket:
            raise ValueError(f"gcs backend spec needs a bucket: {spec!r}")
        _check_bucket(bucket, "gcs")
        _check_path(prefix, "gcs", "prefix")
        block: Dict[str, Any] = {"gcs": {"bucket": bucket}}
        if not prefix:
            # The GCS backend namespaces by object *prefix*, not a full key;
            # derive it from the same per-contract default (sans filename) so
            # both backends isolate identically. Legacy contracts emit no
            # prefix at all, exactly as before.
            default = default_state_key(
                contract, per_contract=per_contract_default, provider=provider, env=env
            )
            prefix = default.rsplit("/", 1)[0] if default != LEGACY_STATE_KEY else ""
        if prefix:
            block["gcs"]["prefix"] = prefix
        return block

    # Only the scheme is named: the rest of a spec in the wrong form may be a
    # URL with a credential in it.
    scheme, sep, _ = spec.partition("://")
    named = f"scheme {scheme!r}" if sep and scheme.isalnum() else "spec"
    raise ValueError(f"unsupported state backend {named} — use s3:// or gcs://")


def names_its_key(spec: Optional[str]) -> bool:
    """True when a spec :func:`parse_backend` takes spells its key or prefix itself, so its
    state is where the operator put it and not at a default."""
    rest = (spec or "").strip().partition("://")[2]
    return bool(_S3_REGION_TAIL_RE.sub("", rest).partition("/")[2])


def is_shared_default(block: Mapping[str, Any]) -> bool:
    """True for the default location every contract without a ``packaging`` block shares:
    the s3 key :data:`LEGACY_STATE_KEY`, or a gcs bucket with no prefix. Meant for a
    default's block: a key or prefix an operator spells in the spec is their own."""
    if "s3" in block:
        return block["s3"].get("key") == LEGACY_STATE_KEY
    if "gcs" in block:
        return not block["gcs"].get("prefix")
    return False


def legacy_default_backend(
    spec: Optional[str],
    contract: Optional[Mapping[str, Any]],
    *,
    per_contract_default: bool,
    provider: str,
) -> Optional[Dict[str, Any]]:
    """Where the default state was before the provider joined the key, or None.

    The block :func:`parse_backend` returned for the same spec and contract
    without ``provider``: ``fluid/<id>/terraform.tfstate`` (GCS prefix
    ``fluid/<id>``). ``None`` when there is nothing to migrate from: local
    state, an explicit key or prefix (never changed, so never moved), or a
    default that did not change (the shared legacy key). Raises
    ``ValueError`` exactly where :func:`parse_backend` does.
    """
    return _previous_default(
        spec, contract, per_contract_default, before={}, after={"provider": provider}
    )


def envless_default_backend(
    spec: Optional[str],
    contract: Optional[Mapping[str, Any]],
    *,
    per_contract_default: bool,
    provider: str,
    env: Optional[str],
) -> Optional[Dict[str, Any]]:
    """Where the default state was before the environment joined the key, or None.

    The block :func:`parse_backend` returns for the same spec and contract without ``env``:
    ``fluid/<id>/<provider>/terraform.tfstate`` (GCS prefix ``fluid/<id>/<provider>``), or
    the shared legacy location (:func:`is_shared_default`) for a contract that has no key
    of its own without one. ``None`` when there is no environment, or nothing to move
    from, as for :func:`legacy_default_backend`.
    """
    if env is None:
        return None
    return _previous_default(
        spec,
        contract,
        per_contract_default,
        before={"provider": provider},
        after={"provider": provider, "env": env},
    )


def _previous_default(
    spec: Optional[str],
    contract: Optional[Mapping[str, Any]],
    per_contract_default: bool,
    *,
    before: Dict[str, str],
    after: Dict[str, str],
) -> Optional[Dict[str, Any]]:
    """:func:`parse_backend`'s block for ``before``'s keywords when ``after``'s give another."""
    old = parse_backend(spec, contract, per_contract_default=per_contract_default, **before)
    new = parse_backend(spec, contract, per_contract_default=per_contract_default, **after)
    if old is None or new is None or old == new:
        return None
    return old


def _check_bucket(bucket: str, scheme: str) -> None:
    if not _BUCKET_RE.fullmatch(bucket):
        # Not echoed: what is not a bucket name may be a credential.
        raise ValueError(
            f"{scheme} backend bucket may only hold [A-Za-z0-9._-]; credentials "
            "never go in the spec (tofu reads them from the environment)"
        )


def _check_path(value: str, scheme: str, what: str) -> None:
    if _CONTROL_RE.search(value):
        raise ValueError(f"{scheme} backend {what} may not hold a control character")


def backend_location(block: Mapping[str, Any]) -> str:
    """Where ``block`` keeps state, written as the spec that selects it.

    ``s3://<bucket>/<key>``, or ``gcs://<bucket>/<prefix>`` (no ``/<prefix>``
    when the block has none). Given back as ``--state-backend`` it names the
    same state, so an apply's output shows which state it used however the
    spec reached it: a bucket-only ``s3://b`` is ``s3://b/fluid/terraform.tfstate``
    from the flag (without an environment) and ``s3://b/fluid/<id>/terraform.tfstate`` from
    :data:`STATE_BACKEND_ENV`. Bucket names and keys are not secrets, and
    :func:`parse_backend` refuses a bucket that could hide one.
    """
    if "s3" in block:
        s3 = block["s3"]
        region = f"?region={s3['region']}" if s3.get("region") else ""
        return f"s3://{s3['bucket']}/{s3['key']}{region}"
    if "gcs" in block:
        gcs = block["gcs"]
        prefix = gcs.get("prefix")
        return f"gcs://{gcs['bucket']}" + (f"/{prefix}" if prefix else "")
    if "local" in block:
        return f"local: {block['local']['path']}"
    return str(next(iter(block)))
