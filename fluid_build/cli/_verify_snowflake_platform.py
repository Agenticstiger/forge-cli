# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid verify`` for what a Snowflake Iceberg expose is built on: is the table Iceberg at all.

A build can replace an Iceberg table with a plain one (dbt without a model catalog does), and a
plain table reads like any other in ``INFORMATION_SCHEMA``. ``SHOW ICEBERG TABLES`` lists only
Iceberg tables, so a row there is the proof, and its ``external_volume_name`` and
``catalog_name`` are compared with what the contract and ``fluid apply`` give
(:func:`fluid_build.iac.providers.snowflake_platform.iceberg_storage`).

The result is one ``iceberg`` dimension, merged as the governance dimensions are
(:func:`merge_into`). ``base_location`` is reported and never judged: dbt and the module do
not write the same one.

A plain table whose quality rules the module attaches as data metric functions
(``snowflake_quality.py``) gets a ``data_metric_functions`` dimension: each association the
contract asks for is read from ``DATA_METRIC_FUNCTION_REFERENCES`` (a build that creates the
table again drops them), and ``SYSTEM$EVALUATE_DATA_QUALITY_EXPECTATIONS`` says which
expectations the data violates now, a warning.

An expose that declares ``binding.location.region`` also gets a ``region`` dimension: the
account's ``CURRENT_REGION()`` against the declared region, matched as the module's plan-time
check matches it (:func:`fluid_build.iac.providers.snowflake_region.account_region_ids`), so a
product moved to an account in another region is reported.

An expose that declares ``binding.properties.data_retention_time_in_days`` gets a
``time_travel`` dimension: the ``retention_time`` ``SHOW TABLES`` gives the table against the
declared days (``iac/providers/snowflake_retention.py``). A build that recreated the table
resets it, and a transient table keeps one day at most, so both are reported.

An expose that says ``lifecycle.expire: true`` gets a ``storage_lifecycle`` dimension: the storage
lifecycle policy ``POLICY_REFERENCES`` lists on the table (its name and column) and its body from
``DESCRIBE``, against the policy the module derives (``iac/providers/snowflake_lifecycle.py``). A
build that creates the table again drops it until the apply after the build attaches it.
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

LOG = logging.getLogger("fluid.cli.verify.snowflake_platform")

Query = Callable[..., Any]

#: The dimensions this module adds.
ICEBERG_DIMENSION = "iceberg"
REGION_DIMENSION = "region"
QUALITY_DIMENSION = "data_metric_functions"
TIME_TRAVEL_DIMENSION = "time_travel"
STORAGE_LIFECYCLE_DIMENSION = "storage_lifecycle"


def _like_pattern(table: str) -> str:
    """``table`` as a ``LIKE`` pattern for itself: ``_`` and ``%`` are wildcards there, so
    each is escaped (the identifier check leaves only ``_``). The row is also matched by
    name, as ``LIKE`` is case-insensitive and an escape is easy to get wrong."""
    return table.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _show_rows(
    query: Query, objects: str, columns: Tuple[str, ...], database: str, schema: str, table: str
) -> List[Mapping[str, Any]]:
    """The row of ``table`` in ``SHOW <objects>`` of its schema, as a dict of ``columns``
    (``name`` first).

    The columns are read by name through ``RESULT_SCAN`` of the SHOW, as a position in a SHOW
    result is not a contract.
    """
    from fluid_build.providers._sql_safety import quote_string_literal, validate_ident

    scope = f'"{validate_ident(database)}"."{validate_ident(schema)}"'
    validate_ident(table)
    query(f"SHOW {objects} LIKE {quote_string_literal(_like_pattern(table))} IN SCHEMA {scope}")
    selected = ", ".join(f'"{column}"' for column in columns)
    rows = query(
        f'SELECT {selected} FROM TABLE(RESULT_SCAN(LAST_QUERY_ID())) WHERE "name" = %s',
        [table],
    )
    found = [dict(zip(columns, tuple(r), strict=False)) for r in rows or []]
    return [r for r in found if str(r["name"]) == table]


