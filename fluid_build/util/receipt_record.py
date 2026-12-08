# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The names and the shape of a release receipt (``fluid-receipt/1``), shared by what writes one
(``fluid runs receipt record``), what gates on one (``fluid runs receipt check``) and what lists
them (``fluid runs status --release-dir``).

A receipt says that one sealed release was checked in one environment: which release (its
``identity_digest``, and the ``code_digest`` it shares with the other environments' releases of
the same commit), the ``fluid verify`` report that checked it, the deploy targets, and the
result, ``PASSED`` or ``FAILED``. Its fields follow SLSA's verification summary attestation
(``verifier``, ``time_verified``, ``resource_uri``, ``input_attestations``, the result); with
``--sign`` the same content goes into an in-toto Statement of that predicate type.

Receipts sit beside the release they name, one directory per environment:
``<code hex>/receipts/<env>/<utc>-<identity16>.json``, and each is written once. The name
carries the time, so name order is time order.

A receipt may also say who acted: an optional ``actor`` (:func:`build_actor`, :func:`actor_of`). It
is the writer's claim, read by everyone who reads the bucket: it never changes whether a receipt
passes, and a signature over the receipt proves who signed, not who acted.

Standard library only: ``fluid runs status`` imports this.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from fluid_build.util.release_record import clean  # standard library only, like this module

RECEIPT_SCHEMA = "fluid-receipt/1"
RECEIPTS_DIR = "receipts"
#: Where deploy receipts go: a folder of their own, so a deployer never needs to write where
#: the gate reads (``receipts/<env>/`` stays the verifier's).
DEPLOYS_DIR = "deploys"
PASSED = "PASSED"
FAILED = "FAILED"
#: What a receipt records: a ``fluid verify`` check (the gate takes only these), or a ``fluid
#: runs deploy`` (a record of what was copied where, never a check). Absent: a check.
VERIFY = "verify"
DEPLOY = "deploy"
CHECKS = (VERIFY, DEPLOY)
#: Bytes of one receipt, and of the ``fluid verify`` report stored beside it.
MAX_RECEIPT_BYTES = 1_048_576
MAX_REPORT_BYTES = 16 * 1_048_576
#: Entries one environment's directory may hold: a receipt with its report and, signed, its
#: Statement, signature and certificate. A listing past this decides nothing, since it could
#: leave out the newest receipt.
MAX_ENTRIES = 50_000
#: What the stored report beside a receipt is called: ``<receipt stem>.report.json``.
REPORT_SUFFIX = ".report.json"

#: The kinds of actor a receipt may name (PROV-O's Person and SoftwareAgent, and a service in
#: between), and the parts of one: ``kind`` and ``id`` always, ``sponsor`` (who it acted for)
#: and, for an agent only, ``model``.
ACTOR_KINDS = ("person", "service", "agent")
ACTOR_FIELDS = ("kind", "id", "sponsor", "model")
#: Characters of one actor value: SPIFFE bounds an id the same way, and a receipt is read for
#: years by everyone with read access to the bucket.
ACTOR_MAX = 128
#: The variables that name the actor when no ``--actor-*`` option does.
ACTOR_ENV = {
    "kind": "FLUID_ACTOR_KIND",
    "id": "FLUID_ACTOR_ID",
    "sponsor": "FLUID_ACTOR_SPONSOR",
    "model": "FLUID_ACTOR_MODEL",
}
#: ``user:password@host``, in a URL or bare: a credential does not belong in a receipt.
_USERINFO = re.compile(r"[^\s:/@]+:[^\s/@]+@")

#: ``20261126T072555.123456Z-0123456789abcdef.json``
_NAME = re.compile(r"(?P<stamp>[0-9]{8}T[0-9]{6}\.[0-9]{6}Z)-(?P<identity>[0-9a-f]{16})\.json")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_STAMP_FORMAT = "%Y%m%dT%H%M%S.%fZ"
_ISO_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"


def receipt_name(moment: datetime, identity_digest: str) -> str:
    """The file name of a receipt written at ``moment`` for the release ``identity_digest``."""
    stamp = moment.astimezone(timezone.utc).strftime(_STAMP_FORMAT)
    return f"{stamp}-{identity_digest.split(':', 1)[1][:16]}.json"


