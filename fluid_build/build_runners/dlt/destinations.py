# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Destination introspection for the dlt runner.

Replaces ~200 lines of hardcoded per-destination factories with one ~50-line
introspector that walks dlt's OWN destination spec to discover what fields
each destination's ``credentials_class`` declares — then populates the
matching ``DESTINATION__<PLATFORM>__CREDENTIALS__<FIELD>`` env vars from
FLUID's resolved credentials. dlt itself picks the auth flow (password vs
keypair vs OAuth) based on which fields end up populated.

Adding support for a new dlt destination = ZERO code here. The dlt SDK's
destination class is read at runtime; new destinations work as soon as
they ship in dlt.

Per /borrow-before-build receipts:
- dlt's own credential resolution chain handles env→TOML→vault → SDK auth
  flow detection. We just bridge FLUID-canonical naming to dlt's namespace.
  Docs: https://dlthub.com/docs/general-usage/credentials/setup
- Pydantic-settings (in fluid_build.build_runners._credentials) handles
  the operator-side layered config (init→env→.env→secrets-dir→defaults).
  Docs: https://docs.pydantic.dev/latest/concepts/pydantic_settings/

Forge-cli-owned surface: the per-platform field-name aliases below
(FLUID-canonical → dlt-SDK-canonical, when they differ).
"""

from __future__ import annotations

import glob
import hashlib
import itertools
import json
import logging
import os
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Tuple

from fluid_build._gcp_project import TOFU_PROJECT_ENV

from .._credentials import register_engine_introspector

LOG = logging.getLogger("fluid.acquire.dlt.destinations")

# What the bridge wrote into ``os.environ``: name -> (the value before, the
# value written). The dlt runner puts it back before the next build takes its
# snapshot of the environment (:func:`undo_bridge_writes`), and never counts a
# variable still holding the bridge's value as one the operator exported
# (:func:`bridge_writes`): a later build in the same process (``fluid apply``
# runs its builds in a loop) would otherwise take the bridge's copy of a
# project's host for the operator's own and let dlt complete it with the
# operator's password.
_BRIDGE_WRITES: Dict[str, Tuple[Optional[str], str]] = {}


def bridge_writes() -> Dict[str, str]:
    """The variables the bridge set and has not put back, with the value it wrote."""
    return {name: written for name, (_, written) in _BRIDGE_WRITES.items()}


def undo_bridge_writes() -> None:
    """Put back what the bridge set in ``os.environ``: a variable that still
    holds the bridge's value gets its value from before (unset, or blank); one
    set to something else since keeps it."""
    for name, (before, written) in list(_BRIDGE_WRITES.items()):
        if os.environ.get(name) != written:
            continue
        if before is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = before
    _BRIDGE_WRITES.clear()


def set_until_the_next_build(name: str, value: str) -> None:
    """Set ``name`` for this build, unless the operator did. A blank value is none."""
    before = os.environ.get(name)
    if not (before or "").strip():
        _BRIDGE_WRITES[name] = (before, value)
        os.environ[name] = value


def operator_value(section: str, pipeline_name: str, field: str) -> Optional[str]:
    """What dlt already finds for ``field`` of the destination ``section``, in a variable of its own
    or in its files. Asked before forge writes any. In dlt's order: behind the pipeline's name
    first, the variables before the files, and there under the destination, under ``destination``
    and by itself. The bare variable (``PROJECT_ID``, ``LOCATION``) does not count: other programs
    set it too."""
    places = (("destination", section), ("destination",), ())
    try:
        import dlt

        files = [p for p in dlt.config.config_providers if p.name != "Environment Variables"]
    except Exception as exc:  # noqa: BLE001 - dlt reports its own files when it reads them
        LOG.debug("dlt files not read for %r: %s", section, type(exc).__name__)
        files = []
    for prefix in (pipeline_name, None):
        for place in places if prefix else places[:2]:
            name = "__".join([*([prefix] if prefix else []), *place, field]).upper()
            value = os.environ.get(name, "").strip()
            if value:
                return value
        for provider, place in itertools.product(files, places):
            found = provider.get_value(field, str, prefix, *place)[0]
            if found:
                return str(found)
    return None


def use_for_dlt(section: str, pipeline_name: str, field: str, value: str) -> None:
    """Set ``field`` of the destination ``section`` to ``value`` for this build, also when it is
    from a file of dlt: dlt reads the bare variable before its files. It takes a blank variable for
    a value, so one behind the pipeline's name gets ``value`` too."""
    head, key = f"DESTINATION__{section.upper()}__", field.upper()
    for place in (head, "DESTINATION__", ""):
        name = f"{pipeline_name.upper()}__{place}{key}"
        if name in os.environ:
            set_until_the_next_build(name, value)
    set_until_the_next_build(f"{head}{key}", value)


