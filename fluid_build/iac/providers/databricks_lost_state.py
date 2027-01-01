# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What an apply without its earlier state finds again by name, and what it clears away.

A schema, a table, a grant or a tag has an import id the contract gives, so a new checkout or a
rebuilt CI agent adopts it (``DatabricksIacPlugin.discover_imports``). A dbt job and an owner
alert have an id the workspace assigned, and only the lost state held it: the apply made a
second job of the same name, and stopped part way at the alert, whose name is unique in its
folder. The names forge-cli gives say what they serve (``databricks_names.py``), so the name
finds both, as ``fluid verify`` finds them (it reads them through this module).

* **None** of that name: the apply creates it, as before.
* **One that this run's identity made**: it is imported, and the plan shows what the contract
  changes on it. A job also has to carry the tags of this product and build, as every job
  forge-cli makes does, and an alert has to name this product in its summary: its name says
  only the table, which two products can watch.
* **Several it made**: the run stops before it changes anything and names the ids. Which one to
  keep is nothing the contract says.
* **Only another identity's**: the run stops too. The name can be worked out from the contract
  and the tags can be copied, and whoever made a job or an alert goes on being able to change
  it, so taking theirs over would hand them what runs here. Functions are held to the same rule
  (``databricks_enforce.function_problem``).

Only what the state does not hold is looked for, so an apply that has its state reads nothing.
A look-up that fails stops the run too, like a table's import that fails (``strict_adoption``):
the object may be there. Without the ``[databricks]`` extra nothing can be looked for: the run
says so and goes on as before.

The uploaded dbt files are overwritten in place, but a file the contract no longer writes was
only in the lost state, and ``dbt build`` would go on running it. ``<test path>/fluid_dq/`` is
the folder only forge-cli writes, so after every apply each file there that the contract does not
write is deleted (:func:`remove_old_tests`).

