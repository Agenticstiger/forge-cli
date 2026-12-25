# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The partitions of a Glue Hive table a duckdb build writes.

Athena reads an unprojected table through the partitions registered in Glue, so after the files
have landed every ``<key>=<value>/`` folder under the table's location is registered, those of
earlier runs too. A table with Athena partition projection is read without them, but only for
the key values its projection names, which the same module checks.

Partitions are only ever added. An AWS failure never fails the build: it is reported as the
AWS error code, never the message text, which can hold account numbers and names.

boto3 is the ``[aws]`` extra and is imported only when a client is made.
"""

from __future__ import annotations

import logging
import os
import re
from datetime import date
from typing import (
    Any,
    Callable,
    Dict,
    FrozenSet,
    Iterator,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
)
from urllib.parse import unquote, urlsplit

from fluid_build.providers._s3_credentials import _botocore_quiet, resolve_s3_credentials
from fluid_build.providers._sql_safety import quote_identifier_for
from fluid_build.util.excerpt import excerpt
from fluid_build.util.s3 import ClientFactory, S3Unavailable, split_uri

LOG = logging.getLogger("fluid.acquire.duckdb")

REGISTERED = "registered"
REFUSED = "refused"
FAILED = "failed"
NOT_NEEDED = "not_needed"

#: The folder Hive, and DuckDB, write the rows of a null key under.
NULL_FOLDER = "__HIVE_DEFAULT_PARTITION__"

#: The most partitions one ``BatchCreatePartition`` call takes.
_BATCH = 100

#: The most ``ListObjectsV2`` calls one registration, or one verify, makes.
MAX_LIST_CALLS = 2000

#: Error codes that mean the identity may not make the call, or cannot make any.
_REFUSED_CODES = frozenset(
    {
        "AccessDenied",
        "AccessDeniedException",
        "UnauthorizedOperation",
        "UnrecognizedClientException",
        "InvalidClientTokenId",
        "SignatureDoesNotMatch",
        "ExpiredToken",
        "ExpiredTokenException",
        "Forbidden",
        "403",
        "NoCredentialsError",
        "PartialCredentialsError",
        "NoCredentialsInContract",
        "Boto3Missing",
    }
)

_CODE = re.compile(r"[A-Za-z0-9._-]{1,80}")
_WHOLE_NUMBER = re.compile(r"0|-?[1-9][0-9]*")
#: A whole number Hive reads: another writer may pad it (``month=07``).
_READ_AS_NUMBER = re.compile(r"-?[0-9]+")
_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")

#: The bits of each whole-number Hive type, the sign left out.
_INTEGER_BITS = {"tinyint": 7, "smallint": 15, "int": 31, "bigint": 63}

#: Error classes of a call that did not reach AWS.
_UNREACHED = frozenset(
    {"EndpointConnectionError", "ConnectTimeoutError", "ReadTimeoutError", "ConnectionClosedError"}
)


class TooManyFolders(RuntimeError):
    """More folders to list than :data:`MAX_LIST_CALLS` allows."""


# ── Clients ─────────────────────────────────────────────────────────────


def aws_clients(credentials: Optional[Mapping[str, Any]] = None) -> ClientFactory:
    """``(service, region) -> client``, signed as the build's write is: the contract's own
    ``connection.s3`` key pair when it has one, else what ``resolve_s3_credentials`` gives the
    write."""
    pair = credentials or {}

    def factory(service: str, region: Optional[str]) -> Any:
        try:
            import boto3
            from botocore.config import Config
            from botocore.exceptions import NoCredentialsError
        except ImportError as exc:
            raise S3Unavailable("boto3 is not installed") from exc
        key, secret = pair.get("key_id"), pair.get("secret")
        token = pair.get("session_token")
        if not (key and secret):
            resolved = resolve_s3_credentials()
            if not resolved.signed:
                raise NoCredentialsError()
            key, secret, token = resolved.key_id, resolved.secret, resolved.session_token
        signed: Dict[str, Any] = {
            "aws_access_key_id": str(key),
            "aws_secret_access_key": str(secret),
        }
        if token:
            signed["aws_session_token"] = str(token)
        # AWS_PROFILE names the profile: botocore alone lets AWS_DEFAULT_PROFILE win.
        session = boto3.Session(profile_name=os.environ.get("AWS_PROFILE", "").strip() or None)
        config = Config(
            connect_timeout=5,
            read_timeout=60,
            retries={"mode": "standard", "total_max_attempts": 3},
        )
        return session.client(service, region_name=region, config=config, **signed)

    return factory


def is_aws_host(endpoint: str, service: str) -> bool:
    """Whether ``endpoint`` (a URL, or ``host[:port]``) is AWS's own for ``service``."""
    text = endpoint.strip()
    host = (urlsplit(text if "://" in text else f"//{text}").hostname or "").rstrip(".")
    suffixes = (".amazonaws.com", ".amazonaws.com.cn")
    if service == "glue":
        suffixes += (".api.aws",)
    return host.endswith(suffixes) and any(
        label == service or label.startswith(f"{service}-") for label in host.split(".")
    )


