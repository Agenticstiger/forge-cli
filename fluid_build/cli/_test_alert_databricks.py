# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid test --results-alert``: one Databricks SQL alert per product over the results table.

The alert (Alerts V2, ``/api/2.0/alerts``) counts the failed checks of the product's latest
run and emails ``metadata.owner.email`` when there is any. It is found by its display name,
``fluid <product id>: failed checks``, inside the folder the flag names, so every run on any
machine finds the same one and no state file is kept.

- Missing: the folder is made (``workspace/mkdirs``) and the alert created.
- Present with this definition: left alone.
- Present with another query, recipient, warehouse, evaluation, schedule or summary: the
  changed fields are replaced with ``PATCH`` and an ``update_mask``. An edit made in the
  workspace is replaced then.
- Present and paused: the definition is kept current, and it stays paused.
- Several in the folder: nothing is changed, because forge cannot tell which one is meant.

The query selects a count and nothing else, so no value of the data leaves in an email. The
settings (hourly schedule, one email a day while checks keep failing, one on recovery) are
those of the owner alert ``fluid apply`` makes for data quality monitoring.
"""

from __future__ import annotations

import re
import sys
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple
from urllib.parse import quote

from ._common import CLIError
from ._test_dashboard_databricks import _is_not_found

ALERTS_PATH = "/api/2.0/alerts"
MKDIRS_PATH = "/api/2.0/workspace/mkdirs"
#: Alerts V2 lists at most this many to a page.
PAGE_SIZE = 100
#: Pages read while looking for the alert; past this the lookup is refused, not guessed.
MAX_LIST_PAGES = 50
#: The query's one column.
SOURCE_COLUMN = "failed"

_UPDATABLE = ("query_text", "warehouse_id", "custom_summary", "evaluation", "schedule")


def _status(message: str) -> None:
    sys.stderr.write(message + "\n")


def parse_alert_folder(value: Any) -> str:
    """The workspace folder of ``--results-alert /Folder``, without a trailing slash."""
    text = str(value or "").strip()
    if len(text) > 1 and text.endswith("/"):
        text = text[:-1]
    segments = text.split("/")
    problems = (
        not text.startswith("/")
        or len(segments) < 2
        or any(not s.strip() or s in (".", "..") for s in segments[1:])
        or any(ord(ch) < 32 or ch in "\\\x7f" for ch in text)
    )
    if problems:
        raise CLIError(
            2,
            "test_results_alert_invalid",
            {
                "results_alert": str(value),
                "expected": "a workspace folder only trusted people can edit, such as "
                "/Workspace/Users/<ci identity>/fluid alerts",
            },
        )
    return text


def require_owner(contract: Mapping[str, Any], folder: Any = None) -> str:
    """The address of ``metadata.owner.email``, or a refusal that says how to set it."""
    from fluid_build.iac.providers.databricks_alerts import owner_email

    address, problem = owner_email(contract)
    if address is None:
        raise CLIError(
            2,
            "test_results_alert_needs_owner",
            {
                "results_alert": str(folder) if folder else None,
                "why": problem or "metadata.owner.email is not set",
                "fix": "set metadata.owner.email to an address that is a user of this "
                "workspace, or drop --results-alert",
            },
        )
    return address


#: The schema's identifier: letters, digits, ``_``, ``.`` and ``-``, not ending in ``.`` or ``-``.
_PRODUCT_ID_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*[A-Za-z0-9_]|[A-Za-z0-9_]")


def require_product_id(contract: Mapping[str, Any], folder: Any = None) -> str:
    """The contract's ``id`` when it is a schema identifier, else a refusal.

    The id is in the alert's name and query; an id of another shape (a control character,
    ``${...}``) must not reach either, and an id-less product would share one alert."""
    raw = contract.get("id")
    if isinstance(raw, str) and _PRODUCT_ID_RE.fullmatch(raw):
        return raw
    context: Dict[str, Any] = {
        "results_alert": str(folder) if folder else None,
        "why": "the contract id is missing or is not letters, digits, '.', '_' and '-'",
        "fix": "give the contract an id of letters, digits, '.', '_' and '-', "
        "as fluid validate checks",
    }
    if isinstance(raw, str) and raw.isprintable() and len(raw) <= 100:
        context["id"] = raw
    raise CLIError(2, "test_results_alert_product_id", context)


def _after_results(check: Callable[..., str], contract: Mapping[str, Any], folder: Any) -> str:
    """``check`` as the write step runs it: the results are in, so a refusal exits 1, not 2."""
    try:
        return check(contract, folder)
    except CLIError as exc:
        raise CLIError(1, exc.event, exc.context) from None


def display_name(product: str) -> str:
    return f"fluid {product}: failed checks"


def alert_query(table: Tuple[str, str, str], product: str) -> str:
    """Failed checks of the product's latest run, counted; names and counts only."""
    from fluid_build.iac.providers.databricks_access import string_literal

    ref = ".".join(f"`{p}`" for p in table)
    literal = string_literal(product)
    return (
        f"SELECT count(*) AS {SOURCE_COLUMN} FROM {ref} "
        f"WHERE product_id = {literal} AND NOT passed "
        f"AND run_time = (SELECT MAX(run_time) FROM {ref} WHERE product_id = {literal})"
    )


