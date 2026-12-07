# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid test --results-alert``: one Databricks SQL alert per product and results table.

The alert (Alerts V2, ``/api/2.0/alerts``) counts the failed checks of the product's latest
run and emails ``metadata.owner.email`` when there is any. It is found by its display name,
``fluid <product id>: failed checks (<results table>)``, inside the folder the flag names, so every
run on any machine finds the same one and no state file is kept. One made by an earlier release
under the product's name alone is renamed in place and pointed at the results table, never
left beside a new one.

- Missing: the folder is made (``workspace/mkdirs``) and the alert created.
- Present with this definition: left alone.
- Present with another query, recipient, warehouse, evaluation, schedule or summary: the
  changed fields are replaced with ``PATCH`` and an ``update_mask``. An edit made in the
  workspace is replaced then.
- Present and paused: the definition is kept current, and it stays paused.
- Several in the folder: nothing is changed, because forge cannot tell which one is meant.

The alert has no ``run_as``, so it runs as the identity that runs ``fluid test``, and it inherits
the permissions of its folder: whoever may edit the folder may change what that identity's query
reads and whom it emails. So a folder every workspace user may edit or manage is refused, as a
Genie space's folder is (:mod:`fluid_build.iac.providers.databricks_folders`): ``/Workspace/Shared``
by its path before any test runs, and any other by its permissions, read before the alert is
created or changed (and when it is left alone).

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
from ._test_dashboard_databricks import _is_not_found, _Rest, is_workspace_path

ALERTS_PATH = "/api/2.0/alerts"
MKDIRS_PATH = "/api/2.0/workspace/mkdirs"
#: Alerts V2 lists at most this many to a page.
PAGE_SIZE = 100
#: Pages read while looking for the alert; past this the lookup is refused, not guessed.
MAX_LIST_PAGES = 50
#: The query's one column.
SOURCE_COLUMN = "failed"

_UPDATABLE = (
    "display_name",
    "query_text",
    "warehouse_id",
    "custom_summary",
    "evaluation",
    "schedule",
)

#: The refusal of a folder every workspace user may change, or one whose permissions are unknown.
UNSAFE_FOLDER = "test_results_alert_unsafe_folder"
_ONLY_THIS_IDENTITY = (
    "use a folder only the identity that runs fluid test can edit, such as "
    "/Workspace/Users/<ci identity>/fluid alerts"
)


def _status(message: str) -> None:
    sys.stderr.write(message + "\n")