#: Read after OpenTofu's variables, as before for a ``bigquery`` platform.
_OLDER_PROJECT_ENV = ("GCP_PROJECT", "BIGQUERY_PROJECT", "PROJECT_ID")


def bigquery_project(binding: Mapping[str, Any]) -> Optional[str]:
    """The project dlt writes to for ``binding``: its own when it is on Google Cloud, else the
    environment's. Never the one the credentials belong to."""
    from fluid_build.iac.provider_match import is_cloud

    location = binding.get("location") if is_cloud(binding, "gcp") else None
    named = location.get("project") if isinstance(location, Mapping) else None
    names = (*TOFU_PROJECT_ENV, *_OLDER_PROJECT_ENV)
    values = (str(named or ""), *(os.environ.get(name, "") for name in names))
    return next((value.strip() for value in values if value.strip()), None)


def place_folder(project: Optional[str], region: Optional[str], dataset: str) -> str:
    """The name of the working folder for one BigQuery place. dlt keeps the position of an
    incremental load there, and rows a failed run did not load: with the folder of another place,
    only newer rows would arrive, or rows of the other one."""
    place = [project or "", (region or "US").lower(), dataset]
    return f"bigquery-{hashlib.sha256(json.dumps(place).encode('utf-8')).hexdigest()[:10]}"


def working_folder(root: Path, place: str, pipeline_name: str) -> Tuple[Path, str]:
    """``(folder, "")`` for dlt's data of this build, or ``(folder, why)`` when it cannot go on.

    Before there was one folder for each place, a build worked in ``root``, or in the folder of
    the first dlt build of its run. dlt fetches its position from the destination into the new
    one. It does not when the operator switched that off: then the position is only in the old
    folder. The build stays in its own, and does not take over one of another build: two in one
    folder load each other's rows. Not to be called before the project's own dlt settings are
    refused: dlt reads them here."""
    folder, own = root / place, root / "pipelines" / pipeline_name
    here = folder / "pipelines" / pipeline_name
    if here.exists():
        return folder, ""
    others = root.parent.glob(f"*/pipelines/{glob.escape(pipeline_name)}")
    shared = []
    for earlier in [own] if own.exists() else sorted(others):
        try:
            restores, pending = _left_in(earlier)
        except Exception as exc:  # noqa: BLE001 - whatever dlt finds wrong with it
            return folder, f"dlt cannot read {earlier}, where this build worked before: {exc}"
        if pending and (restores or earlier != own):
            here.parent.mkdir(parents=True, exist_ok=True)
            return folder, (
                f"an earlier run left rows in {earlier} that it did not load. If they are of this "
                f"build and it still writes to the same project, region and dataset, move that "
                f"folder to {here}, and the next run loads them. If they are of another build, run "
                f"that one first. If you do not need them, delete the folder"
            )
        if not restores and earlier == own:
            return root, ""
        if not restores:
            shared.append(str(earlier))
    if shared:
        own.parent.mkdir(parents=True, exist_ok=True)
        return folder, (
            f"dlt's restore_from_destination is off, so the position of this build is only in a "
            f"working folder, and it has none of its own. The dlt builds of one run shared a "
            f"folder before: {', '.join(shared)}. If this build has run before, copy the one it "
            f"worked in last to {own}. If it never ran, create that folder empty"
        )
    return folder, ""