def alert_body(
    table: Tuple[str, str, str], product: str, recipient: str, warehouse: str, folder: str
) -> Dict[str, Any]:
    """The create request: the alert's whole definition."""
    from fluid_build.iac.providers import databricks_alerts as owner_alert

    return {
        "display_name": display_name(product),
        "parent_path": folder,
        "query_text": alert_query(table, product),
        "warehouse_id": warehouse,
        "custom_summary": (
            f"{product}: the latest fluid test run has failed checks " f"(see {'.'.join(table)})"
        ),
        "evaluation": {
            "source": {"name": SOURCE_COLUMN},
            "comparison_operator": "GREATER_THAN",
            "threshold": {"value": {"double_value": 0}},
            # count(*) always returns a row; an empty result would be a broken query.
            "empty_result_state": "ERROR",
            "notification": {
                "subscriptions": [{"user_email": recipient}],
                "notify_on_ok": True,
                "retrigger_seconds": owner_alert.RETRIGGER_SECONDS,
            },
        },
        "schedule": {
            "quartz_cron_schedule": owner_alert.SCHEDULE,
            "timezone_id": "UTC",
            "pause_status": "UNPAUSED",
        },
    }


def _folder_key(path: Any) -> str:
    """A folder with ``/Workspace`` and a trailing slash taken off, so both spellings match."""
    text = str(path or "")
    if len(text) > 1:
        text = text.rstrip("/")
    if text == "/Workspace":
        return "/"
    if text.startswith("/Workspace/"):
        text = text[len("/Workspace") :]
    return text


def _evaluation_view(evaluation: Any) -> Dict[str, Any]:
    """The parts of an evaluation forge sets, without what the server adds (state, effective_*)."""
    ev = evaluation if isinstance(evaluation, Mapping) else {}
    note = ev.get("notification") if isinstance(ev.get("notification"), Mapping) else {}
    source = ev.get("source") if isinstance(ev.get("source"), Mapping) else {}
    return {
        "source": source.get("name"),
        "aggregation": source.get("aggregation"),
        "operator": ev.get("comparison_operator"),
        "threshold": ev.get("threshold"),
        "empty": ev.get("empty_result_state"),
        "notify_on_ok": bool(note.get("notify_on_ok")),
        "retrigger": int(note.get("retrigger_seconds") or 0),
    }


def _recipients(evaluation: Any) -> List[str]:
    ev = evaluation if isinstance(evaluation, Mapping) else {}
    note = ev.get("notification") if isinstance(ev.get("notification"), Mapping) else {}
    subs = note.get("subscriptions")
    found = []
    for sub in subs if isinstance(subs, list) else []:
        if isinstance(sub, Mapping):
            found.append(",".join(f"{k}={str(v).casefold()}" for k, v in sorted(sub.items())))
    return sorted(found)


def changed_fields(current: Mapping[str, Any], want: Mapping[str, Any]) -> List[Tuple[str, str]]:
    """``(word, top-level field)`` for each part of the stored alert that differs."""
    found: List[Tuple[str, str]] = []
    if _recipients(current.get("evaluation")) != _recipients(want["evaluation"]):
        found.append(("recipients", "evaluation"))
    if current.get("query_text") != want["query_text"]:
        found.append(("query", "query_text"))
    if current.get("warehouse_id") != want["warehouse_id"]:
        found.append(("warehouse", "warehouse_id"))
    if _evaluation_view(current.get("evaluation")) != _evaluation_view(want["evaluation"]):
        found.append(("evaluation", "evaluation"))
    stored = current.get("schedule") if isinstance(current.get("schedule"), Mapping) else {}
    if stored.get("quartz_cron_schedule") != want["schedule"]["quartz_cron_schedule"] or (
        stored.get("timezone_id") != want["schedule"]["timezone_id"]
    ):
        found.append(("schedule", "schedule"))
    if current.get("custom_summary") != want["custom_summary"]:
        found.append(("summary", "custom_summary"))
    return found


