# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Move a contract's state to its per-provider key, with OpenTofu's own migration.

The default remote state key gained the provider
(``fluid/<id>/<provider>/terraform.tfstate``, see :mod:`.backend`), so a
contract applied to aws and to gcp keeps two states instead of one that each
cloud's plan would read as the other's orphans. State a previous release
wrote at ``fluid/<id>/terraform.tfstate`` has to follow, or the first apply
after the upgrade plans every resource as new.

**The mechanism is OpenTofu's.** Nothing here reads, edits or writes a state
document's content. The copy is ``tofu init -force-copy`` (which implies
``-migrate-state``) in a scratch directory whose ``.terraform/`` recorded the
old backend and whose module names the new one: the backend-reconfiguration
path ``terraform init -migrate-state`` has always had, which locks both
states where the backend supports locking and leaves the source untouched
(OpenTofu ``internal/command/meta_backend_migrate.go``,
``backendMigrateState_s_s``). The copy is checked afterwards by reading it
back: the same resources, since OpenTofu gives a copy into an empty
destination a fresh lineage. Terragrunt's ``backend migrate`` wraps the same
step for a renamed unit; this is that idea without the wrapper.

**What the scratch ``tofu init`` installs.** OpenTofu's init installs every
provider the *state* names, not only the module's: a ``{"terraform": {}}``
module beside a state naming ``hashicorp/null`` installed the latest
``hashicorp/null`` (measured, tofu 1.12), and for an aws state that is the
latest ``hashicorp/aws``, not the pinned ``~> 6.0``. The probe runs on every
apply whose new key is still empty (every ``--dry-run`` while a move is
pending, every gcp run while the old key holds the aws state), so it installs
nothing: ``-plugin-dir`` names an empty directory, the init stops at its
provider step after its backend step recorded the old backend, and the state
is pulled from exactly that recorded backend (checked, never assumed).
Attribution needs the document, not the providers. Should a future OpenTofu
not record the backend first, the probe falls back to a plain init, which
may install, rather than fail. The apply's own installed providers (its data
directory's ``providers``, ``iac/data_dir.py``) are never the plugin directory: with a plugin cache configured its entries link
into the cache, and an init reading them as a mirror broke the workdir
(measured: "no package for hashicorp/aws 5.100.0 cached"). The copy itself,
once per contract, installs what the old state names at the plugin's own
pins (``required_providers`` of the IaC plugin), never the latest.

**Never lose it, never guess.** ``-force-copy`` overwrites a destination that
holds state (the same OpenTofu function skips its confirmation), so the copy
runs only when the new key holds none, checked once before deciding and again
just before copying. The old object is left where it was. Which provider a
state belongs to is read from its resources' own ``provider`` addresses
(``provider["registry.opentofu.org/hashicorp/aws"]``) against the provider
sources each IaC plugin requires:

* every resource under this provider's plugin → migrate it;
* every resource under exactly one other plugin (the gcp apply finding the
  aws state at the old key) → leave it, it is not this apply's;
* anything else (both clouds in one state, a provider no plugin emits, only
  shared utility providers) → refuse with a typed error naming both keys, so
  an operator decides. Moving the wrong state is the one mistake that cannot
  be undone by the next apply.

OpenTofu's built-in provider (``terraform.io/builtin/terraform``, which
``terraform_data`` belongs to) is left out of the attribution: it names no
cloud, so a state is attributed by its other resources.

A read-only caller (``fluid diff``, ``fluid verify --state-drift``) asks with
``migrate=False`` and reads the old key while the move is pending, so a drift
gate that runs before the first upgraded apply still sees the real state.

**State kept before an environment had its own location** is a different move.
A provider's name is in the resources' own addresses; an environment's is in no
document, so :func:`reconcile_env_state` never guesses it. A run with an
environment, an empty location of its own and this provider's resources at the
old, environment-less location stops and asks (``state_env_owner_unknown``): the
operator answers once with the environment that owns it (``--state-owner-env``).
The answer is the run's own environment (copy it, as above), another
environment's or ``default`` (leave it untouched and start empty). Nothing is ever
deleted, so after a copy the old location still holds the state; before it asks, a
run therefore looks in the sibling environments' locations. A state with the same
lineage is a copy (:func:`same_lineage`, what a local copy keeps): the run starts empty
without asking, and refuses an operator who claims the same state for a second
environment (``state_env_owner_taken``). A remote copy gets a fresh lineage, so a
sibling that holds every object of the old state is only evidence
(:func:`shared_objects`): the question names it, and the operator's answer is taken.
An answer that leaves the old state is kept at the environment's own location, as a
state holding only an output that tofu writes (:func:`_record_answer`), so it is asked
once and a run in a pipeline is not stopped again. The scratch directories of this move carry the
run's own ``terraform.encryption`` block: they read an encrypted old state and
write only encrypted copies of it, and a plaintext one is refused until
``--migrate-state-encryption``.

**The key every contract without packaging shares** (``fluid/terraform.tfstate``, or a
gcs bucket's root) is one of those old locations, and it is nobody's in particular: it
may hold another contract's resources. Before it is copied (and before a dry run reads
it as the pending state) :func:`refuse_undeclared_resources` plans this run's module
against it, reading only, and refuses a plan that would delete or replace anything:
``state_env_shared_undeclared``, or ``state_env_shared_unchecked`` when the plan itself
fails. The question about it says it is shared, and so does the cleanup hint.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shlex
import shutil
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path
from typing import (
    Any,
    Callable,
    Dict,
    FrozenSet,
    Iterable,
    Iterator,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
)

from . import data_dir, runner
from .backend import backend_location, is_shared_default
from .workdir_names import clear_lock_link

