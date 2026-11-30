# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Turn verified members into the profiled and held-out tables, their schema and contract.

For each table the benchmark writes, into one directory: ``train.csv`` (the rows profiled),
``holdout.csv`` (the rows held out), each with an ``id`` key from 1; ``schema.json``, the
columns the scorer reads; and ``<table>.fluid.yaml``, a FLUID contract whose enums and ranges are
the manifest's declared domain. A category value is stripped, mapped by the column's ``values``
and the table's ``categoryValues``, then reduced to ``[A-Za-z0-9_-]`` so it can be a FLUID enum
level. A one-hot group becomes one category. A number must be an integer inside its declared
range. A row that breaks a rule is refused by its position and column, never by its values.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import random
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from benchmarks.realism.manifest import ColumnSpec, FileSpec, TableSpec

_INTEGER = re.compile(r"^[+-]?[0-9]+(\.0+)?$")
_UNSAFE = re.compile(r"[^A-Za-z0-9_-]")


class PrepareError(ValueError):
    """Rows the manifest's rules refuse."""


@dataclass(frozen=True)
class Prepared:
    table: str
    directory: Path
    train: Path
    holdout: Path
    schema: Path
    contract: Path
    rows: Dict[str, int]
    sha256: Dict[str, str]


def level_of(raw: str, column: ColumnSpec, table: TableSpec) -> str:
    """The FLUID-safe level of one raw category value."""
    text = raw.strip()
    if column.values and text in column.values:
        return column.values[text]
    if text in table.category_values:
        return table.category_values[text]
    return _UNSAFE.sub("_", text).strip("_") or "blank"


def parse(data: bytes, spec: FileSpec, where: str) -> Tuple[Optional[List[str]], List[List[str]]]:
    """The header (when the file has one) and the data rows, every cell as text."""
    if spec.format == "xls":
        return _parse_xls(data, spec, where)
    try:
        text = data.decode(spec.encoding)
    except UnicodeDecodeError:
        raise PrepareError(f"{where}: not {spec.encoding} text") from None
    lines = text.splitlines(keepends=True)[spec.skip_lines :]
    reader = csv.reader(lines, delimiter=spec.delimiter)
    rows = [row for row in reader if row and any(cell.strip() for cell in row)]
    header = [cell.strip() for cell in rows.pop(0)] if spec.header and rows else None
    width = len(header) if header is not None else (len(rows[0]) if rows else 0)
    for number, row in enumerate(rows, 1):
        if len(row) != width:
            raise PrepareError(f"{where}: data row {number} has {len(row)} fields, not {width}")
    return header, rows


def _parse_xls(data: bytes, spec: FileSpec, where: str) -> Tuple[List[str], List[List[str]]]:
    try:
        import xlrd
    except ImportError:
        raise PrepareError(f"{where}: reading .xls needs xlrd (pip install xlrd)") from None
    book = xlrd.open_workbook(file_contents=data, on_demand=True)
    try:
        sheet = book.sheet_by_index(spec.sheet)

        def text(cell: object) -> str:
            kind = cell.ctype  # type: ignore[attr-defined]
            value = cell.value  # type: ignore[attr-defined]
            if kind == xlrd.XL_CELL_NUMBER:
                number = float(value)
                return str(int(number)) if number.is_integer() else repr(number)
            if kind in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK):
                return ""
            return str(value)

        header = [text(cell).strip() for cell in sheet.row(spec.header_row)]
        rows = [
            [text(cell) for cell in sheet.row(r)] for r in range(spec.header_row + 1, sheet.nrows)
        ]
    finally:
        book.release_resources()
    rows = [row for row in rows if any(cell.strip() for cell in row)]
    for number, row in enumerate(rows, 1):
        if len(row) != len(header):
            raise PrepareError(
                f"{where}: data row {number} has {len(row)} fields, not {len(header)}"
            )
    return header, rows


def _position(source: object, header: Optional[Sequence[str]], width: int, where: str) -> int:
    if isinstance(source, int):
        if source >= width:
            raise PrepareError(f"{where}: field {source} is past the {width} fields")
        return source
    if header is None:
        raise PrepareError(f"{where}: a source by name needs a header")
    matches = [i for i, name in enumerate(header) if name == source]
    if len(matches) != 1:
        raise PrepareError(f"{where}: the header names {source!r} {len(matches)} times")
    return matches[0]


def _integer(text: str, where: str) -> int:
    value = text.strip()
    if not _INTEGER.match(value):
        raise PrepareError(f"{where}: not an integer")
    return int(float(value)) if "." in value else int(value)


def _rows(
    table: TableSpec, header: Optional[List[str]], raw: List[List[str]], where: str
) -> List[List[object]]:
    width = len(header) if header is not None else (len(raw[0]) if raw else 0)
    plans = []
    for column in table.columns:
        here = f"{where} column {column.name}"
        if column.one_hot:
            plans.append([_position(s, header, width, here) for s in column.one_hot])
        else:
            plans.append(_position(column.source, header, width, here))
    out: List[List[object]] = []
    for number, row in enumerate(raw, 1):
        cells: List[object] = []
        for column, plan in zip(table.columns, plans, strict=True):
            here = f"{where} row {number} column {column.name}"
            if column.one_hot:
                flags = [_integer(row[i], here) for i in plan]  # type: ignore[union-attr]
                if sorted(flags) != [0] * (len(flags) - 1) + [1]:
                    raise PrepareError(f"{here}: the one-hot group does not hold exactly one 1")
                assert column.levels is not None
                cells.append(column.levels[flags.index(1)])
            elif column.kind == "number":
                value = _integer(row[plan], here)  # type: ignore[index]
                low, high = column.range  # type: ignore[misc]
                if not low <= value <= high:
                    raise PrepareError(f"{here}: outside the declared range")
                cells.append(value)
            else:
                level = level_of(row[plan], column, table)  # type: ignore[index]
                if len(level) > 64:
                    raise PrepareError(f"{here}: a level longer than 64 characters")
                if column.levels is not None and level not in column.levels:
                    raise PrepareError(f"{here}: a level the manifest does not declare")
                cells.append(level)
        out.append(cells)
    return out