class _Alerts:
    """The few REST calls this needs, through the SDK's ``api_client.do``."""

    def __init__(self, client: Any) -> None:
        self._client = client

    def do(
        self,
        method: str,
        path: str,
        *,
        query: Optional[Mapping[str, Any]] = None,
        body: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        out = self._client.api_client.do(
            method, path, query=dict(query) if query else None, body=dict(body) if body else None
        )
        return out if isinstance(out, dict) else {}

    def matches(self, folder: str, name: str) -> List[Dict[str, Any]]:
        """Every live alert of this name in ``folder``, in full."""
        wanted = _folder_key(folder)
        found: List[Dict[str, Any]] = []
        token: Optional[str] = None
        seen = set()
        ids = set()
        for _ in range(MAX_LIST_PAGES):
            query: Dict[str, Any] = {"page_size": PAGE_SIZE}
            if token:
                query["page_token"] = token
            page = self.do("GET", ALERTS_PATH, query=query)
            for entry in page.get("alerts") or []:
                if not isinstance(entry, dict) or entry.get("display_name") != name:
                    continue
                if str(entry.get("lifecycle_state") or "").upper() == "DELETED":
                    continue
                alert_id = str(entry.get("id") or "")
                if alert_id in ids:
                    continue
                if "parent_path" not in entry or entry.get("parent_path") is None:
                    try:
                        entry = self.do("GET", f"{ALERTS_PATH}/{quote(alert_id, safe='')}")
                    except Exception as exc:  # noqa: BLE001
                        if _is_not_found(exc):
                            continue  # trashed or removed since the list was read
                        raise
                    if str(entry.get("lifecycle_state") or "").upper() == "DELETED":
                        continue  # trashed since the list was read
                if _folder_key(entry.get("parent_path")) == wanted:
                    ids.add(alert_id)
                    found.append(entry)
            token = page.get("next_page_token") or None
            if not token:
                return found
            if token in seen:
                break
            seen.add(token)
        raise CLIError(
            1,
            "test_results_alert_list_too_long",
            {
                "results_alert": f"{folder}/{name}",
                "why": "the workspace has more alerts than forge reads, so it cannot tell "
                "whether this one exists",
            },
        )


def ensure_alert(
    folder_value: str,
    table: Tuple[str, str, str],
    contract: Mapping[str, Any],
    *,
    product_id: Optional[str] = None,
    client_factory: Optional[Callable[[], Any]] = None,
    warehouse_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Create, update or leave the product's alert; return what happened.

    Raises :class:`CLIError` with what to do when the alert could not be made.
    """
    from fluid_build.providers.databricks.statements import (
        default_client,
        scrub,
        warehouse_id_from_env,
    )

    folder = parse_alert_folder(folder_value)
    recipient = _after_results(require_owner, contract, folder)
    product = _after_results(require_product_id, contract, folder)
    if product_id is not None and product_id != product:
        raise CLIError(
            1,
            "test_results_alert_product_id",
            {
                "results_alert": folder,
                "why": "the results rows carry another product id than the contract's",
            },
        )
    name = display_name(product)
    where = f"{folder}/{name}"
    try:
        client = (client_factory or default_client)()
        warehouse = warehouse_id or warehouse_id_from_env()
        want = alert_body(table, product, recipient, warehouse, folder)
        api = _Alerts(client)
        found = api.matches(folder, name)
        if len(found) > 1:
            raise CLIError(
                1,
                "test_results_alert_duplicate",
                {
                    "results_alert": where,
                    "alerts": len(found),
                    "fix": "move all but one of them to the trash in the workspace, then rerun",
                },
            )
        if not found:
            api.do("POST", MKDIRS_PATH, body={"path": folder})
            created = api.do("POST", ALERTS_PATH, body=want)
            alert_id = str(created.get("id") or "")
            action, note = "created", ""
        else:
            current = found[0]
            alert_id = str(current.get("id") or "")
            changes = changed_fields(current, want)
            paused = (
                str((current.get("schedule") or {}).get("pause_status") or "").upper() == "PAUSED"
            )
            action, note = "unchanged", ""
            if changes:
                body = {k: want[k] for k in _UPDATABLE}
                if paused:
                    body["schedule"] = {**want["schedule"], "pause_status": "PAUSED"}
                mask = ",".join(dict.fromkeys(field for _word, field in changes))
                api.do(
                    "PATCH",
                    f"{ALERTS_PATH}/{quote(alert_id, safe='')}",
                    query={"update_mask": mask},
                    body={k: body[k] for k in mask.split(",")},
                )
                action = "updated"
                words = ", ".join(word for word, _field in changes)
                note = f" (replaced: {words}; edits made in the workspace are replaced)"
            if paused:
                note += " (paused: resume it in the workspace to be emailed)"
    except CLIError:
        raise
    except Exception as exc:  # noqa: BLE001 - every failure becomes one safe message
        # The owner's address is theirs: an error that quotes it says the field instead.
        # Replaced before scrub, which cuts long text: a cut could leave part of it.
        text = scrub(re.sub(re.escape(recipient), "metadata.owner.email", str(exc), flags=re.I))
        context = {"results_alert": where, "error": f"{type(exc).__name__}: {text}"}
        if isinstance(exc, ImportError):
            from fluid_build.providers.databricks.statements import DATABRICKS_EXTRA_INSTALL

            context["fix"] = f"Install the Databricks extra: {DATABRICKS_EXTRA_INSTALL}"
        raise CLIError(1, "test_results_alert_failed", context) from None
    _status(f"Alert {action}: {where}{note}")
    return {"action": action, "alert_id": alert_id, "recipient": recipient}


__all__ = [
    "alert_body",
    "alert_query",
    "ensure_alert",
    "parse_alert_folder",
    "require_owner",
    "require_product_id",
]