#: The new key already holds state: it is used and nothing moves.
CURRENT = "current"
#: Neither key holds a state with resources in it.
NOTHING = "nothing"
#: The old key holds another provider's state, which is left alone.
OTHER_PROVIDER = "other_provider"
#: The old key holds this provider's state and the caller asked not to move it.
PENDING = "pending"
#: The old key's state was copied to the new key.
MIGRATED = "migrated"
#: The operator named another environment (or ``default``) as the old state's owner: it is
#: left untouched and not read, and this environment starts empty.
LEFT = "left"
#: The output a "leave" answer is kept under, at the environment's own location.
_ANSWER_OUTPUT = "fluid_state_owner"
#: Another environment already holds a copy of the old state: it is not this one's to
#: copy again, and this environment starts empty.
SIBLING = "sibling"

#: Provider sources a previous release wrote under a name the pins no longer
#: use: the Snowflake provider moved from ``Snowflake-Labs`` to ``snowflakedb``
#: at v2 (see ``versions.PROVIDER_PINS``).
_SOURCE_ALIASES: Dict[str, Tuple[str, ...]] = {
    "snowflake": ("snowflake-labs/snowflake",),
}

#: ``provider["registry.opentofu.org/hashicorp/aws"]`` (optionally ``.alias``).
_PROVIDER_ADDR_RE = re.compile(r'provider\["([^"]+)"\]')

_LOG = logging.getLogger(__name__)

#: Raises when a state's resources, found at a location, are another contract's
#: (``cli/_apply_state_owner.owner_check``).
OwnerCheck = Callable[[Sequence[Mapping[str, Any]], Mapping[str, Any]], None]


class StateMigrationError(RuntimeError):
    """The state could not be moved, or whose it is could not be told."""

    def __init__(self, code: str, message: str, data: Optional[Mapping[str, Any]] = None) -> None:
        super().__init__(message)
        self.code = code
        #: What a caller needs to say the fix (locations, environment names). Never state
        #: content: it can hold secrets and a message must not carry it.
        self.data: Mapping[str, Any] = dict(data or {})


@dataclass(frozen=True)
class StateDoc:
    """What ``tofu state pull`` said is at one key."""

    lineage: str
    serial: int
    resources: Tuple[Mapping[str, Any], ...]
    #: The "leave" answer recorded at an environment's location, or ``""``.
    answer: str = ""

    @property
    def exists(self) -> bool:
        """A key with no state pulls as an empty lineage (measured, tofu 1.12)."""
        return bool(self.lineage)


@dataclass(frozen=True)
class StateReconciliation:
    """What :func:`reconcile_state_key` found and did."""

    outcome: str
    #: Where the state was before the provider joined the key.
    legacy: Mapping[str, Any]
    #: Where it is now (the key the apply uses).
    current: Mapping[str, Any]
    resources: int = 0
    detail: str = ""
    #: The environment this run is for, and the answer it was given (``--state-owner-env``).
    env: str = ""
    owner: str = ""
    #: ``(environment, location)`` of the siblings that already hold a copy of the old state.
    holders: Tuple[Tuple[str, str], ...] = ()
    #: ``(environment, location, count)`` of siblings holding the same objects (evidence).
    alike: Tuple[Tuple[str, str, int], ...] = ()
    #: True when ``owner`` is an answer recorded by an earlier run, not this one's.
    recorded: bool = False

    @property
    def read_from(self) -> Mapping[str, Any]:
        """The backend a read-only caller should read: the old one while pending."""
        return self.legacy if self.outcome == PENDING else self.current

    def cleanup_hint(self) -> str:
        """The exact command that removes the old object, for the operator to run.

        forge never deletes state: the old object is the only rollback until
        the new key has been checked. Empty when the backend is not one we know
        how to name an object for.
        """
        legacy = self.legacy
        # An environment's old location is also the state of the runs without --env.
        checked = ". Once you have checked the new state" + (
            ", and nothing applies this contract without --env," if self.env else ","
        )
        if self.env and is_shared_default(legacy):
            checked = (
                ". That location is shared by every contract without a packaging block: once you "
                "have checked the new state, no other contract keeps state there and nothing "
                "applies this one without --env,"
            )
        if "local" in legacy:
            path = legacy["local"]["path"]
            return f"{checked} remove the old file yourself: rm {shlex.quote(path)}"
        if "s3" in legacy:
            s3 = legacy["s3"]
            uri = f"s3://{s3['bucket']}/{s3['key']}"
            region = f" --region {s3['region']}" if s3.get("region") else ""
            rm = f"aws s3 rm {shlex.quote(uri)}{region}"
            rm_lock = f"aws s3 rm {shlex.quote(uri + '.tflock')}{region}"
            return (
                f"{checked} remove the old one yourself "
                f"(the second command clears a stale lock object): {rm}; {rm_lock}"
            )
        if "gcs" in legacy:
            gcs = legacy["gcs"]
            prefix = gcs.get("prefix")
            obj = f"gs://{gcs['bucket']}/" + (f"{prefix}/" if prefix else "") + "default.tfstate"
            return f"{checked} remove the old one yourself: gcloud storage rm {shlex.quote(obj)}"
        return ""

    def summary(self) -> str:
        """One line for the apply's output."""
        old = backend_location(self.legacy)
        new = backend_location(self.current)
        if self.outcome == MIGRATED:
            evidence = "".join(
                f". Note: the state of {name} ({place}) holds the same {count} object(s)"
                for name, place, count in self.alike
            )
            return (
                f"moved {self.resources} resource(s) from {old} to {new} with "
                "`tofu init -migrate-state`; the old object is left in place"
                + evidence
                + self.cleanup_hint()
            )
        if self.outcome == PENDING:
            return f"read from {old}: `fluid apply` moves it to {new}"
        if self.outcome == OTHER_PROVIDER:
            return f"{old} holds {self.detail}, not this provider's; left in place"
        if self.outcome == LEFT:
            earlier = ", answered earlier" if self.recorded else ""
            return (
                "left the state kept without an environment untouched "
                f"(--state-owner-env {self.owner}{earlier}: not {self.env}'s); "
                f"{self.env} starts empty"
            )
        if self.outcome == SIBLING:
            where = " and ".join(f"{name} ({place})" for name, place in self.holders)
            return f"{old} was already copied to {where}; {self.env} starts empty"
        return ""


