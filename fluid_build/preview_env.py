# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Preview environments: the reserved ``pr-<number>`` names, preview database names, and the
record ``fluid preview create`` writes.

A preview is a private copy of a product's Snowflake schemas, made for one pull request in a
database of its own, ``<SOURCE>__PR_<number>``. The environment names ``pr-<number>`` are kept
for previews: an overlay or ``--env`` of that shape is refused, so an apply meant for a preview
can never fall back to the base contract and reach the databases the base binds.

The record, ``.fluid/previews/<product>/pr-<number>.json`` in the project folder, holds names only:
the source and preview databases, the cloned schemas, the tag home, the reviewer roles, when
the preview expires and whether its privacy step finished. It is checked on every read: a
preview database must be its source's name and the number, never a source itself.

Stdlib only, so the contract loader can import it.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple, Union

#: Any spelling of ``pr-<digits>``, whatever its case: kept for previews.
_RESERVED = re.compile(r"pr-[0-9]+", re.IGNORECASE)

#: The one spelling that names a preview: lower case, no leading zero, at most nine digits.
_CANONICAL = re.compile(r"pr-([1-9][0-9]{0,8})")

#: A Snowflake name forge creates unquoted, so it folds to itself.
_UNQUOTED = re.compile(r"[A-Z_][A-Z0-9_$]*")

#: ``<SOURCE>__PR_<number>``.
_PREVIEW_NAME = re.compile(r"([A-Z_][A-Z0-9_$]*?)__PR_([1-9][0-9]{0,8})")

#: Snowflake identifiers stop at 255 characters.
_MAX_NAME = 255

#: The ttl a preview may have: an hour to two weeks (its storage is billed to the source).
_MIN_TTL = timedelta(hours=1)
_MAX_TTL = timedelta(days=14)
_TTL = re.compile(r"([1-9][0-9]{0,3})([hd])")

#: The privacy step's states: ``pending`` until it has run, ``done`` once every copied grant is
#: revoked and the reviewers hold only what they hold on the source, ``failed`` when it stopped.
PRIVACY_STATES = ("pending", "done", "failed")

RECORD_FORMAT = 1


def is_reserved_env(name: Any) -> bool:
    """True for ``pr-<digits>`` in any case: an environment name kept for previews."""
    return isinstance(name, str) and _RESERVED.fullmatch(name) is not None


def preview_number(name: Any) -> Optional[int]:
    """The pull request number of a canonical preview name (``pr-7`` gives 7), else ``None``."""
    if not isinstance(name, str):
        return None
    found = _CANONICAL.fullmatch(name)
    return int(found.group(1)) if found else None


def reserved_env_refusal(name: str, where: str) -> str:
    """The sentence that refuses a reserved environment name given at ``where``; the name,
    from the command line, is spelled (:func:`fluid_build._errors.spell`)."""
    from fluid_build._errors import spell

    return (
        f"{where} '{spell(name)}' is reserved: environment names of the form pr-<number> name preview "
        "databases made by fluid preview create, so a contract overlay or an environment of "
        "that name is never read. Name the environment otherwise."
    )


def _check_pr(pr: Any) -> int:
    if isinstance(pr, bool) or not isinstance(pr, int) or not 1 <= pr <= 999_999_999:
        raise ValueError(f"{pr!r} is not a pull request number (1 to 999999999)")
    return pr


def check_unquoted(name: Any, what: str) -> str:
    """``name`` when it is an upper-case unquoted Snowflake name, else ``ValueError``."""
    if not isinstance(name, str) or _UNQUOTED.fullmatch(name) is None or len(name) > _MAX_NAME:
        raise ValueError(
            f"{what} {name!r} is not an upper-case unquoted Snowflake name "
            "(letters, digits, '_' and '$', starting with a letter or '_')"
        )
    return name


_check_unquoted = check_unquoted


def preview_database_name(source: str, pr: int) -> str:
    """``<SOURCE>__PR_<number>``, the database a preview of ``source`` lives in."""
    _check_unquoted(source, "The source database")
    name = f"{source}__PR_{_check_pr(pr)}"
    if len(name) > _MAX_NAME:
        raise ValueError(
            f"The preview database of {source} would have {len(name)} characters; "
            f"Snowflake takes at most {_MAX_NAME}."
        )
    return name


def parse_preview_database_name(name: Any) -> Optional[Tuple[str, int]]:
    """``(source, number)`` of a preview database name, else ``None``."""
    if not isinstance(name, str):
        return None
    found = _PREVIEW_NAME.fullmatch(name)
    if found is None:
        return None
    return found.group(1), int(found.group(2))


def parse_ttl(text: str) -> timedelta:
    """``72h`` or ``3d``: between one hour and fourteen days."""
    found = _TTL.fullmatch(text or "")
    ttl = None
    if found:
        amount = int(found.group(1))
        ttl = timedelta(hours=amount) if found.group(2) == "h" else timedelta(days=amount)
    if ttl is None or not _MIN_TTL <= ttl <= _MAX_TTL:
        raise ValueError(f"--ttl {text!r} must be between 1h and 14d (for example 72h or 3d)")
    return ttl