def _client_is_aws(client: Any, service: str) -> bool:
    endpoint = str(getattr(getattr(client, "meta", None), "endpoint_url", "") or "")
    return not endpoint or is_aws_host(endpoint, service)


def _write_is_aws(block: Optional[Mapping[str, Any]]) -> bool:
    """Whether the write went to AWS S3: the ``connection.s3`` block's endpoint when the
    contract has a block (its secret names no other), else the SDKs' endpoint variables."""
    if block is not None:
        endpoint = str(block.get("endpoint") or "").strip()
    elif os.environ.get("AWS_IGNORE_CONFIGURED_ENDPOINT_URLS", "").strip().lower() == "true":
        endpoint = ""
    else:
        endpoint = (
            os.environ.get("AWS_ENDPOINT_URL_S3", "").strip()
            or os.environ.get("AWS_ENDPOINT_URL", "").strip()
        )
    return not endpoint or is_aws_host(endpoint, "s3")


def error_code(exc: BaseException) -> str:
    """The AWS error code of ``exc``, else its class name: never its message."""
    if isinstance(exc, S3Unavailable):
        return "Boto3Missing"
    response = getattr(exc, "response", None)
    code = ""
    if isinstance(response, Mapping):
        code = str((response.get("Error") or {}).get("Code") or "")
    return _safe_code(code or type(exc).__name__)


def _safe_code(code: str) -> str:
    return code if _CODE.fullmatch(code) else "Unknown"


# ── Folders ─────────────────────────────────────────────────────────────


def _destination_of(uri: str) -> Optional[str]:
    """``uri`` as ``s3://bucket/prefix/``, or None for one that is not in S3."""
    scheme, sep, rest = str(uri or "").partition("://")
    if not sep or scheme.lower() not in ("s3", "s3a", "s3n"):
        return None
    return f"s3://{rest.rstrip('/')}/"


def _children(s3: Any, bucket: str, prefix: str, calls: List[int]) -> Iterator[str]:
    """The folders directly under ``prefix``, all pages; ``calls`` counts the calls."""
    request: Dict[str, Any] = {"Bucket": bucket, "Prefix": prefix, "Delimiter": "/"}
    while True:
        if calls[0] >= MAX_LIST_CALLS:
            raise TooManyFolders("too many folders to list")
        calls[0] += 1
        page = s3.list_objects_v2(**request)
        for common in page.get("CommonPrefixes") or []:
            yield str(common["Prefix"])
        if not page.get("IsTruncated"):
            return
        request["ContinuationToken"] = page["NextContinuationToken"]


def list_partition_folders(
    s3: Any,
    location: str,
    keys: Sequence[str],
    accept: Optional[Callable[[str, str], bool]] = None,
) -> Tuple[List[Tuple[Tuple[str, ...], str]], List[str], int]:
    """The partition folders under ``location``, listed one level for each key.

    Returns ``(partitions, skipped, ignored)``: ``(values, location)`` of each partition, the
    values unescaped and the location as the folder is; the folders, relative to
    ``location``, that Athena cannot read as they are (see :func:`skipped_folder`), not
    listed further; and how many folders are not ``<key>=<value>/`` for the key of their level.

    Raises:
        TooManyFolders: the listing needs more than :data:`MAX_LIST_CALLS` calls.
    """
    bucket, root = split_uri(location.rstrip("/") + "/")
    root = root.lstrip("/")  # the bucket's root is the empty prefix
    level: List[Tuple[str, Tuple[str, ...]]] = [(root, ())]
    skipped: List[str] = []
    ignored = 0
    calls = [0]
    for key in keys:
        found: List[Tuple[str, Tuple[str, ...]]] = []
        for prefix, values in level:
            for child in _children(s3, bucket, prefix, calls):
                name, sep, raw = child[len(prefix) :].rstrip("/").partition("=")
                if not sep or name.lower() != key.lower():
                    ignored += 1
                    continue
                value = unquote(raw)
                if name != key or not raw or (accept is not None and not accept(key, value)):
                    skipped.append(child[len(root) :])
                    continue
                found.append((child, (*values, value)))
        level = found
    return [(values, f"s3://{bucket}/{prefix}") for prefix, values in level], skipped, ignored