def plugin_sources(provider: str) -> FrozenSet[str]:
    """The provider sources (``namespace/type``, lower case) ``provider`` emits."""
    from .registry import get_iac_plugin

    plugin = get_iac_plugin(provider)
    required = getattr(plugin, "required_providers", None) or {}
    sources = {str(spec.get("source", "")).lower() for spec in required.values()}
    sources.update(_SOURCE_ALIASES.get(provider, ()))
    return frozenset(s for s in sources if s)


def state_sources(resources: Iterable[Mapping[str, Any]]) -> FrozenSet[str]:
    """``namespace/type`` of every provider the state's resources name.

    OpenTofu's built-in provider (``terraform.io/builtin/terraform``: the
    ``terraform_data`` resource, the ``terraform_remote_state`` data source)
    is not one: it ships inside the binary, any module can use it, and it
    says nothing about which cloud a state is. The GCP plugin writes a
    ``terraform_data`` beside a partitioned table (the trigger that replaces
    it when its partitioning changes), and counted as a provider no plugin
    emits it made every such gcp state "ambiguous", refusing the move and
    with it every apply, dry-run and diff on the product.
    """
    found = set()
    for resource in resources:
        match = _PROVIDER_ADDR_RE.search(str(resource.get("provider") or ""))
        if not match:
            # A resource with no readable provider address is itself a reason
            # not to decide: keep it visible to the classification.
            found.add("<unreadable>")
            continue
        parts = match.group(1).lower().split("/")
        if _is_builtin(parts):
            continue
        found.add("/".join(parts[-2:]))
    return frozenset(found)


def _is_builtin(parts: List[str]) -> bool:
    """``terraform.io/builtin/<type>``: a provider compiled into OpenTofu itself."""
    return len(parts) >= 3 and parts[-3] == "terraform.io" and parts[-2] == "builtin"


def classify(resources: Iterable[Mapping[str, Any]], provider: str) -> Tuple[str, str]:
    """``(verdict, detail)``: ``"mine"``, ``"other"`` or ``"ambiguous"``.

    ``detail`` names the owner for ``"other"`` and the reason for
    ``"ambiguous"``. See the module docstring for the rule.
    """
    resources = list(resources)
    sources = state_sources(resources)
    if resources and not sources:
        return "ambiguous", "only OpenTofu built-in resources, which name no cloud"
    by_plugin = _sources_by_plugin(provider)
    known = frozenset().union(*by_plugin.values())
    unknown = sources - known
    if unknown:
        return "ambiguous", "providers no forge-cli IaC plugin emits: " + ", ".join(sorted(unknown))
    owners = _owners(sources, by_plugin)
    if owners == {provider} and sources <= by_plugin[provider]:
        return "mine", provider
    if len(owners) == 1 and provider not in owners:
        (owner,) = owners
        if sources <= by_plugin[owner]:
            return "other", f"the {owner} provider's state ({', '.join(sorted(sources))})"
    if len(owners) > 1:
        return "ambiguous", "resources of several clouds (" + ", ".join(sorted(owners)) + ")"
    return "ambiguous", "only providers no single cloud owns (" + ", ".join(sorted(sources)) + ")"


def other_clouds(resources: Iterable[Mapping[str, Any]], provider: str) -> FrozenSet[str]:
    """The IaC plugins other than ``provider`` whose own resources the state holds.

    A resource counts for a plugin when its provider source is one no other
    plugin emits (``hashicorp/google`` is gcp's; ``hashicorp/null`` is no
    one's), the rule :func:`classify` attributes a state by.
    """
    by_plugin = _sources_by_plugin(provider)
    return frozenset(_owners(state_sources(resources), by_plugin) - {provider})


def _sources_by_plugin(provider: str) -> Dict[str, FrozenSet[str]]:
    from .registry import IAC_PLUGINS, discover_iac_entrypoints

    # Attribute a state against EVERY admitted plugin, not only the ones loaded so
    # far: this is the guard that stops a destructive apply from deleting another
    # cloud's resources. Laziness matters for ``--help``/``providers``, not here.
    discover_iac_entrypoints()
    by_plugin = {name: plugin_sources(name) for name in IAC_PLUGINS}
    by_plugin.setdefault(provider, plugin_sources(provider))
    return by_plugin


def _owners(sources: FrozenSet[str], by_plugin: Mapping[str, FrozenSet[str]]) -> Set[str]:
    """Plugins owning a source in ``sources`` that no other plugin emits."""
    owners: Set[str] = set()
    for name, mine in by_plugin.items():
        exclusive = mine - frozenset().union(*(s for n, s in by_plugin.items() if n != name))
        if sources & exclusive:
            owners.add(name)
    return owners