def _utc_text(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _utc(text: Any, what: str) -> datetime:
    if not isinstance(text, str):
        raise ValueError(f"The record's {what} is missing")
    try:
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        raise ValueError(f"The record's {what} {text!r} is not a UTC time") from None


@dataclass(frozen=True)
class PreviewDatabase:
    """One source database and the preview database its schemas are cloned into."""

    source: str
    preview: str
    schemas: Tuple[str, ...]


@dataclass(frozen=True)
class PreviewRecord:
    """What ``fluid preview create`` made for one pull request. Names only."""

    pr: int
    from_env: Optional[str]
    contract_id: str
    created_at: datetime
    expires_at: datetime
    at: Optional[str]
    role: str
    reviewer_roles: Tuple[str, ...]
    tag_home: Tuple[str, str]
    databases: Tuple[PreviewDatabase, ...]
    privacy: str = "pending"
    reviewer_grants: Tuple[Tuple[str, str, str], ...] = ()
    external_calls: Tuple[str, ...] = ()
    views_reading_source: Tuple[str, ...] = ()
    semantic_views_reading_source: Tuple[str, ...] = ()
    not_cloned: Tuple[str, ...] = ()
    seconds: Optional[float] = None
    notes: Tuple[str, ...] = field(default=())

    @property
    def env(self) -> str:
        return f"pr-{self.pr}"

    def preview_of(self, source: str) -> Optional[str]:
        for database in self.databases:
            if database.source == source:
                return database.preview
        return None

    @property
    def sources(self) -> Tuple[str, ...]:
        return tuple(database.source for database in self.databases)

    @property
    def previews(self) -> Tuple[str, ...]:
        return tuple(database.preview for database in self.databases)

    def validate(self) -> "PreviewRecord":
        """Raise ``ValueError`` unless every name is what create would have written."""
        _check_pr(self.pr)
        if self.from_env is not None and is_reserved_env(self.from_env):
            raise ValueError(f"The record's from_env {self.from_env!r} is itself a preview name")
        if self.privacy not in PRIVACY_STATES:
            raise ValueError(
                f"The record's privacy state {self.privacy!r} is not one of {PRIVACY_STATES}"
            )
        if not self.databases:
            raise ValueError("The record names no database")
        _check_unquoted(self.role, "The record's role")
        for role in self.reviewer_roles:
            _check_unquoted(role, "The record's reviewer role")
        for part in self.tag_home:
            _check_unquoted(part, "The record's tag home")
        seen: Dict[str, str] = {}
        sources = {database.source for database in self.databases}
        for database in self.databases:
            expected = preview_database_name(database.source, self.pr)
            if database.preview != expected:
                raise ValueError(
                    f"The record's preview database {database.preview!r} is not the preview of "
                    f"{database.source} for pr-{self.pr} ({expected})"
                )
            if database.preview in sources:
                raise ValueError(f"The record names {database.preview} as a source and a preview")
            if database.source in seen:
                raise ValueError(f"The record names the source {database.source} twice")
            seen[database.source] = database.preview
            if not database.schemas:
                raise ValueError(f"The record clones no schema of {database.source}")
            for schema in database.schemas:
                _check_unquoted(schema, f"The record's schema of {database.source}")
        if self.expires_at <= self.created_at:
            raise ValueError("The record expires before it was made")
        return self

    def to_document(self) -> Dict[str, Any]:
        return {
            "format": RECORD_FORMAT,
            "pr": self.pr,
            "env": self.env,
            "from_env": self.from_env,
            "contract_id": self.contract_id,
            "created_at": _utc_text(self.created_at),
            "expires_at": _utc_text(self.expires_at),
            "at": self.at,
            "role": self.role,
            "reviewer_roles": list(self.reviewer_roles),
            "tag_home": {"database": self.tag_home[0], "schema": self.tag_home[1]},
            "databases": [
                {"source": d.source, "preview": d.preview, "schemas": list(d.schemas)}
                for d in self.databases
            ],
            "privacy": self.privacy,
            "reviewer_grants": [
                {"role": role, "object": name, "kind": kind}
                for role, name, kind in self.reviewer_grants
            ],
            "external_calls": list(self.external_calls),
            "views_reading_source": list(self.views_reading_source),
            "semantic_views_reading_source": list(self.semantic_views_reading_source),
            "not_cloned": list(self.not_cloned),
            "seconds": self.seconds,
            "notes": list(self.notes),
        }

    @classmethod
    def from_document(cls, document: Mapping[str, Any]) -> "PreviewRecord":
        if not isinstance(document, Mapping) or document.get("format") != RECORD_FORMAT:
            raise ValueError(f"The record is not a preview record of format {RECORD_FORMAT}")
        try:
            home = document["tag_home"]
            return cls(
                pr=document["pr"],
                from_env=document.get("from_env"),
                contract_id=str(document["contract_id"]),
                created_at=_utc(document.get("created_at"), "created_at"),
                expires_at=_utc(document.get("expires_at"), "expires_at"),
                at=document.get("at"),
                role=document["role"],
                reviewer_roles=tuple(document.get("reviewer_roles") or ()),
                tag_home=(home["database"], home["schema"]),
                databases=tuple(
                    PreviewDatabase(d["source"], d["preview"], tuple(d["schemas"]))
                    for d in document["databases"]
                ),
                privacy=document.get("privacy", "pending"),
                reviewer_grants=tuple(
                    (g["role"], g["object"], g["kind"])
                    for g in document.get("reviewer_grants") or ()
                ),
                external_calls=tuple(document.get("external_calls") or ()),
                views_reading_source=tuple(document.get("views_reading_source") or ()),
                semantic_views_reading_source=tuple(
                    document.get("semantic_views_reading_source") or ()
                ),
                not_cloned=tuple(document.get("not_cloned") or ()),
                seconds=document.get("seconds"),
                notes=tuple(document.get("notes") or ()),
            ).validate()
        except (KeyError, TypeError) as exc:
            raise ValueError(f"The record is incomplete: {exc}") from None


def _contract_folder(contract_id: str) -> str:
    """The record folder of one product: its id made safe for a file name, and a short digest
    of the id, so two ids that read alike never share a folder."""
    if not isinstance(contract_id, str) or not contract_id:
        raise ValueError("A preview record belongs to a contract with an id")
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", contract_id)[:80]
    digest = hashlib.sha256(contract_id.encode("utf-8")).hexdigest()[:8]
    return f"{safe}-{digest}"


def records_dir(project: Union[str, Path], contract_id: Optional[str] = None) -> Path:
    """``.fluid/previews`` in the project, or the folder of one product's records in it."""
    folder = Path(project) / ".fluid" / "previews"
    return folder if contract_id is None else folder / _contract_folder(contract_id)


def record_path(project: Union[str, Path], contract_id: str, pr: int) -> Path:
    return records_dir(project, contract_id) / f"pr-{_check_pr(pr)}.json"


def save_record(project: Union[str, Path], record: PreviewRecord) -> Path:
    """Write ``record`` (mode 0600, replaced in one step) and return its path."""
    record.validate()
    path = record_path(project, record.contract_id, record.pr)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(record.to_document(), indent=2, sort_keys=True) + "\n"
    handle, temporary = tempfile.mkstemp(prefix=".pr-", dir=str(path.parent))
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            out.write(text)
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except BaseException:
        if os.path.exists(temporary):
            os.unlink(temporary)
        raise
    return path


def _read(path: Path, contract_id: Optional[str], pr: int) -> PreviewRecord:
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"{path} cannot be read: {exc}") from None
    if not isinstance(document, Mapping) or (document.get("pr"), document.get("env")) != (
        pr,
        f"pr-{pr}",
    ):
        raise ValueError(f"{path} is the record of another preview than pr-{pr}")
    record = PreviewRecord.from_document(document)
    if contract_id is not None and record.contract_id != contract_id:
        raise ValueError(f"{path} is the record of another product than {contract_id}")
    return record