def skipped_folder(folder: str, keys: Sequence[str]) -> Tuple[str, str, str]:
    """``(key, why, value)`` of a skipped folder: ``why`` is ``spelling`` (the key's name in
    another case), ``empty`` or ``value``."""
    name, _, raw = folder.rstrip("/").rsplit("/", 1)[-1].partition("=")
    key = next((k for k in keys if k.lower() == name.lower()), name)
    why = "spelling" if name != key else "value" if raw else "empty"
    return key, why, unquote(raw)


def typed_accepts(keys: Sequence[Tuple[str, str]]) -> Callable[[str, str], bool]:
    """``(key, value) -> bool``: can Athena read ``value`` as the key's Hive type?"""
    types = dict(keys)

    def accepts(key: str, value: str) -> bool:
        kind = types[key]
        if value == NULL_FOLDER:
            return True
        if kind in _INTEGER_BITS:
            bound = 2 ** _INTEGER_BITS[kind]
            return bool(_READ_AS_NUMBER.fullmatch(value)) and -bound <= int(value) < bound
        if kind == "date":
            if not _DAY.fullmatch(value):
                return False
            try:
                date.fromisoformat(value)
            except ValueError:
                return False
            return True
        return kind != "boolean" or value in ("true", "false")

    return accepts


# ── Registration ────────────────────────────────────────────────────────


def outcome(
    status: str,
    *,
    new: int = 0,
    existing: int = 0,
    ignored: int = 0,
    skipped: int = 0,
    code: Optional[str] = None,
) -> Dict[str, Any]:
    """``facets.partition_registration`` of the run record."""
    return {
        "status": status,
        "new": new,
        "existing": existing,
        "ignored_folders": ignored,
        "skipped_folders": skipped,
        "error_code": code,
    }


def _shown(database: str, table: str) -> str:
    return excerpt(f"{database}.{table}")


def _advice(code: str) -> str:
    """What to do about ``code``, ahead of the way to register by hand."""
    if code in ("NoCredentialsError", "PartialCredentialsError"):
        return "There are no AWS credentials here: set them and run the build again"
    if code == "Boto3Missing":
        return "Install boto3 (pip install 'data-product-forge[aws]') and run the build again"
    if code in _REFUSED_CODES:
        return (
            "Grant glue:GetTable, glue:GetPartitions and glue:BatchCreatePartition on the "
            "catalog, the database and the table, s3:ListBucket on the bucket, and the Lake "
            "Formation permissions of a table it governs, then run the build again"
        )
    if code == "NoRegionError":
        return "There is no AWS region: set binding.location.region or AWS_REGION"
    if code == "ProfileNotFound":
        return "AWS_PROFILE names a profile that is not there: correct or unset it"
    if code in _UNREACHED:
        return "The build could not reach AWS: check the network and the region"
    if code == "TooManyFolders":
        return (
            f"There are more folders than {MAX_LIST_CALLS:,} list calls cover: declare the "
            "values of the keys so that Athena projects them, or register them by hand"
        )
    return "Run the build again"


def _warn_not_registered(database: str, table: str, code: str, new: int) -> None:
    name = _shown(database, table)
    advice = _advice(code)
    if code == "EntityNotFoundException":
        advice = "Apply the contract first, which creates the table, then run the build again"
    else:
        advice = f"{advice}, or run MSCK REPAIR TABLE {name}"
    LOG.warning(
        "partition registration: the rows landed, but the partitions of Glue table %s were "
        "not all registered (error code %s, %d were), so Athena reads only "
        "a part of the table, or nothing. %s",
        name,
        code,
        new,
        advice,
    )