def reconcile_state_key(
    *,
    workdir: Path,
    current: Mapping[str, Any],
    legacy: Mapping[str, Any],
    provider: str,
    env: Mapping[str, str],
    migrate: bool,
    logger: Optional[logging.Logger] = None,
    check_owner: Optional[OwnerCheck] = None,
) -> StateReconciliation:
    """Make sure ``current`` holds this provider's state, moving it from ``legacy``.

    ``workdir`` is the apply's own workdir, already ``tofu init``-ed on
    ``current``: the new key is read there, so an apply whose state is
    already at the new key pays one ``tofu state pull`` and nothing else.
    Only a new key with no state brings the scratch directory (and its
    ``tofu init -plugin-dir``, which installs nothing) in; only a move
    installs, at the plugin's pins.
    ``current`` and ``legacy`` are ``terraform.backend`` blocks
    (:func:`.backend.parse_backend`). Returns what was found; raises
    :class:`StateMigrationError` when the old state cannot be attributed or
    the copy fails or does not verify. ``migrate=False`` reports
    :data:`PENDING` instead of copying. ``check_owner`` raises when the old
    state is another contract's, before anything is copied or read as this one's.
    """
    log = logger or _LOG
    current_dir = Path(workdir)
    now = _pull(current_dir, env)
    if now.exists:
        return StateReconciliation(CURRENT, legacy, current)
    with tempfile.TemporaryDirectory(prefix="fluid-state-") as tmp:
        old = _probe(Path(tmp), legacy, env)
        if not old.exists or not old.resources:
            return StateReconciliation(NOTHING, legacy, current)
        verdict, detail = classify(old.resources, provider)
        if verdict == "other":
            return StateReconciliation(OTHER_PROVIDER, legacy, current, len(old.resources), detail)
        if verdict != "mine":
            raise _ambiguous(legacy, current, detail, provider)
        if check_owner is not None:
            check_owner(old.resources, legacy)
        if not migrate:
            return StateReconciliation(PENDING, legacy, current, len(old.resources))

        return _move_state(
            workdir=current_dir,
            current=current,
            legacy=legacy,
            old=old,
            provider=provider,
            env=env,
            tmp=Path(tmp),
            log=log,
        )


def _move_state(
    *,
    workdir: Path,
    current: Mapping[str, Any],
    legacy: Mapping[str, Any],
    old: StateDoc,
    provider: str,
    env: Mapping[str, str],
    tmp: Path,
    log: logging.Logger,
    encryption: Optional[Mapping[str, Any]] = None,
    over_empty: bool = False,
) -> StateReconciliation:
    """Copy ``legacy``'s state (``old``, just read) to ``current``, once, and check the copy.

    ``workdir`` is the apply's own, initialised on ``current``. The new key is looked at
    again right before the copy, since ``-force-copy`` overwrites; the old object is never
    touched. Shared by the provider's move and the environment's, which may copy over a
    destination that holds a state without resources (``over_empty``).
    """
    # Looked at again right before the copy: -force-copy would overwrite
    # a state another job wrote since the first probe.
    again = _pull(workdir, env)
    if again.resources if over_empty else again.exists:
        if again.resources == old.resources:
            return StateReconciliation(CURRENT, legacy, current)
        raise StateMigrationError(
            "state_migration_raced",
            f"{backend_location(current)} received a different state while this apply "
            f"was about to move {backend_location(legacy)} there; nothing was moved",
        )
    # The copy starts from a directory initialised on the old key, whose
    # module pins the providers the old state names to the plugin's own
    # versions (see the module docstring).
    move_dir = tmp / "move"
    pins = plugin_pins(provider, state_sources(old.resources))
    _write_backend(move_dir, legacy, pins, encryption)
    move_env = data_dir.scratch_env(env, move_dir)
    for backend in (legacy, current):
        if "local" in backend:  # OpenTofu locks both, the old one in a folder of its own
            clear_lock_link(backend["local"]["path"])
    first = runner.tofu_init(str(move_dir), env=move_env)
    if not first.ok:
        raise StateMigrationError(
            "state_migration_failed",
            f"could not initialise on {backend_location(legacy)} to move it: "
            + _tail(first.stderr or first.stdout),
        )
    _write_backend(move_dir, current, pins, encryption)
    init = runner.tofu_init(str(move_dir), env=move_env, force_copy=True)
    if not init.ok:
        raise StateMigrationError(
            "state_migration_failed",
            "`tofu init -force-copy` could not copy the state: "
            + _tail(init.stderr or init.stdout),
        )
    # Verified on content, not lineage: OpenTofu 1.12 writes the copy into
    # an empty destination under a fresh lineage and serial 1 (measured
    # against an S3 backend), so only the resources can be compared.
    moved = _pull(workdir, env)
    if moved.resources != old.resources:
        raise StateMigrationError(
            "state_migration_unverified",
            f"after the copy {backend_location(current)} holds "
            f"{len(moved.resources)} resource(s) that are not the "
            f"{len(old.resources)} copied from {backend_location(legacy)}; the old "
            "object is untouched. The next run would read the copy as its state: check it, "
            "and remove it yourself if it is wrong, before you apply again",
        )
    result = StateReconciliation(MIGRATED, legacy, current, len(old.resources))
    log.warning("state_migrated: %s", result.summary())
    return result


def _ambiguous(
    legacy: Mapping[str, Any], current: Mapping[str, Any], detail: str, provider: str
) -> StateMigrationError:
    return StateMigrationError(
        "state_migration_ambiguous",
        f"{backend_location(legacy)} holds {detail}, and {backend_location(current)} "
        f"holds no state, so it cannot be told whether it is the {provider} apply's "
        "and nothing was moved. Move it yourself (`tofu init -migrate-state` from a "
        "directory configured with the old key), or name the key this apply should "
        "use explicitly in --state-backend / FLUID_STATE_BACKEND",
    )


