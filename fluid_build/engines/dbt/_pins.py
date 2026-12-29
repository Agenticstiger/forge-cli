# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Which models of a project folder build a declared Snowflake table, before and after a run of
the generator (``_old_project`` asks the same before dbt runs).

forge ties such a model to its table in ``schema.yml`` or, for a modelling layout, in
``dbt_project.yml``, and lists it in the ``generate_schema_name`` macro. A run writes these files
again and deletes no model, so a model it does not write can lose its tie: that of another build
or contract, or one the same build wrote before. For a table with grants or policies such a run
stops."""

from __future__ import annotations

import logging
import posixpath
import re
from pathlib import Path
from typing import Any, Container, Dict, FrozenSet, Iterator, Mapping, Optional, Set, Tuple

import yaml

from fluid_build.util.contract import get_build_engine, get_expose_id, get_exposes
from fluid_build.util.dbt_engine import GENERATED_SCHEMA_YML, is_dbt_engine

from ._exposes import _dbt_writers, _starts_with
from ._placeholder import CALL

logger = logging.getLogger(__name__)

_SCHEMA_YML = GENERATED_SCHEMA_YML
_LISTED = re.compile(r"set pinned = \[(.*)\] -%\}")
#: The lines, but comments, of a mart nobody has filled in yet: a placeholder without rows, or, by
#: an earlier forge, one row of NULLs or of ``dual``.
_EMPTY_MART = re.compile(
    r"""\{\{\ config\([^{}]*\)\ \}\}|select
    |cast\(null\ as\ (?:(?!\ as\ ).)+\)\ as\ (?:\w+|"(?:[^"]|"")*"|`[^`]*`|\[[^\]]*\]),?
    |from\ dual|from\ \{\{\ ref\('[^']*'\)\ \}\}|1\ as\ placeholder|limit\ 0""",
    re.VERBOSE,
)
#: dbt's file name for a version of a model: ``<model>_v<n>``.
_VERSION = re.compile(r"_v\d[\w.]*\Z")


def pinned_models(macro: str) -> FrozenSet[str]:
    """The models that the text of a generated ``generate_schema_name`` macro lists."""
    found = _LISTED.search(macro)
    return frozenset(re.findall(r"'([^']*)'", found.group(1))) if found else frozenset()


def _text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, ValueError):  # not there, or not text
        return ""


def _tied_in_schema(text: str) -> FrozenSet[str]:
    """The models that a generated ``schema.yml`` ties to a table, itself or in a version; none
    when it was edited into another shape."""
    try:
        models = (yaml.safe_load(text) or {}).get("models") or []
        return frozenset(
            str(model["name"])
            for model in models
            if any("alias" in (m.get("config") or {}) for m in (model, *model.get("versions", ())))
        )
    except (yaml.YAMLError, LookupError, AttributeError, TypeError, ValueError, RecursionError):
        return frozenset()


def _is_empty_mart(text: str) -> bool:
    lines = [line.strip() for line in text.splitlines()]
    code = [line for line in lines if line and not line.startswith("--")]
    if CALL in code and code[-1] == "limit 0":
        code = [line for line in code if line not in (CALL, "*")]
    if "from dual" in code:  # an expose without a schema
        code = [line for line in code if line != "*"]
    return bool(code) and all(_EMPTY_MART.fullmatch(line) for line in code)