def _left_in(earlier: Path) -> Tuple[bool, bool]:
    """Whether dlt fetches the position of the pipeline in ``earlier`` from its destination, and
    whether rows are left there that it did not load."""
    import dlt

    # Looked at only: with dlt's dev_mode the pipeline would empty the folder.
    before = dlt.pipeline(
        pipeline_name=earlier.name, pipelines_dir=str(earlier.parent), dev_mode=False
    )
    try:
        return bool(before.config.restore_from_destination), bool(before.has_pending_data)
    finally:
        before.deactivate()


def no_bigquery_project(name: str) -> str:
    """Why a build into the BigQuery destination ``name`` stops when nothing names the project."""
    return (
        f"nothing names the project for dlt's destination {name!r}. Set binding.location.project "
        f"or one of {', '.join((*TOFU_PROJECT_ENV, *_OLDER_PROJECT_ENV))}. The project of your "
        "credentials is not used"
    )


# FLUID-canonical → dlt-SDK-canonical field-name aliases. Only listed when
# the names differ; most fields are 1:1 (username, password, database,
# warehouse, role, project_id, …). One entry per platform — small and
# easy to extend when a new dlt destination has a quirky field name.
_FLUID_TO_DLT_FIELD: Dict[str, Dict[str, str]] = {
    "snowflake": {
        # FLUID's SNOWFLAKE_ACCOUNT → dlt's snowflake spec calls it 'host'.
        "account": "host",
        # FLUID's user → dlt's snowflake spec uses 'username'.
        "user": "username",
    },
    "redshift": {
        "user": "username",
    },
    "postgres": {
        "user": "username",
    },
    "bigquery": {
        # google_application_credentials path → dlt expects parsed JSON
        # private_key + client_email; expanded by _expand_bigquery_sa() below
        # rather than a direct field rename.
    },
    # Add more as new dlt destinations are demoed:
    # "databricks": {...},
    # "mssql": {...},
}


def _value_for_dlt_field(platform: str, dlt_field: str, fluid_credentials: Dict[str, Any]) -> Any:
    """Return the FLUID-resolved value to plug into a given dlt SDK field.

    Looks up the reverse alias (dlt field → FLUID field) — most fields
    are 1:1 so the dlt name IS the FLUID name. For platform-specific
    quirks the alias table above maps explicitly.
    """
    aliases = _FLUID_TO_DLT_FIELD.get(platform.lower(), {})
    # Reverse lookup: which FLUID field maps to this dlt field?
    for fluid_name, dlt_name in aliases.items():
        if dlt_name == dlt_field and fluid_name in fluid_credentials:
            return fluid_credentials[fluid_name]
    # Fallback: same name in both
    return fluid_credentials.get(dlt_field)


def _expand_bigquery_service_account(fluid_credentials: Dict[str, Any]) -> None:
    """If GOOGLE_APPLICATION_CREDENTIALS is a SA JSON path, expand it into
    the ``private_key`` + ``client_email`` fields dlt's bigquery destination
    expects, in-place on the credentials dict.

    google.auth itself does this transparently for ADC; dlt's destination
    config layer wants the parsed values. This is the one place where
    a path needs unwrapping into individual fields.
    """
    sa_path = fluid_credentials.get("google_application_credentials")
    if not sa_path:
        return
    try:
        import json

        sa_text = Path(sa_path).expanduser().read_text(encoding="utf-8")
        sa = json.loads(sa_text)
    except (OSError, json.JSONDecodeError) as exc:
        LOG.debug("BigQuery SA expansion skipped (will let google.auth handle it): %s", exc)
        return
    fluid_credentials.setdefault("private_key", sa.get("private_key"))
    fluid_credentials.setdefault("client_email", sa.get("client_email"))
    if not fluid_credentials.get("project_id"):
        fluid_credentials["project_id"] = sa.get("project_id")