def _managed_instances(
    resources: Iterable[Mapping[str, Any]],
) -> Iterator[Tuple[Mapping[str, Any], Mapping[str, Any], Any]]:
    """``(resource, instance, id)`` of each managed instance that has a scalar ``id``."""
    for resource in resources:
        if resource.get("mode") != "managed":
            continue
        for instance in resource.get("instances") or ():
            attributes = instance.get("attributes") if isinstance(instance, dict) else None
            object_id = attributes.get("id") if isinstance(attributes, dict) else None
            if object_id not in (None, "") and not isinstance(object_id, (dict, list)):
                yield resource, instance, object_id


def _managed_ids(resources: Iterable[Mapping[str, Any]]) -> FrozenSet[Tuple[str, ...]]:
    """The managed objects a state holds, as ``(module, type, name, index key, id)``.

    Only the ``id`` attribute is read, and only to be compared: nothing else of an
    instance is kept, and no id reaches a message or a log.
    """
    return frozenset(
        (
            str(resource.get("module") or ""),
            str(resource.get("type") or ""),
            str(resource.get("name") or ""),
            json.dumps(instance.get("index_key")),
            str(object_id),
        )
        for resource, instance, object_id in _managed_instances(resources)
    )


def same_lineage(old: StateDoc, other: StateDoc) -> bool:
    """Proof that ``other`` is a copy of ``old``'s state: the same lineage, which a local
    copy keeps."""
    return bool(old.lineage) and old.lineage == other.lineage


def shared_objects(old: StateDoc, other: StateDoc) -> int:
    """How many managed objects ``old`` holds, when ``other`` holds every one of them (same
    address, same id); else 0.

    Evidence, not proof. A remote copy gets a fresh lineage (OpenTofu writes it into an empty
    key, and ``PersistState`` of its remote state refreshes that key, clearing the lineage it
    was given), so a remote copy shows only by its objects. Many ids are names, though, so
    another account or workspace holding the same names looks the same: the operator is told
    and decides. All of them are needed, since one shared grant is not evidence, and a state
    with no managed object that has an id matches nothing.
    """
    wanted = _managed_ids(old.resources)
    return len(wanted) if wanted and wanted <= _managed_ids(other.resources) else 0


def _look_for_copies(
    old: StateDoc,
    siblings: Sequence[Tuple[str, Mapping[str, Any]]],
    env: Mapping[str, str],
    encryption: Optional[Mapping[str, Any]],
) -> Tuple[List[Tuple[str, str]], List[Tuple[str, str, int]], List[str]]:
    """``(proven, alike, unchecked)`` among the sibling environments: those whose state is a
    copy of ``old`` by lineage (``(name, location)``), those that only hold its objects
    (``(name, location, how many)``), and those whose state could not be read (permission,
    encryption), so it cannot be told. A sibling with no state is none of these."""
    proven: List[Tuple[str, str]] = []
    alike: List[Tuple[str, str, int]] = []
    unchecked: List[str] = []
    for name, block in siblings:
        with tempfile.TemporaryDirectory(prefix="fluid-state-") as tmp:
            try:
                doc = _probe(Path(tmp), block, env, encryption)
            except StateMigrationError:
                unchecked.append(name)
                continue
        if not doc.exists:
            continue
        if same_lineage(old, doc):
            proven.append((name, backend_location(block)))
        elif count := shared_objects(old, doc):
            alike.append((name, backend_location(block), count))
    return proven, alike, unchecked


def _owner_taken(
    found: StateReconciliation, holders: Sequence[Tuple[str, str]], provider: str
) -> StateMigrationError:
    names = " and ".join(f"{name} ({place})" for name, place in holders)
    return StateMigrationError(
        "state_env_owner_taken",
        f"{backend_location(found.legacy)} holds {found.resources} resource(s) of the "
        f"{provider} provider, and {names} already holds a copy of it, so it cannot be "
        f"{found.env}'s as well: one state cannot belong to two environments. Nothing was "
        "moved and nothing was planned.",
        {"env": found.env, "holders": [name for name, _ in holders]},
    )


def _owner_unknown(
    found: StateReconciliation,
    provider: str,
    unchecked: Sequence[str],
    alike: Sequence[Tuple[str, str, int]],
    shared: bool = False,
) -> StateMigrationError:
    where, here = backend_location(found.legacy), backend_location(found.current)
    message = (
        f"{where} holds {found.resources} resource(s) of the {provider} provider, and {here}, "
        f"the state of --env {found.env}, holds none. State kept before each environment had "
        "its own location does not say which environment it belongs to, so nothing was moved "
        "and nothing was planned: a plan against the empty location would create every "
        "resource again."
    )
    if shared:
        message += (
            f" {where} holds the state of every contract without a packaging block, so it may be "
            "another contract's: for a contract that never wrote there, the usual answer is "
            "default, which leaves it."
        )
    for name, place, count in alike:
        message += f" The state of {name} ({place}) holds the same {count} object(s) as it."
    if unchecked:
        message += (
            f" The state of {', '.join(unchecked)} could not be read, so it could not be told "
            "whether this state was already copied there."
        )
    return StateMigrationError(
        "state_env_owner_unknown",
        message,
        {
            "env": found.env,
            "old": where,
            "new": here,
            "unchecked": list(unchecked),
            "alike": [name for name, _, _ in alike],
            "shared": shared,
        },
    )