def iso(moment: datetime) -> str:
    """``moment`` as a receipt's ``time_verified`` holds it (UTC, microseconds)."""
    return moment.astimezone(timezone.utc).strftime(_ISO_FORMAT)


def is_receipt_name(name: str) -> bool:
    return _NAME.fullmatch(name) is not None


def report_name(name: str) -> str:
    """The stored report's name beside the receipt ``name``."""
    return name[: -len(".json")] + REPORT_SUFFIX


def is_digest(value: Any) -> bool:
    return isinstance(value, str) and _DIGEST.fullmatch(value) is not None


def parse_receipt(name: str, data: bytes) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """The receipt ``data`` holds, or ``None`` and why it is not one. A receipt is someone
    else's file: every field the gate reads is checked here, and its name must say what it
    holds (the time it was verified and the start of the release's identity digest)."""
    matched = _NAME.fullmatch(name)
    if matched is None:
        return None, "its name is not <utc>-<identity16>.json"
    try:
        stamp = datetime.strptime(matched.group("stamp"), _STAMP_FORMAT)
    except ValueError:
        return None, "its name carries no real time"
    stamp = stamp.replace(tzinfo=timezone.utc)
    if len(data) > MAX_RECEIPT_BYTES:
        return None, f"it is larger than {MAX_RECEIPT_BYTES:,} bytes"
    try:
        receipt = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None, "it is not JSON"
    if not isinstance(receipt, dict):
        return None, "it is not a JSON object"
    if receipt.get("schema") != RECEIPT_SCHEMA:
        return None, f"it is not a {RECEIPT_SCHEMA} record"
    for key in ("code_digest", "identity_digest"):
        if not is_digest(receipt.get(key)):
            return None, f"its {key} is not sha256:<64 hex>"
    if str(receipt["identity_digest"])[7:23] != matched.group("identity"):
        return None, "its name does not start with its identity digest"
    if receipt.get("result") not in (PASSED, FAILED):
        return None, f"its result is not {PASSED} or {FAILED}"
    for key in ("environment", "product_id"):
        if not isinstance(receipt.get(key), str) or not receipt[key]:
            return None, f"it names no {key}"
    if receipt.get("time_verified") != iso(stamp):
        return None, "its time_verified is not the time its name carries"
    report = receipt.get("report")
    if not isinstance(report, Mapping) or not is_digest(report.get("sha256")):
        return None, "it names no report with its sha256"
    if receipt.get("check", VERIFY) not in CHECKS:
        return None, f"its check is not {' or '.join(CHECKS)}"
    return receipt, None


def check_of(receipt: Mapping[str, Any]) -> str:
    """What a parsed receipt records: :data:`VERIFY` or :data:`DEPLOY`."""
    return str(receipt.get("check", VERIFY))


def folder_of(check: str) -> str:
    """The folder a receipt of ``check`` goes to: ``receipts`` or ``deploys``."""
    return DEPLOYS_DIR if check == DEPLOY else RECEIPTS_DIR


def newest_first(names: Sequence[str]) -> List[str]:
    """Receipt names, the newest first (the name carries the time)."""
    return sorted((n for n in names if is_receipt_name(n)), reverse=True)


# ---------------------------------------------------------------------------
# The actor: who acted
# ---------------------------------------------------------------------------


