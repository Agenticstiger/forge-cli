# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""How FLUID says a table, a column type and a tag in OpenMetadata's words.

The rules are those of OpenMetadata's ``createTable.json`` and of the server's own checks
(``DatabaseUtil.validateColumns``, ``FullyQualifiedName.quoteName``) at 2.1.2.
"""

from __future__ import annotations

import html
import re
from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Set, Tuple
from urllib.parse import quote

from fluid_build.api.catalog_publication import AssetPayload, CatalogPublicationPayload

#: OpenMetadata's column types that a warehouse type name can be as it is. ``STRUCT`` is not
#: here: the server wants its child columns, which a published schema does not have.
_TYPES: FrozenSet[str] = frozenset(
    "NUMBER TINYINT SMALLINT INT BIGINT BYTEINT BYTES FLOAT DOUBLE DECIMAL NUMERIC TIMESTAMP "
    "TIMESTAMPZ TIME DATE DATETIME INTERVAL STRING MEDIUMTEXT TEXT CHAR LONG VARCHAR BOOLEAN "
    "BINARY VARBINARY ARRAY BLOB MAP GEOGRAPHY ENUM JSON UUID VARIANT GEOMETRY BYTEA SUPER XML "
    "INET CLOB".split()
)
_ALIASES: Mapping[str, str] = {
    "INTEGER": "INT",
    "INT2": "SMALLINT",
    "INT4": "INT",
    "INT8": "BIGINT",
    "INT32": "INT",
    "INT64": "BIGINT",
    "LONG": "BIGINT",
    "SHORT": "SMALLINT",
    "BYTE": "TINYINT",
    "FLOAT4": "FLOAT",
    "FLOAT8": "DOUBLE",
    "FLOAT32": "FLOAT",
    "FLOAT64": "DOUBLE",
    "REAL": "FLOAT",
    "DOUBLE PRECISION": "DOUBLE",
    "BIGNUMERIC": "NUMERIC",
    "BOOL": "BOOLEAN",
    "CHARACTER": "CHAR",
    "CHARACTER VARYING": "VARCHAR",
    "NVARCHAR": "VARCHAR",
    "JSONB": "JSON",
    "TIMESTAMP_NTZ": "TIMESTAMP",
    "TIMESTAMP_LTZ": "TIMESTAMPZ",
    "TIMESTAMP_TZ": "TIMESTAMPZ",
    "TIMESTAMPTZ": "TIMESTAMPZ",
    "TIMESTAMP WITH TIME ZONE": "TIMESTAMPZ",
    "TIMESTAMP WITHOUT TIME ZONE": "TIMESTAMP",
}
#: The types the server refuses without a length, and what one without a length is sent as.
_NEED_LENGTH: Mapping[str, str] = {
    "CHAR": "STRING",
    "VARCHAR": "STRING",
    "BINARY": "BYTES",
    "VARBINARY": "BYTES",
}
#: What makes two column types differ.
_TYPE_FIELDS = ("dataType", "arrayDataType", "dataLength", "precision", "scale")
_PRECISE = frozenset({"DECIMAL", "NUMERIC", "NUMBER"})
_PARAMETERS = re.compile(r"\(\s*(\d+)\s*(?:,\s*(\d+)\s*)?\)")
_ARRAY = re.compile(r"ARRAY\s*[<(]\s*(.+?)\s*[>)]\s*", re.DOTALL)


def _named(text: str) -> str:
    """The OpenMetadata type for a type name without its parameters, else ``UNKNOWN``."""
    name = " ".join(_PARAMETERS.sub(" ", text).split())
    name = _ALIASES.get(name, name)
    return name if name in _TYPES else "UNKNOWN"


def column_type(native: str) -> Dict[str, Any]:
    """The type fields of a column. ``dataTypeDisplay`` keeps the contract's own spelling."""
    text = (native or "string").strip()
    upper = text.upper()
    out: Dict[str, Any] = {"dataTypeDisplay": text}
    array = _ARRAY.fullmatch(upper)
    if array or upper == "ARRAY":
        element = _named(array.group(1)) if array else "UNKNOWN"
        return {**out, "dataType": "ARRAY", "arrayDataType": element}
    if upper.startswith("MAP"):
        return {**out, "dataType": "MAP"}
    data_type = _named(upper)
    parameters = _PARAMETERS.search(upper)
    if data_type in _NEED_LENGTH:
        if parameters is None:
            return {**out, "dataType": _NEED_LENGTH[data_type]}
        out["dataLength"] = int(parameters.group(1))
    elif data_type in _PRECISE and parameters:
        out["precision"] = int(parameters.group(1))
        out["scale"] = int(parameters.group(2) or 0)
    return {**out, "dataType": data_type}