def split(
    table: TableSpec, members: Dict[str, bytes]
) -> Tuple[List[List[object]], List[List[object]]]:
    """The profiled and held-out rows, as the manifest's split defines them."""
    plan = table.split
    named = [plan["profile"], plan["holdout"]] if plan["kind"] == "files" else [plan["file"]]
    parsed = {}
    for key in named:
        if key not in members:
            raise PrepareError(f"{table.name}: the split names the file {key!r}, which is absent")
        header, raw = parse(members[key], table.files[key], f"{table.name}/files/{key}")
        parsed[key] = _rows(table, header, raw, f"{table.name}/files/{key}")
    if plan["kind"] == "files":
        train, holdout = parsed[plan["profile"]], parsed[plan["holdout"]]
    else:
        rows = parsed[plan["file"]]
        order = list(range(len(rows)))
        random.Random(plan["seed"]).shuffle(order)
        cut = int(len(rows) * plan["profileShare"])
        train = [rows[i] for i in sorted(order[:cut])]
        holdout = [rows[i] for i in sorted(order[cut:])]
    if not train or not holdout:
        raise PrepareError(f"{table.name}: the split leaves no profiled or no held-out row")
    return train, holdout


def _levels(table: TableSpec, rows: Sequence[Sequence[object]]) -> Dict[str, Tuple[str, ...]]:
    out = {}
    for j, column in enumerate(table.columns):
        if column.kind == "category":
            found = column.levels or tuple(sorted({str(row[j]) for row in rows}))
            out[column.name] = tuple(found)
    return out


def contract_text(table: TableSpec, levels: Dict[str, Tuple[str, ...]]) -> str:
    """A FLUID 0.7.7 contract for the prepared table: an ``id`` key, an enum per category, and
    an integer with its declared range per number."""
    lines = [
        'fluidVersion: "0.7.7"',
        "kind: DataProduct",
        f"id: bench.{table.name}",
        f"name: {table.name.replace('_', ' ').title()}",
        "metadata:",
        "  owner:",
        "    team: bench-team",
        "exposes:",
        f"  - exposeId: {table.name}",
        "    kind: table",
        "    binding:",
        "      platform: local",
        "      format: parquet",
        f"      location: {{ path: ./out/{table.name}.parquet }}",
        "    contract:",
        "      schema:",
        "        - { name: id, type: INT, required: true }",
    ]
    for column in table.columns:
        if column.kind == "category":
            enum = ",".join(f"'{level}'" for level in levels[column.name])
            lines.append(
                f'        - {{ name: {column.name}, type: "enum({enum})", required: true }}'
            )
        else:
            low, high = column.range  # type: ignore[misc]
            lines += [
                f"        - name: {column.name}",
                "          type: INT",
                "          required: true",
                "          validationRules:",
                f'            - {{ type: range, constraint: ">= {low} and <= {high}" }}',
            ]
    lines += [
        "    semantics:",
        "      entities:",
        f"        - {{ name: {table.name}, type: primary, expr: id }}",
    ]
    return "\n".join(lines) + "\n"


def _write_csv(path: Path, names: Sequence[str], rows: Sequence[Sequence[object]]) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["id", *names])
    for number, row in enumerate(rows, 1):
        writer.writerow([number, *row])
    data = buffer.getvalue().encode("utf-8")
    path.write_bytes(data)
    path.chmod(0o600)
    return hashlib.sha256(data).hexdigest()


def write(
    table: TableSpec, train: List[List[object]], holdout: List[List[object]], directory: Path
) -> Prepared:
    """Write the prepared files of ``table`` into ``directory``."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    names = [column.name for column in table.columns]
    levels = _levels(table, train + holdout)
    digests = {
        "train": _write_csv(directory / "train.csv", names, train),
        "holdout": _write_csv(directory / "holdout.csv", names, holdout),
    }
    schema = {
        "table": table.name,
        "key": "id",
        "target": table.target,
        "columns": [
            {"name": c.name, "kind": c.kind, **({"levels": list(levels[c.name])} if c.kind == "category" else {"range": list(c.range)})}  # type: ignore[arg-type]
            for c in table.columns
        ],
    }
    (directory / "schema.json").write_text(json.dumps(schema, indent=1) + "\n", encoding="utf-8")
    contract = directory / f"{table.name}.fluid.yaml"
    contract.write_text(contract_text(table, levels), encoding="utf-8")
    return Prepared(
        table=table.name,
        directory=directory,
        train=directory / "train.csv",
        holdout=directory / "holdout.csv",
        schema=directory / "schema.json",
        contract=contract,
        rows={"train": len(train), "holdout": len(holdout)},
        sha256=digests,
    )