def _iceberg_rows(query: Query, database: str, schema: str, table: str) -> List[Mapping[str, Any]]:
    """The ``SHOW ICEBERG TABLES`` row of ``table``: ``name``, ``external_volume_name``,
    ``catalog_name`` and ``base_location``, as dicts."""
    columns = ("name", "external_volume_name", "catalog_name", "base_location")
    return _show_rows(query, "ICEBERG TABLES", columns, database, schema, table)


def iceberg_dimension(
    query: Query,
    expose: Mapping[str, Any],
    contract: Mapping[str, Any],
    database: str,
    schema: str,
    table: str,
) -> Optional[Dict[str, Any]]:
    """The ``iceberg`` dimension of a Snowflake Iceberg expose, or ``None`` for any other."""
    from fluid_build.iac.providers.snowflake_platform import (
        SNOWFLAKE_CATALOG,
        iceberg_storage,
        is_snowflake_cataloged,
        is_snowflake_iceberg,
    )

    binding = expose.get("binding")
    if not isinstance(binding, Mapping) or not is_snowflake_iceberg(binding):
        return None
    try:
        rows = _iceberg_rows(query, database, schema, table)
    except Exception as exc:  # noqa: BLE001 - the refusal is the result, its text is not shown
        return {
            "status": "error",
            "message": f"could not read whether {table} is an Iceberg table{_error_number(exc)}",
        }
    if not rows:
        return {
            "status": "fail",
            "message": f"{table} is not an Iceberg table",
            "fix": "Run fluid apply, and build the table with a dbt model that names its catalog",
        }
    row = rows[0]
    dimension: Dict[str, Any] = {
        "status": "pass",
        "message": f"{table} is an Iceberg table",
        "base_location": row["base_location"],
    }
    if not is_snowflake_cataloged(binding):
        return dimension

    problems: List[str] = []
    storage = iceberg_storage(contract, binding)
    expected_volume = storage.volume.upper() if storage else None
    actual_volume = str(row["external_volume_name"] or "").upper()
    if expected_volume is not None:
        dimension["expected_external_volume"] = expected_volume
        dimension["actual_external_volume"] = actual_volume
        if actual_volume != expected_volume:
            problems.append(
                f"external volume is {actual_volume or 'none'}, the contract expects "
                f"{expected_volume}"
            )
    actual_catalog = str(row["catalog_name"] or "").upper()
    dimension["expected_catalog"] = SNOWFLAKE_CATALOG
    dimension["actual_catalog"] = actual_catalog
    if actual_catalog != SNOWFLAKE_CATALOG:
        problems.append(f"catalog is {actual_catalog or 'none'}, expected {SNOWFLAKE_CATALOG}")
    if problems:
        dimension.update(
            status="fail",
            message=f"{table} is an Iceberg table, but its " + "; its ".join(problems),
            fix="Run fluid apply, then rebuild the table",
        )
    return dimension


def _days(count: int) -> str:
    return f"{count} day" if count == 1 else f"{count} days"


def time_travel_dimension(
    query: Query, expose: Mapping[str, Any], database: str, schema: str, table: str
) -> Optional[Dict[str, Any]]:
    """The ``time_travel`` dimension of a Snowflake expose that declares
    ``binding.properties.data_retention_time_in_days``, else ``None``.

    A declaration ``fluid validate`` refuses (no whole number of days from 0 to 90, or set on a
    table the module does not create) is an ``error`` dimension that names it, never a pass.
    """
    from fluid_build.iac.providers.snowflake_retention import PROPERTY, refusals

    binding = expose.get("binding")
    if not isinstance(binding, Mapping):
        return None
    properties = binding.get("properties")
    if not isinstance(properties, Mapping) or properties.get(PROPERTY) is None:
        return None
    expose_id = expose.get("exposeId") or expose.get("id")
    refused = refusals(f"exposes[{expose_id}]", binding, binding.get("format"))
    if refused:
        return {"status": "error", "message": refused[0][0]}
    declared = int(properties[PROPERTY])
    try:
        columns = ("name", "kind", "retention_time")
        rows = _show_rows(query, "TABLES", columns, database, schema, table)
    except Exception as exc:  # noqa: BLE001 - the refusal is the result, its text is not shown
        return {
            "status": "error",
            "message": f"could not read the Time Travel retention of {table}{_error_number(exc)}",
        }
    if not rows:
        return {"status": "error", "message": f"SHOW TABLES does not list {table}"}
    kind = str(rows[0]["kind"] or "").upper()
    try:
        actual = int(str(rows[0]["retention_time"]).strip())
    except ValueError:
        return {"status": "error", "message": f"SHOW TABLES gives no retention time for {table}"}
    dimension: Dict[str, Any] = {"expected": declared, "actual": actual, "kind": kind}
    if actual == declared:
        dimension.update(
            status="pass", message=f"{table} keeps {_days(actual)} of Time Travel history"
        )
    else:
        dimension.update(_retention_difference(table, declared, actual, kind))
    return dimension


