# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``binding.location.bucket`` holds a bucket's name, never its address.

Every reader puts a scheme in front of it and the path behind it: the Glue table, the buckets
and grants of the modules, a Snowflake external volume, an Iceberg sink's warehouse, a Spark
checkpoint and the files a build writes. ``s3://lake`` so became ``s3://s3://lake/...``, a place
that does not exist, and nothing said so. The readers are many, so none corrects the name: it
is refused once, with the name to write (:func:`bucket_addresses`). ``fluid validate`` reports
it, and ``fluid plan``, ``fluid apply`` and ``fluid generate iac`` stop.

The rule is one for every platform, so a contract keeps its answer when an overlay moves an
expose to another cloud. A few wrong spellings do lead to a place that exists: a slash that
Snowflake or BigQuery took along. The message then gives the address that keeps the table there.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterator, List, Mapping, Optional, Tuple

from ..util.env_templates import as_written, placeholder_names, render_text
from .provider_match import canonical_cloud

_S3 = ("s3", "s3a", "s3n")
#: The schemes that mean the store a platform's bucket is in. Another platform has no store of
#: its own, so no scheme is wrong there.
_SCHEMES = {
    "aws": _S3,
    "snowflake": _S3,
    "confluent": _S3,
    "gcp": ("gs", "gcs"),
    "azure": ("azure", "az", "abfs", "abfss", "wasb", "wasbs"),
}

#: Any placeholder: what stands in one is not judged.
_TEMPLATE_RE = re.compile(r"\{\{.*?\}\}")
#: No store's bucket name has one of these.
_NOT_IN_A_NAME_RE = re.compile(r"[/\\:]")
_SCHEME_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*)://")
_ARN_RE = re.compile(r"arn:[\w-]+:s3:::", re.ASCII)
_PLACEHOLDER = r"\{\{\s*env\.[^\s{}]+\s*\}\}"
#: What a message may repeat: a name and a folder. Anything else can hold a key.
_NAME_AND_FOLDER_RE = re.compile(
    rf"(?P<name>(?:[\w.-]|{_PLACEHOLDER})+)(?:/+(?P<folder>(?:[\w./=-]|{_PLACEHOLDER})*))?",
    re.ASCII,
)
#: Azure's address names the container before the account.
_CONTAINER_RE = re.compile(r"(?P<name>[\w-]+)@[\w.-]+(?P<rest>/.*)?", re.ASCII)


@dataclass(frozen=True)
class BucketAddress:
    """One ``location.bucket`` that is no name: what is wrong, and what to write."""

    problem: str
    fix: str


def bucket_addresses(contract: Mapping[str, Any], *, fill_in: bool = True) -> List[BucketAddress]:
    """The exposes of ``contract`` whose bucket has a slash, a backslash, a colon or, written
    out, a space at an end.

    A ``{{ env.NAME }}`` is judged by its value where that is set, as the commands that deploy
    fill it in, and the value is not repeated, also when ``contract`` comes rendered.
    ``fill_in=False`` (``fluid validate``, which may run on another machine than the apply)
    reads only what the contract writes itself."""
    if fill_in:
        contract = as_written(contract)
    found = []
    for where, binding, written in _buckets(contract):
        if _is_address(written):
            found.append(_as_written(where, binding, written))
        elif fill_in and placeholder_names(written) and _is_address(render_text(written)):
            found.append(_from_a_variable(where, binding, written))
    return found


def _buckets(contract: Mapping[str, Any]) -> Iterator[Tuple[str, Mapping[str, Any], str]]:
    exposes = contract.get("exposes")
    for index, expose in enumerate(exposes if isinstance(exposes, list) else []):
        binding = expose.get("binding") if isinstance(expose, Mapping) else None
        if not isinstance(binding, Mapping):
            continue
        location = binding.get("location")
        bucket = location.get("bucket") if isinstance(location, Mapping) else None
        if isinstance(bucket, str) and bucket.strip():
            name = expose.get("exposeId") or expose.get("id") or index
            yield f"exposes[{name}].binding.location.bucket", binding, bucket