def _credentials_class(platform: str) -> Any:
    """dlt's credentials class for the destination ``platform``, or ``None``.

    ``destination.spec()`` returns a ``DestinationClientConfiguration``;
    ``.credentials_type()`` is a CLASSMETHOD (not an attribute) that returns
    the credentials class — confirmed via dlt source. Older API used a
    ``credentials_class`` attribute; we try both.
    """
    import dlt

    dest_factory = getattr(dlt.destinations, platform.lower(), None)
    if dest_factory is None:
        return None
    spec = dest_factory().spec()
    cred_class = None
    # Newer dlt (1.x): spec.credentials_type() is a classmethod.
    ct = getattr(spec, "credentials_type", None)
    if callable(ct):
        try:
            cred_class = ct()
        except TypeError:
            # Some dlt versions need it called on the class
            cred_class = ct
    # Older dlt: spec.credentials_class attribute.
    if cred_class is None or not isinstance(cred_class, type):
        cred_class = getattr(spec, "credentials_class", None)
    return cred_class


@register_engine_introspector("dlt")
def _dlt_introspect(
    *,
    platform: str,
    credentials: Dict[str, Any],
    binding: Dict[str, Any],
    contract: Dict[str, Any],
    product_id: str,
) -> None:
    """Bridge FLUID-resolved credentials → ``DESTINATION__<X>__CREDENTIALS__*``.

    Walks dlt's OWN ``destination().spec().credentials_class`` to discover
    the field names dlt expects, then sets each as an env var (where the
    operator hasn't already exported one — operator overrides always win).

    Returns ``None``; dlt reads the env vars itself when ``pipeline.run``
    constructs the destination client. dlt picks the auth flow (password,
    keypair, OAuth) based on which fields end up populated. What it sets is
    recorded for :func:`undo_bridge_writes`.
    """
    try:
        import dlt
    except ImportError:
        LOG.warning("dlt not installed; cannot introspect destination credentials")
        return

    # BigQuery quirk: SA JSON path needs unwrapping.
    if platform.lower() == "bigquery":
        _expand_bigquery_service_account(credentials)

    # Discover the destination's required fields via dlt's own spec.
    try:
        if getattr(dlt.destinations, platform.lower(), None) is None:
            LOG.warning(
                "dlt has no destination named %r; skipping credential bridge",
                platform,
            )
            return
        cred_class = _credentials_class(platform)
        if cred_class is None:
            LOG.debug("dlt destination %r has no credentials class; skipping", platform)
            return
        # Field-name discovery — works for dataclasses (current dlt) and
        # pydantic models (future dlt). Filter out dunder/internal fields.
        if hasattr(cred_class, "__dataclass_fields__"):
            sdk_fields = [f for f in cred_class.__dataclass_fields__ if not f.startswith("_")]
        elif hasattr(cred_class, "model_fields"):
            sdk_fields = [f for f in cred_class.model_fields if not f.startswith("_")]
        elif hasattr(cred_class, "__fields__"):
            sdk_fields = [f for f in cred_class.__fields__ if not f.startswith("_")]
        else:
            LOG.debug("Could not introspect fields for %r; skipping", platform)
            return
    except Exception as exc:  # noqa: BLE001 — defensive across dlt versions
        LOG.debug("dlt destination introspection failed for %r: %s", platform, exc)
        return

    # Set DESTINATION__<PLATFORM>__CREDENTIALS__<FIELD> for each discovered field.
    # setdefault semantics: operator-set env vars always win.
    platform_upper = platform.upper()
    for sdk_field in sdk_fields:
        value = _value_for_dlt_field(platform, sdk_field, credentials)
        if value is None or value == "":
            continue
        env_var = f"DESTINATION__{platform_upper}__CREDENTIALS__{sdk_field.upper()}"
        if not os.environ.get(env_var):
            # what is there now, unset or blank: an earlier copy of the
            # bridge's is gone, or it would be set
            _BRIDGE_WRITES[env_var] = (os.environ.get(env_var), str(value))
            os.environ[env_var] = str(value)