def parse_alert_folder(value: Any) -> str:
    """The workspace folder of ``--results-alert /Folder``, without a trailing slash."""
    text = str(value or "").strip()
    if len(text) > 1 and text.endswith("/"):
        text = text[:-1]
    if not is_workspace_path(text, 1):
        raise CLIError(
            2,
            "test_results_alert_invalid",
            {
                "results_alert": str(value),
                "expected": "a workspace folder only trusted people can edit, such as "
                "/Workspace/Users/<ci identity>/fluid alerts",
            },
        )
    from fluid_build.iac.providers.databricks_folders import SHARED_FOLDER, in_shared

    if in_shared(_folder_key(text)):
        raise CLIError(
            2,
            UNSAFE_FOLDER,
            {
                "results_alert": text,
                "why": f"every workspace user holds CAN_MANAGE on /Workspace{SHARED_FOLDER} and "
                "every folder in it, and the alert runs as the identity that runs fluid test: "
                "any of them could change what its query reads and whom it emails",
                "fix": _ONLY_THIS_IDENTITY,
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


def display_name(product: str, table: Tuple[str, str, str]) -> str:
    """``fluid <product>: failed checks (<results table>)``, one alert per product and table."""
    from fluid_build.iac.providers import databricks_names as names

    return names.results_alert_name(product, names.Target(*table))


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
        "display_name": display_name(product, table),
        "parent_path": folder,
        "query_text": alert_query(table, product),
        "warehouse_id": warehouse,
        "custom_summary": (
            f"{product}: the latest fluid test run has failed checks " f"(see {'.'.join(table)})"
        ),
        **owner_alert.alert_settings(SOURCE_COLUMN, recipient),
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
    if current.get("display_name") != want["display_name"]:
        found.append(("name", "display_name"))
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


def _without_address(text: str, recipient: str) -> str:
    """``text`` with the owner's address replaced by the field's name: the address is theirs."""
    return re.sub(re.escape(recipient), "metadata.owner.email", text, flags=re.I)


def _safe_text(exc: BaseException, recipient: str) -> str:
    """``exc``'s text, scrubbed, without the owner's address (taken out before scrub, which cuts
    long text: a cut could leave part of the address)."""
    from fluid_build.providers.databricks.statements import scrub

    return scrub(_without_address(str(exc), recipient))


def nearest_existing_folder(api: "_Alerts", folder: str) -> Tuple[str, bool]:
    """The nearest folder that exists, as the workspace reads it: ``folder`` itself or the
    first of its parents the workspace has, up to the root. The flag is false when a read
    failed for another reason than a missing path: that path is returned, and the folder is
    made and checked as before."""
    from fluid_build.iac.providers import databricks_folders as folders

    key = _folder_key(folder)
    while True:
        try:
            api.do("GET", folders.WORKSPACE_STATUS_PATH, query={"path": key})
            return key, True
        except Exception as exc:  # noqa: BLE001 - classified below
            if not _is_not_found(exc):
                return key, False
            if key in ("/", ""):
                return "/", True
            key = key.rsplit("/", 1)[0] or "/"


def check_folder(
    api: "_Alerts",
    folder: str,
    recipient: str,
    existing: Optional[str] = None,
    inherited_from: Optional[str] = None,
) -> None:
    """Refuse ``folder`` when a group of every workspace user may edit or manage it, directly or
    inherited, or when its permissions do not say plainly whether one may: the alert inherits
    them and runs as this identity. Reading them is allowed to the folder's managers; a read
    that fails refuses too. ``existing`` names the alert already in the folder: the refusal
    says to move it to the trash, since it keeps running as this identity.

    ``inherited_from`` names the nearest existing parent of a folder not made yet: its
    permissions are read instead, and the refusal names both. This early check refuses only on
    what those permissions plainly say. A parent that is not a folder, or whose permissions
    cannot be read here or do not say plainly, passes: an identity that may create a folder
    need not manage its parent, and the check after the folder is made reads the new folder's
    own permissions before any alert is created."""
    from fluid_build.iac.providers import databricks_folders as folders

    bare = _folder_key(inherited_from) if inherited_from else _folder_key(folder)
    place = folder
    if inherited_from:
        prefix = "/Workspace" if folder.startswith("/Workspace") and bare != "/" else ""
        place = (prefix + bare) if bare != "/" else "/"

    def _unsafe(why: str, fix: str) -> CLIError:
        context: Dict[str, Any] = {
            "results_alert": folder,
            "why": _without_address(why, recipient),
            "fix": fix,
        }
        if existing:
            context["alert"] = existing
            context["fix"] = (
                f"{fix}; and move the alert already there ({existing}) to the trash: it still "
                "runs as this identity"
            )
        return CLIError(1, UNSAFE_FOLDER, context)

    inherit = f", which {folder} would inherit" if inherited_from else ""
    try:
        status = api.do("GET", folders.WORKSPACE_STATUS_PATH, query={"path": bare})
        object_id = status.get("object_id")
        kind = str(status.get("object_type") or "").upper()
        if kind != "DIRECTORY" or object_id is None or str(object_id) == "":
            if inherited_from:
                return
            what = f"is a {kind.lower()}" if kind and kind != "DIRECTORY" else "has no object id"
            raise _unsafe(
                f"the workspace says {place} {what}, so its permissions cannot be read",
                "check that the path names a workspace folder",
            )
        acl = api.do("GET", folders.FOLDER_PERMISSIONS_PATH.format(quote(str(object_id), safe="")))
    except CLIError:
        raise
    except Exception as exc:  # noqa: BLE001 - a failed read refuses, with what to do
        if inherited_from:
            return
        raise _unsafe(
            f"could not read who may change the folder: {type(exc).__name__}: "
            f"{_safe_text(exc, recipient)}",
            "give this identity CAN_MANAGE on the folder, or " + _ONLY_THIS_IDENTITY,
        ) from None
    try:
        group, level = folders.all_users_level(acl)
    except folders.UnclearPermissions as exc:
        if inherited_from:
            return
        raise _unsafe(
            f"the permissions on {place} {exc}, so whether every workspace user can edit it "
            "is unknown",
            f"check the permissions on {place}, or " + _ONLY_THIS_IDENTITY,
        ) from None
    if level in folders.EDIT_LEVELS:
        error = _unsafe(
            f"every workspace user holds {level} on {place} (the {group} group){inherit}, and the "
            "alert runs as the identity that runs fluid test: any of them could change what "
            "its query reads and whom it emails",
            f"take CAN_EDIT and CAN_MANAGE on {'the folder' if place == folder else place} "
            f"away from {group}, or " + _ONLY_THIS_IDENTITY,
        )
        error.context.update(group=group, level=level)
        raise error
    if level:
        _status(
            f"Note: every workspace user holds {level} on {place} (the {group} group): they can "
            "see the alert, not change it"
        )


class _Alerts(_Rest):
    """The alert's calls: ``do``, and the lookup of every alert of one name in a folder."""

    def matches(self, folder: str, *names: str) -> List[Dict[str, Any]]:
        """Every live alert of one of these names in ``folder``, in full."""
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
                if not isinstance(entry, dict) or entry.get("display_name") not in names:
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
                "results_alert": f"{folder}/{names[0]}",
                "why": "the workspace has more alerts than forge reads, so it cannot tell "
                "whether this one exists",
            },
        )