Prior art: the Terraform provider's ``databricks_jobs`` data source refuses two jobs of one name
(databricks/terraform-provider-databricks, Apache-2.0), and Databricks Asset Bundles bind an
existing job only by its id. No code was copied.
"""

from __future__ import annotations

import re
from typing import (
    Any,
    Callable,
    Collection,
    Dict,
    Iterator,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
)
from unicodedata import normalize

from ..base import UnsupportedBindingError
from ..importer import ImportBlock
from .databricks_alerts import RESOURCE_TYPE as ALERT
from .databricks_alerts import product_of
from .databricks_enforce import (
    DATABRICKS_EXTRA_INSTALL,
    default_client,
    deploy_identity,
    is_not_found,
    owner_matches,
    scrub,
)
from .databricks_jobs import BUILD_TAG, PRODUCT_TAG, DbtJob

JOB = "databricks_job"
#: A guard against a server that never stops paging.
MAX_PAGES = 100
#: A job's or an alert's id as the API gives one. It goes to ``tofu import``, so nothing else.
_ID_RE = re.compile(r"\A[0-9A-Za-z][0-9A-Za-z-]{0,63}\Z")

Say = Callable[[str], None]
ClientFactory = Callable[[], Any]


# ── Lists, read by name ─────────────────────────────────────────────────


def pages(
    client: Any, path: str, query: Mapping[str, Any], *, whole: bool = False
) -> Iterator[Mapping[str, Any]]:
    """Each page of a paged list, following ``next_page_token`` until there is none, one
    repeats, or :data:`MAX_PAGES` were read. Only the token says that there is more: the Jobs
    list of a live workspace (2027-01-01) has no ``has_more``, and a page a filter left empty can
    carry one. ``whole``: a list that does not end, or a page that does not say how it goes on,
    is an error, for a caller that would take "not found" for an answer."""
    token: Optional[str] = None
    seen: Set[str] = set()
    for _ in range(MAX_PAGES):
        page = client.api_client.do(
            "GET", path, query={**query, "page_token": token} if token else dict(query)
        )
        if whole and not isinstance(page, dict):
            raise RuntimeError(f"the list {path} gave an answer that cannot be read")
        page = page if isinstance(page, dict) else {}
        yield page
        token = page.get("next_page_token") or None
        if not token:
            if whole and page.get("has_more"):
                raise RuntimeError(f"the list {path} says it goes on, and not where")
            return
        if token in seen:
            break
        seen.add(token)
    if whole:
        raise RuntimeError(f"the list {path} never ended")


def jobs_named(client: Any, name: str, *, whole: bool = False) -> List[Dict[str, Any]]:
    """Every job whose name is exactly ``name`` (the ``name`` filter is a hint, not trusted)."""
    found: List[Dict[str, Any]] = []
    query = {"name": name, "limit": 100}
    for page in pages(client, "/api/2.2/jobs/list", query, whole=whole):
        for job in page.get("jobs") or []:
            settings = job.get("settings") if isinstance(job, Mapping) else None
            if isinstance(settings, Mapping) and settings.get("name") == name:
                found.append(dict(job))
    return found


def alerts_named(client: Any, name: str, *, whole: bool = False) -> List[Dict[str, Any]]:
    """Every live SQL alert whose display name is exactly ``name`` (Alerts V2 list, paged)."""
    return [
        dict(alert)
        for page in pages(client, "/api/2.0/alerts", {"page_size": 100}, whole=whole)
        for alert in page.get("alerts") or []
        if isinstance(alert, Mapping)
        and alert.get("display_name") == name
        and alert.get("lifecycle_state") != "DELETED"
    ]


# ── Imports by name ─────────────────────────────────────────────────────


def _refusal(kind: str, message: str, *remediation: str) -> UnsupportedBindingError:
    return UnsupportedBindingError(f"databricks-{kind}", message, tuple(remediation))


def _why(exc: BaseException, home: str = "~") -> str:
    """The server's own words, without the client settings the SDK adds to them and with ``home``,
    whose name is an address, as ``~`` (before the text is cut to its length)."""
    said = scrub(str(exc).replace(home, "~"))
    return re.split(r"\.? Config: ", said, maxsplit=1)[0] or type(exc).__name__


def _is_of_this_build(job: Mapping[str, Any], body: Mapping[str, Any]) -> bool:
    settings = job.get("settings")
    tags = settings.get("tags") if isinstance(settings, Mapping) else None
    live = tags if isinstance(tags, Mapping) else {}
    wanted = body.get("tags") or {}
    return all(live.get(tag) == wanted.get(tag) for tag in (PRODUCT_TAG, BUILD_TAG))


def _several(what: str, name: str, ids: Sequence[str]) -> UnsupportedBindingError:
    return _refusal(
        f"{what}-several",
        f"the workspace has {len(ids)} {what}s named {name!r} that this identity made (ids "
        f"{', '.join(ids)}), and the state of this run holds none of them, so nothing says which "
        "one is this contract's. Nothing was changed.",
        f"Delete the {what}s you do not need in the workspace and keep one, then run fluid "
        "apply again: it takes over the one that is left.",
        "Or run fluid apply with the state that made one of them.",
    )


def _others(what: str, name: str, found: Sequence[Mapping[str, Any]], me: str) -> Any:
    whose = ", ".join(f"id {_id(what, one)} of {_maker(what, one) or 'unknown'}" for one in found)
    return _refusal(
        f"{what}-of-another-identity",
        f"the workspace has the {what} {name!r} already, made by another identity ({whose}), and "
        f"this run is {me}. Whoever made it can go on changing it, so it is not taken over, and a "
        f"second {what} of that name could not be told from it. Nothing was changed.",
        "Run fluid apply as the identity that made it, or with the state that holds it.",
        f"Or delete that {what} in the workspace and run fluid apply again (a job's run history "
        "goes with it).",
    )


def _id(what: str, entry: Mapping[str, Any]) -> str:
    return str(entry.get("job_id" if what == "job" else "id") or "")


def _maker(what: str, entry: Mapping[str, Any]) -> str:
    return str(entry.get("creator_user_name" if what == "job" else "owner_user_name") or "")


def _the_one(
    what: str, name: str, body: Mapping[str, Any], found: Sequence[Mapping[str, Any]], me: str
) -> str:
    """The id of the one object among ``found``, all of one name, that this identity made."""
    mine = [entry for entry in found if owner_matches(_maker(what, entry), {me})]
    if not mine:
        raise _others(what, name, found, me)
    if len(mine) > 1:
        raise _several(what, name, [_id(what, entry) for entry in mine])
    object_id = _id(what, mine[0])
    if not _ID_RE.match(object_id):
        raise _refusal(
            f"{what}-unreadable",
            f"the workspace has the {what} {name!r}, and gives no usable id for it, so this "
            "run cannot take it over. Nothing was changed.",
            "Run fluid apply again; if it stays, import it into the state by hand.",
        )
    whose = product_of(mine[0])
    if what == "alert" and (not whose or whose != product_of(body)):
        raise _refusal(
            "alert-of-another",
            f"the workspace has the alert {name!r} (id {object_id}) already, and it "
            + (f"was made for the product {whose!r}" if whose else "names no product")
            + f", not for {product_of(body)!r}. Two products that watch one table would take it "
            "from each other at every apply. Nothing was changed.",
            "Let one product watch the table: set contract.dq.monitoring.enabled: false on the "
            "expose of the other, and apply that one first.",
            "Or, if no product needs that alert any more, delete it in the workspace and run "
            "fluid apply again.",
        )
    if what == "job" and not _is_of_this_build(mine[0], body):
        raise _refusal(
            "job-of-another",
            f"the workspace has a job named {name!r} (id {object_id}) that is not this build's: it "
            f"does not carry its tags {PRODUCT_TAG} and {BUILD_TAG}. A second job of that name "
            "could not be told from it. Nothing was changed.",
            "Rename or delete that job in the workspace, then run fluid apply again.",
        )
    return object_id


def imports_by_name(
    resources: Mapping[str, Mapping[str, Mapping[str, Any]]],
    in_state: Collection[str],
    say: Say,
    client_factory: Optional[ClientFactory] = None,
) -> List[ImportBlock]:
    """The imports of the jobs and alerts among ``resources`` (the module's, by type and key)
    that ``in_state`` does not hold and the workspace has. Everything is looked up before the
    first answer is given, so a refusal comes before anything is imported."""
    wanted: List[Tuple[str, str, str, Mapping[str, Any]]] = []
    for kind, what, label in ((JOB, "job", "name"), (ALERT, "alert", "display_name")):
        for key, body in (resources.get(kind) or {}).items():
            if f"{kind}.{key}" not in in_state:
                wanted.append((f"{kind}.{key}", what, str(body.get(label) or ""), body))
    if not wanted:
        return []
    listed = ", ".join(f"{what} {name!r}" for _, what, name, _ in wanted)
    try:
        client = (client_factory or default_client)()
    except ImportError:
        say(
            f"  note: not looked for in the workspace: {listed}. databricks-sdk is not installed "
            f"({DATABRICKS_EXTRA_INSTALL}). If an earlier apply made them and its state is gone, "
            "this apply makes a second job, and stops at the alert."
        )
        return []
    except UnsupportedBindingError:
        raise  # a credential the policy refuses, with its own way out
    except Exception as exc:  # noqa: BLE001 - any failure: the objects may be there
        raise _unread(listed, exc) from None
    me = ""
    blocks: List[ImportBlock] = []
    notes: List[str] = []
    for address, what, name, body in wanted:
        try:
            found = (jobs_named if what == "job" else alerts_named)(client, name, whole=True)
            me = me or (deploy_identity(client) if found else "")
        except Exception as exc:  # noqa: BLE001 - any failure: the object may be there
            raise _unread(f"{what} {name!r}", exc) from None
        if not found:
            continue
        object_id = _the_one(what, name, body, found, me)
        blocks.append(ImportBlock(address, object_id))
        notes.append(f"  found again: {what} {name!r} (id {object_id}), made by an earlier apply")
        others = [_id(what, entry) for entry in found if _id(what, entry) != object_id]
        if others:
            notes.append(
                f"  note: {what}s of the same name that another identity made are left as they are "
                f"(ids {', '.join(others)}); fluid verify counts them"
            )
    for note in notes:
        say(note)
    return blocks


def _unread(listed: str, exc: BaseException) -> UnsupportedBindingError:
    return _refusal(
        "lookup-failed",
        f"could not look in the workspace for {listed}: {_why(exc)}. An "
        "earlier apply may have made it, and applying now could make a second one. Nothing was "
        "changed.",
        "Let the identity of this run list the jobs and alerts of the workspace, then run fluid "
        "apply again.",
    )


# ── Old test files ──────────────────────────────────────────────────────


def _files_below(client: Any, folder: str, depth: int = 0) -> List[str]:
    """The files below a workspace folder; none when it does not exist. Two levels: forge-cli
    writes ``<model>/<rule>.sql`` there."""
    try:
        page = client.api_client.do("GET", "/api/2.0/workspace/list", query={"path": folder})
    except Exception as exc:  # noqa: BLE001 - a 404 is an answer, anything else is raised on
        if is_not_found(exc):
            return []
        raise
    out: List[str] = []
    for entry in (page.get("objects") if isinstance(page, Mapping) else None) or []:
        path = str(entry.get("path") or "") if isinstance(entry, Mapping) else ""
        name = path[len(folder) + 1 :]
        if path != f"{folder}/{name}" or "/" in name or name in ("", ".", ".."):
            continue  # what is deleted later has to be in this folder, whatever the server says
        if entry.get("object_type") == "FILE":
            out.append(path)
        elif entry.get("object_type") == "DIRECTORY" and depth < 1:
            out += _files_below(client, path, depth + 1)
    return out


def remove_old_tests(
    jobs: Sequence[DbtJob],
    say: Say,
    client_factory: Optional[ClientFactory] = None,
    *,
    dry_run: bool = False,
) -> None:
    """Delete each file the contract does not write from the folder of the rules' dbt tests in
    each job's uploaded project (:attr:`DbtJob.test_folders`): ``dbt build`` runs every file
    there, and a run whose state is gone has no record of the test of a removed rule. With its
    state, OpenTofu has deleted that one and nothing is left. The tests a project brings along
    in that folder are uploaded, so they stay. A failure is said and does not fail the apply,
    which has succeeded by then; ``dry_run`` names the files and deletes none."""
    watched = [job for job in jobs if job.test_folders]
    if not watched:
        return
    try:
        client = (client_factory or default_client)()
        home = f"/Users/{deploy_identity(client)}"
    except ImportError:
        return  # a run with its state needs no look; one without has said so (imports_by_name)
    except Exception as exc:  # noqa: BLE001 - see the docstring
        say(f"  note: old dbt tests of the contract's rules not looked for: {_why(exc)}")
        return
    for job in watched:
        root = f"{home}{job.root}"
        # One name has two Unicode spellings, and the workspace may list the other one.
        written = {normalize("NFC", f"{root}/{rel}") for rel in job.files}
        try:
            there = [p for f in job.test_folders for p in _files_below(client, f"{root}/{f}")]
            old = sorted(p for p in set(there) if normalize("NFC", p) not in written)
            for path in old if not dry_run else ():
                client.api_client.do("POST", "/api/2.0/workspace/delete", body={"path": path})
        except Exception as exc:  # noqa: BLE001 - see the docstring
            say(
                f"  note: old dbt tests of {job.name!r} not removed: {_why(exc, home)}. dbt build runs "
                f"every file in {', '.join(job.test_folders)} of the uploaded project: delete "
                "there what the contract does not write."
            )
            continue
        if old:
            named = ", ".join(path[len(root) + 1 :] for path in old)
            say(
                f"  old tests:   {named} in the uploaded project of {job.name!r} "
                + ("goes with fluid apply" if dry_run else "removed")
                + ": the contract does not write it, and dbt build would run it"
            )


__all__ = [
    "MAX_PAGES",
    "alerts_named",
    "imports_by_name",
    "jobs_named",
    "pages",
    "remove_old_tests",
]