def tag_label(fqn: str) -> Dict[str, str]:
    return {
        "tagFQN": fqn,
        "source": "Classification",
        "labelType": "Automated",
        "state": "Confirmed",
    }


def quoted_name(name: str) -> str:
    """One part of a fully qualified name: a name with a dot or a quote in it is quoted."""
    return '"' + name.replace('"', '""') + '"' if "." in name or '"' in name else name


def in_path(fqn: str) -> str:
    """A fully qualified name as one segment of a URL path."""
    return quote(fqn, safe="")


def name_parts(fqn: str) -> List[str]:
    """The names a fully qualified name is made of, without their quotes."""
    parts = re.findall(r'"(?:[^"]|"")*"|[^."]+', fqn)
    return [p[1:-1].replace('""', '"') if p.startswith('"') else p for p in parts]


_PART = r"""(?:"(?:[^"]|"")+"|[^."]+)"""
_DATABASE_SCHEMA = re.compile(rf"{_PART}\.{_PART}\.{_PART}")


def database_schema_problem(database_schema: Optional[str]) -> Optional[str]:
    """Why no table can go to ``database_schema``, or ``None``: the server knows a schema only
    by three names, its service, its database and its own."""
    if database_schema and _DATABASE_SCHEMA.fullmatch(database_schema):
        return None
    told = f"{database_schema!r} is not one" if database_schema else "none is named"
    return (
        f"OpenMetadata keeps a table in a database schema, and {told}. Set "
        "FLUID_CATALOG_OPENMETADATA_DATABASE_SCHEMA (or catalogs.openmetadata.database_schema) to "
        "its fully qualified name, service.database.schema: three names, one with a dot in it in "
        "double quotes. It has to exist in OpenMetadata. Nothing was sent."
    )


#: The platforms whose warehouse reads a name in any case as one name: Snowflake, Glue and Athena
#: and Redshift on AWS, Databricks, Postgres. Not BigQuery: ``orders`` and ``ORDERS`` are two there.
_FOLD_NAMES = frozenset({"snowflake", "aws", "databricks", "postgres", "pgvector"})


def spellings(name: str, platform: str) -> Tuple[str, ...]:
    """What OpenMetadata may have ingested the table ``name`` as, ``name`` itself first."""
    if platform.lower() not in _FOLD_NAMES:
        return (name,)
    return tuple(dict.fromkeys((name, name.upper(), name.lower())))


def _one_name(name: str, platform: str) -> str:
    """The same for every spelling of ``name`` the platform reads as one."""
    return name.casefold() if platform.lower() in _FOLD_NAMES else name


def physical_table(
    location: Mapping[str, Any], platform: str, fallback: str
) -> Tuple[str, Optional[str], Optional[str]]:
    """``(table, schema, database)`` as the binding names them, ``None`` for what it does not.

    A BigQuery dataset is the schema and its project the database. On AWS the Glue or Athena
    database is what OpenMetadata calls the schema. Without a table the name is ``fallback``, the
    exposeId.
    """
    database = location.get("database") or location.get("project") or location.get("catalog")
    schema = location.get("schema") or location.get("dataset") or location.get("namespace")
    if platform == "aws" and not schema:
        database, schema = None, location.get("glue_database") or location.get("database")
    table = location.get("table")
    if not isinstance(table, str) or not table:
        table = fallback
    elif "." in table:
        # ``schema.table`` or ``database.schema.table`` in one field.
        *before, table = table.split(".")
        schema = before[-1]
        database = before[-2] if len(before) > 1 else database
    return table, str(schema) if schema else None, str(database) if database else None