class FolderPins:
    """The models in ``project`` and their ties, as they are before ``build`` is generated there."""

    def __init__(
        self,
        contract: Mapping[str, Any],
        build: Mapping[str, Any],
        project: Optional[Path],
        *,
        own_folder: bool = False,
    ) -> None:
        from fluid_build.iac.providers.snowflake_platform import build_writes

        from .schema_yml import _SCHEMA_NAME_MACRO_PATH

        self._contract, self._build = contract, build
        self._macro = _SCHEMA_NAME_MACRO_PATH
        self._writers: Dict[str, str] = {}
        self._project = project or Path()
        self._had_macro = (self._project / self._macro).is_file()
        self._before: FrozenSet[str] = frozenset()
        self._in_schema: FrozenSet[str] = frozenset()
        self._there: Dict[str, Tuple[str, Path]] = {}
        if project is None or not (project / "models").is_dir():
            return
        # Asked only here: it costs a question for each expose and build.
        self._writers = {
            expose_id: writer
            for expose_id, writer in _dbt_writers(contract, build, own_folder).items()
            if build_writes(contract, self._named(writer), expose_id)
        }
        self._before = frozenset(
            name.upper() for name in pinned_models(_text(project / self._macro))
        )
        if self._before:
            in_schema = _tied_in_schema(_text(project / _SCHEMA_YML))
            self._in_schema = frozenset(name.upper() for name in in_schema)
        models = [p for p in (project / "models").rglob("*") if p.suffix in (".sql", ".py")]
        # Upper case, as the disk may not tell two names apart. A version's file is named
        # <model>_v<n>; it counts as the model's where there is no file of that name.
        named = [(path.stem, path) for path in sorted(models)]
        named += [(_VERSION.sub("", name), path) for name, path in named]
        for name, path in named:
            self._there.setdefault(name.upper(), (path.relative_to(project).as_posix(), path))

    def tied_again(self, files: Container[str]) -> FrozenSet[str]:
        """The exposes whose model, by another dbt build with the same ``repository``, is here
        and none of ``files``, those of this run: it writes their tie too. An empty mart that
        never had one gets none, as dbt would put its row of NULLs in the place of the table."""
        return frozenset(
            expose_id
            for expose_id, writer in self._writers.items()
            if self._holds_rows(expose_id)
            and self._there[expose_id.upper()][0] not in files
            and self._folder(self._named(writer)) == self._folder(self._build)
        )

    def _holds_rows(self, expose_id: str) -> bool:
        there = self._there.get(expose_id.upper())
        return there is not None and (
            expose_id.upper() in self._before or not _is_empty_mart(_text(there[1]))
        )

    def _named(self, build_id: str) -> Mapping[str, Any]:
        """The build that ``_dbt_writers`` calls ``build_id``."""
        for build in self._contract.get("builds") or []:
            if (
                isinstance(build, Mapping)
                and str(build.get("id") or "without an id") == build_id
                and is_dbt_engine(get_build_engine(build) or "dbt")
            ):
                return build
        return {}

    @staticmethod
    def _folder(build: Mapping[str, Any]) -> Optional[str]:
        repository = build.get("repository")
        return posixpath.normpath(repository) if isinstance(repository, str) else None

    def _declared(self) -> Iterator[Tuple[str, str, bool]]:
        """Each expose on a declared Snowflake table: its id, the table, and whether the module
        puts grants or policies on it."""
        from fluid_build.iac.providers.snowflake_platform import (
            declared_snowflake_table,
            governs_snowflake_table,
        )

        for index, expose in enumerate(get_exposes(self._contract)):
            expose_id = get_expose_id(expose) if isinstance(expose, Mapping) else None
            declared = declared_snowflake_table(expose) if isinstance(expose_id, str) else None
            if declared is not None:
                governed = governs_snowflake_table(self._contract, expose, index)
                yield str(expose_id), declared[2], governed

    def refuse_untied(self, files: Mapping[str, str], *, on_snowflake: bool, layout: bool) -> None:
        """Stop before ``files`` are written when a model of a table with grants or policies would
        be without its tie: one this run writes, though the expose is not the build's, or one that
        stays in the folder."""
        tied = pinned_models(files.get(self._macro, ""))
        now = {name.upper() for name in tied}
        self._refuse_other_case(tied, files)
        if self._macro not in files and _SCHEMA_YML not in files:
            now |= self._before & self._in_schema  # neither file is replaced
        written = {
            path.rsplit("/", 1)[-1][: -len(".sql")].upper(): path
            for path in files
            if path.startswith("models/") and path.endswith(".sql")
        }
        left = {name: path for name, (path, _) in self._there.items() if path not in files}
        governed_ids: Set[str] = set()
        governed_tables: Set[str] = set()
        ungoverned: Set[str] = set()
        for expose_id, table, governed in self._declared():
            names = (expose_id.upper(), table.upper())
            if not governed:
                ungoverned.update(names)
                continue
            governed_ids.add(names[0])
            governed_tables.add(names[1])
            if on_snowflake and not now & set(names):
                self._refuse_written(expose_id, names, written, layout)
            if names[0] in left and names[0] not in now:
                self._refuse_or_name(expose_id, left[names[0]])
        for name in sorted(self._before & set(left) - now):
            if name in ungoverned - governed_ids - governed_tables:
                logger.warning(
                    "dbt_snowflake_model_untied: %s stays in the project, and this run writes "
                    "the project's files without the declared table of that model, so dbt "
                    "builds it under dbt's own names. Delete it if no build needs it.",
                    left[name],
                )
                continue
            raise ValueError(
                f"{left[name]} builds a declared Snowflake table, and this run would replace the "
                "files that tie it to that table. Take it out of this folder and put its SQL "
                "into the model that builds the table now, or generate this build into a folder "
                "of its own (builds[].repository, or -o)."
            )
        if on_snowflake and governed_ids and not self._had_macro:
            self._name_unknown({n: p for n, p in left.items() if n not in governed_ids | now})

    def _refuse_other_case(self, tied: FrozenSet[str], files: Container[str]) -> None:
        """dbt reads a model's name from its file and compares it exactly, and a disk that does
        not tell upper from lower case keeps the name the file has."""
        for model in sorted(tied):
            path = self._there.get(model.upper(), ("", Path()))[0]
            stem = Path(path).stem
            if path and path not in files and stem != model and stem.upper() == model.upper():
                raise ValueError(
                    f"{path} differs only in case from the model {model!r} that this run writes "
                    "for a declared Snowflake table, and dbt reads the model's name from the "
                    f"file. Rename the file to {model}.sql and generate again."
                )

    def _refuse_written(
        self, expose_id: str, names: Tuple[str, str], written: Mapping[str, str], layout: bool
    ) -> None:
        by_id, by_table = (written.get(name) for name in names)
        path = by_id or (by_table if layout else None)
        if path is not None:
            raise ValueError(
                f"This run writes {path}, a model of exposes[{expose_id}], a Snowflake table with "
                f"grants or policies, but by the contract build {self._build.get('id')!r} does "
                f"not write that table. Name {expose_id!r} in the outputs of the build that "
                "writes it. If that is another build, take the model out of this one; a forged "
                "model (*.model.json) needs one build for all its tables."
            )
        if by_table is not None:
            logger.warning(
                "dbt_snowflake_model_untied: %s has the name of the table of exposes[%s], which "
                "has grants or policies, but dbt builds it under dbt's own names, without them. "
                "If it holds the rows of that table, name it %s.",
                by_table,
                expose_id,
                expose_id,
            )

    def _name_unknown(self, left: Mapping[str, str]) -> None:
        """In a folder of a version that tied no model, or not all: the generated models that
        match no expose with grants or policies, as one may be such a table's under an old name."""
        from .models import _HEADER

        generated = {
            path
            for path in left.values()
            if not path.startswith("models/staging/")
            and _starts_with(self._project / path, _HEADER)
            and not _is_empty_mart(_text(self._project / path))
        }
        for path in sorted(generated):
            logger.warning(
                "dbt_snowflake_model_untied: %s is a generated model that this run does not "
                "write, so dbt builds it under dbt's own names, without grants or policies. "
                "Delete it if it is an earlier model of a declared table.",
                path,
            )

    def _refuse_or_name(self, expose_id: str, path: str) -> None:
        writer = self._writers.get(expose_id)
        if writer is not None and self._holds_rows(expose_id):
            raise ValueError(
                f"exposes[{expose_id}] is a Snowflake table with grants or policies, and {path} "
                f"is a model of it that build {writer!r} writes. This run cannot tie that model "
                "to the declared table, so dbt would put its rows into another one. Give each of "
                f"the two builds a folder of its own (builds[].repository, or -o), take {path} "
                "out of this one, generate both again, and put its SQL into the new model."
            )
        if writer is None and self._holds_rows(expose_id) and expose_id.upper() not in self._before:
            logger.warning(
                "dbt_snowflake_model_untied: %s is named after exposes[%s], a Snowflake table "
                "with grants or policies that this dbt project does not write, so dbt builds it "
                "under dbt's own names, without them. Rename or delete it, or name the expose in "
                "the outputs of the dbt build that writes it.",
                path,
                expose_id,
            )