def _is_address(text: str) -> bool:
    if "{{" in text:
        text = _TEMPLATE_RE.sub("x", text).strip()  # a text with a placeholder is filled in so
    return bool(_NOT_IN_A_NAME_RE.search(text)) or text != text.strip()


def _as_written(where: str, binding: Mapping[str, Any], written: str) -> BucketAddress:
    text = written.strip()
    scheme = _SCHEME_RE.match(text)
    ours = _SCHEMES.get(canonical_cloud(binding.get("platform")) or _platform(binding))
    if scheme and ours and scheme[1].lower() not in ours:
        return BucketAddress(
            f"{where} is a {scheme[1].lower()}:// address, and forge reads the bucket of this "
            f"platform as {ours[0]}://",
            "Name a bucket of this platform. An Iceberg table whose files are in another store "
            "takes the whole address in location.warehouse",
        )
    start = scheme or _ARN_RE.match(text)
    text = text[start.end() :] if start else text
    container = _CONTAINER_RE.fullmatch(text)
    if container:
        text = container["name"] + (container["rest"] or "")
    match = _NAME_AND_FOLDER_RE.fullmatch(text)
    if match is None:
        return BucketAddress(
            f"{where} is an address, not the name of a bucket",
            "Write the name alone: no scheme, no slash, no account and no key",
        )
    fix = f"Write bucket: {_quoted(match['name'])}"
    folder = (match["folder"] or "").strip("/")
    if folder:
        fix += _with_folder(binding, folder)
    if container:
        fix += ". The storage account is the one of the Azure sign-in"
    if not start:
        fix += _to_stay(_address_today(binding, written))
    return BucketAddress(f"{where} is {written!r}, not the name of a bucket", fix)


def _from_a_variable(where: str, binding: Mapping[str, Any], written: str) -> BucketAddress:
    names = ", ".join(dict.fromkeys(placeholder_names(written)))
    stay = _to_stay("<its address of today>") if _address_today(binding, "x/") else ""
    return BucketAddress(
        f"{where} is not the name of a bucket once {names} is filled in: it has a scheme, a "
        "slash or a colon",
        f"Set {names} so that the name of the bucket is left, and put a folder at the start of "
        f"location.path{stay}",
    )


def _with_folder(binding: Mapping[str, Any], folder: str) -> str:
    """Where the folder goes. Without a ``path`` the Glue table is in ``<database>/<table>/``."""
    location = binding["location"]
    path = location.get("path")
    database, table = location.get("database"), location.get("table")
    if path is None and canonical_cloud(binding.get("platform")) == "aws" and database and table:
        return f" and location.path: {folder}/{database}/{table}/"
    return (
        f", and put the folder {folder}/ at the start of location.path, which holds the whole "
        "folder of the table"
    )


def _address_today(binding: Mapping[str, Any], bucket: str) -> Optional[str]:
    """The address a Snowflake volume or a BigQuery Iceberg table has with ``bucket`` as it is,
    or ``None`` where the corrected name leads to the same place or nothing exists."""
    from ..providers._iceberg_catalog import iceberg_storage_uri

    location = binding["location"]
    cloud = canonical_cloud(binding.get("platform"))
    form = str(binding.get("format") or "").strip().lower().replace("-", "_")
    if form not in ("iceberg", "iceberg_table") or "/" not in bucket:
        return None
    if "://" in str(location.get("warehouse") or ""):
        return None  # the bucket is not read
    if cloud == "gcp":
        return iceberg_storage_uri({"location": {**location, "bucket": bucket}}, scheme="gs")
    if cloud == "snowflake":
        path = str(location.get("path") or "").strip("/")
        return f"s3://{bucket}/{path}"
    return None


def _to_stay(address: Optional[str]) -> str:
    if not address:
        return ""
    return (
        ". To leave a table that exists where it is, also write location.warehouse: "
        f"{_quoted(address)}"
    )


def _platform(binding: Mapping[str, Any]) -> str:
    return str(binding.get("platform") or "").strip().lower()


def _quoted(text: str) -> str:
    return f'"{text}"' if "{{" in text else text