def _not_usable(database: str, table: str, code: str, why: str) -> Dict[str, Any]:
    LOG.warning(
        "partition registration: no partition of Glue table %s was registered (%s): %s",
        _shown(database, table),
        code,
        why,
    )
    return outcome(FAILED, code=code)


def _other_store() -> Dict[str, Any]:
    LOG.info(
        "partition registration: the store written and the Glue catalog asked are not both "
        "AWS's, so nothing was registered"
    )
    return outcome(NOT_NEEDED, code="NonAwsEndpoint")


#: How to make a value of a key's type, by the type.
_CASTS = {
    "date": "write the key as a date, for example CAST(ts AS DATE) for a timestamp",
    "boolean": "cast it to BOOLEAN",
    **{
        kind: f"cast it to a whole number, for example CAST(x AS {kind.upper()}) for a decimal"
        for kind in _INTEGER_BITS
    },
}


def _warn_skipped(
    database: str,
    table: str,
    skipped: Sequence[str],
    keys: Sequence[Tuple[str, str]],
    masked: FrozenSet[str],
) -> None:
    types = dict(keys)
    groups: Dict[Tuple[str, str], List[str]] = {}
    for folder in skipped:
        key, why, value = skipped_folder(folder, list(types))
        groups.setdefault((key, why), []).append(value)
    parts: List[str] = []
    for (key, why), values in groups.items():
        kind = types[key]
        head = f"{len(values)} for key {key} ({kind})"
        if why == "spelling":
            parts.append(
                f"{head} are written with another spelling of the name. Before you remove them, "
                "check that no partition of the table points at them and that their rows are in "
                "the new folders"
            )
        elif why == "empty":
            parts.append(
                f"{head} have an empty value: an empty string has no partition Athena can read"
            )
        else:
            shown = "" if key.lower() in masked else f" (values: {_examples(set(values))})"
            parts.append(
                f"{head} hold a value that is not a {kind}{shown}: "
                f"{_CASTS.get(kind, 'correct the rows')}"
            )
    LOG.warning(
        "partition registration: %d folder(s) of Glue table %s were not registered, because "
        "Athena cannot read them. %s",
        len(skipped),
        _shown(database, table),
        "; ".join(parts),
    )


def _warn_elsewhere(
    database: str,
    table: str,
    elsewhere: Sequence[Tuple[str, ...]],
    names: Sequence[str],
    masked: FrozenSet[str],
) -> None:
    shown = ""
    if not any(name.lower() in masked for name in names):
        values = ["/".join(f"{n}={v}" for n, v in zip(names, e, strict=True)) for e in elsewhere]
        shown = f" ({_examples(values)})"
    LOG.warning(
        "partition registration: %d partition(s) of Glue table %s%s read another folder than "
        "the one of their value, so Athena does not read the rows in that folder. They "
        "were left as they are: point each at its folder with ALTER TABLE ... PARTITION (...) "
        "SET LOCATION",
        len(elsewhere),
        _shown(database, table),
        shown,
    )


def register_partitions(
    *,
    database: str,
    table: str,
    keys: Sequence[Tuple[str, str]],
    destination: str,
    region: Optional[str],
    clients: ClientFactory,
    write_is_aws: bool = True,
    masked: FrozenSet[str] = frozenset(),
) -> Dict[str, Any]:
    """Register every partition folder under the table's location that Glue does not hold.

    ``keys`` are the contract's ``(name, hive type)`` pairs and ``destination`` the
    ``s3://`` location the build wrote. The values of a ``masked`` key are never logged.
    Never raises for an AWS failure.
    """
    counts = {"new": 0, "existing": 0, "ignored": 0, "skipped": 0}
    try:
        # botocore's and urllib3's debug lines carry AWS's messages and the folder names.
        with _botocore_quiet():
            glue, s3 = clients("glue", region), clients("s3", region)
            if not write_is_aws == _client_is_aws(s3, "s3") == _client_is_aws(glue, "glue"):
                return _other_store()
            return _register(database, table, list(keys), destination, glue, s3, masked, counts)
    except Exception as exc:  # noqa: BLE001 - the rows have landed; the message is not shown
        code = error_code(exc)
        _warn_not_registered(database, table, code, counts["new"])
        return outcome(REFUSED if code in _REFUSED_CODES else FAILED, code=code, **counts)


