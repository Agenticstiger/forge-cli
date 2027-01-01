# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""An alert that emails a product's owner when Databricks judges one of its tables unhealthy.

Databricks data quality monitoring (``databricks_quality.py``) writes its verdicts to
``system.data_quality_monitoring.table_results`` and the table's Quality indicator, and
notifies no one. So each expose that asks for monitoring, in a contract whose
``metadata.owner.email`` is set, gets one ``databricks_alert_v2`` (provider 1.78.0 and
later; the pin is 1.140.0): every hour it reads the table's latest verdict and emails the
owner when it is ``Unhealthy``, once a day while it stays so, and once more when it
recovers. No schema field is added.

* **What it watches.** The latest ``table_results`` row of the table (``ROW_NUMBER() OVER
  (PARTITION BY table_id ORDER BY event_time DESC)``, the docs' "current incidents"
  query). An expose that asks for freshness only watches ``freshness.status``, one that asks
  for completeness only ``completeness.status``, any other the table's ``status``. The
  query selects names and verdicts only, never the sample values the table also holds, so
  no data leaves in an email.
* **Who is told.** Only ``metadata.owner.email``, as its one user email recipient. An
  ``observability.onBreach[]`` entry is mapped when it emails that address (its severity
  goes into the alert's summary) and refused otherwise: another address, or a Slack,
  webhook, PagerDuty or custom channel, has no owner-approved way into the workspace from
  the contract. A notification destination is a workspace admin's object, so a URL or a
  key never comes from contract text. Nothing is dropped.
* **Who runs it.** The identity ``fluid apply`` runs as. ``table_results`` is readable by
  account admins only until they grant it, and forge-cli never grants on ``system``: the
  apply says which GRANT an admin runs, and ``fluid verify`` reports an alert that cannot
  evaluate.
* **Removing it** (the expose stops asking, or the owner email goes) deletes the alert
  definition, never data, so the data-loss gate does not count it
  (``RUN_DEFINITION_RESOURCE_TYPES``). The provider moves it to the trash, where Databricks
  keeps it 30 days.
* **An alert someone moved to the trash** in the workspace is still read as present by the
  provider, which cannot change or delete it there. Before each plan the apply reads the
  alerts in its state and drops a trashed one from the state (:func:`trashed_in_state`), so
  the plan creates it again; the trashed copy stays where it is.

Native data-quality-monitoring alert rules would serve better; the pinned provider has no
resource for them (``on_unhealthy_table`` arrives in 1.141.0, by user id, per schema).
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from ...util.binding_paths import ENV_PLACEHOLDER_RE
from ..base import UnsupportedBindingError
from . import databricks_names as names
from .databricks_access import string_literal
from .databricks_quality import monitoring_request

#: The provider resource.
RESOURCE_TYPE = "databricks_alert_v2"
#: Where Databricks data quality monitoring writes its verdicts.
RESULTS_TABLE = "system.data_quality_monitoring.table_results"
#: Every hour, on the hour (Quartz), in UTC.
SCHEDULE = "0 0 * * * ?"
#: While a table stays unhealthy, the owner is told again once a day.
RETRIGGER_SECONDS = 86400
#: The query's one column: how many of the table's latest verdicts are unhealthy.
SOURCE_COLUMN = "unhealthy"

#: An address: one ``@``, a dot in the domain, no whitespace or control character.
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+\Z")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_SEVERITY_ORDER = ("info", "warning", "critical")
#: The product in the summary :meth:`OwnerAlert.summary` writes; an id holds no blank.
_SUMMARY_RE = re.compile(r"\A(?:\[(?:info|warning|critical)\] )?(\S+) \S+: ")

#: Seconds each read of the trash check may take (connect and read, and no retry once it has
#: passed), so a workspace that does not answer holds the plan up by little.
TRASH_CHECK_TIMEOUT_S = 10.0
#: The state address the module gives an alert: the type and one name, no module or index.
_STATE_ADDRESS_RE = re.compile(rf"\A{RESOURCE_TYPE}\.[A-Za-z_][A-Za-z0-9_-]*\Z")
#: An alert id as the API gives one (a UUID). It goes into the URL path, so nothing else.
_ALERT_ID_RE = re.compile(r"\A[0-9A-Za-z][0-9A-Za-z-]{0,63}\Z")
#: How the workspace refuses a change or a delete of an alert in the trash (a live workspace's
#: texts: "Cannot move node '<name>-<time>.dbalert.json' (ID: <id>) because it is in trash
#: folder", "Alert <id> is already trashed"). Both name an alert, so a delete's diagnostic,
#: which carries no address, is recognised by its text alone.
_TRASHED_RE = re.compile(
    r"\.dbalert\.json'[^\n]{0,80}\bin trash folder|\bAlert [0-9A-Za-z-]+ is already trashed"
)
#: How a workspace refuses an alert whose name another live alert holds in the folder (a live
#: workspace's text: "A node of same type ALERT_V2 with name '<name>.dbalert.json' already exists
#: under parent <id>"). The name is a workspace object's, so this is not about the recipient.
_NAME_TAKEN_RE = re.compile(
    r"A node of same type ALERT_V2 with name '[^'\n]{0,400}\.dbalert\.json' already exists"
)


def _refusal(kind: str, message: str, *remediation: str) -> UnsupportedBindingError:
    return UnsupportedBindingError(f"databricks-alert-{kind}", message, tuple(remediation))


def owner_email(contract: Mapping[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    """``(address, None)`` when ``metadata.owner.email`` can receive mail, ``(None, why)``
    when it is set and cannot, ``(None, None)`` when it is not set."""
    metadata = contract.get("metadata")
    owner = metadata.get("owner") if isinstance(metadata, Mapping) else None
    raw = owner.get("email") if isinstance(owner, Mapping) else None
    if raw is None or raw == "":
        return None, None
    if not isinstance(raw, str):
        return None, f"metadata.owner.email is {type(raw).__name__}, not an address"
    if _CONTROL_RE.search(raw):
        return None, "metadata.owner.email holds a control character"
    if not _EMAIL_RE.match(raw):
        # The value is not echoed: it is the owner's, and verify passes refusals on.
        return None, "metadata.owner.email is not one address"
    return raw, None


def _templated(value: Any) -> bool:
    return isinstance(value, str) and ENV_PLACEHOLDER_RE.search(value) is not None


def owner_is_templated(contract: Mapping[str, Any]) -> bool:
    """Whether ``metadata.owner.email`` is written with an ``{{ env.X }}`` value, which
    ``fluid validate`` reads unrendered: the emit checks the rendered address."""
    metadata = contract.get("metadata")
    owner = metadata.get("owner") if isinstance(metadata, Mapping) else None
    return _templated(owner.get("email") if isinstance(owner, Mapping) else None)


def owner_email_refusal(problem: str) -> UnsupportedBindingError:
    return _refusal(
        "owner-email",
        f"{problem}. Databricks would send the owner's breach and job-failure email to it.",
        "Set metadata.owner.email to an address that is a user of this workspace "
        "(name@domain), or remove it.",
    )


@dataclass(frozen=True)
class OwnerAlert:
    """One expose's alert: the table it watches, the verdict column and the recipient."""

    product: str
    expose_id: str
    catalog: str
    schema: str
    table: str
    #: ``status``, ``freshness.status`` or ``completeness.status``.
    verdict: str
    recipient: str
    #: The highest ``onBreach`` severity mapped onto it, if any.
    severity: Optional[str] = None

    @property
    def full_name(self) -> str:
        return f"{self.catalog}.{self.schema}.{self.table}"

    @property
    def target(self) -> names.Target:
        return names.Target(self.catalog, self.schema, self.table)

    @property
    def display_name(self) -> str:
        """Unique per table (``databricks_names.alert_name``), so one product deployed to two
        schemas of a workspace gets two alerts; ``fluid verify`` finds the alert by it."""
        return names.alert_name(self.target)

    def query(self) -> str:
        """The latest verdict of the table, counted when unhealthy; names only."""
        return (
            f"SELECT count(*) AS {SOURCE_COLUMN} FROM (\n"
            f"  SELECT {self.verdict} AS verdict,\n"
            "    ROW_NUMBER() OVER (PARTITION BY table_id ORDER BY event_time DESC) AS latest\n"
            f"  FROM {RESULTS_TABLE}\n"
            f"  WHERE catalog_name = {string_literal(self.catalog)}"
            f" AND schema_name = {string_literal(self.schema)}"
            f" AND table_name = {string_literal(self.table)}\n"
            ") WHERE latest = 1 AND verdict = 'Unhealthy'"
        )

    def summary(self) -> str:
        label = f"[{self.severity}] " if self.severity else ""
        watched = {"status": "data quality"}.get(self.verdict, self.verdict.split(".")[0])
        return f"{label}{self.product} {self.expose_id}: {self.full_name} {watched} is unhealthy"

    def body(self, warehouse: str) -> Dict[str, Any]:
        return {
            "display_name": self.display_name,
            "query_text": self.query(),
            "warehouse_id": warehouse,
            "custom_summary": self.summary(),
            **alert_settings(SOURCE_COLUMN, self.recipient),
        }


def product_of(alert: Mapping[str, Any]) -> str:
    """The product an alert was made for, read from its summary (:meth:`OwnerAlert.summary`);
    ``""`` when that is another text. Its name says only the table, which two products can
    watch."""
    found = _SUMMARY_RE.match(str(alert.get("custom_summary") or ""))
    return found.group(1) if found else ""


def alert_settings(source: str, recipient: str) -> Dict[str, Any]:
    """The ``evaluation`` and ``schedule`` of an alert whose query counts into ``source``: it
    fires while the count is above 0, checked hourly (UTC), and emails ``recipient`` once a day
    while it fires and once when it clears. The same for the API and ``databricks_alert_v2``."""
    return {
        "evaluation": {
            "source": {"name": source},
            "comparison_operator": "GREATER_THAN",
            "threshold": {"value": {"double_value": 0}},
            # count(*) always returns a row; an empty result would be a broken query.
            "empty_result_state": "ERROR",
            "notification": {
                "subscriptions": [{"user_email": recipient}],
                "notify_on_ok": True,
                "retrigger_seconds": RETRIGGER_SECONDS,
            },
        },
        "schedule": {
            "quartz_cron_schedule": SCHEDULE,
            "timezone_id": "UTC",
            "pause_status": "UNPAUSED",
        },
    }


def _verdict(asks: Sequence[str]) -> str:
    freshness = any("freshness" in ask for ask in asks)
    completeness = any("completeness" in ask for ask in asks)
    if any("anomaly_detection" in ask for ask in asks) or freshness == completeness:
        return "status"
    return "freshness.status" if freshness else "completeness.status"


def _on_breach(exposure: Mapping[str, Any]) -> List[Any]:
    observability = exposure.get("observability")
    entries = observability.get("onBreach") if isinstance(observability, Mapping) else None
    return list(entries) if isinstance(entries, list) else []


def plan_alerts(
    contract: Mapping[str, Any],
    product: str,
    tables: Sequence[Any],
    refusals: List[UnsupportedBindingError],
    warnings: List[str],
    *,
    validating: bool = False,
) -> List[OwnerAlert]:
    """One alert per monitored table (:func:`~.databricks_quality.monitoring_request`) of a
    contract whose owner email is set; a refusal per ``onBreach`` entry it cannot map.

    While ``validating``, an owner address or breach target written with an ``{{ env.X }}``
    value is not compared: ``fluid validate`` reads it unrendered, and the emit compares the
    rendered values."""
    owner, problem = owner_email(contract)
    owner_templated = validating and owner_is_templated(contract)
    alerts: List[OwnerAlert] = []
    for table in tables:
        asks = monitoring_request(table.exposure)
        if asks and owner is not None and _CONTROL_RE.search(f"{product}{table.expose_id}"):
            # The summary becomes the email's subject and first line.
            refusals.append(
                _refusal(
                    "name",
                    f"{table.where}: the product id or exposeId holds a control character, "
                    "which would reach the email's subject.",
                    "Use letters, digits, '.', '_' and '-' in id and exposeId, as fluid "
                    "validate checks.",
                )
            )
            continue
        severities: List[str] = []
        for index, entry in enumerate(_on_breach(table.exposure)):
            at = f"{table.where} observability.onBreach[{index}]"
            kind = (
                str(entry.get("type") or "").strip().lower() if isinstance(entry, Mapping) else ""
            )
            target = str(entry.get("target") or "") if isinstance(entry, Mapping) else ""
            if kind != "email":
                refusals.append(
                    _refusal(
                        "recipient",
                        f"{at} is a {kind or 'malformed'} alert. On Databricks the owner is "
                        "emailed (metadata.owner.email); a channel such as Slack, a webhook or "
                        "PagerDuty would need a notification destination a workspace admin "
                        "creates, which the contract cannot name.",
                        "Remove the entry; the owner alert needs no onBreach entry.",
                    )
                )
            elif not (owner_templated or (validating and _templated(target))) and (
                owner is None or target.strip().casefold() != owner.casefold()
            ):
                refusals.append(
                    _refusal(
                        "recipient",
                        f"{at} emails an address that is not metadata.owner.email. On "
                        "Databricks a breach alert goes to the product's owner only.",
                        "Set the target to metadata.owner.email, or remove the entry.",
                    )
                )
            elif not asks:
                refusals.append(
                    _refusal(
                        "recipient",
                        f"{at} asks for a breach email, and nothing on the expose is watched: "
                        "it sets no freshness or completeness SLO, or turns monitoring off.",
                        "Set qos.freshnessSLO or qos.completenessTarget, or remove the entry.",
                    )
                )
            else:
                severity = str(entry.get("severity") or "").strip().lower()
                if severity in _SEVERITY_ORDER:
                    severities.append(severity)
        if not asks:
            continue
        if owner is None:
            if problem is None:
                warnings.append(
                    f"{table.where}: data quality monitoring is on, and metadata.owner.email "
                    "is not set, so no one is emailed when Databricks judges the table "
                    "unhealthy. Set it to an address that is a user of this workspace."
                )
            continue
        alerts.append(
            OwnerAlert(
                product=product,
                expose_id=table.expose_id,
                catalog=table.catalog,
                schema=table.schema,
                table=table.name,
                verdict=_verdict(asks),
                recipient=owner,
                severity=max(severities, key=_SEVERITY_ORDER.index) if severities else None,
            )
        )
    return alerts


def unwatched_refusals(table: Any) -> List[UnsupportedBindingError]:
    """A refusal per ``onBreach`` entry of a table no alert can watch: a Lakeflow pipeline's,
    which its first update creates after the apply, so monitoring leaves it out."""
    return [
        _refusal(
            "recipient",
            f"{table.where} observability.onBreach[{index}] asks for a breach alert on a table "
            "a Lakeflow pipeline creates, which data quality monitoring and its owner alert "
            "leave out.",
            "Remove the entry; the pipeline's own expectations report failed rules.",
        )
        for index, _entry in enumerate(_on_breach(table.exposure))
    ]


def alert_notices(alerts: Sequence[OwnerAlert]) -> List[str]:
    """What the apply says about the alerts: who is told, and the GRANT an admin runs."""
    if not alerts:
        return []
    names = ", ".join(alert.expose_id for alert in alerts)
    return [
        f"owner breach alerts for {names}: every hour each reads its table's latest verdict in "
        f"{RESULTS_TABLE} and emails metadata.owner.email when it is Unhealthy (again daily "
        "while it stays so, and on recovery). The alerts run as this apply's identity, which "
        "needs, from an account admin: GRANT USE CATALOG ON CATALOG system TO `<identity>`; "
        "GRANT USE SCHEMA ON SCHEMA system.data_quality_monitoring TO `<identity>`; GRANT "
        f"SELECT ON TABLE {RESULTS_TABLE} TO `<identity>`. forge-cli never grants on system. "
        "metadata.owner.email must be a user of this workspace, or Databricks refuses the "
        "alert. fluid verify reports an alert that cannot evaluate."
    ]


def _trash_check_client() -> Any:
    from .databricks_auth import workspace_client

    return workspace_client(os.environ, timeout_s=TRASH_CHECK_TIMEOUT_S)


def _recipients(values: Mapping[str, Any]) -> List[str]:
    """The addresses an alert in the state emails, to keep them out of a note."""
    evaluation = values.get("evaluation")
    notification = evaluation.get("notification") if isinstance(evaluation, Mapping) else None
    subscriptions = notification.get("subscriptions") if isinstance(notification, Mapping) else None
    return [
        str(s["user_email"])
        for s in subscriptions or []
        if isinstance(s, Mapping) and isinstance(s.get("user_email"), str) and s["user_email"]
    ]


def trashed_in_state(
    state: Sequence[Mapping[str, Any]],
    say: Callable[[str], None],
    client_factory: Optional[Callable[[], Any]] = None,
) -> List[str]:
    """The addresses of the alerts in ``state`` that Databricks holds in its trash.

    Deleting an alert in the workspace moves it to the trash, where Databricks keeps it 30 days:
    ``GET /api/2.0/alerts/{id}`` still returns it, ``lifecycle_state`` DELETED. The provider
    (the pinned 1.140.0, and every release to 1.146.0) reads it as present, so a plan never
    creates it again, and it cannot update or delete it there. The engine drops these addresses
    from the state before the plan (``_apply_opentofu_engine._drop_trashed``).

    One read per alert, as the apply's identity, each bounded by
    :data:`TRASH_CHECK_TIMEOUT_S`. A 404 is left to the provider, whose refresh drops an alert
    that is gone for good. Any other failure, or no ``[databricks]`` extra, leaves the alert as
    it was with a note, and the plan goes on as before. A note names the address and the
    reason, never the owner's address.
    """
    from .databricks_enforce import DATABRICKS_EXTRA_INSTALL, is_not_found, scrub

    entries: List[Tuple[str, str, List[str]]] = []
    for resource in state:
        if resource.get("type") != RESOURCE_TYPE or resource.get("mode") != "managed":
            continue
        address = str(resource.get("address") or "")
        if not _STATE_ADDRESS_RE.match(address):
            continue  # not an address this module writes
        values = resource.get("values")
        values = values if isinstance(values, Mapping) else {}
        alert_id = values.get("id")
        if not isinstance(alert_id, str) or not _ALERT_ID_RE.match(alert_id):
            say(
                f"  note: {address} not checked for the trash: its id in the state is not an "
                "alert id"
            )
            continue
        entries.append((address, alert_id, _recipients(values)))
    if not entries:
        return []

    def _note(addresses: str, exc: BaseException, owners: Sequence[str]) -> None:
        text = scrub(exc) or type(exc).__name__
        for owner in owners:
            text = text.replace(owner, "<owner>")
        say(f"  note: {addresses} not checked for the trash: {text}")

    try:
        client = (client_factory or _trash_check_client)()
    except ImportError:
        say(
            f"  note: {', '.join(e[0] for e in entries)} not checked for the trash: "
            f"databricks-sdk is not installed ({DATABRICKS_EXTRA_INSTALL})"
        )
        return []
    except Exception as exc:  # noqa: BLE001 (the plan goes on; its refresh reads them again)
        _note(", ".join(e[0] for e in entries), exc, [o for e in entries for o in e[2]])
        return []
    trashed: List[str] = []
    for address, alert_id, owners in entries:
        try:
            alert = client.api_client.do("GET", f"/api/2.0/alerts/{alert_id}")
        except Exception as exc:  # noqa: BLE001 (a 404 is the provider's; any other, a note)
            if not is_not_found(exc):
                _note(address, exc, owners)
            continue
        lifecycle = alert.get("lifecycle_state") if isinstance(alert, Mapping) else None
        if str(lifecycle or "").upper() == "DELETED":
            trashed.append(address)
    return trashed


def failure_hints(address: str, detail: str = "") -> List[str]:
    """The way on when ``tofu apply`` failed on an alert at ``address``; ``[]`` otherwise.
    ``detail`` is the provider's own text: an alert in the workspace trash gets its own way,
    also from a delete, whose diagnostic names no ``address``."""
    ours = address.startswith(f"{RESOURCE_TYPE}.")
    if (ours or not address) and _TRASHED_RE.search(detail or ""):
        return [
            "The alert is in the workspace trash, where the provider cannot change or delete "
            "it. Run fluid apply again: it drops a trashed alert from the state first, then "
            "creates it again or leaves it in the trash. For a saved plan, run fluid plan "
            "--tofu again."
        ]
    if not ours:
        return []
    if _NAME_TAKEN_RE.search(detail or ""):
        return [
            "Another alert of this name is already in the folder of the identity running this "
            "apply. Its name is its table's (fluid <catalog>.<schema>.<table> data quality), "
            "so it was made for the same table by an apply with another state, or by hand. "
            "Move it to the trash in the workspace (Alerts), or run fluid apply from the state "
            "that made it, then run fluid apply again."
        ]
    return [
        (
            "Databricks refused the owner breach alert. Its recipient must be a user of this "
            "workspace (Settings > Identity and access > Users): add metadata.owner.email there, "
            "or set it to an address that is one."
        ),
        (
            "Or turn monitoring and its alert off for the expose: set "
            "contract.dq.monitoring.enabled: false, then re-run fluid apply."
        ),
    ]


def plan_actions(alerts: Sequence[OwnerAlert]) -> List[Dict[str, Any]]:
    """One plan action per alert, keyed by its display name."""
    return [
        {
            "op": "databricks.owner_alert",
            "resource_type": RESOURCE_TYPE,
            "resource_id": alert.display_name,
            "table": alert.full_name,
            "watches": alert.verdict,
        }
        for alert in alerts
    ]


__all__ = [
    "RESOURCE_TYPE",
    "RESULTS_TABLE",
    "TRASH_CHECK_TIMEOUT_S",
    "OwnerAlert",
    "alert_notices",
    "failure_hints",
    "owner_email",
    "owner_email_refusal",
    "plan_actions",
    "plan_alerts",
    "product_of",
    "trashed_in_state",
    "unwatched_refusals",
]