def refuse_undeclared_resources(
    workdir: Path, found: StateReconciliation, env: Mapping[str, str]
) -> None:
    """Refuse ``found.legacy`` unless a plan of this run's module against it destroys nothing.

    It is the location every contract without a packaging block shares, so it may hold
    another contract's resources, another environment's (an overlay names other objects),
    or ones this contract has since removed, which the first apply after a copy would
    destroy. The module and the dependency lock are the apply's own, from ``workdir``,
    on that backend; the plan refreshes nothing, locks nothing and saves nothing
    (:func:`.runner.tofu_plan_check`), so no copy of the state reaches the disk and no
    resource of the state is read from the cloud (a data source the module declares is
    looked up, as in any plan). tfmigrate
    (github.com/minamijoyo/tfmigrate, MIT) gates a state move on a plan with no change;
    here only a delete or a replacement refuses, since creates and updates are the apply's
    ordinary work. Messages give counts and locations, never a resource of the state, and
    never what ``tofu`` printed about the plan, which can name one.
    """
    with tempfile.TemporaryDirectory(prefix="fluid-state-") as tmp:
        scratch = Path(tmp)
        try:
            _module_on(Path(workdir), found.legacy, scratch)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise _shared_unchecked(found, type(exc).__name__) from None
        scratch_env = data_dir.scratch_env(env, scratch)
        init = runner.tofu_init(str(scratch), env=scratch_env)
        if not init.ok:
            # Not what it printed: a diagnostic can quote the module.
            raise _shared_unchecked(found, f"`tofu init` exited {init.returncode}")
        plan = runner.tofu_plan_check(str(scratch), env=scratch_env)
        if not plan.ok:
            raise _shared_unchecked(found, f"the read-only `tofu plan` exited {plan.returncode}")
        undeclared, replaced = runner.planned_removal_counts(plan)
    if undeclared or replaced:
        raise _shared_undeclared(found, undeclared, replaced)


def _shared_undeclared(
    found: StateReconciliation, undeclared: int, replaced: int
) -> StateMigrationError:
    where, here = backend_location(found.legacy), backend_location(found.current)
    parts = []
    if undeclared:
        parts.append(
            f"{undeclared} resource(s) this contract does not declare for --env {found.env} "
            "(another contract's, another environment's, or ones it removed)"
        )
    if replaced:
        parts.append(f"{replaced} resource(s) that a plan of this contract would replace")
    return StateMigrationError(
        "state_env_shared_undeclared",
        f"{where}, which every contract without a packaging block shares, holds "
        + " and ".join(parts)
        + f". Copied to {here}, the next apply of --env {found.env} would destroy them, so "
        "nothing was moved and nothing was planned.",
        {
            "env": found.env,
            "old": where,
            "new": here,
            "undeclared": undeclared,
            "replaced": replaced,
        },
    )


def _module_on(workdir: Path, backend: Mapping[str, Any], scratch: Path) -> None:
    """``workdir``'s module and dependency lock in ``scratch``, with ``backend`` instead."""
    from .module import LOCK_FILE_NAME

    document = json.loads((workdir / "main.tf.json").read_text(encoding="utf-8"))
    document["terraform"]["backend"] = dict(backend)
    (scratch / "main.tf.json").write_text(json.dumps(document), encoding="utf-8")
    lock = workdir / LOCK_FILE_NAME
    if lock.is_file():
        shutil.copyfile(lock, scratch / LOCK_FILE_NAME)


def _shared_unchecked(found: StateReconciliation, why: str) -> StateMigrationError:
    where, here = backend_location(found.legacy), backend_location(found.current)
    return StateMigrationError(
        "state_env_shared_unchecked",
        f"{where}, which every contract without a packaging block shares, could not be "
        "checked for resources this contract does not declare, so nothing was moved to "
        f"{here} and nothing was planned: {why}",
        {"env": found.env, "old": where, "new": here},
    )