def _register(
    database: str,
    table: str,
    keys: List[Tuple[str, str]],
    destination: str,
    glue: Any,
    s3: Any,
    masked: FrozenSet[str],
    counts: Dict[str, int],
) -> Dict[str, Any]:
    live = glue.get_table(DatabaseName=database, Name=table)["Table"]
    parameters = live.get("Parameters") or {}
    if str(parameters.get("projection.enabled") or "").strip().lower() == "true":
        LOG.warning(
            "partition registration: Glue table %s has Athena partition projection turned on "
            "(projection.enabled = true), so Athena does not read registered partitions: "
            "none were registered",
            _shown(database, table),
        )
        return outcome(NOT_NEEDED)
    descriptor = live.get("StorageDescriptor") or {}
    location = _destination_of(str(descriptor.get("Location") or ""))
    if location is None or location != _destination_of(destination):
        return _not_usable(
            database,
            table,
            "TableLocationMismatch",
            "the table reads another location than the one this build wrote. Apply the "
            "contract to the table, then run the build again",
        )
    live_keys = [
        (str(k.get("Name") or ""), str(k.get("Type") or "").lower())
        for k in live.get("PartitionKeys") or []
    ]
    if live_keys != keys:
        return _not_usable(
            database,
            table,
            "PartitionKeysMismatch",
            f"its partition keys are not the contract's ({_keys_text(keys)}). Apply the "
            "contract to the table, then run the build again",
        )
    names = [name for name, _type in keys]
    folders, skipped, counts["ignored"] = list_partition_folders(
        s3, location, names, typed_accepts(keys)
    )
    counts["skipped"] = len(skipped)
    if skipped:
        _warn_skipped(database, table, skipped, keys, masked)
    wanted: Dict[Tuple[str, ...], str] = {}
    for values, folder in folders:
        if values in wanted:  # two spellings of one value: Glue holds one of them
            counts["ignored"] += 1
            continue
        wanted[values] = folder
    registered = _registered(glue, database, table)
    missing = [(values, folder) for values, folder in wanted.items() if values not in registered]
    counts["existing"] = len(wanted) - len(missing)
    failure = _create(glue, database, table, descriptor, missing, counts)
    elsewhere = [
        values
        for values, folder in wanted.items()
        if registered.get(values) not in (None, _destination_of(folder))
    ]
    if elsewhere:
        _warn_elsewhere(database, table, elsewhere, names, masked)
    if failure is not None:
        _warn_not_registered(database, table, failure, counts["new"])
        return outcome(REFUSED if failure in _REFUSED_CODES else FAILED, code=failure, **counts)
    if elsewhere:
        return outcome(FAILED, code="PartitionLocationMismatch", **counts)
    LOG.info(
        "partition registration table=%s new=%d existing=%d ignored_folders=%d "
        "skipped_folders=%d",
        _shown(database, table),
        counts["new"],
        counts["existing"],
        counts["ignored"],
        counts["skipped"],
    )
    return outcome(REGISTERED, **counts)


def _keys_text(keys: Sequence[Tuple[str, str]]) -> str:
    return excerpt(", ".join(f"{name} {kind}" for name, kind in keys) or "none")


def _registered(glue: Any, database: str, table: str) -> Dict[Tuple[str, ...], Optional[str]]:
    """The values of each partition Glue holds, and the location it reads."""
    request: Dict[str, Any] = {
        "DatabaseName": database,
        "TableName": table,
        "ExcludeColumnSchema": True,
    }
    found: Dict[Tuple[str, ...], Optional[str]] = {}
    while True:
        page = glue.get_partitions(**request)
        for partition in page.get("Partitions") or []:
            location = (partition.get("StorageDescriptor") or {}).get("Location")
            found[tuple(partition.get("Values") or [])] = _destination_of(str(location or ""))
        if not page.get("NextToken"):
            return found
        request["NextToken"] = page["NextToken"]