def _retention_difference(table: str, declared: int, actual: int, kind: str) -> Dict[str, Any]:
    """What a failed ``time_travel`` dimension says: the two retentions, and the causes
    ``SHOW TABLES`` points at (a transient table, an account minimum)."""
    from fluid_build.iac.providers.snowflake_retention import PROPERTY

    why: List[str] = []
    fix = "Run fluid apply, which sets the declared retention again"
    if kind == "TRANSIENT" and declared > 1:
        why.append(
            f"it is a transient table, which keeps 1 day at most, so {_days(declared)} "
            "cannot hold"
        )
        fix = (
            "Add +transient: false to the dbt model that builds it (a project fluid generate "
            "transformation writes from now on has it), then run fluid apply --mode "
            "amend-and-build; or declare 1 or less"
        )
    if actual > declared:
        why.append(
            "an account minimum (MIN_DATA_RETENTION_TIME_IN_DAYS) above the declared value "
            "also raises it"
        )
    return {
        "status": "fail",
        "message": (
            f"{table} keeps {_days(actual)} of Time Travel history, the contract declares "
            f"{_days(declared)} (binding.properties.{PROPERTY})" + "".join(f"; {w}" for w in why)
        ),
        "fix": fix,
    }


def _error_number(exc: BaseException) -> str:
    errno = getattr(exc, "errno", None)
    return f" (Snowflake error {errno})" if isinstance(errno, int) and errno > 0 else ""


