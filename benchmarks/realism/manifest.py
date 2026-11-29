# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Read and check a realism manifest: the tables a run fetches, verifies and prepares.

The format is ``manifest.schema.json`` beside this file (JSON Schema 2020-12). The development
manifest, ``datasets.json``, is committed. A sealed manifest lives outside every checkout and is
given by path; this module reads it like any other and never copies it.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple, Union

HERE = Path(__file__).resolve().parent
SCHEMA_PATH = HERE / "manifest.schema.json"
DEVELOPMENT = HERE / "datasets.json"
MAX_MANIFEST_BYTES = 1_000_000

Source = Union[int, str]


class ManifestError(ValueError):
    """A manifest this benchmark cannot use, with the place that is wrong."""


@dataclass(frozen=True)
class FileSpec:
    key: str
    path: Tuple[str, ...]
    sha256: str
    max_bytes: int
    format: str
    gunzipped_sha256: Optional[str] = None
    encoding: str = "utf-8"
    delimiter: str = ","
    header: bool = False
    skip_lines: int = 0
    sheet: int = 0
    header_row: int = 0


@dataclass(frozen=True)
class ColumnSpec:
    name: str
    kind: str
    source: Optional[Source]
    one_hot: Tuple[Source, ...] = ()
    levels: Optional[Tuple[str, ...]] = None
    values: Mapping[str, str] = None  # type: ignore[assignment]
    range: Optional[Tuple[int, int]] = None


@dataclass(frozen=True)
class TableSpec:
    name: str
    credit: Mapping[str, Any]
    url: str
    archive_sha256: str
    archive_max_bytes: int
    files: Mapping[str, FileSpec]
    split: Mapping[str, Any]
    category_values: Mapping[str, str]
    columns: Tuple[ColumnSpec, ...]
    target: str


@dataclass(frozen=True)
class Manifest:
    role: str
    tables: Tuple[TableSpec, ...]
    sha256: str

    def table(self, name: str) -> TableSpec:
        for each in self.tables:
            if each.name == name:
                return each
        raise ManifestError(f"the manifest has no table {name!r}")

    @property
    def sealed(self) -> bool:
        return self.role == "sealed"


def _validate_schema(doc: Any) -> None:
    import jsonschema

    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    validator = jsonschema.Draft202012Validator(schema)
    problems = sorted(validator.iter_errors(doc), key=lambda error: list(error.absolute_path))
    if problems:
        first = problems[0]
        where = "/".join(str(part) for part in first.absolute_path) or "(top)"
        raise ManifestError(f"manifest {where}: {first.message}")


def _column(raw: Mapping[str, Any], where: str) -> ColumnSpec:
    source = raw["source"]
    one_hot: Tuple[Source, ...] = ()
    if isinstance(source, dict):
        one_hot = tuple(source["oneHot"])
        source = None
    kind = raw["kind"]
    levels = tuple(raw["levels"]) if "levels" in raw else None
    values = dict(raw.get("values", {}))
    bounds = tuple(raw["range"]) if "range" in raw else None
    if kind == "number":
        if bounds is None:
            raise ManifestError(f"{where}: a number column needs its declared range")
        if bounds[0] > bounds[1]:
            raise ManifestError(f"{where}: the range runs backwards")
        if levels is not None or values or one_hot:
            raise ManifestError(f"{where}: a number column takes no levels, values or oneHot")
    else:
        if bounds is not None:
            raise ManifestError(f"{where}: a category column takes no range")
        if one_hot and (levels is None or len(levels) != len(one_hot)):
            raise ManifestError(f"{where}: a one-hot column needs one level per field")
        for raw_value, level in values.items():
            if levels is not None and level not in levels:
                raise ManifestError(f"{where}: values maps {raw_value!r} to an undeclared level")
    return ColumnSpec(raw["name"], kind, source, one_hot, levels, values, bounds)  # type: ignore[arg-type]