def _sides(
    listed: List[Dict[str, Any]], name: str, earlier: str
) -> Tuple[List[Dict[str, Any]], bool, int]:
    """``(the alerts to work on, whether they are adopted, how many earlier ones are left)``.

    An alert an earlier release made under the product's name alone, in the same folder, is
    adopted when none has the current name: it is renamed and pointed at this results table, so
    no second alert is left emailing beside it. It is kept in no state, so nothing else would
    find it. When both exist the earlier one is only named, to be moved to the trash."""
    found = [a for a in listed if a.get("display_name") == name]
    made_before = [a for a in listed if a.get("display_name") == earlier]
    if not found and made_before:
        return made_before, True, 0
    return found, False, len(made_before) if found else 0


def _replace_existing(
    api: "_Alerts", current: Mapping[str, Any], want: Mapping[str, Any]
) -> Tuple[str, str, str]:
    """Bring the alert that is there to ``want``: ``(action, note, its id)``."""
    alert_id = str(current.get("id") or "")
    changes = changed_fields(current, want)
    paused = str((current.get("schedule") or {}).get("pause_status") or "").upper() == "PAUSED"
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
    return action, note, alert_id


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
    from fluid_build.iac.providers import databricks_names as names

    name = display_name(product, table)
    earlier = names.earlier_results_alert_name(product)
    where = f"{folder}/{name}"
    try:
        client = (client_factory or default_client)()
        warehouse = warehouse_id or warehouse_id_from_env()
        want = alert_body(table, product, recipient, warehouse, folder)
        api = _Alerts(client)
        found, adopted, stray = _sides(api.matches(folder, name, earlier), name, earlier)
        # An alert that is there answers to the name it holds: the earlier one, when it is adopted.
        held = f"{folder}/{found[0].get('display_name') or name}" if found else where
        if len(found) > 1:
            raise CLIError(
                1,
                "test_results_alert_duplicate",
                {
                    "results_alert": held,
                    "alerts": len(found),
                    "fix": "move all but one of them to the trash in the workspace, then rerun",
                },
            )
        if not found:
            # A folder not made yet inherits its nearest parent's permissions: refuse before
            # anything is created when they plainly let every workspace user edit it. A parent
            # this identity cannot read is left to the check after the folder is made.
            nearest, readable = nearest_existing_folder(api, folder)
            if readable and nearest != _folder_key(folder):
                check_folder(api, folder, recipient, inherited_from=nearest)
            api.do("POST", MKDIRS_PATH, body={"path": _folder_key(folder)})
        check_folder(api, folder, recipient, existing=held if found else None)
        if not found:
            created = api.do("POST", ALERTS_PATH, body=want)
            alert_id = str(created.get("id") or "")
            action, note = "created", ""
        else:
            action, note, alert_id = _replace_existing(api, found[0], want)
            if adopted:
                note += f" (an earlier forge-cli made it as {earlier!r}: renamed in place)"
    except CLIError:
        raise
    except Exception as exc:  # noqa: BLE001 - every failure becomes one safe message
        # The owner's address is theirs: an error that quotes it says the field instead.
        context = {
            "results_alert": where,
            "error": f"{type(exc).__name__}: {_safe_text(exc, recipient)}",
        }
        if isinstance(exc, ImportError):
            from fluid_build.providers.databricks.statements import DATABRICKS_EXTRA_INSTALL

            context["fix"] = f"Install the Databricks extra: {DATABRICKS_EXTRA_INSTALL}"
        raise CLIError(1, "test_results_alert_failed", context) from None
    _status(f"Alert {action}: {where}{note}")
    if stray == 1:
        _status(
            f"Note: an alert named {earlier!r} is also in {folder}. An earlier forge-cli made it, "
            "and it keeps emailing the owner: if it is not another deployment's, move it to the "
            "trash in the workspace"
        )
    elif stray > 1:
        _status(
            f"Note: {stray} alerts named {earlier!r} are also in {folder}. An earlier forge-cli "
            "made them, and they keep emailing the owner: if they are not another deployment's, "
            "move them to the trash in the workspace"
        )
    return {"action": action, "alert_id": alert_id, "recipient": recipient}


__all__ = [
    "UNSAFE_FOLDER",
    "alert_body",
    "alert_query",
    "check_folder",
    "ensure_alert",
    "parse_alert_folder",
    "require_owner",
    "require_product_id",
]