def _create(
    glue: Any,
    database: str,
    table: str,
    descriptor: Mapping[str, Any],
    missing: Sequence[Tuple[Tuple[str, ...], str]],
    counts: Dict[str, int],
) -> Optional[str]:
    """Create ``missing`` in batches, counting into ``counts``; the first error code, or None.

    One that exists already (another run registered it) is counted as there."""
    failure: Optional[str] = None
    for start in range(0, len(missing), _BATCH):
        batch = missing[start : start + _BATCH]
        answer = glue.batch_create_partition(
            DatabaseName=database,
            TableName=table,
            PartitionInputList=[
                {"Values": list(values), "StorageDescriptor": {**descriptor, "Location": folder}}
                for values, folder in batch
            ],
        )
        errors = answer.get("Errors") or []
        counts["new"] += len(batch) - len(errors)
        for error in errors:
            code = str((error.get("ErrorDetail") or {}).get("ErrorCode") or "")
            if code == "AlreadyExistsException":
                counts["existing"] += 1
            elif failure is None:
                failure = _safe_code(code or "Unknown")
    return failure


def after_landing(
    *,
    database: str,
    table: str,
    keys: Optional[Sequence[Tuple[str, str]]],
    destination: str,
    region: Optional[str],
    connection: Mapping[str, Any],
    masked: FrozenSet[str] = frozenset(),
) -> Dict[str, Any]:
    """:func:`register_partitions` for a build whose stream landed at ``destination``.

    No AWS call for a destination outside S3, or one written through an endpoint of the
    contract's own that is not AWS's. None either for a ``connection.s3`` block without a key
    pair: the write went without the ambient keys, so Glue is not asked with them.
    ``region`` is the binding's; else the block's, else the write's own.
    """
    wrote = _destination_of(destination)
    if wrote is None:
        return outcome(NOT_NEEDED)
    if keys is None:
        return _not_usable(
            database, table, "UnsupportedLayout", "fluid validate refuses the table's layout"
        )
    block = connection.get("s3")
    block = block if isinstance(block, Mapping) else None
    write_is_aws = _write_is_aws(block)
    if block is not None and not write_is_aws:
        return _other_store()
    if block is not None and not (block.get("key_id") and block.get("secret")):
        LOG.warning(
            "partition registration: no partition of Glue table %s was registered: the "
            "contract's connection.s3 block has no key_id and secret, so the build wrote "
            "without the ambient keys and Glue is not asked with them. Add the pair, or run "
            "MSCK REPAIR TABLE %s",
            _shown(database, table),
            _shown(database, table),
        )
        return outcome(REFUSED, code="NoCredentialsInContract")
    if not region and block is not None and block.get("region"):
        region = str(block["region"])
    return register_partitions(
        database=database,
        table=table,
        keys=keys,
        destination=wrote,
        region=region or resolve_s3_credentials().region,
        clients=aws_clients(block),
        write_is_aws=write_is_aws,
        masked=masked,
    )


# ── Projected tables ────────────────────────────────────────────────────


def projected_accepts(projection: Mapping[str, str]) -> Callable[[str, str], bool]:
    """``(key, value) -> bool``: does ``projection`` name the folder ``<key>=<value>/``?

    ``value`` is the text of the path. Dates after today are accepted: Athena reads them
    when their day comes. A key with no projection of a known type accepts every value.
    """
    checks: Dict[str, Callable[[str], bool]] = {}

    def of(key: str) -> Callable[[str], bool]:
        prefix = f"projection.{key}."
        kind = projection.get(prefix + "type")
        if kind == "enum":
            allowed = frozenset(str(projection.get(prefix + "values", "")).split(","))
            return allowed.__contains__
        low, _, high = str(projection.get(prefix + "range", "")).partition(",")
        if kind == "integer":
            return lambda v: bool(_WHOLE_NUMBER.fullmatch(v)) and int(low) <= int(v) <= int(high)
        if kind == "date":
            return lambda v: bool(_DAY.fullmatch(v)) and v >= low
        return lambda _v: True

    def accepts(key: str, value: str) -> bool:
        if key not in checks:
            checks[key] = of(key)
        return checks[key](value)

    return accepts


class UnreachablePartitionError(RuntimeError):
    """Rows with a key the table's partition projection never reaches."""