def build_actor(
    kind: Any = None,
    id: Any = None,  # noqa: A002 - the field's name in the receipt
    sponsor: Any = None,
    model: Any = None,
    *,
    names: Optional[Mapping[str, str]] = None,
) -> Optional[Dict[str, str]]:
    """The ``actor`` a writer records, checked, or ``None`` when no part was given.

    ``kind`` and ``id`` go together. Each value is 1 to :data:`ACTOR_MAX` printable characters
    with no space at either end, and no ``user:password@host`` shape. ``model`` is for an agent.
    The writer refuses; it never cleans, so a receipt says what was meant or nothing. A refusal
    names the part (``names``: how the caller calls each part, such as ``--actor-id``) and never
    echoes a value, which may be a credential.

    Raises:
        ValueError: a part is missing or not allowed; the message says what to give.
    """

    def label(part: str) -> str:
        return (names or {}).get(part) or f"actor {part}"

    given = {"kind": kind, "id": id, "sponsor": sponsor, "model": model}
    present = {part: value for part, value in given.items() if value is not None}
    if not present:
        return None
    if "kind" not in present or "id" not in present:
        raise ValueError(
            f"an actor needs a kind and an id together: give {label('kind')} and {label('id')}"
        )
    if present["kind"] not in ACTOR_KINDS:  # also a kind that is not text
        raise ValueError(f"{label('kind')} is not one of {', '.join(ACTOR_KINDS)}")
    if "model" in present and present["kind"] != "agent":
        raise ValueError(
            f"{label('model')} is for an agent: give {label('kind')} agent, or drop the model"
        )
    for part, value in present.items():
        if part == "kind":
            continue
        name = label(part)
        if not isinstance(value, str):
            raise ValueError(f"{name} is not text")
        if not value.strip():
            raise ValueError(f"{name} is empty: give a value, or drop it")
        if len(value) > ACTOR_MAX:
            raise ValueError(f"{name} has {len(value)} characters (at most {ACTOR_MAX})")
        if value != value.strip(" "):
            raise ValueError(f"{name} starts or ends with a space")
        if not value.isprintable():
            raise ValueError(
                f"{name} has a character that does not print (a control or format character, a "
                "line break, a tab): give plain text"
            )
        if _USERINFO.search(value):
            raise ValueError(
                f"{name} looks like user:password@host (a colon before an @): give a handle, not "
                "a credential, and drop a prefix such as serviceAccount:"
            )
    return {part: str(present[part]) for part in ACTOR_FIELDS if part in present}


def actor_from(
    options: Mapping[str, Optional[str]], environ: Mapping[str, str]
) -> Optional[Dict[str, str]]:
    """The actor to record, checked: from the ``--actor-*`` options (``options``, by part) when any
    is given, and then the environment is ignored as a whole, so a stale sponsor never joins
    another actor; otherwise from :data:`ACTOR_ENV`, where an empty variable is unset (a CI
    template fills an unset one with an empty string). An empty option is refused.

    Raises:
        ValueError: see :func:`build_actor`.
    """
    given = {part: value for part, value in options.items() if value is not None}
    if given:
        return build_actor(**given, names={part: f"--actor-{part}" for part in ACTOR_FIELDS})
    named = {part: environ[var] for part, var in ACTOR_ENV.items() if environ.get(var, "") != ""}
    return build_actor(**named, names=ACTOR_ENV)


def actor_of(receipt: Mapping[str, Any]) -> Tuple[Optional[Dict[str, str]], Optional[str]]:
    """The actor a parsed receipt names, as text a terminal can show, and why it was left out.

    A receipt is someone else's file: the four known parts are copied, each cleaned and cut at
    :data:`ACTOR_MAX`; anything else in it is dropped. An ``actor`` that is not an object, names
    a kind that is not one of :data:`ACTOR_KINDS`, or has no id is dropped whole, with the reason
    (a note for the reader). Whatever it says, it decides nothing.
    """
    raw = receipt.get("actor")
    if raw is None:
        return None, None
    if not isinstance(raw, Mapping):
        return None, "its actor is not an object (left out)"
    if raw.get("kind") not in ACTOR_KINDS:
        return None, "its actor names a kind that is not person, service or agent (left out)"
    ident = raw.get("id")
    if not isinstance(ident, str) or not ident.strip():
        return None, "its actor has no id (left out)"
    actor = {"kind": str(raw["kind"]), "id": clean(ident, ACTOR_MAX)}
    for part in ("sponsor", "model"):
        value = raw.get(part)
        if isinstance(value, str) and value.strip():
            actor[part] = clean(value, ACTOR_MAX)
    return actor, None


def describe_actor(actor: Mapping[str, str]) -> str:
    """An actor from :func:`actor_of` on one line: ``agent release-bot for data-team (model-x)``."""
    text = f"{actor['kind']} {actor['id']}"
    if actor.get("sponsor"):
        text += f" for {actor['sponsor']}"
    if actor.get("model"):
        text += f" ({actor['model']})"
    return text