def reconcile_env_state(
    *,
    workdir: Path,
    current: Mapping[str, Any],
    sources: Sequence[Mapping[str, Any]],
    siblings: Sequence[Tuple[str, Mapping[str, Any]]],
    provider: str,
    env_name: str,
    owner: Optional[str],
    env: Mapping[str, str],
    migrate: bool,
    unchecked: Sequence[str] = (),
    encryption: Optional[Mapping[str, Any]] = None,
    shared: Optional[Mapping[str, Any]] = None,
    logger: Optional[logging.Logger] = None,
    check_owner: Optional[OwnerCheck] = None,
) -> StateReconciliation:
    """Bring state kept before ``env_name`` had a location of its own along, if it is its.

    ``current`` is the environment's own location, ``workdir`` its workdir already
    initialised on it, ``sources`` the old, environment-less locations in the order they are
    looked at, and ``siblings`` the other environments' locations (``(name, block)``);
    ``unchecked`` names those already known to be unreadable. ``owner`` is the operator's
    answer (``--state-owner-env``): ``env_name`` copies, another name or ``default`` leaves
    the old state untouched and unread, ``None`` is no answer yet. ``encryption`` is the
    run's ``terraform.encryption`` block and its variables, for the scratch directories.
    ``shared``, the one of ``sources`` every contract without packaging shares, is copied
    (or read by a pending dry run) only after :func:`refuse_undeclared_resources`.
    ``check_owner`` raises for an old state that is another contract's, before the question is
    put: which environment it belongs to is then not this contract's to answer.

    In order: a location that already holds resources is used and nothing moves; an answer that
    is not ``env_name`` leaves; then the first old location that was ever written decides
    (what lies behind it was copied from it, so it is stale). Another provider's resources
    are left alone and a state that cannot be attributed is refused, as for the provider's
    move. This provider's resources go to a sibling check first: a sibling whose state is a
    copy by lineage means this environment starts empty (``SIBLING``), or refuses an answer
    that claims the same state again (``state_env_owner_taken``). Without that proof, no
    answer is ``state_env_owner_unknown``, which names the siblings holding the same objects
    as evidence (nothing moved, nothing planned: a plan against the empty location would
    create everything again), and ``env_name`` as the answer copies through
    :func:`_move_state` (``migrate=False``: ``PENDING``).
    """
    log = logger or _LOG
    current_dir = Path(workdir)
    first = sources[0]
    # A state without resources is not the environment's yet: an adoption a dry run takes
    # back leaves one behind, and treating it as "current" would never copy the old state.
    now = _pull(current_dir, env)
    if now.resources:
        return StateReconciliation(CURRENT, first, current, env=env_name)
    left = StateReconciliation(LEFT, first, current, env=env_name, owner=owner or now.answer)
    if owner is None and now.answer:
        return replace(left, recorded=True)
    if owner is not None and owner != env_name:
        if migrate and now.answer != owner:
            _record_answer(current, owner, env, encryption)
        return left
    for source in sources:
        with tempfile.TemporaryDirectory(prefix="fluid-state-") as tmp:
            old = _probe(Path(tmp), source, env, encryption)
            if not old.exists:
                continue
            found = StateReconciliation(NOTHING, source, current, len(old.resources), env=env_name)
            if not old.resources:
                # A GCS backend writes an empty state under a prefix just by being read
                # (its StateMgr persists one when none exists), so an empty one there may be
                # this look's own, and what lies behind it is still looked at.
                if "gcs" in source:
                    continue
                return found
            if same_lineage(old, now):
                # This environment's own copy, emptied since: nothing to ask or copy.
                return replace(found, outcome=CURRENT)
            verdict, detail = classify(old.resources, provider)
            if verdict == "other":
                return replace(found, outcome=OTHER_PROVIDER, detail=detail)
            if verdict != "mine":
                raise _ambiguous(source, current, detail, provider)
            if check_owner is not None:
                check_owner(old.resources, source)
            proven, alike, unread = _look_for_copies(old, siblings, env, encryption)
            if proven:
                if owner == env_name:
                    raise _owner_taken(found, proven, provider)
                return replace(found, outcome=SIBLING, holders=tuple(proven))
            if owner is None:
                raise _owner_unknown(
                    found, provider, [*unchecked, *unread], alike, source == shared
                )
            if source == shared:
                refuse_undeclared_resources(current_dir, found, env)
            if not migrate:
                return replace(found, outcome=PENDING, owner=owner)
            moved = _move_state(
                workdir=current_dir,
                current=current,
                legacy=source,
                old=old,
                provider=provider,
                env=env,
                tmp=Path(tmp),
                log=log,
                encryption=encryption,
                over_empty=True,
            )
            return replace(moved, env=env_name, owner=owner, alike=tuple(alike))
    return StateReconciliation(NOTHING, first, current, env=env_name)


def _changes_no_resource(plan: Mapping[str, Any]) -> bool:
    """True when a ``tofu show -json`` plan leaves every resource as it is."""
    for change in plan.get("resource_changes") or ():
        detail = change.get("change") if isinstance(change, dict) else None
        actions = detail.get("actions") if isinstance(detail, dict) else None
        if actions not in (["no-op"], ["read"]):
            return False
    return True


def _record_answer(
    current: Mapping[str, Any],
    owner: str,
    env: Mapping[str, str],
    encryption: Optional[Mapping[str, Any]],
) -> None:
    """Keep the operator's "leave" answer at the environment's own location: a state holding
    only an output, written by ``tofu`` itself, so a later run is not asked again."""
    with tempfile.TemporaryDirectory(prefix="fluid-state-") as tmp:
        scratch = Path(tmp)
        _write_backend(scratch, current, encryption=encryption, outputs={_ANSWER_OUTPUT: owner})
        env = data_dir.scratch_env(env, scratch)
        result = runner.tofu_init(str(scratch), env=env)
        if result.ok:
            result = runner.tofu_plan(str(scratch), env=env)
        if result.ok:
            # The scratch module declares no resource, so a state that gained some since it was
            # read (an apply of this environment running at the same time) would be planned for
            # destruction: the plan is applied only when it changes no resource. A change after
            # this plan makes it stale, which tofu refuses.
            shown = runner.tofu_show_plan(str(scratch), plan_file="tfplan", env=env)
            if shown is None or not _changes_no_resource(shown):
                raise StateMigrationError(
                    "state_env_answer_unrecorded",
                    f"{backend_location(current)} holds resources now (another run applied this "
                    "environment), so the answer was not written and nothing was planned",
                )
            result = runner.tofu_apply(str(scratch), env=env)
        if not result.ok:
            raise StateMigrationError(
                "state_env_answer_unrecorded",
                f"the answer could not be recorded at {backend_location(current)}, so nothing "
                "was planned: " + _tail(result.stderr or result.stdout),
            )


def _write_backend(
    workdir: Path,
    backend: Mapping[str, Any],
    required_providers: Optional[Mapping[str, Any]] = None,
    encryption: Optional[Mapping[str, Any]] = None,
    outputs: Optional[Mapping[str, str]] = None,
) -> None:
    workdir.mkdir(parents=True, exist_ok=True)
    terraform: Dict[str, Any] = {"backend": dict(backend)}
    if required_providers:
        terraform["required_providers"] = dict(required_providers)
    doc: Dict[str, Any] = {"terraform": terraform}
    if encryption:
        terraform["encryption"] = dict(encryption["encryption"])
        if encryption.get("variables"):
            doc["variable"] = dict(encryption["variables"])
    if outputs:
        doc["output"] = {name: {"value": value} for name, value in outputs.items()}
    (workdir / "main.tf.json").write_text(json.dumps(doc, indent=2), encoding="utf-8")