def way_out(expose_id: str, key: str, projection: Mapping[str, str]) -> str:
    column = f"exposes[{expose_id}].contract.schema column {key}"
    kind = projection.get(f"projection.{key}.type")
    if kind == "integer":
        wider = f"widen the range rule under validationRules of {column}"
    elif kind == "date":
        start = str(projection.get(f"projection.{key}.range", "")).partition(",")[0]
        wider = (
            f"a date is projected from {start} as yyyy-MM-dd: write the key as a date, for "
            "example CAST(ts AS DATE) for a timestamp, or else drop required: true from "
            f"{column}, so the table is not projected"
        )
    elif projection.get(f"projection.{key}.values") == "true,false":
        wider = f"change the type of {column}, which is projected as true or false"
    else:
        wider = f"add the values to the enum type or enum validationRules of {column}"
    return f"Either {wider}, or correct the rows."


def _examples(values: Sequence[str]) -> str:
    return ", ".join(f"'{excerpt(v, 40)}'" for v in sorted(values)[:5])


def check_rows(
    con: Any,
    select_sql: str,
    keys: Sequence[str],
    projection: Mapping[str, str],
    *,
    expose_id: str,
    masked: Set[str],
) -> None:
    """Refuse, before anything is written, rows whose key the projection never reaches.

    One query over the stream's final select. A null key is left to its own check. The
    values of a ``masked`` key are not named.

    Raises:
        UnreachablePartitionError: such rows are in the select.
    """
    columns = [f"k{i}" for i in range(len(keys))]
    casts = ", ".join(
        f"CAST({quote_identifier_for('duckdb', key)} AS VARCHAR) AS {column}"
        for key, column in zip(keys, columns, strict=True)
    )
    sets = ", ".join(f"({column})" for column in columns)
    rows = con.execute(
        f"SELECT {', '.join(columns)}, COUNT(*) FROM (SELECT {casts} FROM ({select_sql})) "
        f"GROUP BY GROUPING SETS ({sets})"
    ).fetchall()
    accepts = projected_accepts(projection)
    problems: List[str] = []
    for index, key in enumerate(keys):
        outside = {
            row[index]: int(row[-1])
            for row in rows
            if row[index] is not None and not accepts(key, row[index])
        }
        if not outside:
            continue
        values = "" if key.lower() in masked else f" (values: {_examples(list(outside))})"
        problems.append(
            f"key {key}: {sum(outside.values())} row(s) in all hold a value outside the "
            f"declared projection{values}. {way_out(expose_id, key, projection)}"
        )
    if problems:
        raise UnreachablePartitionError(
            "partitioned table: Athena's partition projection never reads these rows, so "
            f"nothing was written. {' '.join(problems)}"
        )


def outside_folders(
    files: Sequence[str], keys: Sequence[str], projection: Mapping[str, str]
) -> Set[Tuple[str, str]]:
    """``(key, value)`` of each folder of ``files`` the projection never reaches.

    ``files`` are partition files, ``.../<key>=<value>/.../<file>``. A null folder is left to
    its own check."""
    accepts = projected_accepts(projection)
    found: Set[Tuple[str, str]] = set()
    for name in files:
        folders = name.replace("\\", "/").split("/")[-len(keys) - 1 : -1]
        for key, folder in zip(keys, folders, strict=False):
            value = unquote(folder.partition("=")[2])
            if value != NULL_FOLDER and not accepts(key, value):
                found.add((key, value))
    return found


def refuse_outside_folders(
    new: Set[Tuple[str, str]],
    out_path: str,
    projection: Mapping[str, str],
    *,
    expose_id: str,
    masked: Set[str],
) -> None:
    """Fail the stream that wrote folders the projection never reaches (``new``): the source
    changed between the check of its rows and the write.

    Raises:
        UnreachablePartitionError: ``new`` is not empty.
    """
    if not new:
        return
    problems: List[str] = []
    for key in sorted({key for key, _value in new}):
        outside = [value for k, value in new if k == key]
        values = "" if key.lower() in masked else f" (values: {_examples(outside)})"
        problems.append(
            f"key {key}: {len(outside)} folder(s) outside the declared projection{values}. "
            f"{way_out(expose_id, key, projection)}"
        )
    raise UnreachablePartitionError(
        "partitioned table: Athena's partition projection never reads these rows, and the "
        f"files are there, under {out_path}. Remove this run's files before running again: an "
        f"append would write the good rows twice. {' '.join(problems)}"
    )