def _file(key: str, raw: Mapping[str, Any], where: str) -> FileSpec:
    if raw["format"] != "csv.gz" and "gunzippedSha256" in raw:
        raise ManifestError(f"{where}: gunzippedSha256 is for csv.gz only")
    if raw["format"] == "xls" and any(
        k in raw for k in ("delimiter", "header", "skipLines", "encoding")
    ):
        raise ManifestError(f"{where}: an xls file takes sheet and headerRow, not csv settings")
    if raw["format"] != "xls" and any(k in raw for k in ("sheet", "headerRow")):
        raise ManifestError(f"{where}: sheet and headerRow are for xls only")
    return FileSpec(
        key=key,
        path=tuple(raw["path"]),
        sha256=raw["sha256"],
        max_bytes=raw["maxBytes"],
        format=raw["format"],
        gunzipped_sha256=raw.get("gunzippedSha256"),
        encoding=raw.get("encoding", "utf-8"),
        delimiter=raw.get("delimiter", ","),
        header=bool(raw.get("header", raw["format"] == "xls")),
        skip_lines=raw.get("skipLines", 0),
        sheet=raw.get("sheet", 0),
        header_row=raw.get("headerRow", 0),
    )


def _table(raw: Mapping[str, Any]) -> TableSpec:
    name = raw["name"]
    files = {key: _file(key, spec, f"{name}/files/{key}") for key, spec in raw["files"].items()}
    split = dict(raw["split"])
    named = [split["profile"], split["holdout"]] if split["kind"] == "files" else [split["file"]]
    for key in named:
        if key not in files:
            raise ManifestError(f"{name}/split: no file {key!r}")
    if split["kind"] == "files" and split["profile"] == split["holdout"]:
        raise ManifestError(f"{name}/split: the profiled and held-out files are the same file")
    columns = tuple(_column(each, f"{name}/columns/{i}") for i, each in enumerate(raw["columns"]))
    names = [column.name for column in columns]
    if len(set(names)) != len(names):
        raise ManifestError(f"{name}/columns: a name repeats")
    if "id" in names:
        raise ManifestError(f"{name}/columns: 'id' is the row key the benchmark adds")
    target = [column for column in columns if column.name == raw["target"]]
    if not target or target[0].kind != "category":
        raise ManifestError(f"{name}/target: {raw['target']!r} is not a category column")
    by_name = [column.source for column in columns if isinstance(column.source, str)]
    by_name += [s for column in columns for s in column.one_hot if isinstance(s, str)]
    if by_name and not all(files[key].header for key in named):
        raise ManifestError(f"{name}/columns: a source by name needs a header in every file")
    return TableSpec(
        name=name,
        credit=dict(raw["credit"]),
        url=raw["archive"]["url"],
        archive_sha256=raw["archive"]["sha256"],
        archive_max_bytes=raw["archive"]["maxBytes"],
        files=files,
        split=split,
        category_values=dict(raw.get("categoryValues", {})),
        columns=columns,
        target=raw["target"],
    )


def load(path: Optional[Path] = None) -> Manifest:
    """The manifest at ``path`` (default: the committed development manifest), checked."""
    path = Path(path) if path is not None else DEVELOPMENT
    data = path.read_bytes()
    if len(data) > MAX_MANIFEST_BYTES:
        raise ManifestError(f"{path.name}: larger than {MAX_MANIFEST_BYTES} bytes")
    try:
        doc = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ManifestError(f"{path.name}: not JSON ({error})") from None
    _validate_schema(doc)
    tables = tuple(_table(each) for each in doc["tables"])
    names = [table.name for table in tables]
    if len(set(names)) != len(names):
        raise ManifestError("tables: a name repeats")
    return Manifest(doc["role"], tables, hashlib.sha256(data).hexdigest())


def describe(manifest: Manifest) -> List[Dict[str, Any]]:
    """What a results file records about each table: its name, digests and credit."""
    return [
        {
            "name": table.name,
            "archiveSha256": table.archive_sha256,
            "files": {key: spec.sha256 for key, spec in sorted(table.files.items())},
            "credit": dict(table.credit),
        }
        for table in manifest.tables
    ]