def plugin_pins(provider: str, sources: Iterable[str]) -> Dict[str, Dict[str, str]]:
    """``provider``'s ``required_providers`` entries for the given ``namespace/type`` sources."""
    from .registry import get_iac_plugin

    wanted = {str(s).lower() for s in sources}
    required = getattr(get_iac_plugin(provider), "required_providers", None) or {}
    return {
        name: dict(spec)
        for name, spec in required.items()
        if str(spec.get("source", "")).lower() in wanted
    }


def _probe(
    tmp: Path,
    backend: Mapping[str, Any],
    env: Mapping[str, str],
    encryption: Optional[Mapping[str, Any]] = None,
) -> StateDoc:
    """``backend``'s state, read with nothing installed (see the module docstring).

    ``tofu init -plugin-dir`` with an empty directory: a state that names a
    provider stops the init after the backend step, and the state is read
    only when the init is shown to have recorded ``backend``. Otherwise a
    plain init in a fresh directory is tried, as before; its failure is the
    error.
    """
    empty = tmp / "no-providers"
    empty.mkdir(parents=True, exist_ok=True)
    probe_dir = tmp / "legacy"
    _write_backend(probe_dir, backend, encryption=encryption)
    probe_env = data_dir.scratch_env(env, probe_dir)
    init = runner.tofu_init(str(probe_dir), env=probe_env, plugin_dir=str(empty))
    if init.ok or records_backend(probe_dir, backend, probe_env):
        return _pull(probe_dir, probe_env)
    plain_dir = tmp / "legacy-plain"
    _write_backend(plain_dir, backend, encryption=encryption)
    plain_env = data_dir.scratch_env(env, plain_dir)
    init = runner.tofu_init(str(plain_dir), env=plain_env)
    if not init.ok:
        raise StateMigrationError(
            "state_migration_probe_failed",
            f"could not read {backend_location(backend)}: " + _tail(init.stderr or init.stdout),
        )
    return _pull(plain_dir, plain_env)


def read_state(workdir: Path, env: Mapping[str, str]) -> StateDoc:
    """The state ``workdir``'s initialised backend holds (``tofu state pull``).

    Raises :class:`StateMigrationError` (``state_migration_probe_failed``)
    when it cannot be read; the error carries stderr only, never the
    document.
    """
    return _pull(Path(workdir), env)


def _pull(workdir: Path, env: Mapping[str, str]) -> StateDoc:
    result = runner.tofu_state_pull(str(workdir), env=env)
    if not result.ok:
        # stderr only: stdout of `state pull` is the state document, whose
        # attributes can hold secrets, and must never reach an error message.
        raise StateMigrationError(
            "state_migration_probe_failed",
            "`tofu state pull` failed: " + (_tail(result.stderr) or f"exit {result.returncode}"),
        )
    return parse_state(result.stdout)


def parse_state(text: str) -> StateDoc:
    """A ``tofu state pull`` document. Empty output is no state."""
    if not (text or "").strip():
        return StateDoc("", 0, ())
    try:
        doc = json.loads(text)
    except json.JSONDecodeError as exc:
        raise StateMigrationError(
            "state_migration_probe_failed", f"`tofu state pull` printed no JSON ({exc.msg})"
        ) from None
    if not isinstance(doc, dict):
        raise StateMigrationError(
            "state_migration_probe_failed", "`tofu state pull` printed JSON that is not a state"
        )
    resources = doc.get("resources") or []
    outputs = doc.get("outputs")
    answer = outputs.get(_ANSWER_OUTPUT) if isinstance(outputs, dict) else None
    return StateDoc(
        lineage=str(doc.get("lineage") or ""),
        serial=int(doc.get("serial") or 0),
        resources=tuple(r for r in resources if isinstance(r, dict)),
        answer=str(answer.get("value") or "") if isinstance(answer, dict) else "",
    )


def recorded_backend(
    workdir: Path, env: Optional[Mapping[str, str]] = None
) -> Optional[Dict[str, Any]]:
    """The backend ``tofu init`` last recorded in ``workdir``, as ``{type: config}``.

    The data directory's ``terraform.tfstate`` keeps it as ``{"backend": {"type": ...,
    "config": {...}}}``; the directory is :func:`.data_dir.data_dir_for` for ``env`` (this
    process's environment when none is given), and a record an older release left in the workdir
    is read when the new directory has none. ``None`` when there is none or it cannot be read.
    """
    text = data_dir.record_text(workdir, os.environ if env is None else env)
    try:
        doc = json.loads(text) if text is not None else None
    except (ValueError, RecursionError):
        return None
    backend = doc.get("backend") if isinstance(doc, dict) else None
    if not isinstance(backend, dict) or not backend.get("type"):
        return None
    config = backend.get("config") if isinstance(backend.get("config"), dict) else {}
    return {str(backend["type"]): config}


def records_backend(
    workdir: Path, backend: Mapping[str, Any], env: Optional[Mapping[str, str]] = None
) -> bool:
    """True when ``workdir``'s recorded backend is ``backend`` (bucket and key/prefix).

    Only the fields forge-cli writes are compared: OpenTofu records every
    backend attribute, most of them null.
    """
    recorded = recorded_backend(workdir, env)
    if not recorded or set(recorded) != set(backend):
        return False
    (kind,) = tuple(backend)
    want = backend[kind] or {}
    have = recorded[kind] or {}
    # A gcs block without a prefix is the bucket's root, which a recorded prefix is not.
    if kind == "gcs" and (have.get("prefix") or "") != (want.get("prefix") or ""):
        return False
    return all(have.get(k) == v for k, v in want.items())


def _tail(text: str, limit: int = 600) -> str:
    """The end of a child's output as message text, masked: a message leaves with the error."""
    from fluid_build.util.masked_values import mask_stored

    text = mask_stored((text or "").strip())
    return text[-limit:] if len(text) > limit else text