def region_dimension(query: Query, expose: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """The ``region`` dimension of a Snowflake expose that declares a region, else ``None``.

    An ``{{ env.NAME }}`` placeholder is filled in from the environment, as verify fills in
    the database, schema and table, except one whose name reads as a secret's. The dimension
    shows the region as the contract writes it; a value filled in only in its canonical
    spelling, when the region tables know it (``snowflake_region.shown_region``). A region that
    still cannot be compared (an unset variable, or text that is no region name) is an
    ``error`` dimension, never a silent skip.
    """
    import re

    from fluid_build.iac.providers.snowflake_region import (
        account_region_ids,
        has_template,
        names_a_secret,
        region_problem,
        shown_region,
    )
    from fluid_build.providers.snowflake.util.config import resolve_env_templates

    binding = expose.get("binding")
    location = binding.get("location") if isinstance(binding, Mapping) else None
    written = location.get("region") if isinstance(location, Mapping) else None
    if written is None or (isinstance(written, str) and not written.strip()):
        return None
    if names_a_secret(written):
        # Never filled in: the value would be shown as the expected region.
        return {
            "status": "error",
            "message": (
                f"binding.location.region is {written!r}, which names a variable that holds a "
                "secret"
            ),
        }
    declared = resolve_env_templates(written)
    if has_template(declared):
        return {
            "status": "error",
            "message": (
                f"binding.location.region is {written!r}, and a variable it names is not set"
            ),
        }
    problem = region_problem(declared)
    if problem is not None and has_template(written):
        # The filled-in value is not echoed: it comes from the environment.
        return {
            "status": "error",
            "message": (
                f"binding.location.region is {written!r}, which is no region name once its "
                "variables are filled in"
            ),
        }
    if problem is not None:
        return {"status": "error", "message": f"binding.location.region is {problem}"}
    declared = declared.strip()
    # Written text is shown as written; a value from the environment only as a known region.
    shown = written.strip()
    if has_template(written):
        shown = shown_region(declared) or shown
    pattern = account_region_ids(declared)
    try:
        rows = query("SELECT CURRENT_REGION()")
    except Exception as exc:  # noqa: BLE001 - the refusal is the result, its text is not shown
        return {
            "status": "error",
            "message": f"could not read the account's region{_error_number(exc)}",
        }
    actual = str(rows[0][0]) if rows and rows[0] and rows[0][0] is not None else ""
    dimension: Dict[str, Any] = {"expected": shown, "actual": actual}
    if actual and re.fullmatch(pattern, actual.upper().rsplit(".", 1)[-1]):
        dimension.update(status="pass", message=f"the account is in {actual}")
        return dimension
    dimension.update(
        status="fail",
        message=(
            f"the account is in {actual or 'a region it did not report'}, the contract "
            f"declares binding.location.region {shown}"
        ),
        fix=(
            f"Point the Snowflake settings at an account in {shown}, or correct "
            "binding.location.region"
        ),
    )
    return dimension


def _arguments(raw: Any) -> Tuple[Tuple[str, ...], str]:
    """``(columns, values)`` of a ``REF_ARGUMENTS`` or ``ARGUMENTS`` JSON list: the column names
    in order, and an ``ACCEPTED_VALUES`` lambda's body (``""`` for none)."""
    import json

    try:
        arguments = json.loads(str(raw or "[]"))
    except ValueError:
        arguments = []
    entries = (
        [a for a in arguments if isinstance(a, Mapping)] if isinstance(arguments, list) else []
    )
    columns = tuple(
        str(a.get("name")) for a in entries if str(a.get("domain") or "").upper() == "COLUMN"
    )
    values = next(
        (str(a.get("name")) for a in entries if str(a.get("domain") or "").upper() == "VALUES"),
        "",
    )
    return columns, values


#: An association as Snowflake lists it: the DMF and its columns.
_Key = Tuple[str, Tuple[str, ...]]


def _attached(rows: Any) -> Dict[_Key, Tuple[str, str]]:
    """Each association ``DATA_METRIC_FUNCTION_REFERENCES`` lists, to its ``SCHEDULE_STATUS``
    and its values (``ACCEPTED_VALUES``)."""
    found: Dict[_Key, Tuple[str, str]] = {}
    for row in rows or []:
        columns, values = _arguments(row[1])
        found[(str(row[0] or "").upper(), columns)] = (str(row[2] or "").upper(), values)
    return found


def _expectations(rows: Any) -> Dict[Tuple[str, Tuple[str, ...], str], Tuple[str, str]]:
    """Each expectation ``SYSTEM$EVALUATE_DATA_QUALITY_EXPECTATIONS`` evaluates now, by its DMF,
    columns and name, to its condition and whether the data violates it."""
    found: Dict[Tuple[str, Tuple[str, ...], str], Tuple[str, str]] = {}
    for row in rows or []:
        columns, _values = _arguments(row[3])
        key = (str(row[0] or "").upper(), columns, str(row[1] or ""))
        found[key] = (str(row[2] or ""), str(row[4] or "").upper())
    return found


def _association(function: str, columns: Tuple[str, ...]) -> str:
    from fluid_build.util.excerpt import printable

    return f"{function} on {', '.join(printable(c) for c in columns) or 'the table'}"


#: Why an association is missing, and how it comes back.
_MISSING_FIX = (
    "A build that creates the table again drops them, and fluid apply after the build puts "
    "them back. One dropped by hand comes back when the table is next created, or with tofu "
    "apply -replace on its snowflake_execute step"
)


def _differences(expected: Any, attached: Dict[_Key, Tuple[str, str]], evaluated: Any) -> List[str]:
    """What Snowflake holds that is not what the contract asks: another value list, or an
    expectation missing or with another condition. Snowflake's text is not shown."""
    found = _expectations(evaluated)
    out: List[str] = []
    for association in expected.associations:
        key = (association.function, association.columns)
        if association.function == "ACCEPTED_VALUES" and expected.values_uncertain:
            continue  # a rule left out may have been the list that was attached: present is all
        if attached[key][1] != association.values_text:
            out.append(f"{_association(*key)} checks other values")
        for expectation in association.expectations:
            held = found.get((*key, expectation.name))
            if held is None:
                out.append(f"{_association(*key)} has no expectation {expectation.name}")
            elif held[0] != expectation.condition:
                out.append(
                    f"{_association(*key)} holds expectation {expectation.name} with another "
                    f"condition than {expectation.condition}"
                )
    return out


def _judged(expected: Any, attached: Dict[_Key, Tuple[str, str]], evaluated: Any) -> Dict[str, Any]:
    """The dimension for the associations ``expected`` asks for, given what the table has."""
    from fluid_build.util.excerpt import printable

    wanted = [(a.function, a.columns) for a in expected.associations]
    missing = [w for w in wanted if w not in attached]
    dimension: Dict[str, Any] = {"expected": len(wanted), "attached": len(wanted) - len(missing)}
    if missing:
        dimension.update(
            status="fail",
            message=f"{len(missing)} of {len(wanted)} data metric function(s) the quality rules "
            f"ask for are not attached: {'; '.join(_association(*w) for w in missing)}",
            fix=_MISSING_FIX,
        )
        return dimension
    # Snowflake suspends an association it cannot run (SCHEDULE_STATUS SUSPENDED_...): it is
    # attached and checks nothing.
    suspended = [(w, attached[w][0]) for w in wanted if attached[w][0].startswith("SUSPENDED")]
    if suspended:
        dimension.update(
            status="fail",
            message=f"{len(suspended)} data metric function(s) are attached but suspended: "
            + "; ".join(f"{_association(*w)} ({printable(state)})" for w, state in suspended),
            fix="Grant the table's owner role EXECUTE DATA METRIC FUNCTION ON ACCOUNT, and "
            "check that the table exists and its owner can read it",
        )
        return dimension
    differ = _differences(expected, attached, evaluated)
    if differ:
        dimension.update(
            status="fail",
            message=f"{len(differ)} data metric function check(s) differ from the contract: "
            + "; ".join(differ),
            fix="Run fluid apply: a changed rule replaces its data metric function",
        )
        return dimension
    violated = sorted(
        f"{printable(name)} ({printable(function)})"
        for (function, _columns, name), (_condition, state) in _expectations(evaluated).items()
        if state == "TRUE"
    )
    if violated:
        dimension.update(
            status="warn",
            message=f"the table violates {len(violated)} expectation(s) now: {', '.join(violated)}",
            warnings=["fluid test names the rule and what it measured"],
            violated=violated,
        )
        return dimension
    dimension.update(
        status="pass",
        message=f"{len(wanted)} data metric function(s) attached as the contract asks, no "
        "expectation violated",
    )
    return dimension


def quality_dimension(
    query: Query,
    expose: Mapping[str, Any],
    database: str,
    schema: str,
    table: str,
    contract: Optional[Mapping[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """The ``data_metric_functions`` dimension of a table that gets them, else ``None``. With
    ``contract``, the rules of every expose of the table count, as the module attaches them."""
    from fluid_build.iac.providers.snowflake_quality import expected_quality
    from fluid_build.util.excerpt import printable

    expose, contract = _rendered(expose, contract)
    expected = expected_quality(expose, database, schema, table, contract)
    if expected is None:
        return None
    if not expected.associations:  # every rule names a variable not filled in here
        return _not_checked(
            {"status": "warn", "message": "the quality rules were not checked"}, expected
        )
    relation = expected.relation
    scope = '"' + database.replace('"', '""') + '"'
    try:
        references = query(
            f"SELECT METRIC_NAME, REF_ARGUMENTS, SCHEDULE_STATUS FROM TABLE({scope}."
            "INFORMATION_SCHEMA.DATA_METRIC_FUNCTION_REFERENCES(REF_ENTITY_NAME => %s, "
            "REF_ENTITY_DOMAIN => 'TABLE'))",
            [relation],
        )
        evaluated = query(
            "SELECT METRIC_NAME, EXPECTATION_NAME, EXPECTATION_EXPRESSION, ARGUMENTS, "
            "EXPECTATION_VIOLATED FROM TABLE(SYSTEM$EVALUATE_DATA_QUALITY_EXPECTATIONS("
            "REF_ENTITY_NAME => %s))",
            [relation],
        )
    except Exception as exc:  # noqa: BLE001 - the refusal is the result, its text is not shown
        # A warning, not an error: an error would hide what verify found of the table's own
        # columns, for every table with rules, when the session cannot read these.
        return {
            "status": "warn",
            "message": "could not read the data metric functions on "
            f"{printable(table)}{_error_number(exc)}, so they are not checked",
            "warnings": [
                "Run fluid verify as a role that owns the table, on an edition with data metric "
                "functions"
            ],
        }
    return _not_checked(_judged(expected, _attached(references), evaluated), expected)


def _not_checked(dimension: Dict[str, Any], expected: Any) -> Dict[str, Any]:
    """One warning per rule that names a variable not filled in here (its name, never a value):
    verify may run without a variable apply had, so the rule is not checked, and what apply
    attached for it fails nothing."""
    lines = [
        f"rule {rule_id} was not checked: "
        + ", ".join("{{ env.%s }}" % name for name in names)
        + " is not filled in here"
        for rule_id, names in expected.unfilled
    ]
    if not lines:
        return dimension
    dimension["warnings"] = list(dimension.get("warnings") or []) + lines
    dimension["not_checked"] = [rule_id for rule_id, _names in expected.unfilled]
    if dimension.get("status") == "pass":
        dimension["status"] = "warn"
        dimension["message"] = f"{dimension['message']}; {len(lines)} rule(s) not checked"
    return dimension


#: Where the filled-in exposes go, for the warning about a credential-shaped placeholder.
_RENDER_PURPOSE = (
    "fluid verify fills in the exposes to read which data metric functions fluid apply "
    "attached; nothing is written"
)


def _rendered(
    expose: Mapping[str, Any], contract: Optional[Mapping[str, Any]], *, always: bool = False
) -> Tuple[Mapping[str, Any], Optional[Mapping[str, Any]]]:
    """``expose`` and ``contract`` with ``{{ env.NAME }}`` filled in as ``fluid apply`` fills
    them in before it writes the module, so verify expects what apply attached: a variable that
    is not set stays as written, and a name that reads as a credential's is not filled in. An
    expose without quality rules is read as written unless ``always`` (the storage lifecycle
    policy is named from its table and period, which a placeholder can hold)."""
    from fluid_build.cli._common import resolve_env_templates_in_contract

    section = expose.get("contract")
    if not always and not (isinstance(section, Mapping) and section.get("dq")):
        return expose, contract  # no rules: nothing to fill in
    exposes = contract.get("exposes") if isinstance(contract, Mapping) else None
    try:
        # The exposes only: their rules and locations are what the check reads.
        rendered = resolve_env_templates_in_contract(
            {"expose": dict(expose), "exposes": list(exposes or [])},
            purpose=_RENDER_PURPOSE,
            unset="defer",
        )
    except Exception:  # noqa: BLE001 - read as written, as before
        return expose, contract
    if contract is None:
        return rendered["expose"], None
    return rendered["expose"], {**dict(contract), "exposes": rendered["exposes"]}


def _policy_identifier(row: Mapping[str, Any]) -> str:
    return ".".join(
        '"' + str(row[key]).replace('"', '""') + '"'
        for key in ("POLICY_DB", "POLICY_SCHEMA", "POLICY_NAME")
    )


def _blanks(text: Any) -> str:
    """A body with its runs of blanks as one space, as the provider writes it."""
    return " ".join(str(text or "").split())


_REFERENCE_COLUMNS = (
    "POLICY_DB",
    "POLICY_SCHEMA",
    "POLICY_NAME",
    "POLICY_KIND",
    "REF_ARG_COLUMN_NAMES",
    "POLICY_STATUS",
)


def _attached_lifecycle_policy(
    query: Query, database: str, schema: str, table: str
) -> Tuple[Optional[Dict[str, Any]], str]:
    """The storage lifecycle policy ``POLICY_REFERENCES`` lists on the table, as a dict of
    :data:`_REFERENCE_COLUMNS`, and its body from ``DESCRIBE`` (``""`` when none is attached)."""
    relation = ".".join('"' + part.replace('"', '""') + '"' for part in (database, schema, table))
    scope = '"' + database.replace('"', '""') + '"'
    references = query(
        f"SELECT {', '.join(_REFERENCE_COLUMNS)} FROM TABLE({scope}.INFORMATION_SCHEMA."
        "POLICY_REFERENCES(REF_ENTITY_NAME => %s, REF_ENTITY_DOMAIN => 'TABLE'))",
        [relation],
    )
    for row in references or []:
        found = dict(zip(_REFERENCE_COLUMNS, tuple(row), strict=False))
        if str(found["POLICY_KIND"]) == "STORAGE_LIFECYCLE_POLICY":
            # By name through RESULT_SCAN, as a position in a DESCRIBE result is not a contract.
            query(f"DESCRIBE STORAGE LIFECYCLE POLICY {_policy_identifier(found)}")
            described = query('SELECT "body" FROM TABLE(RESULT_SCAN(LAST_QUERY_ID()))')
            return found, _blanks(described[0][0]) if described else ""
    return None, ""


def _lifecycle_differences(expiry: Any, found: Mapping[str, Any], body: str) -> List[str]:
    """How the attached policy differs from the one the contract derives, in words."""
    from fluid_build.util.excerpt import printable

    problems: List[str] = []
    if str(found["POLICY_NAME"]) != expiry.policy_name:
        problems.append(
            f"the policy {printable(str(found['POLICY_NAME']))} is attached, not "
            f"{expiry.policy_name}"
        )
    columns = _json_columns(found.get("REF_ARG_COLUMN_NAMES"))
    if columns != [expiry.column]:
        read = ", ".join(printable(c) for c in columns) or "no column"
        problems.append(f"it reads {read}, not {expiry.column}")
    if body != expiry.body:
        shown = printable(body) if body else "unreadable"
        problems.append(f"its body is {shown}, not {expiry.body}")
    if str(found.get("POLICY_STATUS") or "ACTIVE") != "ACTIVE":
        problems.append(f"its status is {printable(str(found['POLICY_STATUS']))}")
    return problems


def storage_lifecycle_dimension(
    query: Query,
    expose: Mapping[str, Any],
    database: str,
    schema: str,
    table: str,
    contract: Optional[Mapping[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """The ``storage_lifecycle`` dimension of a Snowflake expose that says
    ``lifecycle.expire: true``, else ``None``: the policy ``POLICY_REFERENCES`` lists on the
    table against the one the contract derives (its name, its column and, from ``DESCRIBE``,
    its body). An expiry ``fluid validate`` refuses is an ``error`` dimension that names it."""
    from fluid_build.iac.providers import snowflake_lifecycle
    from fluid_build.util.excerpt import printable

    if not snowflake_lifecycle.expires(expose):
        return None
    expose, contract = _rendered(expose, contract, always=True)
    alone = {"exposes": [expose]}
    refused = snowflake_lifecycle.refusals(alone)
    expected = snowflake_lifecycle.expiries(alone)
    if refused or not expected:
        message = refused[0][0] if refused else "the expiry could not be read"
        return {"status": "error", "message": message}
    expiry = expected[0]
    shown = printable(table)
    try:
        found, body = _attached_lifecycle_policy(query, database, schema, table)
    except Exception as exc:  # noqa: BLE001 - the refusal is the result, its text is not shown
        return {
            "status": "error",
            "message": f"could not read the storage lifecycle policy of {shown}"
            f"{_error_number(exc)}",
        }
    dimension: Dict[str, Any] = {
        "expected": {"policy": expiry.policy_name, "column": expiry.column, "body": expiry.body}
    }
    if found is None:
        dimension.update(
            status="fail",
            message=f"no storage lifecycle policy is attached to {shown}, so no row older than "
            f"{_days(expiry.days)} is deleted (a build that creates the table again drops it)",
            fix=(
                "Run fluid apply, which attaches it again (with --allow-data-loss, unless the plan "
                "shows that the table was made again); POLICY_REFERENCES lists only the tables the "
                "role owns, so run fluid verify as the role that owns the table"
            ),
        )
        return dimension
    columns = _json_columns(found.get("REF_ARG_COLUMN_NAMES"))
    dimension["actual"] = {"policy": str(found["POLICY_NAME"]), "column": columns, "body": body}
    problems = _lifecycle_differences(expiry, found, body)
    if problems:
        dimension.update(
            status="fail",
            message=f"{shown}: " + "; ".join(problems),
            fix="Run fluid apply, which writes the policy the contract declares",
        )
    else:
        dimension.update(
            status="pass",
            message=f"{shown} deletes the rows whose {expiry.column} is older than "
            f"{_days(expiry.days)}",
        )
    return dimension


def _json_columns(value: Any) -> List[str]:
    """Column names Snowflake gives as a JSON list in text (``[ "DUE" ]``), as the
    ``REF_ARG_COLUMN_NAMES`` of a policy reference; none when there is no value."""
    import json

    try:
        parsed = json.loads(str(value)) if value is not None else []
    except ValueError:
        return [str(value)]
    return [str(c) for c in parsed] if isinstance(parsed, list) else [str(parsed)]


def for_expose(
    query: Query,
    expose: Optional[Mapping[str, Any]],
    contract: Optional[Mapping[str, Any]],
    database: str,
    schema: str,
    table: str,
) -> Dict[str, Dict[str, Any]]:
    """``{"iceberg": ...}`` for a Snowflake Iceberg expose, ``{"region": ...}`` for one that
    declares a region, ``{"data_metric_functions": ...}`` for a table that gets them,
    ``{"time_travel": ...}`` for one that declares a Time Travel retention,
    ``{"semantic_view": ...}`` for one whose semantics get a semantic view
    (``_verify_snowflake_semantics``) and ``{"storage_lifecycle": ...}`` for one that expires its
    rows; ``{}`` for any other expose, or when the caller gave none (it verifies the table's
    shape only)."""
    if not expose:
        return {}
    from fluid_build.cli._verify_snowflake_semantics import (
        SEMANTIC_VIEW_DIMENSION,
        semantic_view_dimension,
    )

    found = {
        ICEBERG_DIMENSION: iceberg_dimension(
            query, expose, contract or {}, database, schema, table
        ),
        REGION_DIMENSION: region_dimension(query, expose),
        QUALITY_DIMENSION: quality_dimension(query, expose, database, schema, table, contract),
        TIME_TRAVEL_DIMENSION: time_travel_dimension(query, expose, database, schema, table),
        SEMANTIC_VIEW_DIMENSION: semantic_view_dimension(
            query, expose, contract or {}, database, schema, table
        ),
        STORAGE_LIFECYCLE_DIMENSION: storage_lifecycle_dimension(
            query, expose, database, schema, table, contract
        ),
    }
    out: Dict[str, Dict[str, Any]] = {}
    for name, dimension in found.items():
        if dimension is None:
            continue
        LOG.info("verify_snowflake_platform dimension=%s status=%s", name, dimension["status"])
        out[name] = dimension
    return out


def merge_into(result: Dict[str, Any], dimensions: Mapping[str, Dict[str, Any]]) -> None:
    """Add ``dimensions`` to a verify ``result``: a failed one makes it a CRITICAL mismatch,
    and one that could not be read makes it an error, as a governance dimension does."""
    if not dimensions:
        return
    from fluid_build.cli._verify_dimensions import critical_severity

    result["dimensions"].update(dimensions)
    failed = [
        (str(d.get("message")), str(d.get("fix") or "Run fluid apply"))
        for d in dimensions.values()
        if d.get("status") == "fail"
    ]
    result["severity"] = critical_severity(result["severity"], failed)
    if failed:
        result["status"] = "mismatch"
    unchecked = [str(d.get("message")) for d in dimensions.values() if d.get("status") == "error"]
    if unchecked:
        result["status"] = "error"
        result["error"] = "; ".join(unchecked)


__all__ = [
    "ICEBERG_DIMENSION",
    "QUALITY_DIMENSION",
    "REGION_DIMENSION",
    "STORAGE_LIFECYCLE_DIMENSION",
    "TIME_TRAVEL_DIMENSION",
    "for_expose",
    "iceberg_dimension",
    "merge_into",
    "quality_dimension",
    "region_dimension",
    "storage_lifecycle_dimension",
    "time_travel_dimension",
]