def load_record(project: Union[str, Path], contract_id: str, pr: int) -> Optional[PreviewRecord]:
    """The record of preview ``pr`` of product ``contract_id``, ``None`` when there is none;
    ``ValueError`` when it is not one ``fluid preview create`` could have written."""
    path = record_path(project, contract_id, pr)
    if not path.is_file():
        return None
    return _read(path, contract_id, pr)


def list_records(
    project: Union[str, Path], contract_id: Optional[str] = None
) -> Tuple[List[PreviewRecord], List[str]]:
    """``(readable records, problems)``: of one product, or of every product in the project
    (``contract_id`` ``None``), by product and number. A record that cannot be read is named in
    ``problems`` and left out, so it never blocks the others."""
    found: List[PreviewRecord] = []
    problems: List[str] = []
    root = records_dir(project)
    if not root.is_dir():
        return found, problems
    folders = (
        [records_dir(project, contract_id)]
        if contract_id is not None
        else sorted(p for p in root.iterdir() if p.is_dir())
    )
    for folder in folders:
        if not folder.is_dir():
            continue
        for path in sorted(folder.glob("pr-*.json")):
            number = preview_number(path.stem)
            if number is None:
                continue
            try:
                found.append(_read(path, contract_id, number))
            except ValueError as exc:
                problems.append(str(exc))
    return sorted(found, key=lambda r: (r.contract_id, r.pr)), problems


def delete_record(project: Union[str, Path], contract_id: str, pr: int) -> bool:
    """Remove the record of preview ``pr`` of product ``contract_id``; True when there was one."""
    path = record_path(project, contract_id, pr)
    if path.is_file():
        path.unlink()
        return True
    return False


def names_of(records: Sequence[PreviewRecord]) -> Tuple[Set[str], Set[str]]:
    """``(sources, previews)`` across ``records``."""
    sources: Set[str] = set()
    previews: Set[str] = set()
    for record in records:
        sources.update(record.sources)
        previews.update(record.previews)
    return sources, previews