def additions(
    existing: Mapping[str, Any], body: Mapping[str, Any]
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """The JSON Patch (RFC 6902) that adds what ``body`` says to the table ``existing``, and what
    of the table is kept although the contract says something else.

    Nothing that is there is removed or written over, except forge's own custom properties:
    OpenMetadata's ingestion and the people who look after the table wrote the rest. (A ``PUT``
    would clear every field it does not repeat, and drop a column whose type differs.)
    """
    patch: List[Dict[str, Any]] = []
    kept: List[str] = []

    def add(path: str, value: Any) -> None:
        patch.append({"op": "add", "path": path, "value": value})

    def describe(there: Mapping[str, Any], ours: Mapping[str, Any], path: str, what: str) -> None:
        if not ours.get("description"):
            return
        if not there.get("description"):
            add(f"{path}/description", ours["description"])
        # The server escapes a description that holds a ``<``.
        elif html.unescape(there["description"]) != html.unescape(ours["description"]):
            kept.append(f"the description of {what}")

    def tag(there: Mapping[str, Any], ours: Mapping[str, Any], path: str, what: str) -> None:
        present = {str(label.get("tagFQN")) for label in there.get("tags") or []}
        missing = []
        for label in ours.get("tags") or []:
            fqn = label["tagFQN"]
            # Many classifications take one tag at a time (PII, Tier), and the server refuses
            # the whole patch over a second one.
            rival = next((t for t in present if t.split(".")[0] == fqn.split(".")[0]), None)
            if fqn in present:
                continue
            if rival:
                kept.append(f"the tag {rival} of {what} ({fqn} in the contract)")
            else:
                missing.append(label)
        if missing and there.get("tags") is None:
            add(f"{path}/tags", missing)
        else:
            for label in missing:
                add(f"{path}/tags/-", label)

    extension = existing.get("extension")
    if body.get("extension") and not extension:
        add("/extension", body["extension"])
    else:
        for name, value in (body.get("extension") or {}).items():
            if (extension or {}).get(name) != value:
                add(f"/extension/{name}", value)
    describe(existing, body, "", "the table")
    tag(existing, body, "", "the table")

    columns = list(enumerate(existing.get("columns") or []))
    matched: Set[int] = set()
    for column in body["columns"]:
        same = [(i, c) for i, c in columns if c.get("name") == column["name"]]
        found = same or [
            (i, c) for i, c in columns if str(c.get("name")).lower() == column["name"].lower()
        ]
        if not found:
            add("/columns/-", column)
            kept.append(f"no column {column['name']} until now: it is added from the contract")
            continue
        index, there = found[0]
        matched.add(index)
        what = f"column {there['name']}"
        before = len(patch)
        describe(there, column, f"/columns/{index}", what)
        tag(there, column, f"/columns/{index}", what)
        if len(patch) > before:
            # The patch names the column by its position: it fails if that has changed since.
            check = {"op": "test", "path": f"/columns/{index}/name", "value": there["name"]}
            patch.insert(before, check)
        if any(field in column and there.get(field) != column[field] for field in _TYPE_FIELDS):
            shown = there.get("dataTypeDisplay") or there.get("dataType")
            kept.append(
                f"the type of {what} ({shown} there, {column['dataTypeDisplay']} in the contract)"
            )
    more = [str(c.get("name")) for i, c in columns if i not in matched]
    if more:
        kept.append(f"columns the contract does not have ({', '.join(more)})")
    return patch, kept


#: The custom property that says which data product published a table.
PRODUCT_ID_PROPERTY = "fluid_product_id"
#: The custom property that names the data contract forge registered for a table. OpenMetadata
#: keeps one per table, and only this mark tells forge's from one a steward wrote.
CONTRACT_PROPERTY = "fluid_data_contract"

#: The custom properties :func:`custom_properties` can write.
FLUID_PROPERTIES = (
    PRODUCT_ID_PROPERTY,
    "fluid_layer",
    "fluid_product_type",
    "fluid_domain",
    "fluid_version",
    "odcs_contract",
    "fluid_contract",
    "odps_spec",
    CONTRACT_PROPERTY,
)


def wanted_tags(payload: CatalogPublicationPayload) -> Set[str]:
    columns = {column.name for asset in payload.assets for column in asset.schema}
    return set(payload.product.tags) | {
        f"PII.{label}"
        for column, labels in payload.classifications.items()
        if column in columns
        for label in labels
    }


def keep_known(body: Dict[str, Any], known: Set[str]) -> Set[str]:
    """Take the custom properties the server does not know out of ``body``; their names."""
    extension = body.pop("extension")
    kept = {key: value for key, value in extension.items() if key in known}
    if kept:
        body["extension"] = kept
    return extension.keys() - kept.keys()


def contract_mark(name: str, extension: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """The JSON Patch that writes :data:`CONTRACT_PROPERTY` on a table with ``extension``."""
    if extension:
        return [{"op": "add", "path": f"/extension/{CONTRACT_PROPERTY}", "value": name}]
    return [{"op": "add", "path": "/extension", "value": {CONTRACT_PROPERTY: name}}]


def product_of(table: Mapping[str, Any]) -> Optional[str]:
    return (table.get("extension") or {}).get(PRODUCT_ID_PROPERTY)


class Refused(Exception):
    """A publish that would change something that is not this product's."""


def tables_of(
    payload: CatalogPublicationPayload, database_schema: str
) -> Tuple[Dict[str, str], Dict[str, str]]:
    """``({exposeId: table}, {exposeId: why it is not published})``.

    Raises for a table the binding places in another schema: under the configured one it
    would be written to a table that is somebody else's.
    """
    here = name_parts(database_schema)
    targets: Dict[str, str] = {}
    skipped: Dict[str, str] = {}
    taken: Dict[str, str] = {}
    for asset in payload.assets:
        location = asset.location or {}
        if location.get("topic") or not asset.schema:
            skipped[asset.asset_id] = "it is no table with columns"
            continue
        table, schema, database = physical_table(location, asset.platform, asset.asset_id)
        # ``here`` is service, database, schema: the binding knows no service.
        named = [database, schema]
        if any(
            ours and _one_name(ours, asset.platform) != _one_name(theirs, asset.platform)
            for ours, theirs in zip(named, here[-2:], strict=False)
        ):
            place = ".".join(name for name in named if name)
            raise Refused(
                f"The expose {asset.asset_id} is in {place}, and "
                f"{database_schema} is where this publish writes. Publish it with "
                f"FLUID_CATALOG_OPENMETADATA_DATABASE_SCHEMA set to the entry of {place}. "
                "Nothing was sent."
            )
        first = taken.setdefault(_one_name(table, asset.platform), asset.asset_id)
        if first != asset.asset_id:
            skipped[asset.asset_id] = f"it is on the table of the expose {first}"
            continue
        targets[asset.asset_id] = table
    return targets, skipped


def custom_properties(payload: CatalogPublicationPayload, asset: AssetPayload) -> Dict[str, Any]:
    product = payload.product

    # ``extension`` holds the values of the custom properties of the
    # Table entity. We use it to carry every cross-backend
    # FLUID-native attachment so an analyst gets the same
    # ``fluid_layer`` / ``fluid_product_type`` / ``odcs_contract``
    # whether they're browsing DataHub, OpenMetadata, or Unity.
    extension: Dict[str, Any] = {PRODUCT_ID_PROPERTY: product.product_id}
    if product.layer:
        extension["fluid_layer"] = product.layer
    if product.product_type:
        extension["fluid_product_type"] = product.product_type
    if product.domain:
        extension["fluid_domain"] = product.domain
    if product.version:
        extension["fluid_version"] = product.version
    if asset.odcs_yaml:
        extension["odcs_contract"] = asset.odcs_yaml
    if payload.specs.fluid_yaml:
        extension["fluid_contract"] = payload.specs.fluid_yaml
    if payload.specs.odps_yaml:
        extension["odps_spec"] = payload.specs.odps_yaml

    return extension


def table_request(
    payload: CatalogPublicationPayload,
    asset: AssetPayload,
    name: str,
    database_schema: str,
    tags: Set[str],
) -> Dict[str, Any]:
    """The body of ``PUT /api/v1/tables`` (OpenMetadata's ``createTable.json``)."""
    columns: List[Dict[str, Any]] = []
    for c in asset.schema:
        labels = [f"PII.{label}" for label in payload.classifications.get(c.name) or ()]
        column = {
            "name": c.name,
            **column_type(c.native_type),
            "tags": [tag_label(label) for label in labels if label in tags],
        }
        if c.description:
            column["description"] = c.description
        columns.append(column)
    body: Dict[str, Any] = {
        "name": name,
        "databaseSchema": database_schema,
        "tags": [tag_label(tag) for tag in payload.product.tags if tag in tags],
        "columns": columns,
        "extension": custom_properties(payload, asset),
    }
    if payload.product.description:
        body["description"] = payload.product.description
    return body
